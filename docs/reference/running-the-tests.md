# Running the tests

This page is for people who change Pandrator's code. The commands use
[Pixi](https://pixi.sh) from a source checkout. The tools are in the
environment `dev`; `default` is what the Manager installs for people, and leaves
them out. Both hold the same versions of everything else.

| Command | What it does |
| --- | --- |
| `pixi run -e dev quality` | Style, types and unused code |
| `pixi run -e dev python -m pytest -q tests/test_<name>.py` | One test file |
| `pixi run -e dev test-fast` | Every file with less than two seconds on record, and new files, three at a time |
| `pixi run -e dev test-full` | All of them, one at a time; this takes hours |

Run the files your change touches and leave the rest to the checks of the pull
request. For a change in `web/`, run `npm ci`, `npm run quality`,
`npm run test:unit` and `npm run build` there, and commit the rebuilt files in
`pandrator/web/static` with it.

## What a pull request runs

`.github/workflows/tests.yml` runs all Python tests on Windows and Linux and
the browser tests on Linux in Chromium and Firefox. On Windows it runs the
browser tests that work with the real server and with files
(`npm run test:e2e:server`), in Chromium. It also builds the wheel, installs it
apart from the source tree and starts it once. Started by hand, the workflow
runs every browser test on both systems; do that before a minor release.

The Windows jobs run on `pixi.lock`, that is, on the versions the Manager
installs for people. The Linux jobs install with pip and take the newest version
`pyproject.toml` allows, so they show early what a renewed lock will bring. When
a test fails on one side only, compare the versions first.

A pull request into a release branch runs only the quick checks: style, types,
the web app's own checks and, when they are touched, the Manager's tests.

The Python tests are split into parts of about equal length by
`scripts/test_shards.py`. A new test file needs no entry anywhere.

A test file always runs in one process, but other files run beside it, and
their order changes when the times are renewed. A test must therefore not
depend on what another file did before it, and should use a free port and its
own temporary folder.

When a run is green, its content is remembered for three days. The same content
does not run again, and changes in `docs/` do not count as a change. Start the
workflow by hand to run everything regardless.

## Renewing the recorded times

The parts are formed from `scripts/test_durations.json`. When one part takes
much longer than the others, renew the file from a full run:

```bash
gh run download <run> --pattern "junit-*" --dir results
pixi run python scripts/test_shards.py record results
```
