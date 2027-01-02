# Contributing

Thanks for helping with Klepa. The project keeps a family's documents, so correctness and privacy come before speed.

## Setup

You need Python 3.13 and [uv](https://docs.astral.sh/uv/), and Node 24 for the adapter plugin's tests.

```bash
uv sync
```

## Before you open a pull request

```bash
uv run pytest
uv run ruff check
uv run ruff format --check
uv run mypy
cd tests/adapter && npm ci --ignore-scripts && npx tsc -p tsconfig.json && node --test adapter.test.ts
```

CI runs the same checks, with tests on macOS and Linux. `uv run pytest` runs the tests on four workers, idle ones
taking queued tests from busy ones (`-n 4 --dist worksteal`). A debugger needs one process: `uv run pytest -n 0 --pdb`. The live suites need a runtime ([below](#the-live-tests)): the
gateway suite runs on four workers at most and in channel mode only (#442), the readers suite alone (`-n 0`):
- a change to the host (`core/klepa_core/host/`, the adapter plugin, the gateway's config or OpenClaw's version) runs
  `tests/test_gateway_live.py` before its pull request;
- a change to the readers or the sandbox runs `tests/test_readers_real.py`;
- each stage's acceptance runs both, with `tests/test_modules_live.py`, `tests/test_websearch_live.py` and
  `tests/test_exam_live.py` in the gateway suite's call.

### The live tests

The tests against the real gateway run only where `KLEPA_TEST_RUNTIME` names an installed runtime, for example
`KLEPA_TEST_RUNTIME="$HOME/Library/Application Support/Klepa/openclaw" uv run pytest -n 4 tests/test_gateway_live.py`; `-n 0` runs one at a time. All of them are that file with
`tests/test_modules_live.py tests/test_websearch_live.py tests/test_exam_live.py` in the same call.
The tests of the real readers run only where `KLEPA_TEST_PROCESSORS` names a speech model and the programs are
installed (`uv sync --extra processing`), for example
`KLEPA_TEST_PROCESSORS=~/.cache/whisper/ggml-large-v3-turbo-q8_0.bin uv run pytest -n 0 tests/test_readers_real.py`.
The readers suite runs alone (`-n 0`). The tests against the gateway run on four workers at most. The run refuses anything else while either variable is set.

## How we work

- **Issue first.** One issue, one branch, one pull request. The PR description says `Closes #N`.
- **Tests first.** Write the failing test, watch it fail, then make it pass. Anything that touches intake, storage or delivery also gets an acceptance test against the fake Telegram (`tests/faketg.py`).
- **The README stays true.** A change that a family notices updates the README's list of what Klepa does in the same pull request, and says there when it is off by default.
- **The changelog.** `CHANGELOG.md` is the one place that says what is new: the release notes open with it, and after an upgrade Klepa tells of it in her own words. The pull request of a change that a family notices gives its line in the description, and the release's pull request puts the lines under the version. Without a part for the version the tests and the release fail.
  - A line is plain English on what the family can do or see now: 10 to 250 characters, one row, with a full stop, and no link, command or number of an issue.
  - A button of the service chat or a module is called as the English chat shows it, in double quotes: `"Check for updates"`, `"Writing first"`. Klepa puts the name in the family's language there, so a button's words in such quotes always mean the button, and "writing first" and "web search" are used in no other sense.
  - Repairs stand under Fixed, and only those that somebody could notice. What arrives with a module's own update stands in that module's `[changes]` instead.
  - A line that is not for everybody ends in a remark, which GitHub does not show: `<!-- needs: mail -->`. It names a module (`mail`, `weather`), an entry of Core's own (`links`, `rounds`), a switch (`reactions`, `web-search`) or `owner`, for what only the owner sees; several go with commas, and then all are needed. Klepa tells the line only where that is there. A new thing that is off until somebody turns it on gets `<!-- needs: owner or rounds -->`: the owner hears of it, so the line says that it is off, and nobody else does before they have it.
- **Linear history.** Rebase on `main`; pull requests are merged by fast-forward.
- **Commits.** Use [Conventional Commits](https://www.conventionalcommits.org/) (`feat`, `fix`, `docs`, `test`, `refactor`, `style`, `build`, `ci`, `chore`). The subject is imperative and at most 72 characters; the body explains why.

## Style

- ruff decides formatting (120 columns) and lint. mypy runs in strict mode over `core/klepa_core` and `tests/exam`.
- The adapter plugin is TypeScript that runs without a build step: erasable syntax only, checked by `tsc` in strict mode.
- Everything is in English: code, comments, docs, issues, commit messages.
- Code carries no other languages. User-facing texts live in [`core/klepa_core/locales/`](core/klepa_core/locales/). The only test module with non-English text is `tests/test_languages.py`, because it checks that data.

## Data rules

- Never commit installation data: tokens, keys, databases, documents, real names, Telegram IDs or locations.
- Tests use synthetic members only (`tests/helpers.py`).
- Keep real data out of issues and logs you paste, too.

## Adding a language

1. Copy `core/klepa_core/locales/en.toml` to `<code>.toml`, where `<code>` is the ISO 639-1 code.
2. Pick the plural rule that matches the language: `one-other`, `one-few-many` or `one-few-other`. If none fits, add a rule to `PLURAL_RULES` in `locale.py`.
3. Translate the texts, fill in the plural forms and choose the private keywords. Avoid keywords that are part of common document names; in some languages the word for "personal" is part of the name of an ID card.
4. Add receipt and keyword checks to `tests/test_languages.py`.
