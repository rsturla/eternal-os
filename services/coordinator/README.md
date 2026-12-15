# Eternal OS build coordinator

The staging Worker records eligible GitHub pull requests. It has no R2
binding or release keys. The optional dispatch test uses the GitHub App.
The optional acceptance test relays temporary read links. The Python planner
still owns dependency decisions. The Worker never checks out PR code.

See the [build and release diagrams](../../docs/build-transactions.md#who-decides-what-runs) for the current path and planned handoffs.

## Local development

Use Node 24. Run these commands from this directory.

```sh
npm ci
npm run check
npm test
npm run dev
```

Use an arbitrary local `WEBHOOK_SECRET` in the ignored `.dev.vars` file for
manual requests. Tests provide their own credentials. Vitest runs on the
local Workers runtime, including the SQLite Durable Object. Tests replace
outbound GitHub calls. The identity tests share the Python fixture in
`tests/fixtures/identity.json` at the repository root.

Run `npm run types` after editing `wrangler.jsonc` or changing the Worker
exports. Commit the generated `worker-configuration.d.ts` with those changes.
The CI workflow checks that generated types match the configuration.

## Request handling

1. `src/index.ts` routes requests. `github/webhook.ts` checks the HMAC over
   the exact bytes before parsing JSON. GitHub signs the body only.
2. `github/pull-request.ts` validates GitHub responses and deliveries. It
   requires an open, non-draft PR from the same repository targeting main.
3. `deliveries.ts` checks the delivery ID and body hash, then asks GitHub
   for the PR head and the live main ref. GitHub can return an older base
   in the PR response. Store the event base and the independently read tip.
   Return `replan` when they differ. This records intent only, with no dispatch.
   If a concurrent observation wins during the GitHub read, check the
   head again before recording the next observation. A failed read leaves the delivery eligible
   for retry. Redeliver failed events from GitHub during staging.
4. `identity.ts` defines the execution records for future assignments. An
   observation does not authorize a build or satisfy a required check.

## Staging shadow check

Staging uses `SHADOW_CHECKS: true` and the installation's **Checks: Read and
write** permission. To disable writes, set the boolean to `false` in
`wrangler.jsonc`, regenerate types and deploy through Actions.
Keep **Eternal OS staging observer**
out of required checks. It always completes with a neutral conclusion.
It reports the event base and live main tip. It cannot verify build results.

With reporting enabled, the Durable Object saves each observation and its
pending report in one SQLite transaction. A new observation supersedes any
pending report for that PR. A storage alarm reads the current head and main
tip again, drops ineligible requests and asks GitHub for a separate checks-only
token. Before creating a report it looks up the App's existing check by PR
and commit. This lets it recover a lost response or update a changed base.
The delivery ID fences late completions.

The alarm retries after 30 seconds, 2 minutes, 10 minutes and 30 minutes.
After five failed attempts the report becomes `blocked` and the Worker logs
the delivery ID. A new eligible delivery starts a fresh attempt. Turning the
flag off stops further writes. The previous reports remain in GitHub.
No report can dispatch an Actions workflow or mark a transaction ready.

### Recheck a missed PR

Set the GitHub repository variable `STAGING_RECONCILE_PR` to one PR number
before a coordinator deployment and remove it afterwards. The deploy job
pins the PR number and workflow commit. A separate job authenticates with
GitHub OIDC and requests a read of the current PR and main. The Worker
ignores caller-supplied commit IDs and applies the regular eligibility rules.
Repeated requests from the same run count as one delivery. The job confirms
receipt and deduplication. Check delivery happens later through the alarm.
The next deployment without the variable disables the endpoint.

## Staging access

| Binding | Purpose |
| --- | --- |
| `REPOSITORY`, `REPOSITORY_ID`, `OWNER_ID` | Pin the repository name and numeric ID in Wrangler |
| `DELIVERIES` | Store delivery IDs, body digests, PR numbers, commit IDs and times |
| `WEBHOOK_SECRET` | Verify GitHub webhook signatures |
| `APP_ID`, `APP_PRIVATE_KEY`, `INSTALLATION_ID` | Sign a short-lived App JWT and request separate repository-scoped tokens for PR reads and optional check writes |

Use Cloudflare secrets for the webhook secret and App configuration. The
private key must be PKCS#8 PEM. Never add the Cloudflare deployment token to
Worker bindings. A deployment without App configuration uses public GitHub
reads for smoke tests and can hit shared rate limits. An incomplete or
revoked configuration fails closed.

## Deployment and rollback

Only the [coordinator workflow](../../.github/workflows/coordinator.yml) deploys
staging. Pull requests run tests. A matching push to `build-infrastructure`
deploys after tests pass. Use `npm run bundle` for a local dry run.

```mermaid
flowchart TD
    PR["Pull request"] -->|"Proposed code"| T["Actions · type checks and tests"]
    B["Push to build-infrastructure"] -->|"Integration commit"| T
    T -->|"Successful push only · tested SHA"| D["Actions · deploy with Wrangler"]
    E["coordinator-staging environment"] -->|"Account ID and single-Worker token"| D
    D -->|"Bundle and bindings"| W["eternal-build-staging"]
    D -.->|"Selected commit only"| J["Actions · replay job"]
    J -.->|"GitHub OIDC token for one assignment"| W
    R["Private R2 object"] -.->|"Manifest bytes via expiring GET"| W
    W -.->|"Verified bytes once, then HTTP 409"| J
```

Dashed arrows show the optional [hosted read](#one-time-hosted-read).
The deployment token stays in Actions. The replay job receives only the
assignment digest and expected manifest digest before requesting its token.

The `coordinator-staging` GitHub environment allows only that branch. Set
`CLOUDFLARE_ACCOUNT_ID` as an environment variable and `CLOUDFLARE_API_TOKEN`
as an environment secret. Grant **Individual Workers Editor** on the existing
`eternal-build-staging` Worker only. The deploy step can replace Worker code,
so protect changes to this workflow and its dependencies. Keep deployment
credentials separate from the App key, storage and release credentials.

Before App setup, open `/register` on the staging Worker to review the private
GitHub App manifest. Install only on `rsturla/eternal-os`. Exchange the
one-time callback code through a trusted administrator session. Configure
all four secret bindings together. Registration routes close when the App
ID is present. Verify an authentic delivery and a redelivery before relying
on the integration.

For key rotation, configure a second GitHub App key, deploy and check a
signed delivery before revoking the old key. If an installation is revoked,
retain its history and fix authorization before redelivery. To roll back,
revert the service change on the integration branch and let Actions deploy
the compatible revision. Preserve the SQLite namespace and migration history.

## One-time hosted read

The [replay job](../../.github/workflows/coordinator.yml) runs only
for an explicitly selected integration commit. It has no checkout and only
requests an OIDC token. It cannot dispatch a build or satisfy a merge gate.

1. Review the exact commit before pushing. Create an expiring
   `assignment/v1` with the manifest SHA-256 as its work digest. Generate
   a short-lived, path-style R2 GET URL scoped to that object only.
2. Set the GitHub environment secret `STAGING_PROBE` to JSON containing the full commit
   `sha`, canonical assignment string `assignment`, signed `url` and byte
   count `size`. Actions passes this JSON to the Worker as a secret. Never log it.
3. Set the GitHub repository variable `ETERNAL_PROBE` to JSON containing
   only `sha`, the assignment digest as `assignment` and the manifest digest
   as `manifest`. Push the selected commit.
4. The Worker verifies GitHub's signature, repository and owner IDs, workflow
   path, ref, commit, push event, hosted runner, first attempt and assignment
   audience. It checks the object size and digest before recording the run ID
   and assignment together in SQLite. The runner verifies the returned bytes
   and expects HTTP 409 on replay.
5. Remove both settings after the test. The next service deployment clears
   the Worker value. Confirm POST `/staging/replay`
   returns 404. A lost response requires a new assignment and commit.
   This test grants no package upload or publication rights.

## Hosted native acceptance

The [staging workflow](../../.github/workflows/acceptance-storage.yml) tests
one ABI cascade per dispatch. Python chooses the batch. The Worker checks
who can offer and claim its temporary links. GitHub schedules all three jobs.

```mermaid
sequenceDiagram
    participant B as Native fixture job
    participant S as Storage job
    participant R as Private R2
    participant W as Worker and Durable Object
    participant A as Native acceptance job
    B->>S: Sealed objects, index digest and size
    B->>A: Expected index, receipt digest and fixture tools
    S->>R: Verified objects, then the complete index
    S->>W: Environment OIDC token, assignment and selected GET links
    S->>A: Assignment ID, account and bucket
    A->>W: Runner OIDC token and assignment ID
    W->>A: Temporary links once
    A->>R: Fetch the native repository and abi-app inputs
    A->>A: Verify bytes, run installed tests and compare receipts
```

Only the storage job receives the bucket credential. It reads files by
digest and never executes the uploaded package code. The coordinator checks
the two [GitHub OIDC identities](https://docs.github.com/en/actions/reference/security/oidc)
against the same repository, integration commit, workflow, run and first
attempt. The offer requires the `acceptance-staging` environment. The
claim requires the branch subject without an environment. The audiences
include the operation and assignment digest.

The Durable Object stores the grant for at most 15 minutes. A successful
claim removes the links in the same transaction. An alarm removes unclaimed
links. A marker prevents replacement within the run. Issued GET links
remain usable until their own expiry. Never log them or save them as
Actions artifacts. If delivery fails, start a fresh workflow run.

1. Set the repository variable `STAGING_ACCEPTANCE` to `enabled`. Deploy a
   reviewed integration commit via the coordinator workflow. This pins
   `ACCEPTANCE_SHA` to that commit. Keep the branch at that SHA for both runs.
2. Dispatch `acceptance-storage.yml` on `build-infrastructure` once with
   `arch=x86_64` and once with `arch=aarch64`. Check that all three native
   replay jobs ran, that the second claim received HTTP 409 and that each
   installed test produced the original receipt.
3. Remove `STAGING_ACCEPTANCE` and deploy again. Confirm POST requests to
   `/staging/acceptance/offer` and `/staging/acceptance/claim` return HTTP 404.

The fixture runs trusted integration code. It uses the workflow commit and
run ID to identify its revision and the native index digest as its work ID.
The original receipt is a comparison target from the same workflow. This
does not independently authenticate PR outputs or authorize release. Keep
the test off for forks and restrict integration branch writes to trusted
maintainers.

### Hosted replay evidence

At commit `1a95f27`, the [x86_64 run](https://github.com/rsturla/eternal-os/actions/runs/49533003718)
and [aarch64 run](https://github.com/rsturla/eternal-os/actions/runs/49533008167)
each fetched 15 objects. Both repeated claims returned HTTP 409 and both
installed tests reproduced the original receipt byte for byte. The reported
transfer counts cover the acceptance batch only. The native test tool
mirror still travels separately as a GitHub artifact.

## Transaction recovery in local tests

The [journal](src/transactions/journal.ts) is under test in the Workers
runtime. The live observer cannot call it. Run `npm test -- test/journal.test.ts`
to replay the Python planner fixture through SQLite, including object eviction.

Each revision has an append-only history. The greatest committed version
identifies the current checkpoint and phase. A caller must supply that
version to change state. A plan records the verified digest of the exact
Python handoff. Advancing a build increments the wave, sealing changes the
checkpoint within that wave, and acceptance keeps the sealed checkpoint.
Only an initial empty decision skips execution.

The [attempt ledger](src/transactions/attempts.ts) records one dispatch
intent per frozen wave operation before a network request. A build requires
the digest of its release reservation manifest. The current test policy
allows three attempts. A retry keeps the same reservation and gets a new
attempt ID. A live lease can bind one GitHub run. An expired lease or a
superseded revision cannot advance the journal. A dispatch request after
the third expired lease records a blocked transition with the final
assignment digest. The fixture returns HTTP 409 on further launches.

If the acknowledgement of a verified result is lost, a retry can read back
the immediate successor with the same assignment, run, checkpoint and
evidence digest. This works after eviction and expiry. A later transition
or a different proof invalidates that replay.

The caller must verify the planner source, reservation contents, GitHub run
and evidence independently. The journal enforces ordering and identity.
It does not issue GitHub requests, grant access to R2 or authorize a release.

### Recovering part of a build wave

The journal commits the build decision and its [expected targets](src/transactions/targets.ts)
in one SQLite transaction. Each recipe has one shared source target and one
native target per requested architecture. The verifier records a digest for
each checked result under the active assignment and GitHub run. A native
result must reference the recorded source. A retry can fill gaps but cannot
replace a verified result. The planner receives a new checkpoint only when
all targets have receipts and the verifier accepts the complete wave.

The [batch planner](src/transactions/batches.ts) takes a single wave inventory,
one runner pool and per-package measurements. The caller supplies available
slots after reservations and throttling, plus time and disk budgets after
setup and upload margins. Unmeasured packages run alone. Oversized targets
are reported separately so smaller work can continue. A zero slot budget
defers all otherwise eligible work. These decisions are local simulations
until the hosted adapter supplies measurements and verified receipts.

### Hosted assignment test

The optional `dispatch-fixture` job uses the [shared planner fixture](../../tests/fixtures/wave.json)
and a synthetic release reservation. It runs without checkout or package
access. The Worker isolates each deployment in a separate Durable Object.
Only an OIDC token from the pinned workflow commit on `build-infrastructure`
can prepare or claim that fixture. The assignment digest is public. It
cannot authorize a claim on its own.

1. Set the repository variable `STAGING_DISPATCH_PROBE` to `enabled` before
   deploying the fixture through Actions.
2. Dispatch `coordinator.yml` on the integration branch with `assignment=prepare`.
   The job repeats the request and prints the stable assignment digest.
3. Dispatch the same workflow with `assignment` set to the printed digest.
   The two requests must bind the same run ID.
4. Dispatch once more with the same digest and `expect_conflict=true`.
   Both requests must return HTTP 409. Finish within the 15-minute lease.
5. Delete the variable and deploy again. POST `/staging/dispatch` must return
   HTTP 404. Re-enabling the test on a new commit creates a fresh database.

### Worker-initiated dispatch

For a separate deployment of the hosted test, use `assignment=launch` once
the installation has **Actions: Read and write**. This permission applies
to the repository. Keep access to the integration branch and deployment
environment restricted to trusted maintainers. The adapter requests a
separate Actions-only installation token and accepts no workflow or branch
parameters. It checks the integration branch tip before dispatch. The
runner must prove the deployment SHA again when it claims work.

The Worker saves its intent and schedules an alarm before the GitHub
request. If the response is lost, the runner can claim the assignment.
At lease expiry the alarm looks up the stored run before attempting another
dispatch. A bound run goes to verification. An unclaimed lease can retry
with the original reservation until the three-attempt budget is exhausted.
A stale alarm cannot replace a newer assignment's timer.

A confirmed response binds the returned run ID. HTTP 202 means the
dispatch is unconfirmed. A repeated launch returns the confirmed run ID
even after the lease expires. A bound run ID alone proves nothing about its outcome.
Inspect the child run before disabling the fixture as above.

If installation authentication or branch verification fails before sending
the dispatch request, the Worker returns HTTP 503 with the failed stage.
The next request can retry with the saved assignment. Once the dispatch
request has been sent, a missing response requires reconciliation instead.

After launch, a Durable Object alarm checks the run and first attempt's
jobs with a separate Actions read token. It verifies the App actor, repo,
workflow, branch, deployment commit and assignment-specific job name.
A skipped job, rerun or mismatched identity cannot verify. The alarm
stores the result independently of the requesting runner and retries
pending or unavailable reads up to seven times in total. A new attempt
fences late responses. Dispatch with `assignment=inspect` to read the
saved result. This verifies the fixture claim only. It provides no RPM
evidence and cannot advance a real build.

At commit `c6fe87c`, two calls in the [launch job](https://github.com/rsturla/eternal-os/actions/runs/49534463279)
returned the same [child run](https://github.com/rsturla/eternal-os/actions/runs/49534492270).
The [inspection job](https://github.com/rsturla/eternal-os/actions/runs/49534555741)
read the verified result twice after two alarm checks. The local tests
simulate lost dispatch responses, eviction and lease expiry.

### Cloudflare Workflow supervision

The optional [staging Workflow](src/transactions/workflow.ts) runs one
dispatch fixture per integration commit. Its instance ID is
`dispatch-fixture-<commit>`. The Durable Object owns the dispatch intent,
lease and verified result. The Workflow can resume after an interrupted
step by asking the same object for its state. It never receives the App
key as a step argument, any R2 links or package contents.

```mermaid
sequenceDiagram
    participant A as Actions launcher
    participant W as Cloudflare Workflow
    participant D as Durable Object
    participant G as GitHub Actions
    A->>W: OIDC request via Worker, pinned commit
    W-->>A: Instance ID and status
    W->>D: Start or recover the same assignment
    D->>D: Save intent and schedule recovery
    D->>G: Dispatch trusted workflow with assignment ID
    G->>D: Claim with OIDC via Worker
    D->>G: Verify run, attempt and job through the API
    D->>D: Store result
    W->>D: Read verified state after durable sleep
    D-->>W: Assignment, run and outcome
```

The deployment workflow omits the Workflows binding by default. Set
`STAGING_WORKFLOWS=enabled` and enable the dispatch fixture before deploying
to exercise this path. Local tests use the full Wrangler configuration.
The staging Workflow belongs to the existing Worker. Keep the deployment
token limited to **Individual Workers Editor** on `eternal-build-staging`.
Never give the service an account-wide edit credential.

For this account, the single-Worker role could not look up a Workflow that
did not exist. Account-wide metadata access permitted the lookup but
creation still failed with Cloudflare code `10105`. The [one-time provisioning
job](https://github.com/rsturla/eternal-os/actions/runs/49536922322) checked
that the name was unused, created `eternal-build-staging-transactions` with
class `StagingTransaction` and verified the owner. The temporary Workers
Editor token was revoked and its GitHub secret and job were removed. Do
not repeat this step for routine deployments.

Wrangler treats a top-level `workflows` entry as a request to manage the
account-level Workflow. For deployed Workers the Actions job maps the same
configuration to a raw `workflow` binding under `unsafe.bindings`. This
experimental Wrangler field lets the Worker call the provisioned Workflow
using its existing name and class. When updating Wrangler, compare the
dry-run metadata with the checked-in binding and exercise the hosted test.

A failed trigger update can leave the uploaded Worker live. Disable both
flags and deploy again to restore the alarm-only configuration.

Dispatch `coordinator.yml` with `assignment=supervise`. The launcher submits
twice and exits. The Workflow reads verification state on a bounded schedule for up to 65 minutes
of sleep. The limit covers three 15-minute leases and the final verification
window. A missing or mismatched record blocks the test. The workflow's
`complete` status alone does not establish success.

Dispatch with `assignment=workflow` to check the instance ID, completion,
verified outcome and commit. Remove both staging flags and deploy again
after inspection. Omitting the binding does not delete Workflow history.
Reverting the Worker must preserve the Durable Object namespace. An old
Workflow cannot request a new launch after the deployment SHA changes.

The [scoped deployment](https://github.com/rsturla/eternal-os/actions/runs/49537923932)
at `ae521bf` bound the existing Workflow. An initial request returned HTTP
404 shortly after deployment. The launcher retries only this response on
the first idempotent start for up to 35 seconds of backoff. The [launch
test](https://github.com/rsturla/eternal-os/actions/runs/49538217799)
returned the same instance ID twice. The [inspection](https://github.com/rsturla/eternal-os/actions/runs/49538333745)
confirmed the Workflow completed with a verified [child run](https://github.com/rsturla/eternal-os/actions/runs/49538247247).

## Confirming integration

The [integration ledger](src/integration/ledger.ts) is exercised in the
local Durable Object runtime. It has no public route or queue authority.
A trusted caller must pin a baseline matching main, verify the admission
manifest and read the merged PR and first-parent history from GitHub.

Each enrollment uses a distinct intent ID. Preparation checks the source
revision against the repository and integrated parent, then requires the
journal's verified evidence. A cancellation remains effective even if
preparation arrives later. Confirmation checks the parent, PR, original
head and resulting tree in one SQLite transaction. An empty planner
decision advances the commit while keeping the same package generation.
For package changes the accepted manifest digest identifies the generation.

A retry after a lost acknowledgement can replay the same confirmation.
An unexpected parent or tree stops advancement. This ledger does not
authorize publication or update the public repository.

[Reconciliation](src/github/integration.ts) validates a merged PR and a
comparison from the integrated commit through a pinned main tip. It checks
the entire linear chain, then advances through the first PR only. Later
commits require their own admissions. A truncated comparison, a merge
commit or an unmatched rebased tip cannot confirm a generation.
