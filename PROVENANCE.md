# How a release is checked

This page is for whoever makes a release. If you only use the library, you can skip it.

In short: a release is one wheel and one source archive, both built from one exact commit. That same
commit has to pass every check in a clean checkout and in CI. Nothing is published automatically.

## What is pinned

- `uv.lock` pins the Python packages, including the Temporal Python SDK.
- `web/flight-recorder/pnpm-lock.yaml` pins the packages of the web page, and the `package.json` next
  to it pins pnpm 11.5.0.
- CI uses container images pinned by digest, and shared CI modules pinned to one commit.
- `SHA256SUMS` holds the checksums of the wheel, the source archive, and the list of packages that the
  library needs.
- `SOURCE_COMMIT` says which commit they were built from.

## Check it yourself

```bash
uv run poe gate
uv run poe release-candidate
uv run python scripts/measure_release.py
```

[Check a release](docs/GETTING_STARTED.md#9-check-a-release) says what you need and what has to pass.
This is what each command does:

- **`gate`** checks style, types, and complexity, runs the ordinary tests and the Temporal tests, and
  checks that they cover enough of the code. The Temporal tests use a test server that skips waiting
  time. It is not a stand-in for a real Temporal Service.
- **`release-candidate`** builds the two files from your last commit and compares their checksums. Then
  it installs the wheel in a new environment, from downloaded packages that each match a pinned
  checksum, starts the command line tool, and imports the public functions.
- **`measure_release.py`** runs `gate` and the web page's own checks again, builds and installs the
  package, starts its demo page, and prints one line for each result.

CI does this for every pull request, on Python 3.12 and 3.13. It also installs the wheel in a clean
environment and runs six browser tests on the page that comes with it. One of them opens a fresh page
ten times, and the p95 of those times has to be 2,000 ms or less. CI prints the time it measured.

A result from a checkout with uncommitted changes doesn't count. It has to come from the commit that
was reviewed and that passed in CI.

## Before Temporal

An earlier version, which was never published, had its own storage in SQLite, with its own leases,
recovery, and replay. That code was removed on purpose. Temporal is the only engine now, and there is
no way to move the local files of that earlier version over. CI results from that time say nothing
about today's code.

## Where it runs

This project is a library, plus a page that only your own machine can open. We don't run a service for
it. In real use, you run the workers yourself and connect them to Temporal Cloud or to a
production-ready Temporal Service of your own.

CI starts from `.github/workflows/dagger.yml` and `.github/workflows/dagger-security.yml`. Both only
start a pinned Dagger pipeline that does all the work: the checks that our Python packages share, and
this project's own checks for Temporal, the web page, and the release. The checkout doesn't keep GitHub
credentials.

## Publishing

Publishing to PyPI or anywhere else needs a new, explicit decision each time. It has to use trusted
publishing and the exact files that were checked. A test with a paid model needs its own decision too,
and a spending limit at the provider. Model-quality evidence is not release-correctness evidence: a
good score there says how well a model picks steps, not whether a release works.

See also [operations](docs/operations.md) and the
[Temporal safety contract](docs/temporal-safety-contract.md).
