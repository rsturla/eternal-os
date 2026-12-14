# Signing

Sign production repositories before announcing them. Configure release secrets
in **Settings → Secrets and variables → Actions**.

## Generate a key

Generate the key on a trusted machine outside the checkout.

```console
rpmx keygen --output eternal-signing-key.asc \
  --user-id "Eternal Linux <packages@eternal.sturla.tech>" \
  --bits 4096
```

This writes `eternal-signing-key.asc` and `eternal-signing-key.asc.pub`. Keep
the private file offline (password manager, HSM or an offline vault). Never
commit it.

## Configure the repository secrets

| Secret | Value |
| --- | --- |
| `RPMX_SIGNING_KEY` | ASCII-armored private key (`eternal-signing-key.asc`) |
| `RPMX_PUBLIC_KEY` | ASCII-armored public key (`eternal-signing-key.asc.pub`) |
| `PACKAGES_S3_ACCESS_KEY_ID` | S3-compatible access key ID (R2 access key) |
| `PACKAGES_S3_SECRET_ACCESS_KEY` | S3-compatible secret access key |

| Variable | Value |
| --- | --- |
| `PACKAGES_S3_BUCKET` | Bucket name, for example `eternal-packages` |
| `PACKAGES_S3_ENDPOINT` | R2 endpoint, for example `https://<account>.r2.cloudflarestorage.com`. Leave empty for AWS S3 |
| `PACKAGES_S3_REGION` | `auto` for R2, or the AWS region |
| `PACKAGES_BASE_URL` | Public repository base URL, for example `https://packages.eternal.sturla.tech` |

CI keys must not have a passphrase. Keep the passphrase-protected copy for
manual releases, or use `--signing-passphrase-env` locally.

Include the old public key during rotation.
A signed archive cannot receive an unsigned update.

## Sign locally

For local RPMs and repository metadata, run both commands.

```console
./scripts/build-all.sh --output out \
  --signing-key ~/eternal-signing-key.asc
./scripts/publish-repo.sh --packages out --output site --release rolling \
  --signing-key ~/eternal-signing-key.asc \
  --public-key ~/eternal-signing-key.asc.pub
```

To publish both channels locally, export `AWS_ACCESS_KEY_ID` and
`AWS_SECRET_ACCESS_KEY` first. For R2, set `R2_ACCOUNT` to your account ID.

```console
./scripts/publish-bucket.sh --packages out --output site \
  --bucket eternal-packages \
  --endpoint-url "https://${R2_ACCOUNT}.r2.cloudflarestorage.com" \
  --base-url https://packages.eternal.sturla.tech \
  --signing-key ~/eternal-signing-key.asc \
  --public-key ~/eternal-signing-key.asc.pub
```

## Image verification

Distribute the authenticated public key at `/etc/pki/rpm-gpg/RPM-GPG-KEY-eternal`
before enabling `gpgcheck=1` in the image repository configuration.
Set `gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-eternal`.

## Verify manually

```console
rpm --import RPM-GPG-KEY-eternal
dnf --disablerepo='*' --enablerepo=eternal makecache
rpm --checksig packages/rolling/x86_64/eternal-release-*.rpm
```

## Rotation

1. Generate a new key.
2. Distribute both public keys before switching signers.
3. Re-sign the repository with the new key.
4. Update the `RPMX_*` secrets.
5. Keep the old public key for at least one release cycle so installed systems
   can verify cached metadata.
