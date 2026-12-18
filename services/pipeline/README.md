# Pipeline validation, admission and release

This is a partial implementation of the handoff in the
[replacement pipeline](../../docs/pipeline/README.md). The existing merge queue and release workflows remain authoritative.

## Observe production PRs without writing to GitHub

Run `npm run --silent shadow` to sample open PRs targeting
`rsturla/eternal-os` on `main`. Set `GITHUB_READ_TOKEN` to a read-only
token or use an authenticated GitHub CLI session. The sampler reads the
protected branch's required check identities and a paged GraphQL query
for PR metadata, reviews and head checks. It never checks out PRs, runs
their code, sends mutations or calls the writer, queue or publisher.

Each successful invocation prints one JSON line. Append it to a private
file outside the checkout. Compare observations by PR number, base and
head. `exclusion` explains why a PR is outside single-change intake.
`ci` is GitHub's aggregate head status. `review` and `checks` apply the
same evidence rules used during admission. `classicStatuses` identifies
matching names reported as commit statuses. `missingEvidence` also
includes pending, ambiguous and incomplete results. `wouldPass` covers
only these metadata checks and direct parentage. The sampler records
the protected branch tip as `main`. A PR whose advertised base differs
is `stale-base`. With a matching base, the head must have that tip as its
only parent to count as `direct-child`. Otherwise it `needs-preparation`.
The selector still compares the original PR inputs for diagnosis.
The separate `candidate` field records preparation against sampled `main`,
including the resulting tip and selected packages. The trial uses a
disposable bare Git repository that reads local objects and discards all
new objects after selection. A missing object or unsuccessful merge gives
`unavailable`. An overlapping recipe gives `recipe-overlap`.
The sampler reports `outside-scope` for unsupported
paths, modes or sizes and `changed-delta` when replay would alter the
reviewed changes. Both require manual review. A successful replay does
not transfer the original CI results to the prepared tip.
A sample cannot authorize a merge or establish reproducibility, recipe
test results or publication readiness.

For eligible PRs, `rpmTransaction` compares the classic status with its
linked Actions run. Grant Actions, Checks and Contents read access. It looks up a
run only for a single GitHub Actions bot status with an exact repository
run URL. It builds the API path from the numeric ID and never follows
the supplied URL. `correlated` means the run ID, repository, PR head,
CI workflow and trigger matched. Compare `state` with the run's `phase`
and `conclusion` separately. A run can include unrelated failures or
reruns. This comparison cannot prove which app posted the status and
never changes `checks` or `wouldPass`.

The `job` field checks the linked workflow's suite against the exact
head, run URL and GitHub Actions app ID. `exported` requires the successful
acceptance export job and a skipped failure reporter.
`failure-reported` means the reporter succeeded on a failed run.
Reruns and suites with more than 100 checks yield `incomplete`.
These observations do not verify the workflow contents or artifact bytes.

For a reported no-op, `dispatch-only` means the dispatcher succeeded
but the trial could not establish an empty selection. The trial matches
the run to the sampled PR, head and base, then checks the first attempt's
planner and dispatcher steps against the Actions check IDs. It requires
successful preflight and confirmation, with restore, planning, checkpoint
upload, download and wave dispatch skipped. Confirmation alone can also
mean reuse of an earlier transaction.

The sampler reads the head commit and requires the sampled base as its
only parent. It labels the result `empty-docs` when all changes are to
`README.md` or simple Markdown filenames directly under `docs/`.
Other paths yield `empty-preflight`. Renames, paginated diffs and diffs
of 100 or more files are inconclusive. These labels describe observed CI
behavior. They cannot replace running a trusted planner or grant admission.

For each eligible PR, `selection.packages` comes from the trusted Python
planner's initial selection on the exact Git trees. The sampler needs
Python 3 and local Git objects. Set `SHADOW_REPOSITORY` to a trusted local
repository if those objects live elsewhere. Keep the sampler and selector
at their original relative paths when copying them for a trial. The
selector ignores working files and reads no code from the PR as executable
input. It never fetches missing objects.

`selection.comparison` compares empty versus nonempty selection with
observed CI preflight or wave activity. A failed wave still counts as
work. `inconclusive` means CI did not establish either path. Missing
objects, non-direct ancestry and selector errors yield `unavailable`.
Investigate differences before cutover. Test-only edits and mandatory
repairs can change the eventual plan. Agreement does not establish the
exact wave membership, dependency closure or build success.

For correlated RPM statuses the trial also runs the one-PR admission
query with the optional workflow policy. `workflowChecks` reports the
combined check verdict under that policy. `workflowReadMs` measures the
GitHub read only. Neither changes `checks`, `review` or `wouldPass`.
The two reads can observe different moments. A changed head aborts the
sample.

The sampler stops on more than 40 combined workflow and commit lookups,
failed requests, GraphQL errors, duplicate PRs,
inconsistent head IDs or more than 200 PRs. No partial report is emitted.
Each page is a separate observation. A missing interval is a monitoring
gap. For recurring trials, run a fixed copy under a time-limited local
timer and inspect failed invocations in its journal. The repository
does not install a scheduler or start a production workflow.

## Try it

Use Node 26 in this directory.

```sh
npm ci
npm run check
npm test
npm run bundle
```

The tests run the Workers in workerd with local SQLite and R2. They generate
temporary key pairs. Git transport tests use disposable local repositories.
Only the test bundle exposes internal methods over HTTP. The bundle command does a dry run.

## Preview GitHub pull requests

The [production intake](intake-production.jsonc) subscribes to pull request
events for `rsturla/eternal-os`. Its public endpoint accepts signed events
at `/github`. Give it its own webhook secret and a fine-grained token
with pull request read access for this repository. An unauthenticated
GitHub read from shared Worker egress can exhaust the public quota.
Verify the webhook ping returns 204 and a PR delivery returns 202,
then check the private preview result or terminal `pr-preview` log.
The production intake has no build queue or writer binding. To stop
new events, disable this webhook in the repository settings.

The default intake configuration has no build queue, writer, signing or
publishing bindings.
Keep it private during setup. The checked-in [configuration](intake.jsonc)
has no public route. Configure a dedicated webhook secret
(`GITHUB_WEBHOOK_SECRET`) and a repository-scoped token with pull request
read access (`GITHUB_READ_TOKEN`). Set `GITHUB_REPOSITORY` to `owner/name`,
`GITHUB_REPOSITORY_ID` to its numeric ID as a string, `GITHUB_BRANCH` to the
target branch and `POLICY` to the installed policy's SHA-256 digest.
Supply these four non-secret values as Wrangler deployment variables.
Invalid configuration prevents the preview from accepting work. A policy
change starts a separate set of previews. Old objects are retained.

The only HTTP endpoint is `POST /github`. Use JSON pull request events.
A 202 acknowledges durable receipt. An alarm reads the latest PR from
GitHub, so an old notification cannot supply an old commit for a build.
The private `PreviewReader.status(pr)` binding returns the last preview
for that PR. Only a ready preview supplies a change.

GitHub signs the body. Delivery IDs and event headers carry no proof of
freshness. Each PR keeps the last 100 distinct body digests. Replaying an
older body after eviction can trigger a fresh read. Each accepted delivery
advances a local version so an earlier read cannot replace newer state.

Network failures, HTTP 408 and server errors retry after 1, 5 and 30 seconds.
Denied access, other permanent errors and exhausted retries produce
`failed`. Cloudflare [retries uncaught alarm failures](https://developers.cloudflare.com/durable-objects/api/alarms/)
up to six times. If an alarm still cannot save a result, the reader reports
`failed` five minutes after receipt. A late read cannot restore that preview.
Check the token, API quota and repository settings. A new distinct
delivery starts another read. Replaying a recent identical body has no effect.

A ready preview describes an open, non-draft, single-commit PR from the
same repository targeting the configured branch. It does not establish
approval or prove that the head is a direct child of the current base.
Only the local rehearsal passes a preview to the coordinator. Before live
admission, prepare and validate the exact commit chain, check for missed
events and recheck approvals. No webhook route is deployed by this test.

### Build a preview locally

Run the RPM rehearsal below to exercise the optional `PREVIEW_BUILDS`
queue. In this test a signed webhook triggers the GitHub read and the
ready preview sends its version and change to a local Cloudflare Queue.
A test consumer forwards each message to the native runner. The runner
compares it with the private `PreviewReader.buildRequest(pr)` before and
after packaging. A new delivery supersedes the previous version even if
the PR head stays the same. Closing the PR clears the current request.

The preview object saves the pending dispatch and its alarm together.
If sending fails, it retries after 1, 5 and 30 seconds without another
GitHub read. After the last failure it logs `preview-dispatch-failed`.
A `ready` preview alone does not prove a build ran.

Each runner serves one repository and branch. Concurrent duplicates share
one build. The runner keeps the last 64 successful results in memory and
rechecks the preview before returning a cached result. A new version can
rebuild the same head. The test consumer disables automatic redelivery
so a build failure fails the rehearsal immediately. Storage errors during
dispatch log `preview-dispatch-error` and rely on platform alarm retries.
Exhausting those retries can leave a dispatch pending.

The test runner accepts only the exact commit created by the rehearsal. It
reports input and RPM digests and has no writer, signer or publisher.
A preview is advisory. A missed webhook can leave it stale. Never use
its output as admission evidence or run arbitrary PR recipes on this host.
The test removes the RPM when it finishes.

The default sandbox deployment has no queue binding. The release runner
below can reuse work across restarts on the same host. Optional R2
replication lets a different host retrieve the exact RPM.

### Stage and verify one sandbox PR

Use `intake-sandbox.jsonc` only for the dedicated staging account. Its
public endpoint accepts signed webhook requests. It has no writer,
publisher, artifact storage or GitHub App key. Keep the sandbox's own
`GITHUB_WEBHOOK_SECRET` and read-only `GITHUB_READ_TOKEN` installed.
Configure the webhook for the Worker's `/github` path. On first setup,
create the queue, its HTTP consumer and two private R2 buckets.

```sh
npx wrangler queues create eternal-preview-sandbox
npx wrangler queues consumer http add eternal-preview-sandbox --batch-size 1 --visibility-timeout-secs 60
npx wrangler r2 bucket create eternal-preview-sandbox
npx wrangler r2 bucket create eternal-preview-sandbox-mirror
```

Set the repository, numeric ID and policy digest for the deployment.
The target branch in this configuration is `staging/basesystem`.

```sh
npx wrangler deploy --no-autoconfig -c intake-sandbox.jsonc \
  --var "GITHUB_REPOSITORY:${GITHUB_REPOSITORY:?}" \
  --var "GITHUB_REPOSITORY_ID:${GITHUB_REPOSITORY_ID:?}" \
  --var "POLICY:${POLICY:?}"
```

On the native host, set the release runner pins, queue credentials,
R2 variables, private receipt key and pinned public key described below.
Run `npm run stage-preview` for one open PR. It checks the key pair before
pulling, packages the pinned release change and acknowledges the message
after reading back both replicas. A second process starts with an empty
store and no queue token or receipt key path for signing. It uses the same
host and R2 credentials, so this rehearsal does not establish independent
operator permissions.

The verifier checks the live PR before and after the rebuild and recipe
tests. Only `preview-verified` indicates success. If verification fails
after acknowledgement, the replicas remain available for diagnosis.
`npm run verify-preview` can repeat the artifact check without another
delivery. It does not check whether the PR is still eligible. Neither
command admits changes, moves a Git branch or publishes a release.

### Check that an unapproved staging PR cannot publish

Run `npm run check-admission` against an open, single-commit sandbox PR
with no approval after `stage-preview` has stored both copies. Supply the
same repository, branch, PR number, base, head, fixture and policy pins.
Set `GITHUB_REPOSITORY_NODE_ID` to the repository's GraphQL ID and use
a `GITHUB_READ_TOKEN` with contents and PR read access. The runner needs
the preview R2 settings with read access to both buckets, the pinned
`PREVIEW_PUBLIC_KEY_FILE` and the same native test setup. It needs no
queue token, builder private key or GitHub App key.

The command restores into an empty directory, rebuilds the RPM, runs
the recipe tests and stages the indexed repository locally. It checks
the live PR before and after verification. GitHub supplies the branch
and approval decision. The Git Worker receives a dummy credential.
The host forwards only the two expected GraphQL queries. Any attempt
to update a ref fails the rehearsal, even if the PR becomes approved.
This probe uses an empty required-check list to isolate review policy.

The writer, validator, Git Worker and publisher run locally with temporary
keys and storage. The command reports `unapproved-release-blocked` only
after an explicit rejection, queue cleanup, evidence comparison and a
publisher tick that leaves the channel empty. A timeout or an unavailable
GitHub response fails the check. A successful run still leaves live App
authorization, approved landing and channel publication to be tested.

### Verify a staging delivery

Use a dedicated sandbox Worker and a separate deployment configuration.
Expose only its signed webhook handler. Keep the preview reader private.
Subscribe the sandbox repository to pull request events with JSON delivery,
TLS verification and the sandbox Worker's dedicated webhook secret.
Check for a successful ping (HTTP 204) first. If a new route returns
[Cloudflare error 1042](https://developers.cloudflare.com/workers/observability/errors/),
verify the route, allow time for propagation and redeliver failed events.
The Worker cannot retry a notification that never reached it.

Test one PR at a time. The tail reports the local version for a PR, not a
GitHub delivery ID. Missing logs are inconclusive. If no result appears
within five minutes, check the private reader before drawing conclusions.

1. Confirm an unsigned POST with a valid delivery UUID receives HTTP 401.
2. Open or reopen a single-commit test PR in the sandbox. Check for HTTP 202
   in GitHub deliveries and a matching `pr-preview` event with state `ready`
   in the Worker tail. A successful delivery alone only confirms receipt.
3. Close the PR. Verify a later version of the same PR reports `ignored`
   and the target branch has not moved.

The Worker logs only the event name, PR number, local version and result
after saving the result. Use the private reader for authoritative status
if the log is missing. A deadline that expires without a completed write
can yield a failed status without a log entry.

### Trigger a trusted RPM smoke build from the sandbox

Use a fresh, dedicated [HTTP pull queue](https://developers.cloudflare.com/queues/configuration/pull-consumers/)
and the pinned rpmx setup below. Add this producer only to the sandbox
intake configuration and deploy it with the existing sandbox secrets.

```json
{
  "queues": {
    "producers": [{ "binding": "PREVIEW_BUILDS", "queue": "<sandbox-queue>" }]
  }
}
```

On a trusted host, configure the following environment for `npm run sandbox`.

- Match the intake's repository, numeric ID, branch and policy variables.
  Supply a local `GITHUB_READ_TOKEN` with PR read access.
- Set `CLOUDFLARE_ACCOUNT_ID`, `PREVIEW_QUEUE_ID` and a private
  `CLOUDFLARE_API_TOKEN` with queue pull and acknowledgement access.
- Pin `SANDBOX_PR`, `SANDBOX_PARENT` and `SANDBOX_HEAD` to the expected
  PR number and exact base and head commit IDs. Pin `FIXTURE_COMMIT`
  to a reviewed commit in this checkout containing the basesystem recipe.

Start the command, then reopen the pinned PR. The runner polls for up to
two minutes. It checks the PR directly with GitHub before and after the
build. It cannot verify the intake object's local version, so an older
message with identical inputs can trigger the same smoke build. The default
`SANDBOX_MODE=fixture` uses the PR as a trigger and packages the pinned
local recipe. To build the PR recipe, use the release mode below.
Packaging runs without network access or inherited API credentials.
In fixture mode the runner removes the temporary RPM. Release mode saves
the verified RPM as described below. Both modes print the fixture commit
and digests before requesting acknowledgement. Cloudflare can omit the
[acknowledgement counts](https://developers.cloudflare.com/api/resources/queues/subresources/messages/methods/ack/).
When present, they must report one acknowledgement and zero retries.
A build or recheck failure skips the acknowledgement request.
The smoke build uses a 60-second lease. If the runner stops or the
acknowledgement fails, redelivery can repeat a successful build. Check
the queue and rerun the command after fixing the error. The sandbox
runner cannot sign, merge or publish.

Close the PR and confirm the target branch stayed unchanged. Remove the
producer from the sandbox deployment before deleting the temporary queue.

### Build a basesystem release bump from a PR

Use the same dedicated sandbox queue and pins. Set `PREVIEW_STORE` to an
absolute path on persistent local disk, outside the checkout and scratch
directories. Use a private directory owned by the runner account. Set
`SANDBOX_MODE=release` and grant the runner's local GitHub token read
access to repository contents as well as pull requests. On a cache miss,
the runner fetches `refs/pull/<number>/head`
into a temporary bare repository. The head must match the pin and have
the expected base as its only parent. The only allowed edit is incrementing
the release by one in `packages/basesystem/package.yaml`. The recipe at
`SANDBOX_PARENT` must match the trusted fixture byte for byte.

The candidate supplies just the verified recipe. The pinned local commit
supplies the profile and license. The runner stages the license itself.
The release check compares the complete recipe except for the increment.
Git fetches and unpacks objects on the host before validation. The fetch
has a 20-second timeout and no separate byte limit. Host RPM and cpio
tools check the package identity and license before cleanup. The preview
packages staged files. Recipe tests run during independent verification.

### Reuse a verified release build

The runner saves the RPM and validation record together after the second
PR read and before it acknowledges the queue message. The record binds
the repository ID, branch, PR number, base, head, policy, fixture commit
and pinned rpmx binary digest to the input and RPM digests. A new process
on the same host can reuse an exact match. It rechecks the PR on each
side of the lookup. A miss starts a build. Corruption or a conflicting
write stops the run. Investigate the entry before removing it.

The staged build uses rpmx's default build test settings and applies
the recipe's `0644` license mode independently of the runner's umask.
The input digest includes that mode. Regenerate older previews under a
new policy digest so their immutable records remain available for audit.

The local admission rehearsal uses the stored RPM only for an exact
single-change candidate. It recomputes the input digest, checks the RPM
bytes, and requests new proofs for each attempt. Stored builds contain
no approvals or signing keys. A failed approval check still blocks
publication.

The local store trusts its filesystem and writer. Keep other users and
untrusted builds out. It has no automatic collection or protection against
a malicious writer replacing both files.

### Replicate a release preview to R2

Replication is optional. Leave all `PREVIEW_R2_*` variables unset for local
storage only. For a release preview, set all four variables together.

- Set `PREVIEW_R2_PRIMARY` and `PREVIEW_R2_MIRROR` to distinct private
  bucket names in `CLOUDFLARE_ACCOUNT_ID`. Use dedicated artifact buckets
  separate from the validator's landing records.
- Supply `PREVIEW_R2_ACCESS_KEY_ID` and `PREVIEW_R2_SECRET_ACCESS_KEY`
  as runner secrets. Scope the R2 S3 credentials to read and write objects
  in those two buckets only.

For replication, give the builder a dedicated Ed25519 key. Set
`PREVIEW_SIGNING_KEY_FILE` to the absolute path of an unencrypted PKCS#8
PEM file with mode 0600 outside the checkout. Provision the corresponding
SPKI public key independently on the reader. Keep the private key on the
builder. The signed receipt binds the build key, input digest, RPM digest
and filename. It records immutable content and has no expiry. It grants
no approval. Redelivery with the same key and inputs reproduces the same
signature. Use fresh buckets or a new policy digest when rotating keys to
avoid conflicts with existing receipts.

The runner puts the manifest, signature and base64 RPM in one JSON object
under `previews/release-v2/<build-key-hash>.json` in each bucket. Readers
ignore the old unsigned v1 objects. Replicate again to sign a preview. The
2 MiB limit includes the encoded bytes and manifest. The runner uses
[conditional writes](https://developers.cloudflare.com/r2/api/s3/api/)
and compares each stored copy byte for byte, primary first. Reads request
uncompressed bytes so the verifier can check the length before reading
the body. Only then can
it report `replicated: true` and request queue acknowledgement. A failure
leaves the local build available. Redelivery can complete a partial upload
with the same bytes. Investigate conflicts before changing stored objects.
The four S3 calls share the queue lease with the build and GitHub reads.
A slow run can lose its lease and receive a duplicate delivery.

On a second trusted host, use the same pinned rpmx binary and set
`GITHUB_REPOSITORY_ID`, `GITHUB_BRANCH`, `POLICY`, `SANDBOX_PR`,
`SANDBOX_PARENT`, `SANDBOX_HEAD` and `FIXTURE_COMMIT` to the original
values. Use the same account and buckets with **read-only** R2 credentials.
Set `PREVIEW_STORE` to a private absolute directory and
`PREVIEW_PUBLIC_KEY_FILE` to the absolute path of the pinned public key.
Optionally set `PREVIEW_SNAPSHOT` to require a specific SHA-256 digest as
an extra check.

- `npm run restore-preview` verifies both copies, the signature, the input
  pins and the RPM bytes. It saves the RPM locally and prints its path
  and digests. This command needs no GitHub or queue access.
- `npm run verify-preview` also fetches the pinned PR into a fresh bare
  repository. Supply `GITHUB_REPOSITORY` and a `GITHUB_READ_TOKEN` with
  read access to contents. The verifier checks the release change against
  the trusted fixture in its own checkout, rebuilds in fresh Bubblewrap
  scratch space and compares the filename, both digests and every byte.
  After an exact match, `scripts/accept-rpms.py` runs the required package
  and output tests declared by the verified recipe against the rebuilt RPM.
  Missing, failed or non-native results block `preview-verified` and
  admission. A restored file can survive failed verification. Its presence
  alone cannot authorize admission.

The admission rehearsal runs the same verification for every attempt
before signing. Both runners use the same pinned tool and recipe. This
checks reproducibility and still relies on the trusted toolchain. Production
needs separate hosts, independent admission signers and a retention policy.

## Prepare a single change on the queue base

A native coordinator with a trusted Git object store can supply
`prepare: async (base, head) => prepareCandidate(repo, base, head)`
to `runChange`. Use a dedicated repository with the full histories of
the reviewed head and queue base, Git supporting `merge-tree --write-tree`,
and no untrusted config, attributes drivers or hooks. A shallow preview
fetch alone may lack the merge base. The caller must keep the prepared
object available to the builder and verifier throughout the attempt.

For the initial cutover, use the trusted preparer for **every** automated
candidate, including direct children. It accepts up to 100 regular file
changes under `packages/<name>/`, in `README.md` or in Markdown files
with simple names directly under `docs/`. Keep other changes, including
workflows, shared scripts and build tooling, on the existing review path.
The Git Worker relies on trusted preparation and independent verification
for this policy. Its approval query alone cannot enforce the file scope.

A direct child keeps its ID. For a behind branch the preparer requires
exactly one commit after the common ancestor. It rejects overlapping
recipe changes, merge conflicts and empty results. Even when Git merges
cleanly, the diff against the queue base must match the reviewed diff
against the original parent byte for byte, including paths, old and new
blob IDs and modes. This prevents a renamed file or a concurrent edit
from changing what gets staged. The preparer creates a commit
with only the current queue base as parent, retaining the original author
and message with a fixed pipeline committer and the author timestamp.
The PR branch stays unchanged. If the idle queue advances during preparation,
the coordinator recomputes once before reservation. Further movement is
fenced by the queue version. No uncertain send is retried.

Review checks use the original PR head. Build, verification, landing and
publication use the prepared commit. The signed admission covers both.
A preview of the old head cannot certify a different tip. The existing
sandbox receipt probe still accepts only direct children. A rewritten
commit may leave its PR open after landing.

### Make a candidate available to the Git Worker

Use the native [GitHub preparer](src/github-candidate.ts) in a trusted
runner before reserving the attempt. The read-only sampler continues
to use local preparation only.

```ts
const prepare = githubPreparer(repo, { repositoryId, nodeId, token });
const resolveRpmRun = githubRpmRun(readToken);
await runChange(change, { ...services, prepare, resolveRpmRun });
```

Pin the numeric repository ID and GraphQL node ID together. Give the
runner a short-lived, single-repository contents-write token with no
bypass of the protected branch. Keep the token out of build processes.
The runner checks the original commit, parent and tree through GraphQL.
A direct child needs no upload. Otherwise it posts a tree delta and
single-parent commit to the Git database, compares both IDs with local
Git, and reads back the exact commit, parent and tree by repository
node ID. It never creates or updates a ref. Only the separate landing
step advances the branch.

This path supports up to 100 changed regular files with UTF-8 names.
It sends only reviewed blob IDs and deletions. A merge that creates new
file contents stops locally, before any GitHub request. Unsupported modes,
metadata normalization that changes the commit ID, and ambiguous
responses stop preparation before proposal. Unreferenced objects are
temporary. Keep the local inputs through confirmation and recheck
availability before a later attempt. The sandbox transport exercise
does not demonstrate production App permissions or independent review.

## Rehearse one RPM change

Pipeline CI runs the unit tests and bundle checks. Run this separate rehearsal
manually after changes to packaging, admission or publication.

Use Linux with Git, Python 3, Podman, rpm, rpm2cpio, cpio, Bubblewrap and unprivileged user
namespaces enabled. From the repository root, install the pinned rpmx with
Cargo and record the binary and revision as the CI setup action does.
Skip this installation if the CI cache is already available.

```sh
export RPMX_ROOT="$HOME/.local/share/rpmx"
./scripts/install-rpmx.sh --root "$RPMX_ROOT" --force
sha256sum .rpmx-revision "$RPMX_ROOT/bin/rpmx" > "$RPMX_ROOT/binary.sha256"
```

Run `npm run rehearse` in `services/pipeline`. It checks the local installation
record before starting and ignores other rpmx binaries on PATH. Set
`RPMX_ROOT` to choose a specific installation. Otherwise the script uses
`.work/rehearsal-rpmx` if present, then the CI cache. This guards
against accidental version drift and assumes a trusted installation. Bubblewrap
isolates both rpmx packaging and repository indexing from the network,
checkout, host home and credentials. Each command has a 15-second limit.
This leaves time for Git and GitHub calls during the 60-second preview
lease. Repository indexing runs only in the local publication rehearsal.

Recipe tests run outside the preview lease. The verifier uses the pinned
rpmx with the Bubblewrap runner and `profiles/eternal.profile.yaml` to
resolve test dependencies. For a local rehearsal, set `RPMX_TEST_PROFILE`
to the absolute path of a trusted profile pointing at a prepared local
RPM repository. Unlike packaging, dependency resolution may need network
access. The verifier discards temporary test reports with its scratch files.

The rehearsal bumps the release in a temporary Git repository, submits
a signed PR event and packages the trusted license with the verified
candidate recipe. It deletes the original cache and restores the RPM
and signed receipt from two local Miniflare R2 buckets. A fresh rebuild
must match and pass the recipe tests. The native indexer then prepares
the repository, stages its files privately with the
publisher and deletes its local output. The coordinator signs the attempt
with two temporary keys. The validator, writer, Git Worker and publisher
run in workerd. GitHub token issuance and reviews are simulated. The only
Git update is to the temporary branch.

Three runs check immediate publication, a missed notification and a late
withdrawal. The missed-notification run withholds approval at the first
publication check, then restores it and invokes the scheduled event.
The release must appear exactly once. The late-withdrawal run freezes the
queue during push confirmation. Both signed landing records remain in R2
and the scheduled event leaves the channel unchanged.

The two build-only tests exercise automatic dispatch and the release
runner separately. The latter fetches a disposable PR ref and checks
that the release bump changes both the input digest and the RPM digest.
It checks the packaged release number and the order of GitHub reads,
packaging and acknowledgement. A second Node process repeats the preview
with the build callback disabled. It must return the same digest. The
test also checks that corrupted RPMs and stale PRs cannot be reused.
Neither test needs a live queue.

A negative test presents an untrusted signature, then a valid builder signature
over the previous release. Both attempts must stop before admission signing
and leave the test branch unchanged.

An empty license in a temporary fixture makes the recipe's `license` test
fail even when both builds match. Admission stops before staging the release.

The behind-branch test advances main with an unrelated file, prepares the
reviewed release bump on that base, builds it twice, runs the recipe
tests, and checks the published pointer against the new commit.

This exercises one prepared, single-commit change. The staged build skips
build-root provisioning. The local signers share a test process. Production still needs independent signers and isolated native
build scheduling.

## Publish the staged repository

The private [publisher](publisher.jsonc) is a staging implementation for one
basesystem RPM plus rpm-md files. It accepts up to 24 files and 256 KiB of
JSON including base64 data. The trusted native indexer supplies the complete
file list. It checks the RPM digest and creates the repository with rpmx.
The publisher checks the RPM against the writer's confirmed admission.
It trusts the indexer to supply complete and correct metadata.

Use a separate SQLite Durable Object per `CHANNEL`, two distinct private
release buckets, and a dedicated ES256 PKCS#8 signing key (`RELEASE_KEY`)
with its matching SPKI public key (`RELEASE_PUBLIC_KEY`). Only the trusted
release controller may bind the default publisher entrypoint. That binding
can publish, cancel and roll back. The publisher binds the writer's
read-only `ReleaseGate` entrypoint. It has no Git write or admission RPC.
The checked-in configuration has no public endpoint.

### Automatic publication

1. Before signing or sending Git, the coordinator calls
   `stage(attempt, snapshot, files)`. Each file has a relative `path` and
   base64 `body`. The publisher checks the RPM digest and saves the files
   privately in SQLite. It accepts identical retries and rejects conflicts.
   A failed handoff stops admission. Staging grants no authority to publish.
2. On confirmation the coordinator calls `reconcile()`. The publisher's
   one-minute cron runs the same check after missed notifications or
   interruptions. It skips idle channels and pending rollbacks. It asks the
   writer which attempt is confirmed and removes obsolete staged rows.
   Frozen or pending pushes block automatic selection. The latest confirmed
   attempt with matching files can supersede an older unfinished upload.
3. The writer checks the policy, approvals, required checks and exact Git
   tip. The publisher records the operation and expected generation, then
   writes each file under `releases/sha256/<digest>` with a create-only
   condition and reads both copies back. It signs and verifies the pointer
   and checks landing eligibility again. One transaction checks the
   operation and generation, advances the pointer, records history and
   clears the pending operation. The branch or reviews can still change
   between the final check and this separate transaction.

A new channel starts at generation 0. Read `status()` after an interrupted
call. The previous pointer remains visible until commit. If a check or
upload fails, the next scheduled event retries while the attempt remains
current. Monitor scheduled invocation failures. A persistent conflict or
denied review can keep the channel behind indefinitely. The scheduler
never rebuilds missing files, sends Git or recovers a frozen branch.

For manual intervention, `begin(expectedGeneration, attempt, files)` can
select a confirmed release with supplied files. `resume(operation)` retries
a pending switch or returns the latest completed operation's original
pointer. `cancel(operation)` discards that pending operation. Cancelling a
normal publication retires that attempt and older ones so cron cannot
recreate them. Uploaded objects remain intact.

### Read a published repository

Give a consumer a service binding to the publisher's named
`ReleaseReader` entrypoint. The consumer needs no bucket credentials or
publisher control binding. For example, add this entry to its `services`
array and adjust the service name for the deployment.

```json
{
  "binding": "RELEASES",
  "service": "eternal-pipeline-publisher-dev",
  "entrypoint": "ReleaseReader"
}
```

Use `pinRepository` from `src/channel.ts` once per transaction. Provision
the public key and channel independently. Supply the highest previously
accepted generation, or 1 for the initial read.

```ts
const release = await pinRepository(
  env.RELEASES, env.RELEASE_PUBLIC_KEY, env.CHANNEL, minimumGeneration,
);
const metadata = await release.file("repodata/repomd.xml");
```

Persist the highest verified generation across restarts and never decrease
it. Use the same reader for every path in `release.paths`. It checks the
signed pointer, rejects redirects and verifies downloaded bytes against
the pinned digests. A channel change during a download cannot mix generations.

The private binding accepts GET and HEAD. `/current` returns the signed
pointer with caching disabled. `/generations/<number>/<path>` serves only
files listed in that published generation. The Worker verifies the primary
copy before returning bytes and tries the mirror on failure. Unknown
generations and unlisted files return 404. If neither copy verifies, the
request returns 503. No public route is configured.

Historical generations remain readable after a rollback. Retain objects
while readers use them. The helper does not enforce a maximum pointer age
or revocation. Consumers with their own object reader can still use
`current()` and `pinRelease` directly.

### Roll back a channel

After an operator selects a known-good generation, call
`rollback(expectedGeneration, targetGeneration)`, then `resume(operation)`.
The publisher checks the historical signature and reads every retained
object from both buckets. Missing or corrupt copies block the switch.
Rolling back generation 2 to generation 1 creates generation 3 with the
files from generation 1. It leaves Git and installed systems unchanged.
Only an explicit resume can complete a rollback. Pause admission before
rollback. Pending rollback blocks new staging, and completion retires all
already staged attempts so a scheduled tick cannot undo the rollback.
This explicit recovery path uses signed history and bypasses the current
landing check. Operators must check for revocations before selecting the
target and plan a forward repair for upgraded clients.

The rehearsal uses local R2 and temporary signing keys. The channel
signature covers the pointer and file hashes. RPMs stay byte-for-byte
unchanged. Revocation enforcement, key rotation, retention and
production deployment remain open.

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
   different base branch, missing approval or unmet check blocks the batch.
5. Git checks ancestry and requires the branch to match the expected parent.
   After reading the tested tip from Git, the writer rechecks approvals and
   checks on the same frozen PR heads before confirming the landing. This
   second request is outside the dispatch deadline and delays the next push.
   Only this recheck accepts a PR GitHub has marked merged. Its head,
   approvals and checks must still match. A closed, unmerged PR fails.

## If a push fails

| Observation | Writer action |
| --- | --- |
| Deadline passed before the approval check, the tip diverged, or Git refused the update | Remove the attempt and its dependent suffix. Replan with new IDs and commit tips. |
| GitHub revoked an approval or the PR changed | Reject the batch and replan its successors. |
| Approval or Git preparation timed out, Git could not check ancestry, or credentials were unavailable (`unavailable`) | Clear only the intent. Restore Git access and retry admission with fresh checks. |
| Lost reply, interrupted writer or failed read | Keep the intent. Read the branch again without sending another push. |
| Tested tip observed and recheck passed | Confirm the landing and let the next attempt proceed. |
| Recheck unavailable | Keep the intent locked. Retry verification through `reconcile()`. |
| Recheck rejected | Freeze the branch. Preserve the attempt and observed tip for [operator recovery](#recover-a-frozen-landing). |
| Outcome uncertain and branch still points to the parent or another commit | Keep the branch locked for investigation. A delayed push could still arrive. |

A definite rejection takes precedence over a pending check elsewhere in
the batch, regardless of PR order. The check reads the latest approval or change request from up to 100 reviewers per PR. If more exist, the writer
rejects the batch for manual investigation. It never approves a partial list.

The queue arms a [Durable Object alarm](https://developers.cloudflare.com/durable-objects/api/alarms/)
before recording the push intent. If the writer stops or loses the reply,
the queue reads Git and rechecks approvals without the coordinator. It never
repeats the push. Retries start at one second and back off to one minute.
Confirmation or a freeze stops retries. A leftover alarm wakes once and
exits without contacting Git. An uncertain push stays locked and
retries indefinitely because a delayed push can still arrive. Alert the
operator after five minutes pending or immediately on a freeze. Configure
these alerts before deployment.

Inspect `writer.status().pending` for the attempt ID, age in milliseconds,
retry count and next retry time in Unix milliseconds. Call `reconcile()`
to run the same check immediately. A crash before dispatch can leave the
tip at the parent indefinitely. If the branch stays locked, pause dispatch
and publication and block Git writes. Alarms continue to check the tip.
To suspend automatic confirmation too, block the queue's access to the Git
adapter and let in-flight checks finish. Verify the ref history against
the signed landing records. Preserve the queue and Git logs. If the exact tip appears,
reconcile before resuming. Otherwise keep writes stopped. This slice has no
operator override for a divergent branch or an unresolved send.

## Recover a frozen landing

Use this procedure only when the tested commit already landed and the
post-push check rejected it. For an uncertain push use `reconcile()`.
Recovery never writes to Git.

1. Pause dispatch and publication. Read `writer.status()`. Compare the
   frozen attempt and tip with the signed landing records, the installed
   policy and the branch on GitHub. Investigate the rejection and restore
   the required approvals and checks on the original PR heads.
2. On a trusted operator host, review the exact state before signing.
   Configure the writer with the operator's ES256 public key in PEM
   format as `RECOVERY_KEY`. Recovery requires three distinct public keys
   for review, verification and recovery. Without them it is disabled. Keep the
   private key separate from the writer, CI and both admission signers.
3. Use the operator helper with an ES256 private CryptoKey and the reviewed
   state. The scope and policy digest come from trusted configuration.
   Send the token over the private writer binding. Do not log the token.

```ts
import { signRecovery } from "./src/sign-recovery.ts";

const reviewedState = await writer.status();
// Check the frozen attempt, tip and version against the incident record.
const token = await signRecovery(
  operatorKey, scope, policy, reviewedState, operator, incidentReason,
);
await writer.recover(token);
const record = await writer.recoveryRecord(reviewedState.frozen.id);
```

Synchronize the operator clock with UTC. The writer rejects future issue
times. The authorization expires in five minutes. It covers one attempt, tip,
queue version and policy. The writer checks the original PR heads again
and reads Git. Only an exact match allows the writer to confirm the
landing, record the recovery and release the queue in one transaction.
Git and the queue cannot commit together. Keep the writer as the only
account allowed to update the branch so its tip cannot change between
the final read and the queue transaction.
The operator name is a claim by the key holder. Restrict access to the key
and retain the signing system's identity logs. The queue keeps recovery
records for its lifetime. Restrict the writer binding to trusted callers.

Record the attempt ID before signing. Export the successful recovery record,
including the original proposal, to the incident log before queue maintenance.
The audit lives only in the branch object. Refusals leave the queue unchanged.
Log refused requests in the operator system without storing the token.

If the response is lost, inspect the audit record and queue status before
taking further action. Resume dispatch only after confirming the recorded
tip. Keep publication paused until release checks pass. If the tip diverged
or the policy changed, leave the branch frozen for investigation. Never
delete queue storage to bypass a freeze.

## Workers-only Git transport experiment

The existing writer can use a private Git Worker through its `GIT` binding.
The experiment replaces the loopback host, Git CLI and tunnel for landing.
Keep the two transports separate. Never switch transports to retry a push
whose outcome is unknown.

1. Prepare candidate commits on GitHub **before validation**. Preserve each
   commit ID through testing and signing. The Worker cannot upload objects
   from a local Git repository. Verify the full ordered parent chain during
   preparation. A fast-forward alone cannot establish which changes were tested.
2. Check the frozen PR heads and required checks against the configured
   repository. Send one [`updateRefs` mutation](https://docs.github.com/en/graphql/reference/git#updaterefs)
   for the fixed branch. Set `beforeOid` to the tested parent, `afterOid`
   to the tested tip and `force` to false. Reject zero IDs because GitHub
   uses them for creation and deletion.
3. Read the branch back. Only the exact tip and fresh approvals can release
   the queue. Treat a lost reply as uncertain. The mutation's client ID
   correlates responses and provides no retry guarantee.

### Rehearse the Worker

Use `git-worker.jsonc` for the private development service. The development writer
configuration binds `GIT` to that Worker alongside `VALIDATOR`.
Keep both Workers private and give only the writer access.
Supply non-secret settings through Wrangler deployment variables.
Set the same `GIT_SECRET` on both Workers. Configure the Git Worker with
`GITHUB_REPOSITORY` (owner/name), `GITHUB_BRANCH`, the opaque GraphQL
`GITHUB_REPOSITORY_NODE_ID` and `REQUIRED_CHECKS` as described below.
Set `GITHUB_APP_CLIENT_ID`, `GITHUB_INSTALLATION_ID` and
`GITHUB_REPOSITORY_ID` on the Git Worker. The last two IDs are numeric.
The numeric repository ID scopes the installation token. The GraphQL node
ID pins the approval query and the update target. Verify both IDs against
the same repository before enabling admission.

Store the GitHub App PEM as the Git Worker secret `GITHUB_APP_PRIVATE_KEY`.
Keep it out of source control, the writer and the validator. Limit the App
installation to the sandbox and grant contents write plus read access to
pull requests, checks and statuses. The private key can mint tokens for
other installations of the same App, so use a dedicated staging App.

The [production Git configuration](git-production.jsonc) pins the existing
`eternal-os-build-staging` App installation to `rsturla/eternal-os` and
`main`. Keep its Worker private. Set a fresh `GIT_SECRET` and provision
`GITHUB_APP_PRIVATE_KEY` through Wrangler secrets. The App also needs
Actions read access for RPM evidence. Verify the installation grant and
compare the authenticated branch read with GitHub before binding the writer.
All active keys of this App can request the expanded permissions, including
the one on the old staging coordinator. Restrict staging deployment access
and retire unused keys when the coordinator is decommissioned.

Each authenticated Git request obtains one repository-scoped installation
token. A push uses the same token for the approval check and conditional
update. Token issuance counts against the two-second dispatch budget.
The Worker stores no tokens between requests. The v2 migration removes
the old Credential Durable Object and its cached tokens. Verify the Git
Worker has no cron triggers after upgrading.

If issuance fails or the token has 30 seconds or less remaining, a push
returns HTTP 200 with `unavailable` to confirm no write began. Reads and
verification return HTTP 503. Pending landings stay locked until the writer
can read and verify them again. Reconciliation never repeats the push.

Check the branch through the writer before admitting work and after
changing the App, installation or repository.

In the private sandbox, use a disposable branch and existing commits
A → B → C. Advance A to B. Try A to C again while the branch points to B.
This must fail even though C descends from B. Check a divergent commit
and a protected branch separately. Simulate losing a successful response
and confirm the exact tip with a read. Remove the temporary rule and branch.

GitHub returned HTTP 200 with a generic GraphQL error for a stale parent
in the rehearsal. Treat mutation errors as unknown. An unchanged or
unexpected tip can leave the queue locked indefinitely. Keep the writer
as the only branch updater. Follow [uncertain push handling](#if-a-push-fails).
A delayed write may still arrive. Signed recovery only applies to a frozen
landing after a failed recheck. It cannot clear an uncertain push.

Before rollout, prove safe recovery, App permissions, live token issuance,
API quota and dispatch latency under load. Keep the Node path available until then.

## GitHub adapter

The Node adapter runs separately from the Workers. Give it a trusted bare
repository with the tested commits already present. Run as the repository
owner with an operator-controlled Git executable, configuration, environment
and clock. Give the adapter a dedicated OS account and restrict its PATH
to trusted directories. Keep environment dumps out of logs. Never use a
checkout or Git configuration supplied by a PR. Allow URL rewrites only
in offline fixtures.

### Private staging host

Run the adapter and a dedicated Cloudflare Tunnel connector on the same
host. Keep port 8789 on loopback. Do not create a public hostname or
publish the port. The adapter trusts the writer to bind the proposed
commits to the approved PR heads. Anyone with the writer credential and
network access can act as the writer.

Install Node 26 and Git. From `services/pipeline`, run
`npm ci --omit=dev --ignore-scripts`. Configure the service manager with
these values from the private staging repository and its installed policy.

| Environment variable | Value |
| --- | --- |
| `GIT_DIR_PATH` | Absolute path to the trusted bare repository |
| `GITHUB_REPOSITORY`, `GIT_BRANCH` | Fixed sandbox owner/name and target branch |
| `REQUIRED_CHECKS` | JSON array such as `[{"name":"build","appId":12345}]` |
| `GITHUB_CLIENT_ID` | GitHub App client ID |
| `GITHUB_INSTALLATION_ID`, `GITHUB_REPOSITORY_ID` | Numeric installation and repository IDs |
| `GITHUB_PRIVATE_KEY_FILE` | Path to the unencrypted GitHub App PEM file on this host only |
| `GIT_SECRET_FILE` | Path to a separate writer credential containing 64 lowercase hex characters |

Generate the writer credential with `openssl rand -hex 32` redirected
into a new protected file under `umask 077`. Use absolute paths and
mode `0600` for both files. Restart the adapter after rotating either file.
Pause dispatch while changing the writer secret. Set `GIT_SECRET` with
`wrangler secret put GIT_SECRET --config <private-staging-config>` on the
staging writer only. Keep it out of the validator, builds and logs.

Before startup, run these checks as the adapter account. Require `true`
and the expected sandbox commit. The remote branch remains authoritative.

```sh
git --git-dir="$GIT_DIR_PATH" rev-parse --is-bare-repository
git --git-dir="$GIT_DIR_PATH" rev-parse --verify "refs/heads/$GIT_BRANCH"
```

Run `npm run adapter` under supervision. Delay restarts by at least five
seconds and alert after five failed starts in a minute. Require HTTP 401
from the following unauthenticated request. A connection error fails the test.

```sh
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8789/read
```

### Connect the staging writer

Create a dedicated [Cloudflare Tunnel](https://developers.cloudflare.com/workers-vpc/get-started/)
in the staging account. Install `cloudflared` on the adapter host. Store
the tunnel token separately in a connector-only file. Supervise
`cloudflared tunnel run --token-file <token-file>` and verify that the
connector registers. In Zero Trust, check that the tunnel has no public
hostname, Access application or unrelated network routes.

Create a [Workers VPC service](https://developers.cloudflare.com/workers-vpc/get-started/)
for that tunnel targeting `127.0.0.1` on HTTP port `8789`. The local
HTTP hop must stay on this host. The transport maps the three allowed
paths to an internal HTTPS request object for the Git handler. This
conversion performs no network request. Bind only the staging writer to that
service. Remove the `GIT` entry from `services` and add this field to a private copy of the writer configuration,
using the actual service ID. Keep public routes and previews disabled.

```json
{ "vpc_services": [{ "binding": "GIT", "service_id": "<staging service ID>" }] }
```

Check that an unrelated service cannot read the branch. Check that the
writer can initialize from the sandbox tip. Stop before admitting real PRs
until the remaining [deployment checks](#deployment-checks) pass.

Load `requiredChecks` from the installed policy for this branch. Match
each check run by name and numeric GitHub App ID. Use `appId: null` only
for a classic status context where trusting the name alone is acceptable.
An explicit empty list disables check requirements. The handler does not
discover branch rules automatically. Every configured check must succeed
on every PR head. Missing, ambiguous or incomplete results block dispatch.
The query reads up to 100 check contexts per PR.

The Node adapter uses the same per-request installation tokens as the
Git Worker. The token request times out after ten seconds. Verify an
authenticated read before admission because startup only checks local
configuration and secret files.

The App requests contents write access and read access to pull requests,
checks and commit statuses for one repository. Exclude
workflow changes from admission until a separate policy covers them.

The adapter checks ancestry locally. GitHub must still match the exact
expected parent when it updates the ref. A lost response requires a fresh
remote read. The dispatch deadline does not bound the time GitHub takes to
reply. Keep force pushes and deletion blocked even for the writer App.

## Verify the production writer connection

[Production writer](writer-production.jsonc) uses `active` mode for prepared direct landings.
Use the private `branchTip()` RPC to compare GitHub's main tip with the
writer's authenticated read. This call leaves queue storage untouched.
There is no public route. Keep the Git Worker service binding and shared
secret exclusive to the writer.

Only `WRITER_MODE=active` enables queue access through the writer. A missing
or invalid value blocks initialization and admission. Changing the mode
cannot cancel an update already sent. Keep the queue under observation
until all pending updates settle. Before the first admission, wait for the coordinator and GitHub to agree
on main with no unpublished work. Call the private `initialize()` once,
then check `status().base` against both sources. Never reset an existing
queue during deployment.

### Validate a prepared production release

Deploy the Git Worker, then the private review and verifier Workers.
Each signer needs its own ES256 PKCS8 secret `SIGNING_KEY`. Install only
their SPKI public keys as `REVIEW_KEY` and `VERIFIER_KEY` on the validator
and writer. Keep the public keys with the deployment records. Deploy
the validator with both private record buckets, then the writer and
the confirmation Worker. Call the validator's private `checkBindings()`
to verify the role, scope, policy, key fingerprints and both bucket reads.

The production Git and confirmation Workers read the integration record
through the `PREPARATIONS` service binding. Both issue a fixed GET to the
coordinator. Keep the production coordinator available while this path
uses its preparation records.

In observe mode, call the writer's private
`rehearsePrepared(pr, head, rpmRun)` after the controller reports readiness.
The writer reads main before and after signature verification. A moving
base fails the rehearsal. Both signers use a separate rehearsal audience.
The validator returns the root and snapshot digests. It never stages these
signatures or reserves a queue position.

### Automatic admission

The production writer runs once a minute. It reads the preparation
record through the private Git Worker. It skips unpublished generations
and stale bases. Each tick considers at most three ready entries in
rotation and selects at most one. In `observe` mode the writer rehearses
the signatures. It cannot stage records or push. The event
`automatic-admission` records the PR, head, RPM run and outcome.

In `active` mode the scheduler requires an explicit request. For a linear
series based on the current main tip, p5 (GitHub user ID 46304672)
can leave a new PR comment containing only `/land`. For a branch in this
repository, the writer checks GitHub's most recent branch activity. The
update must point to the prepared head and predate the comment. A push
or rebase after the comment requires a new command. If GitHub cannot
confirm the order, including events in the same second, the writer skips
the request. To specify the head directly, use `/land <full-head-sha>`
with the 40 lowercase hexadecimal characters of the commit ID.

The comment must be the latest PR comment, unedited, less than 30 minutes
old, and from an owner, member or collaborator. GitHub auto-merge and
merge queue entries exclude the PR. Another comment withdraws the
request while it remains the latest. Deleting that newer comment can
expose the previous command again. Delete the command itself to revoke
it. The review signer checks again before signing. A change after that
check cannot cancel an in-flight push.

The App has exceptions for the PR and merge queue requirements. The four
required checks still apply. These exceptions cover all App keys, including
the key available to staging. Do not add other rules to the queue ruleset
without reviewing the exception.

After GitHub lands a change, the scheduler can adopt the coordinator's
published base for the next selected request. It requires an idle queue,
an unchanged queue version and the exact same tip from GitHub. This
preserves attempt numbers and clears the old publication receipt. It
does not create a receipt for the external merge.

A pending or frozen intent stops
new admissions. A definite pre-dispatch outage discards the automatic
proposal so the next tick can collect fresh evidence. If a crash leaves
an unsent proposal in the queue, inspect it before invalidating it.

The scheduler calls `landPrepared(pr, head, rpmRun, commits)` after activation.
The writer chooses the attempt and current base. Both signers
read the trusted preparation record through the Git Worker's read-only
evidence entrypoint. The review check validates the PR and its four
required checks. The verifier compares the original commit, preparation
parents, tree, workflows, release artifact and sealed input digests.
The existing queue controller still verifies the RPM bytes and both
architectures. Missing or stale preparation blocks signing. Direct
landing accepts one PR with 1 to 128 commits. The scheduler reads the
ordered commits from GitHub. The verifier independently checks each
parent link from the published base to the tested head. Both signatures
cover the full list. Only the final commit can receive a release receipt.
Keep branches with merge commits on the GitHub queue.
Deploy the receipt Worker first, then the Git Worker and finally the writer.

The controller accepts changes under `packages/` and `services/pipeline/`,
`services/coordinator/src/`, `services/coordinator/test/`, Markdown under
`docs/`, and the top-level README. Separate PR workflows test the Workers.
Landing a change does not deploy a Worker.

For infrastructure changes, the controller uses the PR's own successful
CI run with an empty RPM transaction and successful lint. It creates no
rebuild ref and dispatches no workflow from the proposed tree. The verifier
checks the run against the signed head and verifies the exact tree on
current main. Release requires a writer receipt for that head before it
can skip publication. Split package and rpmx revision changes from
infrastructure changes. Keep the GitHub queue available for RPM toolchain
changes until they have an equivalent preparation path.

### Refresh a branch behind main

For a PR with a current, accepted preparation, `/land` can
request a rebase if main has advanced. The scheduler checks each link
from the common ancestor to the old head. It accepts only a linear series
in this repository. Conflicting changes need manual resolution. The
updater excludes main, release branches, CI and GitHub queue refs, and
branches with a branch protection rule. GitHub also enforces rulesets.

Deploy the Git Worker before the writer. Bind `UPDATER` only to the writer.
The App installation needs Pull requests and Contents write access. Only
the private `BranchUpdater` asks for both permissions on its token.
The scheduler records the comment ID before calling the updater. The
updater checks the command, PR, base and head again and requests
`updatePullRequestBranch` with `REBASE` and the expected head ID.
GitHub chooses the current base at execution time. A concurrent main
update can require another preparation.

A successful response logs `branch-refresh`. Check the actual PR head
before proceeding. If the response is lost or GitHub refuses the update,
inspect the branch and workflow before issuing a new command. The writer
never repeats a refresh for the same comment. No landing attempt or
release receipt is created by this operation. Wait for all four checks
and a fresh preparation before posting `/land` for the new SHA.

The validator archives each accepted proof under
`landings/<scope>/<commit>/<attempt>` in both buckets. Use the attempt ID
when inspecting a retry. Older records at the commit path stay intact.

The confirmation Worker accepts only GitHub Actions identities from the
main queue and release workflows. The token audience binds the PR and
commit. For a direct landing without a merge-group marker, the workflow
must match the complete preparation against the current confirmed writer
record. A missing confirmation stops publication. Investigate pending or
frozen attempts before retrying Release. No receipt permits a branch update.

## Before deployment

### Match production review policy

Set `REQUIRED_APPROVALS` to `"0"` on the private Git Worker only for
`rsturla/eternal-os` on `main`. The default is one independent human
approval on the exact reviewed head. Zero requires all four checks from
GitHub Actions App 15368, including Commits, Lint / Lint, RPM freshness
and RPM transaction. Configure RPM transaction as described below.
Explicit change requests, incomplete review evidence and a GitHub
decision requiring review still block landing. The branch audit flags
drift away from this policy. The read-only sampler uses zero when the
four required check identities match. Signed build evidence remains
mandatory for all admissions.

### Trial an app-owned RPM workflow check

The private Git Worker supports an opt-in alternative for the classic
status on `rsturla/eternal-os` main. Keep all other required checks.
The RPM entry in `REQUIRED_CHECKS` is
`{"name":"RPM transaction","appId":15368,"evidence":"rpm-workflow"}`.
The App needs Actions read access. Set the string variable
`GITHUB_ACTIONS_READ` to `true` to request that permission on each token.
Neither setting is enabled by default.

The status selects a run. The decision requires a matching GitHub
Actions suite on the exact head, workflow ID 410486119, the original
PR number and a single status from the Actions bot. The suite must
have finished on its first attempt without a newer or pending CI run.
Success requires the export and status steps or the empty preflight
and confirmation steps with planning and dispatch skipped. A matching
failed wave with a successful failure reporter rejects the change.
Missing or ambiguous evidence blocks admission. This path supports one
PR per admission, up to 16 Actions suites and 24 steps per queried job.

For this policy, supply `githubRpmRun(readToken)` from
[src/approvals.ts](src/approvals.ts) as the coordinator's `resolveRpmRun`.
Use a token with Actions, pull requests, checks and status read access.
Before reservation, the resolver verifies the workflow on the original
open PR. Both admission signatures bind its numeric run ID in
`heads[].rpmRun`. Admission independently checks the same run, head
and PR association. The writer retains this evidence across restarts.

GitHub can return an empty PR list on a workflow suite after merge.
Confirmation accepts that specific case only when GitHub reports the
PR merged and the signed run still passes on the exact head. A different
run, a conflicting association or partial evidence blocks confirmation.
The same rule applies to publication and recovery. Drain older pending
attempts before enabling the policy. An attempt without a signed run
cannot confirm under this policy.

This verifies independent job evidence. GitHub still does not expose
the classic status's posting App ID here. It also does not establish
the integrity of scripts or workflow definitions at the PR head.
Keep workflow changes out of automated admission. Before cutover,
validate the installed App's permissions, confirmation after landing,
and the full dispatch deadline. The read-only trial uses the operator's
GitHub credential and does not replace those tests.

### Audit a branch before cutover

Run `npm run audit-branch -- OWNER/REPO BRANCH WRITER_APP_SLUG [SAMPLE_SHA]`
with the GitHub CLI authenticated for branch protection, rules and checks
read access. Choose a representative PR head with completed CI. Without a
SHA the command samples the branch tip. For production, use an exact PR
head that landed through the writer. A GitHub queue rebase can change
the commit ID and prevent sample identification.

The audit reads branch protection and active rules. It reports extra
writers and an active GitHub queue. Each required check must retain
its App binding. For production main, the audit identifies one PR and
the latest RPM transaction run from the sample. It uses the writer's
read-only GraphQL confirmation check to verify the exact head, workflow,
jobs and required checks. The status URL alone cannot satisfy the audit.
A missing or ambiguous sample leaves a gap.

The audit does not evaluate ruleset bypasses or grant write authority.

### Production blockers in order

Start with a private staging rehearsal. Keep production writes disabled
until the complete path passes the [launch tests](../../docs/pipeline/implementation.md#launch-criteria).

| Blocker | Evidence needed to proceed |
| --- | --- |
| Private writer connection unverified in staging | Exercise the private Git Worker from the deployed writer. Prove an unrelated service cannot invoke the writer or reach Git through the binding. Interrupt token issuance during confirmation, then restore it and confirm recovery without another push. |
| Branch rules and live approval | In the private sandbox, land an independently approved PR. Reject a stale head, a withdrawn review and a direct update by another identity. Measure dispatch against the two-second deadline. |
| No production source of signed candidates | Feed a real PR through planning, isolated builds and independent verification. Restore the exact inputs, outputs and signed evidence after losing either store. |
| No release or operational proof | Publish only a confirmed tip. Rehearse rollback, alert on a stalled or frozen branch and pass the mixed-load tests with both architectures. |

Local tests do not exercise Cloudflare Tunnel. The checked-in writer
configuration selects the private Git Worker for development. The production
intake and Git configurations
do not connect the writer or replace the release workflow.

### Deployment checks

The Worker tests use a local binding. The two local buckets simulate replicas.
Use independent storage in production.
Each Worker needs the same trusted SCOPE, POLICY and two public keys.
The scope identifies the environment, repository and branch.

Drain any pending pushes from older writers before enabling alarms. Older
intents have no retry schedule. Resolve them with the existing writer and
verify that `status().intent` is absent before switching versions.

Before enabling a deployment, verify all of the following.

- Only the writer can reach the Git Worker through an authenticated
  private binding. Requests from other services must fail.
- Branch rules match the installed approval count and owner review policy
  and dismiss stale reviews. Only the writer can advance the branch. Test that even
  the writer cannot delete the branch or force a divergent update.
- The installed check list matches branch policy. Test a late withdrawal
  and verify the publisher refuses an unconfirmed tip. Before publishing,
  recheck approvals and required checks against the recorded PR heads.

The recheck can detect a withdrawal during the push. It cannot undo a
Git update or detect a change after the recheck. On `frozen`, halt writes
and publication, preserve the evidence and investigate the observed tip.
The frozen queue rejects proposals and cancellations. Restoring the
approval alone must not resume writes. Continuous monitoring, planning,
general native builds and production publication remain outside this slice.
