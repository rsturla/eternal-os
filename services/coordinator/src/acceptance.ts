import { z } from "zod";
import type { Bindings } from "./env";
import { bearerToken, verifyRunner } from "./github/oidc";
import { sha256Hex } from "./sha256";
import { read, verifyAssignment } from "./identity";

export interface AcceptanceGrant {
  assignment: string;
  expires: number;
  urls: Record<string, string>;
}

const links = z.strictObject({
  assignment: z.string().max(512),
  urls: z.record(
    z.string().regex(/^shadow\/v1\/sha256\/[a-f0-9]{64}$/),
    z.string().max(2048),
  ),
});

export async function acceptance(
  request: Request,
  env: Bindings,
  role: "offer" | "claim",
): Promise<Response> {
  const sha = env.ACCEPTANCE_SHA;
  if (!sha || !/^[a-f0-9]{40}$/.test(sha))
    return new Response(null, { status: 404 });
  const assignment = request.headers.get("x-assignment");
  if (!assignment || !/^[a-f0-9]{64}$/.test(assignment))
    return new Response(null, { status: 400 });
  const jwt = bearerToken(request);
  if (!jwt) return new Response(null, { status: 401 });
  let run: string;
  try {
    run = await verifyRunner(jwt, env, sha, { acceptance: role, assignment });
  } catch {
    return new Response(null, { status: 403 });
  }
  // A separate object per workflow run keeps timers and grants out of PR state.
  const ledger = env.DELIVERIES.getByName(`acceptance:${sha}:${run}`);
  const conflict = () => new Response(null, { status: 409 });
  if (role === "claim") {
    const urls = await ledger.claimAcceptance(assignment);
    return urls
      ? Response.json(urls, { headers: { "Cache-Control": "no-store" } })
      : conflict();
  }
  const length = Number(request.headers.get("content-length"));
  if (!Number.isInteger(length) || length <= 0 || length > 65536)
    return new Response(null, { status: 413 });
  let grant: AcceptanceGrant;
  try {
    const { assignment: wire, urls } = links.parse(await request.json());
    const record = read(wire);
    const now = Math.floor(Date.now() / 1000);
    await verifyAssignment(record, assignment, now);
    const revision = await sha256Hex(
      new TextEncoder().encode(`fixture:${sha}:${run}`),
    );
    if (
      record.schema !== "assignment/v1" ||
      record.revision !== revision ||
      Number(record.expires) > now + 900 ||
      !urls["shadow/v1/sha256/" + record.work]
    )
      throw new Error();
    for (const [key, value] of Object.entries(urls)) {
      const url = new URL(value);
      if (
        url.protocol !== "https:" ||
        !/^[0-9a-f]{32}\.r2\.cloudflarestorage\.com$/.test(url.host) ||
        url.pathname !== "/eternal-build-staging/" + key ||
        !url.searchParams.has("X-Amz-Signature")
      )
        throw new Error();
    }
    grant = { assignment, expires: Number(record.expires) * 1000, urls };
  } catch {
    return new Response(null, { status: 400 });
  }
  return (await ledger.offerAcceptance(grant))
    ? new Response(null, { status: 201 })
    : conflict();
}
