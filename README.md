# Klepa

[![CI](https://github.com/PaGrom/klepa/actions/workflows/ci.yml/badge.svg)](https://github.com/PaGrom/klepa/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)

Klepa is a family second-brain engine for AI agent hosts.

Family members send documents, photos and voice messages to a Telegram bot. Klepa keeps every original safe on the family's own Mac and files it into a shared or a personal space. In later stages it will let an agent host such as OpenClaw answer questions about those files, without ever holding the keys to the family's data.

> **Status: stage 2c.** Core receives files from Telegram and stores them durably, runs as a launchd service, takes signed daily snapshots and reports to the owner through a service bot. OpenClaw runs behind the gatekeeper: Core installs its own pinned OpenClaw, starts it under launchd and checks it, with one model call, before it gets messages. The model answers people with Core's instruction and can find a stored file and have Core send it back, through Core's own tools, each call signed. Core reads what people send in a sandbox (voice messages, videos, PDFs, scans, photos, Word documents, spreadsheets), and the model gets a file as text once it is read and answers on what it says; while a long recording or scan is read, the person sees that Klepa is listening and may cancel. Photos of a document sent together become a PDF: the model puts the pages in the order they read, leaves out a second photo of one page and says which page seems missing, and Core builds the PDF from the originals once it has answered; the person changes it in words, or sends the missing page. The model provider gets no Telegram id, account name, computer name or path. Run it only against test bots and with test data.

## Principles

- **Originals are sacred.** Every file is written once and flushed to stable storage. The code never modifies or deletes an original.
- **Core owns the channel.** Core is the only process that polls the family bot. From stage 1c the agent host sees Telegram only through Core's gatekeeper, with a fake token.
- **Private where it matters.** A caption such as "just for me" puts a file, or a whole album, into the sender's personal space.
- **Nothing leaves by accident.** There is no telemetry. Secrets live in 0600 files and never reach databases, logs or error messages.
- **Crash-safe.** Every update is journaled before Telegram is told it arrived. After a restart Core picks up where it stopped, without duplicates.

## How it works

```mermaid
flowchart LR
    P([family member]) <-->|messages, files| TG[Telegram<br>family bot]
    TG <--> GK
    subgraph core[Core]
        GK[Gatekeeper] -->|journal first| J[(inbound journal)]
        GK --> DB[(core.db + originals)]
        DB --> R[Readers<br>in a sandbox]
        R -->|text, search| DB
        DB -->|verified copy + signed card| DOCS[documents folder]
        GK --> Q[Host queue<br>text only, stand-ins]
        API[Telegram-shaped API<br>sanitizes: links, record ids out] --> OB[Outbox<br>hold, release] --> GK
        T[Core's tools<br>signed calls]
        S[Supervisor]
        X[Egress proxy]
    end
    subgraph host[Core's own OpenClaw gateway]
        OC[Agent + adapter plugin]
    end
    Q --> API
    OC <-->|getUpdates, sendMessage<br>via the egress proxy| API
    OC <-->|search, get, make_pdf, ...| T
    S -->|launchctl, start gate| OC
    OC -->|heartbeat| S
    OC -->|other HTTP| X --> M[Anthropic API]
    S -.->|alerts, buttons| SB[Telegram<br>service bot] -.-> OW([owner])
```

1. **Journal first.** The gatekeeper long-polls the family bot and writes each batch of updates to the inbound journal before the next poll acknowledges it.
2. **Filtering.** Only messages from configured family members in a private chat are accepted. Everything else is dropped and logged without its text.
3. **Storing and reading.** Attachments are downloaded, recorded in `core.db`, copied into the documents folder next to an HMAC-signed provenance card (the copy verified by SHA-256), and read by sandboxed readers: text, transcripts, page images.
4. **The assistant.** Members' texts, and what was read from their files, reach Core's own OpenClaw gateway through a Telegram-shaped API with an exact method allow-list; people appear there under stand-ins, never their Telegram ids. The model answers with Core's instruction and Core's tools only; every tool call is signed, and every HTTP request goes through an egress proxy that lets only the model API through.
5. **Answers.** Every message the gateway sends is stripped of links and record ids, held in Core's outbox, and released only while the gateway is RUNNING with a fresh heartbeat.
6. **Supervision.** Core starts the gateway itself, lets it have messages only after a start gate (heartbeat, a hook probe, a model probe), and holds or stops it when it goes quiet or stops matching. The service bot tells the owner, with buttons and no model behind them.

See [docs/architecture.md](docs/architecture.md) for the full design and the roadmap.

## Installing

`klepa-core setup` asks where to keep things, what to call this Klepa, the bots' tokens and who is in the family, and
leaves Klepa running: see [docs/setup.md](docs/setup.md). The manual way, step by step, follows.

## Quick start

You need macOS (Linux works for development), Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/PaGrom/klepa.git
cd klepa
uv sync
```

Run Klepa against a **separate test bot**, never against a bot that is already in use: two pollers on one token make Telegram answer 409 to both.

1. Create a bot with [@BotFather](https://t.me/BotFather) and turn off `/setjoingroups` for it.
2. Copy [`config/example.toml`](config/example.toml) outside the repository, for example to `~/KlepaData-test/config.toml`. Fill it in using [docs/configuration.md](docs/configuration.md).
3. Put the token into its file without echo and without shell history:

   ```bash
   mkdir -p ~/KlepaData-test/keys && chmod 700 ~/KlepaData-test ~/KlepaData-test/keys
   umask 077; read -rs TOKEN; printf %s "$TOKEN" > ~/KlepaData-test/keys/family-bot.token; unset TOKEN
   ```

4. Initialize and run Core in the foreground:

   ```bash
   uv run python -m klepa_core init --config ~/KlepaData-test/config.toml
   uv run python -m klepa_core run --config ~/KlepaData-test/config.toml
   ```

5. Send the bot a PDF, an album or a voice message.
6. Stop Core with Ctrl-C. It sends pending receipts before it exits.

## Running as a service

Core can run under launchd, report to the owner through a second bot and take a signed snapshot every night.
Core must not run in the foreground at the same time: the service holds the data directory's lock.

1. **Service bot.** Create a second bot with [@BotFather](https://t.me/BotFather), turn off `/setjoingroups`, and put its
   token into `~/KlepaData-test/keys/service-bot.token` the same way as the family bot's token. Add a `[service_bot]`
   section to the config (see [`config/example.toml`](config/example.toml)).
2. **Bind it to the owner.** With Core stopped, run
   `uv run python -m klepa_core service-bot bind --config ~/KlepaData-test/config.toml`, open the printed link from
   the owner's own Telegram account and confirm in the terminal.
3. **Give Core its own interpreter**, so that the macOS permission for the documents folder belongs to Core alone:

   ```bash
   KLEPA_HOME="$HOME/Library/Application Support/Klepa"
   UV_PYTHON_INSTALL_DIR="$KLEPA_HOME/python" uv python install 3.13
   uv venv --python "$(UV_PYTHON_INSTALL_DIR="$KLEPA_HOME/python" uv python find --python-preference only-managed 3.13)" "$KLEPA_HOME/venv"
   uv pip install --python "$KLEPA_HOME/venv/bin/python" .
   ```

4. **Install the service:**
   `"$KLEPA_HOME/venv/bin/python" -m klepa_core service install --config ~/KlepaData-test/config.toml`.
   It checks the tokens and the interpreter first, and excludes `keys/` from Time Machine.
5. **Allow the documents folder.** If macOS asks whether Python may open the documents folder, allow it. If the
   service bot reports that macOS denies access, allow the interpreter it names in System Settings → Privacy &
   Security → Full Disk Access. Then restart Core: `"$KLEPA_HOME/venv/bin/python" -m klepa_core service restart`.
   A new interpreter (after a Python upgrade) needs the permission again.
6. **Keep a paper copy of the signing key.** In your own terminal run
   `"$KLEPA_HOME/venv/bin/python" -m klepa_core keys paper-backup --config ~/KlepaData-test/config.toml`, write the
   lines on paper and clear the terminal. `keys restore` types them back in.
7. **Check it.** Press Status in the service bot. The daily line comes at 09:00; a missing line means trouble.
   `service status` shows whether launchd runs Core; `service uninstall` stops it for good.

**A second Klepa on the same Mac** (for example a test one beside the family's) needs `instance = "<name>"` at the
top of its config, its own data folder, bots and ports, and its own program folder
(`KLEPA_HOME="$HOME/Library/Application Support/Klepa/<name>"` in step 3). Its `service restart|status|uninstall`
take `--config`. See [configuration](docs/configuration.md#top-level).

## Restoring from a snapshot

Every night Core keeps a signed snapshot of its database in `<documents>/_klepa/snapshots/`. The documents folder
alone is enough to bring Klepa back on another Mac:

1. On a new Mac, install as above up to the service (steps 1–3), with the same config and tokens. Type the signing
   key back in from paper: `"$KLEPA_HOME/venv/bin/python" -m klepa_core keys restore --config <config>`.
2. Stop Core if it runs: `"$KLEPA_HOME/venv/bin/python" -m klepa_core service uninstall`.
3. Open the service bot's latest daily line: you will type its snapshot number and privacy journal.
4. Run `"$KLEPA_HOME/venv/bin/python" -m klepa_core restore --config <config> --snapshot <documents>/_klepa/snapshots/<day>-g<number>`
   and answer its questions. It refuses an older snapshot, or a privacy journal that is short or broken, unless you
   type `ROLLBACK`.
5. Start Core: `service install --config <config>`. Klepa holds, answering people that it will reply later, until you
   check the members and roles in the report the service bot sends and press «Leave the restore».
   Without a bound service bot no report comes: stop Core again (`service uninstall`), run
   `klepa_core restore --config <config> --done`, and start Core.

The db that was replaced stays in `<data_dir>/before-restore-<stamp>/`. To go back to it, stop Core and move its
`core.db` (and any `core.db-wal`, `core.db-shm`) back into `<data_dir>`.

See [Restore from a snapshot](docs/architecture.md) for what is kept, what is set aside and what is never sent again.

## Running the agent host

Core runs its own OpenClaw gateway, apart from any other OpenClaw on the Mac. It needs Core running as a service.

1. **Configure it.** Add a `[host]` section with `provider = "anthropic"` and `egress_allow = ["api.anthropic.com:443"]`
   ([configuration](docs/configuration.md#host)).
2. **Install the runtime:** `"$KLEPA_HOME/venv/bin/python" -m klepa_core host install --config ~/KlepaData-test/config.toml`.
   It downloads a pinned Node from nodejs.org (about 27 MB, checked against its SHA-256) and OpenClaw from npm with a
   pinned lockfile (about 640 MB), then writes the gateway's config, which OpenClaw itself may not change.
3. **Give it the model.** In your own terminal run `claude setup-token`, then
   `"$KLEPA_HOME/venv/bin/python" -m klepa_core host login --config ~/KlepaData-test/config.toml` and paste the token
   when it asks; it is not shown. Or copy the token and pipe it in, so it never meets a prompt:
   `pbpaste | "$KLEPA_HOME/venv/bin/python" -m klepa_core host login --config ~/KlepaData-test/config.toml`. Either way
   the command says how many characters it stored: compare that with the token. Never paste it into a chat. Run
   `host login` again to replace the token; a running gateway takes the new one at once.

   **Or a ChatGPT account:** set `provider = "openai"` and
   `egress_allow = ["chatgpt.com:443", "auth.openai.com:443"]` under `[host]`, then run `host login --config …`
   without a token: it shows a link and a code; sign in to ChatGPT in any browser and enter the code. OpenClaw keeps
   and refreshes the sign-in itself. A new sign-in may sign out another program on the same ChatGPT account.
4. **Pick the model.** `"$KLEPA_HOME/venv/bin/python" -m klepa_core host models --config ~/KlepaData-test/config.toml`
   lists the models the account offers; put one under `[host]` as `model = "<provider/id>"`. Klepa picks none itself.
5. **Restart Core:** `"$KLEPA_HOME/venv/bin/python" -m klepa_core service restart`. Core starts the gateway, checks it,
   and only then gives it messages. `host status` shows the runtime, the gateway, the model's token and Core's view.

**Upgrading OpenClaw.** A new engine may pin a newer OpenClaw. Stop Core, install, start Core:

1. `"$KLEPA_HOME/venv/bin/python" -m klepa_core service uninstall`
2. `"$KLEPA_HOME/venv/bin/python" -m klepa_core host install --config ~/KlepaData-test/config.toml`: it puts the
   new runtime beside the old one, stops the gateway and lets the new OpenClaw migrate its state (its Doctor keeps
   backups; what it said is in `host/logs/doctor-<version>.log` in the data folder).
3. `"$KLEPA_HOME/venv/bin/python" -m klepa_core service install --config ~/KlepaData-test/config.toml`

Core never starts a gateway on a state the pinned OpenClaw has not migrated; the service bot names these commands.

## Reading attachments

Core reads voice messages, videos, PDFs, Word documents and spreadsheets in a sandbox, and the model reads photos and
scanned pages in the background, so that search finds a file by what it says
([architecture](docs/architecture.md#processing)). It needs Core running as a service, on macOS; photos and scans need
the agent host too. There is no OCR.

1. **The programs:** `brew install whisper-cpp ffmpeg poppler`, and Pillow in Core's environment, for Core's renderer
   of pages: `uv pip install --python "$KLEPA_HOME/venv/bin/python" '.[processing]'`. macOS's own `textutil` reads Word
   documents.
2. **A speech model** for whisper.cpp, for example `ggml-large-v3-turbo-q8_0.bin` from the whisper.cpp project.
3. **Configure it:** add a `[processing]` section with `whisper_model` ([configuration](docs/configuration.md#processing))
   and restart Core. If something is missing, the service bot says what; the files wait and are read after a restart
   that has it.

## Development

```bash
uv sync
uv run pytest          # unit and acceptance tests against a fake Telegram, on every core (-n 0: one at a time)
uv run ruff check      # lint
uv run ruff format     # format
uv run mypy            # strict type check
cd tests/adapter && npm ci --ignore-scripts && npx tsc -p tsconfig.json && node --test adapter.test.ts
```

The tests against the real gateway run only where `KLEPA_TEST_RUNTIME` names an installed runtime, for example
`KLEPA_TEST_RUNTIME="$HOME/Library/Application Support/Klepa/openclaw" uv run pytest -n 4 tests/test_gateway_live.py` (about ten minutes; `-n 0` runs one at a time).
The tests of the real readers run only where `KLEPA_TEST_PROCESSORS` names a speech model and the programs are
installed (`uv sync --extra processing`), for example
`KLEPA_TEST_PROCESSORS=~/.cache/whisper/ggml-large-v3-turbo-q8_0.bin uv run pytest -n 0 tests/test_readers_real.py`.
The readers suite runs alone (`-n 0`). The gateway suite runs on four workers at most. The run refuses anything else while either variable is set.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and the rules.

## Roadmap

| Stage | Scope | Status |
|---|---|---|
| 1a | Core receives files from Telegram and stores them durably | done |
| 1b | Service bot, signed daily snapshots, Core as a launchd service | done |
| 1c | OpenClaw behind the gatekeeper: its own install, reference config, adapter plugin, egress proxy, supervision | done |
| 2 | Processing: the model answers through Core's signed tools (2a, done); transcription in a sandbox, searchable texts, attachments to the host as text, progress and cancel (2b, done); photo drafts to PDF (2c-1, done); pictures to the model, its background reading of photos and scans, titles (2c-2) | in progress |
| 3 | Knowledge: facts with verified quotes, `make_private`, disclosure journal | planned |
| 4 | Reminders and self-checks, fenced outbound delivery | planned |
| 5 | Workflows the family teaches by example | planned |
| 6–11 | Migration, maintenance agent, setup dialog, metrics, Hermes, code generation | planned |

Stages 1–5 must pass their acceptance scenarios before any real family data is migrated.

## Security

Please report vulnerabilities privately. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE) © The Klepa contributors
