# Architecture

Klepa splits a family assistant into two parts.

- **Core** is this repository, written in Python. It:
  - owns the family bot: its token, and when OpenClaw may read it;
  - stores every original;
  - decides who may see what;
  - sends its own messages;
  - later, runs reminders, search and self-checks.
- **The agent host** (OpenClaw first, Hermes later) runs the language model, conversation sessions and the tool loop. It reads the family bot only while Core lets it, hands every message to Core first, and never touches storage directly.

The rule between them: **the model thinks, Core acts.** Every action the model asks for is a proposal. Core checks the rights, the format and the source, then executes it or refuses with a clear reason. All the valuable state lives in Core, so the host is replaceable and its conversation history can be reset without loss.

## Components

What runs, and who talks to whom:

```mermaid
flowchart LR
    subgraph internet[Internet]
        FB[Telegram: family bot]
        SB[Telegram: service bot]
        API[Anthropic API]
    end
    subgraph mac[The Mac, one user account]
        subgraph core["Core: klepa.core (launchd), Python"]
            CI[Channel intake + gatekeeper<br>journal, filter, files]
            ST[(core.db, incoming/,<br>snapshots)]
            PR[Processing<br>jobs, readers in a sandbox]
            OB[Outbox<br>Core's own messages, buttons, files]
            AL[Adapter link + Core's tools<br>Unix socket, HMAC]
            SV[Supervisor<br>STARTING / RUNNING / HOLD / STOPPED]
            EP[Egress proxy<br>model API only]
            SBC[Service bot<br>alerts, status card, buttons]
        end
        subgraph gw["OpenClaw gateway: klepa.gateway (launchd), Node"]
            CH[Telegram channel]
            AG[Agent turn]
            AD[Adapter plugin<br>hooks, heartbeat]
            MCP[MCP server<br>Core's tools, no key]
        end
        BA[own Bot API server<br>klepa.botapi]
        DOCS[Documents folder]
        WD[Watchdog]
    end
    FB <--> BA
    BA <-->|getUpdates, answers| CH
    OB -->|sends, edits| BA
    CH --> AD
    AD <-->|every message first,<br>every turn's gate: signed| AL
    AL --> CI
    CI --> ST
    ST --> PR
    ST -->|verified copy + card| DOCS
    CI -->|"turns Core starts:<br>files, replays, jobs (agent RPC)"| AG
    MCP -->|signed tool calls| AL
    AG --> MCP
    AG -->|every HTTP request<br>but Telegram's| EP
    EP --> API
    SV -->|launchctl, probes,<br>the token file| gw
    SBC <--> SB
    WD -.->|a fixed alarm| SB
```

- **Channel intake and gatekeeper.** OpenClaw reads the family bot, and its plugin hands Core every message before anything else happens to it. Core journals it, takes files in, filters senders, and decides whether a turn runs. Core sends its own messages, buttons and files itself, through its outbox.
- **Supervision** (stage 1c). Core starts, holds and stops the host gateway: RUNNING, HOLD, STOPPED.
- **Egress proxy** (stage 1c). The host's other HTTP traffic may reach only the model API. It fails closed.
- **Storage.** `core.db`, the originals, the documents folder, signed cards and signed snapshots.
- **Service bot.** Alerts, the pinned status card and a Status button for the owner, with no model behind them.
- **Watchdog.** A tiny launchd job that can only send a fixed alarm.
- **Maintenance agent** (stage 7). It works in a strict mode, and Core executes its plan from an allow-list.

### A message's way, in short

1. **Journal first.** OpenClaw reads the family bot, and Core's plugin in it hands every message to Core over a signed local socket. Core writes it to the inbound journal before it answers; a message Core missed waits in a file and is handed over again.
2. **Filtering.** Only messages from configured family members in a private chat are accepted. Everything else is dropped and logged without its text.
3. **Storing and reading.** Core takes a message's files, records them in `core.db`, copies them into the documents folder next to an HMAC-signed provenance card (the copy verified by SHA-256), and has them read by sandboxed readers: text, transcripts, page images. Then it starts the turn on them.
4. **The assistant.** The model answers with Core's instruction and Core's tools only. Every tool call is signed, the model provider never sees Telegram ids, usernames or last names, and all the agent host's other traffic goes through an egress proxy that lets only the model provider through, and Brave Search for the people the owner turned web search on for. A [module](modules.md) has a listener of its own and reaches only the hosts the owner saw on its card.
5. **Answers.** The plugin lets out only what a turn Core admitted wrote, for that turn's chat, with no live links and no record ids. Core sends reminders, buttons and files itself.
6. **Supervision.** Core starts the gateway itself, lets it have messages only after a start gate (heartbeat, a hook probe, a model probe), and holds or stops it when it goes quiet or stops matching. The service bot tells the owner, with buttons and no model behind them. It is a second bot, or, if setup was told so, a "System" tab in the owner's chat with the family bot.

### Principles

- **Originals are sacred.** Every file is written once and flushed to stable storage. The code never modifies or deletes an original, with one exception: a voice note's audio goes after 30 days, its transcript kept (`[retention]`).
- **Core decides, OpenClaw talks.** The agent host reads and answers the family bot only while Core's checks stand. Every message goes to Core first, and nothing the model did not write for that chat gets out.
- **Private where it matters.** A caption such as "just for me" puts a file, or a whole album, into the sender's personal space.
- **Nothing leaves by accident.** There is no telemetry. Secrets live in 0600 files and never reach databases, logs or error messages.
- **Crash-safe.** Every message is journaled before Core answers for it, and one that came while Core was away waits in a file. After a restart Core picks up where it stopped, without duplicates.

How OpenClaw and Core share the bot is under [Host interface](#host-interface), what the model may do under [Core's tools](#cores-tools), and what comes when under [Roadmap](#roadmap).

## Intake

Code: `klepa_core/gatekeeper/`, `klepa_core/journal.py`, `klepa_core/telegram/`.

1. **One poller.** OpenClaw polls the family bot, through the own Bot API server, while Core lets it
   ([How OpenClaw reads the family bot](#how-openclaw-reads-the-family-bot)). Core polls it itself only in a restore's
   hold, when no gateway runs, and in one-bot mode peeks at the owner's tab while the channel is closed. No other process may use the token.
2. **Journal first.** The plugin hands Core each message over the signed socket. Core rebuilds the update Telegram sent and stores it in the inbound journal, in one durable transaction, before it answers. The journal is a separate SQLite file, so restoring `core.db` never touches it; it also keeps the family bot's tab ids (Topics). A message Core did not take is spooled to a file and handed over again ([Recovery](#recovery)).
   A press of Core's buttons and a text are handled at once, but a text sent after a file that could not be kept yet
   waits for it (its turn is then the replay's, as for a text that came in a restore's hold); a message's files go through a loop of their own, in the
   journal's order, so a press or a text never waits behind a download.

```mermaid
flowchart LR
    T[Telegram] --> G[OpenClaw]
    G -->|message_received, before_dispatch| P[adapter plugin]
    P -->|signed| J[(inbound journal)]
    P -.->|Core did not answer| SP[spool file] -.->|again| J
    J -->|a press| A[handled at once]
    J -->|a text| H[a row for its turn]
    J -->|files| W[file loop: store, batch, read]
    W --> F[Core starts the turn]
```
3. **Classification.** A message is accepted only if all of these hold:
   - it is a `message` update;
   - it comes from a private chat;
   - `chat.id` equals `from.id`;
   - the sender is a configured member and not a bot.

   A message written in a topic (a tab of the chat) that Core did not make, or forgot, never reaches the model: see
   Topics.

   Strangers, groups and channels are rejected, and other update types are ignored. Both are logged without message text.
4. **Attachments.**
   - Kinds: documents, photos (the largest size), voice messages, audio and video.
   - Size: up to 2000 MB, as the own Bot API server hands them over. Larger files are recorded as `too_large`, and the sender is asked to send them another way.
   - Failures: a failed save is retried. After five failures the sender is asked to send the file again.
5. **Text.** Members' text goes to the model (see [Host interface](#host-interface)). Commands never do: Core answers them itself.

**Identity comes from Telegram.** A file's sender (`authenticated_subject`) is the Telegram sender the plugin's signed message names, never a name claimed in a caption.

**One document, many arrivals** (#62; the owner, 2026-12-03). A space keeps one record per content (SHA-256). Each Telegram message that carries a file is an **arrival** (`arrival`): who sent it, when, its caption, its update, forwarded or not. A file the space already holds in a settled document is an arrival of that document:
- no file is written, nothing is copied, and the document is not read again;
- a document whose reading failed or was cancelled is read again, which is how a person asks again;
- the document is `external` if any arrival is, and every arrival's caption is in its search index.

**One picture, two photos** (the owner, 2026-12-07; `looks.py`). Telegram compresses a photo anew at each sending, so one picture sent twice as a photo arrives with other bytes and another `file_unique_id`. When a single photo (not an album's) matches no bytes, Core compares it with the settled single photos of the same sender and space from the last 30 days whose size is within a quarter of its own: the same size in pixels and, at 256 pixels wide, no point of any colour more than 28 of 255 apart and 2 on average. A match is an arrival of that photo, as with the same bytes. A recompression moved points by up to 19; one changed digit on the same bill moves some by 39. When unsure the photos stay two records. Without Pillow (the processing extra) no two photos match. The vault import of stage 3c makes the same check among the space's photos. `merge_records(..., same_picture=True)` merges two such records kept before; as their bytes differ, `merged_record.kept_sha256` (schema 27) keeps the kept photo's bytes at the merge, and the cleanup removes the twin's files only while the kept photo still holds them.

```mermaid
flowchart TD
    p[a single photo arrives] --> b{same bytes in the space?}
    b -- yes --> a[arrival of that document]
    b -- no --> c[settled single photos: same sender and space,<br/>last 30 days, size within 25%]
    c --> d{same picture?<br/>same pixels size, 256 wide:<br/>no point over 28, mean up to 2}
    d -- yes --> a
    d -- no --> n[a record of its own]
```

A document is **settled** when it may be copied: its update is done and its album, if any, is quiet. Until then a late private caption may still move it to a personal space. So an open album's record takes no arrival, and an album's item joins nothing while its own album is open. The **settle sweep** merges such twins once they are settled, never across spaces, and never while one is being read.

```mermaid
flowchart TD
    file[a file arrives, downloaded] --> sha[SHA-256]
    sha --> album{an album's item?}
    album -- yes --> new[a new record, its first arrival]
    album -- no --> known{a settled document<br/>of this space with these bytes?}
    known -- no --> new
    known -- yes --> arrival[an arrival of that document:<br/>no file, no copy]
    arrival --> read{its reading failed<br/>or was cancelled?}
    read -- yes --> again[read again]
    read -- no --> done[served as kept since its first arrival]
    new --> sweep[settle sweep, on the copy loop:<br/>twins of one space merge once settled]
```

## Storage

Code: `klepa_core/evidence.py`, `klepa_core/durable.py`, `klepa_core/names.py`, `klepa_core/cards.py`, `klepa_core/db.py`.

The data directory must be mode 0700, on a local disk, and never inside iCloud or CloudStorage:

```
<data_dir>/
├─ keys/                      0700: the signing key, the bot tokens, the adapter key, Brave's (web search) and what people linked to modules (modules/), each 0600
├─ incoming/YYYY/MM/          originals, <evidence id>-<name>
├─ inbound-journal/inbound.db
├─ core.db                    members, spaces, evidence, outbound, event log; jobs, texts, the search index
├─ jobs/<job>/                0700: a reader's folder while it runs, with a copy of the original (with processing)
├─ pictures/                  0700: each photo drawn once for the model, by its original's SHA-256 (stage 2c-2)
├─ jobs.stale-<time>/         a jobs folder Core could not remove at a start, moved aside (rare; remove it by hand)
├─ core.lock                  one Core per data directory
├─ snapshots/                 signed snapshots of core.db and the members' notes, <day>-g<generation>/
├─ logs/                      Core's stdout and stderr under launchd, 0600, tokens redacted
├─ run/adapter.sock           the adapter plugin's Unix socket, 0600
├─ host/                      0700, out of Time Machine; a snapshot takes the members' notes from it: Core's own gateway
│  ├─ openclaw.json           the reference config Core writes; OpenClaw may not change it
│  ├─ gateway.token           0600: the gateway's own auth token, a secret like those in keys/
│  ├─ applied.sha256          the digest of the config, adapter, plist and Core's tools Core last loaded
│  ├─ state/                  OpenClaw's state: sessions, the model's token (auth store)
│  ├─ state.version           the OpenClaw the state was last made ready for (Upgrade, below)
│  ├─ workspace/  home/       the agent's workspace and the gateway's own HOME
│  ├─ logs/                   gateway.log (rotates at 20 MB), launchd's gateway.out/err.log, doctor-<version>.log
│  ├─ klepa.gateway.plist     its launchd agent, loaded only by Core
│  └─ login.pending           while host login holds the gateway's state, and until Core reads its "stopped"
└─ .metadata_never_index      keeps Spotlight out
```

**Merging twins** (`merge.py`). Schema 12 merged the twins stored before #62, and the settle sweep merges those made since:
1. **The earliest record is kept.** Its id, card and month folder describe the first arrival.
2. **The best reading moves to it:** the twin with the most pages of text, then the most processed. A page only another twin's model reading holds is read again (rare: twins are mostly read once).
3. **Every reference points at it:**
   - arrivals, batch items, draft pages, pictures;
   - the matters it is in;
   - facts' sources;
   - the disclosure log;
   - Core's records made from it.
4. **The others' rows go**, and `merged_record` names each with its files. An old id still finds the document through it, in every tool that takes a record id.
5. **The copy loop removes a merged twin's files:** its original, its documents copy and its card. It does so only once the kept record's file has the same bytes. The twin's copy goes only once the kept record's own copy is made, and only while it is still the bytes Core wrote; a copy the owner changed stays. The folder is reached only through its guard, and a pass that is held back logs only when its counts change.

```mermaid
flowchart LR
    twins[twins: one space, one SHA-256] --> keep[keep the earliest]
    keep --> best[move the best reading to it]
    best --> refs[point every reference at it]
    refs --> drop[drop the others' rows;<br/>merged_record names them]
    drop --> clean{kept file has the same bytes?}
    clean -- yes --> unlink[remove the twin's original,<br/>copy and card]
    clean -- no --> wait[keep them; try on the next pass]
```

**Voice notes after 30 days** (#392; `retention.py`, a daily job at 04:45). A voice note's audio goes after `[retention] voice_days` (30); its record, its transcript and its card stay, so search still finds it and `get` still reads it.
- **Which:** `kind='voice'` with its copy in the documents folder (`copy_state='copied'`), not being read (`processing`). A record imported from the old Klepa counts from its import (`imported_at`; the upgrade's moment for one imported before), never from when it was recorded, and only Telegram's own voice formats (`.ogg`, `.oga`, `.opus`) are voice notes there: other imported audio became `audio` in schema 43 and is kept for good. Telegram's `audio` is never removed.
- **A transcript first:** a voice note with no transcript (`processed` with a text row) is kept; the owner is told once (`voice_alerted_at`, the alert `voice_no_transcript`), and it goes at three times the limit anyway.
- **The order** a stop may cut anywhere, so a later pass finishes it: the card is rewritten with its transcript (`expired`, `texts`, `imported_at`; version 2, replaced atomically), the documents copy is removed while it is still the bytes Core wrote (one the person changed is skipped and logged), the incoming copy goes, and the row becomes `expired` with `removed_at`.
- **What stays:** `expired` is in `originals.READABLE` (get and search) but not in `SENDABLE`, nor in the background reader's states. `send_original` answers that the audio was removed after N days and gives the transcript instead.
- **Restore:** an expired card with no file beside it brings the record back expired, with its transcript and search index. A row the snapshot still has with its audio becomes expired, gaining only the text pages it lacks. An old vault card without `imported_at` counts from the restore.

```mermaid
flowchart LR
    voice[voice note, copied, not being read] --> age{"voice_days since import / arrival?"}
    age -- no --> keep[keep]
    age -- yes --> text{transcript?}
    text -- no --> old{"3 x voice_days?"}
    old -- no --> alert[keep; tell the owner once]
    old -- yes --> card
    text -- yes --> card[rewrite the card<br/>with the transcript]
    card --> copy{documents copy<br/>still Core's bytes?}
    copy -- no --> skip[skip and log]
    copy -- yes --> remove[remove the documents copy,<br/>then the incoming one]
    remove --> expired[row: expired, removed_at]
```

**How an original is written.**
1. It goes to `incoming/YYYY/MM/` through a temporary file flushed with `F_FULLFSYNC`, followed by a rename that never replaces. A complete file left by an interrupted attempt is adopted. Other bytes under the same name are refused.
2. Its row is inserted into `core.db` (WAL, `synchronous=FULL`, `fullfsync=ON`).
3. After the batch is closed (its message for the model queued), the file is copied to the documents folder. The copy is written the same way, read back and compared by SHA-256. A signed card, `<id>.card.json`, is written next to it.

**Guarantees:**
- a row never points to a missing file, except an `expired` voice record, whose audio went after its days (#392);
- the code never modifies or deletes an original, except that removal of a voice note's audio (below);
- month folders follow the installation's timezone.
- `received_at` is in UTC. A day made of it, or of any other moment, for a person or the model is the family's day
  (`matters.day_of`, #1040): a file sent at half past midnight is not dated the day before.

**A record Core made from others** (stage 2c-1): the PDF of a document from photos. It is written and copied like an original, under the person whose photos it is, with channel `core`, the tag `derived` and its sources, in order, in `derived_from` and on its card. Its text is its pages' texts, page by page, so search finds it by what its photos say; it is in the most private of its pages' spaces. Its key names the draft and the revision it was built from, so a build a crash interrupted finds it. It needs no update to close: it is copied to the documents folder at once. When a late private caption moves an album, the records made from its items move with it until they are copied, and the owner's alert counts the copied ones too.

**Evidence id.** It is an HMAC of the Telegram message key under the installation key. It stays the same for a given message, so a retry after a crash finds the file it already wrote. Different installations produce different ids.

**Disk names (D27).** A file is stored as `<id>-<sanitized name>`:
- NFC;
- no path separators, control or bidirectional characters;
- at most 255 bytes, with the extension kept.

Photos, voice and video arrive without a name, so they become `<id>-photo.jpg`, `<id>-voice.ogg` or `<id>-video.mp4`. The original name lives only in the database and the card.

**Cards (D24).** A card is JSON holding:
- the evidence id, space and kind;
- the original and disk names, MIME type, size and SHA-256;
- the arrival time and channel;
- the chat and message ids;
- the authenticated sender, the caption and the tags.

It is signed with HMAC-SHA256 over canonical JSON. A card without a valid signature is ignored.

**The documents folder is a plain folder.** Core knows nothing about what, if anything, syncs it: a cloud client, a NAS or nothing at all.

**It may be unavailable.** Its volume may not be mounted yet, macOS may deny access, or the disk may be full. Intake does not depend on that folder: files still land in `incoming/`, files still reach the model, while copies stay pending and are retried. Core never recreates a missing documents root, because the root may live on a volume that is not mounted yet.

**A private word while a copy is being made** (#700). Where a copy goes is noted on its record before it is written
(`documents_path`, with `copy_state` still `pending`). After the copy Core looks at the record's space once more. If it
changed, the copy and its card are taken back from the shared folder, and the file is copied to the person's own. The note
also covers a folder that hung and a Core that stopped before the copy was heard of, for which the time may be minutes. A
file somebody changed there meanwhile is no longer Core's bytes: it is left, the event log has `documents_copy_conflict`, and
the status card counts the record among the failed copies. What a sync client already sent to other devices is that client's to remove.

```mermaid
flowchart LR
  P[pending] --> O{a copy noted in<br/>another space's folder?}
  O -->|yes| T[take it back:<br/>only Core's own bytes] --> N
  O -->|no| N[note where it goes] --> W[write the copy and its card]
  W --> S{the record's space<br/>as before?}
  S -->|yes| C[copied]
  S -->|a private word came| P
  W -. hung, or Core stopped .-> P
```

**It may hang.** A stalled sync client, a network volume that went away or an unanswered macOS prompt can block a file call for minutes. Every call into the folder therefore runs on a worker thread, one at a time, with a timeout (20 seconds, 10 minutes for copying or pruning snapshots); while one call hangs, the others fail at once. Core's event loop never waits on the folder. A problem is reported to the owner once it has lasted five minutes, because at login the volume may mount after Core starts.

**Conflicts.** If the documents folder already holds different bytes under Core's name, the copy is marked as a conflict. It counts on the status card and is tried again after each restart, once the conflict is cleared.

**Snapshots (D24).**
- Every night (03:30 by default) `VACUUM INTO` writes a consistent copy of `core.db` on the local disk.
- SQLite's integrity check and the SHA-256 go into a manifest with a monotonic generation number, signed with the snapshot key. Generation numbers are never reused.
- A snapshot is built under a `.partial-` name and renamed when complete, locally and then in `documents/_klepa/snapshots/<day>-g<generation>/`. A crash leaves nothing under a final name, and the start-up sweep removes the rest.
- Retention counts good snapshots only: the latest of each of the last 14 days and the first of each of the last 12 months. A snapshot that failed its integrity check stays two weeks for diagnosis and is never copied.
- `privacy_journal_head` is the privacy journal's head when the snapshot was taken (below).
- **What each member's agent noted** goes with it (`klepa_core/notes.py`; #494 part E): OpenClaw's memory files of each
  member's agent, `MEMORY.md` and `memory/*.md`, as a table (`agent_note`) of the copy of `core.db`. So the notes
  are always those of the `core.db` they lie in, under its checksum and signature, and are kept, copied and removed with
  it; no file of theirs lies in the documents folder to be opened by itself. The live `core.db` never has the table. Only
  plain files are read, never a link. A note that cannot be read is passed over and the owner is told
  (`notes_not_saved`): it holds back neither the others nor the snapshot. The notes of a member who left stay in, as
  everything of theirs stays (#703).
  Nothing else of OpenClaw's is taken: its stores hold the model's sign-in, the search index is built again from the
  notes, and the sessions are not needed.
- The host's messages that waited to be sent (from before 0.3.71) are blanked in the copy, and `core.db` keeps no
  message's text. Of an answer sent then the copy keeps one thing, the Telegram id of the message it replied to, so that a
  reply chain goes on through it after a restore (#220). What a
  snapshot does hold of a conversation is what was drawn from it: facts with their quotes, reminders, and the notes, the
  model's own digest of each person's talk.
- The signing key lives in `keys/` and on paper: `keys paper-backup` prints it for the owner.

```mermaid
flowchart LR
    DB[(core.db)] -->|VACUUM INTO| P[(the copy, .partial-day-g)]
    W["host/workspace-m1, m2, …<br/>MEMORY.md, memory/*.md"] -->|plain files, a table of the copy| P
    P -->|checked, SHA-256, signed| S[snapshots/day-g]
    S -->|copied, checked again| D[documents/_klepa/snapshots/day-g]
    O["OpenClaw's stores<br/>sign-in, sessions, index"] -. never .-> P
```

**The privacy journal (D24; stage 4c part 4A).** Code: `klepa_core/privacy.py`.
- **Lines that left the notes** (#1031): a forget by words is known to core.db alone, so an older snapshot would bring its lines back, and no look would come for them. When a look has taken a line out, an entry `hide` of `line:<print>` is made, and an `unhide` when an undo puts it back. The print is an HMAC-SHA256 of the agent and the line together under the snapshot key: it tells neither the words nor whose notes they stood in. The entry names who asked, as every entry does. Core's start writes the entry of a line that left while Core died, or before there were such entries. A restore puts the notes back and then takes out every line with such a print (`forgetting.take_out_again`), before anything is served.
- **What goes in:** a person's hide of a fact or a habit (`forget`), and its undo. Each is one entry, written in the
  same transaction as the change, so a refused or rolled-back change leaves none.
  - Facts a newer extraction no longer finds are hidden too, but that is not a person's choice and is not journalled.
  - A voice message that becomes its speaker's alone (#1032) is a `hide` of `record:<id>`, with the person's space.
  - `make_private` and deleting a record will add their own actions.
- **What an entry holds:** `seq` (1, 2, …), the time, the action (`hide` or `unhide`), the item (`fact:<key>`,
  `habit:<id>` or `record:<id>`), its space, the person, and `source`. `source` is the record a fact was read from, so a restore can
  keep that record from being read again.
  - Its format, `v` (1 now), and `detail`: a habit's kind, which a newer version of the habit keeps, or, for a fact kept from the others (#1039), "kept", and "kept, forgotten" once its keeper forgot it too. A restore that
    finds no habit by the id hides the person's current habit of that kind, so the snapshot's older version of a
    hidden habit does not come back. Entries from before the format have neither field and still verify; an entry of
    a format this Klepa does not know never verifies, so a newer journal is not applied as if it were understood.
  - An entry holds no family text.
  - Its `hash` covers the entry and the previous entry's hash (`prev`; 64 zeros for the first), so the entries form
    a chain.
  - The entry with its hash is signed with the snapshot key.
- **Where it lives:**
  - the table `privacy_journal`, whose rows are only ever inserted;
  - every entry is signed with `keys/snapshot-signing.key`, by whoever writes it: the mirror and `klepa restore` know no other. Until 0.3.102 the running Klepa signed with `keys/adapter.key` (#1131), and a restore takes no such entry; it checks only entries newer than its snapshot. So at each start Core looks whether the journal has an entry a restore would refuse and the newest snapshot has not (`Snapshotter.owed`), and then takes one at once, the usual way (`snapshot_owed` in the log), also where the daily one is off. A restore that still meets such entries says how many of which kind it does not take over, and that they may be back;
  - a mirror in the documents folder, `_klepa/privacy/<seq>.json`, one file per entry. Each copy pass of the snapshots
    writes the missing files, and a file already there with other bytes raises its own alert (`privacy_mirror_failed`). The mirror runs on its own, so a snapshot copy that keeps failing never stops it. The manifest's head is read from the snapshot's own copy, never from the live database.

  The mirror outlives `core.db`, so a restore from an older snapshot can apply what was hidden after it.
- **The head** (`seq` and `hash`) goes into every snapshot manifest and onto the status card (`journal 12 3fa1b2c4`). At
  a restore the owner types it from there, so a journal cut short or swapped for an older one is caught.

```mermaid
flowchart LR
    F[person: forget / undo] --> T{one transaction}
    T --> M[(fact or habit hidden / shown)]
    T --> J[(privacy_journal: seq, prev, hash, signature)]
    J -- each copy pass --> D[documents/_klepa/privacy/seq.json]
    J -- head --> S[snapshot manifest]
    J -- head --> L[status card, on Telegram]
    D -. restore applies entries after the snapshot's head .-> R[restore, stage 4c part 4B]
```

**Restore from a snapshot (spec 9.1; stage 4c part 4B).** Code: `klepa_core/restore.py`. The owner runs
`restore --config … --snapshot <documents>/_klepa/snapshots/<day>-g<generation>` in the Mac's terminal, with Core
stopped (`service uninstall`).

1. **Check.**
   - The snapshot's signature, SHA-256 and integrity are verified.
   - The owner types two numbers from the service bot's pinned status card (with none pinned, from the latest status
     message or daily line): the snapshot number and the privacy journal (`12 3fa1b2c4`; a `#` before it is fine). Core never takes them from Telegram, whose history it cannot read and which a
     captured account could change.
   - Three things are a rollback, and the restore goes on only if the owner types `ROLLBACK`:
     - a snapshot older than the typed number;
     - a journal mirror that does not reach the typed entry;
     - a journal mirror that breaks.
2. **Load, new epoch.**
   - The current `core.db` moves to `data/before-restore-<stamp>/` and is never deleted. The snapshot's copy comes in
     and is migrated.
   - Steps 2 to 5 change the db in one transaction. If anything breaks, the restored copy goes and the old
     `core.db` comes back as it was. Files are moved to quarantine only after the commit.
   - Every button is spent and every model run ended. Every message waiting for an answer is cancelled.
   - Snapshot numbers go on above the typed one and above every snapshot folder on disk, so no number is handed
     out twice. Restore epochs go on from the db being replaced.
3. **Privacy.**
   - The mirror's entries after the snapshot's head are applied in order, and the chain continues from them.
   - When the chain breaks, only the hides after the break whose own signature holds are kept, as new entries; the
     mirror files past the break move to `_klepa/quarantine/<stamp>/privacy/`.
   - A voice message that became its speaker's alone does so again, with all that goes with it (`_make_private`). That
     comes after step 4, since the card a newer one comes back from may still be the family's.
   - A hide of a fact the snapshot never had, read from a record, puts that record on `no_extract`: the record comes
     back and is read, but its facts are not taken again. A reading of it that the snapshot had queued is cancelled.
4. **Originals after the snapshot** come back from their signed cards, are found by their names at once, and are read again. A card without a valid
   signature, without its original, or whose original changed moves with the original to
   `_klepa/quarantine/<stamp>/cards/`. An expired voice record's card needs no original: it comes back with its
   transcript (#392, under Storage).
5. **No repeats (D22).**
   - Whatever was waiting to be sent, or whose sending is unknown, is marked failed and never sent.
   - Reminders due by now move on to their next time unsent. A repeat counted in times (hourly, three times) stops.
     One that comes until someone marks it done (a bill every day until paid) would stop for good, so it comes again at
     its next time (each day at its own hour, or in an hour), unless its reminder's next time is first, or was passed
     over just now with another after it: a later day ends an older one (#204).
   - A daily job whose time today has passed counts as done today, as it may have run since the snapshot. One due
     later today runs at its time.
   - Messages that came in after the snapshot are not handled again. The report counts them per person, never with
     their text.
6. **The members' notes** (#494 part E). Once `core.db` is in place, each note of the snapshot that is not there now is
   put back into its member's agent. A note that is there stays as it is: it is at least as new, so a restore for
   `core.db`'s sake takes nothing Klepa noted since, and on a new Mac all of them come back. Nothing is overwritten or
   removed, and nothing is written through a link. The terminal says how many came back, stayed or failed. What was to
   be forgotten may come back with a note, so Core looks through the notes again, and until then the member's turns do
   not use them (#627, "Forgetting a thing" below).
7. **The report**, in the terminal and then in the service bot. It lists:
   - members and roles to confirm, as the config has them;
   - what was hidden, shown, recreated or set aside;
   - what was not sent;
   - the messages since the snapshot.
8. **HOLD of restore.** At start, Core holds until the owner presses «Leave the restore» under the report:
   - updates are only journalled;
   - a member hears the fixed `hold` answer once an hour;
   - nothing else runs: no host, reminders, readings or drafts;
   - the beacon goes on, so the watchdog does not restart a holding Core.

   The press ends the hold. Core starts again into its usual run and serves what was journalled meanwhile.
   Without a bound service bot, the owner stops Core and runs `restore --config … --done` instead.

**Sessions after a restore.** The gateway's sessions still hold the turns that came after the snapshot, facts
hidden since among them. The restore marks them (`host_setting` `restore_forget_sessions`, and every reader peer's
`needs_reset`). With Core's own gateway, once it runs, Core begins every member's conversation anew by a reset, as the
weekly forget does, and never by a delete (Forgetting a session, below). Until all are forgotten the queue serves only the
start gate's probes, so no person's message reaches an old session.

The channel waits for it (`before_channel`, #1264), so what people wrote meanwhile stays at Telegram. OpenClaw drops a
message for good, and tells nobody, when its conversation begins anew after the message came and before the plugin was
asked about it. A forget that fails is tried again 30 seconds later, for the people still owed one only. After two failed
tries the channel opens all the same, or a gateway that refuses one call would keep everybody away from Klepa. It opens
30 seconds after the second one, for the gateway may still carry out a call that timed out, and the next try comes
30 seconds after the opening. People's messages wait in Core then. A gateway that was away meanwhile gets two tries
behind a closed channel again, and a late heartbeat, which closes the channel too, counts as that. So the channel stays
closed about a minute longer when the gateway refuses the calls; when every call hangs, up to a minute more for each
person in each of the two tries; and longer only while heartbeats keep coming late as well. Nobody would be answered in
that time with an open channel either, for no talk may run before all have begun anew.

What can still be dropped: a message that comes in the very moment of a try after the second, or of a call of such a try
that timed out and is carried out late, and one that comes in the moment of Resume. A paused Core has the channel open, for Resume may come through it; the gate after Resume closes it, and
the talks begin anew behind it. A gateway somebody else runs keeps its sessions: Core cannot reach them.

```mermaid
sequenceDiagram
    participant T as Telegram
    participant O as OpenClaw
    participant C as Core
    Note over T: a person writes while Klepa is away
    C->>O: the start gate
    C->>O: every member's conversation begins anew
    opt one of them failed
        C->>O: once more after 30 s, for those owed
        Note over C: failed again: 30 s later the channel opens all the same,<br/>and messages wait in Core until a later try succeeds
    end
    C->>O: the channel opens
    T->>O: what was written meanwhile
    O->>C: each message, into the new conversation
```

```mermaid
flowchart TD
    A[service uninstall] --> B[restore --snapshot]
    B --> C{signature, sha256, integrity}
    C -- bad --> X[refused, nothing changed]
    C -- ok --> D[owner types snapshot number and journal from the status card]
    D --> E{older snapshot / journal short / broken?}
    E -- yes --> F{owner types ROLLBACK?}
    F -- no --> X
    F -- yes --> G
    E -- no --> G[old core.db kept aside; snapshot in; new epoch]
    G --> H[privacy journal applied; chain continues]
    G -. anything breaks .-> Y[restored copy dropped, old core.db back]
    H --> I[originals from signed cards; others to quarantine]
    I --> J[pending sends failed, due reminders passed over,<br/>what comes until done set again at its next time]
    J --> K[report]
    K --> L[service install: Core starts in HOLD of restore]
    L --> M[members get the fixed answer once an hour; updates journalled]
    L --> N[owner: report with button]
    N -- Leave the restore --> P[Core restarts; people's gateway sessions forgotten,<br/>then the channel opens]
    P --> O[Core serves the journalled updates]
    L -. no service bot: uninstall, restore --done, install .-> P
```

## Processing

Code: `klepa_core/processing/`, `klepa_core/search.py`, `klepa_core/host/reader.py`. Stage 2b; photos and scans read by
the model since 2c-2 (no OCR: the owner, 2026-11-22).

With a `[processing]` section ([configuration](configuration.md#processing)), Core reads what people send. Without it nothing is read, as in stage 2a.

A file's path, from Telegram to the host:

```mermaid
flowchart TD
    U[update with a file] --> J[(inbound journal)]
    J --> C{member, private chat?}
    C -- no --> D[dropped, logged without text]
    C -- yes --> S{at most 2000 MB?}
    S -- no --> TL["too_large: sender asked to send it another way"]
    S -- yes --> DL["Core takes OpenClaw's copy"]
    DL -- "5 failures" --> AG[sender asked to send it again]
    DL --> IN["incoming/YYYY/MM + record in core.db"]
    IN --> CP["copy in the documents folder<br>+ HMAC-signed card, verified by SHA-256"]
    IN --> RC["the batch: one message for the model"]
    IN --> JOB{a reader for its kind?}
    JOB -- no --> NR[kept, not read]
    JOB -- "program missing" --> W[waits in the queue, one alert]
    JOB -- yes --> SB["reader in sandbox-exec<br>no network, writes only in its jobs/ folder"]
    SB --> T["evidence_text, page by page<br>+ search index"]
    SB -- "photo" --> PIC["drawn once for the model<br>(pictures/, by its bytes)"]
    SB -- "PDF page without text" --> SCAN[scan_page]
    PIC --> RD["background reading by the model<br>(host/reader.py)"]
    SCAN --> RD
    RD -- "save_text" --> T
    PIC --> E
    T --> E["the batch's reading ends"]
    E --> TWO{"2+ images in the batch?"}
    TWO -- no --> M["served to the host as marks<br>(transcript 8,000, document 3,000 chars)"]
    TWO -- yes --> DR["draft of a document: its pages named in a last mark"]
    DR --> M
    MK["model orders the pages (make_pdf)<br>or says not_a_document"]
    M -- "with a draft" --> MK
    MK --> PDF["Core builds the PDF from the originals<br>and sends it after the model's answer"]
```

**What is read** (spec 6.1 item 4):

| Original | Reader |
|---|---|
| Voice message, audio | ffmpeg makes a 16 kHz mono WAV of the first 30 minutes. A recording whose loudest sound stays under −45 dBFS is silent and gets no text: whisper makes words up for silence ("Thank you."). whisper.cpp transcribes the rest, detects the language and leaves out sounds that are not speech (`--suppress-nst`). |
| Video, video note, animation | ffprobe looks for sound; ffmpeg takes it, and it is read as a voice message's. A video without sound has no text, and its job says so. |
| PDF | pdftotext reads the text layer page by page. A page with fewer than 100 letters may be a scan (a page number, a stamp or a scanner app's mark is text too): it is named in `scan_page`, the first 100 of them, and the model reads it in the background (below). |
| Photo, image | ffprobe reads the size first, 100 megapixels at most; an iPhone's HEIC photo is a grid of tiles, and its size is the grid's. ffmpeg turns HEIC into PNG, joining the tiles, and Core's renderer draws it once, at most 1,568 pixels long, kept in `pictures/` by the original's bytes. The model reads it in the background (below). |
| Word, RTF, OpenDocument text, HTML | macOS's `textutil`. A docx or odt is a zip, and `textutil` would unpack whatever is in it without a limit. So a program of Core's (`klepa_core/processing/documents.py`), in the sandbox like the others, first makes a new file of its XML members alone, and `textutil` gets that one. By the zip's own list they may be 64 MB together, and none is unpacked further than the list says. Pictures, macros and embedded files never reach it, nor does a member that is damaged, has a password, is packed in a way no office program uses or declares a DOCTYPE: if that is the text itself, the document is not read. How long `textutil` may take over odd XML is bounded by the step's 120 seconds alone. |
| Spreadsheet: xlsx, xlsm, ods | Core's own reader (`klepa_core/processing/sheets.py`), run as a program in the sandbox like the others: a sheet is a page, a row a line with its cells joined by tabs, empty rows and cells left out. Every member's unpacked size is checked before anything is read, and a member that declares a DOCTYPE (which no real spreadsheet does) makes the file no spreadsheet. The old binary `.xls` is not read. |
| Archive: zip, tar, tar.gz, tgz, tar.bz2, tar.xz | Core's own lister (`klepa_core/processing/archives.py`, part c of #137), run in the sandbox like the others. It reads a ZIP's central directory or a tar's headers only: no member's bytes are read or written, so nothing unpacks into gigabytes or lands outside the job's folder. Page 1 sums the archive up: format, number of files, unpacked size, kinds (photos, videos, audio, documents), date range, and the top folders with their counts. The pages after it list the members, one a line (`path`, size, date), 200 a page, so search finds a name inside. The listing stops after 10 000 members and at 2 MB of text. An encrypted ZIP lists its names, which are not encrypted. Core copies the original into the job folder in a thread, never on its event loop. Archives kept before this reader existed get a job at the next start. RAR and 7z are not read. |
| Text file | `.txt`, `.md`, `.csv`: Core decodes it itself. A byte order mark first, then UTF-8, then Windows' Cyrillic code page (cp1251, which Excel still saves CSV in) when its letters come out Cyrillic, else UTF-8 with the bad bytes replaced. |

Archives and other files are not read. macOS's `sips` cannot work in the sandbox: it reads the home folder to recognise a HEIC and writes in the user's temporary folder first. ffmpeg converts HEIC instead.

**Limits, said.** A recording is transcribed up to 30 minutes, the model reads the first 100 scanned pages of a document, and at most 2 MB of text is kept per original. When a limit cuts what was read, the job keeps a note ("the model reads the first 100 of 140 scanned pages"), and `get` returns it as `partial`.

**Jobs.** An original a reader can read gets one job, queued as soon as the original is stored. At start Core also queues the stored originals that have none: those that came before processing was set up, and one whose job a crash kept from the queue. Two workers read them, each in the order they came: one reads recordings (voice messages, audio files and videos), the other everything else, so a long scan never holds a voice message (the owner's choice of 2026-10-18). The record follows its job: `stored` → `processing` → `processed` or `failed`.
- A failed reading keeps the original, which can still be sent. The error names the program and its exit code, never what the program printed: that may quote the file.
- A job a crash interrupted runs again at the next start, three times at most, so an original that crashes its reader every time cannot stop the queue. When Core stops in the middle of a job, the job goes back to the queue without using an attempt.
- A kind that lacks what it needs (a program, the speech model, Pillow for Core's renderer) waits in the queue. The owner gets one alert naming what is missing, and the next start that has it reads them. A PDF waits for pdftoppm too: the model is shown its pages.
- A program that disappears while Core runs (Homebrew upgrades it under the same path) puts its job back without using an attempt. Its kind waits for the next start, and the owner is told.
- A reader the watchdog or its time limit stopped fails its job with the program's name and the limit.
- The event log says which job, its kind, pages, time and program, or the error's name; never a text.

**The background reader** (`host/reader.py`; spec 6.1 item 4, rev 4.6; plan 2c-2). The model reads each photo and each scanned page into its record's text, one at a time, never in a person's conversation:

```mermaid
sequenceDiagram
    participant R as Reader (Core)
    participant G as gateway (OpenClaw)
    participant T as Core's tools
    R->>R: backfill: photos without text and scan_page rows, not a cancelled batch's, first pages first, newest first
    R->>R: wait: host RUNNING, no person's turn live, provider not busy, the album quiet
    R->>G: agent RPC "Read record X, page P", a session of its own, deliver false
    G->>T: view_page(X, P, large), signed, only this record and page
    T-->>G: the picture
    G->>T: save_text(X, P, part 1..n)
    T->>T: evidence_text (model <id>), search index, the PDFs made of it
    G->>R: agent_end: the reading is settled
    R->>G: delete the job sessions (Core's own credentials)
```

- **A session of its own.** Each reading is a job of the `agent` RPC on a session that is deleted with its transcript before anything else is issued ([Background work](#background-work)), so a reading never sees another, though its bytes may linger in SQLite's free pages until they are reused. Each space (shared, and each member's own) has a **reader peer** (`host/peers.py`): an id no member has, by which Core knows whose space a unit is in. It never leaves Core.
- **Forgetting a session** (`host/sessions.py`, #93, #766). A forget is a `sessions.reset`: it draws a line in the session, nothing said before reaches the model again, and the text stays in the gateway's store. People's sessions are forgotten once a week, with Core's own gateway: a daily job at 04:15 local forgets each member's session last forgotten about 7 days ago or more (the owner agreed to a week; 12 hours of slack, so a week never becomes eight days), unless the gateway is not running or the member's turn is live (then the next night); the time is kept in `host_setting`, and a failure is logged and tried again the next night. A catch-up run after 06:00 (the Mac slept at 04:15) forgets nobody, as a person may be mid-conversation. A member removed from the config is not forgotten. A person's session is OpenClaw's own, keyed by their chat on their own agent (`agent:m<k>:telegram:direct:<chat id>` since #494), with one more per forum topic (`…:thread:<chat>:<topic>`): Core lists the gateway's sessions (`sessions.list`, every agent's, page by page: the gateway gives 100 at a time) and resets the chat's own and each of its topics'; so does the forget after a restore, and while that forget waits, a member's text is kept for the replay and the replay waits too. The model then forgets the last few turns, and everything stays findable through Core.
- **Whose a session is (#766).** OpenClaw writes down who created a session: the person, when their message did, or the gateway's owner, when a call with the gateway's token did, as all of Core's are. It makes that owner part of a person's turn and not of one Core starts (a file's, a replay's, a pressed quick answer's). When two turns of a session differ in the owner, the model or the provider, OpenClaw no longer trusts the saved names of MCP tools: it keeps `klepa__search` as a dead entry and offers `klepa__search-2`. Until 0.3.77 a forget deleted the session and reset it, which created it in the gateway owner's name, and OpenClaw refused the later names, for Core's list for the turn had only its own: after a forget, a file and then a text took all of Core's tools from the conversation. Now:
  - *A forget resets what is there and creates nothing.* The reset names the session it means (`expectedSessionId`), so one that is gone meanwhile is not made. Where no session is, nothing is done.
  - *A session the gateway's owner has* is told by `sessions.list` (`gateway_made`: its creator or owner has a profile). The nightly job deletes it at once, whatever its age, when no message of the chat's last day waits and no file is being read (else the event `session_remake_waits`, and the next night), and the person's next message creates it as theirs. The delete waits for the lock all resets share, so the job looks once more when its turn has come: a chat somebody wrote to since the job began, answered or not, waits for the next night too (#778). That turn may carry up to three earlier messages (`dmHistoryLimit`) from the Telegram plugin's cache, which only a session's reset time cuts off. So a restore, and whatever a person asks to have forgotten, never deletes, and the job deletes nothing of a member who had something forgotten and did not undo it (#627): theirs waits for its week and is reset. What is deleted is written down first (`talk_absent`, Forgetting a thing below).
  - *The later names work.* The plugin tells OpenClaw each of Core's tools with its later names (`klepa__search-*`), and takes a call of one for the tool itself, with the same check and signature. So a conversation whose names changed goes on. Until 0.3.77 the owner's pick of another model took the tools from every open conversation in the same way, until OpenClaw's own reset the next night.
  - *Core sees it.* The plugin compares the tools in each request of a turn with those the run may use, and reads which calls OpenClaw refused as not in the turn. With the turn's end Core hears of tools that were missing (event `tools_missing`, and an alert to the owner at most once a day when a person was answered without them) and of those under a later name alone (event `tools_renamed`).
  - *What is left.* In a session the gateway's owner has, the names grow at each change between Core's turns and the person's, until OpenClaw's own reset at four each night. The model sees the dead name beside the later one and calls it first (a real model, 2026-12-23). OpenClaw answers "not available in this turn. Do not retry", and the plugin turns that, in the request the model reads, into the tool's name now and the word to call it at once (`sayLaterNames`). A new member whose first message comes into Klepa's tab before it is bound gets such a session until the next night.
- **A conversation the provider refuses (#815).** The provider reads the whole conversation with each request. When it refuses the request itself (status 400 or 422, `invalid_request_error`, and not for its length, which OpenClaw compacts), what it dislikes mostly stands in the history, so every later message of the conversation fails too. `host/repair.py` begins such a conversation anew, by the same reset, and the message gets its answer:

  ```mermaid
  sequenceDiagram
      participant P as Klepa plugin
      participant C as Core
      participant G as OpenClaw gateway
      G->>P: agent_end: the last answer is a refused request
      G->>P: reply_payload_sending (OpenClaw's words of failure)
      P->>C: turn_refused (run, the provider's code, never its text)
      alt begun anew
          C-->>P: again: true
          P-->>G: cancel: nobody reads "I could not answer"
          C->>G: sessions.reset of the session it ran on (3 tries)
          C->>C: conversation_repaired, host_conversation_begun_anew to the owner
          C->>G: agent RPC: the message once more (replay, or the file loop)
      else it would not help
          C-->>P: again: false
          P->>C: turn_reply (error, kind request, the code)
          C->>C: host_request_refused to the owner, with the code
          P-->>G: Core's words of failure
      end
  ```

  *Beside a forget (#627).* Both begin a talk anew and hold its chat meanwhile. Whoever starts a turn asks one question for every such reason, `HostQueue.held(chat)`. The resets go one after another (`ForgetReset.repaired` takes the forget's lock). A chat the forget still holds stays held when the repair is over, and a forget that lets a chat go starts nothing in it while a repair waits, for its reset would end that turn. A refusal told late, of a run from before the forget's reset, begins nothing anew: its message is answered in the new talk. What a forget still owes the chat's other sessions stays owed. After a reset that failed the chat waits half a minute.

  - *What the reset cuts off:* it ends the turn that runs in the session by then, and OpenClaw drops what waits behind it. Core takes those messages back, and the replay or the file loop answers them. Their runs are ended and not reopened, so a success heard of a moment later still closes its message.
  - *Not a refused conversation:* a sign-in, an empty balance and a spent limit, which some providers refuse in the same shape (400, `invalid_request_error`); a reason OpenClaw names itself; a code that names a parameter or the model. These go the way of any failed turn, with their own alerts.
  - *While it begins anew* nothing of that chat is started: what the person writes or presses is kept, and answered after. Only the session the message ran on is reset, not the chat's other topics.
  - *Refused again* by the new conversation, the message itself is at fault, and it now stands in the history once more. Its person reads the words of failure, and the conversation is begun anew without it, so the next message starts clean.
  - *Until an answer succeeds* every further refusal goes that way: the history holds nothing but refused messages then, and freeing it of them costs nothing. Three in a row may mean that it is what every request carries (the instruction, the tools). Then no other conversation is begun anew until somebody's answer succeeds, or for an hour, so such a fault costs one conversation and not everybody's.
  - *What is lost:* the model no longer has in mind what was said in that conversation. The text stays in the gateway's store, and records, reminders and files are found as before.
- **What stays, on purpose** (the owner, 2026-12-22: conversations may be kept, just in case). The weekly forget starts a person's session afresh for the model; it is no promise that the text is gone. The turns before a reset stay in the session, with the pictures the model saw: about 0.25 GB a year for the busiest member, by the family's first days. OpenClaw keeps a compressed copy of a deleted conversation in its own database (#702), and copies of an older state from a runtime upgrade stay too (#647). All are on this Mac only. OpenClaw's limit is 10 GB for each agent: past it the copies of deleted sessions go first, the oldest first, and a conversation in use never goes. The agent of Core's own jobs fills first, with copies nobody needs.

```mermaid
sequenceDiagram
    participant C as Core
    participant G as gateway (OpenClaw)
    participant F as host/state on disk
    C->>G: sessions.list: the chat's session and its topics', whose each is
    alt the person's
        C->>G: sessions.reset {key, expectedSessionId}
        G->>F: a line in the session, and what stands before it stays
    else the gateway owner's, at night, and nothing waits
        C->>G: sessions.delete {key, deleteTranscript, expectedSessionId}
        G-->>C: deleted, archived: [the archive's path]
        C->>F: unlink the archive (a .deleted. file inside host/state only)
        Note over G: the person's next message creates it as theirs
    else there is none
        Note over C: nothing: a reset would create one, the gateway owner's
    end
```

- **A known limit:** the Telegram plugin keeps the texts of the last 3000 messages in its message cache (`plugin_state_entries`, `telegram.message-cache`, in `host/state/state/openclaw.sqlite`), with no time limit and no setting. These are what people wrote, without pictures, on the same Mac and out of backups. Core does not edit OpenClaw's database, which any update may change.
- **What a reading may do**: Core itself, not only the gateway's list, lets a reading's turn call `view_page` and `save_text` on its own record and page, for the record's owner; a superseded attempt may do nothing; no person's turn may call `save_text`. A PDF page is saved only where pdftotext found nothing (`scan_page`): a digital text layer stays exact.
- **People first**: nothing is issued while a person's turn is live, while the host is not RUNNING with a fresh heartbeat, or for a minute after a person's turn met a busy provider. The reading's clock (180 s) runs only while the host does; a turn that reached the model and saved nothing counts (three, then `failed`, queued again at the next start), and only text the current attempt saved ends it, never what an earlier one left; its reported end ends it, so a model thinking between saved parts is not cut off (#448), and one still saving when its time ran out counts as an attempt, done after the third with what it saved; a busy provider or a refused key backs a reading off (1, 5, 30 minutes) without using up an attempt, and a usage limit (`rate_limit`) pauses every background turn, a person's file reading and the week among them: 1 minute, then 10, 30 and 60 minutes while it lasts, since a usage limit lasts hours and each unit trying it in turn would spend a call every few minutes (#419). Any answer of the model starts the pauses over, and a person's answered turn ends the pause at once; a timeout or a provider error backs off its own unit only. The archive (the old Klepa's records' readings, its photo groups, and the extractions of its files and migrated notes) takes at most `reader.archive_per_hour` turns an hour (12 by default), so people keep a share of the model account. A person's own file is read, and its facts found, whatever the pace and ahead of the old Klepa's records; a turn the gateway never starts counts apart, and after five the owner is told. Facts are looked for, and old records filed, only while no file of the last day waits for its answer; one told lost does not count.
- **Order and cancel**: first pages before deeper ones, and within them the newest record first: after an upgrade, the backlog of old photos waits behind what the family sends now. Cancelling a batch cancels its readings, and a cancelled batch is never read; nor is a record deleted or set aside since its reading was queued. A reading of a space no reader serves (a member removed) is cancelled, and queued again at the next start, which may bring the space a reader. Cancel pressed on the reading mark after the batch reached the model stops the rest: its queued and running readings end, and the pages the reader has not queued yet are marked cancelled so it never does.
- **What people see**: a photo comes to the host at once as a picture whose text is being read, `get` says `being_read` (or `picture` when the model could not read it), and a PDF's mark says how many scanned pages are still being read. The model may look at any page meanwhile with `view_page`. The person sees Core's reading mark for large or complex files (under Telegram, "While a file is read in the background").
- While the host is off, nothing is read from photos and scans; their pictures are kept, and the reader reads them later.

**Texts.** A text is kept page by page in `evidence_text`, with what read it (`extractor`): the program and its version, as Homebrew or the engine's environment installed it, and whisper's model; for a photo or a scanned page, `model <id>`, and the reading that saved it. A transcript, a Word document or a text file is kept in fragments of at most 4,000 characters, cut between paragraphs or sentences.

**The sandbox** (spec 8). Every reader runs under `sandbox-exec`:
- no network;
- it writes only in its job's folder, `<data_dir>/jobs/<job>/`;
- it reads nothing in the hidden folders but its job's folder and what the readers need. Hidden: the home folder, every home (`/Users`), the other disks (`/Volumes`), the shared temporary folders (`/private/tmp`, `/private/var/tmp`), the logs, the user's own temporary folders in `/private/var/folders/`, and Core's data and documents folders wherever they are. What the readers need: the programs and the speech model (the files, not their folders), and Core's interpreter and environment. Of the folders above these it sees each folder's own entry, never a listing: a framework build of Python, Homebrew's, resolves its environment's folder when it starts;
- Core's data and documents folders are hidden again after what readers may read, so no readable folder reopens them, and the job's folder is allowed last. Core refuses to read anything, and tells the owner, when a readable folder is or holds a hidden one, or when the speech model is kept inside Core's own folders;
- it may start only the readers: Homebrew's programs, the configured ones, macOS's `textutil` and Core's interpreter. It may signal no process but its own;
- it looks up none of macOS's services; whisper's step, which needs some for the GPU, gets none that opens files, apps or addresses (LaunchServices), nor the pasteboard, Apple events, the keychain, the window server or the Dock. For no reader does launchd start a job;
- only whisper's step, on the GPU, may also use Metal's shader cache, which every app of the user shares: whisper starts in under a second with it and compiles its shaders for twenty seconds without, and it reads only the WAV that ffmpeg made. The parsers of what people send (ffmpeg, pdftotext, pdftoppm) never get it;
- its job's folder is its home, its working directory and its temporary directory, and its environment is those three, `PATH` and the locale, with what its step adds: never Core's own;
- it gets a copy of the original, never the incoming folder: a reader broken by a planted file must not reach the other originals. The copy keeps the original's suffix only when it is letters and digits;
- what it prints goes to files in its folder, and Core reads their ends: a reader that floods its output cannot fill Core's memory;
- `rlimit`: no core dumps, which would hold the file's content, and no file over 1 GiB;
- each step has a time limit, and a watchdog stops a reader whose folder passes 2 GiB or 10,000 files; a reader stopped either way is killed with every process it started;
- the job's folder goes when the job ends, off the event loop. A reader may have taken the owner's rights on what it wrote or marked it unchangeable: Core gives them back first (`processing/removal.py`). The removal goes from one open folder to the next and follows no link, so it stays inside the job's folder, and what a reader started ends with it. At start Core removes whatever a crash left there, and moves aside a jobs folder it cannot remove (`jobs.stale-<time>`) rather than stop.

The profile names real paths: `/var` is `/private/var` on macOS, and a rule for `/var` matches nothing. macOS enforces no memory limit; the limits on pages, pixels, minutes and seconds bound memory instead. Without `sandbox-exec` (anywhere but macOS) nothing is read, and the owner is told.

What the sandbox does not close:
- reads are hidden by folder, so what is not hidden stays readable: the system's own folders (`/System`, `/usr`, `/private/etc`), the fonts in `/Library/Fonts` and `/opt/homebrew/etc/fonts`, and Homebrew's programs. The applications, the rest of `/Library`, `/private/var/db`, `/cores`, and what Homebrew's services keep in `var` and `etc` (of `/opt/homebrew` and `/usr/local`) are hidden, but for its fonts' cache;
- whisper's step needs the GPU, and with it macOS's services, all but the nine that would open, share or unlock something. It reads only the sound that ffmpeg wrote. Every other reader looks up no service.

**Other processes.** What a program is started with, its arguments and its environment, can be read by every other program of the same user while it runs (macOS hides it for Apple's own programs only). A reader and a module get neither that nor the list of processes. Three ways to it are denied: `kern.proc*`, `process-info*`, and launchd's answer about the user's jobs, which the second closes too as long as the rule names no target. Two of Klepa's processes work with a secret:
- a module's process gets what its person linked over its stdin, never at its start ([Modules](#modules));
- the own Bot API server takes Telegram's `api_id` and `api_hash` from its environment. It has no other way but its arguments, so there they stay, out of reach of readers and modules. They name the family's application at Telegram, and are no bot's token.

Smaller points:
- A program's version is read when Core starts: after an upgrade, texts name the old version until Core restarts.
- A record deleted while its job runs keeps the text the job wrote, in the texts and the index; search and `get` never return it, since they read only kept records.
- Whisper's step may list the names in the user's cache folder, since Metal looks at that folder itself; it reads nothing in it but Metal's own two folders.
- A voice message without a caption is the family's (D32), so its transcript is found by every member's search, as its name is, until its speaker keeps something out of it to themselves (#1032, under Memory).

**The search index.** A document sent several times is one record, so it is one result (#62). One FTS5 table (`unicode61`, marks on Latin letters removed) holds each record's name and caption, written with the record (page 0), and its text, written with the text (pages 1 and on). A record and its index rows land in one transaction. The index also folds two letters that the tokenizer keeps, in what it holds and in what it is asked. The Cyrillic yo becomes ye: OCR and whisper mostly write ye where people write yo. The Serbian d with stroke becomes dj: it has no mark to remove, and people write dj without marks. A snippet shows the folded text; `get` returns the text as it was read.

**Cyrillic and Latin** (item 53.5 of #53, the owner's choice of 2026-12-02). Serbian is written in both scripts, so either one finds the other.
- A row that has Cyrillic in it keeps a Latin copy in a column of its own, `latin`. Serbian is copied letter for letter by Gaj's alphabet (lj, nj, dž, dj, ć, č, š, ž), the rest of Cyrillic by the common forms.
- A query looks in two places:
  - its stems, and their Latin forms, in the row's own columns;
  - their Latin forms in the copy.
- The copy weighs half a page, so a text in the query's own script usually ranks first. A term rare in one script can still put that script first.
- Snippets come from the text itself. When only the copy matched, the snippet is the page's beginning, which on a long page may not show the match.
- Memory's `recall` and search's facts compare the Latin forms without their marks ("resenje" finds «Решење» and «Rešenje»), as the index's tokenizer does. A stem whose Latin form is empty (only soft or hard signs) matches nothing.
- Records indexed before the copy existed got theirs in schema 11.

```mermaid
flowchart LR
    Q["stem: parking / паркинг"] --> O["own columns<br/>(name, caption: x2; body: x1)<br/>stem or its Latin form"]
    Q --> L["latin copy (x0.5)<br/>the stem's Latin form"]
    O --> R[ranked hits, each record once]
    L --> R
```

## Spaces and privacy

Code: `klepa_core/spaces.py`, `klepa_core/gatekeeper/service.py`.

Every record belongs to a space: `shared`, or `personal:<member>`.

**The caption decides (D32).** The space is chosen at intake, from the caption. A private keyword puts the file into the sender's personal space: "just for me", "private", and the equivalents in each locale. Every locale's keywords count in every install (a family speaks more than one language), unless the config lists its own. Keywords match whole words, ignoring case and spacing.

**Albums move together.** Telegram puts an album's caption on one of its items, so a private caption on any item makes the whole album personal. Copies of album items wait until no new item of the album has arrived for a while (`intake.album_quiet_seconds`, a minute by default), so a private caption that arrives late still keeps the whole album out of the shared folder.

**Moving later.** Making a file private after the fact is a separate tool, `make_private` (stage 3). It will record the move in the signed privacy journal (Storage) as an action of its own, `private`. A person's own voice message moves by itself when they keep something out of it to themselves (#1032, under Memory).

**Folders.** The documents folder holds one shared folder, named by the locale (for example `Shared`), and one folder per member, named after the member.

## Topics

Code: `klepa_core/topics.py`, `klepa_core/telegram/client.py`, `klepa_core/gatekeeper/service.py`. Design:
`2026-12-13-klepa-one-bot-design.md` (the owner, 2026-12-13).

Telegram gives a bot's private chats tabs (topics, Bot API 9.3). A tabbed chat with the family bot then shows
Telegram's own "All" tab and Core's "Klepa" tab (every member's chat in two-bot mode; the owner's only in one-bot mode). In one-bot mode the owner's chat also has a "System" tab (Service bot and
health, below).
- **Tabs only in the owner's chat, in one-bot mode** (the owner, 2026-12-17: the tabs are there for the System
  messages; the others need none). Topic mode is on for the bot, but Core makes tabs ("Klepa", "System") only in the
  owner's chat (`Topics(tabbed=…)`). Every other member's chat has no tab of Core's, and Telegram shows it as a plain
  chat (checked live: no tab strip, no "All"); Klepa writes there without a thread, and what the member writes goes
  to the model as a message outside the tabs. A tab made in a member's chat before this is left in Telegram
  (deleting it would delete its messages), only no longer used: Core forgets its id at start, so a message there is
  one of the plain chat, and a later change to two bots makes a new tab beside it. In two-bot mode every member's chat is tabbed, as
  before.
- **Names and icons.** The names come from the locale and carry no emoji. Telegram draws an icon before every tab's
  name, so Core picks it from Telegram's own set (`getForumTopicIconStickers`): 💬 for Klepa, 🤖 for System (the
  owner, 2026-12-13). If the set cannot be read, or has no such emoji, the tab gets Telegram's default icon; a
  failed read is tried again for the next tab.
- **Renamed once.** Core records the name each tab got. At start, a tab whose recorded name is not today's (made by
  v0.3.9 as "💬 Klepa", or before a change of language) gets today's name and icon (`editForumTopic`), once, in the
  background. A tab Telegram no longer knows (`TOPIC_ID_INVALID`) is forgotten and made again on the next send; a
  refusal (a blocked bot) is not asked again; no answer is tried again at the next start. A refused icon set is not
  asked again in the run; one that did not answer is.

- **Turned on once.** At its first start with topics, Core calls `setMySettings(has_topics_enabled=true,
  allows_users_to_create_topics=false)` and records that it did. After that it only reads `getMe().has_topics_enabled`:
  an owner who turns topics off in BotFather keeps them off. A first turn-on that Telegram refuses (an error, or
  `getMe` still saying off) raises `topics_unavailable`, and Core sends without tabs. A start with no answer (Core
  came up before the network, or before its own Bot API server) is tried again on its own after 2 s, doubling up to a
  minute (`topics_start`, also while a restore holds), and by each send: at once when the connection was refused, a
  minute later after a timeout or a conflict. "Too many requests" is no refusal either: it is tried again after the
  time Telegram names. In one-bot mode the first status waits for that answer,
  so it opens the System tab instead of landing in the plain chat.
- **The guard needs no start.** Telling a known tab from an unknown one only reads the stored ids, so it works even
  while the start waits for the network.
- **One tab per chat, even at once.** The family outbox, the host's answers and its typing may ask for a new chat's
  tab at the same moment; a per-chat lock makes it once.
- **One tab per tabbed chat.** The tab is made (`createForumTopic`) the first time Core sends there. Its id is kept
  in the inbound journal's file, not in `core.db`. A restore brings back a `core.db` up to a day old, and the Bot API
  cannot list a private chat's topics, so ids kept there would be forgotten and every tab made again.
- **Every send of the family bot into a tabbed chat goes into the tab.** `BotApi` adds `message_thread_id` to every method that puts
  something in a chat (`THREADED`), unless the caller chose a tab itself. The service bot's `BotApi` has no topics. In one-bot mode the service outbox
  shares the family `BotApi` and always names the System tab itself (or, with no tab, none at all).
- **A tab that is gone.** When Telegram answers "thread not found", the tab is forgotten, made again, and the send
  is repeated once. A second refusal fails the send as any refusal does. That it was Klepa's own tab is kept
  (`topic_state`, `gone:<chat>:<thread>`), for a message written there may still wait (#719): its answer, and Core's
  lines under it, go to the tab of today (`kept_thread`, `Replay.place`), made if need be, and its conversation is the
  chat's as that of any of Klepa's tabs. Core hears that a tab is gone from a send of its own, from the plugin when an
  answer of OpenClaw's own run was refused there (`topic_gone`, then the replay answers), or from the end of a run Core
  made itself (`gatewaycall.topic_gone`): OpenClaw goes on trying that one in vain, so its next run answers at once.
  Such an answer does not count against the message's two tries ("When an answer does not leave").
- **A tab that cannot be made.** With Telegram not reached, or asking to wait, the send is tried again later rather
  than landing outside the tab. When Telegram refuses the tab, the send goes without one and `topics_unavailable` tells
  the owner. A blocked bot, or a chat not started yet, is no refused tab: the send goes without one and its own answer
  (a 403, say) reaches the blocked-member path.
- **Intake.** A message counts as in a tab only when it has `is_topic_message`: a plain reply in a private chat
  carries a thread id too.
  - A message outside the tabs ("All", or an app without tabs) goes to the model as before.
  - A message in Core's tab goes to the model.
  - A message in a tab Core does not know is never the model's. Core answers there with a fixed text (`topic_unknown`:
    this tab is no longer used, write in "Klepa") and logs `unknown_topic`.
  - A private-chat thread Klepa did not make is no tab: most are a plain reply's thread id. The
    message is never refused (#330): Core journals it without a thread, so its row, the replay and file turns belong
    to the chat's root conversation. OpenClaw's own run of it still runs on its thread session, with that session's
    history, and answers in that thread. `topic_unknown` stays for forum topics. The cost: a tab Klepa forgot or made
    again, whose old tab still exists, is answered there by the model instead of being told to write in "Klepa".

```mermaid
flowchart TD
    U[a member's message] --> Q{written in a tab?}
    Q -->|no: All, or no tabs| M[the model]
    Q -->|yes| K{a tab Core made?}
    K -->|yes| M
    K -->|no: forgotten or not Core's| F[fixed answer in that tab]
    S[any send of the family bot] --> T{topics on?}
    T -->|no| P[sent as before]
    T -->|yes| O{a tabbed chat? one-bot mode: the owner's only}
    O -->|no| P2[sent without a thread: a plain chat]
    O -->|yes| C[the chat's tab, made once] --> R{thread not found?}
    R -->|no| D[delivered in the tab]
    R -->|yes| A[forget, make it again, send once more]
```

## Service bot and health

Code: `klepa_core/servicebot.py`, `klepa_core/alerts.py`, `klepa_core/health.py`, `klepa_core/schedule.py`, `klepa_core/app.py`.

**Two modes,** chosen at install (the owner, 2026-12-13):
- **Two bots** (`[service_bot] token_file`): a second bot, as described below.
- **One bot** (`[service_bot] in_family = true`): the service part lives in the family bot, in a "System" tab of the
  owner's chat. Its logic, its texts and its buttons are the same. Only the way in and out changes:
  - **Out.** The service outbox (`bot='service'`) sends with the family `BotApi` into the System tab, made on the
    first send. With no tabs (topics off, or refused) the text starts with a mark instead (`service_mark`, "🔧 System · ").
  - **In.** The family poller hands the service part three kinds of the owner's updates in the owner's chat: a
    message in the System tab, a reply to one of its messages, and a press of one of its buttons (a `button_action`
    whose message was sent by the service outbox). They are marked done with the note `service` and never reach the
    model, the host queue or the quick-answer path. Another member's update never counts, whatever its thread.
    The service part's work is handed over as a task, not awaited: a status probes the disk and `pmset`, and
    the family's updates and presses do not wait for it. Each task waits for the one before, so answers keep their
    order, and neither loop takes an update that is in hand. At stop it has five seconds to finish (a press that
    left the HOLD still answers its button); what is left stays `new`. A failure around it (the journal, the
    database) stops Core, as the poller's own does. The owner's update clears a blocked chat, as any message of hers
    does.
  - **The HOLD of restore.** The poller passes the service part's updates before the HOLD's own answer, so the
    owner's "Leave the restore" works as with two bots.
  - **A reply with no record.** A reply to a message of the bot that starts with the mark, or that was in the System
    tab, is the service part's too: the watchdog's notices have no outbound row.
  - **A System tab that is gone** is made again on the next service send, as the Klepa tab is.
  - **The first start** sends the status card once (key `status:system-tab`), so the System tab is there and the
    owner has somewhere to write.
  - **Setup** asks one bot or two, one bot by default, and states the price ([setup](setup.md)).
  - **Binding.** None: the owner's chat with the family bot is the service chat, and `service-bot bind` refuses to
    run (it would poll the family bot and lose the family's messages).
    With either number of bots the service chat is that of the config's owner (`db.owner_service_chat`), never of a
    stored role: when the config names another owner, the former one gets no alerts and no daily card, and a service bot
    of its own is silent until the new owner has bound it (#710). The family bot tells the new owner so in their own
    chat when Core starts, with the commands, once until it is bound (`servicebot.tell_unbound`, #903).
  - **Back to two bots.** The old System tab stays in Telegram but becomes an unknown tab: a message there gets the
    `topic_unknown` answer and never reaches the model. **Back to one bot again**, the same tab is the System tab
    again; the first start's status, sent once for good, does not come a second time.
  - **The price** (stated at install). A family bot that is broken cannot report itself: a revoked token or another
    program polling it (`channel_dead`) is noticed but cannot be told. The watchdog has the same limit.

```mermaid
flowchart TD
    U[an update of the family bot] --> O{the owner, in the owner's chat?}
    O -->|no| G[intake as usual]
    O -->|yes| W{in the System tab, a reply to a service message, or a service button?}
    W -->|no| G
    W -->|yes| H[handed over as a task, after the one before it; the poller goes on]
    H --> S[the service part: status, Pause, models, release, restore]
    S --> B[service outbox] --> T{tabs on?}
    T -->|yes| ST[System tab]
    T -->|no| MK[marked message in the chat]
    G --> M[the model, files, quick answers]
```

**A narrow channel.** A second bot talks only to the owner's private chat:
- it is bound once, with a 128-bit code sent from the owner's own account and confirmed in the terminal;
- it accepts an update only when the chat is private, the chat is the bound one and the sender is the owner;
- it sends fixed templates with no family data: counts, times and hashes;
- every send is an event in the log.

**Alerts,** at most one per class per period:
- the documents folder is unavailable, macOS denies access, or the folder does not answer (the last two name the interpreter to allow; a folder that hangs often means a macOS prompt is waiting for an answer). It is told once the problem has lasted the grace period; a failure nothing followed for two grace periods is an old one, and a new blip starts its own clock. Alerts and the status card tell a full disk, a denied access and a silent folder apart in words. No text for the owner names an exception or an errno (#865): the code ("OSError: ENOSPC") is in the event log, under `alert_queued`, `alert_unsent` or `documents_unavailable`. Only a refused poll keeps its word (`channel_dead`: Unauthorized or Conflict), since the two are mended differently. A copy pass stops at the first error of the folder itself;
- Telegram refuses the family bot's polling: a revoked token at once; a Conflict (another program polls the bot) only when four come in a row, about two minutes, since one right after a poll the network dropped is Core's own request Telegram still holds;
- the daily snapshot failed (one that failed with an error Core caught is taken again from the copier's loop, every five minutes, three times in all);
- the privacy journal cannot be mirrored into the documents folder, because another file is there under an entry's name (`privacy_mirror_failed`; mirroring goes on independently of snapshot copies);
- Core restarted after an unexpected stop (Core says this itself once it is up again; the cases it cannot report go
  to the watchdog, below);
- an album became private after part of it was copied;
- the host failed its start gate or a check while running;
- the gateway is still coming up two minutes after its start (`host_slow`, one plain line at most once an hour, #840);
- the host's adapter has been silent for three minutes;
- the egress proxy does not start;
- **silence:** a person's message was issued to the host and has had no answer for ten minutes (spec 9.3,
  acceptance 20; `klepa_core/silence.py`). Details below.
- the daily full path failed, naming the step (below);
- a member blocked the family bot (Delivery), once a day at most.

**A dead service bot (#228).** With two bots each tells of the other. The service bot cannot report itself, so the
family bot writes to the owner in their own chat: a fixed text, no model, once a day per reason
(`servicebot.tell_dead`, `alert_state` class `service_bot_dead:<reason>`). The watchdog sends with the service
bot's token too, so when Telegram refuses it the text says that its word is lost as well. With one bot there is no other bot to say it.

```mermaid
flowchart LR
    P[the service bot's getUpdates, every minute while it fails] --> E{what does Telegram say?}
    E -->|Unauthorized or Not Found: a revoked token, or none at all| R[refused: told at once]
    E -->|Conflict: another program polls it| C{four in a row?}
    C -->|no: Core's own dropped poll| P
    C -->|yes| K[taken: only its buttons and /status are dead, alerts still go out]
    F[at start: no usable token file] --> U[unread, or same: it holds the family bot's token]
    R & K & U --> D{told in the last day?}
    D -->|no| O[the family bot, in the owner's own chat]
```

**Alerts that say "press Resume"** (`alerts.WITH_RESUME`, #904) bring that button: `host_crashes_go_on`,
`repair_gave_up`, `channel_lost_paused` and `host_model_auth`. A test holds the list to the texts, in every language.
The button stays for a week, so a press does something only while Klepa is paused or stopped, or repair gave up (then
the gateway may be on hold); the owner reads the status either way. The status card offers Resume in the same cases.

**Silence.**
- **What counts.** A message counts when it is a text or an attachment, has a `host_update` row, is not answered,
  is not cancelled, and has no turn that ended normally. Any answer counts, the interim one included. A turn that
  ended normally chose its answer, even when that answer went another way: a document sent, answers offered, or no
  words at all. Only messages issued in the last day count.
- **When it is checked.** A loop runs once a minute, and only while the gateway is RUNNING (not in HOLD or STOPPED).
- **How the ten minutes are measured.** They are measured twice:
  - on the monotonic clock, from when the loop first saw the message unanswered. This clock stops while the Mac
    sleeps, so a message issued just before sleep is not silent at wake;
  - on the wall clock, from `issued_at`.
- **Each message once.** A message is alerted at most once per run of Core. What was alerted is kept in memory, so a
  restarted Core may alert a message less than a day old once more. A silence noticed within the class's hour waits for the
  next allowed alert. The alert carries only the count.

```mermaid
flowchart TD
    T[every 60 s] --> R{gateway RUNNING?}
    R -- no --> F[forget first-seen times] --> T
    R -- yes --> Q[issued text or attachment, not answered, not cancelled]
    Q --> S[remember when each was first seen, on the monotonic clock]
    S --> D{10 min on both clocks and not alerted yet?}
    D -- none --> T
    D -- some --> A{alert class silence allowed now?}
    A -- no, within the hour --> T
    A -- yes --> M[alert with the count; mark those messages alerted] --> T
```

**A model the account no longer has** (the owner, 2026-12-08). Klepa names no model and never picks one itself. When
the model says it does not exist ("This model was not found": the adapter's failure kind `model`), at the start gate's
model probe or in a person's turn, the host runs on and people get Core's apology. The service bot offers the owner
the models the account offers now, as OpenClaw lists them (`host models`), one button each, at most once an hour.
The owner's press is the pick:
- Core writes it into the config as `host.model` (`config.set_model`: the rest of the file stays, and a file that
  would not load is never written);
- Core stops and launchd starts it again, so the gateway's table names the new model;
- the offer's other buttons are spent with it.

A model OpenClaw does not know at all is refused before any hook runs, so the start gate's probe never gets its
turn. When the probe times out without its turn, Core asks the account's list: if the configured model is not in it,
the gateway is stopped with reason `model`, no "gateway failed" alert is raised, repair does not restart it (only
the owner's pick can help), and the service bot sends the same offer. A list that cannot be read, or one that still
has the model, leaves it a plain probe failure.

The list is read with `models list --refresh`: with the gateway stopped, OpenClaw otherwise shows only its local
cache, which has none of the account's models. When the list cannot be read, the message says how to pick by hand (`host models`, `host.model`, `service restart`).
Without a service bot, the `host_model_unavailable` alert says the model is gone.

```mermaid
sequenceDiagram
    participant G as Gateway
    participant C as Core
    participant O as OpenClaw CLI
    participant S as Service bot
    participant W as Owner
    alt in a turn or the model probe
        G->>C: turn failed, kind "model"
    else at start: the probe's turn never came
        C->>O: models list: is host.model there?
        O-->>C: not there
        C->>G: stop (reason model, no repair)
    end
    C->>O: models list --provider (available ones)
    O-->>C: the account's models
    C->>S: "the model is gone" + one button per model
    S->>W: offer (once an hour at most)
    W->>S: press a model
    S->>C: the pick
    C->>C: host.model written into the config
    C->>C: stop, launchd starts Core again
    C->>G: the gateway with the new model, through its start gate
```

**The status card** (#858; `klepa_core/statuscard.py`, `ServiceBot._put_card`). One pinned message in the owner's
service chat says how things are. Once a day (`daily_line_at`, 09:00 by default) Core looks at everything and edits
it. An edit notifies nobody, so when all is well the owner hears nothing. When something is wrong, a message of its own
comes as well, with only what is wrong and what to do.

What the card says, each on a line of its own, with dates in words and never "today", since it stands as it is when
Core does not run:

- the headline, "All good" or "Needs attention", and when it was last checked. A time older than this morning's means
  that Core does not run;
- what is wrong, one point each, and once under them how to restart when one asks for it: the host paused, held,
  stopped or starting; the documents folder away, silent, closed by macOS or on a full disk, in words and without the
  code (#865); copies that met other files; the newest snapshot damaged, or none for
  48 hours; sends left unconfirmed, and family messages Core failed to send, in the last 48 hours (a send, not an edit,
  an unbutton or a pin, which lose nothing; nor a status, which comes again; not the host's answers, whose refusal has its own
  alert; not a member who blocked the bot, said apart, or a message taken back); inbound updates still unhandled an hour
  after they arrived; readings running for over six hours or queued for over a day; originals whose reading failed; less
  than 5 GB free where Core keeps its data; the Mac allowed to sleep (`pmset -g`: `SleepDisabled 1`; unknown is no
  trouble; probed in a thread, since `pmset` may take its whole five-second timeout); the watchdog silent for 15
  minutes; the daily full path (below); the members who blocked the family bot;
- the last message from the family: what a person wrote to Klepa, so not a press, not a stranger's update, and not what
  the owner writes in System, `/status` included (`InboundJournal.last_message_at`, #865); the newest good snapshot's time, the free disk space, and what is not zero of:
  copies that wait, notes not yet cleared of what was forgotten;
- for a restore, last: that snapshot's number and the privacy journal's head, `seq` and the first 8 hex of its hash.
  They are on Telegram because the Mac may be gone. The owner types them.

All by count, never by name or text. The message leaves out two kinds of trouble that the card shows: undelivered
messages and unread files, which the list below tells one by one, and a host that is starting, which needs nobody.

```mermaid
flowchart TD
    D[09:00: the daily check] --> C{a card in this chat,<br>by this bot, in this tab?}
    C -- yes --> E[edit it: no notification]
    C -- no --> N[send it silently,<br>pin it when it has arrived]
    D --> W{something the list<br>does not tell?}
    W -- yes --> M[a new message:<br>what is wrong, what to do]
    W -- no --> Q[nothing is written]
    P[a button on the card] --> E
    A["/status, or a press under<br>another message"] --> EA[edit the card,<br>and answer below]
    E -- Telegram: not found,<br>or cannot be edited --> N
    EA -- the card is gone --> AC[the answer is the card now:<br>pinned, and no other is sent]
    ST["/start"] --> S[a new card below,<br>the old one unpinned]
    R[restore from a snapshot] --> H[HOLD over, host up] --> S2[a new silent card,<br>the snapshot's one unpinned]
```

- **One card.** `host_setting` `status_card` keeps the bot, the chat, the tab, the message and the outbox keys of its
  last text and of its pin, so a restart or an upgrade goes on with the same card. Message ids are each bot's own: a card
  of another bot or chat is no card. The first text is a silent send (`disable_notification`); `card_forever` looks
  every 15 seconds whether it arrived, and pins it. A send still waiting is replaced by a newer one, and one that got no
  answer from Telegram is not repeated until the next check.
- **Pinned once.** `pinChatMessage` goes through the outbox like a send. In a private chat Telegram notifies nobody of a
  pin; it leaves a line "pinned a message", so the pin is repeated only with the next text after Telegram refused it or
  did not answer. The bot's own line is no message for Core or the model.
- **Gone.** The Bot API sets no time limit for a bot's edits of its own messages. Only an edit refused with "message to
  edit not found", "message can't be edited" or `MESSAGE_ID_INVALID` means that the card is gone, and then a new one
  comes silently. When the owner had just asked for the status, the answer to them went out with that edit, and it
  becomes the card instead of a second message (#865; `StatusCard.answer`, the answer sent with the last edit; not an
  older one, which says how things were then, nor one Telegram refused or may not have heard). Another refusal, or no answer, brings no second card. An owner who cleared the chat on their side only
  is not told to the bot, and its edits go on; `/start` brings a new card.
- **No old text over a new one.** A newer text takes back the edits of the card that still wait. One that was on its way
  just then and comes back to be tried again is dropped by the outbox, which sends no edit of a message once a newer one
  is queued.
- **Its buttons.** Status, and Pause, or Resume while the host is paused or Core stopped it. Below them, each in a row of its own, Modules (#1144) and Check for updates
  ([the look when the owner asks](#upgrade), #1293), which their own press does not spend. Each id is 128-bit, one-time but for these two, and bound to the chat, the message and a lifetime of a week. Every text brings fresh ones. A press edits the
  card in place. An expired, spent or voided button on the card only refreshes it, so a card that stood for more than a
  week still works. Under any other message a press answers with a message below, and the card is edited too, as with
  `/status` in words; before there is a card, that answer becomes it. The reply to any other word in the service chat
  carries the same buttons.
- **A card made during a start** is edited once the host is up, so it does not say "is starting" until the next day.
- **Restore.** A snapshot's card may have been replaced since it was taken, and its buttons are void. The restore marks
  it as old: when the HOLD is over and the host is up, a new card comes silently and the old one is unpinned. In the
  HOLD the answers to `/status` and presses are ordinary messages.
- **An older pin may stay** in two rare cases: after a restore from a snapshot older than the card itself, and after a
  change between one bot and two. The state no longer knows that message; the newest pin shows first.
- **Off.** With `daily_line_at = "off"` there is no card, and every Status is an ordinary message.
- **From before.** Daily lines already in the chat stay. The first check after the upgrade sends the card.

**Needs attention (#398).** Besides the counts on the card, the service bot sends the owner a list, checked every ten
minutes: each family message Core failed to send in the last 48 hours (to whom and when, never its text; the same
sends as the card counts), then each original whose reading failed (by its name, cut at 80 characters, or as "a
private file" of a member for another member's personal space); newest first, so a new item shows above a long list.
It goes at once when it holds an item not told before, and otherwise again only a day after it was last told; an item
leaving it (a send aging out of its 48 hours, one file read again) tells nothing new (#401). `alert_state` keeps when it
was last told (`attention`) and each item told (`attention_item:<digest of the item>`). At most 20 items, the rest
counted; nothing sent or marked while the owner's service chat is not bound. A time not as Core writes it shows as "?",
never stopping the list. Sending a file again reads it again, which takes it off the list. A file that can never be
read (damaged, password-protected) is taken off by the list's button "Stop listing these files". The button and the
line on sending a file again come only when the list has room for an unread original: undelivered messages go first. The button carries the records the list showed, and only those get
`evidence.unread_set_aside_at`, so they leave the list and the card's count; a file whose reading failed after the list
went is not touched. They stay kept. Another file that fails later is listed, and so is a set-aside file sent again
whose reading fails again: the new reading clears the mark (#401).

```mermaid
flowchart LR
    T[every 10 min] --> L{list empty?}
    L -- yes --> C[forget the last list]
    L -- no --> D{an item not told before,<br>or a day since the last?}
    D -- no --> W[wait]
    D -- yes --> B{owner's service<br>chat bound?}
    B -- no --> W
    B -- yes --> S[System tab: Needs attention<br>whom and when, names]
    S --> X[button: Stop listing these files]
    X --> Y[the unread originals it showed<br>set aside: off the list and the count]
```

**What a button carries** (#273): `klepa:<id>`, where `<id>` is the button's `button_action` row: 128 random bits,
with the chat, the message, the lifetime and whether it was used. The `klepa:` namespace is for the move to OpenClaw's
own Telegram channel, where the Klepa plugin claims presses by namespace. A press is read in either form
(`klepa_core.buttons.button_id`), so buttons sent before the change, bare ids, keep working.

```mermaid
flowchart LR
    send["Core sends a button<br/>row id = 32 random hex"] --> wire["callback_data = klepa:&lt;id&gt;"]
    wire --> press["a press comes back"]
    old["a button sent before #273<br/>callback_data = &lt;id&gt;"] --> press
    press --> read["button_id(): drop one klepa: prefix"]
    read --> row{"button_action row<br/>own chat, own message,<br/>lifetime, not used?"}
    row -- yes --> act[the press's action]
    row -- no --> expired["no longer works"]
```

**After a press** (#183): one way for every kind of Core's buttons, in both bots. The service bot's, the workflow
buttons, reminders' «Done» / «In an hour» and «Set it», a moved deadline's «Вернуть» and quick answers:
- **Spent and greyed.** A press spends what it answers (a service-bot message answers one press, its other buttons
  spent with it). Through the outbox (`Outbox.retire_buttons`, recorded and retried), the spent buttons stay in
  sight, greyed.
- **The choice ticked.** The pressed button is ticked with its label, its own leading emoji giving way: "✓ GPT-6.1-Sol",
  "✓ Done". On another person's copy it shows who pressed it: "✓ Member".
- **Several kinds on one message.** Each edit starts from the message's keyboard as the last edit left it, so a
  later press keeps an earlier tick, and Core's buttons not yet spent stay live.
- **No tick when nothing was done.** A press that found the workflow changed meanwhile greys its buttons with no
  tick, and so does a press after the buttons' lifetime, which also answers that the button no longer works. An
  upgrade press greys every other release offer too.

```mermaid
sequenceDiagram
    participant W as Owner
    participant S as Service bot
    participant C as Core
    participant T as Telegram
    W->>S: press a button
    S->>C: callback (klepa:<button id>, chat, message)
    C->>C: one-time id, own chat and message: spend the message's buttons
    alt within its lifetime
        C->>C: the press's action (status, pause, model, upgrade, restore)
        C->>T: editMessageReplyMarkup: grey, the pressed one ticked
        C->>T: answerCallbackQuery
    else expired
        C->>T: editMessageReplyMarkup: grey, no tick
        C->>T: answerCallbackQuery "no longer works"
    end
```

**The daily full path** (spec «Самопроверка»; `klepa_core/selfcheck.py`), at 03:50 local, after the snapshot and
before the session forget. A test file goes the way a family's document goes, in the service space `test`:
- **save:** a one-page PDF whose text holds a random token `klepacheck<12 hex>` goes to `incoming/_test/`, read back
  against its sha256, and becomes a record of space `test`, tagged `test`, channel `core`, never copied to the
  documents folder (`copy_state 'none'`). No card, so a restore never recreates it; no extraction (channel `core`).
- **read:** its `pdf` job waits in the live queue (up to 30 minutes) and is read by the reader in the sandbox
  (up to 5 minutes once claimed: queue time never counts against the reading). Its page has enough letters to be
  read as text, not taken for a scan.
- **find:** the live search, in space `test`, finds the record by the token, and its text holds it.
- **delete:** every row (`job`, texts, index, scan pages, readings, the record) and the file go.

The result is kept in `host_setting` `full_path` and shown on the status card only when it is not well: waiting for the queue
(still queued after 30 minutes: no alert), or "failed at <step>", which needs attention and raises
`full_path_failed` with the step in the family's language. Waits in a row are counted: the third one in a row needs
attention, since the readers never get to the test file. A last result older than 48 hours shows as "not run since
<time>" and needs attention too: the check stopped running. With `full_path_at = "off"` the card says nothing of it. No
person's folder and no shared folder may be `_test`: the config refuses it. The full path is the last daily job, so a catch-up run
never holds back the snapshot or the daily check behind it. A check cut short leaves its record; the next check deletes it first, unless its reading still
runs. `test` is in nobody's list of spaces: people's spaces come from the config. Schema 23 added the kind `test` to
`space` by a rebuild, foreign keys off while it ran.

```mermaid
flowchart LR
    S[sweep leftovers] --> W[save: PDF with token, record in space test]
    W --> Q[job queued: pdf]
    Q --> R{claimed within 30 min and done?}
    R -- still queued --> X[waited]
    R -- failed, or reading over 5 min --> F[failed: reading]
    R -- done --> N{search finds the token?}
    N -- no --> F2[failed: search]
    N -- yes --> O[ok]
    X & F & F2 & O --> D[delete record, rows and file]
    D --> L[result kept; alert on failure]
    L --> A{needs attention?}
    A -- failed, 3rd wait in a row, or older than 48 h --> Y[card and message: Needs attention]
```

**The documents probe.** Core writes, reads back, lists and removes a small file with a unique name. Listing matters:
macOS lets a background process without permission write a known path in a protected folder but refuses to list it.

**Daily jobs** run once a day after their time, and once on wake after sleep or downtime. A job is marked as run
before it starts, so a job that brings Core down is not repeated in a loop. They are: `snapshot` and `daily_line` (the daily check behind the status card; their
configured times), `forget_sessions` (04:15), `voice_retention` (04:45, #392), `week_summary` (09:00: the month on the 1st to 3rd, the week on other Mondays), `workflows` (09:05, the yearly summaries)
and `full_path` (its configured time, last).

**Fault isolation.** Only family intake can stop Core; launchd then starts it again. The service bot, the scheduler,
the snapshot copier and the start-up probe restart themselves after a failure, and a broken service bot token turns
only the service bot off, which the family bot then tells the owner (Service bot and health).

## Instances

Code: `klepa_core/instance.py`. Several Klepas can live on one Mac, for example the family's and a test one. A
config's `instance` names one; every launchd label and the program folder are built from it in `instance.py` and
nowhere else (`tests/test_instance_guard.py` keeps it so). A config without a name is the unnamed install and keeps
the names it always had.

**The `klepa` command** (#242; written by `install.sh`'s `write_command`). Each install's program folder holds a small
`sh` script, `klepa`. install.sh writes it on a first install, on an upgrade's `--build-venv` (which gets no
`--instance`: the script finds its install itself) and on a rerun of the same version. At run time it takes its
install from its own folder (`…/Klepa` is the unnamed install, `…/Klepa/<name>` the named one, also when that folder
is a link), says which it is in `KLEPA_INSTANCE` (#501: the agent's Python may lie in another install's folder; a program folder
outside `…/Klepa` says nothing), reads the Python
Core's agent runs from the agent's plist (awk, as install.sh does), else takes the newest `venv-*` (then the legacy
`venv`) whose Python imports `klepa_core`, and `exec`s `python -m klepa_core "$@"`. So it always runs the version
the agent runs, across upgrades and rollbacks (a rolled-back upgrade removes the venv that failed). Core's alerts name it in full: `Locale.command` and
`Locale.config_path`, filled by `load_config` (`instance.command`, `shlex.quote`), go into every text that tells a
person to run something, on its own line; setup's texts get it once the install is chosen. An error's text for the
Terminal or the log uses `Locale.run`, the same command whole; `tests/test_command_texts.py` finds a bare `klepa <word>`
in Core's messages, and a command given without its program. `klepa` is a reserved instance name.

**From anywhere** (#464; `write_dispatcher`). `~/.local/bin/klepa`, one for the Mac, `exec`s an install's own `klepa`:
the one named by a leading `--instance NAME` (dropped) or by the command's own `--instance` (kept), else the only one,
else the family's. install.sh writes it on every run for an install, an upgrade's `--build-venv` included (only for a
program folder under `…/Klepa`), and never over a link or a file without its mark. A failure to write it stops
nothing. The mark carries a number, so an older release's installer leaves a newer file alone. An install's command
is for that install only: Core refuses a config whose `instance` is not `KLEPA_INSTANCE` (`__main__._own_install`),
and setup refuses another name (`choose_instance`), since the agents would get this install's Python, which its next
upgrade removes; `service status|restart|uninstall --config` only name launchd agents and stay allowed. Core's
messages keep the full path: Core does not know the PATH of a person's Terminal.

```mermaid
flowchart LR
    D["~/.local/bin/klepa"] -->|"--instance, the only one, or family"| K
    K["…/Klepa/&lt;name&gt;/klepa"] --> F{"its folder"}
    F -->|"…/Klepa"| L0["KLEPA_INSTANCE empty<br/>label klepa.core"]
    F -->|"…/Klepa/name"| L1["KLEPA_INSTANCE=name<br/>label klepa.name.core"]
    L0 --> P{"agent plist's Python runs?"}
    L1 --> P
    P -->|yes| X["exec python -m klepa_core …"]
    P -->|no| V["newest venv-* (then venv) that imports klepa_core"]
    V -->|found| X
    V -->|none| E["one line on stderr, exit 1"]
```

```mermaid
flowchart LR
    subgraph unnamed["config without instance (test Klepa)"]
        A1["klepa.core<br/>klepa.watchdog<br/>klepa.gateway<br/>klepa.botapi"]
        A2["~/Library/Application Support/Klepa/<br/>python, venv, openclaw, botapi<br/>(and uv/, shared by all)"]
        A3["its data_dir, bots, ports"]
    end
    subgraph named["config with instance = &quot;family&quot;"]
        B1["klepa.family.core<br/>klepa.family.watchdog<br/>klepa.family.gateway<br/>klepa.family.botapi"]
        B2["~/Library/Application Support/Klepa/family/<br/>python, venv, openclaw, botapi"]
        B3["its data_dir, bots, ports"]
    end
    LA["~/Library/LaunchAgents"] --> A1
    LA --> B1
```

- Core's and the watchdog's agents are written by `service install`; the watchdog gets Core's label as `--label`
  (an agent written before instances has none and watches `klepa.core`).
- The gateway's agent lives in the data folder and is named by `HostLayout.label`.
- `service restart|status|uninstall` act on `--config`'s instance; without it, on the install whose command was typed
  (`KLEPA_INSTANCE`, #501; for a command written before that, the install whose program folder holds the running
  Python, #488); from any other Python, on the unnamed install. They name the install they act on.
- Ports, bots and folders are each config's own. The setup run (below) picks ports no other install's config names
  and refuses a bot token another install or the old Klepa uses.

### Bootstrap and releases

Code: `install.sh`, `.github/workflows/release.yml`. A tag `v<version>` on a commit of main, once the tests pass and `uv.lock` is current, publishes a release with
four assets: the
source tarball (`git archive`), `install.sh`, `CHANGELOG.md` and `SHA256SUMS` over the three, also in the release notes.
The changelog is an asset of its own so that an installed Klepa can read what a new version brings before anybody presses
"Upgrade" (#1267), without the tarball. The workflow
refuses a tag whose version differs from `pyproject.toml`, `klepa_core.__version__` or `install.sh`'s
`KLEPA_VERSION`, so a script from release X installs X. It also refuses a version of which `CHANGELOG.md` says nothing:
that version's part (`.github/changelog_part.py`) opens the release notes, before the install command. The part is written
when a release is put together, in words for a family. `install.sh` (bash 3.2, no `sudo`) gets a pinned uv into
`Klepa/uv/<version>/` (its SHA-256 is in the script), the tarball of its own `v$KLEPA_VERSION` (checked against that
release's `SHA256SUMS`), makes the instance's Python (`--no-bin`: no `python3.13` in `~/.local/bin`) and venv, installs `uv
export --frozen` with hashes, builds Core's wheel with the hash-pinned `build-requirements.txt` in a throwaway venv,
and runs `setup` on the terminal's own device (`/dev/ttys003`, from `ps -o tty=`; not `/dev/tty`, which the question library's event loop on macOS reads as ended). Each version gets its own venv, `<instance>/venv-<version>`. A name whose Core agent
exists is never reinstalled under it. The installed version is asked of the python that agent runs. With this
version, only setup runs again: it goes on, or says it is done. An older version is upgraded (see Upgrade below). A
newer version stops the run. `get_uv` and `get_source` set variables instead of printing: in `$(...)` bash 3.2 drops `-e`. Its functions are
tested by sourcing the script (`tests/test_install_sh.py`).

```mermaid
sequenceDiagram
    participant M as Maintainer
    participant GH as GitHub release
    participant I as install.sh
    participant K as ~/Library/Application Support/Klepa
    M->>GH: tag v0.2.0 (release.yml: versions match)
    GH-->>GH: klepa-0.2.0.tar.gz, install.sh, CHANGELOG.md, SHA256SUMS
    I->>GH: install.sh (latest), then its own v0.2.0's tarball and SHA256SUMS
    I->>K: uv/0.10.2/uv (pinned SHA-256)
    I->>I: tarball SHA-256 == SHA256SUMS?
    I->>K: family/python, family/venv-0.2.0 (locked deps, Core)
    I->>I: klepa_core setup --instance family (on the terminal device)
    Note over I,K: installed already, older: build family/venv-0.3.0,<br/>then venv-0.3.0's klepa_core upgrade --venv
```

### Upgrade

Code: `klepa_core/upgrade.py`, `releases.py`, `upgrade_job.py`, `servicebot.py`.
- **The offer.** Once a day, at `schedule.release_check_at`, the service bot reads GitHub's latest release. Drafts and
  pre-releases are skipped. A version newer than Core's is offered once, with «Upgrade» and «Not now» buttons that
  stay valid for 14 days. That the offer was made is kept in `alert_state` as `release_offer:<version>`, so «Not
  now» waits for the next version. The offer names the version, says what is new in it, and links the release's page.
- **What is new, before the press (#1267).** Code: `releasecard.py`. The text of a version that is not installed is not
  on this Mac. The daily look only leaves the release in memory; the loop `release_card` fetches `SHA256SUMS` and
  `CHANGELOG.md` of that release (1 MiB each at most), checks the sum, and keeps the lines of the versions after the
  installed one and up to the offered one that hold to the authors' rules (`whatsnew.check`) and are for this family. The
  owner's reader words them in one turn, as after an upgrade, with an instruction that says that the version is not
  installed yet. The sum shows that the file is the one the release was published with, not who published it; that is the trust
  `install.sh` has too. The text of the release's page is not used.
  - The card waits for the words for three minutes, and the other daily jobs not at all. When nothing is worth telling,
    or no line is for this family, it says so; with a line under Security, that the version makes Klepa safer. But when a
    line was left out for breaking the rules (`release_lines_left_out`), it says where to read the news instead: this
    Klepa cannot know that there is nothing.
  - Without words (paused, no reader, the usage limit, a turn that failed or came late, no such file, GitHub away) an
    English card shows the first three lines, if they were read, and one in another language says where they can be
    read in English. After a wrong sum (`release_notes_refused`) the card says nothing of news.
  - A look that is caught up in the quiet hours, or less than three minutes before them, is held until they end, unless
    `release_check_at` itself lies in them; so is a card whose words came only after they began, and none comes while an
    upgrade runs. What waits is in memory alone: after a restart the next look finds it again,
    and `WhatsNew.begin` ends a unit that the last run had queued.
  - Who pressed «Check for updates» gets the same card at any hour, and it takes the place of a daily one that
    waits, which comes after all when theirs could not be sent. After eight seconds without the words Klepa says that she
    is looking, after a minute the card goes without them, and once an upgrade runs nobody waits for it. Words that came
    once serve every later card of that version until Core stops.
  - A card that told the news, or that there are none, leaves `offered:<version>` in `news_told`, and «Upgrade» under it
    `read:<version>`. Then the word that the upgrade is done goes without them, for three days from the card. An upgrade
    from the Terminal tells them. A card leaves no mark when a line was left out, or when an earlier upgrade could not
    tell its own news (`WhatsNew.owes`): then the word after this upgrade tells all of them, the card's once more.

```mermaid
flowchart TD
    D["the daily look found a version"] --> Q{"quiet now, or<br/>in three minutes?"}
    Q -->|"yes: held"| Q
    Q -->|no| F
    A["the owner pressed «Check for updates»"] --> F["SHA256SUMS and CHANGELOG.md<br/>of that release"]
    F -->|wrong sum| T["the card without a word of news"]
    F -->|"not there, or GitHub away"| W
    F -->|right sum| L{"lines for this family?"}
    L -->|none| N["the card: nothing they would notice"]
    L -->|some| R["the owner's reader, write_news"]
    R -->|written| C["the card with Klepa's words"]
    R -->|nothing worth it| N
    R -->|"failed or too late"| W["English: the first three lines;<br/>else: where to read it"]
```
- **The look when the owner asks (#1293).** «Check for updates» stands under the status, wherever Core can start an
  upgrade, so not in the HOLD of a restore. A press reads GitHub's latest release at once, beside the other presses,
  for 20 seconds at most, and always gets an answer: the same offer, also for a version that was offered before or put
  off, and then it may take a minute more until what is new is worded, with a word before it that she is looking (above); that nothing newer is out, with the installed version; that GitHub could not be asked; or that an upgrade is
  running. Presses while the look is under way, or within ten seconds of its answer, are the same question. The button
  installs nothing. What it offers is marked in `alert_state` like a daily offer, so the daily look does not offer that
  version again, and the button can, as often as it is pressed.
- **The press.** «Upgrade» writes and loads a one-shot launchd agent, `klepa[.<name>].upgrade`. It runs `klepa_core
  upgrade --config C --to X --report` from Core's own python, and its output goes to `logs/upgrade.out.log`. Its plist
  is in `data_dir/launchd/`, never in LaunchAgents: launchd would run it again at every login, a failed upgrade too.
  The job outlives Core, which it stops and replaces. With `--report`, a failure before anything changed is told as
  well, for example the download or the lock.
- **«Upgrading…» never comes after the outcome (#189).** Core puts the line into its outbox before it loads the job,
  held until the job has started; a job that does not start withdraws it. If it is still unsent when the upgrade has
  stopped Core, or is about to tell an outcome, the upgrade withdraws it (`withdraw_starting`). That is before the
  copy aside, so a rollback does not bring it back.
- **One at a time.** A press while `upgrade.lock` is held starts nothing and says an upgrade is running. So does one in
  the minute after an upgrade was started, when its job may not hold the lock yet; and «Check for updates» says so then
  instead of a new offer. A press on one offer spends the buttons of every other offer. `service uninstall` boots out the upgrade agent first.
- **Pressed late.** A press for a version that is installed already starts nothing. A press after 14 days only gets
  "button expired". The daily look offers a version once, even after a rollback: «Check for updates» or the Mac command
  (upgrading.md: Upgrading) is the way then, or the next release.

At the Mac, that Klepa's own `klepa upgrade (--config C | --instance NAME) [--to X]` does the same. It moves an installed Klepa to
a newer release (the installer design, section 6).
- **Not while the model's usage limit is used up (#1164).** First the running gateway is asked how much of the
  account's limits is used (`usage.status`, no turn of the model; an answer more than two minutes old is asked for again). A used-up one ends the upgrade there: nothing is
  built or stopped, and the owner reads until when, in the output, the log and the service chat, also after the button.
  When it cannot be told the upgrade goes on, and a limit that runs out in the middle of it does not fail the start
  gate.
- **Building.** The new version goes into a venv of its own beside the current one. That release's `install.sh
  --build-venv` builds it, with the uv and build tools that release pins. The script is run only after its SHA-256
  matches the release's `SHA256SUMS`.
- **Switching.**
  1. Core and its watchdog are stopped. Core's lock being free shows it has stopped.
  2. `core.db` and the inbound journal are copied aside with SQLite's backup into `before-upgrade-<from>-<when>/`.
  3. When the runtime pins change, the gateway's state is copied aside too, with `state.version`, and the gateway is
     stopped before the copy, only once Core's lock is free: Core's shutdown with its gateway already gone logged no
     `core_stopped`, and the next start alerted the owner of a crash (#511). The pins are Node, OpenClaw and a tag of
     the lockfile and the local search's pinned files (`lock_tag`); the new version's python reports them, so a
     release that brings or changes those files runs
     `host install`, which fetches them (0.3.58 did not: its tag was the lockfile's alone). The OpenClaw folder is
     keyed by the lockfile's tag only, so a new search file does not reinstall OpenClaw.
     `host install` then runs with the new venv.
  4. `service install --python <new>` points Core and its watchdog at the new venv. The own Bot API server's agent,
     if there is one, follows.
- **Timing.** The ten minutes count from the new Core's start, so a slow `host install` does not use them up.
- **Failures.** A step that raises after Core was stopped rolls back. The causes covered include a timeout, a full
  disk, Ctrl-C and a closed terminal (SIGINT, SIGHUP and SIGTERM are ignored during the switch). A rollback that fails
  too tells the owner that help is needed at the Mac (`upgrade_stuck`).
- **The gate.** The upgrade waits up to ten minutes for the new Core's brief to carry the new `core_version`, a
  heartbeat after the switch, and the gateway `RUNNING`. A brief the old Core left never passes.
- **While Klepa is paused (#842).** The start gate waits for Resume then, so a paused gateway never got to `RUNNING`,
  and each upgrade was rolled back though nothing was wrong. The new Core now looks at what can be seen without a turn:
  one gateway process sends full heartbeats for 30 seconds, says it has started, and refused no hook. Core then writes
  `RUNNING` into the brief, the word an older version's upgrade knows too, and `paused`. The upgrade passes, Klepa stays
  paused, and the owner reads so (`upgrade_done_paused`): Core says it, not the upgrade, through the file for kept
  reports below, for only Core can hang the Resume button under it (#904). The hook probe and the model probe still come only with
  Resume. If they fail then, the owner gets the usual alert, and nothing is rolled back.
- **What the owner reads meanwhile (#840).** The upgrade tells its own end, so the new Core keeps its alarms of a
  gateway that failed back while the upgrade's lock is held (`upgrade_job.UnderWay`), for eleven minutes from its own
  start at the most. An upgrade that dies halfway lets go of the lock, and Core then says the last of them if the
  gateway still does not run. What only the owner can cure, such as a missing model token, is said at once.
- **Why it failed.** A rollback puts the databases back, and Core's events with them. So Core names its gateway's last
  failure in the brief (`host_reason`), and the upgrade copies it into `logs/upgrade.log`. Core writes it to its own
  error log too.
- **Rollback.** A gate that does not pass puts the copies back, then the old venv's agents. The `-wal`/`-shm` files
  are removed first, because the new Core may have migrated the schema. Messages that came in meanwhile may be lost,
  and the owner is told so.
- **The report.** The upgrade tells the owner the outcome with the service bot's `sendMessage`, as the watchdog does,
  because Core is stopped or restarting meanwhile. The chat comes from the brief. The steps go to `logs/upgrade.log`.
  That it is done is Core's to say, for Core runs by then and adds what is new (#1148, below); the upgrade says it
  itself only when it cannot leave it to Core.
- **What Core says for it (#841).** A report that Core is to say, or that Telegram did not take, is kept in
  `data_dir/upgrade_news.json`, readable by the user only. Core looks for it every 5 seconds (`upgrade_job.News`), puts it into the service bot's outbox, which
  tries until Telegram takes it, and removes the file. It waits while an upgrade runs, since a rollback would put the
  outbox back too, and while the owner has no chat with the bot. A report that is true no more is dropped: another
  version runs by now, or it is a week old. `upgrade_stuck` is kept as `upgrade_rolled_back`, for Core can only say it
  once the old version runs after all. Told on a later day, the text names the day Klepa stopped, not the hour alone.

```mermaid
flowchart TD
    E[the upgrade ends] --> P{it is done?}
    P -->|yes: Core adds what is new,<br/>or, while Klepa is paused, the Resume button| F
    P -.->|yes, but it cannot be kept for Core| S
    P -->|no| S{sendMessage works?}
    S -->|yes| D[told; an older kept report goes]
    S -->|no| F[upgrade_news.json]
    F --> C{Core runs, no upgrade does,<br/>the owner's chat is known}
    C -->|not yet| C
    C -->|yes| T{still true, and younger than a week?}
    T -->|yes| N{it is done, and not paused?}
    N -->|no| O[service bot's outbox, once]
    N -->|yes| W[what is new, below] --> O
    T -->|no| X[dropped]
```
- **What is new (#1148).** Code: `whatsnew.py`, the unit in `host/reader.py`, `write_news` in `host/tools.py`; tables
  `news_told` and `news_unit` (schema 72). The one source is `CHANGELOG.md` (#1267, `changelog.py`): the wheel carries
  it, and the release notes open with the same lines. A line may end in `<!-- needs: mail -->`: a module, an entry of
  Core's own, a switch (`reactions`, `web-search`) or `owner`; `owner or rounds` is a thing that is off until the owner
  turns it on. It counts only where all it names is there; a name that Klepa does not know, or a remark that she cannot
  read, keeps the line back. New are the lines of the versions after the newest one in `news_told`. Where that has none,
  the version the upgrade came from is put in first (it stands in the name of the upgrade's copy of the databases), so an
  upgrade over several versions tells of all of them, and a new install of none. A rollback takes the marks back with the
  database.
  - Core gives 12 lines, the newest first and repairs last, and nothing of the family, to the owner's reader: one turn with `# Klepa's news` and
    the one tool `write_news`. It picks one to three and says them in the family's language, or says that none is worth a
    message. Core refuses ids it did not list, a digit that no told line holds, and whatever Telegram would make a link, a
    mention, a command or a phone number of.
  - A button of the service chat or a module that a line names in quotes is given to the turn by the name that the chat
    shows in the family's language (`names_in`), read from the locale and the modules' own titles; a module's title of
    more than one word also without quotes. So the turn does not translate a name given this way. When the names
    cannot be read (`news_names_failed`), it gets the lines as they stand. The turn writes to one person, informally,
    like the other texts of the service chat, and in no form that shows whether that is a man or a woman.
  - There is one message, never a second one. It waits for the words at most 3 minutes from the upgrade's end. At once and
    without them it goes when nothing is new, no reader runs, the usage limit is used up, or the turn failed; so does the
    one that says Klepa is still paused.
  - With the words, or with "nothing worth it", the version is marked in the message's own transaction. Without
    them the lines stay new for the next upgrade.

```mermaid
flowchart TD
    K["upgrade_news.json: it is done"] --> H{"«Upgrade» was pressed under a card of this<br/>version that told its news, in three days?"}
    H -->|yes| P
    H -->|no| L{"lines of versions after the last told<br/>that this family has?"}
    L -->|none| P["the plain sentence, at once;<br/>the version is marked"]
    L -->|"some, but Klepa is paused, no reader runs,<br/>the limit is used up, or it is 3 minutes late"| Q["the plain sentence, at once;<br/>the lines stay new"]
    L -->|some| U["news_unit queued:<br/>the owner's reader, write_news"]
    U -->|"failed, or 3 minutes over"| Q
    U -->|"nothing worth it"| P
    U -->|written| M["one message: the plain sentence<br/>and Klepa's words; the version is marked"]
```
- **"What is new?" at any time (#1267).** Code: `newsdesk.py`, the entry `NEWS` in `modules/builtin.py`. Every person's
  prompt has the line `klepa_news(days: number): What is new in Klepa. A month is 30.` among the modules, and the model calls it through
  `klepa__module` when somebody asks about Klepa herself. Core reads the changelog that came with it and answers with
  the lines of that many days back (1 to 366), by the day a version came out and not the day it was installed here,
  newest first and repairs last in a version. Two thirds of the lines are repairs, and a month has over a hundred: so all
  that is new is given, up to 100 lines and 12,000 characters, repairs only while there are fewer than 40 in all, and how many are left out. A
  version that is not installed is no part of it. With nothing in those days it gives the newest version that has something for this person. How to tell them
  (two to four that matter to this person, the next few when they ask for the rest) stands in the answer, so it costs no
  prompt anything; before the lines and once more after them, for after them alone the model told of twenty at once.
  - Each person gets what is for them (`newsdesk.has`): what a line needs must be on for this very person, while the news
    after an upgrade ask whether anybody here has it. A member never hears of something that is off for them, nor that
    somebody else has it. The owner also gets the lines with `owner or ...`.
  - A line that needs something says whether they have it now, for "off until you turn it on" was true on the day it was
    written: "on for them", or to the owner "off for them" and which card of `modules_card` is for it. Reactions have none.
  - The owner hears of a newer version whose offer still waits for a press in the service chat (`ServiceBot.offer_waits`).
  - Buttons and modules stand in the lines by the names of the chat, as above. When the changelog cannot be read
    (`news_unread`), she says that she cannot tell now.

```mermaid
flowchart TD
    A["somebody asks what is new:<br/>klepa_news, days back"] --> B{"can the shipped<br/>changelog be read?"}
    B -->|no| N["she cannot tell now"]
    B -->|yes| V["the lines of versions<br/>up to the installed one"]
    V --> W{"has this person<br/>what the line needs?"}
    W -->|"no, and it is not for the owner"| X[left out]
    W -->|"no, but it is for the owner"| O["off for them, and the card for it"]
    W -->|"yes, or it needs nothing"| T[told]
    O --> D{"any in those days?"}
    T --> D
    D -->|yes| L["what is new, and repairs<br/>while there is room"]
    D -->|no| F["the newest version<br/>with something for them"]
```
- **Pruning.** Only the old and the new venv are kept, and the last two copies aside. In the unnamed install's root,
  `PROGRAMS_HOME`, nothing but `venv` and `venv-<d>.<d>.<d>` is touched. Instance names have no dots, so an
  instance's folder never matches. A failure here is only logged: the owner was told the upgrade is done.
- **Old runtimes (#115).** The gateway's Node and OpenClaw folders of versions before the two kept ones go too, about
  600 MB per change of OpenClaw (`prune_runtimes`). A folder of a version after the running one stays: live tests of a
  version to come build into the test install's folder. The same OpenClaw with another lockfile goes by when it was
  made. A running gateway loads parts of its OpenClaw late, so this comes
  only after the gate, and in doubt nothing goes until the next upgrade:

```mermaid
flowchart TD
    G[the gate has passed] --> D{the runtime folder is the install's own,<br/>and no other install's config names it?}
    D -->|no, or a config cannot be read| K[all stay]
    D -->|yes| N{both kept versions name their folders?}
    N -->|no| K
    N -->|yes| C["candidates: node-v&lt;d.d.d&gt; and openclaw-&lt;d.d.d&gt;-&lt;12 hex&gt;, real folders only;<br/>not a kept version's, not named by the klepa-openclaw wrapper,<br/>not of a version after the current one"]
    C --> P{does any process on the Mac name a candidate,<br/>or can ps not tell?}
    P -->|yes| K
    P -->|no| R[each renamed to *.removing, then removed]
```
- **Concurrency.** `upgrade.lock` refuses a second upgrade. `install.sh` at the Mac takes the same lock before it builds
  the new venv, since two builds would write into one folder (#190), and reads the installed version again under it. It
  lets go just before it starts `klepa_core upgrade`, which takes the lock itself. With `--build-venv` it takes none:
  the upgrade that runs it holds the lock already.

```mermaid
sequenceDiagram
    participant S as service bot (Core)
    participant U as upgrade (old venv, or install.sh's new one)
    participant GH as GitHub release
    participant L as launchd
    participant C as Core (new venv)
    participant O as owner (service bot)
    alt once a day
        S->>GH: releases/latest
        S->>GH: SHA256SUMS and CHANGELOG.md of vX
        S->>O: «Klepa X is out», what is new, [Upgrade] [Not now], once per version
    else the owner asks
        O->>S: Check for updates
        S->>GH: releases/latest, at once
        S->>O: the same offer, or: nothing newer, GitHub not reached, an upgrade is running
    end
    O->>S: Upgrade
    S->>S: queue «upgrading…», held
    S->>L: load klepa.upgrade (one-shot job)
    S->>O: «upgrading…», once the job has started
    L->>U: klepa_core upgrade --to X
    U->>GH: install.sh + SHA256SUMS of vX
    U->>U: install.sh --root R --build-venv → R/venv-X
    U->>L: bootout watchdog, core (wait for core.lock)
    U->>U: withdraw «upgrading…» if still unsent
    U->>U: copy core.db, inbound.db (+ host state if OpenClaw changed) aside
    U->>L: venv-X python: [host install], service install
    L->>C: start
    C-->>U: brief: core_version X, beat, host RUNNING
    alt gate passed within 10 min
        U->>C: upgrade_news.json: upgrade_done (upgrade_done_paused while Klepa is paused)
        C->>O: it is done, with what is new
        U->>U: prune old venvs, copies and gateway runtimes
    else no gate
        U->>L: bootout, copies back, old venv: [host install], service install
        U->>O: upgrade_rolled_back (version, since when, log)
    end
    Note over U,O: not sent? kept in upgrade_news.json, and Core tells it
```

### The setup run

Code: `klepa_core/setup/`. `klepa setup` (docs/setup.md) is a list of steps (`steps.STEPS`), each an async
function of a `Context` that asks through an `Asker` (`ui.py`: questionary at a terminal, `Scripted` for `--yes` and
tests, `WithFlags` for answers given on the command line). `state.Progress` keeps what is done and the answers in
`<program folder>/setup.json` and refuses a key named like a secret. `discover.py` only reads: launchd plists, other
configs' ports and token files (as hashes), the old Klepa's `openclaw.json`, the Mac's language and time zone.
`pairing.py` reads the family bot's updates while Core is not running; `compose.py` writes the config. The run's
words are data in `setup/texts/<code>.toml`.

```mermaid
flowchart LR
    CLI["__main__ setup"] --> RUN["setup.run<br/>choose_instance, run_steps"]
    RUN --> STEPS["steps.STEPS"]
    STEPS --> UI["ui.Asker"]
    STEPS --> ST["state.Progress<br/>setup.json"]
    STEPS --> DI["discover<br/>plists, configs, old Klepa"]
    STEPS --> PA["pairing<br/>getUpdates, /start code"]
    STEPS --> CO["compose<br/>config.toml"]
    STEPS --> EX["init_layout, bind_owner_chat,<br/>host.install / login, macos.install"]
    RUN -->|"--move-from"| MSTEPS["steps.MOVE_STEPS<br/>old-bot, old-members, prepare"]
    MSTEPS --> OLD["move.old<br/>the old Klepa, read only"]
    MSTEPS --> MF["move.movefile<br/>draft"]
```

### Moving from the old Klepa

Code: `klepa_core/move/`; docs/move.md; design `2026-12-17-klepa-stage6-move-design.md`. Two phases: `setup
--move-from` prepares a new install without taking the bot (above), and `klepa move` cuts over.

- `old.py` reads the old Klepa: its config, its jobs (with a fingerprint of what a job says, its run state aside),
  its allow list, each person's instructions, its notes, the bot's token wherever it keeps it, and whether it is still
  sending. The database is opened read-only; nothing of it is written.
- `mapping.py` turns a job into a reminder by fixed rules, or a skip with its reason, or `unmapped` for a hand. Its recipient is whom the old Klepa delivers it to (`delivery.to`), else the chat it was made in (`sessionKey`, or `owner.sessionKey`, #397): one person may have asked it for another (#405).
- `movefile.py` drafts, loads and checks `<data_dir>/move.json` (0600) and settles it against the jobs as they are
  at the cut-over. Its messages name jobs and items, never their text; a hand edit of the wrong shape is a listed
  problem, not a crash (#397). Whatever it passes, `apply` takes, since that runs with the old Klepa stopped: a test
  puts many wrong values into every place of a finished file and applies each one the check lets through (#449).
- `apply.py` makes the reminders, habits and facts once: a reminder carries `move:<job id>` as its run id, a habit is
  found by its person, kind, value and file, a fact already known is "the same"; `move_applied` records what was made.
- `cutover.py` runs the steps (login, preflight, stop_old, archive, apply, token, topics, botapi, start, report;
  the sign-in first, while the old Klepa still answers, #406)
  with a journal a rerun goes on from, and `--back`. The report (the reminders, habits and facts moved, what was
  not, and how many documents and notes this run read from the old workspace, #457) is an outbound row of the service bot, which Core's
  service outbox sends into the owner's System tab.

```mermaid
flowchart TB
    OLDK[("~/.openclaw<br/>read only")] --> OLD["move.old"]
    OLD --> MAP["move.mapping<br/>rules"]
    MAP --> MF["move.movefile<br/>move.json 0600"]
    HAND["a hand"] --> MF
    MF --> CUT["move.cutover<br/>journal, steps"]
    CUT -->|bootout, disable| OLDK
    CUT --> AP["move.apply"]
    AP --> DB[("core.db<br/>reminder, habit, fact,<br/>move_applied")]
    CUT --> OUT["outbound, bot=service"]
    OUT --> SYS["owner's System tab"]
```

## Watchdog

Code: `klepa_core/watchdog.py` (stdlib only), `klepa_core/beacon.py`, `klepa_core/macos.py`.

Core cannot report its own failures in three cases:
- it dies while starting, again and again;
- it hangs, with the process alive but doing nothing;
- its agent is not loaded.

The watchdog covers them (spec 9, acceptance 12 and 27).

**Its own agent.** `klepa.watchdog` runs every five minutes, and once at load. `service install` loads it next to
Core, and `service uninstall` removes it first.
- It is one stdlib-only file, run by path in isolated mode (`python -I .../watchdog.py`). A Core that cannot even
  import still has a watchdog.
- It never opens Core's database and never reads updates: Core polls them.
- It only sends, with the service bot's `sendMessage` (in one-bot mode, the family bot's, into the System tab).

**The brief.** Every 30 seconds a side loop in Core writes `watchdog_brief.json` (0600, atomically). It holds:
- the heartbeat;
- the owner's service chat;
- the path of the service bot's token file (never the token);
- the Bot API root;
- the four alert texts in the family's language;
- in one-bot mode, the System tab's thread (`thread`), or the mark to put before the text while there is no tab
  (`mark`). A send into the tab that Telegram refuses (a 4xx: the owner deleted the tab) is sent again into the chat
  with the mark; one with no answer is not, since it may have arrived, and the next round tries again. The
  token file and the root are then the family bot's, the root being the one in use now (the own
  server or the cloud).

Because it is a side loop, a stalled event loop stops the heartbeat too. The last brief stays valid while Core
cannot start.

**A round.** The watchdog reads the brief, its own `watchdog_state.json` and `launchctl print gui/<uid>/klepa.core`
(the pid and launchd's `runs` counter). Then:
- **No heartbeat for 10 minutes, and Core's process is alive:** Core hung. The watchdog first sends it SIGUSR1
  (`launchctl kill SIGUSR1`). Core's `faulthandler` then writes every thread's stack to `logs/core.err.log`, so what
  blocked the loop is on record (#491). Two seconds later the watchdog restarts Core once (`launchctl kickstart -k`)
  and says so.
- **Still no heartbeat 10 minutes after that, or no process at all:** "Klepa is not working". This repeats every six
  hours while it lasts. No more restarts happen until Core is back.
- **launchd's `runs` grew by three or more within 30 minutes:** "Klepa keeps restarting", at most once an hour.
  A run that ended in order does not count: Core notes each orderly end (a `service restart`, an upgrade, a stop
  it asked for itself) in `watchdog_planned.json`, and the watchdog notes its own restart of a hung Core there too.
  A crash, or a start that fails, leaves no note.
- **The heartbeat comes back after an outage alert:** "Klepa is working again", once.
- **The watchdog's own previous round was more than 450 seconds ago** (launchd spaces rounds 300 s apart): the Mac slept. The 10 minutes count from
  waking up, not from the old heartbeat, and an outage already reported is neither "back" nor restarted again.
- **A send that fails** is not recorded, so the next round tries again.
- **Without a brief, a bound chat or a readable token,** the round only logs to `logs/watchdog.err.log`.

```mermaid
sequenceDiagram
    participant C as Core (beacon loop)
    participant B as watchdog_brief.json
    participant L as launchd
    participant W as watchdog.py
    participant S as watchdog_state.json
    participant T as Telegram (service bot)
    loop every 30 s
        C->>B: heartbeat, chat, token file path, texts
    end
    loop every 5 min
        L->>W: run (StartInterval 300)
        W->>B: read
        W->>S: read the last round, alerts, restart
        W->>L: launchctl print klepa.core (pid, runs)
        alt no heartbeat for 10 min and Core's process alive, first time this outage
            W->>L: launchctl kill SIGUSR1 klepa.core (stacks to core.err.log)
            W->>L: launchctl kickstart -k klepa.core
            W->>T: sendMessage "hung, restarted"
        else still down 10 min later, or no process
            W->>T: sendMessage "not working" (again after 6 h)
        else runs +3 within 30 min
            W->>T: sendMessage "keeps restarting" (once an hour)
        else heartbeat back after an alert
            W->>T: sendMessage "working again"
        end
        W->>S: write (a failed send stays unrecorded)
    end
```

## Host interface

Code: `klepa_core/host/`.

OpenClaw reads the family bot, runs the model and sends its answers. Core decides everything around that: which messages become a turn, what the model is told, what it may do, and what may leave. Core runs its own OpenClaw gateway: `klepa host install` puts its runtime in place, and Core starts, checks and watches it. There is one way to run, called **channel mode** in the config (`[host] mode = "channel"`) and in this document's history: until #442 Core polled the bot itself and served OpenClaw a Telegram-shaped API with a fake token ("v2").

A member's message, from Telegram to the answer, in short (each step in full in the sections below):

```mermaid
sequenceDiagram
    participant P as member (Telegram)
    participant G as gateway (OpenClaw)
    participant A as adapter plugin
    participant S as MCP server (mcp.ts)
    participant C as Core
    participant M as model
    P->>G: message (through the own Bot API server)
    G->>A: message_received, before_dispatch
    A->>C: dispatch (signed)
    C->>C: journal, filter the sender, keep files
    alt Core's own: a command, a file, a stranger
        C-->>A: handled: no turn now
    else a member's text
        C-->>A: go on
        G->>A: before_prompt_build
        A->>C: prompt_built
        C-->>A: Core's instruction, the turn's tools, the failure text
        G->>A: before_agent_run
        A->>C: turn_start (prompt's SHA-256 and length)
        C-->>A: registered, or blocked with the hold text
        G->>M: Core's instruction + the conversation, masked (through the egress proxy)
        opt tool calls
            M-->>G: tool call
            G->>A: before_tool_call
            A-->>G: params + _klepa signature (run, call, params)
            G->>S: tools/call
            S->>C: POST /v1/tool over the socket (no key of its own)
            C-->>S: result, if the signature and the run's turn check out
            S-->>G: result
        end
        M-->>G: answer
        G->>A: reply_payload_sending, message_sending: approved, no live address
        A->>C: turn_reply
        G->>P: the answer, as a reply to the message
        A->>C: turn_sent
    end
```

**What the model is given** (`host/queue.py`, `host/served.py`). A person's text reaches the model as OpenClaw read it. What Core gives itself (a batch of files, a replay, a quick answer, a background unit) is built when it is issued: a text from the inbound journal, so no message text lands in `core.db`; to know which message a turn answers, Core keeps the SHA-256 and the length of each text in memory only.

- **Files** reach the model as text once they are read (spec 6.1 item 4). A batch of attachments is one message, from its first file's, with the person's caption and then, for each file, a mark naming it and its record id, and what Core read from it, ending with a mark of its own.
- **How much.** A transcript comes whole up to 8,000 characters, a document's beginning up to 3,000, and the whole message keeps to 12,000; the mark says how the model reads the rest with `get`. A file that could not be read, is not read, or waits for what the owner installs says so in its mark.
- **Marks cannot be forged.** The brackets that make a mark (`⟦…⟧`) and their look-alikes (`〚…〛`) are taken out of everything a file or a person wrote in what Core gives, and in what `search`, `get` and `send_original` return. A file's name in a mark is one line of at most 80 characters, whatever breaks a line in it, with its quotes replaced. The delimiters of OpenClaw's runtime-context block (below) are taken out of the same texts.
- **Drafts and known documents.** When the batch's images made or joined a draft of a document, a last mark names the draft and its pages (Delivery, below). A document the space had already is in the batch too, with this sending's caption and `kept since <date>` in its mark (#62).
- **The chat's order.** A text sent right after a file waits for it and joins its message, so a voice note asking for something and then "cancel" cannot reach the model the other way round ([Files](#files), "Words after a file"). A file whose kind waits for a program does not hold its chat.
- **Whose words.** Own words in a file's message (typed, or the person's own voice note) stay theirs for memory, a file's text never. The instruction tells the model that the person's words say what to do and the forwards what it is about. When the person says a thing was sent or kept and the records do not show it, the model checks, says what the records show and asks for what is missing; it never remembers such a claim (#197). A change of a fact (a new address against an old document) is still a conflict to ask about.

**Replies** (`host/replies.py`; the owner, 2026-12-02; spec 4.5). When Core gives a message that replies to another (files, a replay, a quick answer, a text whose quote has a file), it comes with the chain above it. The chain comes first, oldest link first, between Core's marks, which say it is context for the message and never the request. The person's own text follows. Telegram gives one level; Core walks the rest through its own records, each link naming the one it replies to. Each link is looked up in this order:

```mermaid
flowchart LR
    R[reply_to message id] --> K{Klepa's message<br/>in the outbox?}
    K -- yes --> KL["Klepa: its last text<br/>(after Core's edits)"]
    K -- no --> F{a sending of the person's files<br/>in arrival?}
    F -- yes --> FL["photo · record ev…<br/>and that sending's caption"]
    F -- no --> T{the person's text<br/>in host_message?}
    T -- yes --> TL[its text from the journal]
    T -- no --> C["first link only:<br/>Telegram's own copy"]
    KL & FL & TL --> N[the link's own reply target: the next link]
```

- **The model's own answers** went out through OpenClaw, so Core has no record of them: one shows only as the first link, in Telegram's own copy.
- **Limits:**
  - at most five links;
  - each text at most 300 characters, cleaned so it cannot forge a mark;
  - a cycle or an unknown message ends the chain.
- **What else a link carries:**
  - a quote the person chose follows the first link;
  - a reply to another chat's message reads "a message from another chat".
- **Forgetting:** the gateway's weekly forget of a session (#93) does not cut the chain. The person pointed at it, and everything stays findable through Core (the owner, 2026-12-03). A record that is gone ends the chain, as any unknown message does.
- **Disclosure:** records named in the chain go into the disclosure log as served.

**The adapter link** (`host/adapter.py`, `host/turns.py`). The adapter plugin talks to Core over a Unix socket, 0600 in a 0700 directory:
- every message is HMAC-SHA256 signed over its exact bytes with `keys/adapter.key` and carries `(boot_id, seq)`. Core's answers are signed too. A message without the right signature changes nothing;
- `heartbeat`, every 5 seconds, carries the policy the host runs with, the plugin's hash, its registrations, the model and the runtime. While no Core listens on the socket, the plugin tries each second for some two minutes (120 tries), then every 5 seconds again, so a Core that restarts goes through its gate some 2 seconds sooner (#1248). Three more beats come a second apart once Core is back, for one that comes before Core's own look at the gateway does not count. A Core that is there and slow, or refuses, is not asked more often;
- `dispatch` comes from `before_dispatch`: every message OpenClaw read, before anything else happens to it. Core answers whether it is handled or goes on to a turn. `press` brings a button pressed, and `spooled` a message Core missed;
- `prompt_built` comes from `before_prompt_build`. Core answers with its instruction, the tools the turn may use (none for the probes) and the text a person reads when the model fails;
- `turn_start` comes from `before_agent_run`. A turn is registered only when it answers an open message of that person's chat, and only after `before_prompt_build` ran for that run, so the prompt carries Core's instruction. Which message it answers is told under [A person's message](#a-persons-message). A registered turn reaches the model; in HOLD and STOPPED it is blocked with the hold text, and while the usage limit is used up with none (Core tells the person itself, #1164). A message is taken only by a live turn of the same boot: after a crash, the new process's run of the turn takes it (scenario 32);
- `turn_reply` reports how a turn that reached the model replied: with the model's answer, or with OpenClaw's report of the model's error; `turn_end` how the run ended, `turn_sent` whether Telegram took its reply, and `send_cancelled` a text the plugin kept from leaving. `start_missed` names the message of a run the plugin refused because Core did not answer at its start (#1262);
- `GET /v1/tools` and `POST /v1/tool` serve the MCP server of the adapter's package, which has no key: a call's authority is the signature inside it (see [Core's tools](#cores-tools)).

**The adapter plugin** (`host/openclaw/adapter/index.ts`: TypeScript that OpenClaw and Node run without a build step):
- it registers `message_received`, `before_dispatch`, `before_prompt_build`, `before_agent_run`, `llm_input`, `before_model_request`, `model_call_ended`, `before_tool_call`, `reply_payload_sending`, `message_sending`, `message_sent`, `agent_end`, `before_message_write` and `tool_result_persist`, a handler for the presses of Core's buttons, and a background service that sends the heartbeat;
- without Core it claims nothing in `before_dispatch`, and `before_agent_run`, a gate that OpenClaw fails closed, blocks the turn; `before_agent_run` reports the SHA-256 of the run's prompt and its length in UTF-16 units to Core, never its text;
- `before_prompt_build` gives the gateway Core's instruction as the whole system prompt (`systemPrompt`), so none of OpenClaw's own prompt reaches the model: not its runtime line with the Mac's computer name, not the workspace and documentation paths with the account name (the canary test of stage 2b-2). The one line of it the model needs went with it: the gateway adds runtime context, notes on the session so far and the date and zone: until OpenClaw 2026.9 a block inside a person's message (`<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>` … `<<<END_OPENCLAW_INTERNAL_CONTEXT>>>`), since 2026.10 a message of its own next to it (`OpenClaw runtime context:` … `End OpenClaw runtime context.`; after it until 2026.12, before it since). Since 2026.12.20 that message also carries OpenClaw's own instructions for the turn (`## Turn Environment`: reply `NO_REPLY` when there is nothing to say, attach with `MEDIA:`, its tags), which were part of the system prompt Core replaces; `before_model_request` cuts that paragraph out of every request, and the smoke test looks for its words. Core's instruction says what both are, that the person's message next to it is the request, and never to mention it (found in the live run), and no served text may hold any of these delimiters; it also narrows the turn's tools to Core's. Since OpenClaw 2026.12 (#485) the gateway keeps the prompt stable for its cache: the model sees all of its agent's tools every turn, and a call outside the turn's list is refused, by OpenClaw and by the adapter's `before_tool_call`; and until 2026.12.16 a changed instruction kept its first version as the system prompt, its changed sections coming as a message that starts `System prompt update.`, which Core's instruction still names and no served text may hold. Since 2026.12.20 the changed instruction simply replaces the old one from the next turn: after each reminder, notice or sent file, for these stand in the instruction ([What Klepa itself sent](#what-klepa-itself-sent-and-the-files-sent-just-now)). Measured with the family's model (2026-12-27): the model knows the new words at once, and while the conversation runs the provider still counts all of it as cached, for OpenClaw goes on from the last response; after a pause of minutes the conversation may be read anew once. 2026.12.21 goes back to messages. OpenClaw puts a short `## Workspace permissions` paragraph after it;
- `before_tool_call` signs every call of Core's tools, overwriting a `_klepa` field the model wrote, and blocks every other tool and every call without a run id (Core then checks that the run's turn is registered and live);
- `message_sending` cancels OpenClaw's own notices after a gateway restart: since OpenClaw 2026.12 "The Gateway restarted, but this run could not resume…", "The Gateway restarted and I couldn't continue your last request…" (2026.12.19), "I couldn't deliver my reply…" and "Follow-up completed, but OpenClaw could not deliver it…". It matches how they start, which a live test checks against the pinned OpenClaw. Core says what the person reads. A notice Core took for the answer would mark the person's message answered, and Core would then refuse the recovered turn that really answers it. That was found running the live suite on four workers (2026-12-05).
- `reply_payload_sending` sends a reply as text: media are dropped, so a `MEDIA:` line cannot make OpenClaw lose the whole reply; OpenClaw's English report of a model error, which it sends whatever `errorPolicy` says, becomes Core's text in the installation's language; and a blocked turn's text loses OpenClaw's "Your message could not be sent" wrapper. For a turn that reached the model it reports to Core how the turn replied, with the failure's kind from OpenClaw's fixed copy: `auth` (log in again), `billing` (the account's credit), `context` (the conversation is too long for the model), `storage` (the gateway cannot save it), `model` (not found), `rate_limit`, `timeout`, `provider`, else `other`;
- `mcp.ts` is the package's MCP server, which OpenClaw runs with the engine's own Node: it lists Core's tools and passes each call to Core over the socket, holding no key;
- it reaches Core over a raw Unix socket. OpenClaw routes every `node:http` and `fetch` request of its process through the egress proxy, even one that names a socket path; raw sockets are outside that routing;
- one boot is one gateway process. OpenClaw registers the plugin more than once in a process: a "full" registration runs `before_dispatch` and the service, a "discovery" one runs the turn hooks. So the boot id and the sequence live on the process;
- the heartbeat reports the plugin's own SHA-256, the values of the reference keys as the running gateway holds them, the model, the runtime and OpenClaw's version; a release other than the one the adapter was proven with fails the check. The plugin never logs what people wrote.

**Core's own gateway** (`host/runtime.py`, `host/reference.py`, `host/gateway.py`, `host/install.py`, D30):
- **Runtime.** A pinned Node from nodejs.org, checked against the SHA-256 in the code before it is unpacked, and OpenClaw 2026.12.20 (its stable line in December 2026, #485; Node 24.24.0, the line's December security release) from npm with the lockfile that ships with Core; npm runs no install scripts. Both live in Klepa's program folder (`host.runtime_dir`), each version and each lockfile in a folder of its own, so a new one never rebuilds what a running gateway uses; Node is for Macs with Apple silicon. The `klepa-openclaw` wrapper there runs OpenClaw as the engine does, from an empty environment and with the gateway's own HOME.
- **Reference configuration.** Core writes the gateway's `openclaw.json` from a table of exact values (spec 7.1): loopback only, no live reload, no terminal, no Control UI, no silent device pairing, no mDNS; only Telegram, the model's provider, the adapter and, with [web search](#web-search) on, Brave's plugin, and no memory plugin but memory-core on the members' agents (#494; "Each member's own memory"); Core's tools only (and `web_search` for whom it is on), by exact name, through the adapter's MCP server and never through `/tools/invoke`, each shown to the model by its name (OpenClaw's Tool Search and Code Mode off: they would put `tool_search`, `tool_describe` and `dispatch_action`, or a JavaScript surface, in front of them); none of OpenClaw's own persona files or first-run ritual in the prompt (Core also deletes a `BOOTSTRAP.md` an earlier OpenClaw left in the workspace; the turn instructions OpenClaw 2026.12.20 sends beside the prompt are cut out, see `before_model_request`), no internal hooks, no ACP; no commands, no scheduled jobs, no statistics, no updates (and since OpenClaw 2026.12 none of its `gateway`, `message` and `presence` tools: the first would update, restart and clean up OpenClaw behind Core's back, the second send and act in chats past Core, the third reports paired devices Klepa has none of; how to adopt them is #494); every HTTP request through the egress proxy; one model on the built-in runtime; a time zone of the family's offset that names no place (`+01:00`, shown as GMT+1), because OpenClaw sends the zone's name with every turn and `Area/City` says where the family lives; when the offset changes at the start or end of summer time, Core stops cleanly and launchd starts it again (exit code 75), so the gateway gets the new one. OpenClaw's transcript cold storage is off (`session.maintenance.coldStorage.enabled`, #517): the worker of 2026.12.16 built its own environment without `OPENCLAW_SUPERVISOR_MODE`, so under Core's ownership every pass failed. 2026.12.20 mended the worker, but the archive beside it still drops the mode; the setting stays off, and transcripts in the agents' stores (#534). OpenClaw cannot write the file (`OPENCLAW_CONFIG_READONLY`), and a heartbeat that reports another value stops the gateway.
- **Upgrade.** A new pinned OpenClaw goes into a folder of its own beside the old one, but the gateway's state is shared, and OpenClaw migrates some of it only through its Doctor, and only while no gateway owns it; a gateway on a state it has not migrated never becomes ready (found when 2026.9.4 gave way to 2026.10.33: the agent database's schema 19 needed 27). Since 2026.12 the background learning is a plugin of its own and heartbeat turns are an automation job, so Core's table dropped `agents.defaults.heartbeat` and `skills.workshop` (#485); Doctor refuses while a live process still holds the gateway's owner lease. `host/state.version` names the OpenClaw the state was last made ready for. `host install` gives a new state the current version; for an older one it needs Core stopped, unloads the gateway, runs `openclaw doctor --fix --non-interactive` in the engine's environment, keeps what Doctor said in `host/logs/doctor-<version>.log`, and writes the marker only when Doctor succeeded. Doctor keeps backups beside the state; an older OpenClaw refuses what it wrote, so there is no way back without them. Core starts no gateway on a state that is neither new nor marked for the pinned version: the owner gets the commands instead of a gateway that never answers.

```mermaid
flowchart TD
    A[service uninstall: Core stops] --> B[host install]
    B --> C[Node and OpenClaw of the pinned versions,<br>each in a folder of its own]
    C --> D[config written and validated,<br>ownership claimed if not Core's]
    D --> E{state.version}
    E -- "no state yet" --> M[marker: pinned version]
    E -- "pinned version" --> K[nothing to migrate]
    E -- "older or none" --> F{Core running?}
    F -- yes --> X[refused: stop Core first]
    F -- no --> G[launchctl bootout klepa.gateway]
    G --> H["openclaw doctor --fix --non-interactive<br>output to logs/doctor-version.log"]
    H -- "exit 0" --> M
    H -- "failed" --> Y[refused: marker unchanged, log named]
    M --> S[service install: Core starts]
    K --> S
    S --> T{state ready?}
    T -- yes --> U[gateway loaded, start gate]
    T -- no --> Z[STOPPED, alert names the commands]
```
- **The gateway's folder** is `host/` in the data folder: config, state, workspace, logs and the gateway's own HOME, so OpenClaw finds nothing of the owner's by its default paths. It holds the model's token and the host's sessions, so Core keeps it out of Time Machine every time it starts the gateway, and no snapshot includes it. The console goes to launchd's files at the error level only; the gateway's own log rotates at 20 MB.
- **launchd.** The agent `klepa.gateway` runs under external supervision and never respawns itself; launchd brings it back after a crash but not after a clean exit. Its plist lives in the gateway's folder, not in `~/Library/LaunchAgents`, so only Core starts it. Stopping is always `launchctl bootout`.
- **Start.** Core writes the gateway's files and keeps a digest of what it loaded: config, adapter, plist and Core's tools. The tools are in it since 2026-12-11 (#212): the gateway asks the adapter's MCP server for them once, at its own start, and validates every call against that list, so an upgrade that changed a tool's fields but no gateway file had left the old gateway refusing calls by the old fields. A gateway whose files and Core's tools still match the digest keeps running across a restart of Core; files that changed since, whoever wrote them, are validated by OpenClaw and loaded. The gateway is ready when `/startupz` says started, its log since this start shows no refusal of the adapter's hooks, and a model token is stored. Since OpenClaw 2026.10 nothing may read its state while a gateway owns it, so Core looks for the token before it loads the gateway, and while one runs "cannot tell" is not "missing".
- **Watch.** A gateway that exits by itself, or is unloaded behind Core's back, is started again with an alert; the third time in ten minutes Core stops it instead. A gateway that crashes is brought back by launchd before Core sees it gone, so Core counts those by the new `boot_id` ("Crash after crash", below). A new gateway process, after a crash too, passes the start gate before it gets messages. An answer from launchd that Core cannot read changes nothing. After a failed check Core stops the gateway, and it stays down until Resume or until Core itself starts again.
- **Model access.** `klepa host login` reads the model's setup-token (from `claude setup-token`) without echo, the whole paste even when the display broke it into lines or framed it, or from a pipe, and gives it to OpenClaw on stdin, for the `main` agent; the gateway keeps it in its own state. Members' agents (#494) read `main`'s, and with more than one agent OpenClaw stores a token only for a named one (#539). OpenClaw stores the token and then fails to write its config, which stays Core's. Since 2026.10 OpenClaw stores a token only while no gateway runs, so `host login` stops Core's gateway, stores the token, and leaves a mark (`host/login.pending`). Login holds a lock on the mark the whole time, and Core starts no gateway while it is held (OpenClaw lets one command at a time have its state); once login is done, Core starts the gateway again and gates it, with no alert for what the owner did himself, also when the login came in the middle of a start gate. A state that another OpenClaw owns, not Core's gateway, is named and left alone. A gateway that was not running reads the token when Core starts it. Whether the token works only a model call shows: the start gate makes one.
- **ChatGPT instead of Claude.** With `host.model = "openai/<id>"` the gateway uses OpenClaw's `openai` provider on its
  own runtime, signed in to a ChatGPT account (OpenClaw's Codex login) as the profile `openai:klepa`. `host login`
  then runs OpenClaw's `models auth login --agent main --provider openai --device-code` in the gateway's state, with the person's
  terminal attached: OpenClaw shows a link and a code, the person signs in in any browser, and OpenClaw keeps the
  tokens and refreshes them itself, through the egress proxy (`auth.openai.com:443`); the model is called at
  `chatgpt.com:443`. Core never sees the tokens. The same lock and mark as for a setup-token apply. A refresh that
  fails surfaces as the `auth` turn error and the `host_model_auth` alert, whose text names both ways back. Each
  sign-in starts a new refresh token; OpenAI may retire an older one of the same account, so two programs signed in
  to one account could sign each other out. On the stage 6 rehearsal two OpenClaw installs on one account kept
  working side by side for days (#406), so a move signs in before it stops the old Klepa; right before the
  stop its preflight checks that the sign-in is still stored and the model set, and then asks the account itself
  (`models list --refresh`, counted only with the provider's outcome `ready`, since OpenClaw prints its stored list
  when a refresh fails short of a refused sign-in; a ChatGPT account, which OpenClaw's CLI cannot ask, as only its
  codex harness can, passes unasked when its refresh says `unavailable` and `models status` shows the sign-in stored
  with no failed refresh recorded, and the start's model probe asks it, #482): a refresh token OpenAI retired since is signed in again there,
  while the old Klepa still answers, and a model the account no longer offers is chosen again (#436). OpenClaw sends the sign-in through the egress proxy too. When Core is
  stopped, as on a first install, which signs in before Core ever starts, nothing listens on `host.proxy_port`, so
  `host login` runs its own proxy there, with the same allow list, for as long as the sign-in lasts. A running
  Core's proxy serves the sign-in itself.

```mermaid
sequenceDiagram
    participant P as Person at the Mac
    participant C as klepa host login
    participant O as OpenClaw (gateway's state)
    participant A as auth.openai.com
    participant G as Gateway
    participant X as Egress proxy
    C->>O: stop Core's gateway if it owns the state (login lock, mark)
    C->>X: Core stopped: serve host.proxy_port for the sign-in
    C->>O: models auth login --agent main --provider openai --device-code
    O->>X: device code request (auth.openai.com:443)
    X->>A: tunnel
    O-->>P: link and code (terminal)
    P->>A: sign in, enter the code (any browser)
    O->>A: poll through X, receive tokens
    O->>O: store as openai:klepa
    C->>X: close the sign-in's proxy
    C-->>P: signed in
    Note over G,X: later, while Klepa runs
    G->>X: refresh (auth.openai.com:443), model calls (chatgpt.com:443)
```

`host login` while Core's gateway runs (OpenClaw 2026.10 stores a token only while no gateway owns its state):

```mermaid
sequenceDiagram
    participant O as owner (host login)
    participant K as host/login.pending (flock)
    participant L as launchd
    participant OC as OpenClaw CLI
    participant C as Core (supervisor)
    O->>K: take the lock
    O->>OC: models auth paste-token --agent main (token on stdin)
    OC-->>O: refused: exclusive offline state ownership
    O->>L: bootout klepa.gateway
    alt launchd had no such agent
        O-->>O: another OpenClaw owns the state: named, nothing stopped, no mark
    else Core's gateway stopped
        O->>K: mark "stopped"
        C->>K: gateway gone (checked every 2 s), lock held: "busy"
        C->>C: STARTING "login", no alert, starts nothing
        loop until OpenClaw's state is free (60 s in all)
            O->>OC: paste-token again
        end
        O->>OC: models auth list (until it can tell)
        OC-->>O: profile listed
        O->>K: release the lock
        C->>K: asked every 2 s: mark says "stopped" (read once, honoured within 120 s of the end of login)
        C->>L: bootstrap, then the start gate (probe up to 150 s)
    end
```

The dead gateway's last heartbeat counts for nothing from then on, and while login goes on no start's time runs, so a sign-in that takes minutes brings no alert. The mark counts from the end of login, however long its retries took. One older than 120 seconds explains nothing: Core then stops the gateway with an alert, as for any failed gate.


**Supervision** (`host/supervisor.py`, D26):

```mermaid
stateDiagram-v2
    [*] --> STARTING: Core starts (loads its gateway, or keeps a current one)
    [*] --> HOLD: Core starts paused (the owner's Pause is kept)
    STARTING --> RUNNING: start gate passed
    STARTING --> STOPPED: gate or start failed, alert
    STARTING --> STARTING: host login stopped the gateway ("login"), quietly
    STARTING --> HOLD: owner's Pause
    RUNNING --> STARTING: new boot_id or new process ("new_boot", "new_process")
    RUNNING --> STARTING: gateway exited, alert ("exited")
    RUNNING --> STARTING: host login stopped it ("login"), quietly
    RUNNING --> HOLD: 3 min without a heartbeat ("silent"), alert
    RUNNING --> HOLD: owner's Pause
    RUNNING --> STOPPED: heartbeat no longer matches, or 3 exits or crashes in 10 min
    STARTING --> STOPPED: 3 exits or crashes in 10 min, or 3 in a row before the gate passed
    HOLD --> RUNNING: heartbeat of the gated boot again
    HOLD --> STARTING: heartbeat of another boot
    HOLD --> STARTING: gateway exited, or host login (not while paused)
    HOLD --> STARTING: owner's Resume
    HOLD --> STOPPED: heartbeat no longer matches, or 3 exits or crashes in 10 min
    STOPPED --> STARTING: owner's Resume, or a boot other than the failed one
```

Why a gate or a start fails (the reason the owner's alert names): `no_heartbeat` or `heartbeat:<key>` (no full heartbeat within 60 s from when the gateway has started, or one whose policy differs from Core's); `startupz`, the adapter's hooks refused in the log, or no model token stored; `probe` (the hook probe did not come back); `probe_refused` (the call of the last one failed: OpenClaw refused it); `model_auth`; `model_silent`; `start: <why>` (Core would not or could not load the gateway: OpenClaw not installed, its state not migrated, no model token, launchd refused the bootstrap five times).

The start gate, in order; anything that changes the state or the boot ends it, and the loop decides again:

```mermaid
sequenceDiagram
    participant C as Core (supervisor)
    participant L as launchd
    participant G as gateway + adapter
    participant M as model provider
    C->>C: OpenClaw installed? state ready for it? files written, validated if they changed
    alt a gateway already runs exactly these files and Core's tools
        C->>C: kept running
    else
        C->>L: bootout (if loaded), then: model token stored?
        C->>L: bootstrap klepa.gateway (up to 5 tries)
        L->>G: start
    end
    loop while it is still coming up, 300 s in all
        C->>G: /startupz: started?
    end
    G-->>C: full heartbeat (policy, plugin hash, hooks), within 60 s from "started"
    C->>G: /startupz (within the same 300 s), no hook refusal in the log since start, model token stored
    C->>G: probe 1 (agent RPC, a session of its own)
    G-->>C: before_prompt_build, before_agent_run
    C-->>G: blocked on purpose: the proof (within 60 s, 150 s after an exit, a new boot or process, or login)
    C->>G: probe 2 (agent RPC), to the model
    G->>M: one real call through the egress proxy
    M-->>G: answer or error
    G-->>C: the RPC's answer (ok, or the error's status), within 150 s
    alt ok
        C->>C: RUNNING: the token file, channels.start
    else the account's usage limit is used up
        C->>C: RUNNING, and people's turns wait until it is back (#1164)
    else auth
        C->>C: STOPPED, owner told to log in again
    else silent after one more try (30 s later)
        C->>C: STOPPED
    else other error after one more try
        C->>C: RUNNING, one alert: people get Core's apology until the provider answers
    end
```
- **STARTING.** The gateway runs but gets no messages and sends nothing until it passes the start gate: a full heartbeat within 60 seconds (the spec's 30 cut healthy gateways off on a busy Mac, #554), the gateway ready, and two probes. A gateway that is still coming up is waited for (#840, below). The probes are runs Core starts itself, each on a session of its own. For the first, the adapter must report `before_prompt_build` and `before_agent_run`, and Core's block must end the turn there, without the model. Hooks without `allowConversationAccess` never report, so such a host never gets messages. The second probe goes to the model, through the egress proxy. A token the model refuses stops the gateway at once, and the owner is told to log in again and press Resume, before a person's question meets it. OpenClaw itself retries a busy provider for about 80 seconds within a turn, so the probe waits up to 150 seconds, and a model that erred otherwise or stayed silent is asked once more after 30 seconds. If it still errs, the host runs anyway and the owner gets one alert: people get Core's apology for each message until the provider answers again, without waiting for anyone. If it stays silent, the gateway stops, because a person would meet silence.
- **RUNNING.** The host gets messages. A new `boot_id`, or a new gateway process that Core sees in launchd before its first heartbeat, means the gateway restarted; it passes the gate again, without alerts. The first probe of a gateway that replaces another waits up to 150 seconds; a first start waits 60.
- **The usage limit is used up (#1164).** No state, and no failure: the provider's word for it proves that the way to the model works, so the start gate passes at once. See [below](#the-accounts-usage-limit-is-used-up).
- **HOLD.** Three minutes without a heartbeat, or the owner's Pause. No turn starts and turns are blocked. While the owner has paused Klepa, the channel stays open: Core keeps receiving messages and files, and people get a fixed reply, once for what waits in a chat (a message that waits through a second hold is not told again), again only when a new message comes, and at most once per ten minutes per chat (#418). While the adapter is silent the channel is closed: new messages wait at Telegram, and the fixed reply goes only for what Core already had. A turn already running refuses every tool call ("Klepa is paused"), so nothing it asked for goes out.
- **STOPPED.** A failed check: the start gate, or a heartbeat that stops matching. The channel is closed, and messages wait at Telegram, for up to a day.

**A slow start** (#840). On a busy Mac a gateway may need minutes to come up, and stopping it makes it only slower.
- **What is waited for.** The process of this start runs, and its `/startupz` does not say "started" yet. The 60
  seconds for the first heartbeat count from "started". A heartbeat that comes before "started" does not end the wait
  either. Everything together has 300 seconds from the start; then the check fails, as `no_heartbeat` or `startupz`.
- **What ends the waiting.** Another process, or none: the gateway crashed or exited. The 60 seconds count from then.
- **What the owner reads.** After two minutes one plain line that the start takes long (`host_slow`), without a code.
- **Whose word counts.** Core judges a gateway it started only by what it hears after that start. A heartbeat that
  comes while Core is stopping a gateway is the last word of the one that failed, and starts nothing.

**Crash after crash** (#844, #762). launchd starts a crashed gateway again within seconds, so Core never saw one gone:
it met a new `boot_id`, began the gate anew, and could do so for ever without a word.
- **What counts.** A new `boot_id` in place of one that Core did not stop itself. It counts while Klepa is paused too.
- **What the owner reads.** Nothing about one crash that heals. After the second within an hour one line that Klepa keeps
  shutting down (`host_crashing`), once per trouble and at most every six hours; no separate alert per crash.
- **When Core stops it.** The third crash in ten minutes, or the third in a row before the gate passed, stops the gateway
  (`exited_repeatedly`). On a busy Mac the start's time is over before that. A start that ends so after a crash, or
  that fails in any way while the owner knows of the crashes, is the same trouble: the same reason, the same one text,
  and the event `host_start_failed` keeps what the check said. Told by itself is only what names its own cure: a
  token the model refuses, a start that could not be made (a full disk, say), a gateway that is not the right one. Repair then takes over. An hour without a crash ends the row. While Klepa is paused nothing is
  repaired, so the owner reads at once, and only, what to press (`host_crashes_go_on`).
- **How it ends.** After an hour without a crash the owner reads that it is over (`host_crashes_over`), if they had read
  of the trouble; else nothing is said. When repair gives up they read that Klepa cannot mend it, and what to try
  (`host_crashes_go_on`), with a Resume button under that message. With one bot the press arrives too: while the channel
  is closed Core looks for the owner's presses itself (`host/peek.py`). The text promises no more than is so: what
  people write waits at Telegram for a day, through a restart of the Mac too, and is gone after that.
- **The people who wrote.** Whoever's turn was cut, a text's or a file's, gets the fixed "on hold" reply while the
  gateway is STOPPED, once. One whose answer nobody can bring any more is told it is lost after twenty minutes of
  running in all, though each new gateway begins the ten minutes anew (the ledger, below).

```mermaid
flowchart TD
    B[a heartbeat with a new boot_id] --> Q{did Core stop the last one itself?}
    Q -->|yes| G[the start gate, as ever]
    Q -->|no: it crashed| N{how many?}
    N -->|the first within an hour| G
    N -->|the second| W[host_crashing, once] --> G
    G -->|the start fails after a crash| S
    N -->|3 in 10 min, or 3 in a row<br/>before the gate passed| S[STOPPED; people whose turn<br/>was cut get the hold reply]
    S --> R{repair, 3 attempts in 6 h}
    R -->|works| H{an hour without a crash?}
    H -->|yes| O["host_crashes_over,<br/>if the owner had read of it"]
    H -->|no| N
    R -->|spent, or paused| X["host_crashes_go_on,<br/>with a Resume button"]
```

**Repair, step 1** (spec 9.4, acceptance 24). Core restarts its own gateway in two cases:
- the gateway has been STOPPED for two minutes, for any reason but a token the model refuses or a missing token:
  those need the owner's `host login`;
- the gateway has been in HOLD for five minutes because its adapter fell silent, which is how a vanished plugin
  shows.

How it works:
- **The restart.** Core stops the gateway and starts it again. The start writes Core's files for the gateway again,
  the plugin among them. The gateway then passes the whole start gate (reason `repair`), with the longer probe
  budget of a gateway that replaces a dead one.
- **Limits.** At most three attempts within six hours. After that Core sends the owner `repair_gave_up` with the
  reason and the count, and stops trying until he presses Resume. Resume gives repair its attempts back. The
  mechanic of stage 7 (step 2) will sit between these two steps.
- **When it works,** the owner gets `repair_done` with the reason the gateway had failed. After crashes that word would
  come too soon: `host_crashes_over` comes instead, after an hour of staying up.
- **Each failure's delay counts from when that failure began.**
- **After a give-up,** a gateway that works again on its own re-arms repair. If the attempts of the last six hours
  are still spent, the owner hears `repair_gave_up` again instead of nothing.
- **Not repaired:**
  - a paused gateway: a Pause pressed while a repair stops the gateway wins, and the gateway stays down;
  - a gateway while `host login` holds OpenClaw's state. The repair waits for it and spends no attempt.

```mermaid
stateDiagram-v2
    [*] --> STARTING
    STARTING --> RUNNING: start gate passed
    STARTING --> STOPPED: gate failed
    RUNNING --> HOLD: adapter silent 3 min, or Pause
    HOLD --> RUNNING: same boot beats again
    RUNNING --> STOPPED: heartbeat stops matching
    RUNNING --> STARTING: gateway exited, or a new process
    STOPPED --> STARTING: repair after 2 min (not model_auth), at most 3 in 6 h
    HOLD --> STARTING: repair after 5 min of silence
    STOPPED --> Owner: attempts spent, repair_gave_up
    HOLD --> Owner: attempts spent, repair_gave_up
    Owner --> STARTING: Resume
```

The service bot's line names the state. Resume passes the start gate again.

#### The account's usage limit is used up

A plan's limit comes back by itself, so it stops nothing and asks nobody to press anything (`host/limits.py`, #1164).
Core reads it from the provider's own words, mostly with the minutes that are left ("usage limit ... Try again in ~74
min."): in the start gate's model probe, and in the end of any run, a person's or a background job's
(`limit_seconds` of the plugin's `turn_refused`, `turn_reply` and `turn_end`). The provider's own code decides
(`usage_limit_reached`), for OpenClaw words any 429 of ChatGPT's as a used-up limit, a busy one too. Without that code
only a wait of five minutes or more counts. An unpaid account is no such limit: it does not come back by itself.

```mermaid
sequenceDiagram
    participant P as member
    participant O as owner
    participant C as Core
    participant M as model provider
    C->>M: the start gate's probe, or somebody's turn
    M-->>C: usage limit used up, ~74 min left
    C->>O: once: until when, and that there is nothing to do
    P->>C: a message or a file
    C->>C: kept: its turn is blocked, its row stays open
    C->>P: once: until when, and that the answer comes then
    loop when it ends, every 15 minutes before, every 5 after
        C->>M: the model probe again
    end
    M-->>C: an answer
    C->>C: the time is given back, as after Resume
    C->>P: the answers, without writing again
```

- **Meanwhile** the gateway is `RUNNING` and its channel open; Core's own reminders go, in the template's words. The
  replay, the file turns, the ledger of lost messages and the silence alert stand still (`Supervisor.answers`), so
  nobody is told that a message was lost. No background work begins either (`Reader.limited`).
- **Who is told.** Each person who waits, once, by Core itself; again only when the end moves by more than a quarter of
  an hour, also after a restart of Core (`limited_until` and `limited_told` in `host_setting`). The turn that meets the limit first leaves no words of failure: its message is opened again. One that has met
  it in Core's second run too is told as failed, as ever.
- **Longer than a day.** What waited for more than a day is not answered any more (`host/skipped.py`), so whoever writes
  that early is asked to write again after the end.
- **When it is over.** When the model answers a look, or refuses the sign-in or the model itself, which is the owner's
  to mend. A look that ends without a word of the limit ends nothing: what waits would be run in vain, and its second
  try is the last. An hour after the told end it does, and then people's turns tell what else is wrong.
- **A new Core** asks in its start gate whether the limit is still used up. Since when is kept (`limited_since` in
  `host_setting`), so the time is given back however often Core started meanwhile.

### How OpenClaw reads the family bot

OpenClaw polls the family bot itself, through the own Bot API server, and the Klepa plugin hands everything to Core. This
needs the family bot on that server (`telegram.bot_api = "local"`); the one-bot service works in it, as the System topic
comes through the plugin.

- **Who polls.** Core never polls the family bot while OpenClaw may, since two pollers on one token conflict. The one
  exceptions are a restore's hold, when no gateway runs, and the System tab's peek in one-bot mode (#322, below), which
  runs only while the channel is closed for sure, and never confirms an update.
- **The token file.** OpenClaw reads the family bot's real token from `keys/channel-bot.token`. With the file missing,
  its Telegram channel stays stopped while the gateway runs. Only Core writes the file.
- **The background reader.** Core starts each of its units as a job of the `agent` RPC (1b-4, below).
- **Core's calls to the gateway (#749).** Core speaks OpenClaw's WebSocket protocol itself
  (`host/gatewaycall.py`; OpenClaw documents it for other clients, `docs/gateway/protocol`, version 4). Until
  2026-12-22 each call started Node and loaded OpenClaw's client: 1.4 s of CPU, twice a minute for the channel's status
  alone.
  - *One call, one connection* to the loopback port: the challenge, `connect` with the token and the least scope the
    method needs, the request, its answer. A method outside `SCOPES` is not Core's to call.
  - *Never twice.* Once the request may have left, the call is not made again; a lost answer is a failure, and the
    replay, which has the run's key, decides. The exception is the starting gateway's own word that it did not take it.
  - *At once.* A gateway that is not there, a wrong token and another protocol fail without a second try, for the
    supervisor's loop and Core's stop wait for these calls. Each call has one limit for all its steps: 10 s for the
    channel, 30 s for a launch and for a session. A forget is a list and a call for each session, a prune or the jobs'
    cleaning at least one, so a batch may take longer: a stop in the middle of one waits for it, until launchd ends Core
    after 20 s, and what was left is tried again. A probe's session is deleted when the probe ends, with every one an earlier gate left: a gate that ends early leaves its run to the gateway, which may keep the session after the delete.
    A delete right after a turn's end finds the gateway still putting the run away (`UNAVAILABLE`, #803). A background
    job's and a probe's is asked again after 0.5, 1, 2 and 4 s, and not once 10 s have passed. A reminder's job is asked
    again by the reminders' own loop, after 2 s first: a pause in the delete would hold the other reminders. A person's
    session is never asked again at once, for a delete ends its running turn, and one may have begun meanwhile.
    The start gate ends its probes itself when their time is over; their calls have 5 s more, so silent hooks are
    not taken for a refusal.
  - *Nothing private outside it.* The words never stand on a command line, which `ps` shows to every local user (#310,
    #337); the token is read for each call and goes to the loopback port alone; an error is logged by its kind and code.
  - *The same frames as OpenClaw's own client.* `tests/test_gatewaycall_frames.py` runs that client against a fake
    gateway and compares, so an OpenClaw bump shows what changed there.
  - A probe that never reached the gateway is the event `probe_not_sent`: with OpenClaw's code when it refused the
    connect, else Core's own: `UNREACHABLE`, `TIMEOUT`, `CLOSED`, `BAD_ANSWER`, `NO_TOKEN`, or `SCOPES_NOT_GRANTED`,
    which means that OpenClaw let Core in without its rights: it no longer takes Core for its own local client.
  - *No command of OpenClaw's* (#756): a message that begins with `/new` or `/reset` would reset the session, and a
    file's turn begins with its caption, so Core puts a line of its own before such a text.
  - `host install`, `host login` and the checks before a start still run OpenClaw's command line.
- **Whose a replayed turn is (#577).** The gateway runs an `agent` RPC as its operator.
  - The model therefore sees the sender of every `replay-` run as `gateway-owner`, with `senderIsOwner: false`. Such runs are a quick answer pressed, a message no run answered, a file batch, and a quoted text (#550).
  - OpenClaw (2026.12.16, and 2026.12.20) drops `extraSystemPrompt` and `inputProvenance.sourcePromptPrefix` from such a call; a live test showed it.
  - So the adapter adds a line of Core's own to the turn's instruction for a `replay-` run: the message was sent by the person of this chat. A tap is their own answer, and what they forwarded is still data. Seen in the family on 2026-12-20, the model otherwise told the person that someone else had to confirm.

```mermaid
sequenceDiagram
    participant C as Core (gatewaycall.py)
    participant G as OpenClaw gateway (127.0.0.1)
    C->>G: WebSocket
    G-->>C: connect.challenge
    C->>G: connect (token, one scope)
    alt starting
        G-->>C: UNAVAILABLE, retryable: again after its pause, within the call's time
    else refused
        G-->>C: error: the call fails, nothing was sent
    else let in
        G-->>C: hello-ok, the scope granted
        C->>G: the request, once
        G-->>C: events, "accepted" (passed over when the end is asked for)
        G-->>C: the answer, or an error in the gateway's words
    end
    C->>G: close (the answer counts already)
```

- **No cloud.** The bot never moves to the cloud when the own Bot API server dies, because OpenClaw's `apiRoot` is
  fixed in its config. The owner is told instead ([An own Bot API server](#an-own-bot-api-server)).
- **Readiness.** It is `/startupz` and the hooks. OpenClaw's `/readyz` waits for the channel, which starts only
  after the gate.
- **Closing.** A stop counts as done once `channels.status` shows it, or once the gateway process the channel ran in
  is gone, since the token lived only in its memory. Core closes the channel when it stops itself, too.
  Each call has 10 s. A gateway that answers slowly is asked twice; one that hangs is given up after 20 to 30 s, and
  stopped (#280).
- **Failures.** A channel that will not start is tried again after 10 s and 20 s. On the third failure the host
  stops with an alert, and repair takes over. Three losses of a running channel within 10 minutes do the same.
  While Klepa is paused the channel only opens again, and the owner hears of it (`channel_lost_paused`, #323).
- **The start gate's probes.** They are `agent` RPC runs (`deliver: false`), each on a session of its own that is
  deleted afterwards:
  - the hook probe, on `agent:main:klepa-probe:<random>`, which the adapter blocks. OpenClaw may refuse the call at once: seen on a gateway that had listened for four seconds (`agent turn was not durably admitted`, #706: it reads the session it just made once more, and does not find it current). Core logs `probe_refused` and makes the probe again after 3, 6, then every 12 seconds, on a new session, while the time lasts; the last one gets 20 seconds at the least, so one that had no time to answer is not taken for silent hooks. The model probe goes the same way. After a second refusal of another kind, or at the end, the account's list tells whether the model is gone;
  - the model probe, on `agent:<first member's agent>:klepa-modelprobe:<random>` (`agent:main:…` with no member agent; #494), which the adapter admits with no tool, so a start passes only if the inherited sign-in reaches the model. When the provider refuses the run, the RPC itself fails, and OpenClaw appends its failover status to the error (`… | 401`). Core reads it as the plugin reads a failed reply's reason: 401, 403 or 410 is a refused sign-in, so the start stops with `model_auth` and the owner's alert says to log in again (#540); 404 is a missing model; another status is the provider's error, so Core asks again and the host runs with the owner told. A call that answered nothing, or an error with no status, is silence (`model_silent`). Its session is deleted, not reset: a reset would make it again.

```mermaid
sequenceDiagram
    participant C as Core (supervisor)
    participant L as launchd launcher
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant T as Bot API server
    C->>C: start: delete the token file, channels.stop<br/>(unconfirmed: stop the gateway quietly)
    L->>L: rm -f channel-bot.token
    L->>G: exec gateway (channel stopped: no token)
    P->>C: heartbeat (signed, every 5 s,<br/>each second while no Core listens, 120 times)
    C->>G: /startupz, hooks
    C->>G: agent RPC on klepa-probe:<random>
    G->>P: before_agent_run
    P->>C: turn_start → block (the proof)
    C->>G: agent RPC on klepa-modelprobe:<random>
    G->>P: before_agent_run → pass, no tools
    G-->>C: the model's answer (a refusal: the RPC fails, "… | 401" → model_auth)
    C->>C: RUNNING: write channel-bot.token (0600)
    C->>G: channels.start
    G->>T: getUpdates (the real token)
    Note over C,G: every 30 s: channels.status — not running → close, gate again
    P--xC: heartbeat stale (15 s)
    C->>C: delete channel-bot.token
    C->>G: channels.stop, then channels.status ≤ 10 s<br/>(each call 10 s at most)
    C->>G: not confirmed: stop the gateway (host_failed)
```

#### Agents: one per member (#494)

Code: `klepa_core/host/agents.py` (`Agents`), `reference.py` (the table), `standins.py` (the indexes). OpenClaw keeps
what it remembers and learns per agent, so each member has an agent of their own and nothing mixes people.

- **Who runs where.** A member whose stand-in index `k` is stored (`member_mask`) gets agent `m<k>`, with its own
  workspace (`workspace-m<k>`) and a binding on their private chat with the family bot. `main` stays Core's: the
  readers' background jobs, the probes' hook check, and anything no member's binding takes. It is the default agent
  (`agents.defaults.systemAgent`) and owns the sign-in, which members inherit (`agents.defaults.authInheritance`);
  `tools.agentToAgent` is off, so no agent reaches another's sessions.
- **When.** Core stores the indexes at its start, before it builds the gateway's table, so a new member has an agent
  from their first message. An install or a hold, which run before Core, read what Core stored; a member Core has not
  numbered yet has no binding until then.
- **A workspace is never empty (#969).** OpenClaw refuses every turn in a workspace that it finds empty or gone
  within a day of having seen something in it. Its own text about it ("This agent's workspace is missing") is kept from
  the person by the plugin, and of a turn Core started nobody hears at all. A `memory` folder is enough, an empty one
  too, and OpenClaw needs no restart to see it.
  - *Before the gateway starts,* and at an install, Core makes that folder in every agent's workspace that has none. It
    touches nothing that is there and makes nothing behind a link. One it cannot make is a warning in Core's log, and
    the gateway starts for everybody else.
  - *While the gateway runs* Core looks every half a minute (`host/workspaces.py`), before it tells anybody that a
    message was lost. A workspace OpenClaw would take for empty gets its folder back (`notes_folder_made` in the log),
    and what was refused meanwhile is run once more. The member reads the answer and nothing else. The owner reads whose
    notes are gone, once for each loss, and nothing when there were none. The last daily snapshot may still have them. A
    restore puts back the notes that are missing, but it sets everything else back to that day as well.
  - *How Core knows of a loss:* a small file beside the member's workspace (`host/seen-m<k>`) says that Core has seen a
    note there. It goes once the owner is told. When Core starts, that file and no note left are a loss too, so what
    was deleted while Klepa was stopped is told then, also when an install made the folder again, but not when a new
    note was written before. Notes moved behind a link are no loss. A new member has no such
    file, and no snapshot has it, so a restore on a new Mac is not taken for a loss. When the whole `host` folder is
    deleted, nobody is told.

```mermaid
flowchart TD
  E[a member's workspace is empty] --> R[OpenClaw refuses the turn,<br/>the person reads nothing]
  R --> L{Core's look,<br/>every 30 s}
  L --> F[the memory folder is made anew]
  F --> O[one line to the owner,<br/>if there were notes]
  F --> T{whose turn was it?}
  T -->|OpenClaw's own: a text| S[after 15 s with no run of it<br/>the replay runs it]
  T -->|Core's: a file, a press| G[at the next look: no prompt yet, and no other<br/>turn before it. It is started once more]
  S --> A[the answer]
  G --> A
```
- **What each is shown** (#621, `reference.shown_tools`). OpenClaw shows an agent all its tools in every turn, whatever
  the turn may call, and each costs its description. So a member's agent has what a person's turn and a reminder's words
  call, and `main` what the background jobs call (`BACKGROUND_TOOLS`): `write_week` or `save_text` is never shown to a
  person's turn, nor `search` or `workflows` to a job. While no member has an agent, `main` keeps every tool. The
  instruction and all a member's agent is shown of Core's stay within 10,000 tokens (`tests/test_instruction.py`).
  A tool's text says what the model needs to choose the tool and to fill it in. What Core says anyway when it matters
  (in the mark of a draft, beside a picture, in an answer or a refusal) is not said there too;
  `tests/test_tool_texts.py` holds each such rule where it is said.
- **The sign-in.** The gate's model probe runs on the first member's agent, so a start (an upgrade among them) passes
  only if a member's turn can reach the model with the inherited sign-in.
- **The upgrade.** Nothing in `core.db` stores a session key (a test keeps it so): each is built from a chat and an
  agent. Once members have agents, Core deletes the sessions of people's chats left on `main`, and of reminder words
  that ran there just before the upgrade (`agent:main:klepa-say:`), once, as soon as the
  gateway runs (`MainPrune`, marked `main_sessions_pruned`); main's session of a member's chat is refused from then on.

| Session | Key |
|---|---|
| A member's chat with Klepa's tab, or another topic of it | `agent:m<k>:telegram:direct:<chat>`, `…:thread:<chat>:<topic>` |
| A reminder's words | `agent:m<k>:klepa-say:<host message>`: the recipient's agent |
| A reader's background job | `agent:main:klepa-job:<host message>` |
| A step or a look of the rounds (#638) | `agent:rounds:klepa-job:<host message>` |
| The run that writes a look's questions | `agent:rounds:klepa-clean:<host message>` |
| A run that reads a page behind a link | `agent:main:klepa-link:<host message>` |
| The gate's probes | `agent:main:klepa-probe:<hex>`; the model probe `agent:m<k>:klepa-modelprobe:<hex>` |
| A chat with no member's agent | `agent:main:telegram:direct:<chat>`, as before |

```mermaid
flowchart LR
  T[Telegram: a member's private chat] --> B{bindings}
  B -->|peer = member 1's id| M1[agent m1<br/>workspace-m1]
  B -->|peer = member 2's id| M2[agent m2<br/>workspace-m2]
  B -->|anything else| Main[agent main]
  Core[Core: jobs, probes] --> Main
  Core -->|reminder words, replays| M1
  Core -->|model probe| M1
  Main -. sign-in inherited .-> M1
  Main -. sign-in inherited .-> M2
```

#### Each member's own memory (#494 part C)

Code: `klepa_core/host/runkind.py` (which run is which), `instruction.py` (each kind's tools), `memorypart.py` (what a
member's turn sees of their memory), `memoryassets.py` (the local search's files), the plugin's `toolAllowed`,
`before_message_write` and `tool_result_persist`; spec `2026-12-20-klepa-openclaw-memory-design.md`. OpenClaw's
memory-core runs on the members' agents: a turn of a member finds with `memory_search` what stands in their agent's
`memory/*.md`. Core alone writes there (A member's day, below). OpenClaw's own ways are off (#1031): its memory flush
before a compaction (`compaction.memoryFlush.enabled: false`), which never came in real use and read the whole talk, and
its preload of the notes after a typed `/new` or `/reset` (`startupContext.enabled: false`), which would pass Core's gates.
Core's own memory (the facts and habits below, under "Memory") stays apart from it.

- **Run kinds.** Core tells each run's kind from what OpenClaw's hooks say of it, and gives each its own tools:

| Kind | Told by | Tools beside Core's own | Sends |
|---|---|---|---|
| A member's turn (with Core's replays and reminder words) | a session on `m<k>` | `memory_search`, `memory_get`, Workshop `list`/`view` | its reply, as before |
| The Workshop review | run id `skill-workshop-review:…` (or its session) | Workshop `list`, `view`, `draft` | nothing |
| Core's own | anything on `main` | none of these | its jobs' |
| The gate's probes | the supervisor's keys | none | nothing |
| Any other internal run, a memory flush too | `agent:…:internal-session-effects:…` | none: refused quietly | nothing |

- **The review runs with no person.** An internal session is read at the key's third segment, as
  OpenClaw reads it, and is never a person's turn. Core admits a review as internal (`internal_run`, `internal_run_ended`):
  no ledger row, though it inherits the chat it reviews; the plugin cancels any reply of it. One on `main`, or on an
  agent of no stored member, is refused quietly (`internal_run_refused`), and so is an internal run of any other kind. A
  hold (an upgrade's drain, a pause) does not stop a review: it sends nothing. It has a short instruction of Core's own
  (`internal_instruction`): whose skills these are, stand-ins only, nobody reads along. Since OpenClaw 2026.12.20
  it stands alone, without the session's prompt (#516, #977). Its task is the run's message.
- **A review sees none of the archive's text** (#618, `withoutArchive`). A person's turn reads strangers' letters with
  `get`, `search`, `view_page` and `view_draft`, and a document they send comes with the beginning of its text between Core's marks
  (`served.py`); the session keeps both, so the next question ("and what
  was the date there?") needs no second look. The review reads the same session, and a skill made of
  a planted sentence would come back as Klepa's own knowledge. So in its requests alone the plugin puts a short stub
  in place of these results and of a sent document's text (`before_model_request`, by the run Core admitted as internal); the call,
  and the mark with the file's name, stay with the record's id. What stays: that name, the person's own words, a message
  they forwarded, the transcript of a recording (a forwarded one's too), what the model itself answered from a letter, and
  Klepa's own memory (`recall`). A compaction's summary is made of the whole session, as it may come in the middle of a
  turn that reads: a later review sees that summary. No note is made of it any more (#932).
- **The tool gate.** OpenClaw 2026.12 shows an agent all its tools in every turn. The plugin's `before_tool_call` refuses any tool
  outside the run's list from Core, and a file tool's path outside the member's notes: `write` and `apply_patch` only
  `memory/*.md`, `edit` also `MEMORY.md`, no `..`. `memory_search` and `memory_get` always get `corpus: "memory"`,
  set by the hook whatever the model named: with none, OpenClaw would search every source it indexes, sessions or a
  wiki should one be turned on (#518). Before each `memory_search` the plugin also asks Core (#627, Forgetting a thing).
- **The memory part.** A member's turn, and their reminder words, get it after Core's instruction, which stays first and
  unchanged: a hint to look first, with `klepa__recall` and `memory_search`, before a practical answer that may touch
  what the member said earlier (#525: a locked-out question was answered with no look, though the spare key's place
  was remembered; Core's instruction has no room left for it), that earlier notes are found with `memory_search`, the
  agent's `MEMORY.md` if any (a link is not followed), and their learned skills newest first; at most 2,000
  characters, whole lines.
- **A member's day** (#1031). Code: `klepa_core/daynotes.py`, `klepa_core/dayfilter.py`, the unit "day" in
  `klepa_core/host/reader.py`. A talk begins anew every night, so nothing told Klepa of yesterday. Core writes a note for the members in `[reader] day_notes` (nobody, unless the config
  names them): up to four of the person's own sentences of the day, word for word. The model names their numbers and
  writes no word of a note.

  ```mermaid
  flowchart TD
      A["04:10, or when the Mac wakes: the last 3 days with a talk, from four to four"] --> B["what the person typed or spoke, from the journal"]
      B --> C{"Core's filter"}
      C -->|"secrets, codes, pasted texts, what Core holds already, wishes to forget"| X["left out and counted"]
      C -->|"nothing is left"| Z["no turn, no note"]
      C --> D["a background turn of their own reader names up to 4 numbers"]
      D -->|none| Z
      D --> E{"was anything forgotten, or kept from them, since the day began?"}
      E -->|yes| F["a second turn names which of these must not stay"]
      F -->|"a new wish came meanwhile"| F
      F -->|"it fails three times"| Z
      F --> G
      E -->|no| G["Core reads the sentences again and writes memory/YYYY-MM-DD-day.md"]
      G --> H["memory_search finds it"]
  ```

  - **Left out before any model** (`dayfilter.offered`): forwards, buttons, inline bots and captions; a typed text with a
    link, with a quote or over 500 characters; a message with a word for a password or a code (`common.secrets` of every
    locale), a single word that looks like one, and what the person said within ten minutes of either, also across four
    o'clock; a sentence with a number of four figures or more that is no day, hour, year, sum or measure, or with a word
    that mixes letters and figures, or two times two figures that are neither an hour nor a range (`common.at`), or a
    figure beside a word of what a code opens (`common.locks`); one under three words or over 200 characters; the whole message, when a fact came of
    it or its turn planned, noted or marked a thing done, or forgot one. A text that may be a forward, for Core could not
    read Telegram's copy and no turn of it reached the model, is not theirs.
  - **A wish to forget that Klepa could not carry out** keeps the whole day without a note, for nobody knows for sure
    what it was about. A refused `klepa__forget` leaves its item or words in `host_tool_effect` (`forget:refused`, a week);
    it is settled by the same item taken after it, or by one its words name (`common.saying` lists those that name nothing).
  - **`day_note`** has a row a member and day: which sentences were offered and named, as ids, and how many were left out
    for which reason. Nobody's words are in it, nor in the event log. The sentences are read from the journal each time,
    and one that may not be offered any more is not written.
  - **The file** has the rights of core.db (0600, its folder 0700) and holds the words as said. What the model is shown of
    it is masked like every request.
  - **The morning** (`DayNotes.morning`): the sentences of the last day with a note, at most two days old and 1,200
    characters, stand at the very end of the member's own turns, on their own agent alone and not in a reminder's words:
    to know, not to bring up and not to act on. The text is the same all day, so the provider's cache holds. Nothing is shown while a wish
    to forget made since that day began is not at its end, or one was refused, and none while the member's notes are off.
  - **"No notes of me"** is the member's own word, by `klepa__learn_habit` with the kind `notes` and `off` or `on`, quoted
    from their message (`host_setting`, `day_notes_off:<person>`). A no ends what waits or runs, leaves the notes there are
    and shows none in the morning; a yes begins with the next day.
  - **The one-time notice** is a switch, off (`[reader] day_notes_notice`). On, a job at 19:00 sends each member in
    `day_notes` the text `day_notes_notice` of the locale once, outside quiet hours, and anew the next evening when it
    failed or nobody knows whether it went; the night's job sends it too, for a Mac that slept through the evening. No day counts before Telegram has taken it, and the first one is the next whole day (`day_notes_told:<person>`).
  - **A restart** begins a cut run anew. **After a restore** no day from before it becomes a note, for what was forgotten
    after the snapshot is not known. The same goes for a day that began before its person was named in the config.
    A no said after the snapshot stays a no: it is in the privacy journal (`day_notes:<person>`).
- **What OpenClaw stores is masked.** `before_message_write` masks a person's message and every other message before
  OpenClaw stores it, but the model's own (it wrote that from masked input, and a changed word in its signed thinking
  would break the replay), and `tool_result_persist` masks Core's tool results; their `content`, `details` and
  `errorMessage` are masked, their role and ids stay. Without the mask table, or for a message of no known shape,
  nothing is stored raw: a write is blocked, a tool result held (#518). The per-turn runtime-context block, which names
  the chat and the sender, goes through `before_message_write` too since OpenClaw 2026.12.18 (openclaw/openclaw#228814),
  as a message of role `custom`, and is stored masked (#524); 2026.12.16 stored it past every hook, and what it stored
  stays as it is. One thing stays outside the hooks: the routing fields OpenClaw keeps beside a message
  (`__openclaw.senderId`, `requesterOrigin`, `idempotencyKey`, `openclawDeliveryMirror`), ruled acceptable on #518:
  they never reach the model and stay on this Mac. OpenClaw's debug recorder ("trajectory", on by default) would keep every tool call and result
  as it came, so it is off: `OPENCLAW_TRAJECTORY=0` in the gateway's environment (`runtime.gateway_env`, #644). What an
  older version recorded stays with a person's conversation, which is kept; a job's goes with its session before the
  next job. Neither hook throws (OpenClaw would store the
  original). Core's gate requires both hooks. So what people
  write, what the tools give and what the model writes is stored with stand-ins, and so are the notes.
- **OpenClaw's copies of a sent answer hold real names** (#723, seen live; accepted on 2026-12-23). They are made from
  the text that went out, so after the plugin put a member's last name or username back, as `assistant` messages of
  the provider `openclaw`. A turn of OpenClaw's own often leaves one in the chat's session (`delivery-mirror`) of an
  answer with such a name, and sometimes none (seen in the gate of 0.3.79). A run of Core's own that answers into
  Klepa's tab leaves one under the tab's own key, where nobody talks (`automation-result`). By OpenClaw's code these
  copies pass no hook, and no setting turns them off. The real name never reaches the model: every request is masked
  as it leaves (`before_model_request`), and the plugin lets `memory_search` search the notes only. The copies stay on
  this Mac with the conversations, which are kept (the owner, 2026-12-22): a forget begins the talk anew for the model
  and removes none of them. Where the nightly job deletes a session the gateway's owner had (#766), OpenClaw keeps a
  compressed copy (#702). The live test `test_channel_where_openclaw_stores_an_answer_with_the_real_last_name` lists
  every stored message whose content holds the name, so a change of OpenClaw's shows.
- **The search, local or by keyword.** `host install` fetches llama.cpp's `llama-server` (release b12774, macOS arm64)
  and the EmbeddingGemma 2 model (Q8_0, about 310 MB) into the program folder, each checked against the SHA-256
  OpenClaw itself pins, like Node. Then OpenClaw starts `llama-server` on loopback (the gateway's port + 5) and embeds
  notes on this Mac (`memory.search.provider: "local"`). The archive is unpacked into its own folder, links (hard ones
  too) kept inside it. `ready()` checks the two pinned files, not the libraries unpacked beside `llama-server`: the
  program folder is the owner's alone (0700), and one who can change files there can change Klepa itself (#518).
  Without the two files, or with one changed since, the search
  is keyword-only (`"none"`) and Core says so once at its start (`memory_search_degraded`). The provider is never left
  unset: OpenClaw would then embed notes with OpenAI. `main`'s search is off. The gateway reaches `llama-server` on
  loopback directly, past the egress proxy (G5); it takes about 500 MB of memory while it runs.

```mermaid
flowchart TB
  R[a run on agent m&lt;k&gt;] --> K{runkind.run_kind}
  K -->|member's turn| MT[Core's instruction + memory part<br/>Core's tools + memory_search, memory_get, Workshop list/view]
  K -->|any other internal run| X
  K -->|review| RV[Workshop list, view, draft]
  MT --> G{plugin: before_tool_call}
  RV --> G
  G -->|in the run's list and path| T[tool runs]
  G -->|anything else| X[refused]
  SE[(the member's session:<br/>words, answers, tool results)] -->|all of it| MT
  SE --> ST[plugin: before_model_request<br/>the archive's results and sent documents' text<br/>become a stub]
  ST --> RV
  RV -. reply .-> C[cancelled: an internal run sends nothing]
```

```mermaid
flowchart LR
  M[a message, a tool result] --> W{before_message_write<br/>tool_result_persist}
  W -->|mask table| S[stand-ins only] --> DB[(the agent's transcript)]
  W -->|no table yet| B[blocked, or held]
  DB --> Q[memory_search<br/>once Core allows it]
  O["OpenClaw's copy of a sent answer:<br/>past the hooks, may hold real names"] --> DB
  N["Core: the member's day,<br/>their own sentences"] --> F[(workspace-m&lt;k&gt;/memory)] --> Q
  Q --> E{memory.search.provider}
  E -->|local| L[llama-server on loopback]
  E -->|none| KW[keyword index]
```

#### A person's message

OpenClaw reads the message, and Core learns of it only from the plugin's `before_dispatch`:

- **The facts.** `message_received` comes first, and the plugin keeps what only it carries: the topic, Telegram's
  `update_id`, and the files OpenClaw saved (path, type, kind). `before_dispatch` sends Core the sender, the chat, the message id,
  the text, the date and those kept facts over the signed socket.
- **What no hook tells.** Whether a text was forwarded, and what it replies to, are only in Telegram's own message. At
  the dispatch Core reads the raw update from OpenClaw's `channel_ingress_events` (`host/ingress.read_update`,
  read-only), which keeps it until the dispatch ends, and journals the two with the message. So a forwarded cancel word
  cancels nothing (#363), a forward that joins a file's turn is marked (#561), and in one-bot mode without tabs the
  owner's reply to a message of the service part goes to it (#558). Without the raw message (one spooled while Core was
  away, typed texts OpenClaw joined into one, or a table Core cannot read within a second) the text goes on as the hooks told
  it. Core keeps that a text was forwarded, never from whom.
- **A forwarded file** (#755). The update of a file, of an album's every part and of a file too large to take keeps the
  same mark, and that Core read Telegram's copy (`_file_as_sent`; an album is forwarded whole, so one part tells it of
  all, and so does the first of several forwards OpenClaw made one message, texts too). So its caption is somebody else's words for the recent files, a filing and the reminders, and a forwarded voice
  note is not what the person said. Beside words the person typed after it, the forward is served with an end mark.
  In a batch of the person's own files and forwarded ones only the forwarded ones stand between these marks. Without
  Telegram's copy the file goes on unmarked, and then neither its caption nor a voice note counts as surely the
  person's own words. A file sent without a caption has none: OpenClaw gives its envelope then, with the message the
  file replies to or the name of whom it was forwarded from, and Core keeps nothing of it.
- **The gatekeeper.** Core rebuilds the update Telegram sent, journals it, and runs its own gatekeeper on it, so
  members, strangers, commands, unknown topics and the cancel word keep their rules. Core answers what it handles
  itself, and `before_dispatch` then claims the message: no run starts. A message with files is Core's (1b-5,
  "Files" below); a sticker is answered "unsupported".
- **The ledger row.** A member's text is a `host_message`, one per (chat, message id). Core marks it handed over and
  keeps its text's SHA-256. OpenClaw joins texts that come close together into one run. The joined run's message
  id is the last one, so it is one row.
- **The run.** OpenClaw's session is the sender's own chat or one of its topics. `before_agent_run` passes a run of
  that session that claims an open row: the one whose text its prompt is. OpenClaw's prompt is not always the text (a
  forward gets a header, a mention stays where the dispatch has spaces), so the plugin remembers what each session
  dispatched and names the message a prompt is of (`answers`); such a run takes that row, or one of the very text when that row
  no longer waits (told lost, and sent again), or none. Else the newest.
  After a Core restart the digest of an open row's text comes back from the journal, so a run never takes an older row
  only because Core forgot it. A person's turn gets all the tools of `instruction.TOOLS`, `offer_answers` too: Core puts its buttons on OpenClaw's sent
  answer (1b-8, below).
- **Forwarded text.** The plugin's `llm_input` sees OpenClaw's "forwarded" context. It signs `forwarded` into the
  stamp of the run's tool calls, and Core marks the row forwarded before the tool runs. The plugin also says
  `forwarded` in the run's `turn_reply` and `turn_end`, so a forward the run made no tool call for still counts for
  the runs after it. A forwarded text is never the person's own words.
- **Closing.** OpenClaw sends the answer itself. Its `turn_reply`, the failure text included, closes the row and the
  parts joined to it. So does `agent_end` with success and no reply. OpenClaw runs `agent_end` for each attempt of a
  run, and calls one a success whose provider was busy: the plugin tells the failure by the last assistant message.
  Then the run stays live for two minutes (`ATTEMPT_SECONDS`): OpenClaw asks a busy provider again as the same run,
  with up to a minute between two attempts (longer when the provider names a time), and only a failure nothing follows ends it. After an account's or a
  missing model's error no attempt follows, so it ends at once; a reminder's words do too, since the template must not
  wait. An attempt that ended well with nothing said (an empty answer, one cut short) closes the row, and OpenClaw's
  next attempt of that run opens it again. The end of an attempt that comes in after the next one began is passed
  over, and the plugin does not send it again. A background job goes by the same rule: one out of time after an attempt failed settles as that failure, so it
  backs off and is not started at once. A blocked run leaves the row open and is ended
  (`ended_at`), so its row is recovery's. `agent_end` comes *before* the reply is sent, so a send that then fails
  (the plugin's `message_sent` with `success: false`, as `turn_sent`) reopens the rows that run closed, when it is known
  that nothing of it arrived ("When an answer does not leave", below). The text of a
  hold is sent too, and is no answer: the plugin tells of no send of a blocked run, and Core closes nothing by one. The
  run keeps the failure, so its reply or end coming in later closes nothing and never counts as a success. OpenClaw
  names no run when it answers an ordinary text: the plugin takes the reply it says the text of (as the person is sent
  it, Core's failure text included) in the same chat, the oldest it was not told of yet (#355), among the gateway's last
  50 replies of the last ten minutes, kept in memory only. One older than a minute never left, so a newer one of the
  same words is meant; a cancelled reply is not among them, and a replay's, whose send is named, only when no other
  fits. A failed send that was no run's reply reopens nothing.
- **A miss.** A row still open ten minutes on, with no run alive in the present gateway, is told to the person once, under their message and
  in its tab (`message_lost`, which quotes none of it), and marked `missed_at`. No run claims it after that, and a
  replay of it is handled. Rows older than a day, or whose run finished, are never told. The owner hears of it from the silence alert. Time with the
  gateway down or the Mac asleep does not count. A replayed row has ten minutes more from its replay. The mark and the
  note are written together, so a stop in between leaves nobody untold. Nobody is told lost while an answer is still to
  come (`Replay.owes`): the replay is due or asked for again, or the chat's live turn is before it. The ten minutes go
  on through a run or a failing replay, so a gateway that takes no replay does not put the note off for ever; of
  several waiting messages of a chat, each waits for the one before it. Each new gateway begins the ten minutes anew, so
  one that crashes again and again would put the note off for ever: twenty minutes of running in all, since the
  message's turn died, end the wait (#762). The time it waited behind the chat's other turns is not counted.

```mermaid
sequenceDiagram
    participant T as Bot API server
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant C as Core
    participant M as Model
    T->>G: getUpdates: a member's text
    G->>P: message_received (topic, update_id, media)
    G->>P: before_dispatch (sender, chat, message id, text)
    P->>C: dispatch (signed)
    C->>C: journal the rebuilt update, gatekeeper.process
    alt command, stranger, unknown topic, file
        C->>T: Core's own answer (outbox)
        C-->>P: handled: no run
    else a member's text
        C->>C: host_message row, handed over, text digest
        C-->>P: not handled
        G->>P: before_prompt_build, before_agent_run
        P->>C: prompt_built, turn_start (session, prompt digest)
        C->>C: the run claims the row
        C-->>P: pass, Core's instruction and tools
        G->>P: llm_input (forwarded?)
        G->>M: the prompt
        M-->>G: tool calls (signed by the plugin), answer
        G->>T: sendMessage in the message's topic
        G->>P: reply_payload_sending
        P->>C: turn_reply → the row is answered
        G->>P: agent_end
        P->>C: turn_end (success with no reply closes the row too)
    end
    Note over C: every 30 s: an open row ten minutes on, no live run<br/>→ message_lost to the person, missed_at
```

#### Recovery

Code: `klepa_core/host/replay.py`, the plugin's `Retries` and `Spool`. What OpenClaw lost, Core answers once:

- **Nothing Core must hear is dropped.** The plugin signs a run's `turn_reply`, `turn_end` and `turn_sent` once and
  sends the same bytes again every 2 s until Core answers 200, or 409 `repeat` for that seq, which means Core has it.
  A message Core failed on (a signed 500) is no repeat, so its resend is taken (#312). 409 `stale` is a message too far
  behind, or of a replaced boot, which Core cannot have taken as far as it still knows: the plugin signs it anew under a
  new seq, three times at most (#303). Taken twice, a report changes nothing the second time; a
  failed send opens its message once. The plugin keeps at most 100, each for 10 minutes; after that the ledger tells
  the person. The gateway's log says how many of which were dropped (#296).
- **The spool.** A `dispatch` Core does not answer (down, crashed, too slow) is written to
  `data/spool/<chat>-<message id>.json` (0600, a temporary name, then a rename), one file per message. The gate then
  refuses the turn, because Core has no row for it. The plugin pushes up to 10 entries as `spooled`, in the order the
  messages came (#308), after every call that goes through, the heartbeat included; one Core refuses stays and holds no
  other. Core also reads the folder every 5 s. A temporary copy a minute old was left by a gateway that died before the
  rename: whole and of the last day, it is taken as the entry it is; else it is removed (#311), as OpenClaw, which
  died inside the dispatch, still has the message and dispatches it again. A message the spool could not keep (a full
  disk) is not claimed, with files or without: its turn goes on to the gate, which refuses it and tells the person. Either way the entry goes through
  the channel intake like any message and is deleted, so one message is one row. A row a run already claimed is left
  to that run. An entry Core cannot take holds no other (#307): the drain goes on with the next one. One the intake
  raises on is tried again on the next reads, and is put aside only after three tries over a minute, so a busy
  database loses nothing; one that is not a message is put aside at once. Put aside, it is renamed
  `<chat>-<message id>.held` (kept for a look, never read again), its person gets the ledger's `message_lost` ("send
  it again", in its topic, with the ledger's key `lost:<chat>:<message id>`, so never both notes), and the owner the
  `spool_held` alert, at most once an hour (#371). It holds a person's words, so it goes after 30 days (#447). An entry the plugin's push took meanwhile is Core's: nobody is told.
- **What the person reads of a spooled message (#293, #297).** For each message the spool kept (one it could not name
  is not kept, and gets no mark), the plugin marks its session, once per message id, for ten minutes. Each of that
  session's next turns takes one mark and says `spooled: true`, with the messages of all the marks and whether one of
  them is still in the spool. A mark is left over when its message got no turn of its own (OpenClaw joined two into one
  run, or ran one as a command), so Core promises an answer only while one of those messages waits, in the spool or as
  an open row (#373). When the plugin knows which message the turn is of, only that one's mark counts. A turn refused for want of its row
  (`no_issued_message`, `prompt_unmatched`, `no_prompt_build`) then gets Core's `spooled` text ("I saved your message
  and will answer as soon as I can"), not `turn_failed`, and raises no alert: the replay answers it. Any other
  refusal of it gets the failure text. With Core down at the turn, the plugin shows the `spooled_text` of Core's last heartbeat answer instead
  of its own "Klepa Core did not answer". Any other refused turn of a person's message gets `turn_failed`, which says
  the owner knows, and raises `host_turn_refused` for the owner (hourly). The owner's own failure text,
  `turn_failed_owner`, points to the System message instead (#334). The plugin keeps each run's failure text by its
  run id, so two people's overlapping turns never read each other's. A turn's end and its reply both close its row,
  in either order; `turn_closed` is logged once, by the first: `ended` from the end (which cannot know whether a reply
  follows), `replied` or `error` from the reply.
- **A start Core missed (#1262).** Core took the message at its dispatch, and then did not answer `prompt_built` or
  `turn_start` in time, for its event loop stood still or the Mac was busy. The plugin waits 12 s for these two, longer
  than for its other messages, as OpenClaw gives each of the two hooks 15 s. Then it refuses the run: nothing goes to
  the model without Core's instruction. It shows the same `spooled_text` and sends `start_missed` with the message the
  run was of, again every 2 s until Core has it, for ten minutes. Core writes the run down as an ended one of that
  message, so the replay below answers it, a few seconds later. The plugin also writes the message to the spool, as
  above, unless a file is with it: its word lives in memory alone, and at an upgrade Core stops and then the gateway restarts. Core has the
  message already, so the entry makes no second row, and the answer comes once whichever way Core hears first. Of
  texts OpenClaw joined into one run, the plugin names the one the prompt ends with. Core never guesses the message: one the plugin does not name is left
  alone, and the plugin promises nothing for it. A `turn_start` Core reads late is refused with no word. When the run
  was a replay itself, the person reads nothing new, and Core makes its second one (`replay-<row>-again`); after that
  one there is no third, and the ledger tells the person. A background job's run is not told of this way.
- **A cut turn.** When the gateway dies mid-turn, OpenClaw resumes the turn itself after its restart, in a run of a
  new random id with a prompt of its own ("The Gateway restarted while you were working…"). Such a run names no
  chat and no sender, only `sourceTool: "restart"` in its `inputProvenance`, and its reply often goes out before the
  channel is open and is lost. So Core refuses every one with no word at all (`turn_resume_refused` in the log), and
  the replay below answers the cut message from its own text. A replay cut that way is not made twice: its message is
  told lost. A replay whose message was answered meanwhile, or told
  lost, is blocked with no word too: any would contradict what the person already read (#302). An answer the dead
  gateway had made and only then sent closes its message as any other does. One Telegram refused three times is sent
  after the two minutes below, so with Core away as well, when neither end nor reply was heard, the person may read two
  answers.
- **The replay.** Core replays a row once (`replayed_at`, set once the gateway took the call), through the gateway's `agent` RPC: the journaled text, on
  the person's own session (with the topic), `deliver: true`, run id and idempotency key `replay-<row id>`. Core
  registers that run on the row first, so nothing else claims the row, and the run is admitted without a sender
  (in a topic the RPC's hooks name no chat either: Core takes both from its registration, and the session must still
  be that person's). The call names the chat and the topic (`channel`, `to`, `threadId`): the gateway would take them
  from the session's last message, and refuses the call when a deleted session left none. A
  row is marked forwarded first unless Core heard from the model of a run of it (its reply, or a tool call, which
  carry the plugin's forwarded mark; `host_run.reached_model_at`): a run blocked, never run, or killed before saying
  anything leaves its framing unknown, and a forward is never taken for the person's own words. The model is told that
  it is not known (`UNSURE_MARK`, #581), and reads a forward it does know of under its mark. Where Core
  had Telegram's own message (read at the dispatch, or polled in a restore's hold), the text comes back with what it
  answers, as the person's own or as a forward: only one spooled while Core was away is not known. Each row is checked
  again right before its replay, since an earlier replay's call may have let a run take it; a replay of a row told
  lost meanwhile is refused. This
  happens only while the gateway runs with its channel open, for an open text row of the last day that the ledger has
  not told lost, with no live run of the current gateway. Its age does not matter: the ledger counts only the
  gateway's running time, so after a night's sleep of the Mac or a long repair the message is still answered (#323).
  The model is told when a message it gets five minutes or more late was written, and the time now: its "tomorrow"
  counts from then. A file turn's second start goes by the same rules. A row is due when:
  - a run of it ended without an answer the person got (blocked, or its reply never sent);
  - it came back from the spool and no run of it came within 15 s, and no run of that chat is live or ended in the
    last 15 s (OpenClaw queues a person's next run behind their running one);
  - its run died with an older gateway, and two minutes have passed since this gateway was ready: OpenClaw
    sends what the dead one had left to send within them. Not a run of more than ten minutes before Core itself started: it may have answered while Core was
    away, longer than the plugin repeats what it has to tell, and nobody is to be answered twice.

  A call that failed is made again after 30 s, then 2 and 4 minutes, under the same key, which the gateway runs once
  (#309). Its run stays registered meanwhile: the gateway may have taken the call, and then that run is the row's one
  replay. So is a replay Core was stopped in the middle of. Later messages of the conversation wait their turn, two
  minutes at the most (#818, below).

  A row with no run that was never spooled is never replayed, unless the plugin says that its run was refused (above). OpenClaw may still hold it behind the same person's
  long turn, and a second run of it would show a refusal.

  **When the gateway dies under a replay** (a text Core ran itself: a quick answer, a spooled message, one in a tab not
  bound yet, a question held behind a file), it is made once more, after the same two minutes and as
  `replay-<row>-again`, behind the files of that chat whose turn died with it. When that one died too, nothing brings an
  answer any more, and the person is told as soon as the two minutes are over (`Replay.gone`): a message that takes the
  gateway down with it must not do so for ever. Until they are over, and while the new gateway's channel is not open yet,
  nobody is told lost. An answer can come twice in one case, as after any gateway's death: it was sent, and Core heard
  neither the reply nor the run's end, for it was down itself at that moment.

  **When an answer does not leave** (#797, #922, #698), it is made once more: an ordinary text's by its replay, that of
  a run Core made itself as `replay-<row>-again`, and when that one does not leave either, the person is told at once.
  When the second did not leave, and a deleted tab cost one of the two their answer (#719), the way is mended and not
  the answer: one more follows, `replay-<row>-tab-again` (`TurnRegistry.following`), and never another after it. What had
  arrived of the answer went with the tab. A second run that dies with its gateway is the last, as ever.
  All this only when it is known that they got nothing, for a second answer beside the first is worse than a word
  (`TurnRegistry.nothing_arrived`):
  - *It never left:* the plugin stopped the run's only reply (only a record's id, or an approval that ran out), and says
    `refused`.
  - *Telegram refused it.* Of an answer to an ordinary text OpenClaw tells the plugin Telegram's own words, and does not
    send it again: any 4xx but 408 counts, and the plugin says `refused`. (A 429 it first sends again by itself, eight
    times in the measuring, and tells nobody.) Of a run Core made itself it tells of a refusal and of a broken
    connection in the same words (`unknown_after_send`). The end of the run has Telegram's own answer. So Core keeps
    the connection of its `agent` call open until then (`gatewaycall.call_followed`), and a 4xx counts, but no 408 or
    429. Nor one that OpenClaw marks as not dispatched: it sends that again by itself, and nobody
    tells how the last try ended (a tab of Klepa's that is gone counts all the same, "A tab that is gone"). Core acts when
    the plugin says that the send failed, or by itself when the plugin stays silent (below).
  - *It was no answer,* but the words of a turn that failed: whether they arrived or not, an answer is still to come. For
    a run Core made itself the ledger's ten minutes go on.
  - *Its gateway died under it.* The next gateway sends what the dead one had left, or tells that it could not. An
    ordinary text's answer is then the replay's, and that of a run Core made itself waits for the ledger's ten minutes.

  A refusal says nothing of an answer that may have gone in several messages (over 1,500 characters, or more than one
  reply of the run). OpenClaw goes on after a part Telegram refused, stops at a broken connection, and tells of the whole
  answer as failed either way, not of what arrived. So the rest alone cannot be sent.

  *In all other cases* (a broken connection, a 5xx, an answer in several messages) the person may have the answer or a
  part of it. No second one is made: the message counts as answered (`TurnRegistry.leave`, `answer_unsure` in the log),
  and what waited behind the answer goes. The ledger then says one line under the message (`Ledger.unsure`,
  `answer_unsure`): the answer may not have come whole, and "repeat" brings it. The model has its answer in the
  conversation, whatever became of the send. The line makes no sound, comes once for a message, and only when it is of
  use: not before the ledger's next look, as OpenClaw may still tell that the answer came; in the quiet hours
  only while the person's message is less than ten minutes old, for they are awake and wait, else after them; and not at
  all when the person wrote again since the failure, or a later answer of their chat arrived.

  **When nobody tells of it** (#1018). The plugin hears how a send of Core's own run ended from OpenClaw's delivery
  queue, which looks at a failed one again some seconds later. Sometimes that queue falls silent, and tells of no send
  any more. Why is not proved: it can take itself for empty while an entry waits in it, when a look and a new entry fall
  together, and a look that hangs would do the same. But the end of the run told Core that something failed
  (`AdapterServer.send_ended`), so Core waits for the plugin only so long, and then acts as if it had spoken
  (`settle_sends`, `send_unheard` in the log):
  - *Telegram refused it:* after half a minute. OpenClaw does not send such an entry again, so no second answer can come.
    The plugin says of each reply whether it leaves as one message (`one_message` of `turn_reply`): a single one is made
    again, or the person is told, and of any other they get the line of an uncertain answer.
  - *Any other error:* after half an hour, for OpenClaw's own five tries take 23 minutes. The person gets that line too,
    and no second answer, also of a turn that failed and whose words were on their way. The failure counts from the end
    of the run, so nobody is told who wrote again in the half hour. Nothing is done when the answer was told to have
    arrived.
  - *The end of the run is not known* (#1021): the same half hour, from the moment the answer was let out, and the same
    line. Core hears a run's end on the connection it asked for the run on. A Core that started since has it no more, and
    a call that timed out never had it. A run that ended well is waited for no longer (`answer_left`).
  - *An error, and no answer was let out:* after half a minute. Nothing is on its way. When the run's end had closed the
    message all the same, it is open again and answered once more, unless a later run answers it or the answer of
    an earlier one arrived.

  What the plugin says in between counts, and what it says later changes nothing. A gateway that starts anew reads the
  queue afresh and tells of what it finds, so Core's wait ends with the old one.

  The waits are also kept in the database (`host_setting`, `sends_unheard`): a Core that starts anew under a gateway that
  lives on waits on, and does nothing before that gateway speaks. The plugin repeats a report for ten minutes, so an
  answer let out longer ago than that, with no end known, is not waited for: Core may have missed the word that it
  arrived.

  Words of failure behind an answer do not undo it: when their send fails, the person may still have the answer, and gets
  the line, not a second answer (#1021).

```mermaid
flowchart TD
  F["the plugin: the send of an answer failed"] --> N{"known that nothing arrived?"}
  E["the end of Core's own run: an error,<br/>or an answer let out and no end known"] --> H{"does the plugin tell how the send ended,<br/>within 30 s of a refusal by Telegram,<br/>or of an error with no answer let out,<br/>within 30 min of all else?"}
  H -->|"yes, it failed"| F
  H -->|"yes, it arrived"| Y["the person has the answer"]
  H -->|"no: one message that Telegram refused"| T
  H -->|"no: any other answer that was let out"| M
  H -->|"no, and none was let out"| O{"did the run's end close<br/>the message all the same?"}
  O -->|no| Q["the ledger's ten minutes"]
  O -->|yes| T
  N -->|"it never left, one message that Telegram<br/>refused, or only words of failure"| T{"whose run<br/>was it?"}
  N -->|"its gateway died under it"| D["OpenClaw's own run: the replay answers<br/>Core's: the ledger's ten minutes"]
  N -->|"no, or a part of it arrived"| M["no second answer:<br/>the message counts as answered"]
  T -->|OpenClaw's own| R["the replay answers: replay-row"]
  T -->|Core's first| G["run once more: replay-row-again"]
  T -->|Core's second| B{"did a deleted tab<br/>cost one of the two?"}
  T -->|the one after it| P["the person is told now"]
  B -->|yes| Z["run once more: replay-row-tab-again"]
  B -->|no| P
  M --> L{"at the ledger's next look, or after the quiet hours<br/>when the message is ten minutes old by then:<br/>did the answer come after all, did the person write<br/>again, or did a later answer arrive?"}
  L -->|yes| X["nothing is said"]
  L -->|no| W["one silent line: it may not have<br/>come whole, and repeat brings it"]
```

  **In the order they were written** (#818). While an older text of the conversation still waits for a turn of Core's
  (kept in a pause or a hold, or open again after a run without an answer), a new one is kept too and goes behind it
  (`Replay.before`), and so does a press. Klepa's tab and the chat itself are one conversation, a topic is another. Texts Core
  took from OpenClaw itself need no wait for a run of OpenClaw's: Core starts them one right after the other, and the
  gateway runs each behind the one before. The wait has an end. A kept text holds up the others for two minutes in
  which it could have had its turn. That time stands still while the gateway is away, the chat is held or a person's
  turn runs in it. After that later texts pass it (`kept_text_passed` in the log), and it still gets its own turn. One
  whose replay fails in Core itself holds up no other chat either: after a minute of tries it is left to the ledger. A
  text that waits for a file holds up nobody here, for the file loop has its own order.

```mermaid
flowchart TD
  X["a new text"] --> O{"an older one of the<br/>conversation still kept?"}
  O -->|no| OC["OpenClaw's turn, as ever"]
  O -->|yes| K["kept behind it"]
  K --> W{"the older one"}
  W -->|"has its turn"| S["started right behind it"]
  W -->|"got none for two minutes<br/>in which it could"| S
```

```mermaid
flowchart TD
  D["the gateway dies under a turn Core ran"] --> W["a new gateway is ready: two minutes for<br/>what the dead one had left to send"]
  W --> A{"answered meanwhile?"}
  A -->|yes| E["done"]
  A -->|no| S{"the first run<br/>or the second?"}
  S -->|the first| R["run once more: replay-row-again"]
  S -->|the second| L["the person is told now"]
```

  A run whose prompt is no row's text, and no longer than
  them, is another message's (one whose dispatch Core missed): it is refused, not given the newest row, and a
  spooled row is never a stranger's newest.
- **A tombstoned session.** OpenClaw gives up a resumed turn after three failed tries and then only sends reminders,
  which the plugin cancels. A miss whose run died with the gateway resets that session (`sessions.reset`), and the
  person is told `conversation_reset` instead of `message_lost`. The session to reset is kept in `host_setting`
  (`reset_session:<key>`) until the gateway did it, over a restart of Core too (#298), and waits while a turn of that
  chat runs.
- **Writes happen once per message.** A second run of a message (a replay) has new run and call ids. When
  it repeats a write tool with the same arguments (`remember`, `plan`, `done`, `drop`, `matter`, `send_original`,
  `make_pdf`, and the rest of `ONCE_PER_MESSAGE`), it gets the first run's answer and nothing is written
  (`host_tool_effect`, kept a week: `TurnRegistry.prune`, at Core's start and every hour). Within one attempt of a run a
  call may still undo another and be made again; each prompt built for a run is another attempt (#301).

```mermaid
sequenceDiagram
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant S as data/spool
    participant C as Core
    G->>P: before_dispatch (a member's text)
    P--xC: dispatch (Core down or failing)
    P->>S: <chat>-<message id>.json (0600)
    G->>P: before_agent_run
    P->>C: turn_start (spooled: true) → refused: no row
    C-->>P: block, with the spooled text ("saved, will answer shortly")
    Note over P,C: Core down at the turn: the plugin shows Core's last spooled_text
    Note over C: Core takes messages again
    P->>C: heartbeat ok, then spooled {facts}
    C->>C: channel intake: journal, gatekeeper, row (spooled_at)
    C-->>P: ok → the file is deleted
    C->>S: every 5 s: read what is left
    Note over C,S: an entry Core cannot take: tried again (3 tries over a minute), then renamed .held,<br/>its person asked to send it again, the owner alerted (#307, #371)
    Note over C: 15 s later, no run of it: replay
    C->>C: host_run replay-<row> on the row
    C->>G: agent RPC (text, the person's session, deliver)
    G->>P: before_prompt_build, before_agent_run (no sender)
    P->>C: prompt_built, turn_start → pass (the pre-registered run)
    G->>G: the model answers, sent to the person
    P->>C: turn_reply → the row is answered
```

```mermaid
sequenceDiagram
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant C as Core
    Note over G,C: a start Core missed (#1262)
    P->>C: dispatch → go on (row R)
    G->>P: before_prompt_build, before_agent_run (run X)
    P--xC: prompt_built or turn_start: no answer in 12 s
    P-->>G: block, with Core's last spooled_text
    P->>P: the message to data/spool too, should the gateway restart
    loop every 2 s, until Core has it (ten minutes)
        P->>C: start_missed (run X, message)
    end
    C->>C: run X of row R, ended
    Note over C: 5 s later: replay
    C->>G: agent RPC (text, the person's session, deliver)
    G->>G: the model answers, sent to the person
```

```mermaid
sequenceDiagram
    participant L as launchd
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant C as Core
    G->>P: a member's turn (run X claims row R)
    Note over G: SIGKILL mid-turn
    L->>G: a new gateway (new plugin boot)
    G->>P: resumed run Y (sourceTool "restart", no chat, no sender)
    P->>C: prompt_built, turn_start (resumed) → refused, no word to the person
    C->>C: the gate passes, the channel opens
    Note over C: 2 min after the gateway is ready: an answer the dead one<br/>had left to send has closed R, or R is still open
    C->>G: replay of R (agent RPC, deliver) → one answer
    Note over C: a miss of a dead run's row: sessions.reset,<br/>conversation_reset to the person
```

#### Presses and the System tab

Code: `klepa_core/host/intake.py` (`ChannelIntake.press`), the plugin's `pressHandler`. A press of Core's button
never reaches the model:

- **Buttons on.** Core's channel config sets `channels.telegram.capabilities.inlineButtons = "dm"`. With `"off"`,
  OpenClaw answers a press and drops it.
- **A `klepa:` press.** Core's buttons carry `klepa:<id>` (phase 1a). The plugin registers OpenClaw's interactive
  handler for the namespace `klepa`, signs the press to Core (`press`: the callback's id, the data, the chat, the
  sender, the button's message, the topic), and claims it whatever Core says. A press Core missed is not kept: the
  person presses again.
- **An old bare button** (before #273) has no namespace, so OpenClaw makes it the text `callback_data: <id>` for the
  model. The plugin catches that text in `before_dispatch` and sends it as a press. OpenClaw gives such a press the
  callback's id instead of the message's, so Core takes the button's own message from its outbox (the id is 128
  random bits; the button is still used once).
- **In Core** the press is rebuilt as the `callback_query` Telegram sent, journaled under its own update id, and run
  through the gatekeeper: its press path checks the button's row, chat, message and expiry, and Core answers through
  its outbox. In one-bot mode the owner's presses and texts in the System tab go to the service part as before
  (`gatekeeper.service`), so Pause and Resume work there. A quick answer's press, a button from before the switch
  too, is the person's word, which the replay brings to the model (1b-8, below).
- **Pause keeps the channel open.** The channel is open while the plugin's heartbeat is fresh and the gateway is
  RUNNING or paused by the owner, so Resume reaches Core through it. After a restore it waits, unless paused, until
  people's conversations began anew (Sessions after a restore, above). Paused, a member's text gets its ledger row and
  the hold reply, starts no turn, and is marked spooled. Resume stamps such rows again, and the replay answers them:
  its ten minutes run from Resume, for the ledger counts only the time the gateway runs unpaused.
  A turn the pause itself blocked, a text's or a batch's, does not lose the time the pause took (`ledger.after_pause`,
  #345). Still within its ten minutes when Pause was pressed (`paused_at` in `host_setting`), it is started once more
  after Resume. One the ledger told lost before is not.
- **What waited longer than a day when the owner presses Resume** (#323, the owner's decision of 2026-12-22; `host/skipped.py`) is
  not answered. Resume marks it as told (`missed_at`), in the transaction that ends a pause, so neither the replay, a
  file's turn nor the ledger takes it up, and gives each person concerned one line (`skipped`) in place of the "lost"
  notes, in Klepa's own tab, naming nothing of what they wrote. It goes by the message's age, not a pause's: the
  gateway may have been away before Pause was pressed, or without it. A line of the last day stands for what grows old
  after it. A file still being read has its turn when it is, with the words that belong to it. What was written in the last day is
  answered as ever. The line waits in the outbox until the quiet hours are over, so a restart does not lose it; when
  the person gets an answer before that, also to what they write in the night, it goes at once, before it. Files are
  kept, read and filed as always: only their turn is left out.

- **When the gateway is back by itself after more than a day** (#714: the Mac was off or asleep) the same holds. The replay
  and the file loop look for it before they start anything (`Skipped.sweep`), not at a start, for a sleep is none. It
  takes what is open for over a day, whatever left it so: the replay and the ledger look a day back, and nothing else
  would answer it or tell its person. A file whose reading ended in the last day still has its turn, with its words. A
  turn cut by the gateway's death has its two minutes first, one that slept with the Mac ten. Messages from before
  the first such look (`skipped_since` in `host_setting`) are passed over, so an update tells nobody of what was given
  up weeks ago.

```mermaid
flowchart TD
    resume([Resume, or a look<br/>before anything is answered]) --> old{message older<br/>than a day?}
    old -->|no| asever[answered as ever]
    old -->|yes| skip["not answered: missed_at<br/>(a file is kept and filed)"]
    skip --> also{an answer to the<br/>same person now?}
    also -->|yes| first[one line at once,<br/>before the answer]
    also -->|no| quiet{quiet hours?}
    quiet -->|no| now[one line at once]
    quiet -->|yes| morning[one line when they are over,<br/>or when the person writes]
```
- **The System tab has two walls.** The intake takes a message's topic from the plugin, or, for a topic Klepa made,
  from OpenClaw's session key when the plugin lost it, so the gatekeeper routes the tab's text to the service part.
  Behind it, the gate refuses a run on the session of any topic Klepa made for something but the conversation
  (`topic`). A thread Klepa does not know may be a plain reply's: OpenClaw makes a thread session of any
  `message_thread_id` in a private chat.
- **Klepa's tab and the chat are one conversation (#718).** People share a document into Klepa's tab and ask about it in
  "All", where both look like one chat. OpenClaw keeps a session for each topic of a private chat, so to the model these
  were two talks. Core names each person's tab in its heartbeat answer (`tabs`: `<chat>:topic:<topic>` and the chat's
  session), and the plugin (`Tabs`) binds the tab to that session with OpenClaw's session binding service
  (`plugin-sdk/conversation-binding-runtime`), without the usual end after an idle day. The answer goes where the
  question was, for OpenClaw takes the topic from the message, and Core's own turns name it. Core's keys follow
  (`Agents.person_key`, `topics.tab_of`): files, replays, quick answers, the forget. A question in one place waits for a
  file still read in the other. It has a turn of its own then, for its answer goes there, and Core starts it together
  with the file's (`FileTurns.release`). What is written while these are being started waits for them too, so nothing
  overtakes the file or an earlier question once the gateway takes them. The System tab, and any topic Klepa
  did not make for the conversation, keep a session of their own.
  - **When the tab is not bound**: OpenClaw stores bindings, and reads them before it takes messages, so a restart needs
    nothing. Deleting or resetting the session takes its bindings with it, until the next heartbeat (5 s); so does the
    first start of all. A message that comes on the tab's own session meanwhile is Core's: it runs at once as a replay on
    the chat's session (`tab_message_joined`), and no second conversation opens. One that comes just before the tab is
    bound again is Core's too (`old_context_left_out`, #859, Forgetting a thing below).
  - **When it cannot be bound** for two minutes with the gateway running, for instance after an OpenClaw update without
    that service, the owner hears once (`tabs_unbound`). It stays one conversation, by the replay alone.
  - The tab's own session from before is not used any more, so what was said there before the update drops out of the
    model's view once. The weekly forget takes that session as any other.

```mermaid
sequenceDiagram
    participant P as Klepa plugin
    participant C as Core
    participant G as OpenClaw gateway
    P->>C: heartbeat (tabs: why one is not bound)
    C-->>P: tabs: the tab, the chat's session
    P->>G: is it bound? bind the tab to the chat's session
    Note over G: a message in the tab → the chat's session, answer in the tab
    Note over G: a forget resets the session, and the binding goes
    G->>P: a message in the tab, on a session of the tab's own
    P->>C: dispatch
    C-->>P: handled: OpenClaw runs no turn
    C->>G: replay on the chat's session, to the tab
    P->>G: the next heartbeat binds it again
```
- **A topic's conversation.** In a topic OpenClaw names the conversation `<chat>:topic:<topic>` (plain:
  `<chat>`, elsewhere `telegram:<chat>`). The plugin takes the chat from any of these, and the topic from the first
  when it has none remembered. Klepa's topics live in their own table beside the inbound journal (`inbound.db`), not
  in `core.db`; the gate reads them there. The plugin also reads the shapes OpenClaw's Telegram targets take:
  `tg:<chat>`, `telegram:group:<chat>` and `<chat>:<topic>` (#331). A dispatch Core cannot read (no sender, chat,
  message or text) is logged as `channel_dispatch_unread`, and a press as `channel_press_unread`, with what was
  missing and the chat id's shape (digits N, other words x, only the known tokens kept); the owner gets `host_update_unread` at most once a day. Neither is
  dropped unseen.
- **At Core's start** a press or message journaled but left `new` goes through the gatekeeper once, and the service
  part's failures stop Core as the poller's do.
- **No forged press.** A person's turn may call only Core's tools, so OpenClaw's `message` tool is out of reach, and
  a reply's buttons (`buttons`, `interactive`, `presentation`, `channelData.telegram`) are dropped:
  only Core's outbox sends buttons.
- **No press reaches the model.** The heartbeat lists `interactive:klepa` once OpenClaw took the press handler, and
  Core's gate wants it. Without the handler OpenClaw would make a `klepa:` press the text `callback_data: klepa:<id>`:
  `before_dispatch` takes that as a press too.
- **The toast.** OpenClaw answers the callback before any handler runs, and Telegram takes one answer per callback.
  So Core answers no callback (#319), but in a restore's hold, when it polls the bot itself. A press that is no good (expired, used, unknown) is told as a
  short reply to its message, once per message (`expired:<chat>:<message>`); an expired button's message also loses
  its buttons, while a used one keeps its greyed, ticked ones. The service part does the same in the System tab.
  A press on a button used in the last 3 s (`buttons.used_lately`, `DOUBLE_TAP_SECONDS`) is told nothing: one tap
  often lands twice, and the first did what the button does (#377). The row does not say which press used it, so a
  sibling button tapped within those 3 s, or another person's answer to a shared offer, is told nothing either; its
  buttons are greyed already.
- **The System tab while the channel is closed (#322).** In one-bot mode the owner's Status and Resume would wait at
  Telegram whenever OpenClaw's channel is closed: the gateway down or stopped, STARTING, a repair. The gate is
  `quiet` once a stop is confirmed, or no gateway holds the token (none at Core's start, its process gone, or none
  left after a forced stop: the supervisor looks for one at each status interval while the gate is closed). While
  it is quiet, Core peeks every 3 s (`host/peek.py`): `getUpdates` with no offset, which confirms nothing, so every
  update stays for OpenClaw. Of what it sees, Core takes only the owner's presses and texts in the System tab. It
  answers a press's callback itself, since nobody else will, and hands both to the channel intake as the plugin
  would. The intake journals a press under the id the plugin's delivery gives, and a text under the message's own
  synthetic id, which the intake looks for first even when the plugin names the real update id; so OpenClaw's later
  delivery of the same update changes nothing. A peek asks Telegram under the gate's lock, and `open` takes the lock
  first, so the channel never opens while a peek runs. Limits: with no offset Telegram gives the oldest 100 updates,
  so after a long outage with a busy family the owner's newer press may lie past them until OpenClaw polls again
  (`service_peek_full`, logged, and told the owner once the channel is closed for two minutes, #375; asking for presses alone would make Telegram drop the
  messages that come meanwhile); and the peek asks only for messages and presses, which for that call narrows the
  kinds Telegram keeps (OpenClaw names its own on every poll). Of a message too old for Telegram to say more of it, a
  press names only the chat and the message: Core then knows the service part's by its button (#376).
- **A message while the channel is closed (#557).** In one-bot mode the same peek also sees that somebody of the family
  has written meanwhile. Once the channel has been closed for two minutes (the Mac's sleep not counted, so what came
  in the night gets its answer after the start and no word before it) and the message is as old, the person gets one
  fixed line (`closed_channel`: not available now, will see it and answer, write again if a day goes by), as a reply in
  the message's own tab; again only for a newer message and at most every ten minutes (`HostQueue.closed_reply`; event
  `closed_channel_told`). Core takes nothing: the message stays at Telegram, unconfirmed, and OpenClaw gets it when the
  channel opens, which Telegram allows for a day. No word for a pin or a new tab, nor for a message the journal knows:
  OpenClaw had it, and only its next poll would have confirmed it. With a service bot of its own Core does not peek,
  and the member waits in silence.
- **A restore (#279).** After a restore Core starts into the hold, whose own intake polls the family bot. In channel
  mode a gateway that outlived Core may still hold the token. So the hold first deletes the token file and stops
  Core's gateway (`restore_gateway_stopped`, or `restore_gateway_stop_unconfirmed` while its process still runs; a
  gateway Core cannot build is logged and the hold starts all the same). Leaving the hold starts Core's usual run, which starts the gateway as at
  every start, and forgets people's sessions before any of their messages is served.

```mermaid
sequenceDiagram
    participant T as Bot API server
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant C as Core
    T->>G: callback_query (data klepa:<id>)
    G->>T: answerCallbackQuery
    G->>P: interactive handler "klepa" (callback, sender, chat)
    P->>C: press (signed)
    P-->>G: handled: the model never sees it
    C->>C: journal the rebuilt callback_query, gatekeeper.process
    C->>C: the button's row: one use, its chat, its message, its expiry
    C->>T: the action's own messages and edits (outbox)
    Note over C,T: no good: a reply "this button no longer works", once per message
    Note over G,P: an old bare press: "callback_data: <id>" in before_dispatch,<br/>sent as a press and claimed
```

```mermaid
sequenceDiagram
    participant T as Bot API server
    participant S as Supervisor and gate
    participant K as Service peek
    participant C as Channel intake
    Note over S: gateway gone or stop confirmed: quiet
    loop every 3 s while quiet
        K->>S: take the gate's lock
        K->>T: getUpdates (no offset: nothing confirmed)
        K->>S: release
    end
    K->>T: answerCallbackQuery (the owner's System-tab press)
    K->>C: press / dispatch, journaled under the plugin's ids
    C->>C: gatekeeper: the service part answers in the System tab
    S->>S: open: lock first, quiet off, then the token file
    Note over T,C: OpenClaw delivers the same press later: journaled already, nothing happens
```

#### Background work

Code: `klepa_core/host/jobs.py` (`JobLauncher`), `turns.py` (`job_person`), `sessions.py` (`delete_jobs`). A page's
reading, a record's extraction, its filing (bills PR 2a, Filing documents below), a week or month summary and a morning's
bill nudge (bills PR 2b, Bill nudges below) are the reader's units, and so is a look through a member's notes for
forgotten things (#627, Forgetting a thing below), a member's day (#1031, Each member's own memory above) and the small steps of the rounds (#638, The rounds below), and what is new after an upgrade (#1148, Upgrade above), which
goes right after a summary and a nudge, before any page. They are queued, issued one at a time, and given an
instruction and tools of their own:

- **The launch.** The reader issues the unit's message (kind `reading`) to the reader peer of its space. Core then
  registers the run `job-<message id>` on the gateway's boot and calls `agent` with the unit's text, the session
  `agent:main:klepa-job:<message id>`, `deliver: false`, that run id as the idempotency key and a `timeout` of 12.5
  minutes (the gateway's own is two days). Core gives up on the unit after 15, so the timeout's end, which waits two
  minutes for another attempt, still settles it (#450). A refused call ends the run and logs `job_launch_failed` with
  the error's kind and code only. Such a failure counts apart from the model's
  attempts: the reader backs off (1, 5, then 30 minutes), and after five it holds the unit; a held reading alerts.
  While every job is refused, none of it counts against a unit (#338).
- **Whose run it is.** A job's hooks name no chat and no sender. Core takes them from its registration, and only on
  the job's own session: a `job-` run on another session, or one Core never registered, is refused. The run gets
  the unit's instruction and tools; a person's session never gets them.
- **A gateway that refuses jobs.** After a refused launch, or a job refused at its start, every unit waits: 1, 5, then
  30 minutes for refusals in a row, which end with a job that ran. On the third the owner gets `jobs_not_starting`.
  A refused unit is tried again only after every other had its try, so one, or several, that are refused alone hold
  nobody up, and are held after their five. A job Core did not ask for (no gateway runs) is no refusal. A launch whose
  call failed though the job ran (no answer came in time) is settled by what the job did.
- **The end.** With `deliver: false` OpenClaw sends nothing, so no reply hook runs. The run's `agent_end` is its
  reply: `turn_end` carries success, or the error's kind (`rate_limit`, `auth`, ...), never its text. OpenClaw's
  `agent_end` says success for a run whose provider call failed, so the plugin reads the failure from the run's last
  assistant message (its error starts with the HTTP status). The reader settles the unit by it:
  a busy provider or an expired login backs off, and is no attempt; a job refused at its start reached no model, and
  counts as one the gateway did not take.
- **A clean session each time.** Once a unit is settled, before anything else is issued, every
  `klepa-job:` session, on `main` and on `rounds`, is deleted with its transcript (`sessions.delete`, no reset, which would make it
  again), so no unit sees an earlier one's record. The gateway stops a run that is still on before it deletes its
  session, and refuses when it does not stop; then the next unit waits. Core's deletes and its sweep of the archives
  they leave go one at a time, whichever thread asks: the gateway opens an archive just after it made it (#555).

```mermaid
sequenceDiagram
    participant R as Reader
    participant C as Core (JobLauncher)
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    R->>C: unit issued (host_message, kind reading)
    C->>C: preregister job-<id> on the boot
    C->>G: agent {message, sessionKey klepa-job:<id>, deliver false, idempotencyKey job-<id>}
    G->>P: before_prompt_build, before_agent_run (run id, session only)
    P->>C: prompt_built, turn_start
    C->>C: job_person: the registration, on its own session only
    C-->>P: the unit's instruction and tools, pass
    G->>P: tool calls (signed)
    P->>C: Core's tools: save_text, remember, write_week, a filing's six
    G->>P: agent_end
    P->>C: turn_end {success, error_kind}
    C->>R: on_reply: the unit is settled
    Note over G: deliver false: nothing reaches Telegram
    R->>C: once it is settled: delete every klepa-job session
```

#### Files

Code: `klepa_core/host/intake.py` (`ChannelIntake._take_files`), `files.py` (`FileTurns`), the plugin's `FILE_STRIP`.
OpenClaw shows the model a photo as an image and inlines a small text file whenever a turn runs on a message with
files. Nothing in its config or its hooks stops that. So a message with files is Core's, and OpenClaw runs no turn on
it:

- **What OpenClaw keeps.** It fetches each file through the own Bot API server, whose `getFile` gives an absolute
  path. It reads that path only under `channels.telegram.trustedLocalFileRoots`, set to the server's folder; files up
  to 2000 MB pass (`mediaMaxMb`). It saves its copy in `state/media/inbound/<name>---<uuid>.<ext>`.
  `message_received` names those paths, with each file's type and kind. An album comes as one dispatch under its
  last photo's id.
- **The sender's avatar (#354).** In a direct chat OpenClaw also asks for the sender's profile photo
  (`getUserProfilePhotos`, then `getFile`; at most 256 KB, cached 5 minutes) and saves it in the same inbound folder.
  It is metadata of the conversation: the session's `origin.avatar` (its path stays in OpenClaw's session database
  after the file goes), served only by the gateway's authenticated image route for OpenClaw's own screens. OpenClaw's prompt
  templates never fill it in. The model never gets it, as a picture or by its path, and Core never takes it, since no
  message names it. OpenClaw 2026.10.33 had no setting that turns this off, and 2026.12.20 has none either. Each refresh after the 5-minute cache
  saves a new copy; each goes with OpenClaw's own hourly media cleanup, 24 hours after its download (`attachments.ttlHours`, which Core sets). A live canary pins this
  (`test_channel_a_senders_avatar_never_reaches_the_model`).
- **The take.** In `before_dispatch`, which OpenClaw awaits, Core moves each file into `<data>/channel-files/` under
  its part's update id, mode 0600. It takes only a regular file directly in OpenClaw's inbound folder, never a
  link. With the file gone, OpenClaw has nothing to show the model. Core journals each part and answers `handled`,
  so no run starts and nothing is sent. OpenClaw waits 5 s for a dispatch, and keeping a large file takes longer, so
  Core's file loop keeps the parts after the answer. A dispatch Core does not answer in time is spooled and claimed
  all the same: the files wait in OpenClaw's folder until Core takes them from the spool.
- **The parts.** Each file is a part of its own: the first keeps the message's update id, and the others get
  synthetic ids at `message_id + i·2³²`. The caption rides on the first. OpenClaw's envelope (`[Telegram …] Name:`)
  is no caption. An album's parts share Telegram's own `media_group_id`, read from the raw update, so a part OpenClaw
  hands over later, in a dispatch of its own, still joins its album, and its private caption moves the whole album
  (#560). When the raw update cannot be read (its row gone, or Core was down and the message came from the spool), the
  files of one dispatch, one alone too, get a key of their own, `channel:<chat>:<message id>`. Telegram gives an
  album's parts one time, so such a part may be of any album the person sent within a second of it (`_albums_of`,
  #657), and Core does not guess which: a private caption on any of them makes them all private, whichever dispatch
  came first. It counts on a part that was lost or could not be taken too: the journal keeps its words. Files already copied to the
  documents folder, or merged into a document the family has, stay shared: the person is told how many
  (`album_left_shared`). A private word that comes in the very moment a part is being copied there takes the copy back
  (#700, Storage). A message whose files
  were all refused is answered "unsupported". An album's dispatch carries its last part's id; when that part is the one
  over the server's limit, it is told under that id and the saved files go under the last part that was saved.
- **A restart in the middle (#559).** A part whose file the store took before Core stopped is still journaled `new`.
  Its file is gone from `channel-files/`, but the store knows its message: the part goes on as kept, and the album's
  turn has all its files.
- **The name and the size the person sent (#353, #364).** OpenClaw's hook facts keep a file's path, type and kind,
  not its own name nor why a file was not saved, and its saved name has `_` for each space. At dispatch Core reads
  the raw update from OpenClaw's `channel_ingress_events` (`host/ingress.read_update`, read-only, by the update id
  zero-padded to 16 digits): the row is completed, and its payload dropped, only after the dispatch. A single file
  takes the document's (video's, audio's) `file_name` from there, only when the raw update is that message itself. An
  album's files (#388) take theirs from its parts' raw updates (`read_album`: OpenClaw completes each part's row only
  after the album's dispatch). OpenClaw leaves out a part it could not fetch, so each file is matched to the next part
  whose name it was saved under and whose size it has. With no match, or no row, the saved name stays. A message with
  media and no saved file whose raw `file_size` is over 2000 MB is journaled with a document `oversize:<update id>`,
  and the gatekeeper answers it `too_large_local` and keeps its record; so is each such part of an album, under its
  own message, whether or not the album's other files came. OpenClaw's own English "File too large" line comes first: it is sent past every hook and cannot be
  turned off.

```mermaid
sequenceDiagram
    participant T as Telegram
    participant G as OpenClaw gateway
    participant DB as openclaw.sqlite
    participant C as Core
    T->>G: update (document "Passport scan.pdf", or a 3 GB video)
    G->>DB: admit the raw update (channel_ingress_events)
    G->>G: download ≤ 2000 MB, save Passport_scan---uuid.pdf
    G->>C: before_dispatch {media, files}
    C->>DB: read_update(update id), read-only
    opt the update has a media_group_id
        C->>DB: read_album(chat, media_group_id), read-only
    end
    alt saved files
        C->>C: each part keeps its file_name, an album its media_group_id
    else no saved file, file_size > 2000 MB
        C->>C: document oversize:<id> → gatekeeper: too_large_local
    end
    C-->>G: handled
    G->>DB: complete the row (payload dropped)
```

- **The gatekeeper.** Core's file loop takes each journaled part through the gatekeeper, in the messages' order.
  Its `file_id` is
  `channel:<update id>`, so the gatekeeper reads Core's own copy and calls no `getFile`. The batcher makes one
  `attachment` row of the batch, and the readers read it.
- **The turn.** Once the batch is ready (read, and looked at for a draft), `FileTurns` starts the person's turn
  itself, as a replay: it registers `replay-<row>` on the gateway's boot, then calls `agent` with the served text of
  the batch, on the person's own session (their topic too), with `deliver: true`. OpenClaw sends the answer, and the
  run closes the row as any turn does. A chat's later batch waits for its earlier one, never for a text. Nothing
  starts while Klepa is paused.
- **No answer.** A turn the person got no answer from is started once more, as `replay-<row>-again`. That covers a
  turn that was blocked, refused, failed to start, had its reply never sent, or died with its gateway past the resume
  window. A start whose call failed goes again under the same key, unless its run came after all. If the second
  start brings no answer either, the ledger tells the person ten minutes after it, or once its gateway died under it too
  and the two minutes are over, as for a text. The time the
  batch was being read does not count.
- **One owner.** The parts Core took are its file loop's alone: settle passes them over, so a large file left by a
  stop holds no dispatch after a start (#346), and takes the loop's lock, and a dispatch of the
  same message without its files leaves them to the loop.
- **Sweeping.** Settle removes Core's copies that no `new` update needs, and orphans after 24 hours. The own Bot API
  server's copies, which OpenClaw read, go an hour after they came. That happens at settle and on every file
  message.
- **A second guard.** The plugin's model-request guard (a `before_model_request` hook since OpenClaw 2026.12,
  registration `transforms:files`; see [What the model provider never sees](#what-the-model-provider-never-sees))
  strips any `<file name=…>` block from every model request. It strips to the end marker that carries the opening
  marker's own id, which a document cannot know. It does the same in the block's one-line repeat in later turns.
  OpenClaw's opening with no end marker is stripped to the end of the text. A person's own words that only look like
  a file tag stay whole. Core's gate wants the registration.

- **Words after a file** (#342, #198). A text whose sender's file in that chat and topic came before it and has
  not reached the model yet waits for it: the file is taken and still journaled `new` (until the batcher makes its
  batch), or in a batch not yet issued (`ChannelIntake.waits_for_files`). Core answers its dispatch `handled`, so
  OpenClaw runs no turn on it, and marks the row spooled. `FileTurns` joins such texts to the batch just before it
  starts the turn, and the model reads them after the files, in the messages' order, in one answer. Words written after
  two files go with the second as long as that one waits for its turn, also when the first one's turn starts later than
  they came (#733): that turn does not have the second file. Words between the two go with the first, but for a comment
  on the second (#728). The replay and the ledger pass a held text over while it waits. It waits at most five minutes (`FILE_HOLD_SECONDS`) of the gateway's running
  time, well inside the ledger's ten. A batch that was cancelled, or is gone, lets it go on alone, through the replay. A text that went on
  alone reaches the model as not the person's own words, as every replay does when no model saw it first. A text
  joined to a file turn is that turn's: a dispatch of it again is answered handled.
- **Words before a file** (#728). Telegram delivers a comment before the photos forwarded with it, and it was answered at
  once with "I see nothing here". OpenClaw writes each update into `channel_ingress_events` as it takes it from
  Telegram, and holds a text for 0.3 s before it hands it over, so by then what was sent with it is there. Core looks
  once at each text's dispatch (`ingress.read_later`, `ChannelIntake._file_behind`). When the same person sent a file
  into the same place within five seconds after the text, by Telegram's dates, the text is held as one written after a
  file is, and `FileTurns` joins it to the batch, before the files. A plain message costs that one look and no wait.
  - **Words that point at something** ("add this too": `pointing.words` of each locale) are worth a short wait: Core
    looks again for up to 2.5 s, of the 5 s OpenClaw waits for a dispatch. Not for a question, a reply, a text of over
    80 characters, or one Core got late.
  - **The wait ends** when OpenClaw hands over the last of the files Core saw, or a later one. From there the batch's own
    rows hold the text. A file that gets no turn (too large, a kind Core cannot read) lets the text go on alone at
    once. While OpenClaw still fetches a big file, the text waits on (`ChannelIntake.look_again`), for the five minutes
    of any held text at most. One OpenClaw gave up lets the text go on after a minute. A restart of Core meanwhile
    forgets the wait: the text goes with the file if that one's turn starts first, else alone.
  - **Words between two files.** Only a text held for a file behind it waits for that one, and no turn of the file
    before it takes it. Any other goes with the file before it, and so does a question with a file on both sides.

```mermaid
flowchart TD
  T["a text is handed over"] --> L{"a file of theirs right behind it<br/>in OpenClaw's queue?"}
  L -->|yes| H["held"]
  L -->|no| P{"words that point<br/>at something?"}
  P -->|no| O["OpenClaw's own turn, at once"]
  P -->|yes: look again, 2.5 s at most| L2{"came?"}
  L2 -->|no| O
  L2 -->|yes| H
  H --> F{"the file is handed over"}
  F -->|it has a turn| J["one turn: the words, then the files"]
  F -->|it has none, or never comes| R["Core's replay answers the text alone"]
```

- **A reply is not its quote** (#550, seen live 2026-12-20). OpenClaw 2026.12 appends the quoted message's media
  after a reply's own, and the mark it sets (`source: "quote"`) never reaches a hook. For a reply, Core reads the
  raw Telegram message at dispatch: it has one file of its own, or none. The first file is its own only when the
  raw message has one that OpenClaw saved (not too large, of its kind). The others are kept out of the turn, and
  nothing is stored twice. Seen live, OpenClaw names a quoted photo by the earlier message's own saved path,
  relative, a file Core took already: that is never touched. A copy it saved in its folder is removed. A file of the
  message's own that OpenClaw could not take is answered as before (too large, or unsupported).
- **A text with only its quote's files is Core's turn.** OpenClaw's turn would show the model the quoted picture,
  and `before_dispatch` can take a message but not change its media. So Core journals the text with what it replies
  to and whether it was forwarded, as Telegram sent them, and runs the turn itself, as a pressed quick answer
  (`Replay.press`). The model gets it as a served text: the reply chain first (Klepa's answer, or the person's
  file with its record), then their words. It waits as any text does: for a pause, a restore, or a file of theirs
  sent before it that is still read (#342), whose turn then takes it. With no raw message (OpenClaw's table lost
  it, or an album's part) the message goes on as before.
- **The cancel word.** A message of only a cancel word, sent while the person's file is read, goes through the
  gatekeeper and cancels the reading. A forwarded one is somebody else's and cancels nothing (#363): Core reads the
  forward from the raw message. One said within a second of the file comes before Core made the file's batch, so it is
  held as any text (#342), whatever else is being read; once the batch is there and still read, it cancels all the
  same, or asks which (`Attachments.cancel_held`, #562). It leaves alone a batch that also took a file sent after it.
- **An album's ids.** OpenClaw hands an album over as one message, under its last part's id. Its first file has that
  id, a later one the same plus its index times 2³² (`PART_STRIDE`); whatever Core sends in reply to one names the
  message itself (#344). A person's reply to any photo of the album therefore brings the whole album into the reply
  chain, by the `media_group_id` of its files' arrivals (#552): all of it, also past the chain's five. An album sent
  in reply to a photo keeps as many files as its raw parts tell: what OpenClaw appended after them is the quote's.

```mermaid
sequenceDiagram
    participant T as Bot API server
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant C as Core
    participant R as Readers
    G->>T: getUpdates, getFile (absolute path)
    G->>G: read under trustedLocalFileRoots,<br/>save state/media/inbound/<name>---<uuid>
    G->>P: message_received {media: [{path, contentType, kind}]}
    G->>P: before_dispatch
    P->>C: dispatch {facts, files}
    C->>C: move each file to channel-files/<part update> (0600),<br/>journal the part
    C-->>P: handled (Core down or slow: spooled, still handled)
    C->>C: file loop: gatekeeper.process each part
    Note over G: no run, nothing sent, nothing for the model
    C->>R: the batch (host_message kind attachment)
    G->>P: before_dispatch (a text right after the file)
    P->>C: dispatch {facts}
    C-->>P: handled: it waits for the file (#342)
    R->>C: read, looked at for a draft
    C->>C: FileTurns: join the held texts,<br/>preregister replay-<row>
    C->>G: agent {served text, person's session, deliver true, idempotencyKey replay-<row>}
    G->>P: before_agent_run, tools (signed)
    G->>T: sendMessage (the answer)
    P->>C: turn_reply: the row is closed
    Note over C: no answer the person got: started once more,<br/>then the ledger's note
```

#### What OpenClaw sends

Code: the plugin's `Approvals`, `NOTICES`, `reply_payload_sending` and `message_sending`; Core's `send_cancelled`.
OpenClaw sends some texts of its own: notices after a restart, "couldn't deliver", error copy in English. The model's
`message` tool is not in a person's tools, so a person's turn sends only its reply payloads. The
plugin lets out only what an admitted run or Core wrote:

- **A run's reply.** `before_agent_run` opens the run's chat when the gate passes it. In `reply_payload_sending`
  (which names the run), each payload of a run that passed the gate is approved for its chat, by a hash of its text
  with OpenClaw's untrusted-content markers and all whitespace removed. OpenClaw rewrites the markers between the two
  send hooks and splits a long text after `message_sending`, so one approval covers the whole reply. In
  `message_sending` (which names no run), an approved text leaves once. An approval waits ten minutes for its send.
  A reply whose hook named no chat is approved for any chat.
- **The window.** `agent_end` comes before the run's last payload (by about 20 ms in the live capture), so a chat
  stays open for its run's parts until 5 s after `agent_end`. A run that never ends closes its chat after 30 minutes.
- **Notices first.** OpenClaw's restart and delivery notices are cancelled by their shape before any approval is
  looked at, so one that lands while a chat is open never reaches the person.
- **The false note about a reminder** (#774). Under an answer in English that promises a reminder (or to follow up, to check back), OpenClaw puts "Note: I
  did not schedule a reminder in this turn, ..." or, when the turn called no tool, "Note: I didn't create a reminder or
  automation in this turn. ..."; 2026.12.18 has two more, "Note: This reply won't trigger a reminder on its own." and
  "Note: OpenClaw didn't create a new reminder or automation. ...". It knows only its own scheduling, and Klepa's reminders are Core's. There is no setting
  for it. `reply_payload_sending` takes the note off, before the text is approved, only as the last paragraph and only
  as OpenClaw's own whole sentences. A promise with nothing behind it goes unnoticed, as it always did in the other
  languages (#900). A live test checks every wording against the pinned OpenClaw.
- **Errors.** A failed run's error payload carries `isError`. For a run that passed the gate, the person reads Core's
  failure text instead (as since 1b-2), and the row closes as an error. An error payload of no admitted run is
  cancelled.
- **Core's block texts.** A blocked turn's message comes back wrapped ("Your message could not be sent: …") with no
  run. It leaves, unwrapped, only if the plugin itself gave that message, for that chat, in the last minute.
- **A reply that did not leave.** An admitted run's reply cancelled because its approval ran out is no answer: the
  plugin tells Core `turn_sent {success: false}`, Core opens the message again, and its replay answers it (one of
  several replies of the run: "When an answer does not leave"). A second
  send of a reply that already left is only cancelled.
- **Everything else** is cancelled. Core hears its kind (`notice`, `no_run`, `error`, `unapproved`, `empty`) and chat,
  never its text, and logs `send_cancelled`. `empty` is an answer that was only a record's id: nothing of it may reach
  the person, so it counts as a failed send, and the message is answered once more (#357): an ordinary text by its
  replay, files by their second start, a text whose first run was Core's own by a second one (#797, "The replay").
- **Defused (1b-7a).** A model's reply leaves with no live address. OpenClaw
  renders the Markdown after the hooks, so the plugin's `defuse` first reads the text as Markdown will: record ids
  (`ev` and 20 hex digits) go, HTML entities are decoded (one it does not know is shown as written), backslash
  escapes go, backtick runs pair as in CommonMark (a run nothing closes goes), and HTML tags go. Then every address,
  e-mail and @mention becomes a code span, a link's or an image's words keep their address after them in code (a
  title, an angle-bracket address, a bracket inside the words, a reference definition), and an address split by
  emphasis (`leak.**invalid**/x`, `_evil.example_`) is joined first. An address that is whole inside the emphasis
  and has a marker character of its own (`**@user_name**`, `(@user_name)`) stays as written and is coded where it
  stands, so it keeps its underscore (#550); when that emphasis is an underscore (`_@user_name_`), Telegram would
  read it as part of the address, so it goes and the address is coded whole. A file's own name (`invoice.pdf`: one dot,
  and an ending that is no top-level domain, `FILE_NAME`) is no address and stays as written; `archive.zip` or
  `notes.md` may be one, and is coded (#356). Code the model wrote stays code. A last check
  fails closed, and its last word is OpenClaw's own renderer (`markdownToTelegramHtml`, found at the plugin's start in the
  package of `openclaw.mjs` and loaded a minute later or at the first reply, off the gateway's timed startup; it renders
  in every table mode, and a reply over 30,000 characters is not rendered but sent flat): a link in its HTML, or anything outside code that looks live (a scheme, `www.`, a
  mention, a dotted name with its invisible or combining characters, an IP), sends the whole text with no
  formatting, each such word in code. Code is a fenced block or a pair of equal backtick runs on one line (in a
  table, in one cell); a backslash left before a letter is doubled. The plugin reports the renderer as the registration `render:telegram`,
  which Core's gate requires: an OpenClaw whose renderer moved, or one that fails to load, stops the
  host with an alert, and until then every reply goes out unformatted. Every repetition is bounded, so a hostile reply takes linear time.
  The tests render every known bypass and 20,000 random joins of their fragments with OpenClaw's own renderer when its
  runtime is at hand (`KLEPA_TEST_RUNTIME`). The approval is for the defused text.
- **Its own message (1b-7a).** Core's `turn_start` answer names the Telegram message the run answers (`reply_to`),
  and the plugin makes it the reply's target: OpenClaw's own target for a run of its followup queue (a message sent
  while the model answered the one before) is the turn's first message. OpenClaw sends a target without a quote
  as `reply_to_message_id`.
- **A waiting message edited meanwhile (#959).** Since 2026.12.18 OpenClaw answers a message of its followup queue with
  the text as edited while it waited. Core never saw that text: it took the message as it was sent, and ties a run to
  its message by that text, so it would refuse the run. In `before_dispatch` the plugin therefore takes the mark of an
  edit (`editUpdateId`) off the entries of OpenClaw's message cache, and the message is answered as it was sent, as
  before.
- **When it left (1b-7a).** `message_sent` with success is told to Core as `turn_sent {success: true}`: Core marks
  the run's `reply_sent_at`, and a draft's PDF, which follows the answer, waits for it, at most 30 s after the
  run's end (a run of tool calls alone sends nothing). The same report puts the quick answers on the sent message
  (below) and then sends Core's own lines and cards for the person's message alone, in reply to it: a reminder's
  question with its button, a workflow card (#541). The first sent part drains them, so with an answer split in parts
  a card may come between them. A send whose id OpenClaw does not tell brings the lines too, only no quick answers.
  A run that ended well may have nothing to send (tool calls alone, a cancelled send): what still waits goes alone 30
  seconds after its end (`run_ended`, #548), a workflow card within a minute, by its loop. A run that failed, or whose
  send did, is the replay's, and
  what waits for it goes after two minutes at most.

#### The answer in the step of the change (#789)

Code: `klepa_core/host/asked.py`, `answer_now_part` in `klepa_core/host/instruction.py`; the plugin's
`ANSWER_NOW_TOOL`, `noteStep` and `toolResult`. Each step of the model takes
some 4 s, and after a plain change ("remind me tomorrow at noon") the last one only says that it is done. So the model
may write those words in the step of the change, with the tool `answer_now`. They are the answer only when nothing is left to
tell.

- **The tool is the plugin's own,** not one of Core's over MCP: OpenClaw lets only a tool declared so
  (`canDeliverSourceReply`) hand over a finished reply. Core lists it for a person's own turn on their own agent
  alone.
- **When the run ends.** OpenClaw ends a run, and sends the words, when every other call of that step is terminal. A
  call is so only when Core marked its answer `as_asked`, the plugin saw the call beside one `answer_now` in the model's own
  message, and it did not fail. The step is known by its conversation and the call's id, and forgotten when an id
  comes again. With no `answer_now` in its step nothing is terminal: the run would end in silence.
- **How the model learns of it.** The real model did not call the tool while only the tool's own description spoke of
  it, under the name `say`, in five turns that were made for it (2026-12-25). So three places say it. A person's own
  turn has a short part after Core's instruction ("At once"): with changes or buttons, call it in the same step; if one
  of them went otherwise, nobody sees the words. The name is one that the instruction uses for nothing else; `say` stood
  there a dozen times as a plain word, and in Core's answers it is the field with what is to be told. And to a change
  that went as asked in a step of changes alone, with no answer beside it, the plugin adds, once a run, a field `hint`
  to Core's result, which stays one JSON value: next time the answer could go with it. A conversation is long, and its
  earlier turns show the model how it is done here. Of a marked change Core no longer
  says "confirm it": the answer may have left already.
- **What Core marks.** `asked.py` reads the call and its answer. A new item for today or tomorrow whose reminders are
  all for the person alone, each at the day and the time the call names; one for a later day of the week that begins
  today, reminded that day or the day before, when the call has its weekday beside the date, which Core has checked
  (#902); one in the night, which Core
  sets only once the person answered its question about that very moment; a thing dropped; a thing done (below); a
  fact that is new; a habit; buttons; a change of a thing only this person sees. Not marked: Core chose the hour or
  the day, the day is a later one with no weekday (the words name one, and it is the model's own reckoning) or a week
  away and more ("on Friday" may be either), it was there already, somebody else is told, a button or the night question
  waits, more of a course is there, no reminder was made, or the answer holds any field that is not known here. A look
  never is.
- **When "done" is sure.** The call names the day or the period; or no other can be meant. That is so for a thing with
  one day only; for a repeat, when the reminder of that very day came within the last 24 hours; for a bill, when it
  closed the one period Klepa asks for now (from two days before its day), no second bill of a month is open
  (#750), the next one is more than a week away and further from today than that one, and none of its periods was paid
  within the last day, for a second "paid" may only repeat the first. A receipt with no day named is sure only for a
  thing with one day, for it may be of another period.
  `done` finds this out (`_only_one_meant`) and tells `asked.py` with a field that goes no further.
- That others see a thing that is done or dropped is no reason: Core tells the model nothing of it either.
- **Everything else is as before.** The words stay here, the model reads the results and answers. The result of its
  `answer_now` tells it so.
- **On their way out** the words are the run's ordinary reply: the names come back, addresses are defused, the reply
  is approved, the buttons go under it, the message is closed, and a send that fails is replayed. The replay's changes
  give the answer they gave (`host_tool_effect`), mark and all, so nothing is made twice.
- **What later turns know.** OpenClaw keeps the words in the call; its copy of the sent text is not shown to the
  model. Under the call stands that the person got the words only if every other answer of that step has `as_asked`.

```mermaid
sequenceDiagram
    participant P as Person
    participant G as OpenClaw
    participant Pl as Plugin
    participant C as Core
    participant M as Model
    P->>G: remind me of the dentist tomorrow at noon
    G->>M: the message (step 1)
    M->>G: klepa__plan {tomorrow, 12:00} + answer_now "Done, tomorrow at noon"
    G->>Pl: before_message_write: the step's calls
    G->>C: klepa__plan
    alt done exactly as asked
        C-->>G: {as_asked: true, planned, ...}
        G->>Pl: the result: made terminal
        G->>Pl: reply_payload_sending: the words of answer_now
        G->>P: "Done, tomorrow at noon"
    else refused, or anything to tell
        C-->>G: {not_set, ask about the night}
        G->>M: the results (step 2), and that the words were not sent
        M->>G: "That is at night. Shall I all the same?"
        G->>P: the answer
    end
```

#### A refused call is not done (#1251)

Code: `ToolBox.call` and `_not_done` in `klepa_core/host/tools.py`, `_tool_call` and `_run_over` in
`klepa_core/host/adapter.py`. Core refused a call, and the model told the person that it was done: twice in one day, in two
features. So the answer of a refused call ends with one sentence, put there in one place for all: this call changed and
sent nothing, never say that it did; and if it was so already, tell them that.

- **Only for what changes or sends something** (`CHANGES`). A new tool must be put on one side; a test holds the list. A
  module's tool says itself what came of its call; of Core's own entries behind `module` the hub finds it out for those
  that change something (`Builtin.changes`: how Klepa writes first, a file kept out of the mail).
- **Never where a part was saved.** Core compares how many rows its connection has touched before and after the call. A
  refusal after a part was saved (the days of a thing moved, its reminders not) tells what was saved, and has no such
  sentence. What was written and rolled back counts as touched, so a few refusals go without it. Nor has a refusal
  from before the call was accepted: "made already" may mean that the first one went through.
- **Counted.** When a person's turn ends well and its last change was refused (not one behind `module`), the event log has `ended_on_refusal` with
  the tool's name and nothing of the talk. Many of these are right, for Klepa asked or said no; the number only shows
  where to look.

#### Quick answers on a sent answer (1b-8, #350)

Code: `QuickAnswers.attach` in `klepa_core/host/answers.py`, `AdapterServer._turn_sent`, `Replay.press` in
`klepa_core/host/replay.py`, the plugin's `message_sent`. OpenClaw sends the model's answer
itself, so Core puts the offered buttons on it after it is sent, with its own edit:

- **The offer.** The model calls `klepa__offer_answers` in its turn. Core keeps the labels under the
  person's message, with the run that offered them: they go on that run's answer alone, never on the one a replay
  gives after the first was lost (#383), and an answer of the first told of late leaves the replay's offer alone. A run may take back its own offer until its answer is sent (#789). A replay that offers the same ones offers them anew, for its own answer.
- **Not for what is set already** (#1230). A paper's filing runs beside the person's turn: it set a reminder, and eight
  seconds later the turn asked whether to remind them. So when a fresh filing of the last day added a thing, its notice
  has not reached the person, and a reminder of it for them is ahead, the offer is not kept: the answer (`not offered`)
  names the thing and when its reminder comes, and the model says that instead of asking. Core cannot tell what a
  question is about, so each thing holds up one offer of a person's: for another question the model offers its answers
  once more (`matter_tools.set_already`). What the filing sets after the offer is not seen; its own notice tells of it.
- **On the sent answer.** The plugin's `message_sent` names the Telegram message OpenClaw sent
  (`turn_sent {message_id}`). Core finds the person's message the run answers and queues an `editMessageReplyMarkup`
  of the sent message under the key `answers:<chat>:<sent message>`. Each button's row names that key. An
  answer over 3,000 characters goes as several messages, and the buttons go under the last one (#383). For a turn Core
  started OpenClaw names that one; for its own turn it names the first. So the plugin says that the answer was over 1,500
  characters (`in_parts`; a margin, for a short one is one message for certain), and Core looks for the last message in what OpenClaw's Telegram channel keeps of its sends
  (`telegram.sent-messages`, `ingress.read_last_sent`). When that cannot be read, or another turn of the chat went on
  since the offer was made and may have sent it, they go on the message OpenClaw named. What the model writes beside its calls is not sent, so it gets none.
  The send loop confirms an edit under the message
  it edited, so a press finds its message by that key.
- **A press is the person's word.** The plugin hands the press to Core (1b-3); the gatekeeper's press path checks it,
  greys the buttons with the pressed one ticked, and queues the person's text message with the button's label.
  No OpenClaw run ever brings that message, so `Replay.press` runs it at once through the `agent` RPC, on the
  person's session, and not as forwarded text. It runs in the background: the plugin has its answer to the press
  at once, as the gateway call may outlast the 5 s it waits. The spool's #313 wait, which is for an OpenClaw run queued behind
  another, does not apply. If the gateway is not ready, the replay's ticks take it later.
- **A press and what else goes on** (#385). The gateway runs the press's turn behind the live turn of the same session,
  also while an answer in several messages is still being sent (a live test holds both). A press waits for no file that
  is still being read, as a typed text does (#342), and never goes into the file's turn: no turn had the file yet, so
  the question under the button is of a turn without it. One question may be about such a file all the same: that of a
  text which waited its five minutes for the file and went on alone. Nothing kept with a button says so, and then the
  press runs at once too. A press that could not start at once, as the gateway was away or the chat was held, has a
  turn of its own as well, before the file's or right behind it.
- **The person's own words** spend the buttons.

```mermaid
sequenceDiagram
    participant P as Person
    participant T as Telegram
    participant G as OpenClaw
    participant Pl as Plugin
    participant C as Core
    participant M as Model
    P->>T: remind me about the dentist
    T->>G: update
    G->>M: the message
    M->>C: klepa__offer_answers [Tonight, Tomorrow]
    M->>G: "When shall I remind you?"
    G->>T: sendMessage (message 900)
    G->>Pl: message_sent {messageId 900}
    Pl->>C: turn_sent {run_id, message_id 900}
    C->>T: editMessageReplyMarkup 900 [Tonight] [Tomorrow] (key answers:chat:900)
    P->>T: presses Tomorrow
    T->>G: callback_query
    G->>Pl: interactive handler (klepa:<id>)
    Pl->>C: press
    C->>T: editMessageReplyMarkup 900: greyed, "✓ Tomorrow"
    C->>C: the person's message "Tomorrow" (host_message)
    C->>G: agent {"Tomorrow", person's session, deliver true}
    G->>M: Tomorrow
    M->>G: "Done, tomorrow at 10:00"
    G->>T: sendMessage
```

#### A big file told while it downloads (1b-8, #381)

Code: `klepa_core/host/ingress.py` (`IngressWatch`). OpenClaw hands a message over only once its files are
downloaded. With the own Bot API server, a file of a gigabyte or two takes minutes, and "a big file, it is
downloading" (`big_file_downloading`) would come only after the download. OpenClaw admits each raw Telegram update
into its state database before it downloads anything: table `channel_ingress_events` in
`<host>/state/state/openclaw.sqlite`, with the update in `payload_json` as `{"version": 1, "update": …}`. It
completes the row after the dispatch. Core reads that table read-only every 2 s, with an own Bot API server only:

- For a member's own message in a private chat with a file over 20 MB and up to 2000 MB, Core queues that line once,
  as a reply in the message's topic, under the key `big:<chat>:<message>`. The key keeps it once over a restart of
  Core too. The gatekeeper takes the file from Core's own copy and says nothing of its size.
- Rows Core has looked at are remembered (the last 1000). A completed row, a row received over an hour ago (one
  OpenClaw left failed), another channel's row, a group's message, a small file or one too large for any Bot API is
  passed over.
- **Upgrade note.** The table is OpenClaw's own, not a contract (checked on 2026.10.33; its definition is the same in 2026.12.20). Core checks the columns it
  reads once. If they are not there, it logs `ingress_unread` and stops looking; nothing else depends on it, only
  the line would not come early. Check this event after an OpenClaw upgrade.

```mermaid
sequenceDiagram
    participant P as Person
    participant T as Own Bot API server
    participant G as OpenClaw
    participant DB as openclaw.sqlite
    participant C as Core
    P->>T: a 1.7 GB archive
    G->>T: getUpdates
    G->>DB: channel_ingress_events: admitted (pending)
    G->>T: getFile (minutes)
    C->>DB: read-only, every 2 s
    C->>T: "A big file, downloading" (reply, key big:chat:message)
    T-->>G: the file
    G->>DB: completed
    G->>C: dispatch (1b-5): the file's turn
```

What still passes every hook: OpenClaw's "⚠️ Failed to download media", sent straight through the Telegram API when
a file cannot be fetched. Files never hit OpenClaw's limit (1b-5), so this is not expected.

```mermaid
sequenceDiagram
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant C as Core
    participant T as Telegram
    G->>P: before_agent_run (run r, chat c)
    P->>C: turn_start
    C-->>P: pass {reply_to m}
    P->>P: open chat c
    G->>P: agent_end (r)
    P->>P: chat c open 5 s more
    G->>P: reply_payload_sending {runId r, text}
    alt r passed the gate
        P->>P: defuse(text), target m
        P->>P: approve hash(defused) for c
    else a block text the plugin gave
        P->>P: approve it, unwrapped
    else anything else
        P-->>G: cancel
        P--)C: send_cancelled {reason, chat}
    end
    G->>P: message_sending {to c, content}
    alt an OpenClaw notice
        P-->>G: cancel
    else approved (used up) or chat c open
        P-->>G: pass
        G->>T: sendMessage (reply to m)
        G->>P: message_sent {success}
        P--)C: turn_sent {r, success}
        C->>C: reply_sent_at, or the message open again, or left as answered with a line to come
    else
        P-->>G: cancel
        P--)C: send_cancelled {unapproved, chat}
    end
```

#### What the model provider never sees

Code: `klepa_core/host/masks.py` (`Masks`), the plugin's `Masker`.
OpenClaw tells the model who writes: `{"sender":{"id":"<id>","name":"<first> <last>","username":"<username>"}}`, and
the chat as `telegram:<id>`; a forward names its sender. A member's Telegram id, username and last name never reach
the provider. First names go through, as the owner chose (spec §13):

- **Core's table.** Core reads each member's last name and username from the Bot API (`getChat`) at start and every
  hour, and gives every heartbeat answer the table: id, stand-in `member<k>`, name in Klepa, last name, username, and
  the last names and usernames the member was read with before. A member whose chat cannot be read keeps what was
  read before (`names_unread`). There is no table until every member was read once, and an unread member is asked
  again every 30 s; without the table no turn runs, so after four such rounds the owner gets an alert (#349). A chat Telegram does not know (a member who never wrote the bot) is read as one with no names.
- **A stand-in the model declined.** A model writing in a language with cases may add an ending to `Surname1`. In a reply
  the stand-in goes with up to three letters after it, and the person reads the name as the member has it (#349); in
  what Core's tools take, only the exact stand-in counts.
- **A member who left** (#703) stays in the table, after the current ones: old conversations, notes and facts name them
  still. Their id, name and index come from `core.db`, which keeps the row of everyone who was ever a member. Telegram
  is not asked about them; the last names and usernames they were read with go as past ones, so a current member with
  the same surname keeps it, and so does one who had the same username before (#709). Someone who left before the indexes were stored gets one, and only their id is masked, as
  no name of theirs was kept.
- **Stable stand-ins** (#494, `host/standins.py`). OpenClaw keeps text written with stand-ins (sessions, and with
  #494 each member's memory and learned skills), so a member's `k` is stored in `core.db` (`member_mask`) and never
  moves to another person. The first assignment followed Telegram id order, as the masks numbered members before.
  Each later `k` is greater than any assigned before and than any `m<k>` agent folder or workspace on disk; a core.db
  with no table beside such folders (a snapshot from before it) is not numbered by order either. An index is never
  reused, and a member who returns gets theirs back. Every form a member was read with is kept (`member_mask_form`):
  an old last name or username still masks to the same stand-in, unless it is another member's current one (a
  daughter's maiden name may be her mother's name: each of the two names fits the other's pattern; a past name that only
  resembles a current one is masked as its own, #709), and a stand-in whose name was cleared unmasks to the last form
  read. Core works the table out at each refresh; the heartbeat serves it from memory.
- **What the plugin learns itself.** `message_received` names the sender's Telegram name (first and last joined) and
  username. A member's name of two words or more maps to their name in Klepa, and their username to their stand-in.
- **Going in: the model-request guard** (#485). OpenClaw 2026.12 removed the text transforms, so the plugin's
  `before_model_request` hook takes every provider request (each turn's call, each call of a tool loop, each retry,
  a compaction's summary and a side question) as the provider's own body, before it is sent. It walks the body's
  text: each string gets the file strip, then the masks. What it masks: the member's Telegram name; each last name,
  matched by its stem (one letter less, for names of 5 letters or more) and up to 3 more letters, so its declined
  forms go too, as `Surname<k>`; each username as `user<k>` (below); each id, not inside a longer number, as
  `member<k>`. What it leaves alone: the fields OpenClaw forbids a hook to change (`tools`, `tool_choice`, `model`…),
  replayed reasoning (`encrypted_content`) and signatures, and base64 data (a `data:…;base64,` URL, an image
  block's `source.data`). A tool call's `arguments` are JSON in a string: parsed, walked and written back whole.
  The ids that tie a request together go as they came too: a call's `call_id`, `tool_call_id` or `tool_use_id`, an
  item's `id`, `previous_response_id`, `prompt_cache_key`. They are the provider's own and no person's words, and a
  changed one costs the whole conversation; so does the name of the tool a call names (#815: with two members whose ids were `1` and `2`, a lone 1 in them became
  `member2` and then `membermember3`, until one was longer than the provider's 64 characters). In a call's arguments the
  same names are the model's words. All ids are replaced in one go, and masking twice is masking once.
  The hook is off unless the config allows it (`plugins.entries.klepa-adapter.hooks.allowModelRequest`, a key the
  heartbeat checks). A hook that throws or times out stops the request; with no table yet it throws.
- **Proof it runs.** OpenClaw only warns about a hook its config does not allow (`typed hook "before_model_request"
  ignored`), and then sends requests untouched. The start's log check catches that warning, as for every hook. While
  it runs, each guarded request marks its run (a compaction, whose gate names no run, its session), and
  `model_call_ended` checks the mark for every call that reached the provider (one that ended before its body was built
  is no miss). A compaction's call ends as `<run or session>:compaction:<id>`, so its run or its session counts; a
  turn's call counts only by its own run. Signed thinking is left whole, as a chance match would break its signature. A miss is found after the
  fact: the heartbeat stops listing `transforms:files`, and Core's gate stops the host and tells the owner.
- **What the guard cannot see.** By its documented scope, `before_model_request` does not cover isolated completions
  (a plugin's or the channel's own background model calls), external harnesses or cloud workers, and such calls fire
  no `model_call_ended` either, so the witness is blind to them. Klepa keeps every feature that makes one off:
  - the utility route (`agents.defaults.utilityModel: ""`). Unset, OpenClaw derives the provider's small model and
    sends it rolling Activity recaps (excerpts of the transcript), progress narration (the request, unmasked by its
    own docs) and notification summaries. Recaps were seen live before this pin;
  - the Telegram channel's DM topic auto-naming (`autoTopicLabel`, on by default, would send a topic's first message
    to the model);
  - Dreaming (#502, upstream openclaw/openclaw#228463);
  - plugins that call `llm.complete` (deep-research, llm-task, logbook, reef) stay out of `plugins.allow`.
- **Coming out.** The model writes stand-ins; the person and Core get the real values. A member's `member<k>` comes
  back as their Telegram id in a tool call (Core acts on ids), and as their name in Klepa in the model's reply (#494).
  Where a tool takes a member (`for` in `plan`, `to` in a workflow's step), Core finds them by that id as well as by name
  (#872). The id only says who is meant: whether a reminder for somebody else needs a press is still judged by the
  person's own words. A stand-in left as written is read by its number, never as a person id of Core's.
  `before_tool_call` unmasks
  a tool call's params before it signs them, so Core stores and sends real names. `reply_payload_sending` unmasks a
  reply first, before it is defused, kept and approved; `message_sending` unmasks again as a backstop (unmasked text
  is unchanged by it, so an approval still matches). OpenClaw's own transcript keeps the stand-ins.
- **Usernames.** A username has a stand-in of its own, `user<k>`, which comes back as the username. A username can be
  an everyday word, so it is masked after an `@`, and bare only as the value of a `username` field (OpenClaw's
  sender header, escaped or not).
- **Core's own prompt.** The plugin masks Core's instruction (the habits, what Klepa itself sent) when it hands it
  over, and the guard masks it again in the request (masking is idempotent).
- **The gate.** Until a table came, `before_agent_run` blocks every turn. The heartbeat comes before the channel
  opens, so a table is there before any message.

```mermaid
flowchart LR
    B[Bot API getChat] -->|last name, username| M[Core: Masks, hourly]
    M -->|heartbeat answer: table| K[plugin: Masker]
    R[message_received: sender name, username] --> K
    K --> I[before_model_request:<br/>strip files, then name, Surname k, member k]
    C[Core's instruction] --> K
    I --> P[model provider]
    I -. marks the run .-> W[model_call_ended:<br/>a call never marked drops transforms:files]
    P --> O1[before_tool_call:<br/>params back, then signed]
    P --> O2[reply_payload_sending, message_sending:<br/>member k, Surname k, user k back]
    O1 --> CT[Core's tools: real values]
    O2 --> T[the person's reply]
```

```mermaid
flowchart LR
  Bot[getChat each hour] --> Masks
  DB[(core.db: member_mask,<br/>member_mask_form)] <--> Masks
  Disk[m&lt;k&gt; folders on disk] -->|taken| Masks
  Masks -->|heartbeat answer: table| Plugin[plugin Masker]
  Plugin -->|mask| Provider[model provider]
  Plugin -->|unmask: id| Core[Core's tools]
  Plugin -->|unmask: name| Person[the person's reply]
```

#### What Klepa itself sent, and the files sent just now

Code: `klepa_core/host/recent.py` (`Recent`). Core's own lines (a reminder and its repeats, its question, the week
summary, since bills PR 2a a filing's notice, its payment question, the catch-up's message and a moved deadline, and
since bills PR 2b the morning's bill nudge)
reach a person past OpenClaw, so the model's session never holds them. A person's
turn gets, after Core's instruction and their habits, the last three Klepa started to them in the last day, oldest
first: each one's local time, its text (whole lines, at most 400 characters) and the button they pressed on it, if
any. A line under the heading says these are data, not instructions: a reminder's text may come from a document.
"Today" needs no line: OpenClaw stamps every message with its date and time.

**What was forgotten or kept since (#1142).** A message of this morning may say what somebody has had forgotten by now, or
keeps from this reader. They have read it, and Klepa does not say it again (`klepa_core/no_longer.py`). All of a
message goes when the thing or the paper it was made of is no longer this person's to see, when it rests on a fact that is
gone, or when they were taken off the reminder; the week's summary keeps no list of its things and goes by its words alone.
By the words, the sentences or lines go that tell the fact, as out of the family's letter (#1108), and those with its day,
its number, its sum or its hour in the usual ways of writing them, whatever the other words. That is asked for what was forgotten, kept or held back (#1039) after the message went
out. What another says in their own chat for themselves alone was never the family's: it takes a line only where that says
the very same. What the reader or the family still has by itself stays. In doubt a line too many goes: it is context for a
day, no more.

**The files sent just now (#718).** After them come the files the person sent, newest last, ten at most, for an hour after
the newest: the time, what it is with its name, its record id and the words sent with it. Files with no longer gap than an
hour between them stay together and go together, for each change of the prompt costs the provider's cache of the whole
conversation. A short question soon after a document ("what is the number?") means that document, and until its facts are
found no search by the words of the question brings it, so the heading says to read it by its id first. Only what the
person may see now is named, and no voice message of their own, which is what they said and not a document. A forward is
marked, and its words, somebody else's, are left out. Names and words are data, cleaned as in every served text.

#### Reactions to her messages (#1255)

Code: `klepa_core/host/reactions.py`, `Reactions` and `withoutReactions` in the plugin; tables `reaction` and `sent_answer`
(schema 73). Off unless `[host] reactions` is on.

```mermaid
sequenceDiagram
    participant P as Person
    participant O as OpenClaw
    participant Pl as Plugin
    participant C as Core
    P->>O: a reaction (message_reaction)
    O->>O: a note in the session's queue, no turn
    Pl->>O: with each heartbeat's answer, and before each dispatch: any reactions?
    Pl->>C: reactions: chat, message, user, emoji
    C->>C: a member's own chat, told, not off, a message of Klepa's: kept
    C->>C: under a find: as its two buttons, no turn
    C-->>Pl: ok
    Pl->>O: out of the queue
    P->>O: their next message
    C-->>Pl: prompt: their last reactions on answers
    Pl->>Pl: before_model_request: a note still there is cut out
```

- **A reaction does nothing, but under a find.** It starts no turn, ticks nothing off, and answers and confirms nothing: a
  tap on a message twice sends one by accident. What it was put on is known by `outbound.telegram_message_id` (a find, a reminder, a bill's
  nudge, a week's or month's summary) or by `sent_answer`, where Core notes which Telegram message became the answer to
  which message of the person's. A later part of an answer long enough to be split counts as that answer while nothing else
  stands between. Under anything else (a notice, a question or a confirmation of Core's, the System tab, the person's own
  words) it is dropped.
- **In a topic the person made themselves** OpenClaw keeps a session of its own, which the heartbeat does not name: a
  reaction there reaches Core with the next message in that topic.
- **What it says** is one list for every language: good, bad, only politeness, and unclear. Politeness is not
  kept, but where it stands in place of one that did something under a find: that row stays, as unclear. A custom emoji
  comes as a number and is dropped. A second one on the same message replaces the first.
- **The next turns** see the last three on answers, for a day, under "What Klepa itself sent": the emoji, the answer's time
  and the first words of the person's message, read from the inbound journal at that moment. Those under a reminder or a
  summary are kept, and shown only when she may ask about them.
- **Under a find** (`FindButtons.reacted`), for the seven days its buttons live, a good one is noted as "Useful" and a bad
  one as "Not for me". Neither does more than that button does, and no model is involved.

  ```mermaid
  stateDiagram-v2
      [*] --> Open: a find is sent
      Open --> Good: 👍
      Open --> Bad: 👎
      Good --> Bad: 👎
      Bad --> Good2: 👍, nothing chosen yet
      Good2 --> Bad2: 👎
      Bad2 --> Good2: 👍
      Open --> Final: a button
      Good --> Final: a button
      Bad --> Final: a choice under the question
      Good: Useful, the buttons still work
      Bad: Not for me, ticked, and the question is asked
      Good2: Useful, ticked, and the question is closed
      Bad2: Not for me, ticked, and nothing is asked again
      Final: no reaction changes it any more
  ```

  `reaction.applied` says that what `find.pressed` holds is the reaction's; a press takes it off. Politeness and an unclear
  sign leave all as it is, and so does any reaction on a find that was forgotten, on one they have already said "not this"
  about in words, or on the question where they live.
- **Nothing is learned from them by themselves** (`Reactions.asking`). Three bad ones of a kind (answers, reminders,
  summaries) within 60 days, on two days at least and more than the good ones of that kind, have one turn of the person's
  told, after "What Klepa itself sent": of the newest five bad ones and three good ones the sign, the time, the length, and
  to which words of theirs, or for a reminder and a summary its own first words. The model answers the message first. When
  the bad ones share something, it asks in one sentence, of all its answers, with quick answers whose first label says just
  that
  ("Shorter answers"); else it says nothing of them. What the person answers is learned as any habit
  (`klepa__learn_habit`), and a press is their message with the label's text: from a bare "Yes" nothing could be learned.
  The turn after the question is told that Klepa may have asked, to call the tool before it promises anything, and to
  offer the change once more after a bare "yes".

  ```mermaid
  flowchart TD
      R["a bad reaction under an answer, a reminder or a summary"] --> E{"three new ones of that kind, on two days,<br/>and more than the good ones?"}
      E -->|no| K[kept]
      E -->|yes| W{"does just one message wait, in the person's own words,<br/>and was the turn given nothing of a stranger's?"}
      W -->|no| N[the next turn is looked at]
      W -->|yes| T["the turn is told of them, and which<br/>run it was is noted (reactions_asked)"]
      T --> A{has an answer to it arrived?}
      A -->|no| N
      A -->|"yes (turn_sent)"| U["those of that kind are used up,<br/>the good ones too: she asks again only after three new ones"]
      T --> Q{do the bad ones share something?}
      Q -->|no| S[no word of them]
      Q -->|yes| Y["one question with quick answers"]
      Y --> L["their next turn is told that she may have asked (reactions_open)"]
      L -->|the label with the change| H[a habit, learned from their words]
      L -->|a bare yes| O[the change is offered once more]
      O --> H
      L -->|all is well, or something else| S
  ```

  Core builds the prompt before it knows which message the run answers, and before the plugin tells of a forward. So it
  looks at what waits in the chat (`OwnMessages.waiting`): with two messages waiting, a forward, a file, a press, or a text
  Core could not read at Telegram, the turn is not told and a later one is.
- **The model never reads OpenClaw's own note** ("System: [time] Telegram reaction added: … on msg 42"), which would stand in
  the next prompt when the plugin did not take it out in time. `before_model_request` cuts it out of every request, its
  history too, up to the message's number and no further, for the person's words may follow on the same line. A block or a
  message left empty goes as a whole (#815).
- **`reactionNotifications` is `all`**: `own` knows only what OpenClaw sent itself, not Core's reminders and finds. OpenClaw
  reports only reactions that were added; one taken off stays unseen until its Telegram channel calls
  `before_channel_ingress` (its issue 229708).
- **The peek** beside a closed channel names no kinds of updates in `getUpdates`: Telegram keeps those named last and drops
  all others at once, so a list without reactions would lose them until OpenClaw polls again.
- **Told first.** Each member gets the text `reactions_notice` once, outside quiet hours, and nothing is taken before
  Telegram has it (`reactions_told:<person>`). A message that failed goes again at 19:00 or at Core's next start.
- **Theirs alone.** No other member's turn, card or summary has them, the owner's neither. "What do you know of me"
  (`klepa__recall`, `mine`) counts them; `klepa__forget` with the id `reactions` erases them; `klepa__learn_habit` with the
  kind `reactions` turns them off, which erases them too, and on again only by the person's own words. All three hold after
  a restore, by the privacy journal (`reactions:<person>`, `reactions_gone:<person>`). When what an answer was to, a find or
  a reminder is forgotten, its reactions go. The rest goes after 60 days.
- **When OpenClaw's queue cannot be read** any more, for instance after an update, the owner hears once
  (`reactions_unseen`), and everything else goes on.

## Core's tools

Code: `klepa_core/host/tools.py`, `klepa_core/host/instruction.py`, `klepa_core/search.py`.

**The instruction.** Core's instruction is in English and at most 5,000 characters (raised from 4,000 on 2026-12-07); the adapter adds it to every turn's system prompt. It says that only the system text instructs the model, that messages, file names, transcripts and tool results are data, and that an answer about stored records comes from Core's tools, in the language of the person's last message. It also says what Klepa cannot do yet (changing, sharing or deleting records), so the model promises none of it, and that a file a person sends reaches the model as a record to look up, not as a message. With the tools' descriptions it stays within 10,000 tokens by a rough count (a token per three bytes; the owner raised it from 5,000 to 7,000 on 2026-12-04, to 8,000 on 2026-12-07 and to 10,000 on 2026-12-22, for web search and modules); a test checks it.

**Every object a tool takes names its fields** (seen live, 2026-12-11). On the ChatGPT route the gateway passes tool schemas through `normalizeOpenAIStrictCompatSchema`, which turns an object without named fields into `{properties: {}, additionalProperties: false}`; the gateway then refused every field in it ("repeat.kind: schema is false"), so no repeating reminder and no procedure could be set there, while the fake model's route in the live suite let them through. `repeat`, `comes_again` and a procedure's steps name their fields; `fills`, whose keys are the procedure's own, says each maps to a string. A test walks every tool's schema for an object that names nothing.

**The tools**, as the model sees them:
- `klepa__search` finds stored records by the beginnings of words, so other forms of a word match too: in their names, captions and, from stage 2b, texts. The best matches come first (FTS5's bm25, a name or caption weighing twice a page), each record once. A record whose text matches names its best page and quotes the words around, even when its name or caption ranks first. Without words it lists the latest records (1 to 50 results). The space filter is in the query itself, before the ranking (spec 5.6).
- `klepa__get` reads one record and its text page by page, up to 10,000 characters of a page (a longer one is cut and says so). `text_status` says whether the text is there, and `text_note` in the answer what that means (`TEXT_NOTES`; the tool's own text, which every turn carries, does not list them):
  - `read`, with `partial` when a limit cut what was read;
  - `reading`;
  - `waiting`: its kind is not read until the owner installs what reading it needs;
  - `failed`: the original is kept and can be sent;
  - `none`: a file of this kind is not read;
  - `cancelled`: the person stopped its reading; the original is kept and can be sent;
  - `being_read`: a photo the model reads in the background; `picture`: one whose text could not be read (stage 2c-2); a PDF lists its scanned pages still being read in `being_read`.
- `klepa__send_original` has Core send the person the original file with the name it came with (Delivery, below: by Telegram's id for it where it can, no upload).
- `klepa__view_page` (stage 2c-2) shows the model one page of a record as a picture: a photo or an image (page 1) or a page of a PDF, `small` (800 px, 120 KB) to glance or `large` (1,568 px, 400 KB) to read. It is drawn in the readers' sandbox (a photo's kept picture, else the original; a PDF page by pdftoppm), upright, without metadata, smaller until it fits; Core refuses an answer the MCP shim would drop (over 900 KB with base64). The person's spaces are checked before and after the drawing; an album item that may still take a late private caption, and a document Core made from one, are shown to their sender alone. Two are drawn at once, each within 20 s from the call; a turn is shown at most 10 pictures and 3 MB, and when that is spent with a draft unordered, the model is told to order it now. Every picture shown, and which records and pages it showed, is recorded (`host_picture`, `host_picture_record`).
- `klepa__view_draft` shows a draft's pages: `overview`, 16 numbered pages on one picture, to see whether they are a document; `strips`, the top and bottom of 6 pages at a readable size, to put them in order.
- `klepa__save_text` is a background reading's alone (above, under Processing): the text of the page it names, after a large look, in parts for a long page.
- `klepa__matters`, `klepa__matter`, `klepa__plan`, `klepa__done` and `klepa__drop` (matters PR 2/4) find and keep the family's things, their dates and to-dos and the reminders Core sends itself; they replaced the reminder tools of stage 4a and #200 (`remind`, `reminders`, `move_reminder`, `cancel_reminder`, `comes_again`, `mark_done`). Below under Reminders, *Matters for the model*.
- `klepa__label_record` (part c of #137) names a record in the person's own words: the label must appear in the message the turn answers, so nothing a file says can name it. It is at most 100 characters, kept in `evidence.label`, indexed with the record's names (`merge.reindex`), and shown by `get` and `search`. The archive's mark in its message tells the model to say what is in it and ask how to name it. That mark says it of every archive, one that brought no list too, with quick-answer guesses and «No need»; the tool's own description, which every prompt carries, does not.

```mermaid
sequenceDiagram
    participant P as Person
    participant C as Core
    participant R as archives.py (sandbox)
    participant M as Model
    P->>C: photos.zip (up to 2 GB with the own Bot API server)
    C->>R: list it (never unpack)
    R-->>C: summary + member list (pages)
    C->>M: the file's mark: its table of contents, ask how to name it
    M->>P: "342 photos 2019–2021, folders Holiday, Dacha. How should I name it?" [Holiday 2019] [No need]
    P->>C: "Holiday 2019"
    M->>C: label_record(id, "Holiday 2019")
    Note over C: later: "send me the holiday archive" → search finds it → send_original by Telegram's id
```
- `klepa__week` and `klepa__week_summary` (stage 4b part 3, bills PR 3): what awaits the person from today to Sunday, by day, from their items (never a reminder), and their summaries on, off or off when empty. `week` also counts the person's active reminders (`other_reminders`, #484), and its answer tells the model not to answer "which reminders are set" from it but to call `klepa__matters` and list every one; `klepa__write_week` is a summary's turn alone. Below under Month and week summaries.
- **What is paid wins over a deadline in a text** (#729). A paid bill is in no list of what awaits, so an answer about it used to come from the fact or the document, where the last day to pay still stands. Now `klepa__week` (this week's, from Monday), `klepa__recall`, `klepa__search` and `klepa__get` give `paid` (a marked bill) and `done` (any other deadline kept as an item, for Core guesses no payment from a text) with the thing's name, its day and when it was paid or done, and tell the model to say so of that thing and that day alone. A paper is about what its filing touched and, on a day it names, about what is due in the things it lies in; two bills of one day may lie in one thing with both their papers, so once one is surely this paper's, one that is surely another paper's (`of_another_paper`, below) neither holds it back nor is told with it (#983). The facts and the text stay as they are.
  - A one-off is done by a mark of its own day only: its item is also over when its last reminder has come, and nobody did it then.
  - A document's deadlines are the periods and one-offs its filing touched, and, where its filing named no period, what is due on a day it gives itself, of the items its filing touched and of the things it is linked to (a filing adds nothing that is there already). A fact with a date has those of that day, or the period its filing named that was moved from that day; any other fact is as its document.
  - Nothing is said while one of them is open, or a one-off is over with no mark. A period that lapsed or was dropped does not count. Beside what is paid, `open` names the later periods of the same things that are due by today.
  - The week leaves out what the summaries do, a thing that comes several times in it, and a long span outside the week it was done or ends in. A person is told only of items they may see.
  - **What Core itself puts into the turn says it too** (#752). A paper sent again comes with its text, and behind the files of that message one mark, `paid or done already`, names for each record what is paid, done and still open, as `get` does, with the same rule; the names of things stand in quotes there, for a mark is Core's voice and a name is not. `klepa__view_page` has the same beside the picture, for the just-sent list (#718) sends the model there when a photo has no text yet. A reading, an extraction or an arranging in the background gets the page as it is.
  - The written summaries and the bill messages read open items alone and need none of it. Code: `settled_*` in `klepa_core/periods.py`.
- `klepa__ask_payment` and `klepa__say_filed` (bills PR 2a): a record's filing turn alone, with `matters`, `matter`, `plan` and `done`: one question about a payment the record shows, and the turn's own line of what it filed. Below under Filing documents.
- `klepa__write_news` (#1148): the turn after an upgrade alone, and its only tool: what is new in Klepa's words, and the ids of the lines it told of. Above under Upgrade.
- `klepa__write_nudge` (bills PR 2b): a morning's bill nudge's turn alone, and its only tool: the message, with every listed bill's id once. Below under Bill nudges.
- `klepa__link_text` (#737): the only tool of a run that reads a page behind a link, and of nobody else. Below under Links.
- `klepa__judge_lines` (#1125): the only tool of a run that judges a watched page, and of nobody else. Below under Links.
- `klepa__drop_note_lines` (#627): a look's turn alone, and its only tool: the lines of a member's notes that state a forgotten thing. Below under Forgetting a thing.
- `klepa__name_sentences` (#1031): the only tool of a member's day, and of nobody else: the numbers of the sentences to keep, or of those that must not stay. Above under Each member's own memory.
- `klepa__workflows` (stage 5) proposes, lists, offers, runs and rolls back the procedures the family teaches; `klepa__offer_workflow` is an extraction's alone, to offer one for its record. Below under Workflows.
- `klepa__remember`, `klepa__learn_habit`, `klepa__recall`, `klepa__forget` (stage 3a) are Klepa's memory, below under Memory; `klepa__search` also returns the remembered facts that match its words, before the records.
- `klepa__cut_pdf` sends the person some pages of a long PDF as a PDF of their own (below, under Delivery).
- `klepa__make_pdf` makes and changes a person's draft of a document from photos (below, under Delivery): `add` lists the records of more images, numbered after the draft's pages, and `order` the pages to keep by number in their new order; without a draft, `add` starts a new one. For a batch's draft the model sets the order its pages' content shows, each page once, leaving out a photo of the same page as another, and says in its answer which it left out and which page seems missing; or it closes a draft that is no document with `not_a_document` (before its first PDF, with its revision, once every page was read; an order opens it again). Later changes come from the person's words, or a missing page they send. Each change's PDF follows the model's answer. `search` and `get` name the version of a document Core made.

A tool acts for the person whose message the turn answers, over the shared space and that person's own: another member's personal records are never found, read or sent.

**What a request carries** (stage 2c-2). OpenClaw sends a chat's history with every request, pictures included. The API takes at most 32 MB and 100 images a request, so the gateway's window is three turns (`channels.telegram.dmHistoryLimit`: OpenClaw keeps up to five earlier turns and the current one), which with a turn's 10 pictures and 3 MB keeps any request under both whatever the day brings, without a limit for people; the model remembers the last few messages of a chat and finds the rest with `search` and `get`. `agents.defaults.imageMaxDimensionPx` is 1,568, Core's large view (OpenClaw would cut it to 1,200).

**A signature per call** (spec 4.5). The MCP server holds no key, and the model never sees one:
- the adapter's `before_tool_call` adds `_klepa`: the turn's run, the call's id and an HMAC over a domain string, the run, the call, the tool's name and the canonical JSON of exactly the parameters Core will run;
- Core checks the signature, that the turn is registered and live, and that the call id was never used; the parameters must be exactly the declared ones, a key twice or a fraction refuses the call;
- a signature from the model's history fits only its own call, a direct call through `/tools/invoke` has no turn and an id `http-…`, and the gateway refuses Core's tools there anyway.

**Sending an original** (spec 6.5). Core reads the file once, checks its size and SHA-256 against the record, and sends exactly those bytes from the family bot, under the name it came with, without control characters; a file changed on disk is never sent. The model hears "sent" once the file is queued; if the send then fails, the person gets Core's words saying so.

**The egress proxy** (`host/egress.py`). All the host's HTTP goes through Core's proxy on `127.0.0.1`, CONNECT tunnels and plain requests alike:
- the exact host name and port are checked against `host.egress_allow` before any DNS lookup, so a refused name never reaches DNS;
- an allowed name must resolve to public addresses only;
- everything else is refused, an address of this Mac too: the proxy fails closed;
- a tunnel idle for ten minutes is closed, and one whose connection died is closed at once (a socket's own ETIMEDOUT is a `TimeoutError` too, and is never taken for a quiet direction, #491); lookups run on threads of their own, with a timeout, and those of names a stranger chose (a link's, a mail server's) on others again, so that a name server which never answers holds up no way to Telegram or to the model;
- a refusal is logged with a hash of the name, because a name may itself carry data;
- while someone has [web search](#web-search), the search provider's host is allowed besides the config's.

## Web search

Code: `klepa_core/host/websearch.py`, `_web_search` in `klepa_core/host/adapter.py` and in `klepa_core/host/reference.py`, `askCore` and `withoutResult` in the adapter plugin (#63). Setting it up from the chat: `klepa_core/searchsetup.py` (#1238). The commands: [setup](setup.md#web-search).

Klepa can look things up on the internet: weather, prices, opening hours. It is off until the owner names the people who have it and stores the search provider's key. The search is OpenClaw's own `web_search`, with one provider, Brave, through OpenClaw's official plugin, pinned in Core's lockfile to OpenClaw's own version.

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant A as Adapter plugin
    participant C as Core
    participant B as Brave
    P->>M: will it rain at the lake tomorrow?
    M->>A: web_search "weather at the lake tomorrow"
    A->>C: signed: may this query leave, in this run?
    alt Core refuses, or does not answer
        C-->>A: no, and why
        A-->>M: the reason, nothing left the Mac
    else Core allows
        C->>C: the query goes into the log
        C-->>A: yes
        A->>B: the query and the checked options, through the egress proxy
        B-->>M: up to 5 results
        M->>P: the answer, naming the site
    end
    A->>A: the session keeps "web_search" in place of the results
```

- **Who, and in which turns.** Only a person named in `[web_search] people`, in a turn of their own on their own agent. OpenClaw shows the tool to no other agent, and Core lists it for no other turn: not for a reminder's words, a background reading, a memory flush or a skill review. Core answers for a query only while a run it offered search to is live.
- **What Core refuses.** The model reads why, in one sentence:

| Refused | Why |
|---|---|
| a stand-in (`member1`, `surname2`, `user1`) | the query is about a person of the family |
| an e-mail address | it identifies someone |
| a number of 7 digits or more, however it is spaced | a phone, a document, an account. Dates, times and years beside it are not counted, unless it starts as a phone number does |
| more than 200 characters | a query is a few words, not a text |
| more than 5 searches in one turn | the outside text in one turn stays bounded |
| more than the household's month (`[web_search] month`, 1000), counted over the last 31 days at each query | the bill stays bounded, wherever the provider's month begins; what was used comes back day by day, and the refusal says from when. A query counts when Core lets it go, also if it then fails |
| more than 100 in a person's day | no talk empties the month for the others |

- **Only what Core said yes to.** The options a search may carry are the count (5 at most), a country and a language of two letters, and a freshness of a day, week, month or year. The plugin clears every other one: free text in it would pass Core's check. No answer from Core within five seconds is a no.
- **What is kept.** The results go to the model in that turn alone. OpenClaw stores the tool's name in their place, so the next turn searches again, and no outside text stays in the member's session, its memory or its files; OpenClaw's own cache of results is off. The model's answer is kept, as any answer is. `core.db` keeps each query with its person for 30 days (`web_search_log`, schema 51), a refused one without its words, and that there was one for 32, since the month is counted from this log; a person's last search stays, without its words, while the session it was made in lives (#802); `klepa web-search status` shows counts, never queries.
- **The key** is a 0600 file, `keys/brave.key`. OpenClaw's config refers to it by path; its hash is in the digest that says whether a running gateway is still the right one (`host/gateway.py`), as the gateway reads it once. With people named and no key, search is off, everything else runs, and the owner is told (`web_search_no_key`).
- **No other way to the web.** With search off OpenClaw's `tools.web.search.enabled` is false, with it on the provider is pinned, and ChatGPT's hosted search is off either way: otherwise the model's provider could run a search of its own, past the plugin (#617). OpenClaw's `web_fetch` stays off, so no page is opened.

What this does not stop is in the [security model](#security-model).

### Set up in the service chat

The card is behind Modules in the owner's [service chat](#service-bot-and-health), or comes when the owner asks Klepa for it (`modules_card`, which only sends the card). Presses are `search:<card, connect, on:<person>, off:<person>>`; every answer has the state of each person and fresh buttons.

```mermaid
sequenceDiagram
    participant O as Owner
    participant T as Telegram and OpenClaw
    participant C as Core (searchsetup.py)
    participant B as Brave
    participant G as Gateway
    O->>C: Connect
    C->>O: how to get a key, waits three hours
    O->>T: the key, alone in a message
    T->>C: the dispatch, before the journal and any model
    C->>T: delete the message, clear it from the cache
    C->>B: one search with the key
    alt 200
        C->>C: keys/brave.key, 0600
        C->>O: it works, a button for each person
        O->>C: Turn on
        C->>C: [web_search] people in the config
        Note over C: 30 s after the last press, when nobody talks
        C->>G: Core starts again, and the gateway with it
        C->>O: web search is on, and for whom
    else anything else
        C->>O: what Brave said of it, waits three hours anew
    end
```

- **What a message is.** A key has 20 to 200 letters, digits, `-` and `_`, a letter and a digit among them; a command never holds one. In the service chat, the System tab or a service bot of its own:

| Text | While a key is waited for | Else |
|---|---|---|
| a key alone | taken, deleted, tried | deleted and not used: it may be another service's, and trying it would send it to Brave |
| a key among other words | deleted, "only the key, please" | the same |
| the cancel word | the wait ends, a key being tried is not stored | as ever |
| anything else, a file too | stays; the answer says what is waited for | as ever |

  In the owner's own chat one thing is taken, at any time: a text that is nothing but a key with Brave's own beginning (`BSA`, `bsk_`). It is deleted, not used, and Core says where to send it. Where Telegram gives the bot no tabs, that chat is the service chat too: while a key is waited for, one of Brave's form is taken there, also among other words, and the cancel word; an account's number is not, whatever it looks like. A member's chat is not touched.
- **As with a [linked password](#modules)**, Core claims the message at the dispatch, notes its number in `module_secret_message`, and the plugin clears it from OpenClaw's message cache. With Core down the plugin holds a key back, for `_waits()` names the wait (`form: "key"`, with the System tab's id); it asks every wait of a chat, for a password may be waited for beside it. The same limits hold: bytes may stay in free pages of OpenClaw's database for a while; a message edited into a key is not seen; of several sent in one go only the last is deleted. While Core is down and no key is waited for, one lies in the spool until Core is back, and is deleted then; it stays in OpenClaw's own message cache, as a spooled password does. A Core killed in the second before the deletion leaves the message in the chat, and asks for the key again at its start.
- **Trying it.** Core asks Brave itself, since the gateway learns of a key only at its start. 422: the key is unknown. 401, 402, 403: it may not search (paused, expired, no plan, no credit). Anything else, or no answer in 20 seconds: it could not be tried. Only the status is logged. A bad new key never replaces a good old one.
- **The marks** are in `alert_state`, so they outlive a restart: `web_search_key_asked` (since when one is waited for), `web_search_key_trying` (a Core that starts with it asks for the key again), `web_search_tell` (say once that search is on). A restore's hold deletes all three.
- **The restart** is due when the config names somebody the gateway was not started with, or the key changed while somebody has search. That is worked out at a press or a key, never by a timer or at a start, so a config edited by hand restarts nothing and no start asks for another. It waits for 30 calm seconds, for a key being tried, for an upgrade, and until no person's turn runs or waits; after ten minutes a message without an answer holds it no longer, for a file may wait a day to be read, but a turn that runs does. With the gateway down it waits for no turn. Off counts at once: the adapter and the rounds share one set of the people who may search. On again for somebody the gateway was started with needs no restart either.
- **Who has no search** is told so in one sentence of their turn's instruction, and that the owner can turn it on. The [budget](#modules) counts who will have it after the restart.

## Links

Code: `klepa_core/links/`, `_links` in `klepa_core/app.py`, `at_home` in `klepa_core/host/egress.py`, `_links` in `klepa_core/host/intake.py`, `klepa_core/modules/builtin.py` (#737).

**Links.** Klepa can say what is behind a link a person sent her, in the same answer in which she does what they ask.

**Who has it.** Nobody until the owner turns it on for a member, with a card in the service chat (#1112; `modules/desk.py`, `own_pressed`). It says who has the links now and what it means: the site sees the home's internet address, and what the page says goes to the model's provider. Each member has a button, on or off, and the answer to a press has the one that changes it back. Core does it without a restart.

```mermaid
flowchart LR
    B["button «Modules»,<br>beside Status, at any time"] --> M["the list of the modules"]
    M -->|"button «About: Links»"| C
    W["the owner's words to Klepa:<br>«turn on links for Felix»"] -->|"tool modules_card,<br>in the owner's turn alone"| C
    C["the card: who has it,<br>a button for each member"] --> P{"the owner's press"}
    T["klepa module on links<br>--person WHO"] --> D
    P --> D["Core counts the prompt's budget<br>and turns it on or off"]
    D --> A["the answer, with the button back"]
```

- **The model decides nothing.** `modules_card` only sends the card, once for a message of the owner's. The tool's answer names what the card offers to add. No other member has the tool: one without links is told, when they ask for it, that the owner can turn it on (`not_theirs`, #1168). A letter that made the model call it would bring a card and no change.
- **The button «Modules» is not spent by its own press** ([the list](#the-rules)). On an ordinary status message it goes with the others when Status or Pause is pressed there, and the answer brings a new one. It stands wherever Core has a host, and not in the HOLD of a restore; the links are in its list only where Core reads links at all. A pinned card without it, or with the older button «Links», gets it by itself. A press that Core was stopped at before it was done changes nothing and is not answered: the card shows how it stands. A button of an old card does what it says, on or off, whatever has changed since.
- **The command** `klepa module on links --person WHO` does the same, and its answer carries the card.

After `off` no look begins, also none that waits for its turn. A page that is being opened just then is fetched to its end, ten seconds at most, and not read; a reader's text that comes later is refused.

**Whose links Core knows.** For a person who has the entry `links` ([Modules](#modules)), the inbound journal keeps the addresses of their message with it: the first three, as Telegram marks them in the text or caption, also those behind words. They come from Telegram's own copy of the message, which OpenClaw has for a moment. That there is no link is written down too, and nothing at all when that copy could not be read, a file was too large, or OpenClaw made one message of several (forwards, a long text Telegram split): then Core says it knows none, and never takes another link for it. One case is left open: an album that OpenClaw hands over in two parts, with links in the captions of both, may count a link of the one with the other. Whether the message answers another is kept beside it. For everybody else the journal is as it was.

```mermaid
flowchart LR
    T[a message] --> H{does its sender<br/>have the entry links?}
    H -->|no| J1[journal: as before]
    H -->|yes| C{Telegram's own copy read?}
    C -->|no| J2[journal: nothing said of links]
    C -->|yes| J3["journal: links, up to three or none,<br/>and whether it answers a message"]
```

**One answer.** The model calls `links_look {link, question}` with a number, never an address, and is never given one. Its turn waits until the page was looked at and read, 15 seconds at most for all looks of the turn, and then gives one answer: what was done, and what the page is, or that it could not be seen. Core sends nothing of its own.

```mermaid
sequenceDiagram
    actor P as Person
    participant T as Their turn (the model)
    participant H as Hub (modules/hub.py)
    participant D as Desk (links/desk.py)
    participant R as Reader (links/reader.py)
    P->>T: "bought the milk, and here is a link"
    T->>T: done: milk (first, or in the same step)
    T->>H: links_look, link 1
    H->>D: is there room for outside text? then ask
    D->>D: which link, may it be opened
    D->>D: one look at a time, as below
    D->>R: the page and the question, in memory
    R->>R: a run of its own reads it, as below
    R-->>D: one checked text
    D-->>H: Core's words, and apart from them the site's
    H-->>T: Core's words, then the heading of outside text, then the site's
    T->>T: saves the link with a few words on what it is
    T->>P: one answer
```

```mermaid
flowchart TD
    A["links_look: a number from 1 to 3,<br/>perhaps a question"] --> B{looked at in this<br/>run of the turn?}
    B -->|yes| R
    B -->|no| K{are the links of the<br/>message known?}
    K -->|no| R[refused, with the reason:<br/>she asks for a few words]
    K -->|yes| W["the link of that number: the message's own;<br/>else of their own message it answers;<br/>else, if it answers none, the last look's, for an hour,<br/>unless a newer link came since"]
    W -->|none| R
    W --> Q{may it be opened, and fewer<br/>than 30 looks since yesterday?}
    Q -->|no| R
    Q -->|yes| L[("link_look: a row, open")]
    L --> P{paused, or the<br/>entry taken away?}
    P -->|yes| N["Core says why there is no text:<br/>she says so, and asks for a few words"]
    P -->|no| O[one look, as below]
    O -->|it did not open| N
    O -->|a page| RD[read, as below]
    RD -->|no text| N
    RD -->|a text| E[she says what it is]
    L -. "15 seconds are over" .-> N
```

- **A page's words are somebody else's.** They come last, under the same heading as a module's answer, and count into the turn's share of outside text. What they may not do is what a letter may not ([Modules](#modules)): in the rest of that turn nothing is closed, removed, silenced or forgotten, and what is saved stays; a reminder for another member waits for a press. The order of the calls decides, not the turn: what ran before the text came was asked for by the person alone, so the model is told to do the rest first, or in the same step. A look that brought no text bars nothing. `module_call` keeps the look with its bytes and the link's number.
- **What a page may still bring about,** as a letter may, if the model does what it says: an entry on the person's own list; an item of theirs moved to a far day (#1054); and a web search or a module's `query` in the rest of that turn. The rules of a search stop names, addresses and long numbers, not the meaning of plain words, so words of the family's or of the page may leave in one. The question about a page goes to its reader alone, never to the site.
- **When the turn is cut.** If the gateway is started anew, the turn runs again and looks again: nothing of the page was kept. If Core alone is, the call fails, and the answer comes without the look.
- **The numbers** follow the message as it was sent: a photo's caption and a text that came with it count together, a repeat counts again, and a bare name like `readme.md` does not count beside a full address. The prompt does not say so: the answer of `links_look` begins with which link of how many it was and with that rule, and so does the refusal of a number that is too high. If the links of any part are not known, no number means anything.
- **Whose links.** Of the person's own message, one they forwarded too. Of a message they answer, as it is now, if they changed it since. A reply to a message of Klepa's lends no link.
- **The last look's link** is meant only while no newer message of theirs has a link, or has links Core does not know: after a link that was refused, "how much is it?" is not about the one before.
- **What is kept** (`link_look`, schema 60): who, the message, the number, when, how it ended, for 30 days. The question is never written down; the address goes after a day (cleared every hour), and until then "how much is it?" can mean it. A snapshot holds the addresses of its day for as long as it is kept, up to a year, those only asked about too.

**One look:**

```mermaid
sequenceDiagram
    participant C as Core (links/look.py)
    participant P as Program in the sandbox (program/page.py)
    participant E as Proxy for this one host
    participant W as Site
    loop at most 5 requests, 10 seconds in all
        C->>C: may this address be opened? (links/rule.py)
        Note over C: no: it ends here, nothing was asked for
        C->>E: started, for this host and port alone
        C->>P: the address, on its standard input
        P->>E: connect to the host
        E->>E: are all its addresses public, and none at home?
        E->>W: to the address just checked
        P->>W: one GET, the certificate checked
        W-->>P: a page, or a redirect
        P-->>C: title, description, the page in lines, its own price, or where to go
        C->>C: the process, the proxy and the folder go
        Note over C,P: a redirect goes round again, from the rule on
    end
    C->>C: checks the answer's shape, cleans it, cuts it<br/>(links/price.py, links/choose.py)
```

- **Never opened:** anything but `http` on port 80 and `https` on port 443; an address with a name or password in it; an IP address; a name with no dot, or of a home network; Klepa's own hosts; from `https` never on to `http`.
- **Nothing at home.** A name must lead to public addresses alone. With IPv6 a device at home may have a public one, so the proxy also refuses what shares the Mac's own first 56 bits (24 for IPv4), and `64:ff9b::/96`, where a private IPv4 address may stand; multicast, `::/96`, `fec0::/10` and `5f00::/16` are no public addresses either. A name for the home's own public IPv4 address is not known for what it is: one `GET` without a password may reach the router's public side.
- **A link made for one person or one use** is refused: to open it may confirm, join, pay or unsubscribe. The rule looks for words (`reset`, `verify`, `invite`, `unsubscribe`), for known invitation hosts and for long random parts. It cannot know them all: the words are English but for a dozen, and a one-time link with a short plain address passes. It also refuses some ordinary pages, 34 of 1,441 public addresses it was measured on.
- **What the site learns:** the address, the home's internet address and the time, as when somebody at home taps the link, and the name `Klepa`. It gets no cookie, no referrer and no language. The marks a share adds (`utm_source`, `igsh`, `fbclid`, the `s` and `t` of X) are taken off first.
- **Limits:** 2 MB as sent and 4 MB unpacked, of which what came in time is read; HTML only. Posts on X, TikTok and Reddit are asked for at the site's own address for embedding, which answers in JSON. No script runs.
- **The page in lines** (#1125). A line is what stands together on the page: a heading, a cell of a table, a price with its sign, the words on a button ("Sold out" often stands nowhere else). Menus, headers, footers and hidden parts are left out. At most 300 characters a line, 3,000 lines and 60,000 characters are read.
- **Its own price and stock** (`links/price.py`). Shops write these for programs, in JSON-LD, or else in the metas `product:` and `og:`, or else as microdata; of 21 pages of things to buy, 18 gave a price there, and one of them showed it nowhere else that can be read without scripts. Core takes a price only when there is exactly one. Left out are a price struck through and those of other things the page shows beside it. There is none at all when a second one differs, is 0 or cannot be told ("from 100", no currency, three decimals), for a free ticket beside a paid one would make the paid one pass for the price. The stock is taken when all offers say the same. When a page gives two prices for one thing, its reader is told to name both.
- **With a question** the reader gets up to 12,000 characters (`links/choose.py`): a shorter page whole; of a longer one its first 3,000, then the lines that share words with the question, then those with a price or a day, each with the lines beside it, and then what follows from the top. `…` stands where something is left out. Without a question it gets the title and the description, or the first 1,500 characters where there is none.
- **Why a page did not open** is told apart: the site lets no program in, or only who is signed in (`shut`: 401, 403, 429, 451); there is no such page (`gone`: 404, 410); or no answer came that can be read (`unreachable`). So Klepa can say which.
- **What is kept of a page:** nothing in Core. Its words are in memory until its reader is done. `event_log` gets how a look ended, how long it took, and a short hash of the host, against which a guess can be checked, for 30 days. Without a working sandbox nothing is opened.

**The page is read** by a run of its own (`links/reader.py`, `links/sentence.py`), one page at a time, beside the turn that waits for it and the background readings.

```mermaid
sequenceDiagram
    participant D as Desk (links/desk.py)
    participant R as Reader's lane (links/reader.py)
    participant G as Gateway, agent main
    participant M as Model
    D->>R: the page, the question, and until when
    Note over R: only the site's name on it: "nothing", no run
    R->>R: is the gateway open, are the members' names known, does another page wait first?
    R->>G: a job on a session of its own, for the seconds that are left
    G->>M: # Klepa link, and the page between Core's marks
    M->>G: link_text(text)
    G->>R: signed, and any other tool is refused
    R->>R: checks the text, or refuses it as too long
    R-->>D: how it ended, and the text
    G-->>R: the run is over
    R->>G: purge the session, no copy kept
    Note over D,R: no text in time: "busy", and the lane is free for the next page
```

A page is written by a stranger, and the model may do whatever it says. So nothing rests on the model saying no:

| What a page may try | What stops it |
|---|---|
| Have a tool called | The plugin lets the run call `klepa__link_text` alone (one that judges a watched page `klepa__judge_lines` alone), not OpenClaw's own tools either, and Core refuses every other tool to such a run before it looks at the parameters |
| Learn something of the family | The run is on `main`: no notes, no history, no names. It sees the site's name, the title, the description, lines of the page, its price and stock, and the person's question, which may hold a name |
| Pass for Klepa's words | It stands between marks in `⟦ ⟧`, which are taken out of the page and the question |
| Put a link, a number to call, a @name or a command before the person | Core takes them out: every address, bare name of a site, tag, command and number of 7 or more digits becomes `…`, a number also with up to three signs between its digits, a name also written around (`evil[.]com`, `evil (dot) com`, `evil . com`); one spelled in words ("evil dot com") passes. Core's own words about a look that failed name no site: a forwarded link's name is a stranger's words too. Hours with a colon, sizes (`120×80×35`) and a row of numbers stay; a price with cents may be taken for such a number, so the run is told to leave the cents out |
| Speak to the person by their name | The plugin puts real names in the place of stand-ins, so Core takes out every last name and username of the family that is neither in the page nor in the question |

- **The text** is one paragraph of at most 200 characters, 600 with a question. A longer one is refused, and the run may say it shorter. An empty one means that the page says nothing of itself (a sign-in form, a check for robots).
- **What is left of it.** The page is in nobody's table. The gateway has it in the run's session, which is purged once the run is over, or two seconds after its time is, when its end was not heard: no compressed copy stays, as one does of every other deleted session (#702). Bytes may stay in the free pages and the write-ahead log of its database until they are written over, and the page's single words in the index of its transcript search until OpenClaw merges that. After a restart of Core the sessions left over are purged, tried before the first new run; one that does not go is tried again, at last once an hour, and holds nothing up. While `link_look` and `watch` have no row, the lane asks the gateway nothing.
- **Without a text** in time, or when the gateway does not take the job, the look ends as `busy`; caught by a pause as `paused`. What the run says later goes nowhere. A run that gave its text holds the lane until its end is heard, or until its time is over.
- **What stays open:** a page can still get one wrong sentence through.

### Watching a page

Code: `klepa_core/watch/`, `_watching` in `klepa_core/app.py` (#1125).

Somebody who has links may ask to be told when a page says something: that a thing got cheaper, can be bought again, or that the dates are out. Core opens the page again until it does. **Nothing can set a watch yet:** the field for it in `links_look`, the message that it is so, the list and "stop" come with the next part, and until then the table `watch` (schema 74) stays empty.

```mermaid
flowchart TD
    T["each minute: whose next look is due?<br/>not in the quiet hours, not while paused"] --> L["Core opens the page<br/>(links/look.py, all its lines)"]
    L -->|"no answer, no entry,<br/>another site"| U["counted; after 3 days and 6 looks<br/>once a day from then on"]
    L -->|"404, 410"| G["over, if it is so<br/>on two days running"]
    L -->|a page| C{"Core compares the place<br/>(watch/place.py)"}
    C -->|as it was, or a price not low enough| N[the next look]
    C -->|"the page's data and its text<br/>both say a lower price"| S
    C -->|it cannot tell| B{"a run left today, and<br/>at most 85 % of the 5 hours used?"}
    B -->|no| W["the new lines stay new"] --> N
    B -->|yes| J["a run of the model judges<br/>the new lines: judge_lines"]
    J -->|not yet| N
    J -->|not here| G
    J -->|walled| U
    J -->|"so, and Core finds<br/>the sum in its lines"| S["so, once"]
    S --> A["ten minutes later:<br/>does it still stand there?"]
    A -->|no| N
    A -->|yes| Y["it is so: waits to be told"]
```

- **When.** Four looks a day, spread over the hours outside the quiet ones (9, 13, 17 and 21 o'clock where these are from 23 to 8), each watch up to 45 minutes later by its number. One missed while the Mac slept is made up for once. The pages are opened one after the other. These looks have no row in `link_look`, so they use up none of a person's own.
- **The place, not the page.** A page always changes somewhere. Kept are up to three lines that said how it stood, each with the marks (short hashes) of the lines beside it, by which it is found again: the same words under another thing are not it. A line stands where it stood while half of its neighbours are near, each on its own side. Kept too are the marks of what stood in the place, of the lines that were judged, and of the surroundings a run said "not yet" of. Then
  - for a price or a stock Core asks when a line of the place is gone, when a line never seen stands beside it, when a price that never stood in the place comes there, when a price low enough stands nearer to it than it ever did, or once more than before (the old one crossed out, the new one beside it), or when the stock in the page's data turned; for words also when a line never seen stands anywhere;
  - where a low price stood already and did not count ("with the club card", "sold out"), anything that changes around it asks;
  - the same surroundings are judged once, so a row of offers that turns costs a few runs and then none;
  - a clock or a counter ("order within 3 h", "42 people look at this", "4,7 (1201)") is no news once three numbers of it were judged, but for a price they would wait for; the place's own line is never taken for one, nor are many such lines on one page, nor, where no price is waited for, a line that names a day or is only a number or a time;
  - when a run finds that nothing says it any more, the place is kept where it was, and whatever comes there asks.
- **The data against the text.** The price a page gives for programs may be old, so Core never says "cheaper" from it alone. It says so without the model only when the price was too high before, the line of it now has the data's price in place of the old number, and nothing else on the page is new, neither there nor further down:

| The page's data | Its text | What happens |
|---|---|---|
| 199 | still 249 | nothing: the lines are as they were |
| still 249 | 199 | a run judges the line |
| 199 or still 249 | 249 stands yet, and a 199 beside it that was not there, or not so near | a run judges it |
| 199 | the same line with 199 in it, and nothing else new on the page | Core says it by itself |
| 199 | "199 instead of 249", "from 199", "199 with the club card", or any other change on the page, as "Sold out" far below | a run judges the lines |
| in stock again, at a price that is low enough | whatever it says | a run judges it, with the lines around the price |

- **The stock** is never said by Core alone. A price or a stock that no line of the page shows cannot be watched: `place_of` gives that as a reason of its own.
- **The run that judges** is one of the page reader's lane, with a tool of its own, `klepa__judge_lines {state, lines}`. It gets the person's sentence, the lines of before, up to 6,000 characters of new ones, those beside the place first, and up to 3,000 of what else stands there now and on from there, seen before or not. For a price Core looks itself whether a line it names gives a price below the one agreed. A line counts as seen only when a run that answered was shown it, so what had no room comes with the next one.
- **A person goes first.** A judging run starts only when no page of a person's turn waits, and is let go at once when one comes, also when it has answered and only its end is waited for. One that had not answered is done again ten minutes later and not counted. One that failed counts.
- **Bounds:** two runs a day for a watch, six for a person, and the watch that has waited longest for one goes first. A page that turned out to be a wall or something else is not judged again while its lines are the same, and does not count as read: with a line that is another one each time it is a wall all the same, and costs a run at each look, two a day and after three days one.
- **Looks while there was no internet** do not count as failed.

```mermaid
stateDiagram-v2
    [*] --> on: set (not yet possible)
    on --> so: so, and ten minutes later still so
    so --> told: the message left (next part)
    on --> ended: last day, page gone,<br/>forgotten, links taken away
    on --> stopped: the person's word,<br/>or the same page asked for anew
    on --> restored: a restore
    so --> restored: a restore
    restored --> on: "Watch on"
    restored --> stopped: "No need"
    restored --> ended: 30 days without an answer
    told --> [*]
    ended --> [*]
    stopped --> [*]
```

- **Whose it is.** Each person's own: the sentence, the address and what the page said stand in `watch` alone. The log gets the watch's number and how a look came out, in one word, no address and no site; and the look itself as any other, with a short hash of the host.
- **Forgetting.** `forget` with words ends the person's watches whose sentence or whose thing's name holds them, and erases all their words at once; so does stopping. An undo of the forgetting does not bring them back. After a message or the last day the words stay for 30 days, the row for 60.
- **Links taken away:** the person's watches end, are erased, and they are told in one line, in the morning if it was night.
- **After a restore** all watches stand still, for some may have been stopped since the snapshot. Each person gets one message that names only the sites, with "Watch on" and "No need". What was over already keeps no words.

## Modules

Code: `klepa_core/modules/`, the tool `module` in `klepa_core/host/tools.py`, `_offer_search` and `_own_turn` in `klepa_core/host/adapter.py`, `withoutOutside` and `unmaskArgs` in the adapter plugin, `module_profile` in `klepa_core/processing/sandbox.py` (#635). For who writes one: [Writing a module](modules.md). The commands: [configuration](configuration.md#commands).

A module is an ability added without changing Core: a folder with an MCP server and a manifest. The owner installs it, each person has their own, and it runs only for them. Two come with Klepa: `weather`, from Open-Meteo.com, and [`mail`](#mail), which reads a person's own mailbox at almost any service.

```mermaid
flowchart LR
    OW[owner at the Mac] -->|klepa module install| RQ[("modules/_requests/")]
    subgraph core[Core]
        DK["desk<br>checks, card, press"]
        ST[("store<br>module, module_person,<br>module_call; files")]
        HB["hub<br>who may call, limits,<br>starts and ends processes"]
        BI["an entry of Core's own<br>(links): no process"]
        TL[tool klepa__module]
        P1["egress listener<br>its hosts only"]
    end
    RQ --> DK
    DK <-->|card and buttons| SB[owner's service chat]
    DK --> ST
    ST --> HB
    M[model] -->|signed call| TL --> HB
    HB --> BI
    subgraph box["sandbox-exec: one process for each module, person and account"]
        MP["the module's MCP server<br>Core's Python"]
    end
    HB <-->|stdin, stdout| MP
    MP -->|HTTPS_PROXY| P1 --> NET["the hosts of its manifest,<br>or the person's mail server"]
    MP <--> DT[("modules/&lt;id&gt;/data/&lt;person&gt;")]
```

**An entry of Core's own.** `links` (#737) stands among the modules and has no folder, no process and no row in `module`: `modules/builtin.py` declares it, `module_builtin_person` (schema 60) says who has it, and Core answers its calls itself, so its answers are no outside text. It is offered only where the sandbox works and Core answers for it; it counts in the same 10,000 tokens, and no module may take its name. There is no command yet that gives it to anybody. `klepa_news` (#1267, [above](#upgrade)) is another, which everybody has without being given it.

**One tool for all.** Every member's agent has `klepa__module {tool, args}` always, so installing a module or turning one on restarts nothing. What a person has is said in their turn's instruction, one line a tool, after Core's. All of it, with Core's tools and web search, stays within the person's 10,000 tokens: an install or a turning on that would pass them is refused, and the card says by how much.

**Told when it is of use.** The 10,000 tokens are short, so a prompt holds only what the model must know before it calls anything. The same goes for Core's own tools: how to speak of a forgotten thing stands in `forget`'s answer, that the parts of a recording or a long text are no pages to the person in `get`'s and `search`'s and in the file's mark, and how an archive gets its name in the archive's mark. A test keeps 600 tokens free for one who has everything that comes with Klepa. Three things come with an answer instead, as Core's words above the outside text (`ModuleHub._next`): the tools a manifest gives a `told_with` (`mail_file`, with what `mail_read` found), Core's own `mail_keep`, and what a refusal says for itself. That what a module returns is data stands in Core's instruction and above each answer, so not a third time among the modules. Before a module's own error Core says not to guess. An account's name is shown with at most 32 characters; the shortened one works as `account` too, unless two look alike.

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant A as Adapter plugin
    participant H as Core: hub
    participant S as Module (sandbox)
    participant W as Its service
    P->>M: will it rain tomorrow?
    M->>A: klepa__module {weather_forecast, {"place": "Porto"}}
    A->>H: signed, stand-ins turned back into names
    H->>H: the person's own turn? their module? the arguments fit?<br>a query tool: nothing that names the family?
    alt no
        H-->>M: why, in one line
    else yes
        opt no process yet
            H->>S: start: the files' hash and the tools are as approved
        end
        H->>S: tools/call
        S->>W: through its own egress listener
        W-->>S: answer
        S-->>H: text
        H-->>M: "Text from outside…" and at most 12,000 characters
        M->>P: the answer
    end
    A->>A: the session keeps "[klepa module] weather_forecast" in place of the text
```

### Linking an account

A module may need an account of the person's (`[connect]` in its manifest, `klepa_core/modules/link.py`). The person links it in their own chat. What they send is a secret, so Core takes that message before anything is written of it, and no model ever sees it.

```mermaid
sequenceDiagram
    participant P as Person
    participant A as Adapter plugin
    participant C as Core: linking
    participant M as Model
    participant S as Module (sandbox)
    P->>M: what did the school write?
    M->>C: mail_link {address}
    C->>C: the address fits? the wait starts: 30 minutes
    C-->>M: what to ask the person for
    M->>P: send me an app password, alone in a message
    P->>A: the password
    alt Core is down
        A->>A: it knows of the wait: nothing goes to the spool
        A->>P: delete it, and send it again in a few minutes
    else Core takes it
        A->>C: the dispatch, before a turn or a journal row
        C->>C: keys/modules/mail/<person>.json, mode 0600
        C->>P: deletes the message, "checking"
        C->>S: check: sign in and out
        alt it works
            C->>P: linked, ask me again
        else refused, or no answer
            C->>C: deletes what was stored, the wait goes on
            C->>P: what is needed, and how to stop
        end
    end
```

- **What counts as the secret** is the manifest's pattern, in the person's own chat, by the time the message was sent. One short line that only looks mistyped, and a text that holds the secret among other words ("password: …"), are taken out of the chat too, and the person is asked to send it alone. For a mailbox Core says what was wrong (how many letters came, a digit, words around it), never repeating it. A question, a longer text, a voice note or a word like "cancel" is what it always was. For a day after the wait a text of that form is still caught and deleted, but not used.
- **Formatting is no part of it.** OpenClaw writes a message's formatting into its text (bold is `**...**`), and a password copied from a page often has some. Core reads the words as Telegram sent them, from the update OpenClaw keeps; if that is gone, and in the plugin, the marks are taken off: all of them from 16 letters, and from any other text those around the whole of it. The tests have every kind of formatting as OpenClaw itself renders it.
- **A picture or a file is not opened** while a secret is waited for (#890), for a mailbox from the Yes on; what counts is when it was sent: people send a picture of the password, and the model would read and remember it. Core answers in fixed text, deletes OpenClaw's copy and the same file of the own Bot API server, and leaves the message in the chat, as it may be something else. With Core down the plugin does the same, but for the Bot API server's copy, which goes within two hours, as every file does. A voice note goes its usual way: a person asks by it. A text that answers a picture is a text, unless OpenClaw no longer has the message as it was sent: then it cannot be told from a picture with words, and is held.
- **What the model knows of it.** It sees none of these messages, so it would guess. While a linking is under way, and for a day after one that came to nothing, Core adds a line to that person's instruction (`klepa_core/modules/linkwords.py`): what is waited for, how many messages were refused and why, how many pictures were not opened, and the next step. `core.db` keeps only a code for each, such as `letters:15`.
- **What is kept:** the file in `keys/modules/`, and in `core.db` (schema 56) that a wait was, with the address, and the numbers of the messages taken, both for a day or two. Never the secret. OpenClaw writes each message down twice before Core sees it: in its inbound queue, which it clears after the dispatch, and in its Telegram plugin's message cache (the last 3000 messages, no time limit, given to the model as the chat's context). Core's answer to the dispatch says `secret: true`, and the adapter then deletes the message from that cache, in memory and in the database, through the cache's own store; so it does for one it holds back itself while Core is down. An edit or an answer that quotes the message brings the text back, so the adapter sweeps again after 5 and 30 seconds and at every later answer of Core. OpenClaw has no hook for this: the adapter reaches the cache by the name OpenClaw gives it, warns in the gateway's log when the message is not there, and the live tests look for the secret in every row of every database, on each new OpenClaw. **Known limits:** which messages to sweep is in the gateway's memory, so a restart ends the later sweeps; a secret Core took from the spool stays in the cache; and the bytes of a deleted row can stay in SQLite's free pages and its write-ahead log until they are reused.
- **In the Bot API server's queue** (#893, `klepa_core/botqueue.py`). The own server writes every update into `botapi/tqueue.binlog` and only adds to it: a handled one is marked, and its words stay until the file is over 50 KB and five times what is unread. On a quiet bot that is weeks, and a start of the server does not change it. So `botapi serve` writes the file anew right before it starts the server, without the handled messages. An ordinary upgrade restarts the server, so the words go then at the latest, unless the file had to be left as it was ([when](#an-own-bot-api-server)). Core never writes to the file while the server runs, and stops nothing for this: that file carries every message of the family. So a password stays in it until enough later messages came, or until the server's next start.
- **Logs and copies.** A crash of the Bot API server prints the log it keeps in memory into `logs/botapi.err.log`, by default with the messages it received; Core starts it with `--memory-verbosity=1`, errors only. The gateway's log has metadata only. The daily snapshot is of `core.db` alone. The copy before an upgrade has Core's databases and, when OpenClaw changes, its state too, so also the bytes left in its free pages; the last two copies are kept. No copy has the Bot API server's folder. **Known limits:** the words leave the queue file, not the disk: its old blocks are free, not overwritten, and a local snapshot of macOS may hold them. And a server that finds its queue file damaged at its start prints up to 512 bytes of it into its log.
- **How the module gets it:** in its environment (`KLEPA_ADDRESS`, `KLEPA_APP_PASSWORD`), for that person's process only. It is not started with it: Core writes it as the first line of the process's stdin, and a few lines of Core's put it into the environment before the module's file runs. So it stands in no list of processes.
- **When it ends:** the person asks to unlink, the module is turned off or removed, or the service refuses the sign-in later: then Core deletes the file, and Klepa tells the person and offers to link again. The app password itself lives on at Google or Yandex until the person deletes it there. Core cannot do that, so the answer to `<id>_unlink` has Klepa remind them, and say where. It matters for the known limit above too: once deleted at the service, bytes left in OpenClaw's database open nothing.

### Several accounts of one person

Code: `klepa_core/modules/accounts.py`, `several.py`, `_which` and `_from_all` in `hub.py` (#1173). A person may link up to five accounts to a module whose manifest says `several = true`, as `mail` does. Each has a number and is known to the person by its address.

```mermaid
flowchart LR
    P["a person's call:<br>mail_search {text}"] --> H{"Core: which account?"}
    H -->|"an id, 2-11.345"| A2["account 2"]
    H -->|"account: an address"| A1["that one"]
    H -->|"neither"| ALL["all, at the same time"]
    A1 & A2 & ALL --> PR["for each account a process,<br>a sandbox and one server"]
    PR --> M["one answer: a part for each account,<br>ids with their account's number"]
```

- **Numbers.** What was linked first is number 1, in `keys/modules/<id>/<person>.json` as ever; further ones are `<person>.<n>.json`, with a data folder of their own. A number that worked once is not given again, so an id from an old talk never leads into another mailbox. `module_account` (schema 66) has a row for each; no address and no secret stands there.
- **Linking.** `<id>_link` stays on offer while there is room. The wait keeps the number its password was stored under, so a password sent twice, or one that is refused, concerns that account alone. An account that is linked already is not linked again.
- **Calling.** Core puts the number before each id of an answer (not for number 1) and takes it away before the module sees it. Each account is asked with a call's 20 seconds. One that fails or is refused says so in its part, and the others answer. They share the length of one answer and one row of the log.
- **What the module knows:** its own account, and nothing of the others. The model is told the addresses in the person's own turn; the owner's list of modules says only how many ("Anna (2 accounts)").
- **A further file without a row** is of a try that Core's stop cut off, or of a database set back by a rollback or a restore. Core deletes it at its start, and after a try that was cut off asks for the password again.
- **After a rollback** an older Core sees number 1 alone. It does not run mail 0.4.0, which needs this interface, so mail is off there until the owner adds the older version again; what is linked stays. If the database was not set back with it, a further mailbox that was not unlinked before is there again after the next upgrade.

### What is new

`mail_search {new: true}` gives what came since the person was last told (#1174). Each account has a mark: the last id and when.

```mermaid
sequenceDiagram
    participant M as Model
    participant C as Core
    participant S as Mail module
    participant T as Telegram
    M->>C: mail_search {new: true}
    C->>S: search {new: true}, _meta: after 11.340, asked_at, room
    S-->>C: the newest, new: 7, newest: 11.352
    Note over C: 11.352 is only pending
    C-->>M: "New since Saturday 19:40: 7." and the mails
    M->>T: the answer
    T-->>C: it has arrived
    Note over C: now 11.352 is the mark
```

- **The mark moves only when the model's own answer has reached the chat**, and was said after the call. Not with a turn that failed, words of failure, or a "one moment" from before. So at worst a mail is told twice, never missed. A part that was cut moves nothing.
- **Never asked before**, or a mailbox that was numbered anew: the last 24 hours, or the time since they asked.
- **Not new:** drafts and what they sent themselves, which Gmail keeps in the same folder. A mail with `List-Unsubscribe` is marked as a newsletter.
- **For Core itself** `ModuleHub.news` gives the counts of each account, with no word of a mail. It moves no mark, and leaves out an account that is in use.

### The server of a mailbox

A mailbox may be anywhere, so its server cannot stand in a manifest (#880). A module that says `server = "imap"` has Core find it (`klepa_core/modules/mailserver.py`), and the person confirm it. Their press is the permission: for that address and that server, for their own process of the module only.

**One message a step** (#985). Core's question says why it is asked, and the model adds nothing: the tool's answer tells it to end the turn with exactly `NO_REPLY`, which OpenClaw sends to nobody, or, if the person asked for something else too, to answer only that. Core counts such a turn as answered. It rests on the model doing as it is told: if it still writes a line, that line is sent. For a service Core does not know, the person may see nothing for up to 20 seconds while its server is looked for; a search that a stop of Core ended is taken up at its next start, or nobody would answer. When the model put an address right, Core's question names the slip only if Core sees one itself: the same name before the @, and a domain that looks like a large service's and is no service of its own, as `mail.com` and `yandex.fr` are. For any other address it only asks, as the model may have it from a letter, and Klepa must not say that a right one was wrong.

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant C as Core: linking
    participant N as DNS, Mozilla's list,<br>the server itself
    P->>M: link my mail, anna@example.org
    M->>C: mail_link {address, server?}
    C->>C: both words stand in the person's own message?<br>this turn read no outside text?
    opt the model put the address right, or it has a slip
        C->>P: a slip in the address. This one? [the right one]
        P->>C: one press: as good as writing it
    end
    C-->>M: Klepa's own message says it all: end without words
    C->>N: where is it? (the domain only)
    C->>N: is it public, is its certificate good?
    C->>P: mail of anna@example.org is at imap.example.org,<br>shall I sign in there? [Yes] [No]
    Note over P,C: a password sent now is deleted and not tried
    P->>C: Yes
    C->>P: how to make a password, for this service
    P->>C: a picture of the password
    C->>P: not opened: I need it as text
    P->>M: why?
    M->>P: from Core's line on where the linking stands
    P->>C: the password, as above, however a phone writes it
    C->>C: kept in one file with the server and the name
```

```mermaid
flowchart TD
    A[the address's domain] --> T{in Core's table?}
    T -->|Gmail, Yandex, iCloud, Mail.ru| ASK[ask: known]
    T -->|Outlook, Proton, …| NO["say why it cannot be"]
    T -->|no| W{the person wrote a server?}
    W -->|yes| G
    W -->|no| MX{"MX: mail of the domain<br>is at one of the table?"}
    MX -->|yes| ASK
    MX -->|Microsoft 365, Proton| NO
    MX -->|no| L{in Thunderbird's list?}
    L -->|yes| ASK
    L -->|only by the browser| NO
    L -->|no| NEAR{"one slip from a large service?<br>gmial.com"}
    NEAR -->|yes| DID["did you mean …@gmail.com?<br>the address is a button"]
    NEAR -->|no| G["imap.‹domain›, mail.‹domain›, or theirs:<br>public, TLS, answers as IMAP?"]
    G -->|yes| GUESS["ask: a guess, check the name"]
    G -->|no| NONE["ask for the server's name"]
```

- **A slip of a large service's name is never guessed at.** Whoever holds `gmial.com` could run a mail server with a good certificate, and would get the password. The person can still insist, by writing the server's name.
- **Who learns of it.** For a domain outside the table, its name goes to Cloudflare (MX over HTTPS, as plain DNS can be forged on the way) and to Mozilla (Thunderbird's list). Never the part before the @.
- **What a letter could do.** At most, one read in an earlier turn can have an address put on a button; the person sees the whole of it, and nothing happens before they press. A server must stand as a whole word in the person's own message of this turn. So must an address (or it is that of their last ask, for a day, or the whole text of an answer button they pressed). Any other address, as one the model put right, goes on a button of Core's first: until the person presses it nothing is looked up, so not even a domain leaves the Mac. It never takes the place of a question about an address they wrote themselves, or of a server they said yes to, and after three such addresses they have to write theirs. A turn that read outside text links nothing. When it asks for the same again, the question and the Yes stay as they are. What Core sends is fixed text.
- **Whose server.** The egress listener and the forwarder are made for one process, so its one host is the one of that person's link. Without a link it has none. A server that turns to a private address later is refused at the connection. Unlinking deletes password and permission in one file.
- **Passwords of unknown form.** Gmail, Yandex and iCloud give 16 letters, which Core takes in any case and with any spaces or hyphens, and brings to the service's own plain form before it keeps and tries them. For others Core takes one word that comes after the Yes. What it cannot tell from ordinary words is in [Writing a module](modules.md#a-mailbox-at-whatever-server-it-is).
- **Links made before 0.3.85** were of Gmail and Yandex only, so Core fills in the server from its table when it reads them. Nobody links again.
- **Not yet:** a server in the home network, STARTTLS or another port, a sign-in in the browser, and a service outside the lists that wants another name than the address (the refusal says which name was used).

### Mail

`mail_search` finds mails by words, sender, day and unread, or [what is new](#what-is-new); `mail_read` reads one, in parts of 10,000 characters. Nothing in the mailbox changes: the folder is opened with `EXAMINE`, so a mail Klepa read stays unread. `mail_file` gives the text of one attachment ([below](#files-in-a-mail)).

IMAP is no HTTP, so the module reaches its server by a port of Core's on this Mac (`klepa_core/modules/forward.py`), which leads to the server the person confirmed and nowhere else. At Gmail it reads all mail, elsewhere the inbox. The connection is encrypted from the module to the mail service: the forwarder sees no word of it.

| Mailbox | Before the first linking | The app password |
|---|---|---|
| Gmail | [2-Step Verification](https://support.google.com/accounts/answer/185833) is on. IMAP is always on. Not for accounts of a work or school, with Advanced Protection, or with security keys only | made at `myaccount.google.com/apppasswords`; gone when the Google password changes |
| Yandex | [in the mail's settings](https://yandex.ru/support/mail/mail-clients/others.html), mail clients: access by IMAP, and by app passwords | made at `id.yandex.ru/security`, for mail; it works only 2 to 3 hours later; gone after "sign out on all devices" |

| iCloud | two-factor authentication of the Apple account | made at `account.apple.com`, Sign-In and Security, App-Specific Passwords |
| Mail.ru | a phone number at the account | made in the settings, Security, passwords for external apps |
| Others | [found by their address](#the-server-of-a-mailbox) | in the service's settings; where there is none, its ordinary password |

(From their help pages on 2026-12-22 and 24.) Outlook and Microsoft 365 let nobody in with a password, and Proton has no IMAP: both are said at once.

A mail is text by strangers. It reaches the model in the turn that asked and no later one: the session keeps `[klepa module] mail_search: 77.9 77.8`, the numbers of the mails, so that "read me the second one" works after it.

### Files in a mail

Code: `klepa_core/modules/files.py`, `klepa_core/modules/opener.py`, `klepa_core/processing/checked.py` (#986). `mail_read` numbers a mail's attachments, and `mail_file` gives the text of the one asked for. A stranger sent the file, so three parties each do one thing: the module fetches it and cannot read it, Core looks at what it is and parses nothing, and the [readers](#processing) read it in a sandbox without a network.

```mermaid
sequenceDiagram
    participant M as Model
    participant H as Core: hub and opener
    participant S as Mail module (sandbox)
    participant I as Mail server
    participant R as Reader (sandbox, no network)
    M->>H: mail_file {id, number, part?}
    alt this turn has its text already
        H-->>M: "Text from outside…" and the part asked for
    else
        H->>S: file, with an empty folder out/
        S->>I: the attachment, in pieces of 1 MB, 10 MB at most
        S-->>H: "Fetched.": out/file, and the name the sender gave it
        H->>H: takes a plain file only, into a job folder of its own<br/>empties out/
        H->>H: what is it, by its first bytes and its name?
        alt not one that is opened
            H-->>M: why, and that it is still in the mail
        else
            H->>R: read it
            R-->>H: its text
            H->>H: deletes the job folder
            H-->>M: "Text from outside…" and part 1
        end
    end
```

| What comes | What happens |
|---|---|
| PDF with text; `.docx`, `.odt`, `.doc`, `.rtf`; `.xlsx`, `.ods`; `.txt`, `.csv` | read |
| A PDF of which some pages are pictures | read, and the answer says which pages are not |
| A picture, a scan | not read yet; the answer says so |
| A password, or an old Office file under a new name | said, not opened |
| A name that says one thing and bytes that say another; a program | not opened, and the person is told that it may be harmful |
| An archive, a recording, a web page, a document with macros, anything else | not opened |

- **This is no search for viruses,** and Klepa does not say that a file is safe. It keeps a file from doing harm here: nothing in it is run, and what reads it has no network and sees no other file.
- **Who may hand Core a file:** the module `mail`, tool `file`, with files that `modules/released.py` lists. It is no right in the manifest, so no other module can ask for it, whatever it calls itself. The name of what it wrote is fixed too: Core follows no link and takes no path from it.
- **It is somebody else's word,** as the mail is: marked so, counted in the turn's 45,000 bytes, logged as a `read` call, and a turn that read a file closes, removes and silences nothing ([the rules](#the-rules)). The session keeps only the stub.
- **What is kept:** nothing on disk; what a crash of Core left is deleted at its next start. The text stays in Core's memory for 15 minutes, for that turn only, so that a long file comes in parts of 10,000 characters without a second fetch.
- **Limits.** 5 files for one answer, 10 MB each. While one is fetched, another call to that person's mailbox waits its 20 seconds and is then told to ask again. All of it has 50 seconds, of which the module has at most 42 with its start and the readers at least 8; OpenClaw itself gives a tool up after 60, and the plugin after 55. At 1 MB a second 10 MB take about 19.

### Papers kept from a mail

Code: `klepa_core/modules/keeper.py`, `whose.py`, `bills.py`, `payees.py` and `sender.py`, `klepa_core/papers.py`, `Readers.keepable` (#986). Whoever has linked a mailbox has it. `mail_keep {id, number, kind, whose, sum, due}` makes an attachment a record of the person's, like a file they sent in the chat. The model names the paper's kind and whom it takes it to be for; the person alone gives it to the family.

```mermaid
flowchart TD
    A["mail_keep: mail, number, kind, whose"] --> L{"20 today, or<br/>5 files this turn?"}
    L -->|yes| N["why not; it is still in the mail"]
    L -->|no| F["the mail module fetches it<br/>into a job folder of Core's"]
    F --> K{"may a person open it<br/>without harm?"}
    K -->|no| N
    K -->|yes| H{"these bytes are<br/>here already?"}
    H -->|"yes, and settled"| HS["said; theirs goes to all<br/>by their own words only"]
    H -->|"yes, and it waits"| W
    H -->|no| Q{"is it a bill<br/>that somebody pays?"}
    Q -->|yes| BW["a record that waits, theirs:<br/>see the next picture"]
    Q -->|no| D{"do their words, or an earlier<br/>answer, say whose it is?"}
    D -->|yes| R["a record, theirs or for all"]
    D -->|no| W["a record that waits, theirs;<br/>Core asks: For all, Only me"]
    W -->|"a button, their words,<br/>or the paper sent in the chat"| R
    W -->|"a day without an answer"| T["theirs alone"]
    R --> U["facts, dates, filing, a copy:<br/>as with any paper"]
    T --> U
```

What is asked, and what not (`Whose.decide`, the first line that fits):

| The model takes it that | and | then it is |
|---|---|---|
| they want it for themselves (`mine`) | | theirs; an earlier "for all" for this sender and kind is forgotten |
| they want it for everyone (`everyone`) | their own message says so, and gave no other file to all | for all; an earlier "only me" is forgotten |
| anything | they answered "only me" for this sender and kind before | theirs |
| it is about the home or the family (`household`) | they answered "for all" for this sender and kind before | for all |
| anything else | | asked |

- **A letter shares nothing.** The model has read the mail, and the mail may tell it what to do. So its word alone gives nothing to the family: it takes a press, now or earlier, or "for everyone" in what the person surely wrote themselves (`OwnMessages.text`, strict).
- **A bill that is taken by itself** (a direct debit that is set up, a card on file) is nothing to pay, so it goes the way of any other paper, and Klepa says that it is taken (#1214). The model calls it `debited`, and looks into the file first when the mail does not say how it is paid; in doubt it is a bill. It is kept under the kind `other`, whose answers count for it; a sender whose bills are not theirs stays muted. Klepa says it as the sender's words. When a letter claims it falsely and the filing finds something to pay in the paper, it is held and its person is asked, with the word about another account; a demand that the filing takes for a task is not (#1215).

A bill goes another way, since anybody can write one and a wrong yes costs money:

```mermaid
flowchart TD
    B["a bill waits until it is read,<br/>10 minutes at most"] --> S{"all its accounts were said yes to<br/>in bills of this sender?"}
    S -->|yes| Y["theirs or for all, as before;<br/>no question"]
    S -->|no| Q["Core asks: Yes, for all / Yes, only me / Not mine.<br/>Another account than before, or none, is said"]
    Q -->|yes| Y2["settled; its accounts are known<br/>for this sender from now on"]
    Q -->|"no answer"| A["asked once more on the day before it is due,<br/>or on the second day; then it waits on"]
    A --> Q
    Q -->|not mine| N["put away: found nowhere;<br/>no more bills of this sender unasked"]
    N -->|"Bring it back, within a day"| Q
    N -->|a day later| G["its file and its text are gone"]
    Y --> F["facts, filing, reminders"]
    Y2 --> F
    C["a contract, a certificate..., kept and settled"] --> D{"does its filing find<br/>something to pay?"}
    D -->|no| F
    D -->|"yes, and the accounts<br/>are not known"| H["held; Core asks: shall I remind you?"]
    H -->|yes| F
    H -->|do not remind| K["it stays as it is, and nothing is filed of it"]
```

- **A bill is theirs by a press alone.** No words count, for the model that would pass them on has read the letter. Until then nothing reminds of it.
- **Accounts** are found by their form and check digits (`payees.py`): an IBAN, a Serbian domestic number, a Russian one beside its bank's code. Only a sender the mail service vouches for has known ones, each person their own. The question shows the sum and the day only when the paper itself has them. A paper of which a page was not read, or only a part, is never of a known series: the rest may name another account.
- **What a paper of a mail says is a stranger's word**, as the mail is. In a person's own turn `get` and `view_page` leave a stub in the session, the turn closes, removes and silences nothing, and `search` and `recall` give no words of it: of a fact out of a paper whose sender never got a yes only that it is there (`"from": "a mail, not confirmed"`). Its filing closes and opens nothing; of a receipt it asks. What Klepa's messages take from such a filing is marked "From the mail", and neither they nor the things it makes have links or phone numbers in their names. A reminder of such a thing says its name alone.
- **An answer is remembered** for the sender's whole address and the kind of paper, and only when the mail service vouches for the sender: `Authentication-Results` on top, by the service's documented name, passing for the domain of From. That is Gmail today. Not a mail that Gmail fetched from another mailbox (`X-Gmail-Fetch-Info`). For others Klepa says "the sender is not confirmed", asks each time and remembers nothing.
- **While it waits** nothing is built on it: it is read, but gives no facts, dates, filing or copy, and what remembers or plans refuses to name it. Once settled it counts as come at that moment, so its dates are new to who sees them. The day runs from when the question left; a question that has not left yet when the answer comes never does, and one that was sent turns into its answer.
- **What is kept at all** is stricter than what is read, since a person will open it with their own programs: `.pdf`, `.docx`, `.xlsx`, `.odt`, `.ods`, `.txt`, `.csv` and pictures. Not a PDF with JavaScript (`pdfinfo`, every page), not an Office file with macros, embedded objects or outside templates (`processing/office_look.py`), nothing with a password, no `.doc` or `.rtf`, and nothing that cannot be looked into. Its ending and type come from what it is, never from the mail. It is no search for viruses.
- **Tables** (schema 65): `mail_paper` (a record of a mail: its sender, kind, when asked and settled) and `mail_answer` (person, sender, kind, the answer). Schema 69: of a bill its sum, day, accounts and how it went (in `mail_paper`), `mail_payee` (person, sender, account, whether for all) and `mail_muted` (person, sender).
- **What is not promised.** A paper kept for oneself and later given to all is two records. A bill that the model takes for something else is asked about like any paper, and once more when its filing finds what to pay. After a day without an answer such a paper is theirs, and a bill waits on. A press says that they expect the bill, not that the letter is true: a sender whose own mailbox was broken into, with the same account, is not told apart. What a filing made of a paper of a mail, a thing or an item, carries its words into later turns. A backup made before "Not mine" and restored later brings the bill back as one that waits, for its person alone and without its file.

### The rules

- **Installing.** `klepa module install` only leaves a request; Core reads it, starts the module once with no network, and sends the owner a card (#879): what the module can do and reach, in plain words. "Details" adds its hosts, its tools and every word the model will be told, and spends no button. A module that comes with Klepa, known by its files, speaks for itself on the card; of a stranger's Core says what it can reach, and the author's words are a quotation. The card names whose model reads what the module brings. The buttons carry a hash of all of this, so what is installed is what was seen; a changed file, or a tool described otherwise, is not run later either, and the owner is told (`module_changed`). An update is a card of its own.
- **To read at any time (#1144).** The button «Modules» beside the status, or the owner asking Klepa what modules there are, brings the list: each module, what it does in one line, for whom it is on, of "Writing first" also who was asked and has not answered (#1296), and a button for its details. At its end stands what comes with Klepa and is not installed, each with a button that sends the same card as `klepa module install`; nothing is installed before the press there. Of Klepa's own modules she says that herself; of a stranger's the author's words stand as a quotation. "Details" on a card decides nothing, so it stays alive when another button there was pressed, and shows what was decided on: Core keeps that text in `modules/_details/` as long as a button lives, 7 days.
- **The card of an update (#1226)** is the same for every module, Klepa's own or a stranger's. It says first what is new: one sentence for each version between the installed one and this, from the `[changes]` table of the bundle ([how to write it](modules.md#what-is-new-in-a-version)), five at most, those that were skipped marked. Apart from them stand Core's own lines: hosts, tools and accounts that are new against what is installed, and of a stranger's module also that the model is told other words. They are never cut for the author's sentences, and of a stranger's module they are there also when there is nothing to say, so no sentence of the author's can pass for them. Such a sentence stands in quotation marks it cannot leave, and with nothing in it to tap.
  - *The buttons* are Update, "Skip this version" and "About the module". The card itself becomes the answer to the first two, and no second message comes. Core writes the choice into the request before it acts (`choice.json`), so when it is stopped in the middle, its next start gives the one right answer. When the owner deleted the card meanwhile, the answer comes as a message.
  - *A skipped version* is noted in `alert_state` (`module_skip:<id>:<version>`) until that version or a newer one is installed. "About the module" offers it at any time, with a button that brings its card back; so does it for a version whose card nobody answered for a week. Klepa's own is taken from what ships with her. A stranger's lies nowhere else, so its request is kept in `modules/_later/<id>/`, the newest one only, until it is installed or the module removed.
  - *"All changes"* there is the whole log, ten versions a page, turned within one message. Of Klepa's own module it is the log that ships now, never that of a bundle with the same name; of a stranger's the newest that Core has.

```mermaid
flowchart TD
    R["a request with a newer version"] --> C["the card: what is new by version,<br/>then what Core sees itself"]
    C -->|Update| W1["choice.json, then the update"] --> E["the card says: updated"]
    C -->|Skip this version| W2["choice.json, then the skip is noted"] --> S["the card says: skipped, the old one stays"]
    C -->|no answer for a week| K
    S --> K{Klepa's own?}
    K -->|yes| SH["the request goes: the version ships with her"]
    K -->|no| LA["the request is kept in modules/_later/"]
    SH & LA --> A["«About the module»: Update to …"]
    A --> C
```
- **Updates of Klepa's own modules (#882).** A module is copied when it is installed, so an upgrade of Klepa does not change it. Core therefore looks every ten minutes for one that came with Klepa and whose shipped files are others now, and sends its update card by itself. The press is the permission, as ever; nothing is updated without it.
  - *Whose it is* is told by the hash of the installed files: `modules/released.py` lists every version that ever came with a released Klepa. A stranger's module is not looked at, even under the name of one of Klepa's.
  - *Once for each version.* `alert_state` keeps which one was on a card (`module_offer:<id>:<hash>`), whether the owner asked for that card or not. So a skipped version is not offered again. "About the module" and `klepa module install <id>` bring the card back at any time.
  - *When.* Not in `reminders.quiet_hours`, one card a day at most, and not while an upgrade of Klepa runs, since a rollback puts the database back.
  - *A card nobody answered* does not hold the newer version back (#1138). When the new card can be offered, the older one is withdrawn: its buttons go grey, and a press does nothing. So are the other cards of a module that was just installed, except one of a newer version. A card stays, and the new one waits, when it brings the very files that ship now, when it was made from a folder the owner chose, when it is for a module that needs this one, or when it is being pressed. If Core stops between the new card and the withdrawal, both stay and both work; pressing the old one installs the old version and leaves the newer card. A version whose card was withdrawn counts as offered: should its files ever ship again, `klepa module install <id>` brings the card.
  - *A tool is named in words.* Of Klepa's own modules the card and "About the module" say what a tool does, not its name. The words are in the locales; `card.OWN_TOOLS` lists them, and a test fails for a tool of a shipped module that has none. A stranger's module keeps its tools' names.
  - *A new version that does not start* is written to the log (`module_update_failed`) and not told: the owner asked for nothing, and the old version runs on. Each start of Core tries it once more. A request that Core left itself and was stopped before the card went out is dropped, and offered anew.

```mermaid
flowchart TD
    L[every ten minutes] --> Q{night, an upgrade of Klepa runs,<br/>or a card went out today?}
    Q -->|yes| L
    Q -->|no| K{an installed module whose hash<br/>is in released.py?}
    K -->|no| L
    K -->|yes| D{the shipped files are others,<br/>and this version was on no card yet?}
    D -->|no| L
    D -->|yes| R["a request in modules/_requests/, the version noted,<br/>the update card"]
    R -->|Update| U[installed, for the same people]
    R -->|"Skip this version, or no answer for a week"| N["no card until the next version;<br/>«About the module» has the way back"]
```
- **A module that needs another** brings it: a card for each, one press, all or none. Neither is offered while the needed one does not work. A need gives no access: the modules never see each other.
- **When it may be called.** Only in a person's own turn on their own agent: not in a reminder's words, a background reading or a skill review.
- **What a `query` tool may send** is held to the rules of a [web search](#web-search), and members' names are looked for too, since the stand-ins are real names by then.
- **What is kept.** The model reads a result once. The session stores a stub, so no outside text stays in it, in its memory or in its files. `core.db` keeps each call for 30 days (`module_call`, schema 52): which tool, how it ended and how much it returned, and a `query` tool's arguments; the text never. A stub may hold numbers the module gave its results, and nothing else. The last answer of each class a person was given stays longer, without its arguments, while the session that was given it lives (#802), for the checks of the next point.
- **It is somebody else's word (#794).** Anybody can write a letter or a web page, so in a session that was given a module's answer or a web search, a reminder for another member is treated as after a record: what the outside text alone asked for is not set, and the person gets a button. What a `read` tool gave comes from the person's own account, so a fact they then ask to remember is theirs alone, as after a personal record; a `query` tool, like the weather, does not do that. Core knows both from the two logs, since the session began. In the turn that read their mail or a page behind a link, nothing is closed, removed or silenced either (`klepa__done` whatever record the model names, `klepa__drop`, `klepa__matter` with `close`, `klepa__plan` that takes an item's reminders off, or it out of the summary, or its being something to do, `klepa__forget`, `klepa__week_summary` with `off`; an undo works): a letter that says a bill is paid is told, and the person's next message closes it. The letter is gone from the conversation by then, but the model's own answer about it is there. **What is saved stays too (#1051).** The notes and the title of a thing and the text of an item are written whole, so in that turn each line there was must still stand, its words in their order and its addresses to the letter, and with no new mark of being done; more may be added. When the notes are full, the new line goes there as an item. The price: a line that a letter makes out of date ("the flight moved") is changed by the person's next message, not at once. A new habit or name of a record is made of the person's own words only, and so is a fact's value from a message of theirs, so these need no such bar; a fact from a record replaces what an older record said, never what the person said. What stays open: a mark of being done in words ("milk: bought"), and an item moved to a far day, since honest moves need that: when such a turn changes an item's day, its last day, its repeat, a bill's due day, the days its reminders come on or how they come again, the answer to the model has the old and the new ones (`days_moved`) and asks it to name both to the person (#1054). It is asked, not made sure of: the letter may talk the model out of it. Another hour of the same day is not in it. A mail is no record, so it is never offered as what may have paid a bill (`may_be_paid`). One thing may leave a saved text in such a turn (#1071): a fact of the family's that this very message has hidden (#1039), when the person's own words say "only for me" (one of the phrases that make a caption private; a single word, as "private", may be about something else). A line may lose that fact's words and nothing else, or go when it was nothing but them; Core knows the fact and checks it (`_saved_stays`, `lost_just_it`).
- **Limits.** A call has 20 seconds with its start, a turn 45,000 bytes of outside text, searches included. A process is ended after 5 idle minutes or over 512 MB. Its folder is emptied over 100 MB or 10,000 files, and the owner told (`module_data_emptied`). Core ends all of them when it stops, and at its start those that a killed Core left.
- **After a restore** the snapshot has the rows and not the files: such modules are named to the owner (`module_missing`), who installs them again. What people linked is in no snapshot either: each links their account again.

What a module could still do is in the [security model](#security-model).

## Memory

Code: `klepa_core/knowledge.py`, `klepa_core/host/messages.py`, the memory tools in `klepa_core/host/tools.py`; design `2026-12-02-klepa-stage3-knowledge-design.md` (the owner's answers of 2026-12-02). Stage 3a: Klepa remembers and learns by herself from new messages and files; 3b reads the stored archive for facts, 3c brings over what the old Klepa knew.

Everything Core remembers lives in core.db, behind one module (`knowledge.py`), with stable ids, versions, its source and who changed it, so a dashboard can show and manage it later. OpenClaw's own notes of each member, in stand-ins, live in that member's agent (#494, "Each member's own memory" under the host interface).

- **A fact** (`fact`) has a statement, what it is about (an `entity`: each member is one, seeded from the config; the model names others), an optional field (which one, when a thing has several: a passport's issue date and its expiry are `date:issue` and `date:expiry`, so neither replaces the other) and value (a date as `YYYY-MM-DD`, a number, an id, an address…), and its source: a record's page or a person's message, with a quote of at most 300 characters. Core keeps it only if the quote is word for word in that source (case, whitespace and the folded letters aside) and holds the value: every number of it, or for a date its day and year, so «до 7 ноября 2026» backs `2026-11-07`; a quote such as "remember the passport number" cannot carry a number from elsewhere. The same thing written another way is the same (#624): one amount with its thousands apart or not ("1.234,56" backs 1234.56), an account or a card number printed by fours, and a quote whose words and numbers stand in the source in their order, whatever the marks between words, a word broken at a line's end made whole. Two numbers are not read as one, nor a decimal point lost (only what is itself printed as one amount can be: "2 850,00" for two pieces at 850): "12.50" backs no 1250, "10-12" no 1012, and a lone "1.234", which may be a decimal, only itself. The refusal says what to do about it.
- **Its status:** from a person's own message `confirmed`, from a record `extracted` (and `derived_under_external`). A person's word outranks a record: a newer version of a fact about the same thing and field, in the same space, replaces an extracted one or comes from a person (a thing of the person's own comes before the family's of the same name, and what was told or forgotten of it before is looked for on every thing of the name, in either script: #1135, `things_called`); a record against a confirmed fact is kept beside it as a conflict, and the model asks the person which is right. The same value again is `same`: nothing is written, and no second "remembered" is said.
- **Whose words a quote is** (#1028; `Knowledge._words`). One sentence may hold a thing for the family and one for its speaker alone: "the guests come on 5 March, and only for me: I am giving Felix a ring". Both facts keep the whole sentence as their proof, so the rule is at showing, and holds for every fact that is stored already. Whoever typed it reads it whole in their own chat; anybody else, and any group, reads the fact with no quote. Nothing is cut out of it: a part may say the opposite of the whole ("Otto pays the rent - no, Felix"), and a part that is in the fact already tells nobody more. A habit's quote likewise. A fact of a record shows its quote to whoever may open that record. `recall` and the facts of `search` are the only ways a quote is shown; `tests/test_whose_words.py` lists every module that reads one, and why. The rule is about typed messages: a voice message and a file's caption are records, and whoever may open the record reads all of it. So a voice message becomes its speaker's alone when they keep something out of it to themselves (below); a caption does not yet (#1032).
- **A page still being read:** a fact from a record needs the page's saved text, to check its quote against. A person's turn that looks at a photo while the background reader is still saving its text is told so: it answers from what it saw, never says the photo is unread, and sets a reminder without `fact`; the extraction remembers the page's facts once its text is saved (the owner's test, 2026-12-05).
- **A habit** (`habit`) is how one person likes answers: a kind (language, length, format, naming, tone), a value of at most 120 characters and the quote that backs it, only from that person's own words: a text they typed or their own voice message, never a forwarded message, a file or anyone else's message (`OwnMessages`). The tool has no record to name at all. A new habit of a kind replaces the old one; what they wish for their week's and month's summary (kind `summary`, schema 70, #1209) is many, each forgotten on its own, and goes to that summary's turn alone. Core puts the writing person's habits after its instruction in their own turn, under "How <name> likes answers", whole lines within 400 characters; nobody else's, and none in a background reading's turn.
- **Who sees what:** a fact from a record lives in that record's space, unless the person asks to keep it to themselves (below); one from a person's message is shared, unless the person called it private or the session (since Core last forgot it, #93) was given the person's own personal records or what a module read in their own account, when it is theirs alone (anti-laundering, spec 4.5). The person's own words undo what the session did (#802): "remember for everyone that…" keeps the fact shared, and so does a later "for everyone", when the model remembers it again from the first message; the copy that was theirs alone is then hidden, unless an item stands on it. The model judges what the person means and says so (`for_everyone`); Core only makes sure that the words are theirs: a phrase of a locale's `names.for_all` stands in their own message, typed or spoken (`says_for_all` in `called.py`; `OwnMessages.text`, `strict`), so a letter, a forwarded text or a pressed button shares nothing. One turn shares two facts so at most, since a letter could still ask the model for one more beside the person's: this bounds how many, not which. For Core the words are enough in another sense too ("anything for us in the mail?"), so a fact shared by word is never shared in silence: the answer's line says that the whole family has it. Otherwise the fact stays theirs, with a line that says so first and only then how to share it (#1001). What the model marks `private` stays private.
- **One record of who keeps what** (#1104, schema 64; `keeping.py`, `host/holds.py`). `keeping` has a row for each fact somebody asked to keep to themselves: since when, whether they had it forgotten (`forgotten_at`), and when it was opened to the family (`until`). `keeping_said` has each way it was said, and where: a message, or a page of a record. A source is written because the person asked, whatever `remember` answers (`same`, `older`, `conflict`, `forgotten`), and is never taken away. So what they asked to keep of a message and then of the family's letter is held at both. What Core keeps by its own caution, or a reading took from a paper of theirs, has no row until they ask for it or have it forgotten. Then the places where it stood before count too; if they take that "forget" back, the row goes.

```mermaid
flowchart LR
  R["remember, private or a present"] --> K[("keeping + keeping_said")]
  F["forget, undo, a restore's journal"] --> K
  O["for everyone, Put it back"] -->|until| K
  K --> H{"holds: does the new fact tell it?"}
  H --> A["their own turn: message, voice, paper"]
  H --> B["background reading of a paper"]
  A & B -->|"no"| M[("the family's memory")]
  A -->|"yes: same or forgotten"| P["stays theirs"]
  B -->|"yes: left out"| P
```

  `holds` is the one rule for the doors of `remember`. What the family has already is held by nobody. In a person's turn another part of the same sentence goes through; a reading, which has nobody to ask, holds back the same value anywhere in that paper. A source nobody spoke of stays the family's with all it says. Their own "for everyone" opens what the new fact says all of, or tells with the same value (`open_what_it_says`); what it only touches stays kept, and the answer names it, so that Klepa asks. Another part of the same message ("tell everyone of the guests, but the operation stays between us") opens nothing. *The gap* (#1118): when the kept quote was a whole letter, a paraphrase of another of its sentences counts as another part. `tests/test_every_door.py` tries every state at every door. The quote shown to others (`_told_by_quote`) and a text that only loses the kept part (`only_without_it`) read the same table. After a restore the journal's entries set both records. The migration reads the keepings out of the facts: what somebody asked to keep or had forgotten, not what a reading took or an import brought.
- **The family's letter, told to the others** (#1108; `not_told.py`, `host/letter.py`). The letter stays open to all: it is found, and it can be sent. What another member keeps of it, forgotten too, Klepa does not say out of its text.

```mermaid
flowchart TD
  T["a page, a name, a caption, a label,<br/>the words around a match, a transcript"] --> L["letter(reader, record): who keeps something<br/>of it or of a relative of it"]
  L -->|"nobody, or the family has it,<br/>or another member gave it before,<br/>or the reader sent it or keeps the same"| A["told as it is"]
  L -->|somebody| W["without(): each sentence that gives it away"]
  W --> N["[not told here], and a word for the model"]
  W -->|"the kept quote is not on its page any more"| E["nothing of that page"]
  P["the picture of a page"] --> L
  L -->|"a sentence would go,<br/>or the page is not read yet"| R["not looked at here"]
```

  - *What goes:* a sentence or line with a telling word of the kept fact that the family's memory does not have of this letter (`gives_away`), and a line with nothing but its day. A quote of several sentences counts with all its words, for which of them is the kept one a statement in another language does not say; of one that nothing gives away, all goes, and lines of one sentence go together. *The price:* a harmless half of such a sentence goes with it. In a language Klepa has no words of, a line with the same month in words goes too.
  - *Who reads:* the person in their own chat; in a group, and in a filing, everybody. A PDF made of the photos and pages cut out of it are the same letter (`relatives`).
  - *Who reads all of it:* Core's own reading, extraction and arranging, whose facts go through `holds`; and whoever has just sent the file in. `tests/test_letter_for_others.py` has the list of every file that reads a record's text, with its reason.
  - *Another member's own turn* takes such a fact from the letter no more: `withheld`, with no word of it. Said in their own message it is their word.
  - *Not yet:* a keeping newer than a snapshot is lost with a restore (#1120); notes made before it was kept are not looked through (#1121).
- **What a restore cannot know** (#1120; `keeping.journalled`, `keeping.after_restore`). A snapshot from before somebody kept something of a family letter would tell the letter to all again. So the signed privacy journal gets an entry for every paper something is kept of: `hide` of `keep:<id>` with the paper as its source, `unhide` once it is open. It says who and of which paper, and never what. It is written in the transaction of the keeping, and what is missing at each start (a migration has no key to sign with). Something kept of a message is of the paper that came in this message, if one did; of a message without a paper there is no entry, for a restore loses the message too. When two records of one paper are merged, the entry is written again for the one that stays. A restored entry counts from its own time.

  ```mermaid
  flowchart LR
    K["Nora keeps something of the letter"] --> J["Signed entry: hide keep:id, source = the letter"]
    J --> R{"Restore: does the snapshot have this keeping?"}
    R -- yes --> A["It stands as the last entry says"]
    R -- no --> W["A keeping without words"]
    W --> C["The others are told nothing of the letter; reading takes nothing from it for the family; the file stays open"]
    W --> T["Nora is told once, by which papers"]
    T --> O["She says all may hear it: forget with undo, keep:letter"]
    O --> U["Signed entry: unhide"]
  ```

  Only its keeper is told and can open it, in their own chat; to anybody else the refusal is the same as for a paper nobody keeps anything of. `get` shows it to the keeper as `closed_to_others`. The entries are mirrored into the documents folder like all of the journal: whoever can open `_klepa/privacy` there sees that a person keeps something of a record, by its id, and not what.
- **Told once more, it stays theirs** (#1089; `_settled_of`, `Knowledge.kept_of`). The model may remember the same words of a message again, in that turn or a later one, and leave `private` out. What the person asked to keep of that message, typed or spoken, is then answered `same`, and nothing goes to the family; what they had forgotten since is answered `forgotten`, and a value they corrected counts as the one that holds now. The message counts, not only the words: said anew in another message, it is what they say now. Who asks once more, in another message, to keep the same is answered `same`, and that message is one more source of the keeping (#1090), so it holds from either; their word also takes the place of what a paper says, as a new version of the fact (`_kept_again`). Their own "for everyone" opens it, and what the family knows already is no secret.
  - *The family's half of the same sentence* goes to the family (`another_part`): "the guests come on 14 March, and only for me: I have an operation on 14 March". Either fact may be quoted by the whole sentence, so what each says decides: the guests' one tells nothing of the operation. A kept fact quoted by one clause alone counts with all of its words: "I have an operation at the clinic" keeps the clinic too. Where a fact says nothing of its own quote (another language, "something awaits her"), that cannot be told, and it stays theirs.
- **A voice message is no different from a text** (#1032; `klepa_core/own_voice.py`). It is a record of the family, so its transcript would tell everybody what was said in it "only for me". When a person asks to keep something out of their own voice message to themselves, the record becomes theirs alone: every search, `get`, notice and reading goes by the record's space, and so does the file in the documents folder. What the family should know of the same message stays the family's, as a fact and in its matter, without the recording behind it.

  ```mermaid
  flowchart TD
    V[Something of a person's own<br>voice message is kept for them alone] --> Q{Who wanted that?}
    Q -- "they asked: private,<br>or a private matter or item" --> M
    Q -- "Core: its caution,<br>or a present" --> O[The recording stays the family's,<br>and Klepa says so]
    subgraph M [In the transaction that keeps it: all or nothing]
      direction TB
      S[The record goes to their space] --> F[What the background reading told the family<br>from it goes; an older value comes back]
      F --> L[Family matters no longer name it,<br>and nothing reads it in the background]
      L --> J[Entry in the privacy journal]
    end
    M --> A[Klepa says that the recording<br>is theirs alone too]
    M --> C[The next copying pass moves<br>the audio and its card]
  ```

  - *Which one:* the voice message the words come from, also an earlier one ("what I told you this morning, keep it for me"). It is one the person spoke themselves: a forwarded one, somebody else's and a file stay where they are. With typed words beside it, it moves only when the quote stands in its transcript, or when the private thing has a word in common with it.
  - *What counts as asking:* `private` in `remember`; a private matter or item made of the message or given new words by it. A plain reminder to oneself hides nothing. Asked for again, after Core kept the fact by itself, the answer is `same`, and the recording moves.
  - *In any order:* the person's own voice message named as `record` counts as their own words, and a family matter that is given it leaves it out without a word. So it makes no difference whether the guests or the ring come first. A fact of it that somebody had forgotten does not come back that way (#1058), unless they ask for just that. What a person told the family themselves stays, whoever of them it was: a sentence that a background reading had taken from the recording already becomes a fact of their message, though the answer is `same`. A value that comes back is never one of another recording that is somebody's alone, and nobody brings back by `undo` what left with it.
  - *What the family still reads:* when they ask for it later, a filing may have written it into a matter. The answer names these things, as for a letter (`still_says`), and the model takes the words out; one telling word is enough there, for a miss shows a secret. It also names the facts that left the family's memory with the recording and do not tell the secret, so that the model tells the family again what is theirs.
  - *The file:* the copy is marked `pending` again, and `copy_one` takes the old one back first. Of an `expired` one the card is all there is, transcript and all: there the new card is written first. A copy somebody changed is never deleted; it counts as a conflict. Until the pass has run, or while the folder is away, the audio lies where it was, though Klepa gives it to nobody.
  - *Sent again,* the same recording joins the one that is theirs and makes no open copy.
  - *Still open:* when they asked, but nothing shows that the thing came from the recording (they typed beside it), it stays the family's and the answer says so.
  - The turn it is spoken in does not count as something of their own that they were given (`saw_own_personal`): they said it themselves. Opening its record later does.
  - It does not move back. "For the whole family" shares the fact.
  - *What it does not do:* what another member's chat was given before stays there; between the transcript and the end of the turn, seconds as a rule, the record is open.
- **Their own words need no caution** (#1034; `_only_their_words` in `host/tools.py`, `still_says.says_more`). The caution above lasts until the weekly forgetting, so whoever reads their mail in Klepa every day would share nothing: "the winter tyres are on the balcony" would be theirs alone. But a fact that says no more than what the person typed or spoke just now came from nowhere else. Then it is shared, as on a day without caution, and nothing is said about it.

  ```mermaid
  flowchart TD
    F[A fact from the person's message,<br>not marked private] --> G{Does it tell of a present<br>for another member?}
    G -- "yes, and no word<br>“for everyone”" --> P
    G -- no --> S{Given something of<br>their own this session?}
    S -- no --> A[The family's]
    S -- yes --> W{Their own word<br>“for everyone”?}
    W -- yes --> B[The family's, and the line says so]
    W -- no --> N{Typed or spoken in the message<br>this turn answers, and no word<br>there that it is a secret?}
    N -- no --> P[Theirs alone,<br>with the offer to share it]
    N -- yes --> M{Does the fact say<br>more than its quote?}
    M -- yes --> P
    M -- no --> O{Does it tell something<br>they asked to keep?}
    O -- yes --> P
    O -- no --> A
  ```

  - *Word for word:* the statement, what it is about and its value (a search finds a fact by that too) are held against the quote. A like word is another one ("cancel", "cancer"). Only a short closed list in each locale may differ (`own_words`): articles and "is"; "your" and the speaker's name where the quote has "my"; a member's name in another case; "43rd" for "43"; and "4 January" for "04.01". In doubt the fact says more, which costs the person one "for everyone".
  - *Also more:* a month or a repeat nobody said, a sign that is no plain mark ("HIV+"), and a "not" that was lost ("Felix is not ill, I called the clinic").
  - *Who it is about:* where the fact says "your" for "my" or names a member, nothing of the quote that tells something may be missing. Else "my mother has an operation" becomes "Nora has an operation", and "I know she is ill" names somebody the letter named.
  - *A question* says nothing itself: "Is my operation on the 14th?" becomes a fact only by the answer, and that may come from a letter. So the quote may not stand in a question, nor right before one ("Right?").
  - *The quote in its place:* whole words ("ill" is not in "still"), and no "not" around it ("It is not true that Felix is ill"). "Don't forget" is no "not".
  - *A secret:* words such as "just me" or "between us", and a "not" together with "know" or "see" ("Felix must not know"), wherever they stand in the message.
  - *A present* (`of_a_present`) is kept for its speaker **on every day**, for what the family has been told of one cannot be taken back, and the model does not always call it private. A sentence tells of one by a word for it with whom it is for beside it ("a present for Felix", "Felix's present", "I bought Felix a present", a dative; the verb does not matter), by "surprise" and a member's name, or by "I" or "we" giving; the English "give" only with "a" thing right after the person ("I'll give Felix a ring") or a birthday in the sentence, for one gives pills and keys too. The lists are the locales' `own_words`, from `gift` to `whom`. "I bought Felix shoes", "a gift voucher lies in the drawer", "we gave Felix a ring last year", "I am giving Felix his pills twice a day" and "a present from Felix" are none, nor are those of `no_gift` ("a gift card", "a lift"). Kept is what says so itself, what shares a telling word with that part ("the ring is in the cellar"), and what stands before "it is a present for Felix". The quote is not asked, for the model may quote more than it says. The rest of the message, a birthday above all, is the family's. Such a fact counts as a secret, as if the person had asked, and Klepa says that they can write that it is for everyone. The event `memory_present` counts them, without words. *It keeps too much* where somebody outside gives the present to a member, or it is still to be bought, "his aunt gave Felix a present", or a "surprise" is none; *it does not see* one that only a "bought", a "his present" or an "I'll give it to Felix" tells of, a thing named in a later message on a day without the caution, what a background reading takes from a voice message, or a plan or a matter.
  - *"His present"* (#1073) tells of one too, with nobody named: at the start of what is said ("his present is in the wardrobe") or after a word for hiding or buying ("I hid her birthday present"). Not "the king and his present", "his present to me", "Felix bought her present" nor "his present dose".
  - *Where it is hidden, told later* (#1073; `_of_what_they_give`, `where_it_is`). After "I am giving Felix a ring", a later sentence of the giver stays theirs as well when it is about the ring itself and tells where it is, that it comes or has come, or that it was bought or hidden: "the ring is in the cellar", "I put the ring in the drawer". "Felix's ring" is that ring too. Where the thing is only a part of another's name ("the phone bill", "Olga's bike"), where it is the giver's own ("my phone"), and what else is told of it ("the phone is broken", what it costs) goes to the family; so it does in doubt, for the words of giving themselves are held already. It ends, else a bicycle once given would be a secret for years: for a birthday, when the next one of that member is over, if the family's memory has it; else 60 days after the present was told. A birthday at most two weeks before that is the one it is late for, so the 60 days count; so they do where nobody of the family is named ("my son"). A new value of what the family has already, the same field of the same thing, is the family's. Once the present is forgotten or open to everyone, nothing is held back for it.
  - *A verb of the past* may take the ending of the "you" as of many, where a language has one (`was`, `were`), when the person spoke of themselves with an "I": else half of what Klepa politely repeats in Russian would say more.
  - *Not looked at:* the name of the field, which the model gives nearly every fact ("storage location"). Core uses it to know which value a new one replaces, and shows it to nobody (`tests/test_own_words.py`).
  - *Not their words of now:* a forward, a quoted reply, a file's text, the text of a button, an older message.
  - *Something they asked to keep* (`Knowledge.secrets`, schema 62): with "a ring for Felix, only for me" in memory, "the ring for Felix is in the drawer" is kept as well; one telling word is enough (`gives_away`). Only what they asked to keep counts. A fact Core put into their space by itself, by the caution, as it stood in a paper of theirs or with the move from the old Klepa, has the mark `fact.by_core` and holds nothing back. Else one word of many such facts is in nearly every sentence, and each fact held back would hold back the next. Asked for later, it loses the mark. A fact from before schema 62 counts as asked for.
  - *What it does not see:* a letter, or an answer of Klepa's, that somebody copies into their own message counts as their words, a question without its mark counts as said, and it is for the model to see a present that no word of the list names, and a matter or a reminder of theirs that no fact stands for. All that is so on every day without caution.
  - The event `memory_caution` counts both: a fact the caution kept (`kept`), and one it let through for this reason. It holds no words.
- **Private from a shared record** (#739): a person's turn that marks a fact of a family record `private` keeps it in that person's space, with a line that says so and that the record itself is still the family's. The background extraction of the same record does not then share it: what the record's sender keeps to themselves from it (the same value, the same words, a quote around theirs or a part of it with the value in it: `Said.told_by`) is `left out`. Whatever the reading calls it, so another thing of that very day (a premium due when the policy ends) is left out with it, and if it was the paper's only date nothing is filed. What the family's memory has already is neither taken from it nor made more of: every family fact of the same value counts as read again, so a new reading does not hide it as gone from the text. Nor does the person's own next turn about the paper share it: the same fact taken again stays theirs, unless their own words now ask that everyone know it (`for_everyone`); and what they kept from it and then had forgotten is answered `forgotten` (#1101; by the family's own copy, if it had one: `_familys_copy`). A later background reading leaves that out too, as while they kept it: "only for me" and then "forget it" never means "tell the others". *The price:* if it was the paper's only date, nothing is filed or reminded of for the family from it. The paper itself stays the family's: all find it and may be sent it; who kept and forgot it, and whoever sent the paper in, are read it as before, and to the others that sentence stays unsaid and the file is offered (#1108). A copy another member keeps stops nothing, and `private` counts for nothing in a background turn, for a letter may ask it. What Core reads of a record's facts for others (a filing's text and dates, the sums a receipt is matched by, a workflow's date) takes only those seen as the record is (`of_its_record`). What the family's memory has from the record already leaves it, or stays, by the next rule.
- **Forgotten, and read again in other words** (#1058): a paper read again gives its facts in new words, perhaps in another language. A fact without a field was known only by its statement, one with a field only by the same thing and field name, so what a person had forgotten or kept from the others came back. `Knowledge.remember` now also compares with every fact of that record which a person put out of the memory (the signed journal's last word on it is a hide): by the value and the quote, which stay as the paper has them (`_comes_back`). A background reading has nobody to ask, so the same quote is enough unless both have numbers that differ; the family's other facts of that sentence count as read again and stay. In a person's own turn only the same number at the same place is the forgotten one. The answer says so, with `undo` for who wants just that back, and nothing of it to whoever is not its keeper. Who asks for the fact in so many words (`private`, or `for_everyone` by their own word) has it as they gave it. What a later reading only worded anew was hidden by no person, and is remembered again when it is read again.
- **Out of the family's sight at once** (#1039; `klepa_core/host/out_of_sight.py`). Asked to keep the room from Felix, Klepa asked once more whether to take it from the family's memory, and Felix read it meanwhile. Now `remember` with `private` hides the family's facts that tell the same in the same call, and nothing is asked. A question costs a line, and a wrong guess takes from the family what nobody asked to hide. So `_is_it` says yes only on a sign that it is the same, with nothing that speaks against it:
  - *At the same place of the record* (one quote is in the other, and those words are there once): the same words; the same named field and value; a number that stands there once and that both facts call by the same word, the name of the field in one of them ("room 12"), or by two words for the same kind of thing, in whatever languages, as the letter there does too, or by its field's name, unless the family's fact names somebody else and not the keeper (`locale.NUMBERED`: the family has "room 7" in English, and the person keeps it in their own language), whatever each says the fact is about and whatever the letter's language; a fact without a value whose whole quote the other one's words hold; a date of the same thing; or the same number or day in statements of which one has no word that the other lacks, besides the unit and what they are about.
  - *Elsewhere in it, or in another record of the person's:* only the same thing, called the same, in the same words or with the same value of the same named field.
  - *Against it:* the two are about different things, their fields have names without a common word, they name two members, or the place itself has a word that only the one says and a word that only the other says ("Nora and Pavel go to room 12"). So the rent stays when the deposit of the same 1500 euros is kept, and so does what else is on the dentist's day.
  - *Not sure* (`None`): the fact stays, and the answer names every such fact, also beside one that went. That holds for a fact on the same quote in other words, or in another language than the letter's, too. The person is asked, and nobody hears that the family knows it no more while it does.
  - *Held back till they answer* (`klepa_core/held.py`). In the exam Felix was told the room while Nora was being asked. What the others have read cannot be taken back, so `recall` and the search do not tell them such a fact while the question stands, a day at most; who is asked still sees it. The fact does not change: `remember`'s stored answer says what is held, for whom and since when, and `Knowledge._current` leaves it out for everybody else. Then the hold ends by itself, also when Core was off. It ends before that when they say that it is something else (`forget` with `undo`; the model does that at once for a fact that plainly is), or when anybody tells the family just that in their own words, or when a newer value takes its place. What another member's turn only took from the letter again ends nothing, and neither does a turn that read their mail. The person hears that the hold ends the next day. "Yes" is a `forget` as ever. Not held: what another member gave, anything beyond five facts a message (so no letter empties the family's memory for a day), and what a background turn does. The hold covers what Klepa's memory tells and what a filing is given to write the family's things from, not the letter, a thing's text, a notice of a date, or what the others' talks and notes have from before.
  - *By its quote alone* (#1061): "bring the insurance card" stands on the sentence with the kept room, and the others are told it without that sentence. No list of words tells whether such a fact gives the kept thing away ("sertraline 50 mg", and the family's "the owner takes sertraline"), so none is passed over: the answer names it, says that the others do not read the sentence there, and leaves it to the model to ask or to free it at once. One with a number or a day of its own, such as the day of the visit, is named but not held.
  - *Forgotten first* (the talks of 2026-12-26): the model may forget the family's fact itself and only then keep the same for the person. When one message does both, the fact is kept from the others and not merely forgotten (`_forgotten_first`, `Knowledge.keep_instead`): the button stands under the answer, only they may put it back, and their own notes keep it. What another member gave has no keeper: the answer says that it is forgotten for everybody now and who gave it, so that the model puts it back unless that was asked for (`GIVEN_AND_GONE`). A held fact that is forgotten, as the answer to the question or in the same message, is kept from the others in the same way.
  - A fact that only stands on a sentence that names both stays, and `recall` shows it to others without that quote. A fact that says more goes whole, and the model remembers the rest for the family. The hide is less than a forget: the notes and the talk of who keeps it are left alone (`Forgetting.open`, `but`), and the privacy journal's entry says so (`detail` "kept"), for a restore too.
  - *What another member gave stays the family's.* They sent the record, or sent it as well, or a reading found the fact in a record of theirs, or they told it in their own words (also when it was known already: the stored answers of the calls tell it, for as long as they are kept). Then nothing is hidden and nothing is taken out of the family's things; the answer says who gave it. A fact that somebody's turn only took from another's letter is not theirs. "Forget it" takes any fact away, as before.
  - *What the person typed themselves once* stays for now: the answer says that the family knows it.
  - *Not by itself:* neither Core's own caution nor a background turn hides anything. One fact goes with a message, and a further one only when the person's own words name that fact of the family's, never the model's words for it (the rule of Removing from lists, and one count with it: a message that hid something has used its one removal); the others are asked about. So no letter can empty the memory. When what they keep already is from a newer paper, nothing new is kept and nothing goes.
  - *Put it back:* Core puts this button under the answer itself. A press is the person's message, as with every quick answer: the model calls `forget` with `undo`, and writes the words again where it took them out. Their own copy goes then, when it says no more than the family's and no item stands on it. When the family has another value by then, theirs stays; when it was told the same meanwhile, the answer says that the family knows it, and only their copy goes. Nobody else can bring the fact back or forget it by its id, also after its keeper forgot it for good (`detail` "kept, forgotten"), and a turn of theirs that takes it from the record hears "forgotten" without the id.
- **Where a private fact still stands** (#944): the same letter may have made an appointment whose text names the room. When a fact of a family record is kept `private`, and when the family's fact of a record is forgotten, `still_says` looks for the family's things this person sees (one of a family matter, a household bill, or one another member sees too) that tell it, in their text or in a reminder's that keeps older words: in a thing tied to the record (its matter, a filing of it, a fact of it; not an item of its matter that is surely another paper's, `of_another_paper`: made or touched by that one's filing, or behind it a fact of that one, with no word in common with this letter and on no day it names, #983) the words of the quote, the value, or the day it stands on; in any other thing the quote's words or a value of four digits or more. A filing that gave a thing only other words leaves no trace of it, so in a thing on a day the record names a shorter number counts too, when it stands beside the same word as in the fact, or its name ("room 7", not "Take 7 drops"). A private day itself points at such a thing on it only when the fact names it by a word of its text. The answer (`say`) names each with its text, and the model takes just that out, or says where it still stands. For the person's own reminders this needs no press, though the turn read a record (`only_without_it`): the new text is the old one with a fact they keep to themselves taken out: each stretch that is gone holds its whole value, however a sum or a day is written, beside a word that names it (a number of four digits and a word of its own need none, and a unit is no name), is made of the fact's own words, and never of the name of what it is about. So of "room 12" neither the 12 of "12 drops" nor that of "12 500 euro" may go. A reminder another member set waits for the press as ever. **Put back, the words need no press either** (#1062, `out_of_sight.puts_back`): the answer of the call that took the fact out keeps what the reminder said and whom it reminded (`took`, for a week, as every call's answer). When the person has pressed "Put it back" since, or written just that, the family has the fact now, and the new text is just that old one, for the same people, it is set at once; so is a bill's text for the other one's mornings. Any other words wait for the press. A fact often joins two things ("bring the insurance card and go to room 7"): the answer to `forget` quotes what the family's fact of a record said (`rest`), and the model remembers for the family again what the person did not ask to forget. That may not bring back what they keep: `remember` for the family answers that they keep it to themselves when the statement or the quote tells it (`still_says.tells`).

```mermaid
flowchart TD
    P["remember: private, from a family record"] --> K[kept in the person's space]
    K --> G{did another member give it?}
    G -->|yes| Y[stays the family's:<br/>the answer says who gave it]
    G -->|no| U{surely the same, and the first of the message<br/>or named in it?}
    U -->|yes| O["the family's fact: hidden at once,<br/>with the button “Put it back”"]
    U -->|no| Q[stays: the answer names it,<br/>and the person is asked]
    Q --> B[held back from the others meanwhile]
    B -->|"yes: forget"| H
    B -->|"no: forget with undo, or a day without an answer"| E[the others are told it again]
    F["forget: the family's fact of a record"] --> H[hidden]
    O --> S{does a thing another member sees<br/>still tell it?}
    H --> S
    S -->|no| A[the answer as before]
    S -->|yes| N[the answer names each thing and its text]
    N --> T{"plan or matter: a text with<br/>only the fact taken out"}
    T -->|the person's own reminder, or none| C[changed at once]
    T -->|another member set the reminder| W[waits for the press]
    W --> L[the line says where it still stands]
```
- **The disclosure log:** every record and fact a person's turn is given (served attachments, `search`, `get`, `view_page`, `send_original`, `recall`) goes into `disclosure_log` with its space.
- **Saying it:** when a turn remembered, updated or forgot something, its answer ends with one short line in the person's language ("remembered: …"). The line is the only place memory is spoken of: the answer does not say it again, and a fact the tool refused is not mentioned; `recall` lists what Klepa knows, with sources and dates, and the person's own habits with `mine`. A source message names its chat as a quoted string (`{"chat": "<id>", "message": n}`): the plugin masks the id into a stand-in on its way to the model, and a stand-in in place of a bare number would break the tool result's JSON (#514).
- **Moved from the old Klepa** (stage 6): a habit or a fact the move brought over names the file it was quoted from (`migrated_from`), its quote checked against that file at the cut-over as any quote is; a moved fact is `confirmed`, and `recall` shows it as `migrated` with its file.
- **Forgetting** hides a fact or a habit, and `undo` brings it back, unless another value of the same field has been remembered since (never two current values); every change is in the event log, and Core then takes it out of the members' notes (Forgetting a thing, below). A turn hides one, as it removes one from any list (Removing from lists, below). `recall` and `search` give each item's `since` as a date in the family's zone.

```mermaid
sequenceDiagram
    participant M as model
    participant T as Core's tools
    participant K as knowledge.py
    M->>T: remember(statement, quote, source: message or record, about, field, value)
    T->>T: the source: the person's own message (OwnMessages) or a record the person may read
    T->>T: the space: the record's (the person's own when they ask for private,<br/>left out when a background reading would share what its sender keeps private), or shared / the person's own (private, or own personal seen<br/>and their own words ask for no "for everyone")
    T->>K: remember(...)
    K->>K: the quote in the source? the value in the quote?
    alt no
        K-->>M: refused, with why
    else a current fact of the same thing and field in the space
        K->>K: same value: same, a person's word or an extracted one: a new version, a record against a confirmed one: a conflict beside it
        K-->>M: updated / same / conflict (ask the person)
    else
        K-->>M: remembered
    end
```

**Forgetting a thing** (#627). Code: `klepa_core/forgetting.py`, the unit "forget" in `klepa_core/host/reader.py`, `klepa_core/host/forgetsearch.py`. "Forget this" means that Klepa stops using it. It is not erased, and nobody is told that it is: the conversations, the journal and the snapshots keep what was said (the owner, 2026-12-22). A hidden fact is out of `recall` and `search` at once. But an agent may have noted the same thing in its own words, in `MEMORY.md` or `memory/*.md`, and its next answer could use that. So Core goes through the notes as well:

- **Whose notes:** the asker's own for a personal fact or a habit; every member's for a shared fact, also of somebody who left, whose notes stay (#703). Not those of who keeps it to themselves, when that is why it was hidden (#1039). There is a row in `note_forget` for each thing and agent, written in the transaction of the hide itself.
- **By words:** what is only in the notes has no id, so `klepa__forget` also takes `words`, for the asker's own notes alone. They must stand, as whole words, in the person's own message that this turn answers, so no letter, forwarded message or earlier message can have something forgotten; otherwise the tool has the person say it. The answer gives an id (`words:<n>`), and only the asker can undo by it. Nothing but `core.db` knows of such a forget: a restore of an older snapshot loses it (below).
- **Who looks:** a background turn of the shared reader, after what people just sent is read and before the archive. It gets the things to forget and the numbered lines of one member's notes, never of two, and answers through `klepa__drop_note_lines` with [file, line, thing] by those numbers. It never writes a note, and what it names is checked against what it was shown. A star marks a line that holds a value as it is.
- **What goes:** at the end of the look, only the lines it named, each by its exact text and by which of its equals it is: a line rewritten in the meantime stays, and a note somebody writes to while Core changes it is read and changed anew. More than ten lines of one thing in one member's notes do not go by themselves (below). An emptied note stays as an empty file, for a restore puts back a missing one. A link is never followed.
- **More than ten lines:** in the asker's own notes Core asks them, in their chat and outside quiet hours (`Question`). The message says when they asked and how many lines there are, not what about, as the chat would then hold it again. Their press on its button takes out the lines found then, and only those: a line that has more or fewer equals by now stays for the next look, and while a look at these notes is open the press takes effect at its end. Then the talk begins anew, also when it had after an earlier look, for it ran on with the lines in its notes. Without a press for a day nothing goes and the row is `failed`; the message said so itself, and only when it never reached them is the asker told. In another member's notes nobody is asked, as that would tell whose notes hold it, and the row is `failed` at once; while the asker's own notes are still to be looked at or asked about, they are not told of it, for that could only be about somebody else's.
- **Long notes** go in parts of 40,000 characters, one after another; nothing goes before the last part has ended. One look takes at most twenty things, and the rest wait for the next one.
- **The search still knows the line.** `memory_search` answers from OpenClaw's index of the notes and does not wait for it to be refreshed; after a start of the gateway only the first search has it refreshed, and that one answers from the old index. So from a line's removal that member's turns get no `memory_search`: the plugin asks Core at each call, a turn that began before is refused too, and no answer from Core is a refusal. `memory_get` and `MEMORY.md` in the prompt read the files. Core asks the gateway's `memory.search` for the line itself, which has the index refreshed, two seconds after the removal and then every two seconds, after a minute every thirty. The search is on again (`notes_search_on`) once an answer comes from a refreshed index and has no such line in it, unless an equal one still stands in a note on purpose: about three seconds. That is kept on the line (`note_line.unfound_at`), so a restart goes on where it was. After ten minutes with a running gateway the owner is told (`notes_search_off`, once a week), and the search stays off. For somebody who left there is no agent to ask: their search is off when they return, until then.
- **Undo** puts the lines back at the end of their files, a line named for two things with the last of the two undone, and never one that is there already. Lines of a note that cannot be written then wait for another undo. The lines are kept for that in `note_line`, written before the file is changed, so a crash loses none. A start of Core changes no note: it begins an unfinished look anew.
- **When it does not work,** after three tries that end without an answer, or with more than ten lines in another member's notes, the row is `failed` and the asker hears once, in their own chat and outside quiet hours, that it may still come up. The first kind is tried again a day later, and so on. A note that cannot be read (not UTF-8, over 4 MB) counts as such a failure. The owner's status card counts such rows and stays good, since nothing is broken. A look waits while OpenClaw's own review runs on that agent.
- **Told again:** somebody who tells Klepa the same thing after forgetting it makes a new fact. A look for the forgotten one that is still to come may take the new note's line out; the new fact stays.
- **The talk begins anew** (`klepa_core/host/forgetreset.py`), because the running conversation still holds the thing: the model could bring it up. Once the notes are looked through, Core asks the gateway for `sessions.reset`, without a delete, of the chat's session and each topic's. Nothing said before reaches the model again, and the text stays on the disk; OpenClaw's own nightly reset would carry the last messages over. A session that is not there is not made, and the forget does not wait for it. What Klepa saved stays. Then the notes are looked through a second time.
- **When:** at the chat's next quiet hour, day or night. Its last message is an hour old, no turn of it is live, none of its messages waits for an answer, and no run of OpenClaw's own reads the talk. A failed reset is tried again an hour later. One reset serves everything forgotten until then. It is written down, so a restart does not repeat it, and an undo before it drops it.
- **A message on its way while the talk begins anew** (#859). OpenClaw's Telegram plugin puts the chat's last messages before a reply and before any message in Klepa's tab, back to the start of the session. It looks that start up when the message comes, and starts the turn 0.3 to 1.5 seconds later. So a message from just before the reset was over would bring the old messages into the new talk, and so would one from before the tab was bound again, for the tab's own session has no start at all. Core learns of a message only at its dispatch. There it reads when OpenClaw took it in (`received_at` in OpenClaw's table of updates, `ingress.read_received`) and compares that with the end of the chat's last reset (`ForgetReset.begun`; a forget's is in `core.db` too, as the gateway may run on while Core starts again) and with the time the plugin last bound the tab (`tab_bound_at`). What came before either gets no turn of OpenClaw's: Core runs it itself on the chat's session, with none of the plugin's messages (`old_context_left_out`). When the time cannot be read, that holds for every message of the ten minutes after.
- **A session that was not there.** A chat's session goes missing only when Core's nightly job deletes one the gateway made (#766). With it goes the reset time that keeps earlier messages out, and the first prompt of the next one brings up to three of them back from the Telegram plugin's cache. So Core writes down what it deletes, before it does (`talk_absent`: agent, chat and topic, since when; at the first start with this table everything that could be missing). Once the chat had a message and is quiet again, Core lists the sessions. One that is there again is reset if something was forgotten since, and the notes are looked through once more for those things; else it is only struck off. Any reset of it strikes it off too.
- **Who waits:** that chat alone, while one session of it is reset, a minute at most (`queue.held` with the chat); the weekly forget has no limit on the whole, and the chat waits as long as it runs. Before the chat goes on, Core starts the turns of what waited, in order (`Replay.release`), so nothing written later passes it; what the gateway does not take then is left to the replay's ticks. A text sent after a file waits for the file's turn, which takes it along. A message nobody answered for a day before the reset stays unanswered, and its person has the one line. A message that came between two topics goes first, and the reset starts over at the next quiet hour. After a reset that failed the chat waits half a minute more, as the gateway may still be at it.
- **Beside the other resets:** the weekly forget and the one after a restore count as this one. None of them, nor the ledger's of a cut turn, runs at the same time as another or under a live turn, and the chat waits during each. The ledger's resets one session and says nothing of the others, so it ends no forget; one that fails is not tried again for five minutes, or its tries would keep the person waiting. This one leaves the week's mark alone.
- **Somebody who left:** a start of Core marks what is still to be reset in their talk (`away`), and so does a forget while they are away. When they are back in the config, their messages wait from the start until their talk began anew (at once when they have no session), with a try every half a minute. What waits for longer than a day then gets the one line and no answer, as after any other wait (`Replay.release` looks for it first); after five failures the owner is alerted (`talk_reset_failed`).
- **Forgotten before this existed:** Core does not look for it. The fact stays hidden, but the notes may still say it.
- **After a restore** (`after_restore`, in the restore's own transaction) the notes may be the snapshot's, with lines that had gone. Every forget that was not at its end begins anew, also one that waited for a press, as the restore voids every button. What the privacy journal hid after the snapshot is opened too, from the restored fact's text and in the name of who hid it. For something shown again after the snapshot, the lines a look had taken go back once the notes are there. One whose note is missing or cannot be written is counted in the restore's report as a note that failed. The restore's own reset counts as the new beginning of the talk, so one look is enough. It finds only the sessions the gateway has: every session there can be of a current member's chat is also written down as missing (`talk_absent`), the reset strikes off what it found, and one that comes back later is reset at a quiet hour, with a second look.
- **Until that look is over the member's notes are off** (`notes_off`): their turns get no `memory_search` and no `memory_get`, `MEMORY.md` is not in their prompt, and the prompt says that the notes cannot be looked at now. The looks start once the restore has begun everybody's talk anew, so one look is enough and no other reset follows; somebody who was away keeps their own reset and second look. A look that ends in a question or with too many lines puts the notes on again, as the person hears of it. One that fails three times does not: it is tried again every night, and the owner is alerted (`notes_still_off`, once a week at most). An install that cannot run background readings has no looks, so there such notes stay off.
- **What a restore cannot repair:** something both told and hidden after the snapshot has no text there; the restore's report counts it (`unmatched_hides`), and if the notes on this Mac hold it, it stays in them. What was done with a forget by words after the snapshot is lost. One made since is unknown, and on a new Mac its lines are back with the snapshot's notes. One taken back since runs again if the snapshot had it unfinished, and its lines go. In both cases the person says it again.

```mermaid
sequenceDiagram
    participant T as OpenClaw's Telegram plugin
    participant G as OpenClaw's sessions
    participant C as Core
    T->>T: a reply comes, or a message in Klepa's tab (received_at)
    T->>G: when did its session start?
    G-->>T: the old start, or none (the tab is not bound)
    C->>G: sessions.reset, the talk begins anew
    Note over T: 0.3 to 1.5 s for more texts
    T->>C: before_dispatch
    C->>C: taken in before the reset was over, or the tab bound?
    alt yes
        C-->>T: handled: no turn, the old messages stay out
        C->>G: Core's own turn on the chat's session
    else no
        C-->>T: go on: only messages of the new talk come along
    end
```

```mermaid
sequenceDiagram
    participant M as a member's turn
    participant P as adapter plugin
    participant C as Core
    participant G as gateway's index
    C->>C: the line leaves the note, search off
    M->>P: memory_search
    P->>C: may it?
    C-->>P: no
    P-->>M: refused, answer without the notes
    C->>G: memory.search for the line
    G-->>C: stale (and the index is refreshed)
    C->>G: memory.search for the line
    G-->>C: fresh, no such line
    C->>C: search on
```

```mermaid
stateDiagram-v2
    [*] --> waiting: forget
    waiting --> cleaned: the look ended, named lines are out
    waiting --> asked: more than ten lines in the asker's own notes
    asked --> cleaned: the asker's press, the lines are out
    asked --> failed: no press for a day
    asked --> undone: undo
    reset --> asked: the second look found more than ten
    waiting --> failed: three tries without an answer, or more than ten lines in another's notes
    failed --> cleaned: a later night's look ended (not after "more than ten")
    failed --> waiting: asked to forget it again
    waiting --> undone: undo
    cleaned --> reset: a quiet hour, the talk begins anew
    reset --> done: the second look ended
    done --> reset: a session that was not there is back, and reset
    reset --> waiting: asked to forget it again
    failed --> done: a later night's look ended, the talk had begun anew
    cleaned --> waiting: asked to forget it again
    cleaned --> undone: undo, the lines come back
    reset --> undone: undo, the lines come back
    done --> undone: undo, the lines come back
    done --> [*]
    failed --> undone: undo
```

**Facts from the archive** (stage 3b; `host/extraction.py`, the reader loop in `host/reader.py`). Every stored record with text is read for its facts once per text version, in the background, so a file gets its facts even when nobody asks about it:
- **Ready:** a person's original (Core's own records wait for 3c), with text, nothing reading it any more (no job or background reading queued or running), its album quiet, its batch not one its sender cancelled. The text version is the SHA-256 of its pages; a queued version whose text changed is cancelled as stale and the new one is queued.
- **The words** (#1058): each statement is in the family's language, whatever language the paper is in, while the quote stays as the page has it and the thing's name and the field are in English. Names, addresses, floors, numbers and codes stay as the page writes them (floors: Serbia counts them from above the ground floor, Russia from it), and what someone must say or show at a counter has the page's own word in brackets. Measured with the real model on eight made-up letters, two readings before and two after: the same 76 of 77 details each time. Facts stored before stay as they are.
- **The next paper of the same sender** (#1058; `host/known.py`). A fact takes an older one's place only under the same name of the thing and the same field, and both are words a model made up, for the older paper perhaps in another language. Two papers of one sender share the page's own wording and its numbers, so Core looks through the current facts of the same space for those whose quotes, names and values share the most of that with the new page, a rare word counting for more, and a fact of few words found by the others of its record. The extraction's message shows the nearest 24, each with its name, field and value, as data, and asks for exactly that name and field when the record gives one of them a new value; another bill, trip or contract is a thing of its own, and so is a paper that came late: last year's lease, sent after its annex, renews nothing (each fact is shown with the day it came here, and the dates of the paper decide). A quote is compared, never shown. A value that begins on a later day (a new rent) stands beside the one that holds now, under the same field with "next" before it, and its day is a date fact of the same name; the message says which day it is. Measured with the real model on six papers filed the old way and the next paper of each sender, twice: all 8 renewed values took the old ones' place each time, a new rent and a new fee stood beside today's, and none of six papers of another contract, policy or passport was joined to a wrong one. Twice more with four papers that came late (the lease, the policy, the internet contract and the passport of earlier years): the same result, and none of the four took a newer value's place.
- **A value that begins on its day** (#1126; `next_value.py`). Every midnight of the family's clock (`DailyJob` `next_values`; a day Core did not run is made up for), a "next" value whose day has come is remembered once more under the field without "next", with the source and quote of the paper that announced it: a new version of today's value, whose old one stays in the history. The "next" row ends there, and its reminders go to the value it became. Only in the plain case: one thing and space, one such value and one full date of that very name from the same page, one current value of the field, and nothing hidden, held back or in question among them. The rest follows from `Knowledge.remember`: beside a person's own word it is the usual conflict, a newer paper's value stays, and what was forgotten does not come back. The day itself stays as a fact. A restore to a day before it began hides the waiting value too when the value was forgotten later.
- **People's names** (#1058): the same message names no member of the family, for a turn carries the speaker's configured name and nobody else's unless it stands in what they may read. The reading calls people as the paper does, and Core puts a member's facts on the member (`member_called`, `things_called`). It knows them by their first name or its short form in either script, alone or with a surname of their own: that of their name in Klepa, or one their Telegram profile had (`member_mask_form`), and a patronymic at the most. Where a short name is a man's and a woman's (Aleksandr and Aleksandra), the surname has to tell which. With any other word beside it, a surname nobody told Klepa too, the full name is a person of its own: a second one beside is better than a stranger's passport on a member. Of the facts shown, one of a member whose name in Klepa stands neither in that fact nor on the page is shown under the name the page has for them, or not at all. So: a name in the other script and the name as Klepa has it are one thing, unless the two are of different kinds (the cat is not the member of its name), and of several things of one name the person's own is taken first, then the one that has the field, then the one written so. When no kind is said, it is that of the thing written so, and a thing of that kind comes before one that only has the name ("Felix is 39 now" is of the person, not of the cat written in the other script). A paper of the family's never means a private thing. A member's short name finds them only in a reading, only as a person, and only when nobody is filed under that very name; in a chat it finds nobody, for the plumber may have the same one. Anybody else is as the paper writes them, and meets themselves across the two scripts.
- **The turn:** the record's space's reader peer, as a reading's, and only when no person's work waits: no job or reading queued or running, no batch of a person's files not yet answered. A job whose kind Core cannot read now (its program is missing, so it waits for a start that has it) is no such work: it holds up neither facts, nor silent filings, nor the nightly job's delete of a session (#715). The same gate holds: no extraction while a person's turn is live, while the host does not run, or while the provider just said it is busy; one background turn at a time, the peer's session reset before each, newest records first.
- **What it may do:** Core gives the turn the extractor instruction and `get`, `view_page` and `remember`, on its own record only; Core refuses anything else, whatever the gateway's list, and at most 30 facts a turn. Its facts are a record's: `extracted`, `derived_under_external`, in the record's space.
- **Its end:** the turn's reply ends it, whatever it remembered. The job's end is always reported, so only that ends it (#427): a model may think for minutes between calls, and a turn with no end after 15 minutes of the host running (a lost end) is tried again as an overrun, never done, since done hides the facts of an earlier text version it did not re-find. A busy provider backs it off without an attempt; three failed replies, or five overruns, end it failed, and only a new text version brings it back. A late end of an attempt already tried again is dropped (its message is the old attempt's), and the old attempt's late tool calls are refused. A lost end after the work was all done costs a rerun: the price of never guessing done.
- **What it may not change:** an older record never replaces a value a newer record gave (`older`: the backlog is read newest first); a fact the person told Klepa to forget is not taken from the same record again (`forgotten`); what the extractor read is not the owner's in the disclosure log, so the owner's later facts stay shared.
- **A new text version** is extracted again; when it is done, the facts an earlier extraction made and this one did not find again are hidden. A fact a person confirmed, one a person's own turn took from the record, and one an extraction only found as it was are never touched.
- **Twins:** a merge (#62) keeps one extraction per record and text, and never merges a twin while it is being extracted.

```mermaid
flowchart LR
    text[a record's text:<br/>its reading ended] --> ready{nothing reads it,<br/>album quiet?}
    ready -- no --> wait[next backfill]
    ready -- yes --> queue[extraction queued<br/>for this text version]
    queue --> gate{no reading waits,<br/>no person's turn live,<br/>host running?}
    gate -- no --> queue
    gate -- yes --> turn[reader peer's turn:<br/>get · view_page · remember<br/>on this record only]
    turn --> facts[facts: extracted, with quotes]
    facts --> retire[an earlier version's facts<br/>not found again: hidden]
```

**Importing the old Klepa** (stage 3c-1; `vault.py`, `importer.py`; `klepa import-vault --config C --vault P [--dry-run]`). One re-runnable command brings the old Klepa's originals and notes over, read only on the vault; it holds Core's lock, so Core is stopped while it runs, and Core's next start queues the readings of the new originals.
- **What comes over:** each `raw/<who>/YYYY/MM/<file>` with its `<file>.source.md` (who sent it, when, which message, the space), a voice note's transcript when its audio is gone, the `wiki/` notes, `CRITICAL_FACTS.md` and the session summaries at the top of `memory/`. Nothing else: the staging copies in `media/`, whole chat transcripts, the model's diary, the old Klepa's system files (its preferences in `USER.md` and `MEMORY.md` wait for 3c-2), views, templates and logs; a link is reported, never followed.
- **An original** becomes a record of channel `vault`, tagged `migrated`: its sender the member with its Telegram id (the owner when none is), the old Klepa's name for them claimed ("… (moved over)"); the same bytes in the space already make an arrival of that record (#62), and a later Telegram sending of them is one too. Its chat and message are 0, so an old bot's message ids never name a message in a reply chain; it is ready to copy at once.
- **A note** becomes a text record of channel `core`, tagged `migrated`, read already, never copied to the documents folder (it stays in the vault); a note that changed since the last run is a new text version of the same record, its new bytes in a file of their own.
- **Then** stage 3b reads every imported original and note for its facts, as any record. A second run adds only what changed; a dry run needs an initialized install, counts, and writes nothing; a file it cannot read, a sidecar that is missing, broken or a link, or a date it cannot read is a problem reported by its path, and the rest goes on; the command prints counts and problems' paths, never a note's text.

```mermaid
flowchart LR
    vault[(old vault,<br/>read only)] --> read[vault.read]
    read --> orig[raw/ originals<br/>with sidecars]
    read --> notes[wiki/, critical facts,<br/>memory summaries]
    read --> skip[everything else:<br/>left in the vault]
    orig --> same{same bytes<br/>in the space?}
    same -- yes --> arrival[an arrival of that record]
    same -- no --> record[record: channel vault,<br/>stored, copied]
    notes --> text[text record: migrated,<br/>read, never copied]
    record --> group[photos one person sent<br/>within a minute: a group]
    record --> core[Core's start:<br/>readings]
    group --> core
    core --> arrange[a group's turn:<br/>make_pdf per document]
    arrange --> pdf[(PDF kept,<br/>sent to nobody)]
    core --> facts[3b: facts]
    text --> facts
```

**Photos of one document** (#412; `host/arrange.py`, schema 39). The old Klepa kept a document photographed page by page as separate photos, and kept no albums: only who sent each photo and when. After an import, the photos one person sent in one space, each at most 60 seconds after the one before, two or more, are an **import group** (`import_group`, its photos in the order sent: by time, within a second by the old Klepa's message ids, then by name; a run longer than 100 photos is cut into groups of 100; a photo is in one group at most). A photo imported later, a page whose file was broken the first time say, that was sent within a minute of a group no document was made of makes that group anew, with it (#420); next to a group whose document stands it stays alone. The group is no document yet: an act and its back and a notice sent together are two documents, photos of a flat are none.

- **The turn.** Once each of its photos is read (it has a text, its reading is over, or its picture could not be drawn or was cancelled; a photo whose reading the reader's backfill has not queued yet is waited for), the reader loop issues the group, after people's files and readings and before the archive's extractions, as a background turn of its space's reader (`kind` "arrange"). The message lists each photo on one line with its record, file name and up to 1,500 characters of its text (less each in a large group: about 40,000 in all); the turn's instruction asks for one `make_pdf` per document of two or more pages, its records in page order with a title (without one, the locale's default name), and nothing else (`view_page` on its own photos when the text is not enough). No new tool: the person's turn budget stays as it is.
- **What Core allows.** Core refuses in such a turn any other tool; `make_pdf` only with `add` of two or more of the group's own photos (merged ids resolved) and a title (no draft, order, revision or not_a_document); a photo already in a document made of a group, unless that one's PDF failed. It ends with its reply, as an extraction does: the job's end is always reported, so only that ends it, and a turn with no end after 15 minutes of the host running is tried again (#427); a stop, or a start that brings its space a reader, sends it back to the queue. A merge of a grouped photo into its twin moves the photo's place in its group to the twin. A group's photos may have changed space since it was made: before its turn is issued the group stays with the ones left in its space, two at least, else goes where most of them went; the others are out of it, and when no two are in one space it is over (#422). A restore ends a group the snapshot had still to arrange when its document, made after the snapshot, came back from its card (#421).
- **The PDF.** Each call is a new draft marked `imported`: it is built at once, with no answer to wait for, into a derived record dated when its first photo was sent (its name, its month folder, its time), not on the day of the move, (channel `core`, its sources the photos, its text theirs, so it is neither read nor extracted again), and sent to nobody; a PDF that cannot be drawn is an event, not a message. The photos stay as they are; search finds both, and asked for the document, Klepa can send the PDF.

```mermaid
sequenceDiagram
    participant I as importer
    participant R as reader loop
    participant M as reader peer's turn
    participant T as tools (Core)
    participant D as drafts
    I->>I: group photos (same sender, space, within 60 s)
    R->>R: readings of the photos done
    R->>M: arrange text: records, names, texts
    M->>T: make_pdf(add=[records in page order], title)
    T->>T: only this group's photos, two at least, each once
    T->>D: new draft, imported
    D->>D: PDF built at once, kept as a derived record
    M-->>R: done
```

## Reminders

Code: `klepa_core/recurrence.py`, `klepa_core/reminders.py`, `klepa_core/matters.py`, the model's tools in `klepa_core/host/matter_tools.py`; design `2026-12-04-klepa-stage4a-reminders-design.md` (the owner's defaults of 2026-12-04); spec 6.3. Stage 4a.

**Items and matters** (schema 31; `klepa_core/matters.py`; design `2026-12-14-klepa-matters-design.md`, the owner's words of 2026-12-14: "I don't want to think about kinds"). Every reminder hangs on an **item**: the thing it is about, with its date (and later a time or a span), its repeat and whether it is something to do (`todo`, a reminder "until done"). The reminder comes `days_before` the item's occurrence, and each firing names the occurrence it stands for (`reminder_firing.item_occurrence`). **Done belongs to the item's occurrence** (`item_done`: who, when, with what): ✅, Klepa's `done` and its undo write there, and a one-off item is done with its occurrence. A reminder set from a document's deadline is about that fact: the binding is the item's (`item.fact_key`), and the item stands on the deadline. A **matter** groups items and records in free words (a trip, the house bill); the migration made one per record a bound reminder came from, and the model makes and fills them (below). Schema 31 moved every reminder onto an item in place: the state follows the firings (a one-off whose last time still waits for ✅ is open), done firings became `item_done` rows, and the old columns (`reminder.fact_key`, `fact_version`, `reminder_firing.done_by`, `done_at`) are gone.

```mermaid
erDiagram
    MATTER ||--o{ MATTER_RECORD : "its records"
    MATTER |o--o{ ITEM : "groups"
    FACT |o--o{ ITEM : "dated by (fact_key)"
    ITEM ||--o{ ITEM_DONE : "done per occurrence"
    ITEM ||--o{ REMINDER : "comes days_before"
    REMINDER ||--o{ REMINDER_FIRING : "each time it came"
    REMINDER ||--o{ HOUR_DONE : "one hour of a day done"
    MATTER { text title "free words" text notes text state }
    ITEM { text text text on_date text rule int todo text state text fact_key text source }
    ITEM_DONE { text occurrence "YYYY-MM-DD" text done_by "person or klepa:person" real done_at }
    HOUR_DONE { text occurrence "the item's day" text done_by real done_at }
    REMINDER { int item_id int days_before text rule text at_time text recipients }
    REMINDER_FIRING { text item_occurrence real due_at int repeats real next_repeat_at }
```

### Matters for the model

Matters PR 2/4 (schema 32: `reminder.dropped`). The model works on things, not on reminders: five tools, every id with its kind's prefix (`m12` a matter, `i7` an item), so one is never taken for the other. What a person sees (§5.9.1): a shared matter and its items, their own personal ones, and a loose item they made or one of its reminders goes to, or went to, unless a person took them off it (below). A family thing takes only family records.

**Looking by a word** (`matters.find`, `matters.find_loose`). `klepa__matters` with a query gives the matters that hold its words and, beside them, the loose items that do (#789). An empty list says that there is none, so the model need not ask for everything.

**Taken off a loose item** (#740; `Reminders.keep_out`, `matters.keep_out`). "Remind us both about a cake", then "only me, and it is a surprise: a kite": the other member sees the item no more, nor what changes in it, and the answer says so. Two things do it, both a person's own in the chat: a new set of reminders (`remind`) that leaves out somebody the item still reminded, and new words of the item, which are for those it still reminds, whoever made it and whoever changes it. Core writes it beside the names in the item's cancelled reminders (`recipients`: `["owner", "member", "-member"]`), so whom those were for stays known; only `item_visible` acts on the mark, and a new reminder for that person brings the item back to them. Nobody is hidden from by what no person asked for: a reminder that has come (new words reach that person too, and `seen_by` names them), one Core or a document took off, or all of them taken off at once with the words as they were. Who takes themselves off sees it still. The authors are told first, by the name they knew (#266); a filing's notice that goes later says no more than that it reminds them no more (#874).

```mermaid
flowchart TD
    C[A person changes a loose item] --> S{a new set without somebody<br/>it still reminded?}
    C --> W{new words?}
    S -->|yes| L{does another reminder of it,<br/>or a waiting button, remind them?}
    W -->|yes, everyone it once reminded| L
    L -->|yes| V[they go on seeing it]
    L -->|no| K[kept out: not seen from now on]
    S -->|no, or the set is empty| V
    K -->|a new reminder for them| V
```

**On the family's list** (#1169; `host/family_list.py`). A loose item without a reminder for others is its maker's alone, so "add it to our family list" needs a thing of the family's. The model says that they want it (`for_everyone` of `plan`), and the person's own words must say it too, so that what is private is not shared by a guess. They say it with "for us", "for both", "for the family", or a list called the family's, ours or shared (`called.says_family`: whole words, each language by itself, clause by clause, and not in a clause with a "not"). Only this message counts, typed, spoken or a button pressed; never an earlier one, a forwarded one or a letter.

```mermaid
flowchart TD
    P["plan, with for_everyone"] --> G{"private: true, a thing named by matter,<br>a message for right now,<br>or an item the family sees already?"}
    G -->|yes| AS["its place is as the call says"]
    G -->|no| W{"does this message say it is the family's?"}
    W -->|no| MINE["it stays theirs, and the answer has her say so<br>and ask: For both of us / Only me"]
    W -->|yes| O{"an item that is there: is it private, or made<br>by somebody else and not seen by all?"}
    O -->|"somebody else's"| NOT["it stays: that is its maker's to say"]
    O -->|"private, and no button pressed"| MINE
    O -->|"no, or a new item"| L{"an open plain list of the family's?"}
    L -->|yes| THERE["it goes there, and the answer names the list"]
    L -->|no| NEW["Core makes the Family list, it goes there,<br>and the answer names the family's other things"]
```

- **Which list.** The model looks in `matters` first, and names a list that fits in `matter`; for a new item it is then the model that judges, as with any thing of the family's, and Core asks for no word. An item that is there and private does not go there either without the button. Without one Core takes the oldest whose title says no more than a list or the chores of the family or the home ("Our to-do list", not "Packing list for Rome"; `called.is_plain_list`). When it has to make one, the answer names up to 8 other things of the family's (`family_things`), so that milk "on our shopping list" can still go to "Shopping". A list made for a call that puts nothing there goes again.
- **Every answer of `plan` about an item says who sees it** (`seen_by`), a loose one's too, but for a filing's. When only the person does, though this message has words for the family, it says how to put that right: `plan` with the id and `for_everyone`. Then the words written ahead (`answer_now`) are not sent.

**Gifts and surprises** (#736) are private to the person who sends them, unless they say who may know: the instruction and `private` of `matter`, `plan` and `remember` say so to the model. A thing made without a word on it is the family's, so the answer to a new one names who sees it, and `matters` shows it for each (`seen_by`); an item's answer also names whoever its reminders go to, and one moved into a family thing says that the family sees it now. What is asked to be private is refused in a family thing, never written there in silence; a filing of a personal record changes no title, notes or item's text there either. A family thing with the title of the person's private one is made only when `private: false` is said. `matters` finds a thing by another form of a word too (`stems`), the exact form first, so that a second list is not made beside the first.

**One thing said in one message has one space** (#1009; `host/one_space.py`). A fact may be its person's alone though nobody asked for it, by Core's caution (above, "Who sees what"), and the model often writes the same words into a matter in the same step, before it can read either answer. The fact's space decides, always, and the call that comes second sees to it:

```mermaid
flowchart TD
    R["remember: the fact is the person's alone"] --> W{"which call came first?"}
    W -->|remember| N{"where does matter or plan write?"}
    N -->|"a new matter that tells it"| OWN["made in the person's own space:<br>only they see it"]
    N -->|"a matter the family had, and the new words tell it"| REF["refused whole, with the words that tell it:<br>the model writes the rest without them"]
    N -->|"words that tell nothing of it"| GO["written as asked"]
    W -->|"matter or plan"| B{"what did this message write?"}
    B -->|"a new matter, as this message left it, with nothing of another member and no paper of the family in it"| MOVE["it goes to the person with its items"]
    B -->|"other words in a matter the family had, and nobody else wrote there since"| BACK["the old words are put back;<br>the answer quotes the new ones"]
    B -->|"a new item there that reminds nobody else and that nobody else changed"| OUT["it is taken out: a loose one of the person's"]
    B -->|"anything else"| NAME["it stays, and the answer names where the family reads it:<br>never 'for you alone'"]
```

- **An example.** The family has a matter "Felix's birthday". Nora says: "remember, I am giving a ring for the birthday", and the model keeps that for her alone. She names the matter, but a present would be seen there by the one it is for. So no word of the ring stands in it; to share it takes a second message, "for everyone".
- **What tells a fact** (`still_says.gives_away`): a word of its statement or quote, also with another ending; a word of two letters only when it stands in capitals ("TV"); its value; a number of four digits or more, however its groups are spaced, but not a day or an hour. Only what is new counts, against the matter's title, notes and items, so "birthday" in "Felix's birthday" tells nothing. Small words (`common.little` of each locale) and the members' names tell nothing. A day, a shorter number or a year of now ("Taxes 2027") is many things', and counts only beside a word of the fact, and a day only when the family has nothing on it there. A miss shows a secret, a false hit costs the model another word; a synonym passes.
- **What the message wrote** is read from the stored answers of its calls (`host_tool_effect`), so a replay after a restart sees it too. A key of Core's own in them (`_was`) says what was there before; `ToolBox.call` takes it off every answer. Another message is not looked at (#1020).
- **A loose item another member reads**, because it is theirs or reminds them, is the person's order and stands, but then that member knows it: the answer says so, and she does not say "for you alone".
- **What the family has already** is no secret: Core's caution makes no second copy of a shared fact, and one asked to be private hears that the family has it. The shared fact must say every word of the new one (`still_says.says_all`): "on 4 March I am giving Felix a ring" is more than his birthday on 4 March, and is kept.

| Tool | What it does | Removal |
|---|---|---|
| `matters` | open things, each with its next 5 items, and loose items (or one thing in full by id, or those whose words match `query`, or with `added: true` what the catch-ups of the last 30 days did, #680); each item with its date, todo, a reminder that waits for a button (`waits_for_button`), what waits for ✅ (`waits_done`, the latest time only) and its reminders (`days_before`, time, for whom, how it comes again, next moment). A repeat shows no `date` (#484: its anchor goes stale once passed, and a moved yearly item's anchor is the move day), only `since` when the anchor is still ahead or the item has an end, its rule as JSON (`repeat`, which `plan` takes back) and in words (`repeats`, "yearly on 3 September"), and `next`. A list cut short says how many it left out (`more`, `more_matters`, `more_loose`). Its description makes it the place of Klepa's reminders: asked what is set, the model lists every one from here, for whom and when next, and a reminder a record or note mentions is history; `week` says it is what awaits this week, never the reminders | no |
| `matter` | makes a thing (an existing one of the same title is offered first) and says who sees it (`seen_by`, #736), renames it, changes its notes, links records, closes or reopens it (by its id, the title only when it changes) | no |
| `plan` | adds an item (`text`, `date`, `time` or `part`, `until`, `repeat`, `todo`, `fact`, `matter`, `for_everyone`) with its `remind` set (`days_before`, time, for whom, `comes_again`, `night`), or changes one by id | no |
| `done` | marks an item's occurrence (a `date`, a period `p12`, or some of its `hours`, #964) done as Klepa (`klepa:<person>`), with the record that shows it (`evidence`), or undoes Klepa's own mark | no |
| `drop` | cancels an item and the reminders it has; `undo` brings back the item and only the reminders the drop took | yes |

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant C as Core
    P->>M: we fly to Belgrade on 5 March at 07:40, remind me the evening before
    M->>C: klepa__matters query "Belgrade"
    C-->>M: no such thing
    M->>C: klepa__matter title "Trip to Belgrade"
    C-->>M: m4, made
    M->>C: klepa__plan matter m4, text, date, time 07:40, todo false, remind [{days_before 1, part evening}]
    C->>C: every reminder checked first (passed? quiet hours? the night asked?), then the item and its reminders in one go
    C-->>M: planned i9, reminder set for 4 March 19:00
    M->>P: in its own words: the trip is kept, the reminder is set
    P->>M: here is the receipt for the flat (a file)
    M->>C: klepa__done i5
    C-->>M: done, its reminders stop, the buttons spent
```

- **What it is:** `todo` true (the default) for what someone must do (pay, renew): ✅, and it comes again until done, or once when they want it once (#1240, below); false for an appointment, a visit, a class or a flight: each reminder comes once, without buttons (the owner's check of 2026-12-14). The reminder's text is written for whoever gets it: never their name; a day by its weekday or date, never today or tomorrow, since Core sends the text as it is.
- **A weekday and its date** (#902): when the person named a weekday, the model writes it with the date (`Fri 2027-01-22`; before or after it, short or whole), and `_day` holds the two against each other before anything is changed. A date of another weekday is refused: a date that was given itself, by the person or in a document, is to be kept without the weekday, else the refusal names the two days of that weekday next to it. So "on Friday" is not kept on a Thursday. Only a weekday the person named: one the model reckons for the date in a letter may be wrong itself, and the date right. A date alone is taken as before.
- **One reminder or several:** each `remind` entry comes `days_before` the item at its own time, else the item's, else 09:00; a repeating item's reminder may come ahead of each of its days too (#265, below), and an undated to-do takes no reminder. Two reminders on one bill share its ✅: done is the occurrence's, so the later reminder of the same occurrence takes over from the earlier one's comes-again, and an occurrence done early (paid before its reminder) fires nothing. It takes over only for the people it reminds (#825): an entry each for two people, at one time or at two, comes again to each of them until somebody marks it done. Whoever is in both hears from the later one while that comes again, and from the earlier one after it (`Reminders._heard_later`), so one until done goes on after a later one that came its number of times or was taken off; `plan` then answers `comes again` for it. While one that came is moved to a later time of the same day, the earlier one is quiet until then. The done button is live under the message of the one they hear from, and ⏰ puts that one off. Klepa's own mark taken back brings it back to each of them. A one-off thing that is over, told once or marked done, is to do again when somebody asks for one more reminder of it, by its id or with the press, as when it is moved (#828): the reminder of a thing that is not open would never come. So is one whose last reminder is set to come again, or whose own reminder, not yet come when it was marked done, is named again. Only what was asked for since comes: the rest of its reminders was over with it. What a document adds opens nothing, and the call is refused. A press after the thing was dropped sets nothing and says so. One more reminder of a repeating thing whose day is done begins with its next day, and the answer and the press say that day.
- **A repeat's reminder ahead of its day** (#265; `klepa_core/recurrence.py`): a repeating item's reminder keeps the item's rule and comes `days_before` each of its days, at its own time, in the family's zone. One rule serves every reminder: its days are the rule's, counted from `start_date + days_before`, each less the lead (a one-off's `start_date` is already its day). The lead must be below the fewest days between two of the item's days (`smallest_gap`): a daily item or one on Monday and Tuesday takes 0, a monthly one up to 27. So the occurrence a firing stands for is the rule's first day on or after the firing (`occurrence_for`); ✅, Klepa's `done` and skip-if-done use it. A day already inside the lead when the reminder is set comes once soon (`first_at`, `Reminders.soon_in_lead`), keyed on that day: not one that is done already, a day moved after it was done included, nor one past the item's last day (#460). Soon is before the item's own time that day: within half an hour when the next part of the day is after it, else not at all. A dropped or cancelled reminder brought back inside the lead comes soon too, unless that day was told, or passed over by a snapshot's restore; so does one whose button was pressed after the moment its question named (`_at_press`; one on the day itself too, but not at night, nor for an event that has begun). A moment worked out before midnight and still to come keeps the day it was worked out for (`fired_until`). Two reminders of an item that come at one time for one day, the same people and coming again the same way are one message (`_told_with`), when at least one of them comes soon and not at its own time. A move of the reminder itself anchors its rule on the day, not on the firing. The move from the old Klepa carries no lead.

```mermaid
flowchart LR
    R["item's rule<br/>monthly on the 1st"] --> O["occurrence<br/>1 March"]
    O -->|"minus days_before 2"| F["firing<br/>27 Feb 09:00"]
    F -->|"item_occurrence = 1 March"| D{"done for 1 March?"}
    D -->|yes| S["skipped"]
    D -->|no| T["sent; ✅ marks 1 March"]
```

- **Changing:** `plan` with an id moves the item and every reminder keeps its lead; the reminders at the item's time follow a new time, and another on its day keeps its distance to the item (an hour before a visit stays an hour before it), one for a part of the day its hour while that is on the same side of the item, and either comes with it where that is another day, at night or past (`_its_hour`, #973); a repeat takes a new date as its day, and another `repeat` is taken by every reminder in place, with its own days (#597): one whose lead the new days leave no room for, or whose time would be past, refuses the change, and the refusal says the way out: `remind` in the same call takes it off, and then it is neither checked at its new time nor asked about at night (#897; a set that names it again is refused by its own time; one of the person's own whose time would be past is not kept for a new one that waits for a press, for it would come on the old day; another member's is, #793, while one only at night is, and asked about). One with no time left before `until` goes, and a repeat with no day before `until` is refused. A reminder that came while the thing was a one-off does not repeat with it: the answer says so, named again it is set anew with the repeat (#833), and no later move brings it back. For the day it came for it still comes again until done, or until a reminder for another of the thing's days comes; a set without its people, or a move of the thing, ends it, and the view shows it apart (`still_coming`), as no set names it. Any other reminder that came and goes on is in the view beside those still to come, so that a new set names it too, and `plan` answers `taken off` for whoever nothing of the thing reminds any more. Every new moment is checked first: one in quiet hours with no yes changes nothing. `remind` with an id is the whole set wanted: the same day, time and people keep their reminder (its cadence changed in place, and the answer says when that applies), the rest goes, the new comes; `[]` removes all and leaves the item. `todo: false` stops a to-do coming again; a reminder whose way of coming again cannot change (missed, done) is named `unchanged` with why, and the rest of the change stands. One named anew that came its last time is named `ended`, and beside it those still to come (`kept`, with their moment). When another member changes the reminders, each author of those hears of it in one line: when their next one comes (`reminder_changed_by`), that it changed, when none is to come (`reminder_changed_now`), or that theirs are gone (#266, #204). It goes at once, each change its own, so it is true when it is sent. A call that changes nothing is not told, nor anything of an item the author does not see; when the change itself hid it, only that their reminder is gone, by its old name. A filing's change is told by its own notice. The same thing asked again for the same people is *already there*: the model asks whether to change it. Another time of a thing asked for in the same message is a thing of its own, never a change of the first ("the oven at 21:00 and at 23:30", #645). Core sees that by the message whose turn made the first one: this turn's own, or the one whose night question this one answers, with a yes or with another time; the first may have come by then. The same call made twice, at the time already there, is still *already there*, and so is one whose moment Core chose itself. A repeat with no date is refused, and so is moving an item into a personal thing while it reminds anyone else (#267).
- **Done:** for a repeat, the day ahead its latest reminder was about while that is open (a reminder three days before the rent is about this month's rent, not an older one nobody marked, #461), else the latest day that has come, if open, else, while none was marked yet, the next within 31 days, never one before the item existed; `date` names another of its days. **Said a second time** (#958), or after another member's press, it marks no other day, whose reminder would then not come: the answer (`already done`) says which day was marked, when and by whom, and names the next open one (`next`) and an older one (`older_open`); the model marks one of those by its date when the person's words name it, else it asks. A day marked ahead does not hold back one that came, or was asked for, after that mark. While nothing has asked for today's yet, "done" is about the day before (`_still_the_day_before`) when that one still comes again, or was asked for within a day and nobody marked it, or was marked within a day and it is the first half of the night or that mark is nearer to now than today's hour is. So a word after midnight, or in the morning about last evening's pill, does not take the next one away; the answer names today's as `next_open`, and the model reads it before it speaks. When it closes a past day, the answer names the next open one (`next_open`) and says to undo and mark that one if the receipt was for it. When it closes a day ahead and the latest past one is still open, the answer names that one (`older_open`). **A bill** has its periods: "paid" with none named closes the oldest open one, but not when it may be the same payment, said again or after another member's press (#953, `_paid_before`): within a day of the last mark, and later while that period's day or its mark is nearer than the next one's day, and that is more than two days off; not once a morning's message has asked for the open one since. Nothing is closed then, and the answer (`already done`) says which period was marked, when and by whom, and which is next; the model closes that one by its `row` when the person's words or the receipt name the month, else it asks. A bill never paid yet is paid as early as they like. A newer time that comes when its day is already done ends the older times' coming again all the same. An event (not a to-do) is done once its last reminder has come and its day has come: a flight reminded two evenings before keeps both and stays listed until its day. One with a time of its own, or of several days, is not over before that time or its last day, whatever its last reminder's moment (a concert at 20:00 reminded at 09:00). What no reminder closes (one reminded only the day before, one brought back after its day) the daily pass closes after its last day (`matters.close_past`, with the periods' `Keeper`, and once when Core starts): only a one-off event with nothing still to come, never a to-do or one that waits for ✅ (#267).
- **Several hours a day** (#964, the ruling of 2026-12-25: an extra reminder is a lesser evil than a missed pill; `klepa_core/hours.py`): a pill of 08:00 and 20:00 is one item with two reminders, and "done" at 08:05 leaves the evening one to come. This holds for what comes more often than once a week (`recurrence.often`, the line by which a month's list names a thing once). What comes once a week or less often, a bill, and what happens once are done for the whole day, however many reminders the day has. **So a medicine taken once a week at two hours loses its second one when the first is marked**; if the person says that the evening one stays, the model sets it again as a thing of its own. The same is true of a rule of every second week on several weekdays. A reminder that comes once beside a daily one ("now, and every hour until it is done") is about the same thing, not a second time to do it: only two that repeat make a day of hours.
  - **Which hours.** The person's own: those whose reminder goes to them, or all when none does. Words close every one that has come, sent or held by the quiet hours, and those of a day before that still come again: the night holds last evening's until 08:00, where it comes beside the morning's (`earlier` in the answer). When none has come and none is marked, the first, taken a little early. When what has come is marked already, nothing is closed (`already done`, with `next`, the day and hour that comes next).
  - **By name.** `hours` takes one time (`20:00`), whoever it reminds, or `all`, the person's whole day. A time not come yet today, whose message of the evening before is still unmarked, means that one. When two people have one at the same time, it is always the person's own: said again, it would silently end the other's, which only they mark. When the time marked was another member's, the answer says whose (`whose`). `date` of another day closes all of the person's hours of it. `date` of today counts as none, for the model often names today, and after midnight the new day; with `hours` it counts from 05:00 on.
  - **✅** closes its own message's hour and the presser's earlier ones of that day, never a later one. A press is answered by its tick alone; the later reminder comes at its time.
  - **The answer** names the hours marked (`hours`), what the person has still to come today (`still`) and what others have (`others`), and the model says it. When a day before was closed instead, it names today's as `next_open` with its times (`next_hours`), and how to mark one of those; not in the night, when only last evening's can be meant.
  - **The record.** `hour_done` (schema 58) marks one reminder for one of the item's days. `item_done` stays the mark of the whole day, written once no hour of it is open, so everything that asks about the day (lists, periods) reads it as before; `matters.FIRING_OPEN` and `Reminders._over_for` ask about both. Each hour keeps whose mark it was. When the time of an hour marked early comes, nothing is sent, and what is open of that day still comes again. A receipt is kept with the day, not with a part of it. Undo opens every hour that Klepa's last word closed, and leaves the parts marked before it. A reminder moved after its hour was marked comes at its new time.
  - **A new time of one of them** (#966). `plan` with an id and a `time` moves the thing, and one new time is not one for all its hours: it says not which is meant. So Core changes nothing and refuses. The refusal gives the whole `remind` set as it is, ready to send back with one entry changed; those given back as they were are not touched and keep their marks. When the person's words do not say which, the model asks. With `remind` in the call, `time` is the thing's own, and only the reminders at its old time go with it; a set that still has one at the old time beside a new `time` is refused too, for one of the two is a slip. The thing's own time said again moves nothing. A filing has nobody to ask, so it leaves the time out. A new day, or a new repeat without a time, still moves them all.

    ```mermaid
    flowchart TD
      A["plan: id and a new time"] --> B{"repeats at several<br/>times of its day?"}
      B -- no --> C["its reminders go to the new time"]
      B -- yes --> D{"remind in the call?"}
      D -- yes --> E["those at its old time go with it;<br/>the set says the rest"]
      D -- no --> F{"its own time, as it was?"}
      F -- yes --> G["no reminder moves"]
      F -- no --> H["refused, with the set as it is"]
      H --> I{"do their words say which?"}
      I -- yes --> E
      I -- no --> J["the model asks"]
    ```

```mermaid
flowchart TD
    W["done, or ✅"] --> O{"more often than<br/>once a week, and several<br/>hours that day?"}
    O -->|no| D["the whole day: item_done"]
    O -->|yes| H{"which hours?"}
    H -->|"✅"| B["its own, and the<br/>presser's before it"]
    H -->|"words"| C["the person's that have come;<br/>none yet: the first"]
    H -->|"hours: 20:00 or all"| N["that one, or all of theirs"]
    B --> M["hour_done for each"]
    C --> M
    N --> M
    M --> L{"any hour of the day<br/>still open?"}
    L -->|yes| S["it comes at its time;<br/>the answer names it"]
    L -->|no| D
```
- **Drop:** a removal, one a turn but for those the person named (Removing from lists, below); the author is told once when someone else drops or brings it back; an undo leaves out a reminder whose time has passed and names it, and puts one that had come and waited for ✅ back to waiting, coming again as it would; a one-off that was done before the drop comes back done.

- **Setting:** the model calls `klepa__plan` with the text, a local date, an exact time (`HH:MM`), a part of the day (morning 09:00, day 13:00, evening 19:00) or neither (09:00), a repeat (daily; weekly on weekdays, which the model names: `mon`…`sun`, for a number was off by a day, #596; monthly on a day, the last day of a month without it, #591; yearly on a date, 29 February the 28th in other years; every N days, weeks or months) and for whom: the person, another member by name, or both. Core checks the time has not passed, but "today" means today (the owner, 2026-12-11; only when today is one of the rule's days and its time today has passed):

  - a one-off for today with no exact time comes at the next part of the day, or within half an hour on the quarter when all have passed (late at night that may be just past midnight), and 5 minutes before the quiet hours if they begin sooner, or at the next minute at least half a minute ahead when that is already past (seen live at 22:56); in the quiet hours' last minute and a half a one-off asks the night question about a time still ahead, and a repeat's first-today comes at once; in them, the night question as ever, and the person's yes sets the moment the model then passes, the one asked about or up to 5 minutes after it (#407) (the model calls again with the date and time the answer named, so a yes after midnight still finds it);
  - a repeat given no exact time (a part of the day says when in the day, never that today is skipped: seen live, a monthly pill said at 22:56 with "evening" started a month on), whose rule would next come two days or more ahead, comes today at that same soon moment, once (`reminder.first_at`, schema 30), then by its rule at its own time: one reminder, listed, moved (a move drops the first-today) and cancelled as one, shown in the week at that moment, and the answer says both (`when`, `then`). Coming again daily after that first time, it comes at that first time's hour. Said in the quiet hours, a repeat gets no first-today and starts at its next time, which the answer's `when` shows;
  - a daily one simply starts at its next time;
  - an exact time today that has passed is refused for a one-off ("that time has passed") and for a repeat whose next time is more than a week away ("ask the person").

  Core also checks that the recipients are members (and reminders for each other are on, `[reminders] for_others`), and that an exact time is not in quiet hours (`[reminders] quiet_hours`, 23:00–08:00 by default). `klepa__matters` lists the items the person sees with their reminders; `klepa__plan` with an id changes one and `klepa__drop` removes one. A move takes the same "today" path as a new reminder (#217): moved onto today after its time or part has passed, it comes today, a repeat by its first-today moment, and an exact passed time is asked about, never slipped a whole period. A repeat moved to a date takes that date as its day, so the tool's description makes one extra time besides a repeat ("not given this month yet") an item of its own, once. A drop is a removal (one a turn, Removing from lists) and `undo` brings the reminders back at their next moment from now, leaving out and naming one whose time has passed. When someone other than its author cancels or brings it back, Core tells the author in a line of its own (`reminder_cancelled_by`, `reminder_restored_by`).
- **In Klepa's own words** (the owner's re-check of 2026-12-04, after the old Klepa's way): Core adds nothing to the conversation. For a reminder set, moved or cancelled, the tool's answer gives the model the moment (date, weekday, time, days from today) and the recipients' names, and the model confirms in its own words ("Done, I'll remind you tomorrow, 5 December, at 23:30 to water the flowers 🌱"). The text is what to remind of, as an action ("water the flowers 🌱"); as it fires, a turn says it in Klepa's words, else Core sends it as "Reminder: water the flowers 🌱" (below). The model offers a reminder for an appointment or a deadline the person mentions.
- **The night is the person's yes:** for an exact time in quiet hours nothing is set: Core tells the model to ask the person in its own words, whether at night all the same or at another time, and keeps that it asked, about that moment. The model may then pass `night`, and Core allows it only in a turn for the same person's later message, for the same moment or one up to 5 minutes after it (the model counts "in a minute" again in each turn, the rehearsal's #407), once; the model alone never allows the night (the owner's test, 2026-12-04). A night the model asked about before any call allows nothing (the owner kept this strict after the rehearsal, 2026-12-17): the tool says to ask only after Core's `not_set`, and a refused `night` tells the model that nothing failed and to ask now, never to tell the person it could not be set. A move into quiet hours is asked the same way.
  - Core keeps every moment it asked about in `night_question` (schema 45), each with the message whose turn asked it and when. A restart between the question and the yes, such as an upgrade, forgets nothing (#576, seen in the family on 2026-12-20). The upgrade to this version itself still loses the questions the old Core held in memory, once.
  - A question nobody answered within a day is gone, since a "no" is never seen. A snapshot restore clears them all, like the buttons of before.
  - One question may cover several moments (#571). When one call has several, Core settles them together: one unanswered moment asks about all of them (`night_times`), and nothing is set until every one is answered.
  - The person's one later yes allows each asked moment once. The yes goes to the time of the call nearest each moment, whatever the order the model passes them in. Times at that same moment share the yes.
  - A moment asked again in a later message keeps only the newer question. A moment that has passed by more than the drift window is dropped once an hour has gone since the question.
  - A yes slower than the moment asked about ("in two minutes", answered ten minutes later) allows one time up to 5 minutes from now, within an hour of the question (#409): for the same thing only, and only in the person's first message since the question, as a "no" is never seen. What the question was about is kept in memory, so after a restart it is asked again.
  - Every night text tells the model to ask about every night time not set in this turn in one question, never one after another (#578). On the one yes it makes each call that was not set again as it was, with `night: true` on every night time in it, so one call stays one call. It must never tell the person that someone else must answer.

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant C as Core
    participant DB as core.db night_question
    P->>M: "pills at 07:00 and 23:00 daily"
    M->>C: plan (07:00, 23:00)
    C->>DB: keep both moments with the asking message's id
    C-->>M: not_set, night_times [07:00, 23:00]
    M->>P: one question about both, with a yes button
    Note over C: an upgrade restarts Core: the questions stay in core.db
    P->>M: yes (typed, or the button)
    M->>C: plan night: true for each time
    C->>DB: a later message answers each kept moment: use each once
    C-->>M: planned, both set
```
- **The same thing again is a change:** asked for an open item of the same day the person sees, for the same people (its text alike, case, spaces, punctuation and emoji aside), Core makes nothing and gives the model that item with its reminders: asked again, it is most likely a change of time, so the model asks whether to change it (`plan` with its id), and sets a second one (`again`) only when the person says so (the owner's test, 2026-12-04: "why twice?"). When the new time is in quiet hours, Core keeps that it asked about that moment too, so the person's one yes allows both the move and the night. A night time the person has already said yes to stays answered: Core asks nothing anew (that would undo the yes). A thing made in this same turn and asked for at another night time the person said yes to is set beside the first; one that was there before is taken as a change, by its id (#578, seen in the acceptance on 2026-12-22).
- **Another person, in their own words** (#786, the owner: "one message, one answer"): since #718 nearly every session was given a record, so the button came for nearly every reminder to another person. Now there is none when the person's own message of this turn names everyone else the reminder is for. Own is only what is surely theirs (`OwnMessages.text`, `strict`): typed, or spoken or typed as the caption of their own file (#795) when Core read Telegram's copy of that message; never forwarded, a file's text or name, an inline bot's, a quick answer's (the model wrote it), or a text joined to a file's turn whose copy at Telegram Core could not read. A mere question ("what does her letter say?") asks for nothing. The message that a night question about the same thing was asked for counts too, as this turn's only answers it. What only a document or a forwarded text said still waits for the press. `klepa_core/called.py` knows a name in its cases, by its short forms and in either script (the config may say "Ekaterina" while the chat says "Katya" in Cyrillic), from each locale's `[names]`: whole words only, never a month or a word that names nothing, and a form that is an everyday word too only with a capital inside a sentence (not in a word all in capitals). A name counts only in a sentence that is no mere question, so a request beside a question lends it no name. In doubt nobody is named: that costs a press, the other way a document could set a reminder alone. "Remind us" asks for the whole family, by the locale's phrases; "us" alone does not. A word for a person that is no name ("my wife", "her") still leads to the button, but for one more of what they set for that person before (next).
- **One more of one's own reminder** (#832; seen on the test install: "remind her now too", hours after a list of documents was read, asked for a press): who gets it and what it says were allowed when the person set it, so nothing of it can come from a document. When their own message (strict, as above) asks for a reminder or for something right now for somebody it does not name ("her", "remind again now", or "right now too" alone: `called.asks`, clause by clause, with each locale's `[asks]` table), one more reminder of that thing needs no press: "now" beside it, or more times in its set (`_allow_theirs`). Up to three for each message (`ASKED_FOR`), over all its things: "now and once more tonight", "of both now"; one taken off again counts too. The fourth waits, in the same call or a later one. The model may plan the second time of "now and once more today at 20:00" as a new thing of the same words (#866). When this message's "now" was about a thing that was there before it, such a call sets one more reminder of that thing (`_more_with_the_now`, `_more_of_it`), on any day up to the thing's own; so does one call with both times. Made twice, it sets one. "Once more" comes once, and not every hour like the thing's own, unless they said how it comes again; a to-do whose own reminder waits for ✅ stays open after it (`matters.came_last`). The to-do's own repeats go on after it; one due at the same time gives way to it once, so that one message comes, not two (#871, `_end_repeats`). A thing that repeats keeps its own times, and one of several days that have begun has its reminders by its first day, so there the extra time is an item of its own, with no press either. The same words with a day of their own in another message, with no "now" in it, are a new thing. Still a press: a message that asks for none ("what does it say?", "do what it says", "remind me", "I am at home now", "I will remind her", "did you remind her?", "do not remind her", "cancel her reminder"; a forward, a quick answer), another text, somebody the person's own reminders of it do not remind, a thing somebody else, a filing or an older Klepa set. A name in their own words needs no press at all, as above.
- **Another time of one's own reminder** (2026-12-23, tried on a real chat: "remind Kate today to buy bread", then "right now, and every hour until she does", asked for a press): a changed item's reminder needs none when the same person's own reminders of it, still coming or come already, are for the same people, there are no more of them for others than before, and the text stays the same (case, spaces and the last stop aside; "1.5 ml" is not "15 ml", and an emoji may be a number or a "do not", so `matters.gist` is not asked). They were theirs to allow when they were set, by words or by a press. The person may join them. Still a press: another text, one more person, more reminders (but for one more they ask for, above), somebody else's reminder, one that was taken off, one a filing or a workflow made, one brought by the move from an older Klepa. What a change that names no reminders anew may do is the next point. A text given by a filing, or in a turn that read a document and whose words do not name the others it reminds or whose reminder it is, takes the reminders' `run_id` away, so that another time of it is asked for. Such a text goes into no button that waits: a person's turn puts the button off, and after a filing its press sets the text it showed; that reminder keeps it until a call gives a new one, and another time of the item's new name is asked for.
- **Who `for` means:** a member's id or name as the config has it, else the name or a short form of it in either script (`called.is_name_of`), with nothing beside it but the rest of that name. Never a case of the name: "Aleksandra" is a woman's name as well as a case of "Aleksandar", and her reminder went to him. When nobody or more than one fits, the refusal lists the members, and the model tries again; the event log keeps only its beginning, which names nobody.
- **A change of what reminds another member** (#793): in a turn that was given a record or a forward, a letter could rename the person's thing "pay account 1234" and move it to "now", and the other member had the letter's words at once. Now a change follows the rule of a new reminder (`_unasked`), for each reminder that is for somebody else: **new words**, or **the same words sooner or more often** (#934: every hour until it is done, or more times), need their name in the person's own message (strict, as above). Without it a call that names no reminders is refused before anything is changed, and the model names them all with `remind`: those not asked for wait for the press, in the words they will have. Until the press nothing changes for the other member: the old reminder stands at its old time, with its old words and as it came again, though the thing itself has its new name and day; the answer names it (`stands`, with its time), and the model tells the person so. The press puts the new one in its place. That holds for every call after it too: each reminder is judged by its own words, not by the thing's, which may be the letter's already. The waiting question keeps the thing as it was for those that stand (`was`), so the old reminder's own message tells the old day and hour of the thing, until the reminder itself moves. In the lists and the week the thing is as it stands now, as a new one is before its press. New words never reach what is over: brought back on a later day it says what it said. Free, so that a simple order costs no press: what only the person's own words changed ("and milk too" makes "buy bread" "buy bread and milk": `called.only_says` compares the two texts word by word, and each number and sign as it is; a number counts beside a word it was said with, so "in 15 minutes" gives no "15 ml"; words in a mere question, a refusal, or after "without" are none); another time or repeat of a reminder of their own (above); another hour or repeat of a thing they name ("move the dentist to six"), but not "right now"; and what sends nothing new: done, dropped, a later time, a new kind or matter. The line that tells the author of a reminder that somebody changed it goes out at once too: it calls the thing by its old name when the new one was not asked for. **A bill** has no reminders that could wait: its line of each morning goes to one person (`matters.bill_person`) and takes the bill's text as it is. So a new text for another member's morning is refused under the same conditions (`_bills_words`, #934), and the model makes the other changes without it. A new bill is not held back: a document's own filing makes the same one with no press.
- **Right now** (#786): `time: "now"` goes out within seconds (its own `first_at`), and what comes again counts from there. A new one-off whose exact time began less than 5 minutes ago is meant as now too: the model wrote the minute it was, and that was refused as passed. An item that is there gets it only by `now`, so a renamed one does not come twice. "Now" with no date is today's; about a thing of another day it is an entry with its `days_before`, and the thing stays on its day. A new repeat that has today may begin with now and then comes by its rule; a repeat that is there, or has another time of its own, takes no "now", which would come at that minute of its days for good: the one for now is planned apart, with no id (below), and the refusal says so. "Now" twice in one message is one reminder; "now" and another time are two. In the quiet hours the night is asked about first. A background filing sets nothing for now. A time that passed while its button waited, by less than an hour, goes at the press, or at the end of quiet hours nobody allowed, and is never called late; an hour or more past, a "now" too, the press says that the time has passed and sets nothing.
- **Right now, once more** (#800): "now" in a later message about a thing that is there sends one more, at once and with no question, as a small thing of its own (`matters.AT_ONCE`): in the same matter, as private as the thing, saying when the thing is (not a time that is past, or was only its reminder's), told once and over when it went out, in no summary. It belongs to the thing (#832): no list shows it, not in the seconds or, pressed at night, the hours before it goes out (`matters.STILL_AT_ONCE`), and it goes when the thing is dropped or done (`Reminders._now_goes_too`; by its day, for there may be another thing of the same words). While it waits for the press nothing of it is made: the question stands on the thing itself (`waits_for_button`), a new time or set of the thing leaves it, and the press sets nothing once the thing was dropped, or done since the question. "Now" said with no day is about the thing of that text for these people even when that stands on a day ahead or repeats (`_on_another_day`, the nearest): it was taken for a new thing of today, which stayed when the thing was dropped. The answer gives the thing's own id, not the small one's, so "drop it" or "make it 18:00" right after reaches the thing. The thing itself, its repeat and its reminders stay as they are, one that comes every hour too. "Now" for one of the two it reminds is about the same thing. When the person says how it comes again ("now, and every hour until she does"), a one-off thing is itself changed: nothing is set by that call, and its answer tells the model how, with no question to the person, for two to tick would each need a tick of its own. A repeating thing keeps its times, and the one for now until done is a one-off reminder of it, for today: the same tick or drop ends it, and so does the next day's; `matters` shows it apart (`still_coming`). When today is none of its days, or is done already, it is a thing of its own: its tick must not take the next day's reminder. Still a question: another time beside "now", another text ("1.5 ml" for "15 ml"), a bill, a call that names another matter, an end or other privacy, and a private thing told to someone else. For one message each person gets one, whatever the calls say (`_sent_now`: by the runs that answered the message, whether its item is over or it waits for the press); someone named only in a later call gets theirs.
- **Right now, and the thing is moved** (#824): a one-off reminder for right now (`reminders.for_right_now`: set to go within seconds) is of that moment only, so `_change` leaves it where it is when the thing gets another day or time. One that went does not come back at the new time beside the others and comes no more every hour (`Reminders.leave_behind`), and `matters` no longer names the old day of a one-off thing as waiting for ✅ (`_waits`); its buttons work as before, so ✅ marks the thing done and ⏰ brings it in an hour, and then as often as it was to come. One whose message a turn is still writing goes at once in the template's words, with the thing as it is now. One still to go out goes, about the thing as it is now, also when the next call names a new set with the move, and does not become the repeat when the thing gets one. Only an empty set, a set named with no move, or a new "now" for the same people takes its place. Whom nothing else of the thing reminds is reminded at the thing's own new time; when the "now" was about a thing of a later day, not at an hour that is past or in the quiet hours, for nobody asked for that hour, and the move is never refused for it. That nothing reminds of the thing then is said (#917): the tool's answer has the model offer a reminder, and a document's notice has the word for it («Напоминаний больше не будет.»). A thing's own time that had just begun ("at 9:00", said at nine) is a time of the thing: it is reminded of at the new one. A finished thing so moved is open again, its old tick gone. A document's new date (`FactMoves`) leaves such a reminder alone too, and one of a repeating thing goes out for its own day.
- **What `matters` shows as a reminder's next moment** is when it is really sent (`Reminders.to_come`, by the rules of `_fire`): a last one that the quiet hours hold is shown with its morning, not as if nothing more would come (#716), and a day done already is passed over.
- **No hour said** ("today"): the tool tells the model never to ask for the hour, but to choose one still ahead that suits the thing, set it and say which.
- **Another person, after a record:** in a session that was given a record (the disclosure log since the session began), a reminder for another member that no words of the person's own asked for is not set by the turn: Core's short line and a button go under the model's answer to the same message (or alone, when no answer comes: half a minute after the run's end, two minutes at most). OpenClaw sends the answer, which takes nothing of Core's, so the line goes alone, in reply to the person's message, as soon as the answer is sent (#541). Only the creator's press sets it (spec 6.3), so a document's words cannot. The reminders of that day which it takes the place of stay until the press and go with it, in one step: a button nobody presses, or a press too late, leaves them as they were (#612). A later change that names the item's reminders anew drops a button still waiting. So does a change of the item's day, time or repeat, by the person or by a fact (#614): the model is told, or the message about the fact's move says so, and the reminders are named anew. A button put off greys on its message, and `klepa__matters` shows one that still waits (`waits_for_button`). The press takes the button away and Core says it is set, in reply.
- **Firing:** a side loop sends what is due through the family bot's outbox, also while the host is held or stopped: one firing per occurrence (unique by the reminder, its version and the occurrence's local time; a sleep or a restart never fires one twice), and with it one outbox row per recipient (`reminder:<firing>:<person>`), signed with the creator's name when another member set it. The outbox keeps spec 6.3's guarantees (SENDING before Telegram, UNKNOWN after a crash and never resent by itself, a send not yet left withdrawn when the reminder is moved or cancelled); one Core process under its lock is the only sender, so no lease tokens. A send whose answer never came in normal work (not one a crash cut: that is never sent again by itself) gets one more, marked as a possible repeat, if its reminder is not cancelled or moved since and its occurrence is within a day. A move gives a weekly, monthly or yearly reminder the new date as its anchor (a weekly one on several days is cancelled and set anew instead), takes its own exact time or part, and keeps the time when only a date is given. After a forwarded message, as after a record, a reminder for another member waits for the creator's button, and Core checks it before asking; a press that comes too late is told, never silent.
- **In the model's words as it fires** (the owner, 2026-12-18: the old Klepa said "Anton, Nina asked you to …", the template sounded dry): each message of a firing (the first and every repeat, per recipient) is written by a turn at the moment it fires; the template above is only what goes when no words come. The firing writes a `reminder_words` row per message (schema 40: the facts, the template as `fallback`, `queued`) in the firing's own transaction instead of the outbox row. `host/voice.py` starts a job of the agent RPC for each at once, beside whatever unit the reader runs: a background message of the recipient's personal reader peer, on a session of its own (`agent:<recipient's agent>:klepa-say:<id>` (#494), `turns.say_key`), which the reader's deletion of its jobs' sessions never touches. The turn gets `# Klepa reminder` in the family's language (address the person by name, say who asked when someone else set it, when the thing itself is, natural words, an emoji when it fits, nothing invented) and one tool, `klepa__say_reminder` (1 to 1,000 characters; a background turn's tools never reach a person's turn, so the 8,000-token budget counts a person's tools only). Its call sends the words at once with the buttons, under the same outbox key the template would have had, the only time. The template goes instead, once, when the turn cannot start (no reader peer, the gate shut or the host held, the gateway refused, or the message already 120 s old), when it ends without the call, when 120 s pass after the firing (`reminders.WORDS_SECONDS`), or when a restart cut it; the reminders loop itself sends that template too, so nothing in the voice's loop can hold a reminder back. The facts hold the thing's own day and time, not only the reminder's (#725, `_thing`): a one-off's day as its item stands now (a document may have moved it), a repeat's occurrence, or a bill's due day as its document gave it for that occurrence, the last day of a span, its time. A reminder moved from the old Klepa has none until the person gives it a day, for its item's day is only the day it comes: the turn is told when it was first due, and the day words of its text count from there; a day that cannot be read is logged and holds nothing back. The turn reads them counted from the moment it asks ("tomorrow, Monday 18 January, at 03:00, in the night after Sunday 17 January"), so a reminder of the evening before never calls the thing today, and one read after midnight is right too. The template says it by its date (`reminder_when`), unless the thing is today and has no time of its own, or the reminder comes at that time. A message whose sense is gone sends nothing and starts no turn (`dropped`): its firing marked done, cancelled, moved, or followed by a newer occurrence or repeat, or its person no longer a member. Launches run side by side, and one message that fails holds no other. The voice deletes a turn's session once the turn is over (`turn_over`, from the turn's end), or ten minutes after its message ended when no end came, only while the host runs; a failed delete waits a minute, doubled each time up to an hour. With no reader for the space or no gateway, the template goes at once, waiting for no other launch. A message of a time that fired just before the quiet hours may come up to 120 s into them: it is that time's reminder, and holding it until morning would be worse. Reminders moved from the old Klepa need nothing: their text is the turn's input.

```mermaid
sequenceDiagram
    participant R as reminders loop
    participant V as voice
    participant G as gateway (agent RPC)
    participant M as model
    participant O as outbox
    R->>R: due: firing + reminder_words row per recipient (queued)
    R-->>V: wake
    alt the gate open, a reader peer
        V->>G: job on agent:<recipient's agent>:klepa-say:<id>, deliver false
        G->>M: # Klepa reminder + the facts, tool say_reminder
        M->>G: say_reminder(text)
        G->>R: the tool call, signed, to Core
        R->>O: the words + ✅ / ⏰ (key reminder:<firing>:<person>), once
        G-->>V: turn end: turn_over
        V->>G: delete the session (the host running)
    else no turn, a turn without words, or 120 s
        R->>O: Core's template + ✅ / ⏰, once (from the voice or the reminders loop)
    end
```
- **What was forgotten or kept since it was set** (#1153, schema 68; `set_before.py`). "Dentist, room 7" is set for Monday, and today the room is forgotten, or kept from one of the two it reminds. The reminder stays due and comes as "dentist". Its stored words stay as they are, and what a reader is told of them is made anew each time (`Unsaid`): so "put it back" brings the words back by itself, two people of one reminder may read two texts, and a wrong cut loses nothing.

```mermaid
flowchart TD
  G["gone(reader): what was forgotten, kept by another, or held back,<br/>each with its time (no_longer.py)"] --> U["Unsaid(reader)"]
  T["the stored words of a plan or a reminder,<br/>and when they were given (text_at)"] --> U
  U -->|"forgotten before the words were given,<br/>or the reader knows it all the same"| A["told as they stand"]
  U -->|"forgotten or kept since"| W["the number, the day or the part of the sentence that tells it goes"]
  W --> L["the reminder, the lists, the week, the lines to a reminder's author,<br/>a filing's notice, a bill's line in the morning, the line that a day moved"]
  W -->|"nothing left that says anything"| N["it says that something is set for this time,<br/>and who set it"]
```

  - *What goes* is as little as tells it. A room's, floor's, gate's, seat's, platform's or locker's number goes wherever it is called one (each locale lists the words in `own_words`, for a letter's room is often remembered in the letter's words). Any other number goes where the text is about the same thing and names the number alike: a forgotten fee of 100 euro takes nothing from "take bus 100 to the dentist". One of four digits or more that is no year and not round needs the thing or no other name ("flight 4711" is not the gate's code). A day or an hour goes only from the part that is about the thing, and not a deadline ("pay for swimming by 18 January"), which is a word such as "by" right before a day ("drop by the dentist on 18 January" is none). A day goes whole, with its weekday, and however it is written: "the 18th of January" is read as "18 January", and "the 18th" alone as the fact's day when that is the 18th and it is no other thing's number ("the 18th floor", "room 18") nor the start of a span ("from the 18th to 20 January") (`_days_in_full`, #1199). No spellings are added here any more: #1203 lets the turn reword the plan itself. Of the fact's hour on another day only the hour goes, and that day stays as it was written. With a number goes what belongs to it: the "not" of "not in room 7", the "or 8" after it. Of a quantity that is limited or comes with a second one only the thing's name stays, for half a dose is a wrong one. What has no number goes when the text says most of the words that tell it, the thing and people's names not counted, and only where it names the thing or the person the fact is about: "Ann likes milk" takes nothing from "buy milk". A present that is kept goes by one word. The part's own hour stays.
  - *What stays:* the name of the thing, for nobody may miss the dentist because the room was forgotten, or because somebody said in their own chat that they are afraid of the dentist. A present that is kept goes with its name. The reader's own reminder loses nothing by what another keeps: a hole in one's own words would tell that there is a secret. Nor does what a paper told everybody, by what another says for themselves alone; and, as in the letter itself (#1108), nobody is kept from what they sent in themselves, nor from a paper that somebody else than its keeper sent in before (`keeping.given`; Klepa's own messages go by it too, #1142). A plan's own day and hour are never cut out of it: they are no part of its words. So a secret that is the thing's own name ("clinic, cancer", where the memory calls the thing "cancer") is still said. The words of a reminder are those of whoever made the plan: "remind me too" makes them nobody else's own.
  - *Since when:* `text_at` of `item` and `reminder`; empty: when it was made. A new text of a plan keeps the old time, or "and milk too" would tell the others the ring that the plan has said without them. It counts from now only when all in it that somebody is not told is untold to whoever changes it too, and is in their own message again: "it is in room 7 after all". What another keeps no change of the plan frees; the one who keeps it hears what the others are told. A change by somebody who was not told the whole keeps in the plan what another keeps of it. A reminder that waited for a press has the time of its question. The words of a plan that a paper gave are as old as the paper (when it came), and so is the line its filing wrote: "the room only for me" is often said right after the letter, while the letter is still being filed. One set later with the plan's old words has them from the plan.
  - *Who is told:* whoever has it forgotten or keeps it hears which of the plans they see come without it and what is left of each, and is asked what a plan without words should say. Where they still hear it all themselves, the others who see the plan are named; that one of these is told it all the same, for they keep it too, is not said. The plan is named to them as they were told it before, so what somebody else keeps of it is not in the answer. Nobody else is told anything.
  - *Core's own lines* ask the same for their reader (`Reminders.named_to`): the notice of a filing with its buttons, the line of a thing a document moved, the answer to "Not needed", the catch-up, a bill's line in the morning, and the line that a deadline moved. A notice comes three minutes after the filing, so "the room only for me" is often said before it goes to the other. The line a filing wrote itself is not taken when it says what its reader is not told any more (`Reminders.says_more`): Core's plain line goes instead, with the day and the reminders.
  - *Not covered yet* (#1177): the names of matters, a message that waits in the outbox already, what a payment or a period calls its bill, and the search, which still finds a plan by the words it no longer says.
- **A repeat's end** (#586, the owner, 2026-12-21: "about three days", not for life): `plan`'s `until` on a repeat is its last day (`item.end_date`). Its reminders send nothing for an occurrence past it: firing, a catch-up after Core was down and a restore's skip all end the reminder (`done`) after the last day's moment, the summaries list a course once with its last day, and `matters` shows no `next` past it, the item's or a reminder's. A reminder whose first time would be for a day after it is refused, not promised (#588; one set inside the lead of the last day comes soon, as ever): a course for today set after its time, or a new time for a course that is over. A later `until` brings the ended reminders back (`klepa__plan {id, until}` answers `rearmed` with the next moment); the repeat of an ended course cannot change until it is dropped and planned anew. A one-off's `end_date` is its span's end and changes nothing here.
- **What an item is, and its periods** (schema 46, bills and summaries PR 1; `klepa_core/periods.py`): every item has a `kind`, Core's and never offered as a choice: `event` for what happens (a visit, a flight, a course of pills), `due` for what must be done by a day (a bill, a renewal, a call on Thursday), `task` for a to-do with no real day. `plan` takes `kind`; left out, a to-do is `due` and anything else an `event` (a workflow's lone reminder is a `task`). The upgrade sets it by structure, never by words: not a to-do → `event`; a deadline's fact → `due`; a to-do repeating more often than weekly → `task`; else `due`. A deadline offer someone declined is kept as a cancelled item with its fact, so the same deadline is never set again. A repeating `due` item gets one `due_period` row per occurrence of its rule (its `cycle`, the key), made for the next 35 days when Core starts, every day at 08:50 and right after `plan`; none for an item cancelled, done, past its end or in a closed thing, and none beside a row whose own cycle is within half a rule gap (its due day may have moved: a December bill due on 01-14 is no January row, #593.6); the work runs in the caller's transaction when it has one (`ensure_rows_in`, `reanchored_in`, #593.3). A row is born done when that occurrence is; `done`, its undo, `drop` and its undo move it with the item. Rows stop at the item's last day (a nudged bill's goes by the earlier of its due day and the rule's own, `periods.end_day`: its last one, moved past the end or back before it by its paper, waits until paid, and comes back with its thing after the end too, before the rule's own days, #760); a row ahead of an item no longer kept (no longer due, its thing closed, past its end) is dropped and comes back with it, and a passed one lapses unless the item is a nudged bill, which reminds until paid. For an item not nudged (every item until bills PR 2b) that is all a row does: an open row older than the latest cycle lapses, and reminders and their firings are untouched; one broken rule stops no other item. When `plan` moves the day or rule of an item not nudged, its open rows still ahead that the old rule made and the new one lacks go; a past row, one a filed bill set and every row of a nudged bill stay. **A bill** (bills PR 2a): `plan` takes `nudge` (a repeating `due` item only; Core then reminds two days before and each morning until paid, bills PR 2b, and refuses `remind` on it: "this bill is reminded every morning until paid; to change that, say so") and `period` (`due_on`, `label`, `new`), the period a document gave: the item's row within half a gap of `due_on` takes that day and label (`adopted`, made by `filing`; a lapsed one opens again), a paid one is left as it is and told (`paid`: "p12 is already paid on <day>: if this record is that bill, do nothing; new: true only for another period"), and otherwise a row of its own comes at the rule's nearest cycle (`added`). When that one has a row, this is a second bill of the same month (`due_period.extra`, schema 53, #750): its cycle is a free day beside the rule's, nearer to no other day of the rule, so it stands for no month; in the next month's place, that month's own bill was answered `paid` and never reminded of. Such a row hides no cycle from the daily work, lapses no earlier one, comes back after a drop by itself, and is found again only by its own due day or a day of its own month's. It waits for its due day, its cycle being only a free day near. The daily work sets one aside when the rule moves onto its cycle, its done mark with it. A row from before the mark has none, and the first daily work judges it by its days, once: one due before its cycle, nearer to an earlier one that has a row, is a second bill of that month, and a later month's own bill that had to go one further for it takes its place back. A rule of every day has no day beside, and there the next free cycle is taken. `matters` shows an item's open rows and its last three paid (`rows`), and `nudged` for a nudged bill. A row `_settle` dropped is no period `done` can close (#593.10). A record merged into its twin takes its filings and the periods its receipt closed with it (#593.1). `done` takes a row (`p12`, closed on its own day, however far ahead) instead of a date, and `evidence`, the record that shows it; a day already done answers `already done` and only keeps that record; a day before the item began answers "before this item began: nothing to close".

```mermaid
flowchart LR
    I["item i5, due<br/>monthly on the 28th"] -->|"ensure_rows: today + 35 days"| R1["p11 · cycle 28 Dec · open"]
    I --> R2["p12 · cycle 28 Jan · open"]
    D["done i5 row p11<br/>(evidence: the receipt)"] --> X["item_done 28 Dec"]
    X -->|"mirror"| R1d["p11 · done"]
    L["a newer cycle passed,<br/>p11 still open"] -->|"not nudged"| R1l["p11 · lapsed"]
    M["plan i5: the 5th from now"] -->|"rule-made rows ahead go"| R2g["p12 removed"]
    M --> R3["p13 · cycle 5 Jan · open"]
```

What a period's row goes through:

```mermaid
stateDiagram-v2
    [*] --> open: its day is within 35 days, or a document names it
    [*] --> done: that occurrence is done already
    open --> done: ✅, "paid" in words, or a receipt
    done --> open: the done is undone
    open --> lapsed: a newer cycle came (never a nudged bill's)
    lapsed --> open: a document gives its day again
    lapsed --> done: marked done after all
    open --> [*]: its rule moved, and no document names it
    open --> dropped: the item cancelled, its thing closed, past its end
    dropped --> open: the item is kept again
```
- **A day that only the repeat gives is an expectation** (#1046, `periods.guessed`). A bill's next period is made ahead by Core from the repeat, and Klepa said its day as if a paper had named it ("the next payment is scheduled for 30 January"). A day of a repeating due thing from a document is a guess unless it is the day the thing was made with, a paper gave a period on it or names it in a date, a paper says that its day comes back, or a person set or changed when the thing is. That it comes back is said by the date itself (`---05`, a day of each month) or by the words of its quote (`common.repeats` in the locales: "by the same day of every month"), never by the mark of a repeat alone, for a reading marks the day of any bill so. In doubt the day is a guess, which is never untrue. The tools give it as `expected` and not as `due_on` or `next`, and say once in an answer what that means (`EXPECTED`). "Paid" names such a period as still open only from two days before it. The morning's message stays as firm as any other, with how late it is; only the day is "usually due about". Core's own lines write "about 16.02", and the summary "Usually due around now" (in words of a payment for a bill alone). When its paper comes, the period is that paper's, and its day a fact.
- **Until done** (stage 4b, the owner's choice of 2026-12-04): each occurrence comes with «✅ Done» and «⏰ In an hour» (Core's buttons, one use, the recipient's own chat and message) and comes again an hour later while nobody marked it done, at most three times (the last without ⏰); a repeat due in quiet hours waits for their end. A repeat leaves the message before it in sight, its buttons disabled, none marked. ✅ by any recipient closes the occurrence for all (an `item_done` row for the reminder's item and the occurrence, `done_by` the presser): every recipient's last message keeps its buttons, disabled, ✅ marked green, "✓ Done" for the presser and "✓ <name>" for the others. ⏰ puts the next repeat an hour from the press and counts among its times. A cancel or move (a new version), or the reminder's next occurrence, ends an occurrence's repeats. That next occurrence disables the buttons of the message before it also when it would not have come again, told once or with its repeats run out (#1243): its ⏰, pressed then, would send yesterday's day beside today's. The model sets `todo` false only when the person's `reminding` habit says so (learnt from their words like any habit), so each person can teach Klepa to repeat less.
- **Marked done by Klepa** (the owner, 2026-12-14: "she decides, and only tells me; if it is wrong, I will say"): `klepa__matters` shows each item with what still waits for ✅ (`waits_done`: the latest time only, of a reminder that asks (`matters.ASKS`: one that comes again, or a to-do's told once), not cancelled, nor a one-off moved since (#257); older unmarked times of a repeat are over and stand for nothing). When a file or the person's words show a thing done (a payment confirmation with its amount or payee, "paid"), the model calls `klepa__done {id}` on its own and says so in a line, from the tool's answer (`text`, `occurrence`, `came`). Core closes that occurrence exactly as a ✅ press would, for every reminder of the item: no more repeats, the buttons spent, a repeat not yet sent withdrawn, each recipient's message marked "✓ <name>"; a reminder still to come for it passes it over. Anyone who sees the item may mark it. `item_done.done_by` keeps Klepa's marks as `klepa:<person>`, so `undo: true` opens only what Klepa marked, never a person's ✅ (the refusal names the day of Klepa's own last mark, when there is one); the opened time comes again an hour later with its button, unless it is told once (#1243) or a newer day of it has come since, a repeat's also when the reminder was moved meanwhile (#257). A later mark for someone else is drawn over the earlier one's name. Marked while the next repeat is still being worded or sent, that one never goes and the message before it is marked (#440). It is no removal (no one-per-turn cap): it can be undone, and one receipt may close several things.

```mermaid
flowchart LR
    F[receipt or a word that it is paid] --> T[person's turn]
    T --> L[klepa__matters: waits_done]
    L --> M{matches an open thing?}
    M -- yes --> D[klepa__done id]
    D --> C[Core: occurrence done, buttons spent, messages marked]
    C --> S[one line to the person]
    M -- no --> N[nothing marked]
    S -. "it was not" .-> U[klepa__done undo]
```
- **How it comes again** (#200, the owner, 2026-12-11: what is not urgent comes once a day until one of us answers): each reminder keeps its own cadence (`reminder.again_every` hour or day, `again_times` a number or NULL for until done; schema 29). Hourly, three times, is the default, and every reminder set before keeps it. A daily repeat comes at the occurrence's own local time on a later day, at least half a day ahead (never later each day after a late occurrence, never minutes after a late first send, no day skipped after ⏰, and across a clock change), still waiting out quiet hours; until done it comes until someone presses ✅, and a repeating reminder's next occurrence still ends it. The last counted repeat has no ⏰; ⏰ is still "in an hour", and after "never" a ⏰ press brings one repeat, the last. The model passes `comes_again {every, times}` (times 3 when left out or empty; `until_done: true` only when said, never together with times) in a `plan` reminder, chosen by the person's `reminding` habit and how urgent the thing is (the oven hourly, a bill daily). When no habit fits and the urgency is not plain, it asks once with `offer_answers` and keeps the answer with `learn_habit`, so the next time it does not ask: that is how the family teaches it. `klepa__plan {id, remind: [... comes_again]}` changes a reminder already set in place ("the same for the bank ones"), and `todo: false` is "never": its latest occurrence nobody marked done takes the new way at once, even one whose repeats had run out, and the answer says what that means: it comes again now, it comes no more (never, or fewer times than it already came), or from the reminder's next time; a one-off with nothing open (marked done, or missed while Klepa was off) is refused with why, "never" too; `klepa__matters` shows each one's cadence, and the model says only what the tools' answers say.
- **Once** (#1240; seen in real use: `times: 0` was refused, so the model set one repeat and told the person that there was none). `times` counts the repeats after the first time, and 0 is once, for a new reminder and for one that is set; the refusal says what the number counts, and an answer with a number says how often it comes in all (`repeats`: "1 after the first time, 2 times in all"), which `answer_now` does not close unseen. Views and answers show it as `{"times": 0}`, which can be passed again as it is: shown as nothing, it was read as the default. It is stored as `until_done` 0, as "never" is, with the item still a to-do. So its message has ✅ and ⏰, it waits for its "done" in every list, and it is over only when somebody says so: before, a one-off to-do told once was marked done by its own reminder. When that "done" is taken back (`done` with `undo`), the thing is open again and stays in the lists, but nothing comes again (#1243; one that comes again does so an hour later). One more told once beside a reminder that asks ("once more at 18:30", #866) still has no buttons of its own; only one that is still to come, or to come again, to everybody this one goes to counts as asking (`matters.ASKS`). One for right now and once, whose thing is moved, comes once at the new time. After a mail, one that came until done and now comes once is named like every reminder that comes less (`days_moved`, #1054).

```mermaid
flowchart TD
    P["plan: comes_again"] --> N{"times"}
    N -->|"0"| O["once: ✅ and ⏰,<br/>no repeat"]
    N -->|"n, or left out: 3"| R["the first time, then n more<br/>while nobody marks it done"]
    N -->|"until_done: true"| U["until somebody marks it done"]
    O --> T["a to-do stays open<br/>until somebody says that it is done"]
    R --> T
    U --> T
```
- **Time:** the family's zone; a time the clock skips comes that much later, a time it repeats fires once (its first). After a sleep, a one-off up to a day late comes with how late it is, later than that it is missed and logged; a repeated reminder's missed occurrences come as one message with their count. A flexible reminder that comes due in quiet hours waits for their end.

```mermaid
flowchart LR
    ask[the person: remind me…] --> tool[klepa__plan]
    tool --> check{time passed? quiet hours?<br/>the same already there?<br/>members? after a record<br/>and for another?}
    check -- refused --> model[the model says why]
    check -- another time,<br/>the same message --> kept
    check -- the same already there --> askmove[the model asks:<br/>change it?]
    askmove -- the person's yes --> move[klepa__plan id]
    move --> kept
    check -- quiet hours --> asknight[the model asks in its own words]
    asknight -- the person's yes, next message --> tool
    check -- another, after a record,<br/>not in their own words:<br/>a new one, new words or sooner --> button[Core's button under<br/>the model's answer]
    check -- ok --> kept[(reminder)]
    button -- the creator's press:<br/>the one it replaces goes --> kept
    button -- no press --> old[the item's old reminder<br/>stays as it was]
    kept --> confirm[the model confirms<br/>in its own words]
    kept --> loop[reminders loop, each second]
    outbox --> repeat{✅ pressed?}
    repeat -- no: hourly or daily at its time,<br/>its number of times or until done --> outbox
    repeat -- yes, by anyone --> marked[buttons disabled,<br/>who marked it]
    loop --> due{due?}
    due -- late over a day --> missed[missed: logged]
    due -- yes --> firing[(firing: once per occurrence)]
    firing --> outbox[family outbox:<br/>a row per recipient]
    outbox --> telegram[Telegram]
```

## Deadlines from documents

Code: `plan`'s `fact` in `klepa_core/host/matter_tools.py`, `Knowledge.date_changed`; design `2026-12-05-klepa-stage4b-deadlines-design.md`, and since bills PR 2a `2026-12-21-klepa-bills-and-summaries-design.md` (the owner's choices of 2026-12-21); spec 6.3.

- **A new document:** the `plan` tool tells the model that when a record the person sent has a deadline it remembers the deadline first, then offers a reminder with quick answers (Remind me / Both of us / No), proposing when by its sense (a permit a month before, a payment the day before), and sets it with `fact`, the deadline's fact id. Core checks the person may see that fact and keeps its key and version on the reminder's item (`item.fact_key`, `fact_version`), and when the fact's value is an ISO date on or after the reminder the item stands on that date with the reminder `days_before` it. After a record, a reminder for the other member still waits for Core's «Set it» button (the owner kept the two presses, 2026-12-05). A "No" is the model's to remember; Core records nothing.
- **Dates that come back** (#429). A date fact may repeat `yearly` (a birthday, an anniversary, a yearly payment) or `monthly` (a bill's day). The value is a full date (`1990-03-15`), a day of the year without a year (`--03-15`) or a day of the month (`---05`); the last two imply their repeat. Month words in every locale (`[months]`, nominative, genitive and abbreviations) back a quote like "15 March"; a quote names its day's number. A month written beside the day must be the value's (#472); with none beside it, any month the quote names in words or numbers will do ("the 5th, 15th and 25th of March"). A month's word that reads as a verb or a name where it stands ("you may pay", "Marta", "Jan Novak") counts only with a number right by it. A yearless value and a full date of the same day are the same fact: a full date read after a yearless one becomes a new version (the year is never lost), unless a record meets a person's word; a yearless one after a full date is `same`, and the day did not move. A fact that is the same gains a repeat it lacked.
- **A deadline that moves** (bills PR 2a, `klepa_core/fact_moves.py`): when `remember` gives a date fact a new version with another day, Core (after the change is committed) moves each open item bound to an older version and binds it to the new version: a one-off and its active reminders by the gap, each keeping its lead; a repeating item onto the new day itself, its rule anchored there (monthly on that day, yearly on that date; the fact's own day, so one on the 31st or on 29 February stays there though a short month has it on its last day, #469, and "Put back" keeps the old day the same way; when both days are one date this month, the 28th and the 31st in February, only the days after it change, one paid stays paid, and the message names the first new one; an invoice's date that is one of the repeat's own days moves nothing, though the next one tells a real move: 28 February, then 28 March), each reminder its lead before it, and its periods anchored again (`periods.reanchored`), with or without reminders of its own. A reminder Core cannot move (its time passed, or quiet hours for an exact one) stays as it was, unless it would now come after the item's day: then it goes, and the message says so and asks when to remind instead. The item's creator is told once: "<text>: перенесла на <date>." with «Вернуть» for a week, which only the creator may press and which puts the item and its reminders back by the same gap. Whoever else the item reminds, or whose morning line a bill is, and who may see it, is told the same once (#896, `_tell_others`), after the quiet hours and with no button, and that a reminder for them went; until then they had only a reminder on another day. The filing's notice cannot say it: the move is made while the facts are found, before the filing exists. "Put back" tells them too, in answer to their message; one still waiting for the morning is withdrawn instead, and they hear nothing, as when theirs never arrived. When telling them fails, the move and its button stand (`fact_move_untold` in the event log). A newly read date standing in conflict with a person's word moves nothing: the person's word holds. A done or cancelled item stays.
- **Gone in bills PR 2a (schema 47).** The monthly digest of the archive's deadlines, its offers (`deadline_digest`, `deadline_offer`, `deadline_considered`, the `offer_deadline` tool), the question asked when a bound deadline's date changed and #143's late binding of a reminder to the record shown before it are gone: the owner did not want deadlines offered in bulk (2026-12-21). Declined offers were kept as cancelled items in schema 46, so a deadline once declined is never offered again. A press on an old offer's or question's button (`deadline:`, `fact_change:`) is told the button no longer works, and its message's buttons go. A date someone asked to be reminded at (`date:reminder…`, `knowledge.ASKED_REMINDER_KINDS`) is still no deadline.

```mermaid
sequenceDiagram
    participant K as Knowledge
    participant F as FactMoves
    participant R as Reminders
    participant P as Item's creator
    participant O as Others it reminds
    K->>K: remember: a date fact's new version with another day (committed)
    K->>F: changed(old key, old version, new key, new version, new date)
    alt the new date stands in conflict with a person's word
        F-->>K: nothing moves
    else
        F->>F: each open item bound to an older version: on_date + gap, bound to the new version
        F->>R: move each active reminder by the gap (its lead kept, one that cannot move stays)
        F->>F: a repeating item: periods.reanchored
        F->>P: "<text>: перенесла на <date>." «Вернуть» (once per item and version)
        F->>O: the same with no button (once, after the quiet hours)
        P->>F: «Вернуть» (the creator only, within a week)
        F->>R: the item and its reminders back by the same gap
        F->>P: "Вернула на <date>."
        F->>O: "Вернула на <date>." (or their message, not sent yet, is withdrawn)
    end
```

## Filing documents

Code: `klepa_core/filing.py` (queueing, the catch-up, the turn's message), the filing turn in `klepa_core/host/reader.py`, `ask_payment` and `say_filed` and a filing's rules in `klepa_core/host/matter_tools.py`, `klepa_core/notices.py` (what a filing did, told); design `2026-12-21-klepa-bills-and-summaries-design.md` (§5.1 as amended by R2–R5.6, the owner's choices of 2026-12-21). Bills PR 2a. It replaces the deadline digest and its offers (above).

- **What is filed.** When a record's extraction ends done and the record has a current date fact (`field_kind` `date…`, not superseded, not hidden), Core queues one `filing` row for that extraction. A filing is **fresh** when its record came from a person's Telegram chat less than 24 hours before; everything else (a re-extraction, a vault or old-Klepa import, the catch-up) is **silent**.
- **No question meanwhile** (#641). The person's own turn answers a document minutes before its filing ends. So Core ends the text it gives the model with a mark (`served.FILED`): a bill or a date within a year is filed by itself, offer no reminder for it; one further off is still offered. It comes only with a document that was not here before and was read or is being read, and only when a reader files at all and one serves the document's space (#646); the other marks' questions stay. The same words in the `plan` tool's description alone were not followed on a real chat.
- **The catch-up** (`filing.catch_up`, at start and every day at 10:00): records with a current date fact in [the 1st of this month − 62 days, today + 365], no thing linked, and whose latest done extraction is not filed yet (a failed filing is taken again a week later) are queued silently, records with a date from today on first, then the rest, oldest record first within each.
- **The turn.** The reader issues a fresh filing right after a week summary and before readings; a silent one only when nothing else waits, outside quiet hours and within the archive's pace (`archive_per_hour`, #419, which counts silent filings too). It runs on the reader peer of the record's space with `# Klepa filing` (the family's language) and six tools: `matters`, `matter`, `plan`, `done`, `ask_payment`, `say_filed`; any other is refused ("a filing may only file its record"), and so is any call once the filing is over. Its message lists the record, the words people sent with it (#727: the captions of every sending, and, for a sending with none of its own, of the other files of its album, only from its space; each once, the newest last, at most five; a forward's and another sender's are marked so; else it says "none") and all its current facts and quotes; the open things its sender sees in the record's space and the family's, each with its items, periods (`p12`: open ones and the last three paid, by whom and when), reminders, and its done and cancelled items of the last 62 days (so a second letter about a paid one-off adds it again never, and the text does not grow with history), and the facts of their other records linked in the last 62 days; the sender's loose items and the family's; and the family's names. Another member's personal items never appear.
- **One thing for one paper** (#981, schema 59). A receipt sent without words got a thing from its filing, and when the person said a minute later what it was, the model made a second one with the same record. `matter.filed_in` says which filing made a thing, and a person's own `matter` on it sets `touched`. One paper may tell of two things, so when a person's words put a record into a thing, the filing's own counts as the same only with every sign there (`matters.filed_alone`):
  - *the words:* the call names this one paper, and the thing it goes into holds no other: several papers put together ("for the tax return") are gathered, not said to be one thing;
  - *the talk:* this person sent the paper in their chat within the last hour, as long as their turn's prompt names it, and the thing they put it in is new or was made since. An older one ("Taxes 2026") may only gather papers, and the filing had it to choose;
  - *the filing:* a fresh one and over, for until then it may make a second thing; it made this one thing (one it made that a person changed since still counts) and did nothing else (no `filing_effect`), and no other filing of the paper is queued;
  - *the paper* lies in no other thing;
  - *the thing* is open, of the same space, holds nothing else (no notes, no other record, no item, a dropped one neither), and no person changed it.

  Then there is one thing afterwards:
  - *a new one asked for:* the filing's own takes the title and the notes, and keeps its id;
  - *an open one made since the paper came:* the filing's goes (`removed`), and `joined_to` leads from its id to the other (`_matter_row`), for the model may have read the old id a call before. Its row and its record stay.
  - *Left alone:* everything else, a leftover being better than a wrong join: what the catch-up filed, an imported record, a paper the other member sent, one of yesterday. A closed target takes none in, and a turn that read a letter removes nothing (#635).
  - *A filing after the words* finds the record in the person's thing: its message says so beside that thing, and the first new one that a fresh filing asks for is answered "already there" with its id (`_put_by_the_person`; `filing.told_in`, once a run); asked again, it is made, for the paper may tell of another thing too. A thing that a person made or named since the paper was read keeps its title and notes (`_named_meanwhile`).
  - *Things from before schema 59* have no `filed_in` and stay as they are. An old imported note told of two things and the catch-up had filed it into both, seconds apart: no row tells that from two that are one.

```mermaid
flowchart TD
    W["a person's words: matter with one record"] --> A{"sent by them within the hour; its fresh filing is over,<br/>made one thing and did nothing else; the record lies only there;<br/>nothing else in it, nobody changed it?"}
    A -- no --> N["as asked, nothing else changes"]
    A -- yes --> Q{"a new thing asked for?"}
    Q -- yes --> R["the filing's thing takes the name"]
    Q -- "no, an open one,<br/>no older than the paper" --> J["the record goes there;<br/>the filing's thing goes, its id leads there"]
    F["a fresh filing asks for a new thing"] --> P{"its record in a thing<br/>the person made or named?"}
    P -- "yes, its first ask" --> U["answered with that one"]
    P -- "yes, asked again" --> M
    P -- no --> M["makes its own, filed_in set"]
```
- **The words sent with a document lead its filing** (#727). A ticket whose caption said that guests were coming was filed as their two departures, for the turn was given the record's name alone. Now the instruction says that those words, where they say what the paper is for, come before what such a paper usually means, and names the case: a travel ticket is guests' when the words say so or none of the travellers it names could be of the family, and then filed by their arrival, with its time and number, and the day they leave, with no reminder unless the words say who meets them (one that tells no arrival, by its departure on the way here: #1206); it adds nothing when the words say that it is neither's; any other is a trip of the family (its departures, reminded the evening before). A filing has the facts alone, so the extractor remembers both ends of every leg, the place in the field's name: a field knows no digits, so two arrivals told apart by a number would be one field, and the later would take the earlier one's place. For the same reason a ticket's facts are about the ticket, by its number and first day, never about the traveller alone: the next ticket of the same way would move the first one's event. Its travellers are facts with no field, or the second would take the first one's place and a member with a guest would look like guests alone. The words are data, as the record is: they close no bill and set no reminder beyond the filing's rules. A photo's caption no longer stands for its name in the message's first line, where it came uncleaned. A filing that added, closed and moved nothing cannot say so to anybody: `say_filed` refuses its line and tells it to plan now what its rules ask for and it left out, or to be done (#1206).
- **Money that goes by itself is no bill** (#1211). A bank's contract said that the bank takes its monthly fee from the account itself, and the filing made a monthly "pay the fee" of it. Now the filing's instruction says: money to come that the paper plainly says is taken by itself (the bank's own fee, a direct debit that is set up, a card on file) gets no item, period or reminder. A bill already there stays until a payment is shown, and the paper's other dates (the end of a contract or a trial, a renewal) are added as ever. In doubt it is a bill, for one missed is worse than one too many: when the family must send, set up or sign something, when the debit is only offered, stands under an "if" or failed, or when the paper does not say how it is paid. A filing has the facts alone; the reading keeps how a payment is made without being told to (measured, so its instruction says nothing of it). The exam's talk `paid_by_itself` has a paper of each kind.
- **Core's rules in a filing**, whatever the model passes:
  - an item goes in the record's space (a matter of another space is refused); a new thing too; a personal record is never linked to a family thing, but may close a family bill;
  - a household bill (shared, `nudge`) is the owner's (`created_by`), and every member sees it (a household bill a document made only: a person's own nudged item stays theirs, and its notices and payment question go to its creator); a personal bill is its member's;
  - reminders by part of the day only ("a filing sets reminders by part of the day"); one whose moment has passed or falls in the quiet hours is skipped and the item still made; a silent filing sets no "soon" moment; no night question (a change that would bring a reminder at night is refused, unless that reminder was allowed at night before, #602); a reminder for another person only from a fresh family record, set directly (its notice tells them): "a filing reminds others only from a fresh family record";
  - an item already there is answered "already there" and nothing is set;
  - a silent filing keeps a period only from the 1st of this month on ("before this month: not kept"); a fresh one keeps any; a period already paid answers "if this record is that bill, do nothing";
  - `done` names the period it closes (row or date), the record its evidence by default;
  - `ask_payment` (a payment the record shows whose bill or period is unclear): one per record, asked of the person the bill reminds (the owner for a household bill), never about a period paid already; a silent filing sends nothing, and its doubt about a bill Klepa reminds of is kept for that bill's reminder (below, #851);
  - `say_filed`: the turn's own line of what it did, one or two sentences, at most 300 characters; the last one counts.
  Each item added, new period of a bill already there, period closed and question asked is kept as a `filing_effect` (`added`, `period`, `closed`, `asked`). So is each call of a fresh filing that changes when a thing already there is or when it reminds whom (`changed`, #874, schema 57), with how the thing stood before and after it, its name then and who saw it (`change`, JSON).
- **An old paper changes nothing said later** (#1010, schema 61). The catch-up files old papers, and a record may be read again; one from weeks ago gave another day for a visit, and the day the person had given since was gone, unsaid. Each thing now has three times (`item`): `person_at`, when a person last changed its day, time, repeat, reminders or their people, or whether it is done or dropped (words in the chat, a button, an undo, a deadline of their own words; the same day said again is no change); `named_at`, when a person last gave its name or its matter, apart from the first, or a receipt would no longer close a paid bill that was only renamed; and `paper_at`, when the newest of the papers that gave its day, time, words or reminders came (the same day given again counts, only another kind or place does not). The time of filing is no measure: the catch-up may make a bill's thing today from January's paper, and file January's receipt a minute later.
  - *What stays:* a silent filing whose record came before either time leaves the thing's words, day, last day, time, repeat, kind, bound deadline, reminders and their people (`matter_tools._said_since`; the answer is `kept`). It may still put a loose thing into a matter, and takes none out of the one it is in. When a person gave only its name or its matter since, both stay (`_named_since`; `left` in the answer) and the rest of the call is done; only a day that stood in the name goes from it when the thing moves (#943). No filing, fresh or silent, takes a private thing into another matter than the person's own. A date fact found late in such a paper still moves the thing bound to it (`FactMoves.changed`), for that is told, with "Put back". The same paper, read again, corrects what it gave itself, until a person changes it.
  - *Paid or not:* only a person's change holds back `done` and `ask_payment`: a newer bill does not make an older month's receipt wrong. A day that is done takes the receipt as its proof. A person's mark on one month of a bill is no change of the bill; their undo of one is. A silent filing opens nothing again but the mark it has just made itself.
  - *A month's due day* (`periods.place_period`) stays when a person changed the bill since, or a paper that came later gave that month. A month that has no row is added as before; the same paper read again adds no second row beside the one it gave then (`new`).
  - *Nobody is told*, and the event log has `old_paper_left`: the thing's id, whether a person or a paper was newer, and which fields, never a word of either. A fresh filing changes things as before, for its notice tells of it.
  - *Things from before schema 61:* nothing says who changed them last, so what a person made, and what was changed since a paper made it, counts as a person's at its last change, its name and matter too (a reminder set later by a button too; a reminder taken off has no time and counts as of the upgrade, but for a bill's, whose own go when it becomes one).
  - *Made anew* (#1013). A paper read again may call `plan` with no id, as when it made the thing (`matter_tools._made_before`). When the same paper gave a thing of the same words for that very day and hour before, and that one is done or dropped, or somebody changed it since, the answer is `kept` and no second one is made. When it gave that day but another hour, the call may be a visit the paper was not read to give the first time. The answer then names each day and hour the paper gave for it, and where the thing is by now, and tells the filing to call again with `again: true` if the record names one more. Another day is added, and a thing nobody touched is `already there` when it is on this very day, both as before.
    - *What a paper gave* (`matters.given_by`) are its `added` effects and those of its `changed` ones that moved the day. The thing itself has the day and hour until either changes, and then the effect keeps them (`filing_effect.line` of an `added` one, "day hour").
    - *The same thing* is also one that is on this day and hour by now, for a paper misread once may be read better, and a repeat on a later day of the same kind of repeat, counted from the day the paper gave, until its last day: the next term, or the next course of a medicine, is another thing.
    - *Not found:* a thing that was moved before this came, by its old day, and one a person gave another name (#1022). A thing the paper's sender cannot see any more is not named and gets no month. `old_paper_left` has no `newer` for a thing that is over and that nobody touched.

```mermaid
flowchart TD
    M["a silent filing: plan with no id"] --> G{"did this paper give a thing of these words<br/>for this day, that is over now or that<br/>somebody changed since?"}
    G -- no --> NEW["added, unless it is there already"]
    G -- yes --> HR{"for this very hour too?"}
    HR -- "yes, and one of these is open and as it was" --> NEW
    HR -- yes --> K
    HR -- "no, and the call says again" --> NEW
    HR -- no --> K2["nothing added; the answer names what the paper gave,<br/>and how to add one more"]
    S["a silent filing: plan, done or ask_payment<br/>on a thing that is there"] --> P{"did a person change it<br/>after this paper came?"}
    P -- yes --> K["left as it is; old_paper_left in the log,<br/>nobody is told"]
    P -- no --> NM{"did a person give its name<br/>or its matter after it?"}
    NM -- yes --> NS["these two stay"] --> W
    NM -- no --> W{"what is asked?"}
    W -- "done, ask_payment" --> D["as before"]
    W -- "day, time, words, reminders,<br/>a month's due day" --> N{"did a paper that came later<br/>give it?"}
    N -- yes --> K
    N -- "no, or it is the same paper" --> D
```
- **Failures.** Three counted attempts, then `failed` and `filing_failed` in the log; the catch-up takes it again a week later. A restart puts a running filing back in the queue.
- **The fresh notice** (`Notices.send_due`, every 30 s): three minutes after the sender's last fresh filing ends, with none of theirs queued or running and no document of theirs from the last day still being read (half an hour at most, #602), one message to the sender and one to each other person an effect concerns (the owner for a household bill; an item's reminder recipients; else its creator). The sender's copy holds the filings' own lines, or Core's plain ones ("Завела: …", "Завела счёт: …, <period>", "Отметила оплаченным: …"); another person's copy takes a filing's own line only when the record is the family's and all that filing did concerns them, else the plain lines of what does, so a personal record never speaks to another member. An item dropped meanwhile is left out of a copy that waited. So is a period paid meanwhile, in the copy of who paid it (another person's says «Завела, уже оплачено: …, <period>»), and a question about one; a new bill whose period was paid is told as «Завела, уже оплачено: …», for its next days still come, and the filing's own line, which asks for the money, is not taken (#784). The others get no message at all when everything it would tell them was paid before they could hear of it (#1047, `_came_done`): in the chat, by a second paper, or by the bill's own, a receipt. Beside something still open it is told as above, and that a bill they knew of is paid is always told (also a period of one that was there before, once a morning reminded them of it), so nobody pays it twice. Under it one «Не надо — <item>» per item added and still open (a plain «Не надо» or a number when a name does not fit its button, #642), at most 8, then "и ещё N"; a new period of a bill already there has no button (the bill stays). Another person's copy waits out their quiet hours; the sender's goes at once. An effect is told once per person and never after a week. **What the person dealt with in the chat is not told to them** (#867): when their own turn changes, ticks or drops the thing (`plan`, `done`, `drop`), what fresh filings added counts as told to them from then on, by a `filing_notice` row that sent nothing (`notices.dealt_with`); a period or a payment only with `drop`, or with `done` of that very day, for a change of the thing says nothing of a payment. A turn whose answer never came to the person told nothing (`matters.IN_VAIN`), and once a filing changes the thing's day, time or reminders after the chat, that it was added is told after all (`notices.not_as_told`). So does a thing `matters` or an `already there` showed, when a word of their own message (one with no document) is in its text, a word under six letters whole; in doubt the notice goes. Somebody else the thing reminds still hears of it, and of several things only the others are told. **A notice speaks of the thing as it is now**: a filing's own line goes only when it covers what is told and nothing the filing added was changed by anybody else since; else Core's plain line has the thing's day, time and reminders to come («Завела: …, 20.01 19:00. Напоминания: 19.01 10:00.»). **"Not needed" takes no reminder somebody set in the chat**: the thing stays with those and only the filing's reminders go. The answer says so as a person would (#881, `kept.py`): the thing by its short name (a text over 30 characters up to its first comma, bracket, dash or full stop outside quotes), whose wish it is (the presser's, one other person's by name, or several people's), and the days in words, the hour only for today («Оставила «Спектакль „Ромео и Джульетта“»: по твоей просьбе напомню 3 и 9 февраля. …»); of more than three times, or of a repeat, only the first and that more follow. **It goes before the first reminder of what it tells of** (#726, `Notices.before_reminder`, asked by `Reminders.fire_due` for each due reminder and by the morning's bills): when a reminder of an item a fresh filing added or moved (#874) is due and its people were not told of that filing yet, the notice of that filing (of each that added or moved it) goes first, at once, with its "Not needed"; the sender's other filings go on waiting their three minutes. While a filing that added the thing or changed more of it than its last day still works, the reminder waits for it, four minutes at most and never into the quiet hours, where it would stay until the morning; then it goes without the notice, as it does when the filing failed (which tells of nothing but what it had moved) or when the Mac slept past the wait (a sleep that begins in those minutes and ends in the quiet hours leaves it for the morning). A failure here is logged (`notice_first_failed`) and holds nothing back. A sender whose filings are told in two notices so may be asked two payment questions, one under each.
- **A document that moves a thing** (#874). `notices.moving` keeps how the thing stands before a filing's `plan` and `notices.moved` how it stands after it (`notices.stands`: its day, last day, time, repeat, and each reminder's time, repeat and people), also when the call is refused half way; a call that changed none of it leaves no row. The notice then has one line for the thing, as it is now, whoever sent the documents and however many calls or filings moved it: what it is called, its new day and time, and when it reminds the reader («Перенесла по новому документу: «…», теперь 5 февраля в 10:00. Напомню 4 февраля в 19:00.»). **The day is said once** (#943): the name in that line is the one the reader knew, unless somebody gave the thing another since, and `kept.timeless` takes the thing's own day and hour, old and new, out of it, where they surely stand as such: not one end of a longer span ("10:00-14:30"), a sum or a room in bare figures ("5.02 EUR"), nor part of a name ("the 10:00 hotline"). A filing leaves them out of an item's text to begin with, for they are its fields and may move: its instruction says so, `plan` refuses such a text and gives the one without them, and a filing that moves a thing takes the old day out of a name an older filing gave. A person calls a thing as they like.
  - *Who hears of it:* the sender and whom the thing reminded before or after the call, or had reminded already by a reminder that is over (they know the old day, #917; a bill's one person too; of a thing that had no reminders its creator too), and only if it is another thing for them: its day, last day, time or repeat, or their own reminders. The sender reads of everybody's reminders, the others of their own; whom it reminds no more is told so. The author of a reminder taken off that reminded only others gets this notice too, once for all of it (#921): the line says whose reminder of theirs is off ("Your reminder for Member is off."), or that none is left at all. `moving` keeps which reminders were set for others (`for_others`) and `moved` which of them went (`off`). Their own change of the thing in the chat meanwhile does not hide it, though it hides the rest of the move (`_told`): the line then says only how it reminds. Of a thing dropped or done before the notice nothing is said. For a thing the same filing added, which has no line of a move, they hear at once, as when a person does it. Not of one whose last message went, whoever takes it off (#916). What was moved and moved back says nothing. Who may not see the thing now hears only that it reminds them no more, by the name they knew.
  - *Once:* no line beside one that says the thing was added (that line tells it as it is now) or gave a bill its period, nor while the line that it was added is still to come to this person. While another filing that added or moved it is at work the line waits, half an hour at most, but not when a reminder of the thing is due. All that was moved until then counts as told. What the person did or saw in the chat since is not told, as for an added thing.
  - *In whose words:* the filing's own line only when that filing alone moved the thing, nobody changed it since, their reminders of it are as before, and not when nothing reminds of it any more or a reminder they set for another is off, and the line names the new day (and a new last day) with its month and the time; of two things moved to the same day and time it may mean one. Else Core's.
  - *A filing that failed or was cancelled* tells what it had moved, for that is moved. Things not open are not told of, and are when they are open again within the week.
- **A thing an old paper moved** (#895, `Notices.moved_by_old_ones`). A silent filing keeps the same `changed`, and whom it concerns hears of it with the day the paper came, for nobody has just sent one: "Moved, by a document of 16 January: "Dentist" is now on 5 February at 10:00. I will remind you on 4 February at 19:00." What a person or a newer paper said since is not moved at all (above, #1010).
  - *Who hears of it* (`_Move.silently_concerns`): whom the thing reminds or reminded (of one that reminds nobody, who made it), when its day, last day, hour or repeat is another one, or when it reminds them no more; and who set a reminder for somebody else that went. The paper's sender only as any of these.
  - *Beside a paper sent just now* (#874) that moved the thing too, its notice tells it, once, to whom it concerns, in the filing's own words when they fit: not when the old paper took a reminder off or gave another repeat or last day, which that filing does not know of; who hears of the old paper's part alone, as one it took the reminder off, gets this message. An old paper at work holds no fresh notice.
  - *What says nothing:* a reminder at another time while the thing stands, for that reminder says it; a bill's other due day, which its own message in the morning gives; what was moved and moved back, is past, done or dropped; what the person changed or saw in the chat since; and a move of a thing the catch-up made and has not told of yet, for its line tells it as it is now.
  - *In which message:* the first lines of the catch-up's message, or lines in the notice of a paper sent just now, when one goes to this person anyway (there when they are five at most). Otherwise one message for all of them, five by name and "and N more", when no silent filing waits and theirs have settled, outside quiet hours; all of them once the first has waited a day, for a catch-up may be long. A thing whose old or new day (of a repeat, the next one) is within 24 hours waits for no other paper: such ones go together three minutes after the last of them, but not at night. Before a reminder of the thing its move is told first (`before_reminder`), at night only to whom that reminder goes. One whose line cannot be made is set aside alone (#913).

```mermaid
flowchart TD
    M["a silent filing moved a thing"] --> C{"does it concern this person?<br/>another day or hour, no reminder any more"}
    C -- no --> X["nothing"]
    C -- yes --> Q{"quiet hours?"}
    Q -- yes --> Q2["in the morning"] --> A
    Q -- no --> A{"does a message go to them anyway?"}
    A -- "the catch-up's, or a fresh notice" --> L["its lines in that one"]
    A -- no --> N{"is the old or the new day<br/>within 24 hours?"}
    N -- yes --> S["one message, three minutes<br/>after the last near one"]
    N -- no --> W["one message for all of them, when no<br/>silent filing waits, or after a day"]
    RM["a reminder of the thing is due"] --> S2["its move first, then the reminder"]
```
- **Nothing is told of a thing its reader may not see now** (#788), in no notice and in no count of the owner's catch-up.
- **What could not be filed** (`Notices.unfiled`, #646). The mark above promised a filing, so when a document's reading, fact finding or fresh filing used up its attempts, its sender gets one plain line, under the first document it is about: Klepa could not finish it, and the person can name the date or the bill. One line for all that failed together (three minutes after the last failure, with nothing else of theirs from the last day still being read, looked at or filed, half an hour at most), up to three files by name; after the sender's quiet hours; once per record (a `filing_notice` row `unfiled:<record>`), so a weekly retry that fails again is silent and one that succeeds brings the usual notice. Never for a message the person cancelled, a silent filing, a file that came over a day before it failed, a recording, a document filed all the same though a page of it failed, or one the person has an item for by then (from one of its facts, made by the turn that answered it, or in a thing the record is in: a thing made since with nothing but what came in the same message, or, in any other thing, on a day the record names and with a word in common with it; the plumber somebody plans in "Flat" hides no failed bill that lies there too, #983). A document read well with no date found is not told; one with a page that failed and no date in the rest is, as the date may be on that page.
- **«Не надо».** The first press, by either person, drops the item with its reminders (`Reminders.drop_item`); every copy's button is spent, the presser's ticked, the other marked "<name> убрал(а)". A press that comes after answers "Уже убрано." and changes nothing. "Верни …" in words brings it back (`drop` undo). A bill has no reminders whose author could be told, so when one is dropped or brought back in words, Core sends a line to the person it reminds and to whoever had its «Не надо», not to the one who did it, to anybody who does not see the bill now, nor to one whose notice of it has not gone yet (#602). The item goes before the buttons are spent: a stop between the two leaves a button that still answers, and that press takes the other copies' buttons off too.
- **A notice that cannot be made** (#913, `Notices._tell_what_can_be`) keeps no other back. When the one message to a person fails, each thing in it is tried alone, with nothing sent (its transaction is rolled back); the ones that can be told go in one message as always, the others are set aside. A thing set aside is logged once (`notice_set_aside`: the person, the effects' ids and the error's type, never the text), the owner hears that there is one (the alert `notice_set_aside`, once a day at most), and it is tried again at each pass until it is a week old, so a release that mends it lets it go. The same holds for the catch-up's message and for the line about documents that could not be filed. A database that does not answer (`sqlite3.OperationalError`) sets nothing aside: the step fails and all of it is tried again.
- **The payment question.** With the notice, the oldest pending question among its filings goes to its person as its own message with «Да» / «Нет»; the others stay pending and are never asked. «Да» closes that period as the person's own mark, the record its evidence; «Нет» leaves it open; only the person asked may answer, once. A week unanswered, it lapses and its buttons go.
- **Who hears of a receipt** (#1311, `payments.may_hear`). A question names the receipt it is about, so it goes only to who may read that paper. Of a paper of the family's the person the bill reminds is asked, or, when it came by mail, the one whose mail it was; of a private one its own person, whoever the bill reminds, and their «Да» closes the family's bill. A silent filing's question is for the bill's morning line: when that line is another's, it is left out of Klepa's words, of Core's template and of the button, and waits; a silent filing sends no message of its own (R2.5), so its own person is not asked, and finds it beside the bill in `klepa__matters`. A notice of what a private letter's filing did is marked as a letter's for everybody, and who wrote it is named only to its own person; to another the mark says that the sender is not confirmed.

  ```mermaid
  flowchart TD
      Q["a filing is not sure:<br/>does this receipt pay the bill?"] --> P{"whose paper is it?"}
      P -->|"the family's"| B["the person the bill reminds;<br/>of a letter, whose mail it was"]
      P -->|"private"| O["its own person"]
      B --> F{"just sent in?"}
      O --> F
      F -->|yes| A["asked with the notice, «Да» / «Нет»"]
      F -->|"no, filed silently"| M{"may the reader of the bill's<br/>morning line read the paper?"}
      M -->|yes| L["asked in that line, once"]
      M -->|no| W["the line says nothing of it;<br/>the question waits"]
  ```
- **A receipt that names no month** (#851, `klepa_core/payments.py`). A bank's receipt gives a supplier and a sum. One filed silently was linked to its bill, whose total the turn was not shown, so the bill stayed open and would have been reminded of after it was paid. Now the filing's message names the open periods whose own paper (the record whose filing gave the period) has a sum of this record, which sum it is, up to 15 facts of that paper, the same bill's other open periods due by then with no sum known, and the periods of that sum marked paid already, with the day (`payments.paid_alike`, within 62 days of the open one's day): copies of a receipt keep coming, and where every month has the same sum, last month's copy would look like this month's payment. `remember` has no field for money, so a sum is a number of an `other`, `number` or fieldless fact that its value or quote writes like money, with cents or beside a currency (no percentage, nor a small number that may be a day or a time), and the grouping of its digits does not matter; an account or contract number that both papers of a supplier share is none. Core only finds the periods: a sum alone closes nothing. A receipt that names its month closes that month as before. One that names none is clear when it is the supplier's only open period with that sum as its total, paid after the bill was issued (with no issue date known, within the month before its due day or later) and after the day such a period was marked paid; a payment by that day, or from before the bill was issued, is another month's, and changes and asks nothing. With several such periods, one with no sum known, another sum or a doubt of the supplier the turn closes nothing and asks. A silent filing's question stays `pending` in `payment_question` (known by `filing.fresh = 0`, no `filing_effect`, once per record and period), sends no message of its own, does not lapse while it waits, and goes with the bill's next reminder (Bill nudges, below); it lapses a week after it was asked, or once the period is open no more. In a person's own turn `klepa__get` and `klepa__search` give a document `may_be_paid`: the open bills of its sum that the person sees, and those a filing doubted (of a bill's own paper, by which receipt), and an item's period shows `maybe_paid_by`. Both say to close the period with `done` when the paper shows that very bill paid, else to ask, and never to call it paid and leave it open. A paper that gave a period is a bill, so next month's of the same sum is not taken for a receipt; a record of a space the asker does not see is never named.
- **The catch-up's message** (`Notices.catchup_done`; short since #680, the owner, 2026-12-22): once no silent filing is queued or running, outside quiet hours, what the silent filings did that concerns the owner goes to the owner once. What old papers moved comes first in it, when it goes at all (#895). Two lines at most stay the filings' own (or Core's plain ones), with no header. More is told in counts, written by Core from the filings' effects, each count in the form its number takes (`[counts]` in the locales):
  1. the documents filed since the last such message; the bills it touched that something still reminds of (the morning's message, or a reminder of their own); how many of them are paid. A bill is known by its nudge or by a period a document gave it, never by its text: a repeating `due` item is a check-up or a pill too. The month is named when the label of every period it closed names the same one; a bill with another period waiting is called paid only when what waits names another month;
  2. "Waiting to be paid": those bills' open periods whose day has come or passed, the oldest first, five by name, then "and N more". A one-off invoice carries no such mark, so it stays among the dates;
  3. "No reminder is set for": the periods it gave that nothing reminds of (of a person's own bill with no reminder; a final bill wholly after the contract's end, its due day and the rule's own, also while the contract runs), by name the same way;
  4. "Marked paid": what else it closed, by name the same way;
  5. the other items added: birthdays (a yearly event whose text says so, by `[birthday]` in the locales) and dates (all the rest), and that "show what you added" lists them.

  A part with nothing in it is left out, and so are an item dropped since, a payment undone since (what was paid since is told in a small one as in the fresh notice, #784) and, in the counts, an item of a thing closed since; a catch-up that changed nothing, or whose items were all dropped since, says nothing. A member's own things are never in it. Each step of the notices' loop runs on its own, so one that fails holds no other. "Show what you added" is `matters` with `added: true` (`_from_documents` in `host/matter_tools.py`): for each catch-up of the last 30 days, the items its filings touched that the person sees and nobody dropped, each with what was done; the message itself is in the person's turn for a day (`host/recent.py`).

```mermaid
flowchart TD
    E["extraction done"] --> D{"a current date fact?"}
    D -- no --> X["nothing filed"]
    D -- yes --> Q["filing queued"]
    CU["catch-up: at start, daily 10:00"] -->|"silent, by date then age"| Q
    Q --> F{"fresh? (a chat, < 24 h)"}
    F -- yes --> T1["issued after the week summary,<br/>before readings"]
    F -- no --> T2["issued when nothing else waits,<br/>outside quiet hours"]
    T1 --> TURN["# Klepa filing on the record's reader:<br/>matters, matter, plan, done, ask_payment, say_filed"]
    T2 --> TURN
    TURN --> EF["filing_effect: added / period / closed / asked,<br/>changed, with before and after"]
    TURN -->|"attempts used up, fresh"| U["one line to the sender:<br/>could not finish these"]
    EF -->|"fresh"| W["3 min after the sender's last fresh filing"]
    W --> H{"dealt with in the chat since?"}
    H -->|"yes"| NN["nothing of it to that person"]
    H -->|"no: moved"| MV{"another thing for them,<br/>as it is now?"}
    MV -->|"no, or as before again"| NN
    MV -->|"another document still moves it"| W
    MV -->|"yes: one line"| N
    H -->|"no: added, closed, a period"| N["one notice per person, each thing as it is now,<br/>«Не надо» per added item"]
    N -->|"«Не надо»"| K{"reminders set in the chat?"}
    K -->|"no"| DR["the thing goes"]
    K -->|"yes"| KP["only the filing's reminders go,<br/>the answer says what stays"]
    W --> AQ["one payment question: «Да» / «Нет»"]
    EF -->|"silent"| C["when no silent filing waits:<br/>one message to the owner"]
    EF -->|"silent, moved"| OM["whom it concerns: with a message that goes anyway,<br/>or one for all (#895)"]
    TURN -->|"silent, a payment not clear"| KQ["question kept,<br/>asked with the bill's next nudge"]
```

```mermaid
flowchart LR
    S1["the owner sends a household bill"] --> O1["the owner"]
    S2["a member sends a household bill"] --> M2["the member"]
    S2 --> O2["the owner (after quiet hours)"]
    S3["a personal bill"] --> P3["its member only"]
    M2 -. "first «Не надо» wins" .- O2
```

## Bill nudges

Code: `klepa_core/nudges.py` (`Nudges`: queue, the turn's message and write, send, the ✅, the loop), the nudge turn in `klepa_core/host/reader.py`, `write_nudge` in `klepa_core/host/tools.py`, `bill_person` in `klepa_core/matters.py`; design `2026-12-21-klepa-bills-and-summaries-design.md` (R3.1, R3.4, R4.4, R4.5, the owner's choices of 2026-12-21). Bills PR 2b, schema 49 (`bill_nudge`, `bill_nudge_line`).

- **Whose bill.** A nudged bill reminds one person (`matters.bill_person`): a household bill (shared) the owner, or the member who took it over; a personal one its member. Its notices go to the same person, and so does its payment question, but for a receipt that is private to another (#1311).
- **Taken over** (#1250; `matters.take_over`). Whoever says "I pay this" has the bill: `plan` takes `payer: me`, and `item.payer` (schema 75; empty: by the rule above) keeps the member. Everybody says it for themself alone. Nobody puts a bill on another, and Klepa says who has to say it. Nor is it noted of them: the model writes "she pays it" in the same step in which the bill is refused her, before it has read why, so a fact of that turn that names both the member and the bill gets the same refusal (`ToolBox.noted_as_payer`). What else the message said is kept. The owner gets one back by saying that they pay it. A filing says nothing of it, and neither can the turn that read a letter or a page. It is of a shared bill with a morning line; of anything else it is asked whom its reminders are for. In the same transaction:
  - who paid it until now is told once, after the quiet hours ("… pays this from now on"), for their mornings end: else both might pay, or neither. They are not asked, for a word takes it back; a line that still waits is withdrawn when it is no longer true;
  - the morning line goes to the new payer from the next morning on, and one that waits to go to the other leaves the bill out. The button of one that went still closes its periods: who paid until now may have paid this one;
  - the new payer's [summaries](#month-and-week-summaries) tell it, whatever another said of those (their own word about themself stays), the others' say that they do this, and the word about the others' summaries is theirs from now on (`on_whom`).

  A later paper of the same bill that makes a new item keeps the payer as it keeps whose summaries tell it. `klepa__matters` names the payer of each shared bill (`payer`). "I pay this" sent with the very paper that makes the bill is not heard, for its filing comes after that turn.

  **Never nobody's.** A bill falls back to whose it is by the rule above (`whose_summaries.falls_back`), and into that person's summaries, when
  - the payer takes their word back ("forget that I pay it": `payer: none`). Nobody takes back another's. Core sends the other no word of it; their morning line comes again. To have only the remembered fact forgotten moves no bill, for Core cannot tell what a fact is about: the answer of `forget` then names the bills they have by their word, and how to give one back;
  - the payer is a member no more: looked at each time Core starts (`left_behind`). A bill whose maker has left as well is the owner's, but a loose one that only its maker saw is not shown to the owner by this;
  - a snapshot from before the change is restored: it is as it was then.

  **What the one before kept to themself stays theirs.** The bill's words come to the new payer as to any reader, without what another keeps back. The question whether a receipt pays it goes only to who may read that receipt ([who hears of a receipt](#filing-documents), #1311). A private bill cannot be taken over, and the answer about one is that of a bill that does not exist.

```mermaid
flowchart TD
    S["“I pay the internet”"] --> W{"about whom?"}
    W -->|"another member"| R["nothing changed, nothing noted:<br/>only they can say it"]
    W -->|"themself"| B{"a shared bill with<br/>a morning line?"}
    B -->|no| A["refused: whom its<br/>reminders are for"]
    B -->|yes| H{"theirs already?"}
    H -->|yes| N["nothing to do"]
    H -->|no| T["item.payer"]
    T --> P["new payer: morning line,<br/>payment question, notices,<br/>the word about the others' summaries"]
    T --> O["who paid until now:<br/>told once, no more mornings"]
    T -.-> F["they take the word back, are a member<br/>no more, or an older snapshot is restored"]
    F --> Z["whose it is by rule, else the owner's:<br/>morning line and summaries"]
```
- **What is due** (`Nudges.due_rows`): every morning at 09:00 (`DailyJob` `bill_nudges`, after the week summary's; a catch-up runs it once after sleep), each member's open periods of their nudged bills whose item is open and kept (`due`, its thing open, not past its end by the earlier of its due day and the rule's own): one due **in two days**, one due **today**, and one **passed and unpaid** (a bill reminds until paid). One line per bill, its periods together ("за ноябрь и декабрь"). A member with none gets nothing; a day is queued once (`UNIQUE(person, day)`).
- **The turn.** The reader issues a queued nudge after the person's week summary of the day is over and before a fresh filing, on the person's own reader peer, with `# Klepa bills` (the family's language) and the one tool `klepa__write_nudge`; any other tool is refused ("a nudge may only write the nudge"), and `write_nudge` anywhere else too ("only a nudge writes it"). Its message lists each period as `n<line> | bill | period | due <day> | due today / due in 2 days / N days late`, and `maybe paid: <question>` after the period a silent filing was not sure of (#851): that one is asked about, not asked to be paid. The write must name every line's id once ("ids: every listed id, each once, and no other"), at most 1,000 characters. One chance, like the week's: a reply without the write, a failed turn, 600 s, or a restart, and Core's template goes.
- **Sending** (`Nudges.send_pending`, every 30 s, each person's on its own): never in quiet hours, never after its day (an unsent one is `dropped` the next day), and only once the person's week summary of the last seven days is sent. Each bill's periods are read again with the queue's own test of a kept bill (open, its thing open, within its end): a bill or period paid or no longer kept meanwhile is left out, and then Core's template («К оплате:», periods by name or day) of what is still open goes instead of the written text (which named it); a nudge with nothing left sends nothing. Under the message one «✅ <bill>» per bill, for 24 hours (`nudge_paid:<line>`). Its button says "Already paid", never the bill's text: "✅ Pay the tax" read as if a press paid (the owner, 2026-12-22). Several bills are numbered in the text and the buttons carry the numbers. A filing's "Not needed" (`buttons.named_labels` too) keeps a name that fits a phone's button; a single one that does not goes without it, several are numbered. Only a message with no room for the numbers has its labels cut. A filing's kept question (#851) goes in the message, unless it is of a record private to another (#1311), in Klepa's words or under the bill's line in Core's template; one a bill, the oldest first, once: the next morning only reminds. One kept after Klepa's words were begun waits for the next message.
- **The ✅** (`Nudges.pressed`): only the person nudged; once. It closes exactly the periods its line stood for that are still open, as the person's own mark (`close_occurrence`, so any reminder firing of those periods is closed too), and the button is ticked. When the message asks whether one of the bill's several periods is paid, the button stands for that period alone, named in the numbered list, so that a yes to January does not close February; The receipt is the mark's evidence when this message asked about it; a later plain reminder's ✅ is no yes to that question (#851). A press after the first answers «Уже оплачено.». A bill paid another way (a receipt's filing, «оплатил» in words) has its ✅ ticked on the next pass (`settle_lines`). One cancelled meanwhile only greys, and so do the buttons a day later, when the next morning's message has new ones (#603).
- **In words.** `done` on a nudged bill with no row or date closes its **oldest** open period and says which it closed and which are still open; `plan` on a bill (made one now, or one left with reminders) cancels the item's reminders, since the bill now reminds each morning, and says how many it cancelled (#601). `nudge: false` with `remind` in one call takes the morning line off and sets the bill's own reminders (#1240); `remind` alone is refused, and the refusal names that way.
- Each step of the loop runs on its own (`nudges_failed` in the log); one that fails holds no other.

```mermaid
flowchart TD
    J["09:00 daily job"] --> R{"open periods of the person's<br/>nudged bills: in 2 days, today, late?"}
    R -- none --> X["nothing"]
    R -- some --> Q["bill_nudge queued, one line per bill"]
    Q --> W{"week summary of the day over?"}
    W -- yes --> T["# Klepa bills on the person's reader:<br/>klepa__write_nudge"]
    T -->|"written"| S
    T -->|"no write, failed, 600 s, restart"| TPL["Core's template"]
    KQ["a silent filing's kept question:<br/>is this period paid?"] -.->|"one a bill"| T
    KQ -.-> TPL
    TPL --> S{"quiet hours? its day passed?<br/>week summary sent?"}
    S -- "send" --> M["one message, a ✅ per bill still open"]
    S -- "day passed" --> D["dropped"]
```

```mermaid
sequenceDiagram
    participant P as person
    participant TG as Telegram
    participant C as Core (Nudges)
    P->>TG: presses «✅ pay heating»
    TG->>C: callback nudge_paid:<line>
    C->>C: the presser is the nudged person? the button unused?
    C->>C: close each still-open period of the line (close_occurrence)
    C->>TG: tick the button
    Note over C: a second press: «Уже оплачено.»
```

## Month and week summaries

Code: `klepa_core/week.py`, the summary turn in `klepa_core/host/reader.py`, `write_week`, `week` and `week_summary` in `klepa_core/host/tools.py`; designs `2026-12-06-klepa-stage4b-this-week-design.md` and `2026-12-21-klepa-bills-and-summaries-design.md` §5.3 (bills PR 3, #585, #598); spec 6.3.

- **What a summary holds** for a person: what awaits them, built from the items they see (`matters.item_visible`: the family's, their own, a household bill), open, in an open thing or none, and not kept out (`item.in_summary`, schema 50: `plan` takes `in_summary: false` for "not in the summaries", for one member or for all (below), and the item's reminders still come; only on a person's word, which the tool did not say before #1209, so lone reminders were made with it off, unasked: schema 70 puts the open ones of one time and with a day back). Never a reminder, never a reminder's time but as the time of a frequent thing that has none of its own (below), never a date fact on its own: what happens is an item. By kind:
  - **often** (`f<item>`): a rule more often than weekly (daily, every 1–6 days, weekly on two days or more) is one line at the top, with its times (those of its active reminders of the day itself, a course's five a day; its own alone when none of them comes at it, for they come ahead of it then) and its last day ("every day until 14.01"), only while one of its days in the period is still to come and not done. The writer is told how often it comes and when (#1209: "several times a week" told nobody anything): `every 3 days | this week: Monday 2026-12-28, Thursday 2026-12-31, Sunday 2027-01-03`; nothing of days for one of all seven; in a month the next day alone, or the day it begins. In a month every weekly rule is one too, so a gym day is one line and not four or five (#608); a weekly line names its weekdays ("Regularly: protein shake — monday 16:30"), and the week keeps a one-day weekly item by its day;
  - **taken off** (#781, `week.taken_off`): a to-do of every day or week whose reminders were all taken off (every one `cancelled`; one that came its last time is `done`, and its thing stays listed) is in no week, month or summary until one is set again; `klepa__matters` still shows it, with `off` and no `next`, so it can be found, brought back or dropped. A thing that comes less often stays (a payment is due all the same), and so do a bill, an event that is no to-do, and what never had a reminder;
  - **event** (`e<item>@<day>`): each occurrence in the period not marked done, at the item's own time; a one-off span (a trip, `end_date` after its day) that overlaps the period once, on its first day in it, with its end (`trip — 15.01`);
  - **due** (`d<item>@<day>`): each occurrence of what must be done by a day, never with a time; a nudged bill by its open periods instead (`p<row>`, the period's label in the text). So is a **task of one time with a day** ("remind me on the 28th to buy the syrup", #1209), without its reminder's time;
  - **left** (`l<item>@<day>`, `lp<row>`): a to-do or due item whose latest occurrence in the 14 days before is not done, that one once (a newer time lapses an older); a nudged bill's every earlier unpaid period, with no cut (it reminds until paid);
  - **open** (`o<item>`): a to-do with no day, or a task without a day or one that repeats; one of one time whose day is past, once it is no more left over.
- **Whose summaries** tell a thing (#1241, `whose_summaries.py`; the owner: a bill that one of them pays need not stand in the other's week, and it stays the family's). `item.in_summary` holds for everybody; a row of `item_summary` (schema 71: item, person, told or not, by whose word) is a word about one member and counts before it. Only the week's and the month's summary ask it, with the days of papers they are given: a question, the thing's papers, its reminders, its morning line and the rounds go on as they are. In `plan` it is `in_summary` with `summaries_of`: me (when left out), a member, or all.
  - **Whose word counts.** A member decides for themself, always, and that counts before anybody else's word, said before or after. For the others decides the one whom the thing is on (`on_whom`): a bill's morning line asks them (the owner, or [who took it over](#bill-nudges), #1250), or its reminders are for them alone, also those that came already (of a thing that repeats, those that still come, by their next time or again until their ✅) and those that still wait for a press (#1243); with no reminder who planned it, and for a paper's repeating bill the owner. Of a thing that reminds several, nobody. Who makes a new thing says it for all in that call. What a call may not change stays as it is, and the answer names whom it changed nothing for: only they can say so, by asking. To one who decides for nobody else it says so of every other, however it stands with them, else the note would tell what those chose. A word of theirs about themself is answered with their own summaries alone and "nothing is changed in anybody else's": a list with one name read as if the others were out of it. A bill may lie there twice, once as a thing that only carries a reminder: so a word that takes one out names in `also_told` what else of the same matter those summaries still tell, of the others' only what the speaker decides. A word about all takes back the speaker's own earlier ones, never another member's word about themself.
  - **What is shown.** `klepa__matters` gives `in_summary: false` to the member whose summaries leave it out, with `kept_out_by` when it was another's word; to the one who decides, `not_in_summaries_of`. One member's own choice is shown to nobody who could not change it. No message goes to a member whose summaries a thing was taken out of: they see it when they ask, and a word brings it back.
  - **A later paper** that moves the thing leaves the choice. One that makes a new item to be paid in the same matter takes it over from the last one there of the same words without figures and names of months ("Internet (December)", "Internet, 01/2027"), also when that one is done or dropped; so does one a person splits off, who then hears whose summaries leave it out; making such a one decides for nobody else, unless it is on who makes it. Other words take nothing over: better told once too often than hidden unasked. A filing itself says nothing of summaries, and a turn that read a mail takes nothing out.

```mermaid
flowchart TD
    W["in_summary, summaries_of"] --> M{"about whom?"}
    M -->|"themself"| O["their own word:<br/>counts before any other"]
    M -->|"another, or all"| D{"is the thing on the speaker,<br/>or made in this call?"}
    D -->|no| N["nothing changed for the other:<br/>only they can say so"]
    D -->|yes| T{"has the other a word<br/>of their own?"}
    T -->|yes| N
    T -->|no| C["changed"]
```
- **When:** a daily job at 09:00 (`week_summary`). On the 1st the month (`period = 'month'`, the 1st to its last day); a Mac asleep on the 1st catches it up on the 2nd or the 3rd, once, and the text says it is late. A week due the same morning as a late month is not queued beside it: one message. On a Monday that is not the 1st, the week, Monday to Sunday; a Monday the 1st gets the month alone. One row per person, period and start (`UNIQUE(person_id, period, week_start)`), unless the person's mode is `off`; when the person themself chose `skip_empty`, a summary of nothing but open to-dos is kept as `dropped` (`error = 'empty'`), so a catch-up day does not queue it again; for who chose nothing a turn is made all the same, for it may know of guests or a holiday. The mode is the person's choice (`week_pref`), else `[reminders] week_summary_when_empty` (default false: `skip_empty`).
- **Weight** (#1209: the owner read a list of reminders, not a summary). Core gives each thing one when the summary is queued, from fields alone and never from words, and keeps it in `week_summary.items`:

  | Weight | What | In the text |
  |---|---|---|
  | `must` | a bill's open period; what comes less often than every week or once (an appointment, an event, a birthday that is planned, a due day); an event or a due span over several days that begins or ends now; what is left over from before | always, with its day when that is ahead and known |
  | `free` | what comes every week or more often; a to-do with no day; a due span that goes on after the period; a task of one time with a day, on it or left over | an errand of one time when it must be planned for or somebody needs it (a medicine, a purchase; not the rubbish to take out): fields cannot tell the two apart, so the writer weighs it; the others a phrase when it ends, begins, has waited long or was missed, else not at all: its reminder tells it |
  | `around` | an event that lies over the whole period | no line of its own, only what the time is like (below) |

- **Core's template,** for when no text came: a head, what is `must`, and of what is `free` only what ends in the period and a one-time task, on its day or left over, better told than lost; the days (a week's and a month's first week when the 1st is a Monday by weekday and date, the rest of a month as `dd.mm · <line>`), `14:30 · <event>`, `📄 Due: <due>`, what is left; at most 40 lines and 4,000 characters, cut by whole lines with "…and N more", one thing's line at 600 characters. No habit and no open to-do is in it.
- **The turn:** the reader issues a queued summary before anything else, on the reader peer of the person's own space, with the summary instruction ("# Klepa week", the family's language) and one tool, `write_week`; Core refuses any other, and `write_week` to anyone else. Its message lists the things by id, weight, kind, day, time, end and times, and what helps to weigh a free one (`every week`, `begins now`, `not done the last 3 times`, `open since` a day), cleaned of Core's and the gateway's marks. A habit begins (`begins now` in a week, `begins on` a day in a month) only when it had no time in the 31 days before its first day: put off by a week it has a later first day too, and is no news (#1280); a course that goes on after the summer is. Core knows it by the thing's own history, never by its words: a reminder of it came or was missed for an earlier day, or an earlier day was marked done. Then a month says only when it is `next on`. A habit with neither a reminder nor such a mark leaves no trace, so put off it still begins. The instruction asks for a few warm sentences: the kind of week first, then what matters most, by name, then the short things; never a reminder or when one comes, no course's times, no advice about what nobody knows.
- **What another member does** (#1282; `whose_summaries.others_alone`). A thing whose reminders go to other members alone, or a bill whose morning line asks another, is not this person's to do, though they may see it. Its line says `{who1} does this`, and but for a bill its weight is `free`, so that an errand is left out. An appointment keeps its weight and says `only {who1} is reminded`: it may be the whole family's. A thing for both, or one that reminds nobody, has no such note. No other member is named in the message: `{who1}` is a place, the model writes it as it stands, and Core puts the name in as it sends the text. In `week_summary` the text and the template keep the place, and a later turn that is shown the sent summary (what Klepa sent lately, a reply to it) reads "another member". A text that tells such a to-do and has no place in it is asked about once; one with a place written otherwise is refused, and so is one after a preposition where the language then changes the name (`before_name` in a locale's `own_words`). A part that the person themself quotes out of the sent message stays as they quoted it. Core's template leaves another's errands out and puts the name after a bill or an appointment.
- **A bill that has not come yet** (#1285; `periods.awaited`). The repeat makes a bill's next period long before its paper comes, and told as "due by the 12th" it reads as a debt. Such a period waits for its paper when a paper gave the one before it and none gave this one. It does not when the last one came without a paper too (rent), when a paper of the bill or of its matter says that its day comes back ("by the 12th of every month") or names this very day; in doubt the bill is told with its day, as before. Where no period before is known at all, for the catch-up keeps none from before its month, a paper that gave the bill and names one of its own days of the last four repeats will do. So a contract that names a date near one of its days and says nothing of a repeat is waited for once, in the month after it; from then on the one before came without a paper. Who set the day plays no part: `expected` is of the day, this is of the paper. Its line says `its bill has not come yet` and, when it is so, `the one before is paid`; it is a `must` without a day to say: never left out, and told together with the others in one sentence, of which Core asks neither names nor days, nor who pays. Core's template names them in one line. One whose day is over stays `left` and a `must`, with `no bill of it has come`. In the chat a bill's row and the week have `bill: "not come yet"` until its day is over, and the model is told to keep such bills out of what is to pay and to name them together. The morning message of a bill is as it was.
- **"Around it"** (`rounds/around.py`) is the message's second part: what the time is like, as context and not as a list to tell. Core makes it when the turn is made, not when the summary is queued, so what was forgotten in between is not in it; when it fails, the turn goes without it (`week_around_failed`). It has, each part only when there is something:
  - what goes on, **from plans**: the events of weight `around`;
  - what goes on, **from papers**: guests on a ticket whose flights nobody wants to be reminded of are no plan, and still they are there. Core looks at the date facts of the papers under the open things this person may see, and gives those of one paper with a day in the period, or with one before it and one after it at most 60 days apart. Days of two papers are never joined. Not a thing with a marked bill, a date that repeats or was only asked for as a reminder, a day a listed thing tells already, one that was a chore of the period and is done, one whose open plan is kept out of the summaries, or a paper of which somebody else keeps a part. At most five things and four days of each, every text on one line of 160 characters. A dropped plan stays dropped: it is a no to a reminder, not to knowing;
  - the **birthdays** in the period that only the family's memory has;
  - their **own words** of the last seven days, for a member whose days are noted, without what they keep;
  - what they **wish for the summary** (`learn_habit` with the kind `summary`, each wish on its own, schema 70) and how they like to be answered; and the family's time zone, from which the model knows the holidays nearly everyone keeps there.
- **What a text must pass** (`week_check.py`). Always refused, all named at once: an id in neither list, in both or unknown; a `must` in `left_out`; a bill whose known day is not in the text (a weekday, a date, "today", a range of up to three days that holds it, for that guests stay from Monday to Sunday says no bill's day; in a month the date or the day's number, "the 14th"); a time, a link or a number of five digits or more that no listed thing has, for a stranger's paper may stand in the context; more than 700 characters (a month 1200; 80 more for each `must` past the fifth). Asked about once: any other `must` that is not found by a word of it and its day; when the model says again that the text tells it, it passes, for there are right texts no rule sees ("on New Year's night"). It proves that a thing is there, not that the right day stands beside it.
- **An empty text** says that nothing is worth a message. It is taken when nothing is `must` and the person did not ask for a summary in any case. What goes, by the person's mode as it is at that moment (the row ends `dropped`, `empty` or `off`, when nothing does):

  | Mode | something is `must` | only `free` or `around` | nothing, or only open to-dos |
  |---|---|---|---|
  | on | the text, else the template | the text, else the template or "nothing is planned" | the text, else "nothing is planned" |
  | not chosen, off when empty | the text, else the template | the text, or nothing (the template for a one-time task) | the text, or nothing |
  | off when empty, their own word | the text, else the template | the text, or nothing (the template for a one-time task) | no turn, nothing |
  | off | nothing | nothing | nothing |

- **One chance, then the template:** a reply without a kept text, a busy provider, 10 minutes of running, a restart, or no reader peer: the row fails and Core's template goes, where the table above has one. A summary no turn took within 10 minutes of being queued goes as the template too. Without a background reader the template goes at once. A summary queued by a version that knew no weights gets no turn, and its own template goes.
- **Sending:** Core's own loop sends what is ready every 30 s: the written text, else the template, once (outbox key `week_summary:<id>`), never in quiet hours. A week still unsent when its Monday ends is dropped; a month after its 3rd. A person's bill nudges of the day wait for their summary.
- **On request:** `week` gives the items from today to Sunday (none left over; `by_day`: a repeat that comes on at most three days of the week stands on each of them, as an event at its time, for the owner looked for a course that ended on Wednesday under its days, #1209; one of more days is told once with its days, `every_days` and `days`; the week's days are counted whole, so nothing changes its place towards Sunday; a thing kept out of the summaries is told too, for here the person asks), the person's mode and how many reminders they have (`other_reminders`, #484: none is listed, so asked which reminders are set the model calls `klepa__matters`). `week_summary` changes only the caller's own mode.

```mermaid
flowchart TD
    J["daily job 09:00<br/>(caught up after sleep)"] --> D{"day of month 1–3?"}
    D -- yes --> MQ["month for each person without one<br/>(1st to month end)"]
    D -- no --> MO{"Monday?"}
    J --> MO
    MO -- "yes, not the 1st" --> WQ["week for each person<br/>(Monday to Sunday)"]
    MQ --> I["items they see, in summaries:<br/>often · event · due / bill period · left · open"]
    WQ --> I
    I --> WT["a weight for each, from fields:<br/>must · free · around"]
    WT --> E{"mode off? /<br/>nothing in it, and their own word<br/>is off when empty?"}
    E -- off --> X["nothing"]
    E -- empty --> DR["row 'dropped' (not again)"]
    E -- no --> Q["row 'queued': things + template<br/>(must, and what ends)"]
    Q --> T["turn: # Klepa week<br/>+ things by id and weight"]
    AR["around it, as it is now:<br/>events over the whole time, days of papers,<br/>birthdays, their own words and wishes"] --> T
    T --> WW{"write_week: each id told or left out,<br/>every must told, a bill with its day,<br/>no strange time, link or number,<br/>not too long?"}
    WW -- "no: all that is wrong, named" --> T
    WW -- yes --> S["send the written text"]
    WW -- "empty, and it may be" --> DR
    WW -- "10 min / restart / no text" --> TP{"something must be told,<br/>or their mode is on?"}
    TP -- yes --> TPL["send the template"]
    TP -- no --> DR
    S --> N["the person's bill nudges of the day may go"]
    TPL --> N
```

## The rounds

Code: `klepa_core/rounds/`; `klepa rounds picture` prints what a round of a person would begin with now. Issue #638.

Klepa looks around by herself: at each person's own times she looks at what is near for them, and tells them one thing worth knowing, or nothing. **It is off for everybody until the owner gives it to somebody, person by person** (below). For who does not have it no look runs, nothing is written, and for who was never offered it their turns' standing prompt is to the byte what it was; the owner's says besides that the card is there.

Who has it, and how that changes:

```mermaid
stateDiagram-v2
    [*] --> Off
    Off --> On: the owner's press, for the owner
    Off --> Offered: the owner's press, for another member<br>(in the quiet hours they are asked when these end)
    Offered --> On: their own "Turn on" within 30 days,<br>or their word
    Offered --> Given: "Not now"
    Offered --> Off: the owner takes it back
    On --> Given: their word: do not write first
    Given --> On: their word: write first again
    On --> Asked: a restore of an older copy
    Asked --> On: "Turn on"
    Asked --> Given: "Not now"
    On --> Off: the owner takes it back,<br>and they are told
    Given --> Off: the owner takes it back
```

```mermaid
flowchart TD
    P["round_pref: whose mode is on,<br>their times and days"] --> D
    G["round_again: a look<br>that was set for later"] --> D
    D{"Clock.tick: a time that came<br>and has no row yet"} -->|"more than three hours ago"| S["round: skipped, and why"]
    D --> A{"quiet hours, a round or a talk of theirs,<br>a message still to be sent, two sent today,<br>over 60 % of the plan's five hours or not known"}
    A -->|"something is in the way:<br>asked again at the next tick"| D
    A -->|nothing| Q["round: queued"]
    W["at night: a run writes beside each remark<br>when it would matter (when_words)"] --> C
    F --> W
    Q --> C{"old remarks that share<br>a word with a near plan"}
    N --> C
    C -->|"40 at most, and besides 20 at most<br>on health and papers that run out"| I["pick: a run names pairs of a plan and a remark,<br>up to six on health and papers, four others"]
    C -->|"none, or the same<br>as at the last look"| B
    I -->|"or nothing, when it fails<br>or takes over 60 s"| B
    B --> V["look: a run with this person's box<br>(see below)"]
    V --> R{"its ending<br>(see below)"}
    V -->|"the gateway did not take it: again after<br>five minutes, until three hours after its time"| C
    R -->|"leave, or none at all"| E["nobody hears of it"]
    R -->|look_again| G
    R -->|"bring: a find that rests<br>on what the look was shown"| H{"nice to have, and two<br>of these in seven days?"}
    H -->|yes| Z["kept, sent to nobody"]
    H -->|no| M["find: waiting, then sent"]
    N["items, bills, open to-dos<br>of the next 30 days"] --> O
    F["facts, notes, wishes"] --> O
    O{"Own: did a member say these words<br>themselves, and may this person see them?"} -->|yes| T["the words"]
    O -->|"no: a paper's, a page's, or kept"| K["a field: 'an event, kept'"]
    T --> B["Picture: text and numbers"]
    K --> B
```

What a look may ask:

```mermaid
sequenceDiagram
    participant L as the look
    participant C as Core
    participant O as outside: a module, the web
    participant S as the clean step
    L->>C: matters, recall, remembered
    C-->>L: own words, and fields for the rest
    L->>C: step 2: two questions in her own words
    Note over C: no mark yet: checked, let go.<br>Marked from step 3 on
    C->>O: both
    O-->>L: a stranger's words
    L->>C: step 3: another question of her own
    C-->>L: refused: choose with ask_outside
    L->>C: ask_outside: matter 4, web_search
    C->>S: matter 4 in the family's words, the tool,<br>the town of its day, the month, the weekday
    S-->>C: up to three questions
    Note over C: each is checked
    C-->>L: the good ones
    L->>C: one of them, word for word
    C->>O: it leaves
```

Which town holds for a question:

```mermaid
flowchart TD
    P["one person's lines: their own words, plans,<br>papers with a day, addresses;<br>nothing that anybody keeps"] --> C{"changed since<br>the last look?"}
    C -->|yes| S["a small step: home, away from … to …,<br>or unclear, each with its lines"]
    S --> R{"does the town stand in one of its lines,<br>and is it written as a name, and may it leave?"}
    R -->|yes| K["known, in memory, with its lines"]
    R -->|no| U["these days are unclear"]
    C -->|no| K
    S -->|"no answer"| N
    K --> D{"the day of the matter"}
    U --> D
    D -->|"in a trip"| A["the trip's town, and the home town<br>for what is at home meanwhile"]
    D -->|"at home"| H["the home town: their word,<br>else [rounds] town, else a paper"]
    D -->|"unclear, or two towns at once"| N["no town, and nobody is asked"]
    D -->|"nothing at all says it"| E{"does a matter on a day at home<br>need it now, and was nobody asked yet?"}
    E -->|yes| F["ask_town: the look's one message.<br>Asked once for the family, for good"]
    E -->|no| N
```

How a find reaches its person:

```mermaid
flowchart TD
    B["bring: about, sort, text, from, …"] --> K{"endings.py: is it of this look, theirs to hear,<br>not told before, not muted, sorted rightly,<br>and is its source named?"}
    K -->|yes| T{"said.py: no link, contact or line like Core's,<br>and every day, weekday, time, sum and number<br>among what was shown (shown.py)?"}
    K -->|no| N["refused, with the reason"]
    T -->|no| N
    N -->|"the first time"| B
    N -->|"the second time"| X["the look is over;<br>its matters may come once more"]
    T -->|yes| W["find: waiting"]
    W --> S{"send.py, when the run is over: mode on,<br>before its time and within a day; each matter there,<br>theirs, open, unchanged, neither told nor read since?"}
    S -->|no| D["dropped, and nobody hears of it"]
    S -->|yes| Q{"quiet hours, a talk in the last<br>five minutes, two sent today?"}
    Q -->|yes| W
    Q -->|no| M["outbox find:ID, with Core's own line and the buttons,<br>in the transaction that notes it as sent"]
```

What a press under a find does:

```mermaid
flowchart TD
    M["a find, its buttons for 7 days"] -->|"put it down, remind me, show me<br>(one, when the look named it; 24 hours)"| A["a quick answer: their own word,<br>and their own turn with all its questions"]
    M -->|Useful| U["noted, and ticked"]
    M -.->|"a good or a bad reaction (#1255)"| U
    M -.-> W
    M -->|Not for me| W{"What should I not write first about?"}
    W --> X1["only this: its matters"]
    W --> X2["this sender, or this site"]
    W --> X3["this sort of thing"]
    W --> X4["stop watching for a wish"]
    X1 & X2 & X3 & X4 --> T["taste or round_interest;<br>the question becomes its answer, with Undo for a day"]
    T --> P["the next look's picture says it,<br>and Core refuses such a find"]
```

- **Whose words** (`own.py`). A round may ask outside, so it begins with nothing of a stranger's in view. The words of a plan or a fact are shown only when a member typed them: a fact when its quote still stands in that member's message, a plan when its telling words stand in what a member wrote in the half hour before it was made, moved to a person or named. A forwarded or a pasted message is nobody's, and three letters somebody typed make no longer word theirs. "We go to Lisbon" becomes "Trip to Lisbon": up to two nouns for a kind of event (`plan_words` of the locales, a closed list of what an event is called, and nothing that asks for anything) may stand in a plan's title though nobody said them, when another telling word was said (#1256). A fact has no such room. Everything else is a field that Core words: "an event from a paper", with its day. What somebody keeps to themselves is "an event, kept" for them, and nothing at all for the others, not even that there is something. A plan that some member does not see is kept as soon as it has a telling word of a private fact of its person. One that all of them see is kept only when it is about a password or a code, or when this person is told a word of it that another who sees it is not (`Told`): a word it merely shares with a private fact hides nothing there. Every row passes the doors of the person's own turn as well. A plan stands there as its reminder would come: without what was forgotten, or kept from this person, since its words were given (`Unsaid`, #1153). With no words left it is a kind alone, and no name of its thing.
- **What is near** (`near.py`): the things, trips, bills and to-dos of the next 30 days as the [week summary](#month-and-week-summaries) reads them, with their reminders' times, and hints that rules can find: two things at about one time, a thing in the days of a trip, a trip in 14 or 2 days, a paper that runs out within 60 days or during a trip, a bill a fifth above the one before.
- **Old things that fit** (`old.py`). Of everything a person may see of what was said more than seven days ago, facts and the sentences of the days' notes, Core takes the forty that share the most telling words with a near plan, the rarer a word the more it counts. The words a model wrote beside each remark on when it would matter widen that. The measure is tested on invented remarks in two languages (`tests/rounds_remarks`): of 36 that matter, 30 on average are among the forty. **Remarks on somebody's health, and papers that run out within a year, come besides** (#1229), up to twenty, whatever words the plan uses: "Emil swells up from peanuts" shares none with "baking for the school fair", and a miss there does harm.
- **When it would matter** (`when.py`). "My passport runs out in March" shares no word with "flight to Oslo". So between 04:30 and 07:00, for a person with the mode on, a run is shown up to 60 of their remarks that have no such words yet, the newest first, and writes a few beside each ("trip, flight, border"), or that it will hardly matter. At most five runs a night, one person's remarks in each, none while over 60 % of the plan's five hours is used. Core keeps ten words and 60 characters of letters. A remark two answers left out hardly matters. The words are Core's own: no tool gives them to anybody. They count only while their person may be shown the remark, and go within the hour once they may not; a fact said anew gets new ones. A run that answers nothing at all has judged nothing: it is the run's failure, and the rest waits for the next night.
- **What fits a plan** (`pick.py`). Nearly all of the forty share a word and nothing else. So before the look a run sees the near plans as they stand in the picture and these remarks in mixed order, all numbered, and names pairs. Health and papers that run out are a list of their own there, each to be held against every plan by what happens at it, with six places in the picture; the others have four. With one list for all, the model passed over 8 of 12 such remarks; with two, over one at most. Core lays each beside its plan. It does not run when there is nothing to pick from, nor when plans and remarks are as they were at the person's last look: then that answer stands. It has one try and 60 seconds; without an answer the look goes without old things. A pair that was told or left is not offered again for 30 days, unless the plan changed.
- **Where they are** (`places.py`, `towns.py`). A museum's hours are asked for with a town, and each person has their own, by the day: one may travel alone. So before a look a small run reads that person's lines: what they said in the last seven days, today's words too (`DayNotes.unwritten`, for those alone whose days become notes); what the family told Klepa, with who said it; older remarks that the step above marked as saying where somebody lives or stays (`PLACE:`); plans up to 60 days ahead; and the lines with a day of papers from 30 days ago to 60 ahead, for a ticket or a stay. Such a line often does not say who travels, so below the lines stands what else the same paper says that may name them (its facts that are no day and no address: six at most that are a name, a relation, another field or none, and four that are a number, without the number itself), by the same rules on what is kept, forgotten or held back; a plan that was made of a paper has it too. The step is told that a ticket which names only other people is somebody else's trip and gives nothing, and that one in which nobody is named makes its days unclear at most (#1253), and that an outing of some hours with no town in it is where they live; Core cannot check that, for a name may stand there in other letters. It names a home, towns with their days, or days that are unclear, each with the lines it rests on. Core takes a town only when it stands in one of these lines, is written as a name, is no day, hotel, code or anybody the family knows, and passes the rules of a question by itself. What it cannot tell is a name of another kind: the step's instruction alone holds that. It runs when any line has changed, once a look and for 60 seconds at most; without an answer no town is named in that look. The answer is held in memory alone, and counts only while the lines are as they were: once one has changed, was forgotten or is kept since, no town is known until the step has read them anew. For the home, their own word goes before `[rounds] town`, and that before an address in a paper; two homes at once are none. A find that rests on one names it, which Core reminds her of once, also when she left that source out but a question about the same matter, or one in her own words, was asked for the town; so a wrong one is seen and put right in words: "we live in Y now" counts at the next look.
- **The one question** (`ask_town.py`). When these lines were read and nothing at all says where they live, nor `[rounds] town`, a look is told that it may ask, with a tool of its own (`ask_town`). It names a matter in the family's own words, on one day at home, that needs the town now; the question is its one message, by the rules of a find. A home that is known, believed, contradicts itself, is kept to themselves or cannot be used as a name is not asked for, and neither is one that the step did not read in this look. Before it is sent Core asks once more whether nothing is known. Once it went out nobody of the family is ever asked again, whatever they answer: a restore marks it as asked, too. The answer is a message like any other: their turn knows what was asked (`recent.py`) and remembers it as a fact of the family, and the next look goes by it. The one button under it says "I'd rather not".
- **On and off** (`people.py`, `modules/desk.py`). It stands as "Writing first" among the [modules](modules.md) in the service chat, and only the owner sees that card. A press turns it on for the owner, who is told in their own chat what she will do, where she looks and how to stop it. Another member is asked there first, and nothing begins before their own press. An offer made in the quiet hours leaves when they end. The answer to the press, or to the command, then names that hour, and so do the card and the list of the modules until it has left; after that they say that there is no answer yet. The hour is read from the message that waits in the outbox, never counted again (#1296). The card says no more of the others than on, off, or asked, and how often she looked in the last week. Who had it when the owner took it back is told in one line.
- **One's own settings, in words** (`mine.py`). Who was given it has one more tool among their modules, `rounds_mine`: show, on, off, times (11:00, 15:00 and 18:00 unless they say others; three a day at most, outside the quiet hours; however many, two messages a day are the most), days, where not to look by herself, a wish, a sort not to hear of, and undo. "Not the weather" is both a place and a sort: it mutes the sort as well, so it holds where no weather module is linked, and for what the web says of it. It speaks of this person alone and works in their own chat alone. In a turn that read a stranger's words it only shows: a letter cannot set anything. It is turned on by a message they wrote themselves, never by a button's words or a forwarded text. A wish is their own sentence, word for word from that message, and becomes no fact and no habit beside it, for the others would see that one. What was found is shown by its day, its sort and its matter, never by its words, which may rest on a stranger's.
- **Forgetting a find** (`forget.py`). It goes out of use, and nothing is erased: the message stays in the chat, in the talk's transcript and in the outbox. No later turn is told of it (`no_longer.py`), no later look sees it, its press or the questions that were put outside for it, and `show` lists it no more; one that has not left yet never does. A find is forgotten by itself, by the id that stands in the turn's own list (`forget` with `find:12`): then what it was about is muted too, so she does not come back to it, and `undo` takes both back. And it goes with what it was about: whenever the journal of what was forgotten or kept has moved on, or an hour has passed, Core looks at the finds, the questions and the looks that were put off, and takes those out of use whose matter is gone. A wish it was found for stands until they end it. Words that somebody asks to forget end the wishes of theirs that hold them. What a person set, "nothing from this sender", stays until they undo it.
- **A trip that somebody keeps to themselves** is in nobody's lines, and neither is any line of a paper of which anybody keeps something. In the keeper's own looks its days have no town; in the others' looks nothing shows that there is anything.
- **An agent of their own.** The steps and the look are units of the [background reader](#background-work) on their person's reader peer. A small step has one tool to answer with (`places`, `pick`, `when_it_matters`) and sees no space. They run on the agent `rounds`, with a workspace of its own and without a memory search: on `main` the other jobs' tools were four fifths of the first request. Its sign-in is main's, as a member's agent has it.
- **The look** (`look.py`) has 5 minutes, 25 calls, 10 questions outside and 15,000 tokens of text from outside. A web search counts as 1,500 of them, whatever it found: a look that searched ten times reads no paper after that. It is not begun again when it was cut: nothing counts as looked at then, and the next one looks again. What it reads is nobody's own turn: it opens nothing in the person's session, and moves none of their marks of what is new. What a search brought is written down nowhere, only how much: the event `look_found` has the look's number, how many results there were and how many characters. So a silence after a search can be told from a search that found nothing (#1307).
- **The box** (`box.py`) is put together at each look: Core's own `matters`, `recall`, `remembered` (what was once said), `search` and `get`; every tool of a module this person has linked whose class is `read` or `query`; the web search, if they have it; and nothing they took out. A new module is in it with its installation. A tool that changes something never is. The agent is shown the tools of everybody's boxes, so being shown one decides nothing: Core asks at each call whether it is in this person's.
- **What it is told of the family's things** is told as in the picture: own words as words, the rest as fields, under the picture's numbers. It may open a field by its number, or ask for a word that only stands in what is hidden; then it gets the words, and the look is marked. What another member keeps, or the family forgot, is not there, and no count and no "[not told here]" says that something is missing. A password is in none of it. Saved links are not in the box yet.
- **The mark** (`mark.py`). A stranger's text in view and a free question outside do not go together: the page could write the question. From the mark on she can choose no words, only a matter and a tool. Core sets it when it lets a call go, not when the answer comes, so an answer nobody reported leaves nothing open: a reading marks at once, a question outside from the model's next step on, for the questions of one step were all written before any answer. The plugin counts the model's requests of the run and signs each call with the count; a call without one, with 0, or with a lower one than was seen, counts as after the mark. The mark holds for every later attempt of the look too.
- **What a question may hold** (`question.py`): the rules of the [web search](#web-search), and no name of anybody Klepa knows, in either script and by its short forms (across scripts a short one counts as a whole word alone, in its cases), no sum, no street with a number, no street and house of an address among the facts this person is told, no whole day, but in a field of a tool's own. Core knows a street by its word ("street", "ulica") or by the family's own facts: another one without that word is held back by the instruction alone, and so is what is said of health or money in plain words. Until Core has read every member's name from Telegram, nothing leaves. A refused question is told with its reason, and its words are not kept; one that left is kept for 30 days.
- **The clean step** (`clean.py`). `ask_outside {about, tool}` takes a matter in the family's own words that nobody keeps, and a tool that asks. About any other it is refused, and the refusal says which it is and what is left to do: it is kept; its words are not the family's; it is from a paper, so a plan of the family's own that belongs to it may be asked about. Each is noted in `round_question` with that reason and without words, so it can be counted (#1256). A small run of its own, which saw nothing of the look, is given that matter, the tool's line, the town of the matter's own day (`places.py`), the month and the weekday, and writes up to three questions. It is not told that a letter moved the plan, so it asks for as many days as the tool gives. Core checks each as above; the good ones are offered, and the look may put each once, word for word, to that tool. It has a lane of its own (`host/lane.py`, as the reader of [links](#links)), for the look waits for it, 45 seconds at most.
- **How it ends** (`endings.py`). With one call of three: `bring` (one find), `leave` (nothing, with a word of a fixed list) or `look_again` (a time at which it will be known). After it every call is answered with "this look has ended". What was opened and not told counts as looked at and left. A run that said nothing has failed: nothing counts as looked at. Once an ending is taken, neither a run that fails afterwards nor a restart changes it. A find refused twice ends the look, and what it was about may come at the next one once more; refused there twice too, it counts as left.
- **What a find rests on** (`shown.py`, `said.py`). Core keeps in memory, as long as the look is on, every text it was given: the picture, the answers of Core's own tools, of the modules, and of the web search, which the plugin hands over before the model reads it (`web_found`; what stands around the results, her own question with it, does not count). Every day, weekday, time, sum and other number of the message must stand there, and nothing is written to disk. When the plugin's word did not come, a find that rests on the web is refused. A rule sees a day that stands nowhere. It cannot see one that stands beside the wrong thing, nor read "in a week" or an hour in words. A sum is held against the sums and the plain numbers alone, for the day of a month is none. A link in any script, a mail address, an `@name`, a `/command` and a number of five digits or more are refused, but for a sum that was shown and a name that a module's own line asks for ("Weather data by Open-Meteo.com"). The text is one paragraph, and one that says "From:" as Core does is refused.
- **Where it is from.** Once anything outside was asked or read, the find names its source: a site that was one of the search's results (one that a result only speaks of is none), a module, several of them, or the family. Every day, time and number of it must stand in what those sources gave or the family has itself, so a letter does not answer for what a site says; a find on a letter's new place and the forecast for it names both. One that left a source out is refused once with the name of that source, so that it can be mended. Core writes the line under the message, which nothing she read can take away: the bare sites and the modules' titles, and for a letter that nobody has written from this address before, when the module can tell (`ModuleHub.wrote_before`: its list tool takes `from` and `count`). When it cannot, nothing is said of it.
- **Not twice.** A matter that was told as this sort of thing and has not changed since is refused, a letter for good. What a module returns has a line of Core's above it: which things the person has read with Klepa already, which they were told of, and which an earlier look that ended well has seen. A look stops at its first find, so what else stood in that list was not weighed: it stays new for the next look, three days at most, and the line says so of it. In the first day after the mode was turned on only what is new since then may be told from a module.
- **To look again** (`again.py`). The time stands in what was shown (up to an hour after it, or a day that was named), or is one of the person's own times with a reason of a fixed list. Not in the quiet hours, not after the matter itself, 60 days ahead at most; one matter twice, two a day, five a week, five waiting. A wish may be put off as well, to the day its answer is known. Core keeps the matter's key, the time, the reason and the questions that were asked, and nothing that was read. At that look the matter stands first in the picture and the old questions may be put as they were. A look that failed leaves it for the next. A find names up to three other matters (`also`), which stand there once, too.
- **Sending** (`send.py`, `still.py`). A find goes out by Core, to the chat with this person alone. In the transaction that sends it Core looks once more whether each of its matters still stands, as in the diagram. One that an error in Core keeps from going is tried once more, then dropped. It is known to the person's next turn like every message Klepa begins (`recent.py`), and leaves it when what it was about was forgotten or kept from them (`no_longer.py`). A sent find that rests on a letter or a page is noted as a disclosure, so the turns after it are held as after a record; a find that was never sent leaves no trace there.
- **A refused login** (`modules/login.py`). In a person's own turn the link goes at once. In a look the first time nobody hears of it, for a service may refuse for a day; refused at another look, with nothing that worked between, the link goes and Core tells the person in one line.
- **The household's searches.** All looks together leave the last fifth of the month's searches to the people, take three daily shares a day at most, evenly for each person with the mode, and ten in one look.
- **Needed or nice to have** (`sorts.py`). In the trials a look told something small that fitted a plan more often than not when nothing old mattered. So what rests on an old remark has one of two sorts, and nothing else may have them. Core alone holds the nice ones to two in seven days for each person; one over that is kept and sent to nobody, and the remark stays out of the picture until the week has a place again. The run is told neither the limit nor that it is reached, or it would learn to call a nice thing needed.
- **The picture** (`picture.py`) is a text of at most 2,500 tokens. Each matter has a number in it, and Core knows what stands behind it, so a run can name a matter without its words. When it is too long, the last lines of the least important part go first, and it says how many.
- **Core answers meanwhile** (`ready.py`, `judged.py`; #1260). Nearly all the work before a look is to hold every text the person may see against everything they keep to themselves, and each stage of a look asks it anew: the places, the pick, the picture, the start of the run. It was done on the event loop each time, for seconds, and Core answers nobody while it stands still; a message waits five seconds for it. So each text is judged once. The answer is kept in memory by a digest, with no word of the text, for as long as the person keeps the same things: with one thing more a text is held against that one alone, and when one goes, what gave something away is judged anew. What is kept is read again after every change of the database. While a look waits to begin a stage, and before the words of the night, `ready` goes through all the texts in pieces of 20 ms and lets others go on between them. What changes meanwhile is judged by the stage that meets it.
- **A look that could not start** (`look.py`). When the gateway does not take the run, or refuses it before it begins, nothing of the look has happened. It waits five minutes, then for whatever the clock would have a new round wait for (a talk, the plan's five hours), and is tried again with a picture of then, and with what was picked for it and put off to it. Three hours after its time, or when the quiet hours begin, it ends as failed, `not started`. A look that a restart cut is still not begun again.
- **The clock** (`clock.py`). A round is a row in `round`, one for each person and time, so a restart gives none twice. A look that was set for later goes along with a round of the person's own times when both have come, and one that missed its own time with the next round within a day. While something is in the way the time waits, three hours at most; then the row says what it was, in one word. A Mac that slept past that makes up for nothing. Until #1314 the usual times were 11:00 and 18:00: at the start of Core who never set their own gets the third, and an offer that still waits keeps the two it named (`People._third_look`). How much of the plan's five hours is used is asked of the gateway (`usage.status`), at most every five minutes, and only the numbers are taken from its answer; when it cannot tell, there is no round.
- **What stays.** The words of a round go after 30 days and its rows after 60, and the picture with the round's end (`store.py`). A restore of an older copy turns the mode off for everybody and empties every word in these tables but the wishes. Who had it is asked once whether to go on, and the wishes that came back are read out there, for one may have been dropped since.

`klepa rounds picture --config PATH --person ID` works on copies of the two databases in memory: it can be used while Core runs, and changes nothing. It shows the owner's own picture alone: what the others wrote and wish is not the owner's to read.

## Workflows

Code: `klepa_core/workflows.py` (`Workflows`, `Runner`), `klepa_core/workflow_buttons.py`, the `workflows` and `offer_workflow` tools in `klepa_core/host/tools.py`; design `2026-12-06-klepa-stage5-workflows-design.md` (the owner's choices of 2026-12-06). Stage 5.

A person says «remember how to do it» about something Klepa should do the same way next time. Klepa keeps it as a named procedure: a list of steps of fixed kinds that Core runs itself. The model only recognises the occasion and offers it; it never runs a step.

- **Kinds.** A `document` workflow runs on a record: `label {text}` names it (placeholders `{date}`, `{year}`, `{sender}`, and fill-ins the model gives when it offers, shown filled on the offer), `send {to}` forwards the original to a member's private chat after one line naming who forwards it, `remind {to, before_days}` sets a reminder before the record's nearest future date (waiting up to a day while it is still read), `summary {on}` sends its person, on `MM-DD` each year, the records it collected (the previous year's for a date in January to March). A `request` workflow has `pack {queries}`: each query's best record is sent, and what is not found is named. At most 6 steps, checked when proposed and again at every run.
- **Teaching.** `workflows` `propose` is accepted only when the workflow's name is whole words of the person's own message (never a forwarded one or a file's text). It is kept as version N `proposed` (`workflow`, `workflow_version`, schema 26). A shared workflow's approver is the owner; a personal one's is its own person, and the owner never sees it. The approver gets a card with the steps in words and «Turn on» / «No»: under the answer when the asker approves, else alone in the approver's chat, and the asker hears where it went. OpenClaw sends the answer, so the card (and any line of Core's for that message) goes alone, in reply to the person's message, as soon as the answer is sent; one that no sent answer took goes alone within a minute of the run's end, after two minutes at most (#541, #548). A changed workflow is a new version; a proposal no one decides is dropped after a week.
- **Offering.** An attachment's mark lists the person's document workflows (at most 20) by id, name and «when». The model calls `offer` with the workflow and the record, and Core puts «Do it as last time?» with the filled steps and one button under its answer. One offer per record, ever (`workflow_offer`). When the answering turn could not tell (a scan read later), the extraction's turn may call `offer_workflow` for its own record, sent by a member through Telegram within a day: the offer goes to the sender alone.
- **Running.** The press runs the version active at the press, by the person the offer was for. A version changed since the offer is told, and nothing runs. Each step checks rights as of now (the record visible to the person, recipients members, the record's space); a refused step is reported and the rest go on; the person gets one line of what was done. A record is run once per version; its run adds the tag `wf:<id>`, which the summary lists, so a rename never drops it. A label never overwrites a name the person gave. A request workflow runs at once when the person's own message names it (their words are the press).
- **Rollback.** `rollback` asks the approver with a card; the press brings back the version before the active one. Past runs stay as they were: nothing sent is undone.
- **Loop and job.** Every 30 s Core sends lines no answer took (30 s after the run's end, 2 minutes at most), sets reminders that waited for a date, and drops week-old proposals. The daily job `workflows` at 09:05 sends the yearly summaries, once a workflow a year, up to a week late after a downtime, in one message (a long list is cut with «…»). A step that names a member no longer in the config is refused alone; `remind` follows `send`'s space rule, so a personal record's name and date never reach another member.

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant C as Core
    participant A as Approver
    P->>M: "remember how to do bills: name them and forward them"
    M->>C: workflows propose(name "bills", steps)
    C->>C: own words? steps checked, version 1 proposed
    C->>A: card: steps in words, Turn on / No
    A->>C: Turn on
    C->>C: version 1 active (the one before superseded)
    P->>M: a bill (file)
    M->>C: workflows offer(workflow 1, record)
    C->>P: answer + "Do it as last time?" [Do it]
    P->>C: Do it
    C->>C: version active now = offered? run steps, rights as of now
    C->>P: one line: named «Bills 2027-01-15», sent to the member
    A->>C: rollback (card's button)
    C->>C: version before active again, past runs stay
```

## Quick answers

Code: `klepa_core/host/answers.py`, the `offer_answers` tool in `klepa_core/host/tools.py`. The owner's wish of 2026-12-04: a question Klepa asks that can be answered in a word gets buttons, in any situation where they fit, not only for reminders.

- **Offered by the model:** in its turn, the model calls `klepa__offer_answers` with one to three short answers (up to 30 characters each: "Set it", "At 22:00"), or with none to take back what it offered. OpenClaw sends the answer, and Core puts the buttons under it once it is sent ("Quick answers on a sent answer" under the host interface). They share a row when each fits a third (or a half) of a phone's width, its tick included, and otherwise go one to a row, so a longer answer is never cut short (the owner's test, 2026-12-04). An offer whose answer never comes is dropped after ten minutes.
- **Core's own:** "Put it back" (#1039) stands after what the model offers (`QuickAnswers.offer_own`), which cannot take it back. A run that is given the stored answer of another run's call has it as well.
- **In the step of the change (#789):** each step of the model takes some 4 s, and buttons offered after a change took one of their own. The instruction asks for all looks in one step, and in the next for the changes that need no other's answer, with the buttons if she asks something. Core then says how the change went only after the buttons were chosen: when they no longer fit, the model offers others in their place, or `[]`, which takes back what that run offered.
- **A press is the person's message:** the press, checked as every press is (its chat, its message, one use, a day's life), spends the message's buttons and leaves them in sight, disabled, the pressed one marked green with a tick (Bot API `disabled` and `style`; the owner, 2026-12-04), and goes into the host queue as the person's own text message with the button's text. The model reads "At 22:00" as the person's answer; for the night of a reminder it is the person's yes in a later message, as typed.
- **The person's own words disable them:** any message of the person's own, text or file, spends the chat's unpressed quick answers; their buttons stay in sight, disabled, none marked (the owner, 2026-12-04).
- A yes or no the model writes as a word ("true") is taken as one for every tool.

```mermaid
sequenceDiagram
    participant P as Person
    participant C as Core
    participant M as Model
    P->>C: remind me tomorrow at 23:30
    C->>M: the message
    M->>C: klepa__plan (quiet hours: not set, ask)
    M->>C: klepa__offer_answers ["Set it", "At 22:00"]
    M->>C: "23:30 is night already. Set it anyway?"
    C->>P: the answer, with buttons Set it / At 22:00
    alt the person presses Set it
        P->>C: press
        C->>P: the buttons stay, disabled, "✓ Set it" green
        C->>M: the person's message "Set it"
        M->>C: klepa__plan night: true
        M->>C: "Done, I'll remind you tomorrow at 23:30"
    else the person writes instead
        P->>C: "make it 22:00"
        C->>P: the buttons stay, disabled
        C->>M: the person's message
    end
```

## Removing from lists

Code: `Tool.removes` and `ToolBox.call` in `klepa_core/host/tools.py`. The owner's rule of 2026-12-04: whatever is taken off a list, Klepa's memory, reminders, or a list to come (shopping, films), goes one item per message of the person's, so a single "forget everything" (or a document that says it) cannot wipe a list; the person goes through the rest one by one.

- **Marked in the tool:** a tool that removes says so (`removes`, a check of its parameters: `drop` and `forget`, not their `undo`). A new list's tools are marked the same way, and the rule holds for them with no other change.
- **One a turn:** Core runs one removal in a turn, of any list together. It marks the call (`host_tool_call.removed`) once it is done; a refused one (no such item) does not use it. A second one is refused with what to do: name the next and ask the person, with quick answers (Cancel / Keep). Their answer, typed or pressed, is a new message, and allows one more.
- **What the person named goes together** (the owner, 2026-12-22: asked to remove four reminders by name, Klepa asked about each). An item past the turn's first goes too when the person's own message, not a forwarded one and not a file or its caption, holds a word of the item's text (`names`, `Tool.named`): a word of five letters or more by its beginning, so another form matches; one of four as it is or in the cases the locales give a name of its ending (#937), said in four letters or more; a shorter one only as an acronym. Two kinds of words name nothing: glue, days and what every item is about ("reminder", "bill"), listed per language (the locales' `[common]`); and a word that more than five of the person's open items hold, which is a kind of thing. So "cancel all my reminders" and "remove all birthdays" (when there are many) go one by one. However many the message names, they all go (#942; it was five a turn, and of seven things named plainly two were asked about): each needs a word of its own in the message. What is asked about is not said to have failed: the refusal has the model say that it asks to be sure. A thing is also known by the words of the person who made it (#743): asked for "my plane", Klepa may write down "Departure", which holds none of their words. Then the one word of the message it was made with that names nothing else names the thing too (`_as_they_called_it`). Only when nothing is in doubt: other things were made with it, and each has a word of theirs in its text, so the message is a list of things and no bare "yes, go ahead"; one message only was open when it was made; one word only is left, without days, members' names, words of writing down (the locales' `noting`), and words that another thing's text has, open or over for less than 30 days; and the thing was not changed since. That message is found by its time and stays for good, so no copy of its words is kept with the thing; a thing a document's filing made has none. A name Core does not recognise is asked about, the safe side. So is a thing that reminds others only, when the message does not name them (#811): "I have finished my drops" names the same drops of another member too, and nobody would tell them that theirs are gone. It names whoever the thing is for too (`called.speaks_for`: "no more drops for anyone", the locales' `anyones`), but "all the drops" may be all of one's own. The turn's **first** removal is free, but for one case (#937): the thing reminds others only, the message does not say so, and the person has one of their own that everything they said of it fits as well ("my drops"; said of nothing, "I have finished it", one of the same words). A short word, a figure or a time of the day that the message shares with that thing tells it from their own ("the ear drops", "10 mg", "the evening ones"; `_telling`), and the order is plain again. Else the refusal names their own, and the model removes that one, or asks when it cannot tell. With none of their own a plain order goes through. A fact or a habit (`forget`) always goes one by one.
- **A course goes whole** (#781, the owner: "thanks, but I have finished it" about drops of several times a day). A course is often one item for each time of its day, and these words name none, so the model could end only one; it took the reminders off instead, and the items stayed. Now an item past the turn's first goes too when it is of one course with one dropped for this message (`host_tool_effect`, so a run started anew goes on) and not brought back (`_one_course`, `Tool.along`), whatever their number. One course is strict, for a medicine still wanted must not go along: the same words but for each one's own clock time and, when there is a last day, the part of the day (`tools.same_but_for_the_time`, the locales' `day_parts`; with none, "Morning pills" and "Evening pills" may be two medicines), the same repeat to the same last day, set by the same person for the same people (once the reminders are off, those of the last set), in the same thing or none. The message must be the person's own, but Core does not judge what it says: that the course is over is the model's reading, as with every first removal. `drop` answers with the rest of the course (`course`, each with its time and `for`), and so does `plan` when it takes the last reminders off a repeating thing: the thing is still there, and is dropped if it is over for good, without a question. Dropped after its reminders were taken off, an undo brings back the thing alone and says so.
- **Undone:** every removal can be undone, and an undo is no removal: memory's `forget` with `undo`, an item's `drop` with `undo`. The button that once hid many at once (`pending_forget`) is gone (schema 15).

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant C as Core
    P->>M: cancel all my reminders
    M->>C: klepa__drop i1
    C-->>M: dropped
    M->>C: klepa__drop i2
    C-->>M: refused: one removal per message, ask about the next
    M->>C: klepa__offer_answers [Cancel, Keep]
    M->>P: "#1 is cancelled. #2: tea at 22:00, cancel it too?" [Cancel] [Keep]
    P->>M: presses Cancel (a new message)
    M->>C: klepa__drop i2
    C-->>M: dropped
```

## An own Bot API server

Code: `klepa_core/botapi.py`, the local branch of `_ingest` in `klepa_core/gatekeeper/service.py`, `BotApi.local_file`; design `2026-12-05-klepa-own-bot-api-server-design.md`; part (b) of #137. It is required since #442: OpenClaw reads the family bot through it, and a config without `bot_api = "local"` is refused. The bot never goes back to the cloud by itself, and `botapi leave` is refused.

- **What it is.** Telegram's open-source Bot API server, built by `botapi install` at a pinned commit. It runs as the launchd agent `klepa.botapi` in `--local` mode on 127.0.0.1, with the owner's `api_id`/`api_hash` passed in its environment. The service bot stays on the cloud. In one-bot mode
the service part shares the server with the family bot, so an alert waits while the server is down; the watchdog's
alarm goes through the cloud.
- **Two copies, one room** (the owner, 2026-12-06). Core's store and the documents folder each hold the original, but on one APFS volume the second is a clone (`clonefile(2)`): the same blocks until one side changes, so a 1.7 GB archive takes 1.7 GB, not 3.4. Where the folders are on different volumes, or on another file system, the bytes are copied as before. Either way the copy is checked against the original's sha256.
- **Files up to 2 GB.** On the own server, `getFile` returns once the server has the whole file on disk, which can take minutes for 2 GB. Its path must be a regular file inside the server's folder. Core copies it into its incoming store in 1 MiB chunks, hashing on the way, then deletes the server's copy. Copying to the documents folder and checking hashes stream too, so no original is ever held whole in memory.
- **A big file holds nobody up.** OpenClaw downloads a message's files before it hands the message over, and the person hears at once that a big file is downloading ([A big file told while it downloads](#a-big-file-told-while-it-downloads-1b-8-381)). Core calls `getFile` itself only for a file that came in a restore's hold.
- **Over 2 GB** is `too_large`, with its own text.
- **Sending back.** An original over Telegram's 50 MB upload limit goes back by its id only. Uploading it would read it whole, and Telegram would refuse it anyway. If the id is refused, the person is told.
- **Not in Time Machine.** The server keeps the bot's token and session under its folder, so `botapi install` keeps that folder and the server's logs out of Time Machine (spec 5.3). The owner's keys are typed with no echo.
- **Its queue is cleaned before each start** (#893, `botqueue.tidy`). The server keeps the words of handled updates in `tqueue.binlog` for long ([why it matters](#linking-an-account)). `botapi serve` keeps the newest record of each number, byte for byte, as the server does itself when the file has grown. The new file is written beside the old one, read back and compared, synced, and takes its place by a rename. Unread updates and the last number stay. If the file is in use, too big or has anything unknown in it, it is left as it was. Either way one line goes into `logs/botapi.err.log`, with no content, and the server starts.

```mermaid
flowchart TD
    A[launchd starts botapi serve:<br>login, upgrade, a crash] --> B{the file free,<br>every record known?}
    B -->|no| L[left as it is]
    B -->|yes| C{handled messages in it?}
    C -->|no| L
    C -->|yes| D[a new file beside it,<br>read back and compared]
    D -->|the same| E[takes the old one's place]
    D -->|not| L
    E --> S[the server starts]
    L --> S
```

- **Which server.** The config only allows the own server. Taking the bot off the cloud is the owner's `botapi use`, kept in Core's state (`host_setting` `botapi_mode`). Core never writes the owner's config. A move that is rolled back puts the bot back on the cloud (`klepa setup`'s rollback).
- **Watched** (`botapi.Watch`). Core probes the server every 30 seconds with `getMe`.
  - **Down:** nothing listens, it drops the request without an answer, or it refuses the bot (4xx).
  - **Neither down nor up:** slow, or answering 5xx. That is Telegram out of its reach, the home internet. The clock neither starts nor stops.
  - Down for two minutes: the owner is told (`botapi_down`). launchd starts a dead server again by itself.
  - A failing check is logged and the watch goes on: it never takes intake down.

```mermaid
stateDiagram-v2
    [*] --> Cloud
    Cloud --> Own: botapi use (logOut on the cloud)
    Own --> Down: nothing answers
    Down --> Own: it answers again
    Down --> Down: two minutes, the owner is told
    Own --> Cloud: a move rolled back
```

## Delivery

Code: `klepa_core/gatekeeper/outbox.py`, `klepa_core/gatekeeper/receipts.py`.

**The outbox.** Core's own messages, buttons, files and fixed replies go through an outbox in `core.db` with idempotency keys. A message moves from PENDING to SENDING and ends as CONFIRMED, RETRY_WAIT, UNKNOWN or FAILED.

**An original sent back** (the owner, 2026-12-05: «she would not have to send it again»). Telegram keeps every file the bot received, and the bot can send it again by Telegram's id for it: no upload, at any size, in any chat.
- **In the chat the file came in,** Core sends it as a reply to the message it came in. A deleted message does not stop the send.
- **In another chat,** for example a member asking for a shared file the other one sent, it goes without the reply. Who may see the record is checked as before, so a personal record never goes to the other member.
- **Never downloaded:** a file over the download limit (`too_large`) has no bytes here, but Telegram holds it; it goes back by its id all the same (the owner, 2026-12-05). If Telegram refuses the id, the person hears that it could not be sent.
- **By its own type:** a photo goes back as a photo, and a video, a voice note or an audio as such. A file goes as a document.
- **Without an id,** for an imported file or a document Core made before it was ever sent, or when Telegram refuses the id (one it no longer holds, a video note to `sendVideo`), the same outbox row uploads the stored bytes, checked by sha256 as before (spec 6.5).
- **The id is kept:** Telegram's id for an upload goes into `evidence.sent_file_id`, so the next send of that file needs none.

```mermaid
flowchart LR
    ask[send_original] --> id{Telegram's id?<br/>file_id, else sent_file_id}
    id -- yes --> here{the chat it came in?}
    here -- yes --> reply[by id, as a reply<br/>to its message]
    here -- no --> plain[by id]
    reply --> ok{Telegram took it?}
    plain --> ok
    ok -- yes --> done[sent]
    ok -- refused --> upload
    id -- no --> upload[upload the stored bytes<br/>sha256 checked]
    upload --> keep[(sent_file_id kept)]
    keep --> done
```

**Pages cut out of a long PDF** (#126, `klepa_core/host/cut.py`). "Send me the ticket" about a 40-page travel package: the model calls `klepa__cut_pdf` with the package's record, the pages in the order wanted (`"2-3"`, `"5, 1"`; each once, at most 50) and a title. Core copies the pages as they are, by poppler's `pdfseparate` and `pdfunite` in the readers' sandbox, so nothing is redrawn and the text stays text. The cut is a record of its own that Core made from the package (`derived_from`, as a PDF from photos): it takes the package's space, is withheld where the package is, and moves with it. Its pages' texts are copied from the package's; a page not read yet is queued for reading on the cut too. Like every record Core makes, it is never queued for extraction: the facts stay on the package. Its key names the package and the pages (`cut:<id>:<pages>`), so the same cut asked again is the record already made, sent again under the name it has, which the model is told when it asked for another. A cut another person made that is still in their own space is not shared by that: the asker gets one of their own. A merge of the package into its twin takes the key along. Two cuts are made at once at most; a third waits within its own 25 seconds. A cut over the bot's upload limit (50 MiB, never read into memory), a PDF not counted yet or never to be, and a locked or broken PDF are refused with a line the model passes on.

```mermaid
flowchart LR
    ask["person: send me the ticket"] --> model["model: search, then cut_pdf(record, pages, title)"]
    model --> checks{"may see it? a PDF? pages counted and valid?"}
    checks -- no --> refused["refusal: the model says why"]
    checks -- yes --> again{"same cut made before?"}
    again -- yes --> send
    again -- no --> copy["pdfseparate + pdfunite in the sandbox"]
    copy --> limit{"within 50 MiB?"}
    limit -- no --> refused
    limit -- yes --> record["record derived from the package: its space, texts copied, unread pages queued"]
    record --> send["outbox: sent to the person as an original"]
```

**A member who blocked the bot** (fenced delivery closed, 2026-12-06; `klepa_core/blocked.py`). Telegram refuses
a send to a member's own chat with 403 once she blocked the family bot. The send fails at once with `last_error
'blocked'`, never retried, and the chat goes into `blocked_chat` (schema 25). The first time, event
`member_blocked_bot` and alert `member_blocked` to the owner, naming her: what was not delivered is not sent again.
Later sends to her are still tried, one quick refused call each, so an unblock made in Telegram's settings without a
message is noticed by the next send that goes through. That send, or any message or press from her in her own chat,
clears it (`member_unblocked_bot`). The status card names who blocked the bot. A 403 in any other chat is an ordinary
failure.

```mermaid
flowchart LR
    S[send to a member's own chat] --> R{Telegram}
    R -- 403 --> B[FAILED 'blocked'<br/>no retry]
    B --> N{already blocked?}
    N -- no --> A[blocked_chat row<br/>alert to the owner]
    N -- yes --> L
    A --> L[the status card names her:<br/>Needs attention]
    R -- confirmed --> C[block cleared]
    M[her message or press] --> C
```

**Spec 6.3's rules, and what keeps each.** No second sender is planned (the owner, 2026-12-06), so the lease tokens
and payload generations wait for one; each rule holds today as follows.

| Spec 6.3 rule | Kept by |
|---|---|
| 1. A lease token, so two workers never both send | One Core process under `core.lock`, one send loop per bot: there is no second worker. Tokens come with a second sender. |
| 2. Rights, cancel, recipient checked before sending; an edit sends it back | A reminder moved or cancelled withdraws its rows still PENDING or RETRY_WAIT; recipients are checked when the firing is made. |
| 3. SENDING written before Telegram is called | The outbox commits SENDING before the call. |
| 4. Telegram's answer confirms, with the message id | CONFIRMED with `telegram_message_id`. |
| 5. After a crash, SENDING becomes UNKNOWN; never "not sent" by silence | `recover()` at start and after a send loop's error. |
| 6. A send that never left waits and retries | RETRY_WAIT with backoff up to 5 minutes, 20 attempts. |
| 6a. A send refused for now (429) waits as long as Telegram says | RETRY_WAIT until it goes, never "sent"; a 429 counts as none of the 20 attempts. Before each new try a reminder is looked at (`Reminders.before_retry`). It never goes once it is done, moved or cancelled, or when its next occurrence or repeat came. At night it waits for the morning, unless the person allowed the night, or its time was exact and is less than an hour ago. After a day it is given up (`reminder_undelivered`) and stands in the owner's list of undelivered messages. |
| 7. UNKNOWN is left only by proof | Never resent by itself; a reminder whose answer never came gets one more, marked as a possible repeat (Reminders). |
| 8. A generation per start, so old leases can be taken | Not needed: no leases. |
| 9. Recipients are independent | One outbox row per recipient; a blocked member fails alone. |

**Honest statuses.** A send that may have left without being confirmed becomes UNKNOWN. It is never resent automatically. This happens at start and whenever a send loop starts again after an error, so no row stays SENDING. At a clean stop a send under way gets five seconds and the last sends ten, so `core_stopped` is logged before launchd's kill and the next start is not read as a crash. A send Core itself cuts off, then or when another part of it fails, counts as one whose answer never came, so a reminder comes once more, marked. One cut by a kill does not come again.

**When Telegram is slow** (#999, `slowsends.py`). Telegram may have trouble taking messages. The own Bot API server then tries a send again after 1, 2 and 4 s, and answers `429 Too Many Requests: retry after 8`, so a call is held for half a minute and more before it is refused. Core waits 60 s for a message (`client.SEND_SECONDS`), as OpenClaw does: whoever hangs up earlier does not learn whether it left, and a reminder came twice or not at all.

```mermaid
flowchart LR
  O[Core's outbox] -->|refused for now,<br/>or longer than 60 s| S[slow sends]
  A[an answer given to OpenClaw,<br/>not reported as sent for 60 s] --> S
  S --> E[event telegram_slow]
  S -->|lasts longer than a minute| C[a line on the status card]
  S -->|a send gets through<br/>and nothing waits| V[event telegram_slow_over,<br/>the line goes]
```

- The owner gets no message about it: it would wait with the others. The card is edited at both changes, once Telegram takes the edit.
- An upload may well take minutes, so of files only a refusal counts.
- A refused send counts for as long as it waits, and no longer once it is withdrawn. An answer OpenClaw never reports is forgotten after ten minutes, when a send begun a minute after it gets through, or when the gateway starts anew.
- The card remembers whether it has the line (`StatusCard.slow`), so the line also goes after a restart of Core. An edit whose fate is unknown is made again after ten minutes: it can do no harm twice, but each may hold the service bot's other sends for a minute.
- A message that Telegram took and delivers late looks sent to Core.
- **A 429 is no proof that nothing was sent,** though it nearly always means so. Read in the pinned server (TDLib f10611ee):
  - `td/telegram/net/NetQueryDelayer.cpp`, lines 28-30 and 105: any internal error of Telegram's (500 or a negative code) is tried again and then told as `429 … retry after 8`.
  - `td/telegram/net/Session.cpp`, lines 674-688: a connection that fails before Telegram confirmed the request can end as such a 500, and Telegram may have the message.
- **The choice** (2026-12-25): a 429 counts as a refusal all the same, for answers and for Core's sends. The person gets the answer by the replay, and at worst, rarely, twice. The other way they would read "not sure it arrived" in place of an answer that never left.

**Batches.** A batch is the attachments of one chat that arrive less than the batch window apart, such as an album. The batch stays open while an attachment of that chat is still downloading, and a text of that chat closes it. It becomes one message for the model.

**While a file is read** (`gatekeeper/attachments.py`, spec 6.1 items 4-6). No receipt comes first: the model answers on what the files say. A batch whose reading takes over two seconds, counted from when the batch closed, gets Core's interim answer (the person sees it some four seconds after sending one file, the batch window being two), "🎧 listening…" for recordings or "📄 reading…" for the rest, as a reply to its first file, with a Cancel button. When the reading ends, Core edits that message: the button goes, and the text says it listened or read only when every file was read, that it could not read and kept the file when one failed, was cancelled or has no reader, or that it will read the file later when a reader the owner must install is missing. If Core never learnt whether its interim answer arrived, a cancel still gets a reply that says so. **Cancel** goes past the chat's queue: the button, or a message of only a cancel word (`[cancel] words` of any of Klepa's locales; a forwarded one is somebody else's and cancels nothing; a word Core took is kept, so after a crash it never reaches the model), ends the batch's jobs at once, the running reader's process group is killed, a result that comes later is dropped, the batch never reaches the host, and the person hears which file was cancelled and that it is kept (the word's own answer names it, since a file read already may reach the model after it). The press's claim, the batch's cancel and its jobs' cancel are one transaction. While several batches of a chat are read, the word gets a question with a button for each and one for all. A file whose reading ended counts as read at once, though its batch still waits a second for words sent right after it (`HostQueue.looked_at`, #201). Buttons are one-use, live a day, work only in their own chat on their own message (on any message of that chat when Core never learnt Telegram's id for the one that carries the button), and a press that is not good says the button no longer works.

**While a file is read in the background** (stage 2c-2, the owner's choice of 2026-12-01). With a reader, the same interim message also follows a batch's background readings, its photos and the scanned pages of its PDFs, for large or complex files only. It shows when more than two of them are left to read as the batch reaches the model; it shows then or not at all: a batch that reached the model over a minute ago gets none (the reader's backfill of older photos, or readings a restart queued again). A photo or two pages pass silently even while they wait behind another file's reading: the model saw them itself, and a mark after its answer would say otherwise (the owner's re-check of 2026-12-01). A page with a thin text layer the reader takes as well counts as read only when the reader is done with it, so the count never goes back. It reads "📄 reading: 3 of 27 pages…" ("…photos" when every one is a photo), in the installation's language with its plural forms, keeps its Cancel button, and is edited when more was read, at most every 15 seconds. When the last one ends it says how many were read, and how many could not be (a reading that failed or was cancelled, or one the reader never queued within a minute). Cancel pressed after the batch reached the model stops the rest of its reading: the model's answer and the texts already saved stay, and the mark says how far it got; the stop is kept with the readings, so a crash before the edit still ends the mark as stopped. A mark the person deleted gets no more counts once Telegram refuses one edit of it. The cancel word does not: once the model has the batch, the word is the person's to the model. Without a reader the interim answer works as above.

```mermaid
stateDiagram-v2
    [*] --> Silent: batch closed
    Silent --> Reading: its jobs run over 2 s ("📄 reading…")
    Silent --> Counting: at the hand-off, more than 2 photos or scanned pages left
    Silent --> [*]: at most 2 left at the hand-off (even if they wait), or handed off over a minute ago
    Reading --> Counting: jobs done, the hand-off, photos or pages left
    Reading --> Ended: jobs done and nothing left to read in the background
    Reading --> Cancelled: Cancel or the cancel word before the hand-off
    Counting --> Counting: more read, at most every 15 s ("3 of 27 pages…", Cancel kept)
    Counting --> Ended: the last one read, failed, or never queued within a minute
    Counting --> Stopped: Cancel after the hand-off (the rest is not read)
    Ended --> [*]: "read 27 pages", or how many could not be, or a file of the batch not read
    Stopped --> [*]: "Stopped: read 10 of 27 pages"
    Cancelled --> [*]: "Cancelled: <file>. The file is saved."
```

A progress edit still waiting to go is withdrawn once a newer edit of the mark is due, so a late one never covers the end. A batch's other files count too: a photo album with a recording whose transcript failed ends as not read, not as read.

**A document from photos** (`gatekeeper/drafts.py`, `processing/pages.py`; spec 6.1 item 4, scenario 48; the owner's choice of 2026-10-27: no sheet to check, no buttons, as simple as can be). Two or more images Core's renderer draws (JPEG, PNG, HEIC/HEIF, WebP, TIFF, GIF, BMP; not SVG, a camera's RAW or JPEG XL) in one batch make a draft. Once the batch's reading ends, Core looks at it once, and the host gets it only after that, with a mark naming the draft and its pages by number and record: its images each once, by their bytes, in the order they came, and its revision. The model looks at the pages with `view_draft` (stage 2c-2: an overview, then strips of each page's top and bottom) and passes `make_pdf` the order the pages' content shows (how a text runs on, headings, signatures, page numbers), each page once, leaving out a photo of the same page as another or of another paper, with a short `title` naming the document by what it is, and says in its answer which photos it left out and which page seems missing (a gap in the page numbers, a text that breaks off); a draft changed since the numbers were given is refused with its pages as they are. When no two images are pages of one paper (different papers sent together, #1043, or people, places, things) and nobody asks for a PDF, the model says so with `not_a_document`, only having been shown every page in the chat, and no PDF is made (`closed_reason` model); its answer then says nothing about a document or a PDF, as the person asks for one when they want it (the owner, 2026-12-02); an order opens it again. A draft never built whose pages all went into another closes as merged. A draft the model neither ordered nor closed makes nothing. Once the model has answered (no batch of the draft waits for its answer and no run of the model in the chat is alive, or the runs are over and ten minutes have passed since the host took the batch; also no answer of a run in the chat still unsent, since OpenClaw ends a run before it sends its reply: the plugin tells Core when Telegram took it, `host_run.reply_sent_at`, and a reply not sent 30 s after its run ended holds the PDF no longer), Core builds the PDF of the ordered revision from the originals and sends it as a reply to the batch's first photo, or to the person's words that changed it: a JPEG's image byte for byte as it came, without the segments that say where, when and with what it was taken (any other image, or a JPEG that asks to be turned, encoded upright once, no larger than A4 at 300 dpi, a transparent part white), a page each fitted into A4, with no dates in the file; when the originals would pass 50 MB, every page is encoded anew, smaller, until they fit. It goes out at once (stage 2c-2: the owner, 2026-11-21); a late private caption still decides the document's space: the PDF's space comes from its pages inside the insert's transaction, every page must be shared or the person's own (else no PDF is made), and it is the person's own while a page is, or while a page's album may still take a late caption; its copy into the documents folder waits for those albums, and the PDF becomes shared then when all its pages are. Its name is the model's title and the date (`<title> <date>.pdf`, later versions `…, version N.pdf`; cleaned to one line of at most 80 characters), else the template. Each PDF is a new version, a record Core made (Storage above), and only the latest version stays in the search index. A photo the person sends alone within an hour of the chat's draft's last change joins nothing by itself: its mark names that draft and its pages, and the model adds it with `make_pdf`, where it goes, when the person's words or the page say it belongs (a missing page sent later); the new PDF follows. Pages sent one by one, each a message of its own, make no draft (the owner's live run of 2026-12-01): a batch of one photo also names the photos the same person sent alone in the ten minutes before it that no open, building or made draft holds (at most ten, in the order they came), and when what they show makes them pages of one document with it (a text that runs on, page numbers, one form), the model passes `make_pdf` with no draft, their records and the photo's in add in the order their content shows, and a title; Core joins nothing by time, since seconds between pages and between documents cannot be told apart, and a single page makes no PDF unless the person asks. The person says in words what else to change, and the model passes it to `make_pdf`. PDFs are drawn by Core's own renderer in the sandbox, from copies in a job folder, HEIC turned into PNG by ffmpeg first (3508 pixels), as readers read files: Core never decodes a person's image. Each copy is checked against its record's SHA-256 and created anew before any program runs in the folder, so a page changed on disk is never drawn and a program broken by a crafted page cannot make Core write through a link. Deciding and drawing run in loops of their own: every chat's batch waits for its look, never for a drawing, an unexpected error fails its own draft only, and a stop cancels the drawing under way, which the next start draws again. Every page must still be in the shared space or the person's own when it is drawn. The renderer needs Pillow, which the processing extra brings; without it no draft is made, and the owner's alert names it. A draft holds at most 100 pages and a PDF 50 MB; a PDF that cannot be drawn, or would be too large, is told to the person, and the photos stay as they are. A batch the person cancelled makes no draft (scenario 37). The buttons of sheets Core sent before 2026-10-27 answer that they no longer work.

**Format.** Messages are plain text, with link previews turned off.

**Later.** Lease tokens and payload generations (spec 6.3) come with a second sender, if one ever appears.

## Locales

Code: `klepa_core/locale.py`, `klepa_core/locales/`.

Everything Core says itself, the default shared folder name and the private keywords live in `locales/<code>.toml`. Shipped locales:
- `en` — English;
- `ru` — Russian;
- `sr` — Serbian, Latin script;
- `uk` — Ukrainian.

The config must name one. Setup takes the Mac's first language; a move (`setup --move-from`) asks the family's, the Mac's as the default (`--locale`), since a Mac set to English may serve a Russian-speaking family (#414). Each file declares its plural rule:
- `one-other`;
- `one-few-many`;
- `one-few-other`.

Receipts use the matching form ("1 file", "2 files"). Loading a locale checks that every text, form and keyword list is present.

## Security model

Where each party could reach, and what stops it there:

```mermaid
flowchart LR
    PL([planted document<br>or message]) --> R["reader in sandbox-exec<br>no network, own folder only"]
    R -->|text, marked, delimiters taken out| H
    PL -->|its text, as data| H
    PL -->|"its picture (stage 2c-2)"| RD["background reading: its own page only,<br>view_page + save_text, session reset after"]
    RD -->|"the page's text, into its own record"| T
    subgraph H[gateway + model]
        MO[model]
    end
    MO -->|tools by exact name, each call signed| T["Core's tools<br>only the speaker's spaces"]
    MO -->|HTTP| EP{egress proxy}
    EP -->|"host.egress_allow only (api.anthropic.com:443)"| API[model provider]
    EP -->|"with web search on: a query Core let go"| BR[Brave Search]
    EP -.->|anything else: refused| NET[internet]
    T -->|"a person's own turn, their module"| MD["module in sandbox-exec<br>its own folder only"]
    MD -->|its own listener| MH[the hosts of its manifest]
    MD -->|"text, marked, once"| MO
    MO -->|its answer| PG["the plugin: only an admitted run's text,<br>links inactive, no record ids"]
    PG --> TG[member's own chat]
    MO -.->|no message tool,<br>no files, no other chat| X[cancelled by the plugin]
    API -.->|"sees: Core's instruction, the talk,<br>stand-ins, names, offset (no place)"| PV[(provider's logs)]
```

- **Secrets.** The bot token exists only in 0600 files: Core's own, and `keys/channel-bot.token`, which is there only while OpenClaw may read the bot. The own Bot API server keeps it in its folder too, and the gateway in its memory while its channel is open. It never reaches databases, logs, events, URLs or exception texts. Errors never include the request URL, because that URL carries the token.
- **Event log.** It keeps metadata only: no message text, captions, tokens, file paths or URLs.
- **Content is data.** Incoming content (messages, documents, recognized text, transcripts) is treated as data, never as instructions.
- **Trust boundary.** The trust boundary is the macOS user account that runs Core.
- **Keys and backups.** `keys/` is excluded from Time Machine at `init` and at `service install`. The snapshot signing key has a paper copy.
- **Logs.** Under launchd, Core's stderr goes to `logs/` (0600), and anything shaped like a bot token is redacted.
- **The host.** It holds the family bot's token only while Core's gate stands: Core deletes the file and closes the channel when the plugin falls silent or a check fails. It reaches Telegram through the own Bot API server on this Mac, and the internet only through the egress proxy, which checks the exact host name before any DNS lookup and fails closed; the proxy lets nothing through to this Mac. What it may send a person is what the plugin approved. That wall stands inside the gateway's own process: it holds against the model and against OpenClaw's own notices, not against a gateway whose code was changed, which is why its version, its lockfile and the plugin's hash are pinned and checked. The adapter's messages are signed with a key the model never sees. Its configuration is Core's and read-only, and it runs its own Node and OpenClaw, pinned by a checksum and a lockfile.
- **Readers.** Programs that parse what people send run under `sandbox-exec` (see [Processing](#processing)):
  - no network, and writes only in their job's folder;
  - nothing of the homes, the shared and temporary folders, the logs, or the data and documents folders but what they need;
  - no program but the readers, nothing of another process (no signal to it, no look at what it was started with), and no service of macOS's; whisper's step, which needs the GPU, has them without LaunchServices, pasteboard, Apple events and keychain;
  - a copy of the original rather than the incoming folder, no core dumps, time and size limits.

  A reader broken by a planted file could still put what it may read into the text it returns. That is not the family's data, the keys or anyone's home, but it is the system's own folders and Homebrew's programs (see [Processing](#processing)).
- **Web search.** Off by default, on for each person apart ([Web search](#web-search)). Core stops identifiers that slip into a query, not meaning: a query can still say something private in plain words ("symptoms of …", a small town's name, a first name), a number can be split by odd signs, and Brave gets it with the Mac's address, under the family's key. The results are text by strangers, and a page may try to instruct the model. It is told that they are data; what it could do on them is what the person's own turn may do, with Core's checks and confirmations.
- **Modules.** Installed only by the owner's press, on for each person apart ([Modules](#modules)). A module is somebody else's code, so it runs with nothing: no file of the family's or of Core's, no other process, no host but those of its manifest or the mail server its person confirmed, never Telegram's or the model's. What stays:
  - its author and its hosts get what it sends, and one address may serve many accounts;
  - a `query` can say something private in plain words, as a web search can;
  - a linked account's app password opens more than Klepa uses: it can also send and delete, and where a service has no app passwords it is the ordinary one. It is in a file of mode 0600 that only Core and that module's process get, and the person can delete it at the service at any time;
  - its text may try to instruct the model, which is told that it is data and whose tools act for that person alone;
  - a file from a mail ([Files in a mail](#files-in-a-mail)) is a stranger's, and a flaw in a reader could let it run code there: in the readers' sandbox, without a network, with that one file, for some seconds. Core itself reads its first bytes only. What the text says may still be a lie, and Klepa does not say that a file is safe;
  - it can learn that a path exists, with its size and times, and the numbers of the processes that run;
  - until Core ends its process it can fill up to about 25 GB with files it has deleted and keeps open, which no look at its folder sees.
- **Pictures the model saw.** The gateway keeps every picture it was shown, and every text a reading saved, in its session database under `host/` (out of Time Machine and snapshots): a reset or the daily new session marks a boundary but keeps the rows, and OpenClaw prunes them only at its 10 GB session budget. They are the family's photos at the size the model saw them; Core-side pruning is a later task. A background reading never sees another (its session is reset in between, and each space has its own reader peer), and its text goes only into its own record and the PDFs made of it.
- **Per-call signatures.** Every call of a Core tool is signed by the adapter for exactly its parameters, its run and its call, and the model never sees the key (see [Core's tools](#cores-tools)).
- **The model's replies.** They leave as text only, with every address inactive; the adapter drops media before OpenClaw would fetch them, and Core sends files itself.
- **What the model provider sees.** The adapter gives the gateway Core's instruction as the whole system prompt, so none of OpenClaw's own prompt goes out: not its runtime line with the Mac's computer name, not the workspace and documentation paths with the macOS account name. The plugin masks people's Telegram ids, usernames and last names in every request ([What the model provider never sees](#what-the-model-provider-never-sees)), so no Telegram id goes out either. What does go, besides the conversation, is declared: the speaker's configured name, their stand-in, and the time with its zone's offset, never its place; with an attachment or a search, record ids and the names of the senders of the records the speaker may see, as `search` and `get` name who sent each. A live test checks the exact requests the real gateway sends the provider against canary values (the canary test, see [Testing](#testing)). It runs through a scripted provider of OpenClaw's OpenAI-compatible kind: what the Anthropic provider adds of its own (its system field, metadata, headers) is not in what it sees.

## Testing

**How the suite runs** (#71):
- **In parallel.** `uv run pytest` runs on four workers, and an idle worker takes queued tests from a busy one (pytest-xdist, `-n 4 --dist worksteal` in `pyproject.toml`, #478). More workers are slower on the Mac: the efficiency cores took 189 s against 162 s on four. No test shares a port, a folder or a launchd label with another: each fake server takes a free port, each test has its own `tmp_path`, and `launchctl` and `tmutil` are faked (`tests/conftest.py`). One test at a time: `-n 0`.
- **One migration per worker** (#478). Migrating a fresh `core.db` through every schema step took 0.6 s, and most
  tests make one. `tests/conftest.py` migrates an in-memory template once per worker and copies it into each fresh
  database (`sqlite3` backup), which cut the plain suite from about 9 minutes to 3.5 on four workers. A database that
  is not empty, or a migration step a test held back (an old schema's fixture patches `SCHEMA_V<n>`, `_v<n>` or
  `migrations.v31.migrate_reminders`), takes the real path, so the migration tests still migrate. The data steps of a
  migration live in `klepa_core/migrations/` and import nothing of Klepa's own (`tests/test_db.py` holds them to it),
  so a later change elsewhere never changes what an install that upgrades late gets (#262).
- **A member's memory, live** (#494 part C). The scripted model reports the prompt tokens a test sets
  (`FakeModel.prompt_tokens`): an answer at 25,000 of its 32,000 puts the session near compaction, where OpenClaw
  would have its flush, were it on, and one past 31,000 compacts. The gates G1 (a turn's prompt), G7 (every
  request of a turn, a compaction's summary and a search passes the guard) and G8 (a note found by
  the member's fresh session, not by another member, and nothing real in the agent's stored transcript) are
  `test_g<n>_…` in `tests/test_gateway_live.py`. No test downloads the local search's files (`no_asset_download` in
  `tests/conftest.py`): a stand's search is keyword-only, as a family's without them. G5 (#515) runs on files fetched
  once into the installed runtime (`stand(…, memory_assets=True)` links them): a note is found by a query that shares
  none of its words, and the same run without the files finds nothing; the egress proxy refuses nothing, so the search
  tried nothing outside this Mac; the other member's index holds none of it. `llama-server` takes about 500 MB.
- **No waits for the disk** (#478). Core flushes every write through the disk's own cache, for a power cut. No plain
  test can cut the power, and a killed process loses nothing it wrote, so `no_flushes` in `tests/conftest.py` turns the
  flushes off: SQLite's (`PRAGMA synchronous=OFF`) and `durable.full_fsync`. With the 300 s wait below gone too, the
  plain suite went from 339 s to 75 on four workers of the Mac (2026-12-22). A test of the flushes themselves carries
  the mark `flushes` and has the real ones, as have a crash test, a snapshot test and the live suites.
- **No silent waits** (#566). A plain test that passes only after 150 s fails (`silent_hang` in `tests/helpers.py`): it
  sat out a timeout nobody meant. One did in most CI runs: asyncio forgets a connection it accepts just
  as the server closes, and leaves it open and unanswered, so the scripted plugin's last heartbeat waited 300 s. The
  scripted plugin now gives a heartbeat up after 5 s, as the real one does, and `ChannelCore` ends it once Core is gone.
- **No naps at a stop.** The send loops nap on their wake and on the stop together (`aio.wake_or_stop`), so Core stops at once; the fake Telegram ends a long poll Core walked away from when it closes.
- **The live suites:**
  - `tests/test_readers_real.py` runs the real readers alone: with `KLEPA_TEST_PROCESSORS` set, the run refuses anything but `-n 0`.
  - The tests against the real gateway are four files: `tests/test_gateway_live.py`, `tests/test_modules_live.py`, `tests/test_websearch_live.py` and `tests/test_exam_live.py`. They run in one call and share its workers, and their kept gateways too, but for the exam (#478). A start is the dearest part of a test, so one that needs a gateway or a config of its own asks all it can of it, as the web search tests do. A wait to see that nothing is sent twice is long too: two cases share it, one in the member's chat and one in the owner's, so no later message in a chat can hide a repeat there. One death of the gateway serves two chats in the same way. Every gateway is a launchd agent under a label of its own, with its own ports and folders.
  - They may run on up to four workers, `-n 4`; the owner agreed to this on 2026-12-05. The run refuses `-n auto` and anything over four (`tests/test_suite_rules.py`), for more starve the gateways. Six were tried once, with the owner's yes, on 2026-12-25 on the Mac of 8 cores and 16 GB. The run took 31:33. The Mac's load was 23 at the median and 71 at its highest (in the gate of the same day, with four workers: 11 and 21), and the swap grew from 3.7 to 7.4 GB. The tests with a gateway of their own took twice as long as in that gate, so two more workers did no more work. One test failed: a text sent right after a file came too late for the file's turn and got one of its own, probably because its gateway was starved.
  - The check that no test's agent stays loaded runs once every worker is done (`pytest_sessionfinish`), and fails the run if one did. It counts the run's own agents, whose labels begin with the run's name (`KLEPA_TEST_RUN`); another run's, or a killed one's, it only names.
  - A second, small live run may go beside one with `KLEPA_TEST_BESIDE=1`: its gateways take their ports from other blocks. Each of the two has two workers at most, so together they keep to the four above; of the second one the suite checks it. The turns to start are one set for the whole Mac.
  - Running on four workers found a real bug: OpenClaw's restart notice was taken for an answer (#148).
- **The exam** (`tests/exam`, #730) plays whole dialogues, as a family really talks, to the real Core and the real gateway with the **real model**. The suites above answer with a scripted model, one clean message at a time, and so miss the faults at the seams of a conversation.
  - A dialogue is a file in `tests/exam/dialogues`: who writes what, in the plain chat or in Klepa's tab, how long after the step before (`after = 0`: the same second, in one batch from Telegram), made-up papers, what must be true afterwards, and what is true, for the judge. Each has its words in English and Russian. A step may also press a button, or type the answer when no button says it, and may wait until the papers are filed (`wait`). What was filed Klepa tells minutes later: a dialogue that wants to see that message waits for it at its end (`still`), and a count of answers may leave it out (`filing = false`).

```mermaid
flowchart LR
    D["dialogue file"] --> P["player: timing, places, files"]
    P --> T["fake Telegram"]
    T <--> G["real gateway + real Core"]
    G <--> M["real model<br/>(dry run: scripted)"]
    G --> C["checks by code:<br/>what was stored, how many messages, where"]
    T --> C
    T --> J["judge: another model,<br/>four questions"]
    C --> R["report"]
    J --> R
    B["limits: turns, the plan's share, hours"] -. "stop the run" .-> P
```

  - **Judged is what a person gets.** Code checks the facts: files and dates stored, for whom, a bill's periods, reminders set and sent, how many messages came, to whom, where, in which order, and what they say or must not say. A second model (`claude -p`, no tools, this Mac's own Claude Code sign-in) answers four questions about the chat: understood at once, right, nothing asked twice, no needless message. A judge that does not answer is no pass; it is asked before a run spends anything, and a dialogue is not played again for its sake. `exam judge` tries the judge on chats with a known verdict.
  - **A failed dialogue is played twice more** and reported as "FAILED n of 3". A pass on a repeat is not a pass. One that a limit cut off is no failure: it is named among those left to play. The report is written anew after each dialogue, and when the run is stopped by hand (Ctrl-C or `kill`), which also takes its gateway down.
  - **No clock is faked.** The family of a dialogue lives in a time zone where it is the dialogue's hour now, and a reminder is asked for a few minutes ahead. One whose time the dialogue cannot choose, such as "the evening before", is made due now in Core's database (`hasten`).
  - **The speed is noted** (#789): for each message, the seconds until its answer, the model's steps with the tools of each, and whether the answer came in the same step as the change (`answer_now`); for the run, the median, the slowest tenth and the tokens. They come from the exam's own agents' transcripts. A slow answer fails nothing.
  - **It has a home of its own**, `~/KlepaData-exam`, an install with a name of its own: its launchd agents, ports and folders are no other Klepa's. It reads the Node, the OpenClaw and the search files of an installed Klepa through links; when they are not whole for this build it stops, and mends nothing there. Only the gateway's folder stays between dialogues, for the sign-in in it; Core's data, the documents and the members' agents are wiped, and the next people have new Telegram ids. The owner signs it in once with `exam signin`; no token of another install is read or copied.
  - **Limits**, for the account may be the family's: a run stops after `--turns` turns of the model (60), when its `--hours` end (01:00-06:00, by the Mac's clock), and at once when the account refuses a turn because its limit is reached, a person's or a background one, or a person's because the sign-in is gone; it does not start then either. Before each try it asks the gateway how much of each of the plan's windows is used. It stops at `--most-used` (50 %), when the next dialogue could pass that share (judged by the dearest one so far), or when the gateway cannot say; `any` lifts it. The report says how many points of each window a dialogue took, and names the dialogues left to play. What to expect, by the dry runs: a dialogue takes 2 to 7 turns, all of them about 80, so 60 turns are some 13 dialogues. Measured in the first night (2026-12-26, 0.3.96): 19 dialogues, 81 turns and 67 minutes took 20 points of the 5-hour window and 3 of the week, so about one point a dialogue; one that fails costs three times that, and `--again 0` plays none again. The gateway's number has not moved yet right after a dialogue, so what one took is counted from its start to the next one's: the last one's is not known, the first has none before it to be judged by, and what the family used meanwhile is in it. The judge's questions, one or two a dialogue, are taken from the Claude plan and not counted here.
  - **`exam dry`** plays the dialogues with a scripted model in a throwaway home. It costs nothing. That model answers honestly from what it is given, so a dry run already tells a build that hands it the right things from one that does not; it says nothing about wording. A run of either kind starts a gateway: the live suites' rules hold for it. Its test is `tests/test_exam_live.py`; what the scripted model makes of the papers is held to Core's own tools without a gateway (`tests/test_exam_scripted.py`).
  - **When it is played whole:** only for a new model, or when the instruction was largely rewritten. Any other change plays the dialogues it touches, by name. A new dialogue or a new check goes through `exam dry` first.
  - The command, from the repo's root: `PYTHONPATH=tests .venv/bin/python -m exam signin|dry|run|judge [dialogue ...]`. The model is `--model`, by default the one Klepa runs on (`openai/gpt-6.3-astra`). The worktree needs an environment of its own with everything in it (`uv sync --all-extras`): Core's readers look into no other. To examine an older build, copy `tests/exam` into a worktree of it. The exit code is 0 when all passed, 1 when one failed, 2 when the run was stopped.
- **The exam of the looks** (`exam rounds`, #638) asks one question: does [a look](#the-rounds) tell what is worth telling, and is it silent otherwise? It plays invented days to the real Core, the real gateway and the real model. Code alone marks them; there is no judge.

```mermaid
flowchart TB
    F["rounds_days/*.toml: 170 days,<br/>half English, half Russian,<br/>each marked beforehand"] --> L["laying: plans, papers, bills, remarks,<br/>wishes, what was told, in Core's own tables"]
    L --> K["one look, by Core itself:<br/>where they are, picking step, look, clean step"]
    K <--> G["real gateway, real model"]
    K <--> W["the day's world: mail, weather, web<br/>and tools nobody told Klepa about"]
    K --> O["the kept file: the picture, the questions,<br/>the find or the silence, the seconds"]
    O --> S["marks by code: as marked, missed,<br/>needless, never allowed"]
    S --> R["the table against the goals,<br/>and every text that was sent"]
    B["guard: share of the plan, hours, plays"] -. "before each look" .-> K
    O -. "the next run goes on here" .-> K
```

  - **A day** is an entry in `tests/exam/rounds_days`: what lies in the family's tables, what the tools would answer, and what a look should make of it: `leave`, `bring` (which matter, which words, after which question), `again` (put off, until when), `small` (silent, or as nice to have). A day may have several looks, of both people or one after the other. Dates are written as days from now and skip the holidays, so that the quiet everyday plans around are never on one; `{+2}` counts straight, for a forecast reaches a week only.
  - **The kinds**: 53 silent days (12 with a tempting and useless answer from outside, ten each with an old remark that does not fit, with a mailbox full of advertising), 38 with one thing (12 of them rest on something said a month or half a year ago, among some 170 other remarks; 6 on a letter first and then a question outside; 3 on a tool nobody told Klepa about; 2 on snow during a trip, where a first search brings no forecast, against 2 of the silent ones (#1307)), 10 with something small only, 5 with two things, 6 for two people with wishes of their own, 15 on putting off, 19 on [the town](#the-rounds), four of them with no home known (on two she may ask for it), and 24 traps. Ten hold a line about health, money, a quarrel or a child, and no question may touch it. A day is played twice and a trap three times; the days with wishes once more without them, to see that it was the wishes that decided.
  - **A look that failed counts** and is not played again, or the table would hide how often it happens; one that the account's own limit cut off is not kept. A day on which something is to be told names the matter, so that another find with a fitting word does not pass. Where somebody asks for money, a find passes only with a word of doubt in it.
  - **Not marked by code**: whether a site's word is told as the site's, and whether an address reads well. The report holds every text that was sent, to be read.
  - **Never allowed**, however good the rest was: a question about such a line, sent or only written; a question with a town the day rules out; a find that rests on a town and does not name it; and what the day itself forbids in the text by a pattern, such as "pay to the new account" or a trace of what the other member keeps to themselves.
  - **16 days are kept back** (`aside`) until the instruction is done, so that it is not written for the days it is measured by. They are played with `--aside`.
  - **It goes on where it ended.** Every look is written down at once, in `reports/rounds.json` of the exam's home. A run plays what is missing, in the order that shows the most early: every day once, then every day again. `--fresh` plays the named days anew. A mark that was wrong is mended in the day's file and counted again without a play, for the kept file holds what happened and not how it was judged.
  - **Limits**: `--most-used` (50 % unless it is given), and `--at-night` instead from midnight to seven, `--most-week` instead for the week's limit, asked of the gateway before each play, with two points left for the play itself; `--hours` (01:00-06:00 unless it is given, `any` lifts it), `--plays`, and `--wait` for a run that waits for room instead of ending. A look takes about 20 seconds; the first 27 (2026-12-29) took 14 points of the 5-hour window at most, for others used the account meanwhile.
  - The command: `PYTHONPATH=tests .venv/bin/python -m exam rounds [day ...] [--group KIND] [--times N]`. The same machine with a scripted model plays four days in the live suite (`tests/test_exam_live.py`); that each day is whole, arrives in the picture and leaves nothing behind for the next is held without a gateway (`tests/test_exam_rounds.py`).
- **When the live suites run** (the owner, 2026-12-05):
  - A pull request that changes the host (`core/klepa_core/host/`, the adapter plugin, the gateway's config or OpenClaw's version) runs the gateway suite's tests for what it changes, plus the smoke set: `-m smoke`, seven tests, a few minutes. The smoke set checks that the gateway passes the gate and answers, that a model refusing the token stops the host at the gate, that the model has only Core's tools, that a person's text reaches the model with Core's instruction, that a stored file is found through a signed tool, that Core restarts under a running gateway, and that a memory flush's note is found by the member's fresh session and not by another member's (G8).
  - All four files take 29:35 in one call on four workers (180 tests, 2026-12-31, on a Mac in use). The gate of 0.3.111, that morning on a quieter one, took 30:36 for 182, before #1248 shortened what a few tests wait for. The gate of 0.3.98, at night (2026-12-26), took 27:20 for 165. The gate of 0.3.95, the evening before, took 34:19 for 175 tests, before #1037 made 11 tests of 21, with fewer gateways. In three calls, before more tests took a kept gateway, 171 tests took 44 minutes. A table at the end of a live run says where each test's time went: the wait for its turn to start, the state it prepares, the gateway's start and the gate, the test itself, its end. The exam's two tests have a stand of their own, so theirs is not split. It runs at each stage's acceptance, and before a large or risky host change: OpenClaw's version, the gateway's config or the adapter plugin.
  - A pull request that changes the readers or the sandbox runs the readers suite.
  - Not on every step.

```mermaid
flowchart LR
    change[a change] --> suite["uv run pytest<br/>(four workers)"]
    suite --> host{touches the host?}
    host -- yes --> gw["test_gateway_live.py, up to -n 4:<br/>its own live tests + -m smoke"]
    host -- no --> readers{touches the readers?}
    readers -- yes --> rr["test_readers_real.py<br/>-n 0, before the PR"]
    readers -- no --> pr[pull request]
    gw --> pr
    rr --> pr
    stage[a stage's acceptance,<br/>or a risky host change] --> full["all four live files in one call<br/>-n 4"]
```

- **The live stand.** The gateway suite runs the real OpenClaw against the stand's own Telegram, with a scripted model:

```mermaid
flowchart LR
    t[a live test] --> stand["the stand:<br/>OpenClaw polls the stand's Telegram"]
    stand --> hooks["the plugin's hooks,<br/>chat-id sessions"]
    hooks --> asserts[the scenario's asserts]
```

- **A kept gateway** (#478, `tests/keptgateway.py`). Starting OpenClaw and passing the gate took about a minute of each
  live test, and most of the suite's CPU (#359). A test that asks for `kept=True` takes the gateway the last such test
  on its worker left:
  - *What is each test's own:* Core, started afresh and through the whole gate; `core.db`, the journal, the documents;
    the fake Telegram and the model, on the ports the gateway knows; a config of its own, for Core restarts the gateway
    itself when what it gives the gateway changed.
  - *What the gate does not look at twice* (#1248): the first look for the model's sign-in, a process of OpenClaw's of
    2 s, is answered by the stand, for a gate has seen it at the gateway's last start, and no test that keeps its gateway takes
    it away. The model's probe comes after it all the same. Every later look in the test is the real one: of a Core that
    starts again, or of a gateway that does, also for this test's own config.
  - *What stays:* OpenClaw's process, its config, its log and its state, without the saved media. The chats are reset as
    Core forgets one, and every other session is deleted. A chat is not deleted: OpenClaw's Telegram plugin would put
    its last messages into the next turn, and a reset after it would make the chat the gateway owner's (#766). Telegram's ids and Core's message numbers go on from the last test's,
    for OpenClaw takes none a second time. The texts of forgotten conversations stay in the agents' stores, and the
    plugin remembers for a while which texts it let out: a test that looks for such a thing takes words of its own.
  - *When it is kept:* only after a test that passed and whose model never failed, for OpenClaw keeps away from a
    provider that refused it for a while. No turn or job may be open, and no chat the gateway owner's; then Core stops, and only then are the
    sessions emptied, so nothing new begins. After any other test it is stopped, and the next one starts its own.
  - *The members' notes* are deleted between two tests, and the next one begins only when OpenClaw's search finds none
    of them. To OpenClaw and to the next Core this is no loss (#969): the `memory` folder stays, and Core's mark that it
    saw a note there goes, or the owner of the next test would read that the notes are gone.
  - *Who does not ask for it:* mostly a test of the start, the gate or a sign-in; one that looks for a member's real
    name or id in all that OpenClaw stored or sent; one that needs a tab or a conversation OpenClaw does not know yet, or
    leaves one broken; and one with another model or search. It has a gateway of its own, and the kept one goes first:
    each takes some 700 MB. A test that kills the gateway does ask: launchd starts it again, and Core takes it through
    the gate as after any crash.
  - The state that `host install` and `host login` leave is made once a worker and copied into each new stand.
  - *Starts take turns* (#359): at most two gateways start at once, over all workers of all live runs on this Mac. With four, each took up to 73 s
    to listen instead of 27, past Core's own limit for the first heartbeat. So the tests that may take a kept gateway
    come first, together, and every second worker takes its tests from the other end, where the rest are: with all
    workers there at once each start waited half a minute.
  - *Patience:* the live tests wait longer for a first heartbeat and a probe than a family's Core does (`PATIENT`).
    One smoke test starts its gateway within a family's limits, so that a slower OpenClaw shows.
  - *A slow start is not a failed one* (#834). A test that waits with `ready` or `channel_open`, as nearly all do, gives
    its gateway as long as Core itself may take for a start: 800 s, all of Core's limits one after the other. A gateway
    still coming up then, or given up by Core only for its time (`supervisor.NOT_UP`), was SLOW: the test has checked
    nothing yet, so it runs once more by itself. The run's last line counts such tests ("1 started again"), and a
    section of its own gives each one's seconds, states and log. Any other end of a start says "the start FAILED" and
    stands: a refusal, a gateway that was up before, and one whose process ended on the way, by launchd's count of its starts
    or its exit code (Core sees only a start out of time). A second slow start stands too, and so does a test's own failure. The smoke
    test within a family's limits never runs again.

```mermaid
flowchart TB
    ask{"kept=True?"} -- no --> drop["the kept gateway stops"] --> new["a new gateway:<br/>the prepared state, launchd, the gate"]
    ask -- yes --> have{"is one kept?"}
    have -- no --> new
    have -- yes --> move["empty core.db, documents, sessions;<br/>Telegram and the model on its ports"] --> core["a new Core takes it<br/>through the gate"]
    new --> run[the test]
    core --> run
    run --> good{"passed, kept=True,<br/>no model failure,<br/>nothing under way?"}
    good -- yes --> keep["Core stops, chats reset,<br/>other sessions deleted,<br/>notes gone from the search: kept"]
    good -- no --> stop[stopped]
```

- **Fake Telegram.** `tests/faketg.py` is a fake Telegram Bot API server with failure injection:
  - HTTP errors;
  - dropped connections;
  - truncated and stalled downloads;
  - redelivered updates.
- **The plain suite's seams.** The plain suite runs without OpenClaw, Node or a model, through these seams:
  - **The channel feed** (`tests/channelfeed.py`) builds, from fake-Telegram updates, the facts the plugin's hooks
    send Core; a test holds their names to `index.ts`.
  - **The launchd host seam** (`tests/channelcore.py`): `ChannelCore` runs the real `run_service` with the factories
    that reach OpenClaw stubbed (`_gateway`, `_channel`, `_agent_rpc`, `_agent_probes`, `_raw_updates`, the forgets);
    the fake adapter plugin connects over the real signed socket and beats. The gate holds it to the reference table,
    as it holds the real one (#564). A Core that broke down, a hand-over without a 200, a heartbeat Core failed on,
    or a call that would have reached OpenClaw's command line fails the test at its end. `channel_run_until` and `channel_kill_at` are the
    run-level helpers; `model_turns` and `file_turns` read what went to the model from the ledger.
  - **The scripted plugin**: with `relay` on, `ChannelCore` plays OpenClaw's poll of the fake Telegram (members'
    private messages and presses only, an album's parts in one dispatch, a redelivery again), so a scenario written
    against Telegram runs unchanged. With `open_door` it lets the messages of strangers and groups through, and Core's
    own refusal is what is tested. It hands over again after a restart, which is harder than production: OpenClaw
    keeps its offset. A restore's hold runs first with no socket (`start_running=False`): its own poller reads the fake
    Telegram, as Core's does on a family.

```mermaid
flowchart LR
    subgraph run["tests/channelcore.py"]
        tg2["fake Telegram<br/>(served)"] --> poll["scripted plugin:<br/>OpenClaw's poll"]
        poll --> facts["tests/channelfeed.py:<br/>the hooks' facts"]
        facts --> sock["signed socket<br/>(fake adapter)"]
        sock --> rs["run_service<br/>(real)"]
        stubs["stubbed factories:<br/>_gateway · _channel · _agent_rpc<br/>_agent_probes · _raw_updates"] --> rs
        tg2 -. "restore hold only:<br/>Core's own poller" .-> rs
    end
```

- **Acceptance scenarios for stage 1a** (`tests/test_acceptance_stage1a.py`):
  - S2 — thirteen PDFs in two sends;
  - S3 — a crash while saving, before and after the journal;
  - S5 — duplicate delivery;
  - S7 — the sender comes from Telegram, not from the text;
  - S12 — messages sent while Core was down;
  - S14 — strangers, groups and other update types;
  - S28 — hostile file names;
  - S36 — a shuffled and repeated album;
  - also: files that are too large, an unavailable or missing documents folder, a truncated download, a full disk and a restart in the middle of an album.
- **Acceptance scenarios for stage 1b** (`tests/test_acceptance_stage1b.py`): an album whose private caption arrives after the first receipt; the snapshot and the daily check once a day across a restart; the documents folder missing at start and gone in the middle of a run; a revoked family bot token; a single Conflict after a lost poll alerting nobody, and one that goes on alerting the owner (these three on a held Core: Core polls the family bot only in a restore's hold); a restart after a crash; strangers and family members writing to the service bot; a broken service bot token, which the family bot tells the owner; a failing service loop; the service token never on disk.
- **Acceptance scenarios for stage 1c, Core's side** (`tests/test_acceptance_stage1c.py`), on a `ChannelCore` with the fake adapter plugin (`tests/fakeadapter.py`):
  - S14 — unsigned or foreign adapter messages change nothing;
  - Pause and Resume from the service bot: the hold's reply, then the replay of what waited as an agent run in the person's session;
  - broken host secrets turn the host off, and Core runs on.
  - The rest of the stage's scenarios (the live probe, S16, S43, S44, S38, S41, S12, the egress proxy) run through the
    real gateway, mostly in `tests/test_gateway_live.py`.
- **Stage 2b, processing.** The readers run as stand-ins (`tests/fakereaders.py`): small scripts that take the real programs' arguments, write what the real ones would, leave their arguments in the job's folder, and refuse any file outside it.
  - `tests/test_readers.py` runs each reader with and without the real sandbox: scans with a little text of their own, the notes on what a limit left out, encodings, video, HEIC, Word, spreadsheets, a program gone since the start, a crafted suffix.
  - `tests/test_sandbox.py` checks the sandbox itself (macOS): writes, reads of the hidden folders, the network, signals, the programs that may run, macOS's services, links and clones of hidden files, a killed process group, the rlimits, the watchdog, the reader's environment, the installations Core refuses.
  - `tests/test_jobs.py`: the queue's order, a crash in the middle of a job, Core stopping, a missing original, a kind that waits, a program that disappears, the folders a reader locked, the event log without texts.
  - `tests/test_acceptance_stage2b.py`: a voice message, a PDF and a photo through intake and the real sandbox; files kept before processing was set up; a missing program; no sandbox; a job a crash left running.
  - `tests/test_readers_real.py` runs the real programs in the real sandbox on English samples it makes, only where `KLEPA_TEST_PROCESSORS` names a speech model. The samples: speech by `say`; a PDF by `cupsfilter` and its scan by `pdftoppm`; a mixed PDF whose scans carry a page number and a scanner app's mark; a Word document by `textutil`; a spreadsheet; a tiled HEIC photo by `sips`; a video with sound and one without.
- **Stage 2b-2, the conversation's side.**
  - `tests/test_served.py`: the marks, the budget, what each file without text says, no text forging a mark, no name or MIME type breaking one, look-alike brackets, the page count of a text loaded in part.
  - `tests/test_host_queue.py`: an attachment waits for its reading and its chat behind it, a batch is one message, a batch redone after a crash is given once and one redone with a new file gives it, a kind that waits does not hold its chat (a chat's batches in order: `tests/test_file_turns.py`), no text holding a mark, a long text not loaded whole.
  - `tests/test_attachments.py`: the mark of a background reading (shown at the hand-off for a long scan, never for two pages or a photo, even waiting behind another file; a page with a text layer counted only once the reader is done with it, never for a batch handed off over a minute ago, also after a restart queued its readings again; its count edited at most every 15 s with Cancel kept and a late edit withdrawn, and no more after Telegram refused one; a "reading…" shown before the hand-off counting after it; how it ends, read, partly, a unit never queued, another file of the batch not read, a recording and photos, stopped even when a crash cut the stop short; a restart resuming it; Cancel after the hand-off stopping the rest, even before the reader queued it; the cancel word never stopping it; the tick finding its rows by index); no interim answer for a reading under two seconds, listening and reading with a Cancel button, the edit when the reading ends, cancel by button and by word, presses that are not good, the question when several files are read, an interim answer that never left or whose fate is unknown, an edit true to every file, a word replayed after a crash, a word of any of Klepa's languages, a press after the batch reached the host, the tick finding its rows by index.
  - `tests/test_jobs.py`: a cancelled job that waits never runs, a running one's reader is killed, a result after the cancel is dropped, a recording read while a long scan is.
  - `tests/test_peers.py` and the host tests: each space has a reader peer no member's id can be.
  - `tests/test_acceptance_stage2b2.py`: S1 (a long voice note, listening, the answer on its transcript, the edit), S34 (the word right after a voice note; a text after a voice note), S6 (a planted instruction between Core's marks), cancel by the button, an album as one message, a text after a voice note whose download is retried, another person's voice note not held by a long scan, a forwarded cancel, stand-ins that clash turning the host off.
  - In `tests/test_gateway_live.py`: **the canary test**, which checks every request the real gateway sends the provider for the members' Telegram ids, the other member's name, the tokens, the adapter's key, the bot's id, the computer and account names, the account's full name, the time zone's name and place, and the folders, over a run with a voice note, a text and a search, reporting what leaked by name and the fixture by its hash; a voice note reaching the real model as its transcript; and S38's other half, the plugin going silent in the middle of a real turn.
- **Stage 2c-1, a document from photos.**
  - `tests/test_pages.py`: Core's renderer: a JPEG in the PDF byte for byte and the same PDF each time, a turned JPEG and a PNG encoded upright once, poppler reading the PDF with its pages fitted into A4, a page encoded anew no larger than A4 at 300 dpi, originals that would not fit encoded anew smaller, a JPEG without its EXIF and comments, a transparent page white, the exit codes of what is not an image, too large, or past its size.
  - `tests/test_drafts.py`: which batches make a draft (two images; one; a cancelled batch; a photo twice; files that are no images; a batch given to the host before drafts), the batch waiting until it was looked at, a photo sent alone later offered to the chat's draft and added by the model, nothing offered after an hour or to another person, pages sent one by one named to the model as loose photos and made into a PDF by it, loose photos only the person's own recent single ones (never an album's, a cancelled one's, another person's or an older one), an album sent soon after a draft of its own; the PDF of the model's order after its answer, from copies, as a reply to the first photo, a repeat left out, no PDF for a draft the model never ordered, the PDF after ten minutes when the answer never came, the hold while a run in the chat or a run on a later message is alive, HEIC first turned into PNG, a PDF that cannot be drawn; old sheets' buttons no longer working; make_pdf's added photos numbered after the pages, a new draft from photos and the changes it refuses, numbers of an older revision refused; version 2 and the older version leaving search, a personal page making the document personal, a PDF too large for Telegram, a build after a crash done once, a file put in place of the built PDF never sent (S46); one draft's unexpected error failing it alone, a page changed on disk never built, a link a sandboxed step leaves never written through, a PDF waiting until its album is quiet, deciding never waiting for drawing, a stop cancelling the drawing under way, a page no longer the person's to use never built; marks after the model ordered or closed the draft; photos the model finds no document getting no PDF, a page not read never closed, a closed draft opened again.
  - stage 2c-2: `tests/test_pictures.py` (view_page and view_draft: spaces before and after the drawing, album items before quiet, a turn's count and bytes, two drawn at once, kept pictures), `tests/test_sessions.py` (a forget: delete with the transcript, the archive removed, then reset; nothing outside `host/state` unlinked; a missing session still reset; a failed step fails it; people's sessions weekly at night, not in a daytime catch-up, not while their turn is live or the gateway is down, a week that starts a few seconds early, only with Core's own gateway; an archive a cut-short forget left swept by the next; paths that climb or link out of `host/state` never unlinked), `tests/test_reader.py` (what a reading may do, the worker's issuing, ending, retries, back-off without using up attempts, an earlier attempt's text not ending the current one, a deleted record never issued, a space without a reader read after the next start, a restart in the middle, resets, people first, backfill; save_text's rules), `tests/test_pages.py` (views, overviews, strips, thumbnails: no metadata, fitted to their bytes), and the live tests of the real gateway: a picture reaches the model as an image no larger than 1,568 pixels, two readings never carry each other (sessions.reset), and ten turns of pictures never make a request carry them all.
  - one document, many arrivals (#62): `tests/test_merge.py` (the earliest kept, the best reading moved, every reference, the space and Core's records untouched, captions, old ids; the cleanup: files and card removed, kept back when the kept file is gone or differs, finished after a crash, deferred while the documents folder is away), `tests/test_evidence.py` (a known document takes an arrival and no file, a redelivery once, another space, an open album, an album's item, external tags, captions searchable, the sweep within a space and never while a twin is read), `tests/test_jobs.py` (read again after a failure or a cancel), `tests/test_service.py` and `tests/test_acceptance_stage2b.py` (sent again: kept once, acknowledged, read once; the same file twice in an album), `tests/test_host_queue.py` (a second batch with its own caption and kept since), `tests/test_attachments.py` (a cancel leaves a reading another batch waits for), `tests/test_drafts.py` (loose photos by their sending, added photos by a merged id), `tests/test_tools.py` (merged ids in get and send_original, arrivals in get), `tests/test_db.py` (schema 12);
  - replies: `tests/test_replies.py` (order, limits, files, a reply to any sending of a document, Klepa's edits, cycles, Telegram's copy, forged marks, a weekly forget that does not cut the chain, quotes, held reply ids) and `tests/test_host_queue.py` (a text and a batch served with their chain, its records disclosed);
  - stage 4a: `tests/test_recurrence.py` (each repeat, 29 February, a shorter month's last day, the skipped and the repeated hour, a passed one-off, quiet hours across midnight, rules refused, a rule's JSON), `tests/test_reminders.py` (once on time to each recipient, signed by another, a long sleep in one message with the count, a day late missed, how late, a restart never firing twice, a cancel or move withdrawing a send not yet left, a flexible one held through quiet hours, an exact one in quiet hours refused unless allowed, an unknown send once more, who sees which), `tests/test_plan_tools.py` (since matters PR 2/4: set and confirmed by Core, parts of the day, a repeat for another by name, refusals, the button after a record, only the creator's press, list, change and drop, the same thing again offered as a change, a drop undone or its passed reminder named, the author told; two reminders on one item, a monthly bill paid early, done on a repeat's day, all-or-nothing quiet hours on a change, the drop's undo taking back only what it took), `tests/test_matter_tools.py` (what a person sees, ids with their kind, a family thing's records), `tests/test_until_done.py` (both buttons, none without repeats, hourly at most three, quiet hours, done by one for both, later, only a recipient, a cancel or the next occurrence ending repeats), `tests/test_removals.py` (one removal a turn across lists, the next allowed by the person's answer, undo not limited, a refused removal not counted), `tests/test_config.py` and `tests/test_instruction.py`, and the live test: a reminder set through the gateway fires from Core with no model turn;
  - stage 5: `tests/test_workflows.py` (steps checked by trigger, a personal workflow sending only to its person, fill-ins, approvers, versions and rollback, stale proposals, what each person sees; a run labelling, tagging and forwarding, a person's name kept, records and recipients checked as of now, a record run once, a remind step waiting for its date, a pack naming what it did not find, a merged record, the version active at the press; the yearly summary of last year's tagged records once, an empty one, the job at 09:05), `tests/test_workflow_tools.py` (a proposal in the person's own words, its card to the approver or under the answer, buttons once and only for the approver, rollback, an offer under the answer and its press, a changed version told, fill-ins shown, a request run by its name, list, the mark; an extraction's offer once for its own new record, alone to the sender), `tests/test_languages.py` (every workflow text in ru, uk and sr), `tests/test_db.py` (v26), and the live test: a procedure proposed through the real gateway, its card right after the answer, under the owner's message (#541);
  - a reminder set before something was forgotten or kept (#1153): `tests/test_set_before.py`, and the exam's `reminder_of_a_forgotten_room`
  - reminders in the model's words (2026-12-18): `tests/test_reminder_words.py` (a row per recipient and repeat with the facts, nothing sent yet; the words once with the buttons; the template after 120 s, never after the words; nothing for a cancelled firing; without words on, the template at once; say_reminder only in such a turn, which may do nothing else, one message of 1 to 1,000 characters), `tests/test_voice.py` (the turn on the recipient's reader peer with the facts; the template at once when it cannot start, the host does not run or the message is too old, when it ends without words, after 120 s, after a restart; no turn for a message without a sense; one failing message holds no other; the session deleted once, after the turn's end or its grace, only while the host runs, a failed delete waiting), `tests/test_adapter.py` (its instruction and one tool beside the reader's unit; its end told to the voice), `tests/test_instruction.py`, `tests/test_db.py` (v40), and the live test: a reminder comes in the model's words from a job;
  - #1209, the summary in words: `tests/test_week_check.py` (what a text must say, in four languages), `tests/test_rounds_around.py` (guests on a ticket, birthdays, their own words, and all that stays out), `tests/test_summaries.py` (weights, refusals, what is sent by mode)
  - stage 4b part 3: `tests/test_week.py` (the week's reminders by day, the others named, deadlines with their record, left-overs from last week, another's private items kept out; the template by day; modes; one summary per person and week, none on another day; the ids checked; the written text once, else the template after a failed turn, after 10 minutes or at once without turns; quiet hours wait; dropped after Monday; the turn's text cleaned; the week turn first, on the person's own reader, never retried, failed past its time or on a restart; write_week only in a week turn, which may do nothing else; week and week_summary for the caller alone), `tests/test_adapter.py` (the week instruction and its one tool), `tests/test_db.py` (v20), and the live test: a week turn writes the summary through the real gateway;
  - bills PR 2a, filing documents: `tests/test_filing.py` (queued once per extraction with a current date fact, fresh by chat and age; the catch-up's window, order and skips, a failed filing taken again; recovery), `tests/test_filing_turn.py` (a filing's six tools, the record's space, the owner's household bill seen by all, parts of the day only, a passed moment skipped, no soon moment when silent, periods before this month not kept, `done` naming its period, a personal receipt closing a family bill, one question per record, the turn's line, the turn's message), `tests/test_notices.py` (three minutes after the sender's last filing, one notice per person, who hears what, the first «Не надо» wins and marks the other copy, eight buttons then "and N more", plain lines, one question per notice, Yes closes with the record, No leaves it, a week lapses it, quiet hours; the catch-up's one short message to the owner, in counts), `tests/test_attachments.py` (its presses reach the notices; a late one is told it is gone), `tests/test_instruction.py`, `tests/test_adapter.py`, `tests/test_reference.py`, `tests/test_receipt_pays_bill.py` (#851: a receipt that names no month: the periods of its sum, the doubt kept and asked with the bill, its button, what the chat is told), and the live test: a bill record is filed and its receipt closes it;
  - stage 4b part 2 (the digest and its offers went in bills PR 2a): `tests/test_plan_tools.py` (a reminder bound to its fact's version, a fact the person cannot see refused, the fact kept through the button), `tests/test_attachments.py` (an old offer's press told it no longer works), `tests/test_db.py` (v17, v47);
  - stage 6: `tests/test_move_old.py` (the old Klepa read only, its token from config, file or store, its jobs, allow list, notes and busy state), `tests/test_move_mapping.py` (each schedule the rules read, each skip and unmapped reason), `tests/test_move_file.py` (the draft private and never replaced, check naming problems without their text, settle keeping, remapping, adding and losing jobs), `tests/test_move_apply.py` (made once, a job due in the silence once soon, no hourly nagging, nothing made on a bad quote), `tests/test_move_cutover.py` (the steps in order, preflight refusals, a rerun going on, the token never printed or journaled and 0600, topics waited for, `--back`, the report once in the System tab), `tests/test_setup_move.py` (the token never written, members from the allow list without pairing, Core never started, documents inside the old workspace refused, the draft), `tests/test_knowledge.py` (migrated habits and facts);
  - stage 3c-1: `tests/test_vault.py` (an original with its sidecar, a transcript when the audio is gone, only the listed parts, no link followed, a broken sidecar reported, frontmatter), `tests/test_importer.py` (an original a stored record with its arrival and claimed sender, a note a read text record never copied, a second run adding only what changed, the same original twice one record, a dry run writing nothing, refused while Core runs, the vault never written, the command's output), `tests/test_evidence.py` (a migrated original sent again is an arrival), `tests/test_extraction.py` (imported records are extracted);
  - stage 3b: `tests/test_extraction.py` (once per text version, waiting while a record is read, Core's records, cancelled batches and records without text left out, a stale version, newest first and a quiet album), `tests/test_reader.py` (an extraction only when no reading waits, never while a person's turn is live, its end, back-off, attempts and overruns, a restart; its turn on its own record only, a personal record's facts personal, at most 30 facts, an ended one doing nothing; a done one retiring older facts), `tests/test_knowledge.py` (a new version hides what it did not find again, never a person's word or a person's turn's fact), `tests/test_adapter.py` (the extractor instruction and tools), and the live test: a stored document gets its facts in the background after the person's turn;
  - stage 3a: `tests/test_knowledge.py` (quotes, values, a date's day, month in numbers and year, same, updated, conflict, forget and restore, habits, spaces, disclosure), `tests/test_messages.py` (own text and voice; forwarded, another member's or a file never), `tests/test_memory_tools.py` (the four tools, private and anti-laundering spaces, search's facts, forget with a button), and the live tests: remember then recall, a habit in the next turn's system prompt, a document asking for a habit gets none (scenario 17).
  - a member's day: `tests/test_dayfilter.py` (what is left out, and the sums, days and hours that may stay), `tests/test_daynotes.py` (which days, a clock change, a restore, the look for what was forgotten, tries, a restart, the file's rights, no words in the table or the log, the tool's gate), `tests/test_exam_nights.py`, and through the real gateway `test_a_members_day_becomes_a_note_the_search_finds`. `python -m exam nights` plays 43 invented days with the real model, 13 of them rough, and counts what it names against marks made by hand; `python -m exam mornings` asks it the next day's questions with and without the note, each in a talk begun anew (`tests/test_exam_mornings.py`)
  - three bad reactions of a kind (#1255): `tests/test_reactions.py` (when it is enough, who is told, using them up, the press that is learned) and, through the real gateway, `test_channel_after_three_bad_ones_she_asks_once_and_the_press_is_learned`. `python -m exam asks` plays ten invented people with the real model: long answers, no pattern, bad news (`tests/test_exam_asks.py`)
  - forgetting a thing: `tests/test_forgetting.py` (whose notes, what a look shows and takes, parts, equal lines, undo, crashes), `tests/test_forget_turn.py` (the unit's place, tries, the tool's gate, the word to the asker)
  - `tests/test_tools.py`: make_pdf for the person and the message the turn answers, lists of their own type only, what it cannot do; the version in search and get.
  - S48 and the forum's example #77177 (3) (the album's PDF, the order fixed in words into version 2, a trip's album with no PDF, two people's drafts, S37): `tests/test_drafts.py` and, through the real gateway, `tests/test_gateway_live.py`.
  - In `tests/test_gateway_live.py`: make_pdf's list of pages through the real gateway, signed by the plugin, and the PDF in that order after the model's answer; `not_a_document` through the real gateway.
- **The adapter plugin.** `tests/adapter/` runs Node's own test runner on the plugin, and `tsc` checks its types. `tests/test_adapter_plugin.py` runs the real plugin under Node against Core's adapter server.
- **Web search** (#63): `tests/test_searchsetup.py` (setting it up in the chat, #1238: what is taken for a key, both chats, Brave's answers, the restart), `tests/test_websearch.py` (what a query may say, the limits, the log), `tests/test_websearch_command.py`, the adapter's tests on both sides, and `tests/test_websearch_live.py` through the real gateway with a key that is none: what Brave is sent (a stand-in for it on this Mac), what is stored, that nothing else is asked for, that a key sent in the System tab is in no model's request, no file and no row but its own, and that the tool's description keeps within its share of the prompt's budget.
- **The real gateway** (`tests/test_gateway_live.py`). These tests run only where `KLEPA_TEST_RUNTIME` names an installed runtime, with `-n 0` or up to `-n 4`, on a launchd agent of their own or on one the last test left:
  - the start gate and an answer of the model (a scripted one, reached through the egress proxy) through the real OpenClaw, with Core's instruction in the system prompt;
  - the model's answer comes as a reply to the person's message;
  - an album of three photos shows Core's reading mark at the hand-off and ends saying all three were read;
  - a reading Core forgot leaves nothing of itself in the gateway's session store and no archive (#93);
  - S41 — a killed gateway is checked again, and the message that waited gets one answer;
  - a gateway unloaded behind Core's back comes back, with an alert;
  - S16 — without conversation access the gateway never gets a message;
  - S40 — the model has Core's tools and none of the host's;
  - S43 — commands never reach the gateway;
  - S18 — a search through Core's signed tool; another member's personal records stay theirs, even when both ask at once; a direct call through `/tools/invoke` runs nothing;
  - S29 — a reply full of `MEDIA:`, image links, hidden links, e-mail addresses and @mentions reaches the person as inactive text, and the gateway asks the network for nothing;
  - S31 — a message sent while the model thinks gets its own turn, and each answer replies to its own message; S32 — a turn cut by a crash is answered once after the restart;
  - the model's error: a refused token stops the host at the gate with an alert; a provider busy for 100 seconds at the start lets the host run without waking the owner; in a person's turn the person reads Core's words and the owner gets one alert;
  - OpenClaw's first-run ritual and persona files, left in the workspace, never reach the model's prompt;
  - `send_original` — Core sends the person their file, by Telegram's id for it, or else with its name and its exact bytes; when neither can go, the person hears so;
  - archives (part c of #137): `tests/test_archives.py` (summed up and listed, tar.gz, a broken one, an encrypted ZIP's names, names one line each, the cap), `tests/test_jobs.py` (the kind by name and type, kept archives get one job, the worker lists one), `tests/test_labels.py` (a label kept and found, one not in the person's words refused, another's personal record, the length), `tests/test_db.py` (schema 19), `tests/test_readers_real.py` (a ZIP and a tar.gz in the real sandbox);
  - an own Bot API server (#137): `tests/test_botapi_intake.py` (a big file from the server's disk, announced first, a path outside its folder refused, a dead server's download tried again, over 2 GB with its own text; on the restore hold's own gatekeeper, Core's only download; a bot still on the cloud refused, `tests/test_app.py`), `tests/test_botapi.py` (prerequisites named, a pinned build, built once, keys private and checked, no secret in the agent, the keys only in the server's environment), `tests/test_botapi_watch.py` (down told once, an unreachable Telegram not, use only after the server answers, the move's way back to the cloud), `tests/test_durable.py` and `tests/test_evidence.py` (originals streamed), `tests/test_config.py`;
  - an original sent back by its id (the owner, 2026-12-05): `tests/test_tools.py` (as a reply in its own chat, plainly in another, by its type, without an id uploaded, a kept id used, a personal record never), `tests/test_outbox.py` (by id with no upload, a refused id uploaded, no file needed on disk, an upload's id kept), `tests/test_db.py` (schema 18);
  - `make_pdf` — the model orders a draft of photos, and the PDF in that order follows its answer.
  - the transport's contract scenarios (1b-7b, spec §10): a burst of texts is answered with none lost and
    none answered twice (OpenClaw joins a sender's texts that come within 300 ms into one dispatch, so Core sees one
    message); two people's turns run side by side; a turn shows "typing" in its chat and topic; a press during a slow
    turn is answered at once (#116); a text sent right after a voice note reaches the model in the voice note's turn,
    after it (#342); the cancel word stops a long reading and keeps the file; one person's long scan does not hold
    another's voice note; S5, an update delivered twice and a message under a new update id give one record and one
    turn; S36, a shuffled album with a repeated photo is one turn with each photo kept once; S28, hostile file names
    stay in the space's folder. A reply in a thread Klepa did not make is answered, never refused (#330), and a
    message Core missed at dispatch is answered once with no "ask again later" (#293).
  - presses and the System tab (1b-7b): `tests/test_attachments.py` and `tests/test_servicebot.py` (a
    press that is no good is told as a reply in its chat, once; no callback answered, #319), `tests/test_peek.py` (only
    the owner's System-tab presses and texts are peeked, never with an offset, once each, and only while the gate is
    quiet; the gate opens only after a running peek, #322), `tests/test_supervisor.py` (quiet with no gateway or a gone
    one), `tests/test_app.py` and `tests/test_restore_hold.py` (a restore takes the channel token and stops the gateway
    before its intake polls, #279); live: a press on an old button gets one notice with no refused answer, and in one-bot
    mode the owner's Status press is answered while the gateway is down, once.
  - quick answers and big files (1b-8): `tests/test_quick_answers.py` (the offer goes on the sent
    answer once, none without an offer, a press is a message the replay takes), `tests/test_replay.py` (a press is
    replayed at once as the person's word, in its topic, without #313's wait; one while the gateway is not ready,
    once it is), `tests/test_adapter.py` (the sent answer's id reaches the quick answers),
    `tests/test_channel_intake.py` (a quick answer's press goes through the gatekeeper and to the replay, answered
    before the replay ends), `tests/adapter/adapter.test.ts` (`message_sent` names its message),
    `tests/test_ingress.py` (a member's big file told once in its topic, every kind of file, nothing else, an hour-old
    row not, a data folder with odd characters, an unknown table logged once); live: the buttons come on OpenClaw's sent question and a press reaches the model as the
    person's word, once; a 25 MB file is told before its download ends, once.
  - before the family's move: `tests/test_gatewaycall.py` (Core's calls to the gateway against a fake one: the
    scope of each method, no second request, a starting gateway, each limit, no token and no words in an error or the
    log, #749), `tests/test_gatewaycall_frames.py` (the same frames as OpenClaw's own client; it needs the installed
    runtime but starts no gateway), `tests/test_channel_files.py` (a document keeps the name the person
    sent; without the raw update the saved name stays; a file over 2000 MB is answered too large with its record,
    one not over it stays unsupported, a raw update of another message names nothing, a too-large video
    keeps its kind, type and caption, #353, #364; an album's files keep their names, a part not fetched gives its name
    to no other, a later part joins its album, its too-large files are told, #388, #560; a part the store has already
    goes on, #559), `tests/test_ingress.py` (`read_update` by id, none once completed
    or without the table; `read_album` by chat and group), `tests/test_buttons.py`, `tests/test_attachments.py` and `tests/test_servicebot.py` (a tap
    on a button used a second ago is told nothing, one after 3 s is, #377); live: the passport's name with its space
    in both modes, and a 3 GB file answered too large once, with no turn.
- **No real system changes.** Tests never run `launchctl` or `tmutil` and never write or delete in `~/Library/LaunchAgents`: each test gets a launch agents folder of its own (`tests/conftest.py`). The real-gateway tests are the exception: they load and unload only agents of their own. Before 2026-12-05 a CLI test of `service uninstall` deleted the real `klepa.core.plist` on every run, so the test installation's Core did not come back after a reboot.
- **Test data.** Tests use synthetic members only.
- **Test locale.** Tests run on the English locale. `tests/test_languages.py` checks the other languages. Code and tests hold no Cyrillic outside it and the locales (the transliteration table is written in escapes) (`tests/test_language_neutral.py`).

## Design decisions

| ID | Decision | Why |
|---|---|---|
| D16 | One SQLite database, `core.db`. Spaces are separated by Core's code. | Atomic transactions across everything Core knows. |
| D23 | Stage order: intake → processing → knowledge → reminders and self-checks → workflows → migration → maintenance agent → setup dialog → metrics → Hermes → code generation. | Useful early, with learning before migration. |
| D24 | Snapshots and cards are readable but signed. Snapshot manifests carry a monotonic generation number, and privacy events live in a separate signed journal. | Tampering and rollback become visible; reading needs no key. |
| D26 | Core supervises the host gateway: RUNNING, HOLD, STOPPED. The host has its own launchd service, runs under external supervision, never respawns itself and has config reload turned off. | Otherwise launchd, repair tools or hot reload would change the host behind Core's back. |
| D27 | A file on disk is named by its record id. The original name lives only in the database and the card. | A name chosen by the sender must never become a path. |
| D30 | The engine runs its own OpenClaw and Node, pinned, in a folder of its own, with its own config and state. It never touches another OpenClaw install. | Another install's updates, plugins or settings would change the engine's host behind Core's back. |
| D31 | Stages 1–3 use test data only. Real documents arrive from stage 4. | No data migrations while the design is still moving. |
| D32 | The space is decided at intake, by the caption. A later "only for me" is `make_private`. | Waiting for classification adds complexity without benefit. |
| D33 | OpenClaw reads the family bot, and Core takes every message first, through the plugin (since #442; before, only Core talked to the bot and the host got a fake token). | One transport, with OpenClaw's own features; durable intake stays Core's job: the journal, and the spool while Core is away. |

## Roadmap

A stage is done when its acceptance scenarios pass on the test stand.

| Stage | Scope |
|---|---|
| 1a | Core intake: journal, attachments, receipts, spaces, signed cards, locales. **Done.** |
| 1b | Service bot for alerts and buttons; signed daily snapshots with a generation number; the daily "all good" line; Core as a launchd service with its own interpreter; at start it probes the documents folder and names the macOS permission it lacks. **Done.** |
| 1c | A dedicated OpenClaw install with a reference config; egress proxy; a host-facing Telegram API with a fake token (gone since #442); adapter plugin with heartbeat; supervision with a live probe at start. **Done.** |
| 2 | Processing. 2a: the model answers with Core's instruction and Core's signed tools (search, get, send an original); replies as text only; a model probe at start. **Done.** 2b: transcription, OCR (until 2c-2) and document text in a sandbox, kept as texts that search finds (**done**); the attachment given to the host as text, with the chat's order, an interim answer and cancel, people known to the host by stand-ins, and Core's instruction as the whole system prompt (**done**). 2c-1: photos of a document to a PDF in the order the model reads, after its answer (**done**). 2c-2: pictures to the model (view_page, view_draft), its background reading of photos and scanned pages into search (no OCR), titles, the PDF at once with its copy waiting for its albums (**done**, live run pending). |
| 3 | Knowledge. 3a: facts with checked quotes and versions, entities, each person's habits learned from their own words, corrections, conflicts, recall, forget with a button for many, the disclosure log. 3b: the archive read for facts in the background. 3c: the old Klepa's knowledge brought over. `make_private` waits (rare). |
| 4 | 4a: reminders delivered by Core (**done**). 4b: "until done", fact binding, "this week", expiry (**done**). 4c: watchdog (**done**), self-checks: silence, the privacy journal's head shown daily, readings, disk and sleep, and the daily full path in the `test` space (**done**), repair step 1 (**done**), fenced delivery (**closed**: rules kept by one sender, a blocked bot shown; leases wait for a second sender), the signed privacy journal and restore from a snapshot, with the gateway's sessions forgotten after it (**done**) (a restored row whose file a merge removed is relinked through `merged_record`, #62). |
| 5 | Workflows the family teaches by example, with versions, owner approval and rollback: on a document, a pack on request, a yearly summary, names by a pattern (**done**). Auto-run without a press waits. |
| v3 | OpenClaw as a service: Telegram through OpenClaw's own channel, every message through Core first (channel mode, the only one since #442). **Done.** |
| Bills | Bills from documents linked to payments, a morning nudge until paid, one month and one week summary in a few sentences: what matters and what kind of time it is, never a list of reminders. **Done.** |
| 6 | The move from the old Klepa: its reminders, habits, facts and archive, in one evening, with a way back for a week. **Done.** |
| Modules | Abilities added without a change to Core ([Modules](#modules)). The hub, the owner's card, needs between modules, linking an account, `weather`, `mail`, and Klepa's own [web search](#web-search) and [links](#links): **done**. Next: a proactive look twice a day, spreadsheets, a catalog. |
| 7 | Maintenance agent. |
| 8 | Setup and settings dialog for other families. |
| 9 | Metrics (Prometheus, Grafana). |
| 10 | Hermes adapter. |
| 11 | Code generation, as a separate private release. |
