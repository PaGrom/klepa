# Klepa

[![CI](https://github.com/PaGrom/klepa/actions/workflows/ci.yml/badge.svg)](https://github.com/PaGrom/klepa/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)

Klepa is a family second-brain engine for AI agent hosts.

Family members send documents, photos and voice messages to a Telegram bot. Klepa keeps every original safe on the family's own Mac and files it into a shared or a personal space. An agent host, OpenClaw, answers questions about those files and keeps the family's reminders, without ever holding the keys to the family's data.

> **Status: stage 6.** Core stores what the family sends durably, runs as a launchd service, takes signed daily snapshots and reports to the owner through a service bot. Core installs its own pinned OpenClaw, starts it under launchd and checks it, with one model call, before it lets it read the family bot. The model answers people with Core's instruction and Core's own tools, each call signed: it finds a stored file, sets reminders, tracks bills and deadlines, remembers facts. Core reads what people send in a sandbox (voice messages, videos, PDFs, scans, photos, Word documents, spreadsheets), and the model gets a file as text once it is read and answers on what it says; while a long recording or scan is read, the person sees that Klepa is listening and may cancel. Photos of a document sent together become a PDF: the model puts the pages in the order they read, leaves out a second photo of one page and says which page seems missing, and Core builds the PDF from the originals once it has answered; the person changes it in words, or sends the missing page. The model provider gets no Telegram id, account name, computer name or path. It is young software: keep another copy of what you cannot lose.

## Principles

- **Originals are sacred.** Every file is written once and flushed to stable storage. The code never modifies or deletes an original, with one exception: a voice note's audio goes after 30 days, its transcript kept (`[retention]`).
- **Core decides, OpenClaw talks.** The agent host reads and answers the family bot only while Core's checks stand. Every message goes to Core first, and nothing the model did not write for that chat gets out.
- **Private where it matters.** A caption such as "just for me" puts a file, or a whole album, into the sender's personal space.
- **Nothing leaves by accident.** There is no telemetry. Secrets live in 0600 files and never reach databases, logs or error messages.
- **Crash-safe.** Every message is journaled before Core answers for it, and one that came while Core was away waits in a file. After a restart Core picks up where it stopped, without duplicates.

## How it works

```mermaid
flowchart LR
    P([family member]) <-->|messages, files| TG[Telegram<br>family bot]
    TG <--> BA[own Bot API server<br>on this Mac]
    subgraph host[Core's own OpenClaw gateway]
        OC[Agent + adapter plugin]
    end
    BA <-->|messages, answers| OC
    subgraph core[Core]
        GK[Intake<br>who may write, what to keep] -->|journal first| J[(inbound journal)]
        GK --> DB[(core.db + originals)]
        DB --> R[Readers<br>in a sandbox]
        R -->|text, search| DB
        DB -->|verified copy + signed card| DOCS[documents folder]
        T[Core's tools<br>signed calls]
        S[Supervisor]
        X[Egress proxy]
        OB[Outbox<br>reminders, buttons, files]
    end
    OC -->|every message first,<br>every turn's gate| GK
    GK -->|turns on files and replays| OC
    OC <-->|search, get, make_pdf, ...| T
    S -->|launchctl, start gate,<br>the bot's token| OC
    OC -->|heartbeat| S
    OC -->|other HTTP| X --> M[model provider]
    OB --> BA
    S -.->|alerts, buttons| SB[Telegram: a service bot,<br>or the family bot's System tab] -.-> OW([owner])
```

1. **Journal first.** OpenClaw reads the family bot, and Core's plugin in it hands every message to Core over a signed local socket. Core writes it to the inbound journal before it answers; a message Core missed waits in a file and is handed over again.
2. **Filtering.** Only messages from configured family members in a private chat are accepted. Everything else is dropped and logged without its text.
3. **Storing and reading.** Core takes a message's files, records them in `core.db`, copies them into the documents folder next to an HMAC-signed provenance card (the copy verified by SHA-256), and has them read by sandboxed readers: text, transcripts, page images. Then it starts the turn on them.
4. **The assistant.** The model answers with Core's instruction and Core's tools only. Every tool call is signed, the model provider never sees Telegram ids, usernames or last names, and all the agent host's other traffic goes through an egress proxy that lets only the model provider through, and Brave Search for the people the owner turned web search on for. A [module](docs/modules.md) has a listener of its own and reaches only the hosts the owner saw on its card.
5. **Answers.** The plugin lets out only what a turn Core admitted wrote, for that turn's chat, with no live links and no record ids. Core sends reminders, buttons and files itself.
6. **Supervision.** Core starts the gateway itself, lets it have messages only after a start gate (heartbeat, a hook probe, a model probe), and holds or stops it when it goes quiet or stops matching. The service bot tells the owner, with buttons and no model behind them. It is a second bot, or, if setup was told so, a "System" tab in the owner's chat with the family bot.

See [docs/architecture.md](docs/architecture.md) for the full design and the roadmap.

## Installing

On a Mac, in Terminal:

```bash
curl -fsSL https://github.com/PaGrom/klepa/releases/latest/download/install.sh | bash -s -- --instance family
```

It installs a pinned uv (`~/Library/Application Support/Klepa/uv/`, shared by every Klepa on the Mac), then this
Klepa's own Python and Core under `~/Library/Application Support/Klepa/family/`, checks the downloads against their
SHA-256, and starts the setup run: the bots' tokens, who is in the family, the model
(Claude or ChatGPT), reading voice messages and files, a paper copy of the signing key. It ends with Klepa running.
It also puts a small `klepa` into `~/.local/bin`, so that `klepa service status` works from anywhere
([docs/setup.md](docs/setup.md)). No `sudo`; a run that stopped goes on when you start it again. On a Klepa of this version that is installed already
it only goes on with the setup run, never reinstalling under it; on an older one it upgrades it (below). See
[docs/setup.md](docs/setup.md).

The careful way: download `install.sh` and `klepa-<version>.tar.gz` from the
[latest release](https://github.com/PaGrom/klepa/releases/latest), compare their SHA-256 with the release notes, read
the script, then run `bash install.sh --instance family --source klepa-<version>.tar.gz`.

Another Klepa on the same Mac (a test one, say) is another `--instance` name. Every step by hand:
[docs/manual-install.md](docs/manual-install.md).

A family that has the old Klepa (OpenClaw) moves over in two phases, the old one working until the last minutes:
[docs/move.md](docs/move.md).

## Upgrading

When a new version is out, the service bot says so once, with «Upgrade» and «Not now». The press is all it takes.
At the Mac, either command upgrades the Klepa named `family` to the latest release:

```bash
curl -fsSL https://github.com/PaGrom/klepa/releases/latest/download/install.sh | bash -s -- --instance family
```

```bash
"$HOME/Library/Application Support/Klepa/family/klepa" upgrade --instance family
```

What it does:
1. Puts the new version in a venv of its own, beside the one that runs.
2. Stops Klepa for a moment and copies its databases aside.
3. Starts the new version.
4. Waits up to ten minutes for it to pass its start gate.
5. If it does not pass, puts the old version and the copies back.

The service bot tells you how it went, and every step is in `logs/upgrade.log` in the data folder.

**An install set up before channel mode only** (its `[host]` has no `mode`, or `mode = "fake_api"`, or it has no
`[host]`): the versions after 0.3.65 refuse that config, so an upgrade past 0.3.65 rolls back and says why in
`logs/upgrade.log`. Upgrade in two steps: first to 0.3.65, which still runs it and can move it, then on.

```bash
"$HOME/Library/Application Support/Klepa/family/klepa" upgrade --instance family --to 0.3.65
```

```bash
"$HOME/Library/Application Support/Klepa/family/klepa" setup --instance family --from botapi
```

The second writes channel mode, builds the own Bot API server if needed, moves the family bot onto it and starts Klepa
again. Then upgrade as usual. An install made by hand, with no setup behind it, follows
[the by-hand steps](docs/configuration.md#telegram) under 0.3.65 instead: set `bot_api = "local"` and
`mode = "channel"`, then `botapi keys`, `botapi install` and `botapi use`.
[docs/architecture.md](docs/architecture.md#upgrade) has the details.

## Restoring from a snapshot

Every night Core keeps a signed snapshot of its database, with what it noted about each member, in `<documents>/_klepa/snapshots/`. The documents folder
alone is enough to bring Klepa back on another Mac:

`KLEPA_HOME` below is the program folder: `~/Library/Application Support/Klepa/<instance>` for a Klepa made by
`install.sh`, `~/Library/Application Support/Klepa` for an unnamed one made by hand.

A hand-made install has no `klepa` command (install.sh writes it), so these steps run Core's Python itself.

1. On a new Mac, install by hand up to the service ([manual install](docs/manual-install.md), steps 1–8 of
   «The steps»), with the same config and tokens. Type the signing
   key back in from paper: `"$KLEPA_HOME/venv/bin/python" -m klepa_core keys restore --config <config>`.
2. Stop Core if it runs: `"$KLEPA_HOME/venv/bin/python" -m klepa_core service uninstall`.
3. Open the pinned status card, in the service bot or, with one bot, in the System tab of your chat with the family bot: you will type its snapshot number and privacy journal. If no card is pinned there, take them from the latest status message or daily line.
4. Run `"$KLEPA_HOME/venv/bin/python" -m klepa_core restore --config <config> --snapshot <documents>/_klepa/snapshots/<day>-g<number>`
   and answer its questions. It refuses an older snapshot, or a privacy journal that is short or broken, unless you
   type `ROLLBACK`.
5. Start Core: `service install --config <config>`. Klepa holds, answering people that it will reply later, until you
   check the members and roles in the report (in the service bot, or the System tab) and press «Leave the restore».
   Without a bound service bot (two bots, never bound) no report comes: stop Core again (`service uninstall`), run
   `"$KLEPA_HOME/venv/bin/python" -m klepa_core restore --config <config> --done`, and start Core.

The db that was replaced stays in `<data_dir>/before-restore-<stamp>/`. To go back to it, stop Core and move its
`core.db` (and any `core.db-wal`, `core.db-shm`) back into `<data_dir>`.

See [Restore from a snapshot](docs/architecture.md) for what is kept, what is set aside and what is never sent again.

## Development

```bash
uv sync
uv run pytest          # unit and acceptance tests against a fake Telegram, on four workers (-n 0: one at a time)
uv run ruff check      # lint
uv run ruff format     # format
uv run mypy            # strict type check
cd tests/adapter && npm ci --ignore-scripts && npx tsc -p tsconfig.json && node --test adapter.test.ts
```

The tests against the real gateway run only where `KLEPA_TEST_RUNTIME` names an installed runtime, for example
`KLEPA_TEST_RUNTIME="$HOME/Library/Application Support/Klepa/openclaw" uv run pytest -n 4 tests/test_gateway_live.py`; `-n 0` runs one at a time. All of them are that file with
`tests/test_modules_live.py tests/test_websearch_live.py tests/test_exam_live.py` in the same call.
The tests of the real readers run only where `KLEPA_TEST_PROCESSORS` names a speech model and the programs are
installed (`uv sync --extra processing`), for example
`KLEPA_TEST_PROCESSORS=~/.cache/whisper/ggml-large-v3-turbo-q8_0.bin uv run pytest -n 0 tests/test_readers_real.py`.
The readers suite runs alone (`-n 0`). The tests against the gateway run on four workers at most. The run refuses anything else while either variable is set.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and the rules.

## Roadmap

| Stage | Scope | Status |
|---|---|---|
| 1a | Core receives files from Telegram and stores them durably | done |
| 1b | Service bot, signed daily snapshots, Core as a launchd service | done |
| 1c | OpenClaw under Core: its own install, reference config, adapter plugin, egress proxy, supervision | done |
| 2 | Processing: the model answers through Core's signed tools; transcription in a sandbox, searchable texts, progress and cancel; photo drafts to PDF; the model's background reading of photos and scans | done |
| 3 | Knowledge: facts with verified quotes, disclosure journal; import of the old Klepa's archive (`make_private` deferred: #16) | done |
| 4 | Reminders (until done, deadlines from documents, this week), self-checks, watchdog, repair, restore, fenced outbound delivery | done |
| 5 | Workflows the family teaches by example | done |
| v3 | OpenClaw as a service: Telegram through OpenClaw's own channel, every message through Core first (channel mode, the only one since #442) | done |
| Bills | Bills from documents linked to payments, a morning nudge until paid, one month and one week summary in a few sentences: what matters and what kind of time it is, never a list of reminders | done |
| 6 | Move from the old Klepa: `setup --move-from`, `move`, `move --back` | done; the old Klepa is removed after the rollback week |
| Modules | New abilities as separate modules, each person with their own (mail, spreadsheets, a proactive look twice a day). Built in: [web search](docs/architecture.md#web-search), for the people the owner names. [Modules](docs/architecture.md#modules): the owner allows each by a card, it runs in a sandbox, and [anyone can write one](docs/modules.md); `weather` and [`mail`](docs/architecture.md#mail) (Gmail and Yandex, read only) come with Klepa | web search, the module hub and mail built; a proactive look next |
| 7–11 | Maintenance agent, setup dialog (install.sh already runs a guided setup), metrics, Hermes, code generation | planned |

Stages 1–5 must pass their acceptance scenarios before any real family data is migrated.

## Security

Please report vulnerabilities privately. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE) © The Klepa contributors
