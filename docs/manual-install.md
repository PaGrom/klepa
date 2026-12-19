# Installing Klepa by hand

The installer ([setup](setup.md)) does all of this in one run. These are the same steps by hand, for a developer or
for someone who wants to see each one. Paths below use a test Klepa in `~/KlepaData-test`.

## Quick start

You need macOS (Linux works for development), Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/PaGrom/klepa.git
cd klepa
uv sync
```

Run Klepa against a **separate test bot**, never against a bot that is already in use: two pollers on one token make Telegram answer 409 to both.

1. Create a bot with [@BotFather](https://t.me/BotFather) and turn off `/setjoingroups` for it.
2. Copy [`config/example.toml`](../config/example.toml) outside the repository, for example to `~/KlepaData-test/config.toml`. Fill it in using [configuration](configuration.md).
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

Core can run under launchd, report to the owner through a second bot or a System tab in the owner's chat with the
family bot, and take a signed snapshot every night.
Core must not run in the foreground at the same time: the service holds the data directory's lock.

1. **Service bot.** One bot is enough: add `[service_bot]` with `in_family = true` and skip step 2. Alerts and the
   daily line then come to a "System" tab in the owner's chat with the family bot, but a broken family bot cannot
   report itself. For two bots, create a second bot with [@BotFather](https://t.me/BotFather), turn off `/setjoingroups`, and put its
   token into `~/KlepaData-test/keys/service-bot.token` the same way as the family bot's token. Add a `[service_bot]`
   section to the config (see [`config/example.toml`](../config/example.toml)).
2. **Bind it to the owner.** With Core stopped, run
   `uv run python -m klepa_core service-bot bind --config ~/KlepaData-test/config.toml`, open the printed link from
   the owner's own Telegram account and confirm in the terminal.
3. **Give Core its own interpreter**, so that the macOS permission for the documents folder belongs to Core alone:

   ```bash
   KLEPA_HOME="$HOME/Library/Application Support/Klepa"
   UV_PYTHON_INSTALL_DIR="$KLEPA_HOME/python" uv python install --no-bin 3.13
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
7. **Check it.** Press Status in the service bot (with one bot, in the System tab). The daily line comes at 09:00; a missing line means trouble.
   `service status` shows whether launchd runs Core; `service uninstall` stops it for good.

**A second Klepa on the same Mac** (for example a test one beside the family's) needs `instance = "<name>"` at the
top of its config, its own data folder, bots and ports, and its own program folder
(`KLEPA_HOME="$HOME/Library/Application Support/Klepa/<name>"` in step 3). Its own
Python (`"$KLEPA_HOME/venv/bin/python" -m klepa_core service status`) acts on it; any other Python's
`service restart|status|uninstall` take `--config`. See [configuration](configuration.md#top-level).

## Running the agent host

Core runs its own OpenClaw gateway, apart from any other OpenClaw on the Mac. It needs Core running as a service.

1. **Configure it.** Add a `[host]` section with `provider = "anthropic"` and `egress_allow = ["api.anthropic.com:443"]`
   ([configuration](configuration.md#host)).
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
([architecture](architecture.md#processing)). It needs Core running as a service, on macOS; photos and scans need
the agent host too. There is no OCR.

1. **The programs:** `brew install whisper-cpp ffmpeg poppler`, and Pillow in Core's environment, for Core's renderer
   of pages: `uv pip install --python "$KLEPA_HOME/venv/bin/python" '.[processing]'`. macOS's own `textutil` reads Word
   documents.
2. **A speech model** for whisper.cpp, for example `ggml-large-v3-turbo-q8_0.bin` from the whisper.cpp project.
3. **Configure it:** add a `[processing]` section with `whisper_model` ([configuration](configuration.md#processing))
   and restart Core. If something is missing, the service bot says what; the files wait and are read after a restart
   that has it.

## Upgrading

A Klepa installed by hand at 0.3.0 or later upgrades like any other:
`"$KLEPA_HOME/<its venv>/bin/python" -m klepa_core upgrade --config ~/KlepaData-test/config.toml`. Version 0.2.x has
no `upgrade` command and `install.sh` does not reach an install without a name, so the first move to 0.3.0 is done
in two commands with that release's `install.sh`:

```bash
bash install.sh --root "$KLEPA_HOME" --build-venv
```

```bash
"$KLEPA_HOME/venv-0.3.0/bin/python" -m klepa_core upgrade --config ~/KlepaData-test/config.toml --venv "$KLEPA_HOME/venv-0.3.0"
```

The new version gets a venv of its own (`$KLEPA_HOME/venv-<version>`). The `venv` from before stays until the upgrade
after next. See [the README](../README.md#upgrading).
