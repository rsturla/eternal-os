# Git workflow

Use a branch and submit a pull request for rebase onto main. Keep one
logical change per commit. Fold corrections into the original commit before
review. Rebase if Git reports a conflict or both branches changed the same
recipe. The [merge queue](build-transactions.md#merge-freshness) validates
the combined tree.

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
- Production recipe changes run package policy, profile and naming checks
  across the catalog, then `rpmx lint` on the affected recipes.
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
