# Setting up a Klepa

`klepa setup` asks, one question at a time, everything a Klepa needs and leaves it running under launchd. It
speaks the Mac's language (English, Russian, Ukrainian or Serbian; English for any other) and asks no language
question: Klepa answers each person in the language they write in.

**The `klepa` command** (#242). install.sh writes each install's own command into its program folder:
`"$HOME/Library/Application Support/Klepa/<name>/klepa"` (the unnamed install: `…/Klepa/klepa`). Every command in
these docs and in Klepa's own messages is that one; its messages give the full path and the real config, ready to
paste: Core cannot know what a person's Terminal has on its PATH.

**`klepa` from anywhere** (#464). install.sh also writes `~/.local/bin/klepa`, for every Klepa on the Mac:

```mermaid
flowchart LR
    T["klepa … in a Terminal<br/>(~/.local/bin/klepa)"] --> N{"--instance NAME given?"}
    N -- yes --> I["that Klepa's own command<br/>…/Klepa/NAME/klepa"]
    N -- no --> C{"how many Klepas here?"}
    C -- one --> I1["its command"]
    C -- several --> F{"one named family?"}
    F -- yes --> I2["the family's"]
    F -- no --> S["stops and names them"]
    T -. "upgrade --instance NAME" .-> I
    I --> P["the Python that Klepa's agent runs"]
    I1 --> P
    I2 --> P
```

```bash
klepa service status
```

```bash
klepa --instance test service status
```

It runs the install's own command, so the version is that install's. A command given another install's config, or
`setup` for another name, is refused and says what to run instead: it would run one Klepa with another's program.
With several Klepas, `klepa service uninstall` alone means the family's. If `~/.local/bin` is not on the PATH,
install.sh says which line to add to `~/.zshrc`; it never edits a shell file. A file or link named `klepa` there that
is not Klepa's stays as it is. An upgrade writes the file too. To be rid of it, delete the file: the next install or
upgrade makes it again. When the last Klepa is removed, delete it too. An older installer never replaces the file of
a newer one.


```bash
curl -fsSL https://github.com/PaGrom/klepa/releases/latest/download/install.sh | bash -s -- --instance family
```

`install.sh` gets everything setup needs and then starts it; run again, it goes on where it stopped:

```mermaid
flowchart TD
    A["install.sh --instance family"] --> B{"macOS? the name valid?"}
    B -- no --> X["stops, saying why; nothing written"]
    B -- yes --> K{"installed already?<br/>(its Core agent exists)"}
    K -- "yes, this version<br/>(asked of the python its agent runs)" --> R
    K -- "yes, newer" --> X2["stops: this installer is older"]
    K -- "yes, older" --> UP["builds venv-&lt;version&gt; beside the old one,<br/>then klepa_core upgrade (see docs/upgrading.md)"]
    K -- no --> U["uv 0.10.2: downloaded once, checked against its pinned SHA-256<br/>(~/Library/Application Support/Klepa/uv/)"]
    U --> T["klepa-&lt;version&gt;.tar.gz from the release,<br/>checked against the release's SHA256SUMS (or --source FILE)"]
    T --> P["this Klepa's own Python 3.13 and a venv for this version<br/>(~/Library/Application Support/Klepa/family/venv-&lt;version&gt;)"]
    P --> D["the locked dependencies, by hash (uv.lock), then Core's wheel,<br/>built by hash-pinned build tools (build-requirements.txt)"]
    D --> S{"a terminal?"}
    S -- "yes (also under curl | bash: the terminal's own device)" --> R["klepa_core setup --instance family"]
    S -- no --> H["prints the setup command to run"]
```

Nothing is written outside `~/Library/Application Support/Klepa/` and a temporary folder that is removed, but
`~/.local/bin/klepa` (above); no `sudo`,
and the shell's own files are not touched. From a clone, for development: `uv sync --extra setup`, then
`uv run python -m klepa_core setup`.

## What it asks

```mermaid
flowchart TD
    I["Name of this Klepa<br/>(default family; a name another Klepa uses is refused)"] --> C
    C["checks<br/>macOS, other Klepas on this Mac, free ports, time zone"] --> F
    F["folders<br/>data (~/Klepa/&lt;name&gt;, never iCloud), documents"] --> B
    B["bot<br/>family bot token (hidden), its @name confirmed,<br/>a token another program uses needs a typed yes;<br/>channel mode on the own Bot API server written now"] --> M
    M["members<br/>owner first, then anyone else:<br/>each sends the bot a 4-digit code within 15 minutes"] --> S
    S{"service-bot<br/>one bot or two?<br/>(the price of one is said)"} -->|one bot, the default| SF["the owner's System tab<br/>in the family bot's chat"] --> MO
    S -->|two bots| ST2["the second bot's token,<br/>then the owner connects its chat"] --> MO
    MO["model<br/>Claude (paste a setup-token) or ChatGPT (sign in by a code, now or later),<br/>then one of the models the account offers"] --> R
    R["reading<br/>Homebrew's whisper-cpp, ffmpeg, poppler and the speech model (checked by size and SHA-256), or skip"] --> BA
    BA["botapi (required)<br/>what the build lacks installed from Homebrew,<br/>what the server is for, then api_id and api_hash<br/>from https://my.telegram.org (hidden),<br/>the server built (10 to 20 minutes) and started,<br/>the family bot moved onto it from the cloud"] --> P
    P["paper<br/>the signing key's lines, to write on paper"] --> ST
    ST["start<br/>installs the launchd agents, waits until the model answers (up to 10 minutes)"]
```

- One bot or two (`--service-bot family|separate` without a terminal). With one bot, alerts, the status card and the
  Status button come to a "System" tab in the owner's chat with the family bot: no second token, no code. Only the
  owner's chat gets tabs ("Klepa" and "System"); every other member's chat stays a plain chat. Its price:
  a broken family bot (a revoked token, another program polling it) cannot say so itself. With two bots, a second bot
  from @BotFather carries them, and the owner connects its chat with a code; each bot tells the owner when the other
  one fails.
- Channel mode only (#442, #536). OpenClaw talks to Telegram for the family bot, on Klepa's own Telegram Bot API
  server: the config's `[host]` says `mode = "channel"` and `[telegram]` says `bot_api = "local"`. Setup always writes
  both, since channel mode needs the own server in the same file. A config without them is refused with what to set.
- **An install set up before channel mode only** (a `[host]` with no `mode`, or `mode = "fake_api"`): Core refuses to
  start until `klepa setup --instance <name> --from botapi` runs. That one command writes channel mode, builds the own
  server if needed, moves the family bot onto it and starts Core again.
  Run it under 0.3.65: the versions after it refuse such a config, so an upgrade straight past 0.3.65 rolls back
  ([Upgrading](upgrading.md) has the two steps).
- The botapi step is required. It first says what the server gives (files up to 2 GB; Telegram's cloud gives a bot
  up to 20 MB) and costs (one build, one more service). It installs what the build lacks, says where the keys come
  from, and asks for the `api_id` and `api_hash` from https://my.telegram.org (the owner's, not the bot's; hidden;
  kept in `keys/`). Then it builds Telegram's server, starts its launchd agent and moves the family bot: the cloud
  lets it go (`logOut`) only once the own server answers, and the own server must take it (`getMe`).
- Telegram gives a bot back to the cloud only ten minutes after it left, so once the bot has moved setup asks the own
  server about it, never the cloud (`--from bot`, `--from members`; after a move also `--from old-bot`, `--from
  old-members`). If the own server refused the bot and a step has to ask the cloud within those ten minutes, setup
  says to wait, not that the token is wrong.
- The build needs Homebrew's `cmake`, `gperf` and `openssl@3`, which the step installs, and Xcode's command line
  tools and Homebrew itself, which the person installs: the step stops with what to run before it asks for the keys,
  and setup goes on at that step when run again. A server built already needs none of them. What goes wrong here is
  said in the Mac's language, with the program's own words after it.
- Run again, the step changes nothing for a bot already on the own server. If the own server refuses the bot after the
  cloud let it go (most likely a mistyped `api_id` or `api_hash`), the next run asks the keys again and does not ask
  the cloud: it would refuse for ten minutes. `--from bot` with another bot's token lets the old bot leave the own
  server and moves the new one; any other `--from` on an install set up before this moves the bot first.
- Secrets (bot tokens, the setup-token, the server's keys) are typed hidden or piped in; they are never a flag, never shown and never
  written anywhere but their 0600 key files.
- Pairing: the setup run reads the family bot's messages itself while Core is not running. Only the code, from a
  private chat, counts; another sender and a wrong code are passed over, and nobody's id is guessed.
- A bot token that another Klepa on this Mac or the old Klepa uses, or that another program is polling right now,
  is never taken silently: two programs on one bot take each other's messages.

## Stopping and going on

What is done, and the answers (never a secret), are kept in
`~/Library/Application Support/Klepa/<name>/setup.json`. A step is marked done only after it finished, so after
Ctrl-C, a lost connection or a refused token the next run goes on at that step.

```mermaid
stateDiagram-v2
    [*] --> Asking
    Asking --> Done: step finished, marked
    Asking --> Undone: Ctrl-C / failed (said why)
    Asking --> Later: "later" (ChatGPT sign-in), start waits for it
    Undone --> Asking: setup again
    Later --> Asking: setup --from model
    Done --> Asking: setup --from step
```

- `setup --instance <name>` again: goes on where it stopped; a finished setup says so and changes nothing.
- `setup --instance <name> --from <step>`: that one step again, the others keep what they did. `--from bot` gives
  the family Klepa a new bot token and keeps the paired members; `--from members` adds someone. On a Klepa that is
  already running, setup first stops Core (one program per bot) and ends by starting it again with what changed.
- Running `setup` again without `--instance` offers the Klepa this Mac already set up, never a second one.

## Moving from the old Klepa

`klepa setup --move-from ~/.openclaw` prepares an install that takes over the old Klepa's bot, people,
reminders and notes, without touching the old Klepa: its token is read but not written, its people are not paired
(their names are asked instead), and Core is not started. It ends with the move file to complete, then `klepa
move`. The steps and the move file are in [move.md](move.md).

## The model

The person picks the model account, Claude or ChatGPT, and signs in. Then setup asks which model, from the models
that account offers as OpenClaw's catalog lists them (`models list --provider <provider> --json`, available ones
only). Klepa names no model and preselects none: a list or a default of its own would outlive the model. When the
list cannot be read, or the ChatGPT sign-in is left for later, the step stays undone and Klepa does not start:
`setup --instance <name> --from model` finishes it. `host models` lists the account's models again; `host.model` in
the config changes the choice, then `service restart`.

```mermaid
flowchart TD
    A[Claude or ChatGPT?] --> B[host install: the gateway, no model yet]
    B --> C{sign in now?}
    C -- later --> U[model step undone: Klepa does not start]
    C -- now --> D[OpenClaw lists the account's models]
    D -- none read --> U
    D -- the list --> E[the person picks one, nothing preselected]
    E --> F[config: host.provider + host.model]
    F --> G[start]
    U -. setup --from model .-> A
```

## Web search

Klepa can look things up on the internet for the people you choose. It is off until you turn it on.

In the service chat press **Modules**, then **About: Web search**, then **Connect**. Klepa says there where to get a key
from [Brave Search API](https://brave.com/search/api/) and waits three hours for it. Send it alone in a message: Klepa
takes it out of the chat, tries it with one search, and shows a button for each person. After the first **Turn on** she
restarts by herself, when she is talking to nobody, and writes when search is there. No model sees the key, but it passes
through Telegram's servers. The same card turns search off, which counts at once, and takes a new key.

If the key is not to pass through Telegram, do it at the Mac:

1. Store the key. It is not shown as you paste it, and this way nobody tries whether it works.

   ```bash
   klepa web-search key --config PATH
   ```
2. Turn search on for a person, by their `person_id` in the config, and restart Klepa.

   ```bash
   klepa web-search on --person ID --config PATH
   ```
   ```bash
   klepa service restart --config PATH
   ```

Set a monthly spending limit at Brave: it is the one that holds for money. Klepa herself stops at 1000 searches of the
household in any 31 days (`[web_search] month` in the config), and at 100 a day for one person.

`klepa web-search status` says who has it, how many searches they made today, and how much of the month is used;
`klepa web-search off --person ID` turns it off. A query goes to Brave with your Mac's address. Klepa refuses one with a Telegram id, username or last name
of the family, an e-mail address or a long number, and tells the model to leave names out; a first name, or something
private said in plain words, it cannot tell by its form ([architecture](architecture.md#web-search)).

## Without a terminal

`--yes` takes every default; answers come from flags (`--data-dir`, `--documents-dir`, `--timezone`,
`--model claude|chatgpt`, `--model-id <provider/id>`, one the account offers and required with `--yes`, `--reading/--no-reading`,
`--service-bot family|separate`, required with `--yes`; with `--move-from` also `--move-owner <Telegram id>`, required, and
`--locale en|ru|uk|sr`) and secrets from stdin, one per line in the order asked: the
family bot's token, then the service bot's with `--service-bot separate` only, then the model's setup-token, then the
own Bot API server's `api_id` and `api_hash` (#536; asked again only after the server refused the bot). A missing
answer is an error naming its flag; nothing waits for input that cannot come. The signing key's paper lines are
never printed there (they would land in a log): the `paper` step stays to do at a terminal.
