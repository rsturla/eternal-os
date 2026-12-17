# Evidence and design review

These are precedents for individual decisions. No source demonstrates this
entire design at Eternal's target load. See the [qualification plan](implementation.md#5-load-test)
for the measurements needed before reopening the repository.

## Where to put the queue

[Google's CI study](https://research.google/pubs/the-state-of-continuous-integration-testing-google/)
describes testing at monorepo scale. [Dropbox's Bazel account](https://dropbox.tech/infrastructure/continuous-integration-and-deployment-with-bazel)
describes affected tests, batching and finding the change that caused a failure.
Use the dependency graph to share work. Keep correctness gates before landing.
A later batch can audit the selection algorithm, but it cannot protect an
already broken tip.

[GitHub's merge queue deployment](https://github.blog/engineering/engineering-principles/how-github-uses-merge-queue-to-ship-hundreds-of-changes-every-day/)
shows how grouping changes reduces repeated updates to PR branches.
[Zuul's gating algorithm](https://zuul-ci.org/docs/zuul/latest/gating.html)
explains how to test a predicted future branch and what has to restart when
a predecessor fails. [Uber's SubmitQueue](https://www.uber.com/us/en/blog/bypassing-large-diffs-in-submitqueue/)
reports a 74% improvement in wait time from bypassing large changes under
verified conditions. That number belongs to Uber. Here, let independent work
pass a mass rebuild and always verify the final order. Enumerating every
possible order would consume the savings.

[Bazel's cache design](https://bazel.build/remote/caching) separates action
results from content-addressed bytes. It also documents the risk of tools
outside the workspace. [GN's analyzer](https://gn.googlesource.com/gn/+/3f6100c97584f7d3f7664add92f1c1dbe0223218/src/gn/command_analyze.cc)
illustrates conservative handling of changes that defeat precise analysis.
For RPMs the difficult case is a new provider. A graph of yesterday's selected
packages alone cannot show who might choose it tomorrow.

## Queue ownership

[GitHub’s native queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)
already tests successive combinations concurrently and handles failed
predecessors. Its merge limits govern how many passing PRs land together.
They do not combine their validation builds. Thirty individual PRs can
therefore still require thirty cumulative checks.

Choose a coordinator-owned queue to freeze several independent PRs into one
validation unit and bind the resulting snapshot to exact rebased commits.
Keep scheduling in the coordinator Worker and isolate Git writes in a
private Worker. Keep review, discussion and check reporting on GitHub. Use one ordered sequence with two validation
slots and one writer. Avoid a tree of speculative alternatives.

This trades hosted merge enforcement for fewer combined checks and control
over the exact landed tip. Benchmark both approaches on the same grouped bot
traffic. If native checks meet the budget and preserve the tested snapshot
binding, prefer the hosted queue to reduce maintenance. Never run both
writers on main. If the custom writer cannot enforce branch policy, block
launch.

## What makes a distribution usable

| Practice | Decision for Eternal |
| --- | --- |
| [Fedora Rawhide gating](https://fedoraproject.org/wiki/Changes/GatingRawhidePackages) describes isolated multi-build updates. | Build an ABI transition and its repairs in one private candidate. Admit the set together. |
| [Debian build infrastructure](https://www.debian.org/devel/buildd/) separates architecture work. [Testing migration](https://www.debian.org/devel/testing) considers installability across the archive. | Let native queues progress independently. Require both results and a solver verdict before exposing the set. |
| [Tumbleweed](https://doc.opensuse.org/documentation/tumbleweed/updating_upgrading_reverting/) tests integrated snapshots with openQA. | Exercise the actual install and upgrade paths. A successful RPM build proves neither. |
| [Nixpkgs contribution guidance](https://github.com/NixOS/nixpkgs/blob/master/CONTRIBUTING.md) separates large rebuilds. [NixOS channels](https://wiki.nixos.org/wiki/Channel_branches) distinguish source progress from channel progress. | Reserve rebuild capacity and release from selected good tips. Bound channel lag so a stuck publisher becomes visible. |

The trade-off is deliberate. An ABI transition can take hours. It should pay
for rebuilding its real consumers. A lock change outside that closure should
pay only for its own work and the shared admission decision.

## What promotion can safely reuse

[Kubernetes image promotion](https://kubernetes.io/blog/2026/03/17/image-promoter-rewrite/)
uses staged images, reviewed manifests, copying and signing. This is strong
precedent for OCI promotion. RPM signatures change file bytes. Keep a signed
mapping between the tested input and final file, then exercise the signed repo.

[GitHub's security guidance](https://docs.github.com/en/actions/reference/security/secure-use)
explains the risks of privileged workflows processing untrusted inputs.
[SLSA verification](https://slsa.dev/spec/v1.2/verifying-artifacts) requires
checking builder identity and expected provenance against policy. A digest
alone says nothing about who produced the bytes. Use an independent supervisor
and forbid preview results in the admission path.

[The Update Framework](https://theupdateframework.github.io/specification/latest/)
defines metadata roles, versions and expiry to defend against inconsistent,
old or frozen views. Apply those checks in the channel resolver. An ordinary
client following several mutable URLs cannot obtain this guarantee.

[Git ref update semantics](https://git-scm.com/docs/git-push) support checking
the expected old ref. They do not create a transaction across Git, PR reviews
and storage. Seal first and make the approval cutoff explicit. Include
[GitHub API limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
in the load test even if every build runs elsewhere.

## Independent RITS reviews

Each model researched a separate area and then reviewed the same
initial proposal for scale, repository usability and security. The table
records the objections and resulting changes. These were design reviews.
The models did not certify the revised protocols or run the proposed tests.

| Reviewer | Main objection | Resolution |
| --- | --- | --- |
| GLM 5.3 | Deep speculation collapses under churn. The writer and planner can silently limit throughput or coverage. | Limit parallel validation to two batches initially. Track wasted work and fall back to one under churn. |
| Inkling 2 Small | A checksum cannot recover an unavailable upstream. Stale admissions, partial mirrors and skipped releases can break clients. | Replicate inputs, expire approvals, retain pinned releases and test the actual upgrade. |
| Muse Spark Open | A hostile manifest, poisoned cache or overpowered coordinator can turn PR promotion into a release compromise. | Isolate parsing and caches, bind owner reviews to heads, require two independent signatures and isolate the writer. |

Two suggestions require qualification. Disjoint work still needs a fresh
admission when its parent changes. Only action evidence can survive that
change. A parallel migration would add a second writer to reason about.
Use the agreed repository pause and keep the last release online.
