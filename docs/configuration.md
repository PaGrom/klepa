# Configuration

Core reads one TOML file, passed with `--config`. Keep it **outside** the repository. Real tokens, names and Telegram IDs never go into the repository.

Start from [`config/example.toml`](../config/example.toml).

Which section drives which part of Core:

```mermaid
flowchart LR
    subgraph file[config.toml]
        TOP["timezone, locale"]
        PA["[paths]"]
        TE["[telegram]"]
        SP["[spaces]"]
        IN["[intake]"]
        RO["[rounds]"]
        SC["[schedule]"]
        SBK["[service_bot]"]
        HO["[host]"]
        PR["[processing]"]
        ME["[[members]]"]
    end
    TOP --> L["texts, month folders, the gateway's place-free zone,<br>defaults: private keywords, shared folder"]
    PA --> DATA[data and documents folders]
    TE --> GK[the family bot and its Bot API server]
    ME --> GK
    ME --> HOSTIDS["who OpenClaw admits,<br>and each member's agent"]
    SP --> SPACES["default space, shared folder's name"]
    IN --> GK
    RO --> RT["the town a look around may name"]
    IN --> INT["size limit, batch and album windows,<br>poll timeout, private keywords"]
    SC --> SNAP[daily snapshot and line]
    SBK --> SB["service part: a second bot,<br>or the family bot's System tab"]
    HO --> GW[egress proxy,<br>Core's own OpenClaw gateway]
    PR --> RD[readers and their sandbox]
```

## Top level

| Key | Required | Meaning |
|---|---|---|
| `timezone` | yes | IANA time zone, for example `"Europe/Berlin"`. The month folder of every original (`incoming/YYYY/MM`) follows local time in this zone. |
| `locale` | yes | `en`, `ru`, `sr` or `uk`. Sets what Core says, the default name of the shared folder and the default private keywords. |
| `instance` | no | This Klepa's name when several live on one Mac, for example `"family"`: a lowercase letter, then up to 15 lowercase letters, digits or `-`; `openclaw`, `botapi`, `tessdata`, `python`, `venv`, `models` and `uv` are refused. It names the launchd agents (`klepa.<name>.core`, `.watchdog`, `.gateway`, `.botapi`) and the program folder (`~/Library/Application Support/Klepa/<name>/`: Python, venv, OpenClaw, the Bot API server, tesseract's data). Without it the install keeps the unnamed agents (`klepa.core` …) and `~/Library/Application Support/Klepa/` itself. Two installs also need their own `data_dir`, bots and ports (`[host]` ports, `bot_api_port`). See [Instances](architecture.md#instances). |

## `[paths]`

| Key | Required | Meaning |
|---|---|---|
| `data_dir` | yes | Absolute path to Core's data directory. It is created with mode 0700 and must be on a local disk, never inside iCloud (`Library/Mobile Documents`) or CloudStorage (`Library/CloudStorage`). |
| `documents_dir` | yes | Absolute path to the folder where copies and signed cards appear. Core treats it as a plain folder; anything may sync it. `init` creates it. `run` never does, because a folder on an unmounted volume must not be replaced by an empty local one. |

## `[telegram]`

| Key | Required | Meaning |
|---|---|---|
| `token_file` | yes | Absolute path to a file that holds only the bot token. The file must be mode 0600. |
| `api_root` | no | Default `https://api.telegram.org`. Plain `http://` is accepted only for loopback test servers. This is the cloud: a separate service bot always uses it; with one bot the service part goes wherever the family bot goes. |
| `bot_api` | yes | `"local"`: the family bot lives on Klepa's own Telegram Bot API server (below). With `[host]`, any other value is refused; a config without `[host]` is refused when Core runs as a service. Where the bot is now is Core's own state: setup and `botapi use` move it there. |
| `bot_api_port` | no | The own server's port on 127.0.0.1. Default 8081. |

**The own Bot API server** (required). Klepa runs only on it: OpenClaw polls the family bot there in channel mode, and the bot gets files up to 2 GB instead of the cloud's 20 MB, which Core stores and backs them up like any other. `klepa setup` sets it up (its `botapi` step); by hand:

1. Get an `api_id` and `api_hash` at my.telegram.org.
2. Run `botapi keys` and type them in. They are kept in `keys/botapi.toml` (0600), never printed, and never written into the agent.
3. Run `botapi install`. It checks for cmake, gperf, openssl@3 and the Xcode command line tools. Then it builds the server at a pinned commit, which takes 10–20 minutes, and loads the launchd agent `klepa.botapi`.
4. Run `botapi use`. It stops Core, takes the bot off the cloud (`logOut`), checks the own server, and starts Core again on it.

While the bot is on the own server, Core checks the server every 30 seconds and tells the owner when it does not answer. It never moves the bot back to the cloud by itself: OpenClaw's address for the bot is fixed in its config. `botapi leave` is refused for the same reason (#442). A Core whose state says the bot is on the cloud, after a restore of an older snapshot for example, refuses to start until `botapi use` moves it back.

## `[spaces]`

| Key | Default | Meaning |
|---|---|---|
| `default` | `"shared"` | Where a file goes when its caption has no private keyword: `"shared"` or `"personal"`. |
| `shared_folder` | from the locale | Name of the shared folder inside `documents_dir`, for example `Shared`. |

## `[intake]`

| Key | Default | Meaning |
|---|---|---|
| `max_file_bytes` | `20971520` | Files above this size are recorded as `too_large`, and the sender is asked to send them another way. The Bot API does not hand bots files over 20 MB. On Klepa's own Bot API server, where the family bot always is, this does not count: the limit there is 2000 MB. |
| `batch_window_seconds` | `2.0` | Attachments of one chat that arrive less than this apart become one message for the model. |
| `album_quiet_seconds` | `60` | Album items are copied only after no new item of that album has arrived for this long, so a late private caption still keeps the whole album out of the shared folder. |
| `poll_timeout_seconds` | `30` | Long-polling timeout for `getUpdates`. |
| `private_keywords` | every locale's | Caption words that make a file, or a whole album, personal. They match whole words, ignoring case and spacing. By default the words of every language Core knows, the install's own first, so "just for me" works in a Russian Klepa and «только мне» in an English one; a list here replaces them. |

## `[reader]`

| Key | Default | Meaning |
|---|---|---|
| `archive_per_hour` | `12` | Background turns an hour for the archive: readings of the old Klepa's records, groups of its photos, and the extractions of facts from its files and migrated notes (#419). It keeps a share of the model account for people, since they talk through the same account. A person's own file is read, and its facts found, whatever the pace. After a move the old archive is read at this pace: count turns, not records: a photo takes a reading and an extraction, so 500 photos take some 1,000 turns, three to four days at 12 an hour. |
| `day_notes` | `[]` | The members, by `person_id`, whose days become a note (#1031): each night up to four of their own sentences, word for word, go into their own agent's notes on this Mac. Nobody else's Klepa reads them. Nobody is told by Klepa itself, unless `day_notes_notice` is on. |
| `day_notes_notice` | `false` | With `true`, Klepa tells each member in `day_notes` once, in the evening, what she is going to note, where it lies and how to stop it. No day counts before that message has reached them. |

## `[retention]`

| Key | Default | Meaning |
|---|---|---|
| `voice_days` | `30` | After how many days a voice note's audio is removed (#392). Its record, transcript and card stay: search finds it and Klepa reads its words. A record imported from the old Klepa counts from its import. One with no transcript is kept, the owner told once, and removed at three times this anyway. Only Telegram's own voice formats are voice notes; other audio is kept. A whole number, at least 1. |

## `[web_search]`

Optional (#63). [Architecture](architecture.md#web-search) says what a search may carry.

| Key | Default | Meaning |
|---|---|---|
| `people` | `[]` | The `person_id`s of the members who may search the web through Klepa. The card in the service chat (Modules, About: Web search) and `klepa web-search on` and `off` write it. Search needs Brave's key too, in `keys/brave.key` (sent in the service chat, or `klepa web-search key`); without it nobody searches. The gateway may then reach `api.search.brave.com:443` besides `egress_allow`. |
| `month` | `1000` | How many searches the household may make in any 31 days, all people together (#638). A whole number, at least 1. Used up, Klepa says so, and from when she can search again. |

## `[rounds]`

Optional (#638). Klepa's [looking around by herself](architecture.md#the-rounds) is off for everybody until the owner gives it to somebody in the service chat (Modules, Writing first), and no key here turns it on.

| Key | Default | Meaning |
|---|---|---|
| `town` | none | Where the family lives, 40 characters at most. A look around may name it in a question to the web or to a module, for "is the museum open" finds nothing without a town. It need not be set: Klepa goes by what the family told her or its papers say, and for the days of a trip by the town of the trip. What somebody says of their home goes before this line, and this line before a paper. When nothing says it, she may ask for it once, for the whole family. |

## `[schedule]`

| Key | Default | Meaning |
|---|---|---|
| `snapshot_at` | `"03:30"` | Local time (`HH:MM`) of the daily signed snapshot of `core.db`. `"off"` disables it. |
| `full_path_at` | `"03:50"` | Local time of the daily full path: a test file saved, read, found and deleted in the service space `test`. `"off"` disables it. Needs processing. |
| `daily_line_at` | `"09:00"` | Local time of the daily check: the service bot's [status card](architecture.md#service-bot-and-health) is brought up to date, silently, and the owner gets a message only when something is wrong. `"off"` disables the check, its message and the card; the Status button still answers. Needs the service bot. |
| `release_check_at` | `"10:30"` | Local time of the daily look for a newer Klepa release on GitHub (plain GETs of the public releases API and, when there is one, of its changelog; nothing about the install is sent). A newer one is offered once, with «Upgrade» and «Not now». `"off"` disables it; the button «Check for updates» in the service chat looks at any time. Needs the service bot. |

## `[service_bot]`

Optional. Without it Core runs without a service bot, and alerts are only logged. It has two forms:

- **One bot:** `in_family = true` and nothing else. Alerts, the status card and the Status button come to a "System"
  tab in the owner's chat with the family bot ([architecture](architecture.md#service-bot-and-health)). No binding
  is needed, and `service-bot bind` refuses to run. A broken family bot cannot report itself.
- **Two bots:** the keys below.

| Key | Required | Meaning |
|---|---|---|
| `in_family` | no | `true`: one bot, as above. It takes no other key. |
| `token_file` | yes, with two bots | Absolute path to a file that holds only the service bot's token, mode 0600. It must differ from `telegram.token_file`. A missing or unreadable token turns the service bot off; Core keeps running, and the family bot tells the owner. |
| `api_root` | no | Defaults to `telegram.api_root`. |

## `[host]`

Required. Members' text goes to Core's own OpenClaw gateway in channel mode ([architecture](architecture.md#host-interface)). A config without it still loads, so setup can read it before writing this section, but `service install` and `run` refuse it.

| Key | Default | Meaning |
|---|---|---|
| `api_port` | — | No longer used (#442): an older config may still have it, and nothing reads it. |
| `proxy_port` | `19202` | The egress proxy on `127.0.0.1`, the host's proxy for all its HTTP. |
| `egress_allow` | `[]` | Exact `"name:port"` destinations the host may reach through the proxy, for example `"api.anthropic.com:443"`. No masks and no addresses: the proxy lets nothing through to this Mac. |
| `socket` | `<data_dir>/run/adapter.sock` | The adapter plugin's Unix socket, in a directory of its own (0700). The path must fit in 103 bytes. |
| `gateway` | `"launchd"` | Core runs its own OpenClaw gateway under launchd (install it with `host install`). `"external"` is refused (#442): Core gives the bot's token only to the gateway it runs itself. |
| `gateway_port` | `19300` | The gateway's own port on `127.0.0.1`. OpenClaw also takes some ports above it, so keep it well away from another OpenClaw's (18789 by default). |
| `provider` | — | Whose model: `"anthropic"` (Anthropic's API, logged in with a setup-token) or `"openai"` (a ChatGPT account, signed in by a device code). Needed while `model` is unset; `model` implies it. |
| `model` | none | The one model the gateway may use, `anthropic/<id>` or `openai/<id>`: one the account offers, as `host models` lists them. Klepa names no model of its own and picks none: until it is set, Core starts no gateway and says so. |
| `runtime_dir` | `~/Library/Application Support/Klepa/openclaw` | Where `host install` puts Node, OpenClaw and the adapter plugin. |
| `mode` | required | `"channel"`, the only mode: OpenClaw polls the family bot itself through the own Bot API server, and Core gives it the bot's token only while the plugin and the start gate stand (architecture: Channel mode). It needs `telegram.bot_api = "local"`. A missing `mode` or `"fake_api"` (v2) is refused with what to set, never read as channel mode (#442). The one-bot service works in it: the System tab comes through OpenClaw's channel, which stays open while Klepa is paused. |
| `reactions` | `false` | With `true`, Klepa sees a member's reactions to her messages (#1255). Each member is told so once, outside quiet hours, and nothing of theirs is read before that message has reached them. After three bad ones of a kind she may ask once whether to change something, and learns only what they answer. They turn it off for themselves in words. |
| `channel_preview` | `false` | No longer needed (since 1b-6): an older config may still have it, and it changes nothing. |

At its first `run` or `host install` with this section Core makes a secret, 0600 in `keys/`: `adapter.key`, which signs the messages between the adapter plugin and Core. The host's configuration points at the file; it never goes into chats, logs or the repository. An install from before #442 may still have `host-bot.token` beside it: nothing reads it any more.

The gateway reaches the model only through the egress proxy, so `egress_allow` needs `"api.anthropic.com:443"` for Claude; `host install` warns without it. A ChatGPT model needs exactly `"chatgpt.com:443"` (the model) and `"auth.openai.com:443"` (where OpenClaw refreshes the sign-in), and the config is refused without them. Its own files live in `<data_dir>/host/`, which Core writes and the gateway may not change.

## `[processing]`

Optional, macOS only. With it, Core reads what people send, in a sandbox: voice messages and the sound of videos are transcribed, PDFs, photos, Word documents and spreadsheets give their text, and search finds a record by what it says ([architecture](architecture.md#processing)). Without it nothing is read, and search knows a record by its name and caption.

| Key | Default | Meaning |
|---|---|---|
| `whisper` | `/opt/homebrew/bin/whisper-cli` | whisper.cpp's program (Homebrew's `whisper-cpp`). |
| `whisper_model` | none | The speech model, a whisper.cpp ggml file such as `ggml-large-v3-turbo-q8_0.bin`. Without it voice messages wait unread. |
| `ffmpeg` | `/opt/homebrew/bin/ffmpeg` | Turns a recording or a video's sound into the WAV whisper reads, and a HEIC photo into PNG. |
| `ffprobe` | `/opt/homebrew/bin/ffprobe` | Reads an image's size before it is drawn, and whether a video has sound. |
| `pdftotext` | `/opt/homebrew/bin/pdftotext` | Poppler's: a PDF's text layer. |
| `pdftoppm` | beside `pdftotext` | Poppler's: draws a PDF's page for the model to look at (stage 2c-2). |
| `pdfseparate` | beside `pdftotext` | Poppler's: copies a PDF's pages out one by one, for a cut (#126). |
| `pdfunite` | beside `pdftotext` | Poppler's: joins the copied pages into the cut's PDF (#126). |
| `pdfinfo` | beside `pdftotext` | Poppler's: says whether a PDF from a mail holds a program, before it is kept (#986). |
| `textutil` | `/usr/bin/textutil` | macOS's: Word, RTF, OpenDocument text and HTML as text. |

The model reads photos and scanned pages, so there is no OCR to set up. A config that still has `ocr_languages`, `tesseract`, `ocrmypdf` or `tessdata` here loads as before: Core logs one line at its start that they do nothing. An upgrade does not remove a `tessdata` folder left in the program folder; it can be deleted.

The sandbox lets a reader read, of the home folder and the other hidden folders, only its job, the programs and the speech model themselves, and Core's interpreter and environment. Core reads nothing, and says so, when one of these is the home folder or holds Core's data or documents folder, which it would open, or when the speech model is inside Core's data or documents folder, which the readers never see. So keep the programs outside the home folder (Homebrew's are) or in the engine's environment, and the model outside Core's folders. Whatever is missing, Core says once through the service bot; the originals it would read wait and are read after a start that has it.

## `[[members]]`

One table per family member. Exactly one member has the role `owner`.

| Key | Required | Meaning |
|---|---|---|
| `person_id` | yes | Stable id, `^[a-z0-9_-]{1,32}$`. Used in space names such as `personal:<person_id>`. |
| `telegram_id` | yes | The member's Telegram user id. Only private messages from this id are accepted. |
| `name` | yes | Display name; also the name of the member's personal folder. |
| `role` | no | `owner` or `member` (default). |

## Commands

`klepa` is the install's own command (`"$HOME/Library/Application Support/Klepa/<name>/klepa"`, or just `klepa` once
`~/.local/bin` is on the PATH, see [setup](setup.md)); the `uv run` lines are for a source checkout.

```bash
uv run python -m klepa_core init --config PATH   # create the data layout, the signing key, core.db and the documents folder; keep keys/ out of Time Machine
uv run python -m klepa_core run --config PATH    # run Core in the foreground until SIGINT or SIGTERM
uv run python -m klepa_core service-bot bind --config PATH      # bind the service bot to the owner's chat; stop Core first (two bots only)
klepa service install --config PATH [--python P] # check, install and start the launchd agent
klepa service restart [--config PATH]            # for example after allowing the documents folder
klepa service status [--config PATH]
klepa service uninstall [--config PATH]          # stop Core for good and remove the agent
# with --config these act on that config's instance; without it, an install's own command acts on its own
# install (#488), and any other Python on the unnamed install; they print the install they act on. With several
# Klepas here the short `klepa` is the family's: for another one say `klepa --instance NAME service ...`
# the other commands refuse a config of another install, and name that install's command: each runs its own version
klepa keys paper-backup --config PATH            # print the signing key for a paper copy; run it yourself
klepa keys restore --config PATH                 # type the paper copy back in (stdin)
klepa restore --config PATH --snapshot DIR       # restore from a snapshot; Core stopped (service uninstall)
klepa restore --config PATH --done                 # leave the hold after a restore without a service bot; Core stopped
klepa host install --config PATH                 # put the gateway's Node, OpenClaw, adapter and config in place
klepa host login --config PATH                   # give the gateway the model's setup-token: pasted without echo, or piped in
klepa host models --config PATH                  # the models the signed-in account offers: one of them goes in host.model
klepa host status --config PATH                  # the runtime, the launchd agent, model access, Core's view
klepa host uninstall --config PATH               # unload the gateway; refused while Core runs, which would load it again
klepa web-search key --config PATH               # store Brave's Search API key: pasted without echo, or piped in; not tried. The service chat does it without a command
klepa web-search on --person ID --config PATH    # web search for a member (off: no longer); counts from the next restart
klepa web-search status --config PATH            # who has it, their searches today, the household's month, whether there is a key
klepa module check MODULE --config PATH          # start a module once with no network and print the card you would get, with its details; MODULE is its folder, or `weather` or `mail`, which come with Klepa
klepa module install MODULE --config PATH        # ask for it: Core sends the card to your service chat, and your press there installs it; again for an update (for one that came with Klepa she sends that card herself)
klepa module on ID --person WHO --config PATH    # turn it on for a member, with what it needs (off: no longer); nothing restarts. `links`, a part of Klepa, is turned on so too: she looks at the links that member sends her. The button Links in the service chat does the same without a command
klepa module remove ID --config PATH             # remove it, with all it kept
klepa module list --config PATH                  # what is installed, and who has it
klepa botapi keys --config PATH                  # type the own Bot API server's api_id and api_hash (no echo)
klepa botapi install --config PATH               # build Telegram's Bot API server and load its agent
klepa botapi use --config PATH                   # move the family bot onto it (Core is stopped meanwhile)
klepa botapi leave --config PATH                 # refused: Klepa runs only on its own Bot API server (#442)
klepa botapi status --config PATH                # which server the family bot is on
```

Exit codes:
- `0` — normal exit;
- `2` — invalid config or key file;
- `3` — another Core already runs on this data directory;
- `4` — the service bot was not bound;
- `5` — launchd refused the agent, or the interpreter cannot run Core;
- `6` — the gateway's runtime could not be installed, or OpenClaw refused a step;
- `7` — the own Bot API server lacks something (a build tool, its keys, an answer), or a switch did not happen.
