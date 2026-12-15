// A single-use, read-only integration test. No PR inputs or general storage credentials.
import { sha256Hex } from "./sha256";
import { z } from "zod";
import { read, digest, verifyAssignment } from "./identity";
import { verifyRunner } from "./github/oidc";
import type { Bindings } from "./env";

const probe = z.strictObject({
  sha: z.string().regex(/^[0-9a-f]{40}$/),
  assignment: z.string(),
  url: z.url(),
  size: z
    .int()
    .positive()
    .max(1024 * 1024),
});

export async function replay(
  request: Request,
  env: Bindings,
): Promise<Response> {
  const config = env.STAGING_PROBE;
  if (!config || config === "disabled")
    return new Response(null, { status: 404 });
  const bearer = request.headers
    .get("authorization")
    ?.match(/^Bearer ([\w.-]+)$/)?.[1];
  if (!bearer) return new Response(null, { status: 401 });

  const { sha, assignment, url, size } = probe.parse(JSON.parse(config));
  const record = read(assignment);
  if (record.schema !== "assignment/v1")
    return new Response(null, { status: 503 });
  const id = await digest(record);
  let run: string;
  try {
    run = await verifyRunner(bearer, env, sha, id);
    await verifyAssignment(record, id, Math.floor(Date.now() / 1000));
  } catch {
    return new Response(null, { status: 403 });
  }
  const location = new URL(url);
  if (
    location.protocol !== "https:" ||
    !/^[0-9a-f]{32}\.r2\.cloudflarestorage\.com$/.test(location.host) ||
    location.pathname !==
      `/eternal-build-staging/shadow/v1/sha256/${record.work}`
  ) {
    return new Response(null, { status: 503 });
  }
  const ledger = env.DELIVERIES.getByName(env.REPOSITORY_ID);
  const denied = () => new Response(null, { status: 409 });
  if (await ledger.consumed(id)) return denied();

  // Never return the signed URL. Verify the bytes before consuming the attempt.
  try {
    const response = await fetch(location, {
      redirect: "manual",
      signal: AbortSignal.timeout(4000),
    });
    if (!response.ok || Number(response.headers.get("content-length")) !== size)
      return new Response(null, { status: 502 });
    const bytes = await response.arrayBuffer();
    const actual = await sha256Hex(bytes);
    if (bytes.byteLength !== size || actual !== record.work)
      return new Response(null, { status: 502 });
    if (!(await ledger.consume(id, run, Number(record.expires))))
      return denied();
    return new Response(bytes, {
      headers: {
        "Cache-Control": "no-store",
        "Content-Type": "application/json",
      },
    });
  } catch {
    return new Response(null, { status: 503 });
  }
}
