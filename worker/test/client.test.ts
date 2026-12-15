import { env } from "cloudflare:workers";
import { exportPKCS8, generateKeyPair, jwtVerify } from "jose";
import { afterEach, expect, it, vi } from "vitest";
import { getPullRequest } from "../src/github/client";

afterEach(() => {
  vi.unstubAllGlobals();
});

const app = {
  ...env,
  WEBHOOK_SECRET: "test-only",
  APP_ID: "123",
  INSTALLATION_ID: "456",
};

it("issues a repository-scoped read token and keeps the app JWT off PR reads", async () => {
  const pair = await generateKeyPair("RS256", { extractable: true });
  const github = vi.fn(async (url: string, init: RequestInit) => {
    const headers = new Headers(init.headers);
    const auth = headers.get("Authorization") ?? "";
    expect(init.redirect).toBe("manual");
    if (url === "https://api.github.com/app/installations/456/access_tokens") {
      await jwtVerify(auth.slice(7), pair.publicKey, {
        issuer: app.APP_ID,
        algorithms: ["RS256"],
      });
      expect(JSON.parse(String(init.body))).toEqual({
        repository_ids: [Number(app.REPOSITORY_ID)],
        permissions: { pull_requests: "read" },
      });
      return Response.json({
        token: "temporary",
        permissions: { metadata: "read", pull_requests: "read" },
      });
    }
    expect(url).toBe(
      "https://api.github.com/repos/rsturla/eternal-os/pulls/146",
    );
    expect(auth).toBe("Bearer temporary");
    return Response.json({});
  });
  vi.stubGlobal("fetch", github);
  await getPullRequest(
    { ...app, APP_PRIVATE_KEY: await exportPKCS8(pair.privateKey) },
    146,
  );
  expect(github).toHaveBeenCalledTimes(2);
});

it("rejects incomplete, revoked and overprivileged installations", async () => {
  const github = vi.fn();
  vi.stubGlobal("fetch", github);
  await expect(getPullRequest(app, 146)).rejects.toThrow("Incomplete");
  expect(github).not.toHaveBeenCalled();
  const pair = await generateKeyPair("RS256", { extractable: true });
  const bindings = {
    ...app,
    APP_PRIVATE_KEY: await exportPKCS8(pair.privateKey),
  };
  github.mockResolvedValueOnce(new Response(null, { status: 401 }));
  await expect(getPullRequest(bindings, 146)).rejects.toThrow("authenticate");
  github.mockResolvedValueOnce(
    Response.json({
      token: "temporary",
      permissions: { pull_requests: "read", contents: "write" },
    }),
  );
  await expect(getPullRequest(bindings, 146)).rejects.toThrow();
  expect(github).toHaveBeenCalledTimes(2);
});
