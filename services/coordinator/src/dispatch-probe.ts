import { instanceId } from "./transactions/workflow";
import type { Bindings } from "./env";
import { bearerToken, verifyRunner } from "./github/oidc";

export async function dispatchProbe(
  request: Request,
  env: Bindings,
): Promise<Response> {
  const sha = env.DISPATCH_PROBE_SHA;
  if (!sha || !/^[a-f0-9]{40}$/.test(sha))
    return new Response(null, { status: 404 });
  const dispatch = request.headers.get("x-assignment");
  if (
    !dispatch ||
    !/^(supervise|workflow|inspect|launch|prepare|[a-f0-9]{64})$/.test(dispatch)
  )
    return new Response(null, { status: 400 });
  const jwt = bearerToken(request);
  if (!jwt) return new Response(null, { status: 401 });
  let run: string;
  try {
    run = await verifyRunner(jwt, env, sha, { dispatch });
  } catch {
    return new Response(null, { status: 403 });
  }
  if (dispatch === "supervise" || dispatch === "workflow") {
    const id = instanceId(sha);
    const workflows = env.STAGING_TRANSACTIONS;
    if (!workflows) return new Response(null, { status: 404 });
    try {
      if (dispatch === "supervise") {
        // Batch creation reports a duplicate per item. Acknowledge only
        // after reading back the deterministic ID, including on redelivery.
        await workflows.createBatch({ instances: [{ id, params: { sha } }] });
      }
      const status = await (await workflows.get(id)).status();
      if (status.status === "unknown")
        return new Response(null, { status: 503 });
      return Response.json({
        id,
        status: status.status,
        output: status.output,
      });
    } catch {
      return new Response(null, { status: 503 });
    }
  }
  // Use a separate SQLite database per fixture deployment, never the PR observer's object.
  const ledger = env.DELIVERIES.getByName("dispatch-fixture:" + sha);
  if (dispatch === "inspect") {
    const review = await ledger.fixtureReview();
    return Response.json(review, { status: review ? 200 : 404 });
  }
  const blocked = () => Response.json({ state: "blocked" }, { status: 409 });
  if (dispatch === "launch") {
    const result = await ledger.launchFixture();
    if (!result) return blocked();
    if (result.preflight)
      return Response.json({ preflight: result.preflight }, { status: 503 });
    return Response.json(result, { status: result.run ? 200 : 202 });
  }
  if (dispatch === "prepare") {
    const assignment = await ledger.prepareFixture();
    return assignment ? Response.json({ assignment }) : blocked();
  }
  const claimed = await ledger.claimFixture(dispatch, run);
  return Response.json({ claimed, run }, { status: claimed ? 200 : 409 });
}
