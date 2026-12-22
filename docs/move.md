# Moving from the old Klepa

A family that has the old Klepa (OpenClaw in `~/.openclaw`) moves to a clean new install in two phases. The old
Klepa keeps working through the first; the second stops it and starts the new one with the same bot, in one command
that can be run again until it is done.

```mermaid
flowchart LR
    subgraph P1["Phase 1: prepare (days before)"]
        S["setup --move-from ~/.openclaw"] --> F["the move file<br/>data_dir/move.json"]
        F --> H["completed by hand"]
        H --> C["move --check"]
    end
    subgraph P2["Phase 2: cut-over (minutes)"]
        M["move"] --> R["report in the System tab"]
    end
    C --> M
    M -. emergency .-> B["move --back"]
```

The old Klepa is only read (its database opened read-only, its folders never written) until the cut-over stops it.
Nothing of the old Klepa is ever deleted: after a move it is stopped and disabled, and `move --back` starts it again.

## Phase 1: `setup --move-from`

```bash
"$HOME/Library/Application Support/Klepa/<name>/klepa" setup --move-from ~/.openclaw
```

The steps: `checks`, `folders`, `old-bot`, `old-members`, `model`, `reading`, `botapi`, `paper`, `prepare`.
`setup --from <step>` does one again: an install prepared this way keeps to these steps.

- **checks** also asks the family's language (Klepa's texts, the move report), the Mac's first language as the
  default: on a Mac set to English, a Russian-speaking family's Klepa would otherwise speak English (#414). A rerun
  keeps the language chosen; `setup --from checks --locale <code>` changes it, and a prepared install's config with it.

- **old-bot** reads the family bot's token from the old Klepa (inline, a token file, or its secret store) and asks
  Telegram whose it is; the owner confirms the bot's @name. The token stays in memory: this install's token file is
  written only at the cut-over, when the old Klepa has stopped. The config gets one bot (the System tab in the
  owner's chat), channel mode, and the own Bot API server (`bot_api = "local"`).
- **old-members** takes the people the old Klepa answers (its allow list): each one's name is asked, with Telegram's
  first name as the default, and the owner is chosen (`--move-owner <Telegram id>` without a terminal, #404). No pairing: the old Klepa still owns the bot's updates.
- **model**: the provider defaults to the old Klepa's, and the gateway is installed (its own token takes the bot's id
  from the old token). With ChatGPT, the sign-in and the model wait for the cut-over, whose first step they are:
  the old Klepa still answers meanwhile, since two sign-ins of one account coexist (#406).
- **botapi**: what the own Bot API server is for, its keys (api_id and api_hash from https://my.telegram.org, not
  shown), the build's programs from Homebrew, and its build.
- **prepare**: the data layout, the old Klepa's documents and notes imported (`import-vault`, a copy; refused when
  its workspace is not there, a drive not mounted), and the move file drafted. Core is never installed or started on this path.
  Photos one person sent within a minute are grouped: once Klepa runs and has read them, a background turn makes a
  PDF of each document photographed in several pages, kept in the archive and sent to nobody (#412; see
  architecture.md, "Photos of one document").
  The archive is read in the background at `reader.archive_per_hour` turns an hour (12 by default, #419). The family
  talks through the same model account, so the archive must not use it up. Count turns, not records: a photo takes a reading and an extraction, so 500 photos take three to four days.

A documents folder inside the old Klepa's workspace is refused.

## The move file

`<data_dir>/move.json`, readable by its owner only, never replaced by a second draft. It says what the move makes of
the old Klepa:

```json
{
  "version": 1,
  "old": "/Users/someone/.openclaw",
  "old_agents": ["ai.openclaw.gateway"],
  "jobs": [
    {"job_id": "a1", "name": "Pills", "fingerprint": "…", "action": "reminder", "reason": "rules", "by": "rules",
     "reminder": {"recipients": ["member2"], "text": "Remind about the pills", "rule": {"kind": "daily"},
                  "start": "2026-12-20", "at": "10:30", "until_done": false,
                  "old_next": "2026-12-20T10:30:00+01:00", "old_status": "ok"}},
    {"job_id": "b2", "name": "Old test", "action": "skip", "reason": "disabled"},
    {"job_id": "c3", "name": "Dose", "action": "unmapped", "reason": "command job"}
  ],
  "habits": [{"person": "owner", "kind": "length", "value": "short answers",
              "quote": "Prefers short answers.", "source": "USER.md"}],
  "facts": [{"person": "owner", "space": "shared", "statement": "the car is blue",
             "quote": "Our car is blue.", "source": "USER.md"}],
  "left_out": [],
  "sources": {"USER.md": "…", "MEMORY.md": "…", "instructions:111111": "…"}
}
```

- **Jobs** are mapped by fixed rules: a yearly, daily or every-N-days cron, an `every` of whole days, and a one-time
  `at` in the future become reminders; a disabled job, a past one and OpenClaw's own heartbeat are skipped with
  their reason. Anything else is `unmapped`, with what the rules could not read (a command job, a schedule they do
  not name, a recipient outside the family, a time zone other than the install's), and needs a hand: make it a
  `reminder` or a `skip` with a reason.
- **Habits and facts** come from the old Klepa's notes and each person's instructions (`sources`). Each needs a quote
  found word for word in its source, as Memory requires of anything it keeps; a fact's numbers must be in its quote.
  Moved ones are marked `migrated` and a fact moved this way is `confirmed`.
- **`old`** names the old Klepa the file was drafted from; `move` refuses a file of another one, and the commands
  read the old Klepa `setup --move-from` named, so a rehearsal on a copy never touches the real one.
- **`old_next`** is the old Klepa's next run as it is at the cut-over: for a job unchanged since the draft it is taken
  fresh from the old Klepa then (and an every-N-days run starts from it). On a hand-made entry it is the hand's: null,
  or a time with its offset.
- **`move --check`** says what is still wrong, naming jobs and items by their name and index, never their text, and
  which jobs changed since the draft (the rules will map those again). Quotes are checked against the old Klepa's
  notes as they are now: it rewrites them itself. One habit of a kind per person.

## Phase 2: `klepa move`

```bash
"$HOME/Library/Application Support/Klepa/<name>/klepa" move --config <config>
```

```mermaid
sequenceDiagram
    participant O as owner at the Mac
    participant M as klepa move
    participant OK as old Klepa
    participant TG as Telegram
    participant N as new Klepa
    O->>M: move
    M->>N: sign in, pick the model (the old Klepa still answers, #406)
    M->>N: preflight: the account answers now (models list --refresh, outcome ready,<br/>or for ChatGPT, unasked: unavailable, sign-in stored, #482),<br/>else sign in again, its model still offered, else chosen again (#436)
    M->>M: preflight: move file checked, this install stopped,<br/>Bot API built, members = allow list, same bot
    M->>OK: wait until nothing is being sent (2 min at most)
    M->>OK: launchctl bootout + disable
    Note over OK,N: silence starts
    M->>N: import the vault again, apply the move file
    M->>N: copy the token (0600)
    M->>TG: topics on (setMySettings, or BotFather)
    M->>TG: the bot onto the own Bot API server
    M->>N: start Core, wait for RUNNING
    Note over OK,N: silence ends
    M->>N: report into the owner's System tab
```

Each step is marked done in `<data_dir>/move-journal.json` only after it returned. When the sign-in succeeded but
the preflight refused, the old Klepa keeps answering; a rerun skips the sign-in, but its preflight signs in again
when the model is no longer in the config or the sign-in is no longer stored (#406). The model the move picks is
written through the config's own check and kept in setup's answers, so a rerun of other setup steps keeps it (`setup
--from model` asks it again; the preflight then picks it again). The model is the old Klepa's own if the account
offers it, matched by its id (`openai-codex/<id>` is `openai/<id>`). The preflight then asks the account itself for
its models, and counts only a list the account gave now: OpenClaw prints the list it stored at the sign-in when its
refresh fails short of a refused sign-in, so the provider's outcome must be `ready` (a provider OpenClaw gives no
outcome for is not refused). A ChatGPT account cannot be asked there: OpenClaw asks it through its codex harness,
which its CLI cannot run, and the new gateway is down at the preflight by design, so the refresh says `unavailable`.
Then the preflight says that it could not ask, and goes on only if `models status` shows the sign-in stored with no
failed refresh recorded; a refusal (`auth-rejected`) still stops it. That does not prove the account answers (a
revoked token still looks stored): the start's model probe asks it, and a failure there says how to go back with
`move --back` (#482). It asks twice, ten seconds
apart. When OpenClaw can ask the account, a stored sign-in whose refresh token was retired since is signed in again there, before anything stops; if
the account still does not answer, the move stops with the old Klepa running (#436). A model the account no longer
offers is chosen again from its list. A failed step says what to do; the
same command then goes on from it. A job that changed since the draft is mapped again by the rules (and named in the
report, and named before the old Klepa stops); a new one the rules cannot map, or a quote no longer found in its
source, stops the move at the `apply` step, with the old Klepa already stopped: fix the file and run `move` again, or
go back. Any failure once the stop began says both ways, even when the stop itself half failed; `stop_old` gives
launchd up to a minute to drop an agent after `bootout`, as the old gateway drains its polling first, and says that it
waits (#483). A hand edit of the move file in the wrong shape is listed
by `move --check` as a problem, never a crash. A reminder whose time fell in the silence comes once, a minute after the move. Moved reminders keep
the family's own times: no quiet hours, no hourly nagging.

The report lists the reminders moved (who, how often, the first time), what was not moved and why (with the old
Klepa's last status), the jobs changed since the draft, habits and facts per person, what was left out, and how many
minutes the family's Klepa was silent. It also says how many documents and notes were read from the old Klepa's
folder and how many could not be. Setup has imported them once already, so "new" is mostly 0: only what came since.

## `move --back`

The emergency way home, for the first days:

```bash
"$HOME/Library/Application Support/Klepa/<name>/klepa" move --config <config> --back
```

It stops this install (Core, watchdog, gateway); if the bot had moved onto the own Bot API server, takes it off and
waits until Telegram gives it back to the cloud (ten minutes after the move onto the server); then enables and starts
the old Klepa's agents, and waits up to 15 minutes for the old Klepa to answer a message. Each part is tried on its
own: the old Klepa is started whatever failed before it. Topics are turned off in BotFather by hand. What the new install made stays, unused; this
install is not moved again. After seven days from the stop (not from the first try) it warns that the old Klepa
knows nothing of the time since. When the journal names no stop and the old Klepa's agents are all loaded, `--back`
changes nothing and says it still runs. A journal that is gone or remade does not hide an old Klepa that is down:
then `--back` brings it back as after a stop. A time in the journal spoiled by hand does not stop the way back.
