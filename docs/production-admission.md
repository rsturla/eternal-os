# Verify a production admission

Use a documentation-only change to exercise the queue without changing the
package repository. Start from current main and change only Markdown files
under `docs/`. Use two commits to test a linear history. Open the PR from
the same repository.

1. Record the PR number, head SHA and main SHA. Run
   `git rev-list --reverse --parents origin/main..HEAD` after fetching main.
   Each line must show a commit and exactly one parent. The first parent
   must be the recorded main SHA. Each subsequent parent must be the
   preceding commit. The last commit must match the PR head. If main moves,
   verify an internal candidate as described below.
2. Check Commits, Lint / Lint, RPM freshness and RPM transaction. Record the
   workflow run linked by RPM transaction. A green status alone does not
   identify the tested inputs.
3. Wait for the queue controller to prepare the combined tree. Check that the
   ready record names the same PR head, base and tree. For a documentation-only
   change, expect an empty package selection.

## Rehearse in observation mode

1. Through the private service bindings, check that the writer reads the
   expected main SHA and that the validator recognizes two distinct signing
   keys. Verify both statements against the same candidate and policy.
   Keep test statements out of the production landing records.
2. Check that changing the workflow run ID blocks verification. If a check
   fails, inspect the preparation and the service bindings before retrying.
   Never push a test commit directly to main to simulate a landing.

## Verify an internal candidate

1. Use a same-repository PR that changes a package or documentation.
   Record the PR head. Let an unrelated change land on main.
2. Have p5 comment `/land` once. Check the preparation record for the
   unchanged head, current base and combined tree. The last commit in
   `ready[pr].landing` must equal the source of the accepted CI run.
3. Fetch the internal ref from the attempt. Check the complete parent
   chain from main to its tip. Compare its tree with the output of
   `git merge-tree --write-tree <base> <original-head>`. Check all four
   required checks on the candidate. A change to main invalidates this
   preparation. The controller runs preparation again for the new base.
4. Verify the writer receipt for the internal tip and original PR head.
   After Release succeeds, verify that the controller records the new
   main tip and closes the PR. The PR branch must still name the original
   head. GitHub reports a closed PR because the replay created new IDs.
5. Check the final commit with `git log -1 --format=%B <internal-tip>`.
   Its `Reviewed-PR` trailer must name the PR number and original head.
   Use the trailer to find the review. Use the writer receipt to verify
   the landing, even if the controller has deleted the internal ref.

Conflicts and overlapping recipe changes require a manual update.
Infrastructure changes outside the allowlist require a current head.
The normal 30-minute command lifetime and cancellation rules still apply.

## Verify a direct landing in active mode

1. Leave GitHub auto-merge off and keep the PR out of the GitHub merge queue.
   Confirm the four checks and the preparation still match the current head.
2. Have p5 post a new PR comment containing only `/land`. Do not edit it.
   The scheduler checks the latest comment each minute. The request expires
   after 30 minutes. GitHub must show that the last branch update set the
   current head before the comment. If that history is unavailable or the
   timestamps match, use `/land <full-head-sha>` with the 40-character
   commit ID. A new push requires a new command.
3. Check that main advanced to the exact PR head. If the result is uncertain,
   inspect the writer's pending intent and allow reconciliation to finish.
   Do not send another request or use the GitHub queue to force a result.
4. Verify the confirmed writer receipt for the same PR and final commit.
   An intermediate commit cannot authorize publication. A green PR check
   alone cannot establish that the writer completed the landing.

## Check publication

After a merge, check the Release run for the merged SHA. An empty package
selection should leave the rolling package indexes unchanged. Confirm that
the integration record has advanced to the new main SHA and has no pending
publication before starting another infrastructure change.

See the [pipeline runbook](../services/pipeline/README.md) for recovery and
the [build transaction guide](build-transactions.md) for release evidence.
