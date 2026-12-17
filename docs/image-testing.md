# Functional release tests for container images

Every published target must have a reviewed list of supported behaviors.
A green result covers those behaviors on the tested platforms. No finite
suite can establish correctness for every workload.

## Define the contract

Keep named scenarios and small, deterministic fixtures under the image's
`tests/` directory. Each scenario declares the behavior, inputs, process
arguments, expected status, observable output or side effects, and deadline.
A scenario may use an external client to check a service. Pin client images
and fixtures by digest. Never install test tools into the candidate.

The planner expands common checks, runtime or dev policy, stream tests and
every ancestor's tests for each tagged path. Child variants can add checks
only. Reject duplicate IDs, missing fixtures, empty suites and unspecified
expectations. Each image needs a real end-to-end workload and a negative
case. Each added capability needs its own functional assertions. Version
strings, file presence and startup alone cannot satisfy this requirement.

Show reviewers the effective scenarios per target, including removals and
weaker assertions. Require owner approval for contract changes. Run the
previous release's compatibility scenarios against the candidate too.
A deliberate breaking change needs a separately reviewed stream transition.
Turn each escaped defect into a regression case that reproduces the failure
on the affected digest and passes on the fix.

## Exercise the shipped image

Run on native x86_64 and aarch64 hosts in clean, disposable environments.
Start from the exact platform digest with the shipped entrypoint, arguments,
working directory, environment and user. Check actual process credentials
from outside the container. Do not override the user to make a test pass.
Run with no host tool mounts, no external network and bounded resources.
Use isolated networks for fixture services and fresh volumes for state.

| Scope | Required evidence |
| --- | --- |
| Every image | Inspect OCI metadata and unpacked root. Compare the RPM inventory with the lock. Validate release identity, entrypoint resolution, interpreter paths, library loading, permissions and declared writable paths. Exercise cold start, normal work, invalid input and recovery. |
| Runtime | Reject shells, DNF and RPM commands in the lock and filesystem, including symlinks, alternate paths and multicall providers. Check that invoking the prohibited commands fails because they are absent. Run checks from the harness without a shell in the image. |
| Dev and descendants | Run the runtime application scenarios. Exercise a Bash pipeline, query installed packages through RPM and DNF, and compare results with the lock. Verify the default user cannot modify the system database. In a separate disposable admin session install, run and remove a signed fixture RPM from a local repo. Reject a tampered package. |
| CLI or language runtime | Check stdin, arguments, stdout, stderr, status, file round trips, Unicode, malformed input and representative modules. Verify the actual result of a user program. |
| SDK or compiler | Build, link and run a small consumer using shipped tools offline. Check headers, libraries and runtime ABI. Run its output in the matching runtime image when supported. |
| Service | Wait for readiness, issue real client requests, validate response bodies and state, reject bad requests, interrupt a dependency, recover, send SIGTERM and check graceful exit. Test restart and previous-release data migration for stateful services. |
| Advertised integrations | Test each promised protocol, plugin, authentication mode and configuration path. For TLS use a local test endpoint and check trusted, untrusted and hostname-mismatch cases. Exercise documented read-only roots, volumes and resource limits. |

For Lua, run a script that imports a module, transforms input and writes
a known result. Assert syntax errors return a failure and a diagnostic.
For Lua dev, compile a C program that calls the Lua API, evaluates an
expression and verifies its value. For each JDK child, compile and run the
same Java program and check the selected vendor and major version. A
working OpenJDK image supplies no evidence for Temurin.

## Enforce the gate

1. Derive the full list of expected scenario IDs from the reviewed tree
   before jobs start. Run the complete suites for every affected target
   on both platforms in PRs, including catalog-wide changes. Shard work
   without sampling. Unknown impact selects the entire catalog.
2. Before promotion, pull the staged index by digest on both native
   platforms. Verify platform selection and run all required scenarios
   for each target being promoted. Share results only between aliases of
   the same target in this run. Run again after a test-only change even
   when the image digest stays the same.
3. Bind signed results to the plan, target, index, platform digest, suite,
   fixtures, runner policy and test tools. Retain logs and diagnostics.
   The publisher independently compares expected and observed results.
   Missing, skipped, stale, duplicate, timed-out or failed cases block
   all tag writes for the repository. Keep the last verified release.
   Retry infrastructure loss on a clean worker. A later pass cannot
   erase a functional failure. Investigate flaky behavior before release.
4. Exercise the gate itself with deliberately broken candidates. Remove
   a library, swap a JDK, break a writable directory, set UID zero, add
   Bash to runtime and omit one architecture's result. Require the
   intended assertion to fail and verify public tags remain unchanged.
5. After publication, pull each tag, verify its digest and run a real
   workload. Repeat the full suite on a schedule. On a confirmed regression,
   pause promotion, alert the owner and use the
   [rollback procedure](container-images.md#release-and-recover). Check
   data compatibility before rolling back stateful services.
