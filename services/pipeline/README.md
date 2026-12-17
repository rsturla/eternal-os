# Pipeline validation and admission

This is a local implementation of the handoff in the
[replacement pipeline](../../docs/pipeline/README.md). Production is unchanged.

## Try it

Use Node 26 in this directory.

```sh
npm ci
npm run check
npm test
npm run bundle
```

The tests run both Workers in workerd with local SQLite and R2. They generate
two temporary key pairs. Only the test bundle exposes internal methods over
HTTP. The bundle command does a dry run.

## Follow one attempt

1. The writer initializes the branch from a trusted tip. The coordinator
   reads the branch version and proposes an exact commit sequence on the
   predicted parent. The writer assigns a monotonic attempt ID. SQLite
   indexes the order and rejects duplicate PRs and commits.
2. Stage each attempt independently through the validator. It verifies two
   ES256 signatures over the same proposal, policy and snapshot digests.
   It writes both immutable landing records before exposing the evidence.
   This step can finish out of order. The writer has no bucket bindings.
3. When the first attempt is ready, call the writer's private admission
   method. It starts a two-second budget at ingress. It reads the staged
   proof, verifies the signatures again and checks the live branch state
   after the asynchronous work. The returned send deadline also respects
   evidence expiry. A timed-out read cannot create a late push intent.
4. A failed admission removes the unsent attempt and its dependent suffix.
   Replan outside admission with new IDs and unique commit tips. Existing
   landing records stay immutable. If a push might have started, keep the
   intent locked until Git confirms the exact tip.

## Before deployment

Tests supply signed evidence and observed Git tips. The service has no
build planner, native test runner, live GitHub checks, Git push or publisher.
The two local buckets simulate replicas. Use independent storage in production.
Each Worker needs the same trusted SCOPE, POLICY and two public keys.
The scope identifies the environment, repository and branch.

Implement trusted initialization, current approval and revocation checks,
dispatch backpressure and recovery of rejected pushes before enabling the
writer. The Git adapter must check sendBefore immediately before sending
and reconcile uncertain writes. The local tests establish ordering and
deadline behavior. They do not measure GitHub latency.
