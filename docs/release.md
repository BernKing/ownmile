# Releasing (for maintainers)

Publishing the source does not install an app for anyone. Every release is a tested Git tag and a ZIP built from it.

## Test a release candidate

Review the pinned Python image digest in the Dockerfile and refresh it for security updates. Rebuild and test the new digest before publishing.

Use a clean checkout with no store configuration, Python 3.11–3.14 and a fresh virtual environment. Update the version in `pyproject.toml` and [CHANGELOG.md](../CHANGELOG.md), and commit.

```sh
make check
make lint                              # needs ruff, see the CI workflow for the version
python3 -m venv /tmp/release-venv
. /tmp/release-venv/bin/activate
pip install .
python -I tools/smoke_install.py
python tools/build_demo.py
```

`smoke_install.py` uses fake Shopify responses and temporary storage. It does not replace these separate checks:

- CI passes on Python 3.11, 3.12, 3.13 and 3.14, including the Docker Compose job.
- A fresh installation on a Shopify development store: connect, first import, a later update, a lookup over HTTPS with a right and a wrong email, split shipments, two stores.
- Each optional integration you describe as supported, tested on its own. Use a controlled inbox for email and check for duplicate messages.
- A restored backup, and an update and rollback from the previous release.

Record the results in the release notes, or say what was not tested.

## Build the ZIP

```sh
python3 tools/package.py
```

This writes `dist/ownmile.zip` from the **current commit**, with the offline demo added. Check the contents, run a fresh install from the extracted ZIP and repeat the build with the same toolchain to compare checksums. A static demo host only needs the two files in its `demo` folder.

## Scan for secrets

```sh
gitleaks git --log-opts='--branches --tags --remotes' --redact .
gitleaks dir --redact .
```

Also scan the unpacked ZIP. A scan cannot prove that a repository is safe. Look at every branch and tag you publish, past commits, screenshots, issue attachments, releases and CI artifacts. [GitHub also shows Actions history and logs](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility) of public repositories.

## Before the repository becomes public

- [ ] No private store names, customer records or credentials in any published history.
- [ ] Rights and attribution are correct for fonts, graphics and screenshots. The ZIP contains the MIT license and the Montserrat font license.
- [ ] The public repository starts from a reviewed tree with its own clean history. Inspect `git show-ref` and `git log --all`. Keep any internal development repository private. Never mirror local refs.
- [ ] Confirm who will monitor private security reports. [Enable private vulnerability reporting](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository) as soon as the repository is public and check that the reporting link in [SECURITY.md](../SECURITY.md) works.

## First-time merchant rehearsal

Give someone outside the project the ZIP and the [store owner guide](store-owner.md). Do not help. Use a fictional brand and a test email address. No passwords, live orders or paid services are needed.

1. Find an order ready for pickup, change its language and choose another theme.
2. Set up a fictional store with a second language and download the settings.
3. Explain what the file contains, whether emails are on, what costs money and who connects Shopify.
4. Say which link belongs in the store menu and how to keep the current page during a test.

Note where they needed help or assumed something wrong, and fix the guide. If they think a download activated the store, or send a secret, fix it and repeat.

## Unsigned beta

For an unsigned beta, review the [limits in the README](../README.md) and use only fictional data in tests. Say which services are untested. Confirm CI on the exact commit, scan and test the ZIP, confirm the security mailbox and review all public metadata. Use an annotated tag with a public tagger identity. For 1.0.0-beta.2 run these commands from the clean release checkout.

```sh
git tag --no-sign -a v1.0.0-beta.2 -m "Release 1.0.0-beta.2" HEAD
(cd dist && sha256sum ownmile.zip > SHA256SUMS && sha256sum --check SHA256SUMS)
```

Attach the ZIP and `SHA256SUMS` to the prerelease. Verify both downloaded assets before opening the repository. Never describe a checksum alone as proof of authenticity.

## Sign a future release locally

Tag the reviewed commit using a dedicated signing key kept outside the checkout. Use the version in `pyproject.toml` exactly. The [optional updater](updates.md#optional-weekly-updates) only accepts signed stable tags. Sign the release checksum separately for people who download the ZIP.

```sh
key=/path/to/release-key
version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
git -c gpg.format=ssh -c user.signingkey="$key" tag -s "v$version" -m "Release $version"
cd dist
cp "$key.pub" release-key.pub
sha256sum ownmile.zip > SHA256SUMS
ssh-keygen -Y sign -f "$key" -n ownmile-release SHA256SUMS
```

Follow [verification](verification.md) with a fresh copy. A local tag and signed files do not publish anything.

## At launch

After approval, use the reviewed repository and its single intended release tag. Mark beta releases as prereleases. Include requirements, test coverage, limitations and rollback instructions in the release notes. For a signed release also attach the signature and public key listed in [verification](verification.md) and distribute the signing fingerprint independently. Revisit the dependency update limits in `.github/dependabot.yml`.
