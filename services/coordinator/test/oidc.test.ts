import { env } from "cloudflare:workers";
import { generateKeyPair, SignJWT } from "jose";
import { expect, it } from "vitest";
import { verifyRunner } from "../src/github/oidc";

it("binds GitHub's signature to the workflow, runner, repository and assignment", async () => {
  const { privateKey, publicKey } = await generateKeyPair("RS256");
  const ref = "refs/heads/build-infrastructure";
  const sha = "a".repeat(40);
  const assignment = "b".repeat(64);
  const now = Math.floor(Date.now() / 1000);
  const claims = {
    iss: "https://token.actions.githubusercontent.com",
    aud: "urn:eternal:staging:" + assignment,
    sub: `repo:${env.REPOSITORY}:ref:${ref}`,
    jti: "test",
    iat: now,
    nbf: now,
    exp: now + 60,
    repository: env.REPOSITORY,
    repository_id: env.REPOSITORY_ID,
    repository_owner_id: env.OWNER_ID,
    sha,
    ref,
    workflow_ref: `${env.REPOSITORY}/.github/workflows/coordinator.yml@${ref}`,
    workflow_sha: sha,
    event_name: "push",
    runner_environment: "github-hosted",
    run_id: "123",
    run_attempt: "1",
  };
  const acceptance = async (
    role: "offer" | "claim",
    signer: boolean,
    path = "acceptance-storage.yml",
  ) => {
    const jwt = await new SignJWT({
      ...claims,
      aud: `urn:eternal:staging:acceptance:${role}:${assignment}`,
      workflow_ref: `${env.REPOSITORY}/.github/workflows/${path}@${ref}`,
      event_name: "workflow_dispatch",
      ...(signer
        ? {
            sub: `repo:${env.REPOSITORY}:environment:acceptance-staging`,
            environment: "acceptance-staging",
          }
        : {}),
    })
      .setProtectedHeader({ alg: "RS256" })
      .sign(privateKey);
    return verifyRunner(
      jwt,
      { ...env, WEBHOOK_SECRET: "test" },
      sha,
      { acceptance: role, assignment },
      async () => publicKey,
    );
  };
  expect(await acceptance("offer", true)).toBe("123");
  expect(await acceptance("claim", false)).toBe("123");
  await expect(acceptance("offer", false)).rejects.toThrow();
  await expect(acceptance("claim", true)).rejects.toThrow();
  await expect(acceptance("claim", false, "coordinator.yml")).rejects.toThrow();
  const verify = async (change: Record<string, unknown>, dispatch = false) => {
    const jwt = await new SignJWT({ ...claims, ...change })
      .setProtectedHeader({ alg: "RS256" })
      .sign(privateKey);
    return verifyRunner(
      jwt,
      { ...env, WEBHOOK_SECRET: "test" },
      sha,
      dispatch ? { dispatch: assignment } : assignment,
      async () => publicKey,
    );
  };
  expect(await verify({})).toBe("123");
  const aud = "urn:eternal:staging:fixture:" + assignment;
  expect(await verify({ aud, event_name: "workflow_dispatch" }, true)).toBe(
    "123",
  );
  await expect(verify({ aud }, true)).rejects.toThrow();
  await expect(
    verify({ event_name: "workflow_dispatch" }, true),
  ).rejects.toThrow();
  for (const field of Object.keys(claims)) {
    await expect(verify({ [field]: undefined })).rejects.toThrow();
  }
  for (const change of [
    { run_attempt: "2" },
    { event_name: "pull_request" },
    { workflow_sha: "f".repeat(40) },
    { exp: now - 1 },
    { aud: "other" },
    { iss: "other" },
    { repository_id: "1" },
    { runner_environment: "self-hosted" },
  ]) {
    await expect(verify(change)).rejects.toThrow();
  }
});
