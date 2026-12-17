# Pipeline validation and admission

This is a partial implementation of the handoff in the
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
two temporary key pairs. Git transport tests use disposable local repositories.
Only the test bundle exposes internal methods over HTTP. The bundle command does a dry run.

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
4. The writer saves a pending push and sends the signed PR numbers and
   head SHAs with the intent to the private Git service. The service checks
   all PRs in one GitHub GraphQL request. A closed PR, draft, changed head,
   different base branch or missing approval blocks the batch.
5. The Git adapter
   checks ancestry and requires the branch to match the expected parent.
   Only a read of the tested tip confirms the landing.

## If a push fails

| Observation | Writer action |
| --- | --- |
| Deadline passed before the approval check, the tip diverged, or Git refused the update | Remove the attempt and its dependent suffix. Replan with new IDs and commit tips. |
| GitHub revoked an approval or the PR changed | Reject the batch and replan its successors. |
| Approval or Git preparation timed out, Git could not check ancestry, or credentials were unavailable (`unavailable`) | Clear only the intent. Restore Git access and retry admission with fresh checks. |
| Lost reply, interrupted writer or failed read | Keep the intent. Read the branch again without sending another push. |
| Branch points to the tested tip | Confirm the landing and let the next attempt proceed. |
| Outcome uncertain and branch still points to the parent or another commit | Keep the branch locked for investigation. A delayed push could still arrive. |

The check reads the latest approval or change request from up to 100 reviewers per PR. If more exist, the writer
rejects the batch for manual investigation. It never approves a partial list.

If a send throws or returns `locked`, call `reconcile()`. It reads Git and
never repeats the update. If the branch stays locked, the operator must stop
dispatch, fence the writer and verify the ref history against the signed
landing records. Preserve the queue and Git logs. If the exact tip appears,
reconcile before resuming. Otherwise keep writes stopped. This slice has no
operator override for a divergent branch or an unresolved send.

## GitHub adapter

The Node adapter runs separately from the Workers. Give it a trusted bare
repository with the tested commits already present. Run as the repository
owner with an operator-controlled Git executable, configuration, environment
and clock. Give the adapter a dedicated OS account and restrict its PATH
to trusted directories. Keep environment dumps out of logs. Never use a
checkout or Git configuration supplied by a PR. Allow URL rewrites only
in offline fixtures.

Set the target once from trusted configuration. Without `github`, the
adapter operates on the local branch. For GitHub, prepare a short-lived
installation token before admission. Keep the App key in the trusted
process and refresh the token outside the two-second dispatch window.

```ts
const credential = await installationToken({
  clientId, installationId, repositoryId, privateKey,
});
const handler = githubService(
  { gitDir, branch: "main", repository: "owner/repo" },
  credential,
);
```

Bind the handler to the writer alone as `GIT`. In Miniflare, pass
`serviceBindings: { VALIDATOR: "validator", GIT: handler }`. The binding
is the only access control. The handler does not authenticate callers. Never expose the handler over a public URL. The
Node process trusts the writer to verify the signatures and bind the
tested tip to those PRs. An arbitrary caller could supply unrelated heads.

Create a new adapter with a fresh credential before `expiresAt` falls
within the Git command timeout. If renewal fails, pause dispatch. Use the
renewed adapter to reconcile pending writes before sending new ones.
The App requests contents write and pull request read access for one repository. Exclude
workflow changes from admission until a separate policy covers them.

The adapter checks ancestry locally. GitHub must still match the exact
expected parent when it updates the ref. A lost response requires a fresh
remote read. The dispatch deadline does not bound the time GitHub takes to
reply. Keep force pushes and deletion blocked even for the writer App.

## Before deployment

The Worker tests use a local binding. The two local buckets simulate replicas.
Use independent storage in production.
Each Worker needs the same trusted SCOPE, POLICY and two public keys.
The scope identifies the environment, repository and branch.

Before enabling a deployment, verify all of the following.

- Only the writer can reach the Node handler through an authenticated
  private binding. Requests from other services must fail.
- Branch rules require approvals, dismiss stale reviews and enforce owner
  requirements. Only the writer can advance the branch. Test that even
  the writer cannot delete the branch or force a divergent update.
- The writer verifies required checks and a monitor detects late revocations.
  Both features are still pending.

Reviews can change between the live read and GitHub accepting the update. A late withdrawal
requires a freeze and investigation. The local tests
do not measure GitHub latency. Planning, native builds, dispatch backpressure
and publication are outside this slice.
