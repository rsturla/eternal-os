# RPM lockfiles for container images

Proposed decision for the [image pipeline](container-images.md). Use the
pinned rpmx root lock as the authoritative package list. Support Hermeto
as an optional fetcher for consumers that need a local DNF repository.
Keep one solver decision per effective request and target architecture.

## Which file answers which question?

| File | Purpose | Owner |
| --- | --- | --- |
| `image.yaml` | Which packages does this path request? | Maintainer, in Git |
| `root.lock.yaml` | Which exact binary RPMs satisfy the request? | Generated and reviewed in Git |
| `rpms.lock.yaml` | Which URLs and checksums should Hermeto fetch? | Generated on demand from the root lock and signed archive map |
| `packages.manifest.yaml` | Which packages can a libpkgmanifest consumer read? | Optional export for interoperability |
| `package.lock.json` | What inputs did rpmx record for a package recipe? | Local recipe tooling, [excluded from Git](git-workflow.md) |

The pinned [rpmx lock model](https://github.com/rsturla/rpmx/blob/cffc3f8ac42cb2612462192029119ca905726200/crates/rpmx-root/src/root/lock.rs)
records packages by architecture, their origins, epoch/version/release,
sizes and checksums, plus resolution options and a closure digest.
Its [manifest export](https://github.com/rsturla/rpmx/blob/cffc3f8ac42cb2612462192029119ca905726200/crates/rpmx-root/src/pkgmanifest.rs)
omits builder and closure information. It cannot represent candidate
cache origins. Production images accept only published Eternal packages.

[DNF 5 manifest](https://dnf5.readthedocs.io/en/stable/dnf5_plugins/manifest.8.html)
can resolve dependencies, download RPMs and install a manifest. It remains
experimental and accepts entries without checksums. Eternal's
[DNF recipe](../packages/dnf5/package.yaml) disables the plugin.
Keep its format available via `rpmx root export`. Test compatibility with
the intended plugin version before offering it to consumers.

## Review dependency updates in Git

Keep stable paths under each image directory. For example, both
`:2-dev-temurin` and `:dev-temurin` use the same two platform locks.

```text
images/something/app/
  image.yaml
  locks/2/dev/temurin/
    selection.yaml
    x86_64/root.lock.yaml
    aarch64/root.lock.yaml
```

Use one directory per path component. Restrict components to safe names
and reject traversal and path collisions. Each tagged path owns its complete
locks, including inherited packages. An untagged parent needs no locks.
The generated `selection.yaml` records the normalized package request,
resolution policy, rpmx revision and signed snapshot digest for both
architectures. Exclude timestamps, local paths, credentials and tag names.
Use deterministic ordering so Git shows meaningful changes.

- When a maintainer edits packages or solver policy, include regenerated
  locks for affected descendants in the same PR. Tag moves between existing
  targets, test edits and runtime configuration alone need no refresh.
- After RPM publication, automation opens update PRs. Keep the previous
  files and snapshot for a target when its request, policy and selected
  RPMs are unchanged. Group large updates into bounded batches by image
  repository. Keep both architectures and all affected paths of a repository
  together. Track remaining repositories for security updates.
- Summarize old and new versions, additions, removals, provider changes
  and changed checksums at equal versions. Group identical changes across
  paths and list affected tags. Flag downgrades. Keep the full YAML diff
  available for review.
- CI checks the expected file set and regenerates changed selections from
  the recorded signed snapshot with the pinned resolver. Compare the
  canonical files byte for byte. Reject stale request data, missing or
  orphaned locks, untrusted origins and edits that fail regeneration.
  Never use a newer snapshot just because one appeared during review.

## Lock, refresh and replay

1. Expand the path, for example `2/dev/temurin`. Combine the base, stream,
   dev tools and Temurin packages before solving. A child can change the
   provider of a parent requirement. Never concatenate partial locks.
2. Generate an rpmx profile with only the signed snapshot's repositories,
   the complete package request, an empty install root, pinned builder and
   weak dependencies disabled. Run the pinned resolver once for each
   distinct profile and architecture. Include applicable `noarch` RPMs.
   Verify every result against the signed inventory before accepting it.

   ```sh
   rpmx root resolve image.profile.yaml --arch x86_64 -o root.lock.yaml
   rpmx root export root.lock.yaml -o packages.manifest.yaml
   ```

3. Write the locks and selection file to the paths above. Submit the
   update for review. Retain referenced signed snapshots and RPMs while
   locks remain active and through the rollback window after replacement.
4. At release, read the merged files. Bind their hashes and the Git commit
   to the signed plan. Retain the plan with the image digest. Replays use
   this exact commit and its archived inputs without resolution.
5. Distinguish evidence from build reuse. The rpmx closure digest includes
   repository URLs. For reuse compare the canonical list of package
   identities and content hashes plus all installation and composition
   inputs. Fix the install order and exclude snapshot URLs from image
   contents. A URL change alone should require only new evidence.
6. Verify the plan, lock and RPM hashes before running any scriptlet.
   Use the resolver's cached RPMs when available. On a miss, fetch the
   exact archived bytes by checksum. Stage only the locked RPMs. Install
   all of them into a fresh root with networking and external repos disabled.
   Compare the installed name, epoch, version, release and architecture
   set with the lock. Fail on any mismatch or missing object.

Use enforced network isolation for installation. The pinned
[rpmx assembly command](https://github.com/rsturla/rpmx/blob/cffc3f8ac42cb2612462192029119ca905726200/crates/rpmx-cli/src/commands/root.rs)
sets `offline: false` and can obtain a builder image. Preload the pinned
installer and test offline assembly before adopting that command for images.

## Where Hermeto fits

The [Hermeto RPM backend](https://hermetoproject.github.io/hermeto/rpm/)
consumes an already resolved lock. Its documentation describes best-effort
support and anticipates replacement by native DNF functionality. The usual
`rpm-lockfile-prototype` generator would introduce a second solve here.

For integrations that require Hermeto, generate its version 1 format in
a temporary source directory. Set `lockfileVendor` to the required
`redhat` schema value. Under `arches[].packages`, emit a stable `repoid`,
an immutable HTTPS archive URL, byte size and `algorithm:digest` checksum
for every RPM. Require size and checksum even though the schema permits
omission. Derive URLs only from the verified archive map. Reject unknown
origins and filename collisions. Never accept arbitrary fetch URLs from PRs.

```sh
hermeto fetch-deps --source ./source --output ./bundle rpm
hermeto inject-files ./bundle
```

Mount the bundle at the path in its generated repo configuration. Restrict
DNF to the generated repository for the target architecture. Check the
fetched files against the original root lock and apply the same installation
checks. Preserve the fetch SBOM alongside the final installed-image SBOM.
Avoid downloading a second copy during ordinary rpmx builds.

### Feasibility check

With [Hermeto a27061a](https://github.com/hermetoproject/hermeto/tree/a27061ab799e72e0806d436cd94ce37fba907b83),
a local HTTP fixture served the x86_64 wave-a test RPM. Hermeto fetched
it with a valid SHA-256, emitted `bom.json` and generated a local repository.
DNF 5.4.9.0 found the package with only that repository enabled. Replacing
the checksum with zeros caused fetch to fail with exit code 10.

This checks the fetch boundary only. Before rollout, exercise a complete
signed Eternal closure on both architectures, including shared `noarch`
RPMs. Test missing transitive packages, a stale plan, changed bytes under
the same version, an unavailable archive and a disconnected replay.
Compare the installed inventories from both fetch paths. Measure cold
and warm transfer volume before enabling Hermeto on shared workers.
