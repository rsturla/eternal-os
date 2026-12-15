# Build coordinator

The [production queue](../../docs/build-transactions.md#production-activation-and-recovery)
uses the production Worker only for the integration record. It has no GitHub
App secrets. Its branch is `main` and it does not serve `/next`.

## Staging

Run `gh workflow run ci.yml --ref build-infrastructure` to start a transaction.
Only manual CI runs on this branch use the Worker. PR and merge queue builds
continue to use GitHub directly. See the [handoff diagram](../../docs/build-transactions.md#who-runs-the-next-wave).

The Worker verifies the calling job's GitHub OIDC token and uses the GitHub App
to dispatch the next CI run. One Durable Object per root run stores the last
request and child run ID. An identical request returns the recorded ID.
An installation grant error occurs before GitHub receives a workflow request.
After restoring App access, start a fresh transaction. For an unconfirmed
workflow dispatch, check the branch's Actions history and
start a fresh transaction once the old runs are idle. Re-running an individual
job cannot take over a transaction.

Use Node 24 or newer and run `npm ci && npm run check && npm test` here.
The [deployment workflow](../../.github/workflows/coordinator.yml) tests changes
and deploys pushes to the integration branch through the `coordinator-staging`
environment. Its `CLOUDFLARE_API_TOKEN` is scoped to the staging Worker.
The account ID comes from `CLOUDFLARE_ACCOUNT_ID`. The Worker uses the
existing `APP_ID`, `INSTALLATION_ID` and `APP_PRIVATE_KEY` secrets. It needs
no storage credentials or signing keys.

The `/integration` endpoint exposes public commit and artifact metadata.
Only the configured branch's controller can update it. Each update uses
a GitHub Actions OIDC audience bound to the request digest and an expected
record version. Deployment checks the [staging pin](staging.json) and
replays a stale write to verify rejection. See the
[queue handoff](../../docs/build-transactions.md#prepared-merge-groups).
