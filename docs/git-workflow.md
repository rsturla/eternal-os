# Git workflow

Use a branch and submit a pull request for rebase onto main. Keep one
logical change per commit. Fold corrections into the original commit before
review. Rebase if Git reports a conflict or both branches changed the same
recipe. The [merge queue](build-transactions.md#merge-freshness) validates
the combined tree.

## Choose a landing path

The [production writer](production-admission.md) can land a series of 1 to
128 commits on current main without changing their IDs. Each commit must
have one parent. Eligible changes are limited to packages, pipeline Worker
files under `services/pipeline/`, coordinator code under
`services/coordinator/src/` and `services/coordinator/test/`, Markdown
under `docs/` and the top-level README. The writer requires all four
checks, an accepted preparation and an explicit request from p5 for the
exact PR head.

For an eligible PR, p5 can comment `/land` once. If main advances, the
controller prepares and tests a new linear series on an internal branch.
It keeps the original PR branch unchanged. Each candidate must pass CI
against its own base. The request stays valid for 30 minutes while the
same PR head and comment remain current.

After a successful release, GitHub shows a replayed PR as **Closed**.
The original head remains on the PR branch. Use the confirmed landing
and Release run to identify the commits on main.

Resolve conflicts and overlapping recipe changes manually. Infrastructure
changes outside the preparation allowlist still need a current branch.
A push to the PR requires a new request.

## Commit messages

Write `scope: summary` in 72 characters or fewer. Use a lowercase scope
and start the summary with a lowercase imperative verb. Omit the final
period. Leave one blank line before an optional body.

Use the package directory name for a single package, for example
`libpng: add png libraries and repair tools`. A repository area cannot
replace the package name. For other work, use `bootstrap`, `build`, `ci`,
`deps`, `docs`, `dx`, `metadata`, `release`, `repo` or `scripts`.

Keep each production package in its own commit. If a single change must
span packages, explain why in a final `many: <reason>` trailer. Bootstrap
variants under `bootstrap/recipes/` do not count toward this limit.
Keep local `package.lock.json` files untracked.

## Pull request titles

Apply the same subject rules. For a single package, use its directory name.
For changes across packages, use the main package or a repository area.
The title job checks pushes and edits. A title edit alone does not restart
the RPM build. CI checks the live title at queue admission and just before
reporting RPM success. An edit after that check can still reach GitHub
before the merge.

Run both checks locally before pushing.

```sh
./scripts/check-commits.sh --base origin/main
./scripts/check-commits.sh --base origin/main --title "ci: check pull request titles"
```

Use your actual PR title in the second command. The commit hook checks
message syntax. The range check also verifies the changed package paths.
Reviewers check that the opening verb is imperative.

## Run the same lint checks as CI

Run `./scripts/lint-all.sh --base origin/main` to include committed and local
changes. CI also runs pre-commit and mypy for every change.

- Markdown under `docs/`, the root README and package READMEs need only
  static checks. Files inside a package's build context still count as inputs.
- Production recipe changes run the full unit suite and naming checks, then `rpmx lint` on the affected recipes.
- Shared inputs, bootstrap changes, missing recipes and unknown bases use
  the full suite. Run `./scripts/lint-all.sh` without a base to force it.

## Follow an RPM transaction

Open **RPM transaction** on the commit. Its link follows the active run.
The summary lists requested and reused packages, rebuild reasons, work
waiting on providers and links to earlier waves. For a failure, open the
failed job in that run. If the merge queue needs a new build, refresh the
PR branch as described in [merge freshness](build-transactions.md#merge-freshness).

**RPM freshness** previews the selection. The planner then runs alongside
commit checks and lint with read-only repository permissions. CI waits for
all four jobs before dispatching a build or approving an empty selection.
The optional native integration and rpmx cache warming workflows run separately.
