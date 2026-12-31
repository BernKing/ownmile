# Contributing

Thank you for helping. Bug reports, fixes, themes and translations are welcome. Please follow the [code of conduct](CODE_OF_CONDUCT.md). Report security problems privately, see [SECURITY.md](SECURITY.md).

## Setup

You need Linux and Python 3.11–3.14. The application and the tests use only the standard library.

```sh
git clone <your fork>
cd <the folder>
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
make demo      # demo server on http://127.0.0.1:18372
```

## Checks

```sh
make check     # compile and run the tests
make lint      # ruff check
```

For `make lint`, install `ruff` in the version that [the CI workflow](.github/workflows/ci.yml) uses. Tests run without network access or external services.

## Rules

1. **No new runtime dependencies** in the core. Gunicorn is optional, for hosting.
2. **No JavaScript on customer pages.** Keep `Content-Security-Policy: default-src 'none'`.
3. **Privacy first.** Customer pages never show raw carrier text, origin locations, supplier names, source time offsets or another store's data.
4. **Configuration, not code.** Store domains, texts, logos and feature switches belong in `stores.json` or the store settings, not in Python.
5. **Fictional data only** in code, tests, screenshots and issues.

## Tests

We keep the test suite small. Add a test only when it protects a real risk, such as data exposure, a wrong message to a customer, a duplicate write or payment, or lost data.

## Themes

Follow [publishing a community theme](docs/themes.md#publishing-a-community-theme). Include screenshots of desktop and mobile.

## Translations

The customer page texts are JSON files in `ownmile/tracking/locales/`. To correct a language, edit its file and say whether you speak it natively. A new language needs more than one file: open an issue first. Keep the same keys and placeholders as the English file, then run `make check`.

## Pull requests

Keep each pull request about one thing. Say what changed and why, and how you checked it. Update the documentation and the Unreleased section of [CHANGELOG.md](CHANGELOG.md) when users will notice the change.

For pull requests from forks, CI uses GitHub-hosted runners and requests read-only access to the repository. Tests use fictional data. Keep secrets out of workflows and test fixtures. Maintainers should review workflow and script changes before approving a run.
