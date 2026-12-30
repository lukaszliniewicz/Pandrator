# Helping with Pandrator

Fixes, translations of a guide, tests on a system I do not have and well-described
faults are all welcome. For anything larger than a fix, please open an issue
first, so that we agree on the way before you spend an evening on it.

## Set up

You need [Pixi](https://pixi.sh) and, for the web app, Node 24.

```bash
pixi install -e dev
pixi run python -m pandrator --data-dir ../pandrator-data serve
pixi run python -m pandrator --data-dir ../pandrator-data worker
```

The second and third command each keep a terminal. Give your copy a data folder
of its own, as here: a development version may upgrade the library, and an older
Pandrator cannot open it afterwards.

## Where things are

| Folder | What it holds |
| --- | --- |
| `pandrator/web/` | The server: the API, the queue of background work and the database |
| `pandrator/logic/` | Reading documents, preparing text, speech engines, FFmpeg. Knows nothing of the server |
| `web/` | The web app (Svelte). Its build is committed in `pandrator/web/static/` |
| `pandrator_manager/` | Installs, starts and updates everything. A package of its own |
| `pandrator_mcp/` | The server for AI assistants. A package of its own |
| `tests/` | Python tests; those of the web app are in `web/tests/` and `web/unit-tests/` |

The server's folders are layers: each may import from those before it, and
`tests/test_server_package_layers.py` watches over that. The first line of each
`__init__.py` says what a folder is for
(`head -1 pandrator/web/*/__init__.py` shows them all).

| Layers, the lowest first | |
| --- | --- |
| `db` `accounts` `projects` `ownership` `credentials` `access` | The database, and who may do what |
| `http` `settings` `jobs` `artifacts` `providers` | What everything else uses |
| `voices` `sources` `subtitles` `media_edit` `transcription` | What comes in |
| `cast` `sounds` `plans` `generation` `repair` | Speech |
| `exports` `dispatch` `workflow` `languages` | What goes out, assistants, the stages |
| `sessions` `project_copy` `public_links` | Whole projects |

Three words mean something else in the code than on a page:

- **session** is a project;
- **dispatch** is work that an assistant does itself, in batches. The queue of
  background work is **jobs**;
- **segment** or **block** is a passage.

## Before you open a pull request

One subject for each pull request, and fewer than 150 files, which is what the
automatic review can read.

- `pixi run -e dev quality` checks style, types and unused code.
- Run the test files your change touches; [Running the tests](docs/reference/running-the-tests.md)
  says how, and what the checks of a pull request run.
- Add a test that fails without your change.
- In `web/`: `npm ci`, `npm run quality`, `npm run test:unit`, and the browser
  tests of the screens you changed.
- Texts for people are in British English: short, without jargon, saying what
  happened and what to do. Change the guide in `docs/` with what it describes.

Some files are made from others. Commit both:

| When you change | Run | Commit too |
| --- | --- | --- |
| `web/src/` | `npm run build` in `web/` | `pandrator/web/static/` |
| Routes or schemas of the API | `pixi run -e dev check-web-contract`, then the build | `openapi.json`, `web/src/lib/api.generated.ts`, `pandrator/web/static/` |
| Dependencies | `pixi lock`, `pixi run -e dev generate-requirements` | `pixi.lock`, `requirements.txt` |
| `pandrator/web/db/models.py` | a migration in `pandrator/web/migrations/versions/` | the migration |

A migration gets the next number and has to upgrade a library that people use:
test it on one with content, and never change a migration that was released.

## What happens then

The checks take about 30 minutes. An automatic review usually finds something;
answer it or correct it, whichever is right. I look at everything myself before
it goes in. Your commits stay under your name.

Found something that puts people's data or keys at risk? Please do not open an
issue: [SECURITY.md](SECURITY.md) says how to tell me.
