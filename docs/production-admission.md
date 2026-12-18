# Verify a production admission

Use a documentation-only change to exercise the queue without changing the
package repository. Start from current main and change a single Markdown file
under `docs/` in one commit. Open the PR from the same repository.

1. Record the PR number, head SHA and main SHA. Check that main is the only
   parent of the PR head. If main moves, repeat with the new base.
2. Check Commits, Lint / Lint, RPM freshness and RPM transaction. Record the
   workflow run linked by RPM transaction. A green status alone does not
   identify the tested inputs.
3. Wait for the queue controller to prepare the combined tree. Check that the
   ready record names the same PR head, base and tree. For a documentation-only
   change, expect an empty package selection.
4. Through the private service bindings, check that the writer reads the
   expected main SHA and that the validator recognizes two distinct signing
   keys. Verify both statements against the same candidate and policy.
   Keep test statements out of the production landing records.
5. Check that changing the workflow run ID blocks verification. If a check
   fails, inspect the preparation and the service bindings before retrying.
   Never push a test commit directly to main to simulate a landing.

After a merge, check the Release run for the merged SHA. An empty package
selection should leave the rolling package indexes unchanged. Confirm that
the integration record has advanced to the new main SHA and has no pending
publication before starting another infrastructure change.

See the [pipeline runbook](../services/pipeline/README.md) for recovery and
the [build transaction guide](build-transactions.md) for release evidence.
