# Verify a download

## Unsigned beta

For 1.0.0-beta.2, use only `ownmile.zip` and `SHA256SUMS`. The beta has no signature or release key. An unsigned tag identifies a revision without authenticating its publisher. In a directory containing those two files, run the following command.

```sh
sha256sum --check SHA256SUMS
```

Stop on any error. After `ownmile.zip: OK`, use a copy obtained through a trusted channel for the [offline demo](../README.md#try-it) or your own trial. A checksum distributed alongside a ZIP does not verify its publisher. The next section does not apply to this beta.

## Future signed release

Only use the following procedure once a maintainer has published a signed release and its key fingerprint through a separate trusted channel.

Download the release assets `ownmile.zip`, `SHA256SUMS`, `SHA256SUMS.sig` and `release-key.pub` into one directory. The checksum covers the release ZIP including the offline demonstration. GitHub's generated source archives have different contents.

### Check the key

Use OpenSSH and compare the entire fingerprint with a copy obtained independently from the maintainer. A key distributed beside a download cannot establish its own authenticity. Stop if the fingerprint differs or you cannot confirm it.

```sh
ssh-keygen -lf release-key.pub
```

### Check the signature and the ZIP

In the download directory on Linux, run these steps in order. Continue only if each succeeds.

```sh
printf 'ownmile %s\n' "$(cat release-key.pub)" > release.allowed_signers
ssh-keygen -Y verify -f release.allowed_signers -I ownmile -n ownmile-release -s SHA256SUMS.sig < SHA256SUMS
sha256sum --check SHA256SUMS
```

Look for a good signature for `ownmile` and `ownmile.zip: OK`. Then extract the ZIP into a new directory. Start with the [offline demo](store-owner.md) or [connect a development store](install.md).

### Check a future signed Git tag

Set `tag` to the signed stable release you obtained from a trusted source. Neither beta tag is signed.

In a fresh clone, use the absolute path of the verified signers file and the exact release tag.

```sh
git -c gpg.ssh.allowedSignersFile=/path/to/release.allowed_signers verify-tag "${tag:?Set the signed release tag first}"
```

Use a key approved for the type of release you are verifying. Leave weekly updates off until you have a verified stable release source and a trusted stable signing key.
