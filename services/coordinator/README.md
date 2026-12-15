# Eternal OS build coordinator

The staging Worker records eligible GitHub pull requests. It has no binding
to R2, release keys or the GitHub Actions dispatcher. The Python planner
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
   A unique insert in SQLite handles deliveries
   that race during that read. A failed read leaves the delivery eligible
   for retry. Redeliver failed events from GitHub during staging.
4. `identity.ts` defines the execution records for future assignments. An
   observation does not authorize a build or satisfy a required check.

## Staging access

| Binding | Purpose |
| --- | --- |
| `REPOSITORY`, `REPOSITORY_ID`, `OWNER_ID` | Pin the repository name and numeric ID in Wrangler |
| `DELIVERIES` | Store delivery IDs, body digests, PR numbers, commit IDs and times |
| `WEBHOOK_SECRET` | Verify GitHub webhook signatures |
| `APP_ID`, `APP_PRIVATE_KEY`, `INSTALLATION_ID` | Sign a short-lived App JWT and request pull request read access for this repository only |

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
