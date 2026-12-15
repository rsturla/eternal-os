import { env } from "cloudflare:workers";
import { exportPKCS8, generateKeyPair } from "jose";
import { afterEach, expect, it, vi } from "vitest";
import { dispatchFixture } from "../src/github/dispatch";

const sha = "a".repeat(40);
const assignment = "b".repeat(64);
const config = {
  ...env,
  WEBHOOK_SECRET: "local",
  APP_ID: "123",
  INSTALLATION_ID: "456",
  DISPATCH_PROBE_SHA: sha,
};
const root = "https://api.github.com/repos/rsturla/eternal-os";
const token = () =>
  Response.json({
    token: "temporary",
    permissions: { actions: "write", metadata: "read" },
  });
const branch = (head: string) =>
  Response.json({
    ref: "refs/heads/build-infrastructure",
    object: { type: "commit", sha: head },
  });
async function app() {
  const { privateKey } = await generateKeyPair("RS256", { extractable: true });
  return { ...config, APP_PRIVATE_KEY: await exportPKCS8(privateKey) };
}
afterEach(() => {
  vi.unstubAllGlobals();
});

it("requests only Actions on one repository and dispatches a digest to the pinned workflow", async () => {
  const github = vi
    .fn()
    .mockResolvedValueOnce(token())
    .mockResolvedValueOnce(branch(sha))
    .mockResolvedValueOnce(Response.json({ workflow_run_id: 77 }));
  vi.stubGlobal("fetch", github);
  expect(await dispatchFixture(await app(), assignment)).toBe("77");
  const [auth, ref, dispatch] = github.mock.calls;
  expect(JSON.parse(auth![1].body)).toEqual({
    repository_ids: [Number(env.REPOSITORY_ID)],
    permissions: { actions: "write" },
  });
  expect(ref![0]).toBe(root + "/git/ref/heads/build-infrastructure");
  expect(dispatch![0]).toBe(
    root + "/actions/workflows/coordinator.yml/dispatches",
  );
  expect(dispatch![1].redirect).toBe("manual");
  expect(JSON.parse(dispatch![1].body)).toEqual({
    ref: "build-infrastructure",
    inputs: { assignment },
  });
});

it("rejects invalid assignments, excess permission, a moved branch and uncertain dispatch", async () => {
  const bindings = await app();
  const github = vi.fn();
  vi.stubGlobal("fetch", github);
  await expect(dispatchFixture(bindings, "prepare")).rejects.toThrow();
  expect(github).not.toHaveBeenCalled();
  github.mockResolvedValueOnce(new Response(null, { status: 422 }));
  await expect(dispatchFixture(bindings, assignment)).rejects.toMatchObject({
    stage: "installation",
  });
  github.mockClear();
  github.mockResolvedValueOnce(
    Response.json({
      token: "bad",
      permissions: { actions: "write", contents: "write" },
    }),
  );
  await expect(dispatchFixture(bindings, assignment)).rejects.toThrow();
  github
    .mockResolvedValueOnce(token())
    .mockResolvedValueOnce(branch("c".repeat(40)));
  await expect(dispatchFixture(bindings, assignment)).rejects.toMatchObject({
    stage: "branch",
  });
  expect(github).toHaveBeenCalledTimes(3);
  github
    .mockResolvedValueOnce(token())
    .mockResolvedValueOnce(branch(sha))
    .mockResolvedValueOnce(new Response(null, { status: 204 }));
  await expect(dispatchFixture(bindings, assignment)).rejects.toThrow(
    "not confirmed",
  );
  expect(github).toHaveBeenCalledTimes(6);
});
