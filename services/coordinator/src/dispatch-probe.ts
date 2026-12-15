import type { Bindings } from "./env";
import { verifyRunner } from "./github/oidc";

export async function dispatchProbe(
  request: Request,
  env: Bindings,
): Promise<Response> {
  const sha = env.DISPATCH_PROBE_SHA;
  if (!sha || !/^[a-f0-9]{40}$/.test(sha))
    return new Response(null, { status: 404 });
  const dispatch = request.headers.get("x-assignment");
  if (!dispatch || !/^(prepare|[a-f0-9]{64})$/.test(dispatch))
    return new Response(null, { status: 400 });
  const jwt = request.headers
    .get("authorization")
    ?.match(/^Bearer ([\w.-]+)$/)?.[1];
  if (!jwt) return new Response(null, { status: 401 });
  let run: string;
  try {
    run = await verifyRunner(jwt, env, sha, { dispatch });
  } catch {
    return new Response(null, { status: 403 });
  }
  // Use a separate SQLite database per fixture deployment, never the PR observer's object.
  const ledger = env.DELIVERIES.getByName("dispatch-fixture:" + sha);
  if (dispatch === "prepare")
    return Response.json({ assignment: await ledger.prepareFixture() });
  const claimed = await ledger.claimFixture(dispatch, run);
  return Response.json({ claimed, run }, { status: claimed ? 200 : 409 });
}
