# Architecture

Klepa splits a family assistant into two parts.

- **Core** is this repository, written in Python. It:
  - owns the family bot;
  - stores every original;
  - decides who may see what;
  - sends its own messages;
  - later, runs reminders, search and self-checks.
- **The agent host** (OpenClaw first, Hermes later) runs the language model, conversation sessions and the tool loop. It never holds the real bot token and never touches storage directly.

The rule between them: **the model thinks, Core acts.** Every action the model asks for is a proposal. Core checks the rights, the format and the source, then executes it or refuses with a clear reason. All the valuable state lives in Core, so the host is replaceable and its conversation history can be reset without loss.

## Components

What runs, and who talks to whom (stages to come are dashed):

```mermaid
flowchart LR
    subgraph internet[Internet]
        FB[Telegram: family bot]
        SB[Telegram: service bot]
        API[Anthropic API]
    end
    subgraph mac[The Mac, one user account]
        subgraph core["Core: klepa.core (launchd), Python"]
            GK[Gatekeeper<br>intake, journal, filter, receipts]
            ST[(core.db, incoming/,<br>snapshots)]
            PR[Processing<br>jobs, readers in a sandbox]
            HI[Host interface<br>Telegram-shaped API, queue, outbox]
            AL[Adapter link + Core's tools<br>Unix socket, HMAC]
            SV[Supervisor<br>STARTING / RUNNING / HOLD / STOPPED]
            EP[Egress proxy<br>model API only]
            SBC[Service bot<br>alerts, daily line, buttons]
        end
        subgraph gw["OpenClaw gateway: klepa.gateway (launchd), Node"]
            CH[Telegram channel]
            AG[Agent turn]
            AD[Adapter plugin<br>hooks, heartbeat]
            MCP[MCP server<br>Core's tools, no key]
        end
        DOCS[Documents folder]
        WD[Watchdog]:::later
    end
    FB <-->|getUpdates, sends, files| GK
    GK --> ST
    ST --> PR
    ST -->|verified copy + card| DOCS
    GK --> HI
    CH -->|getUpdates, sendMessage<br>fake token| EP
    EP -->|the gatekeeper:<br>its one loopback address| HI
    AD <-->|signed messages| AL
    MCP -->|signed tool calls| AL
    AG --> MCP
    AG -->|every HTTP request| EP
    EP --> API
    SV -->|launchctl, probes| gw
    SBC <--> SB
    classDef later stroke-dasharray: 5 5
```

- **Gatekeeper.** The only process that talks to the family bot. It journals updates, takes attachments in, filters senders, and sends Core's own messages and buttons. From stage 1c it serves the host text-only updates through a Telegram-compatible API with an exact method allow-list.
- **Supervision** (stage 1c). Core starts, holds and stops the host gateway: RUNNING, HOLD, STOPPED.
- **Egress proxy** (stage 1c). The host's other HTTP traffic may reach only the model API. It fails closed.
- **Storage.** `core.db`, the originals, the documents folder, signed cards and signed snapshots.
- **Service bot.** Alerts, the daily line and a Status button for the owner, with no model behind them.
- **Watchdog** (stage 4). A tiny launchd job that can only send a fixed alarm.
- **Maintenance agent** (stage 7). It works in a strict mode, and Core executes its plan from an allow-list.

Stages 1a and 1b implement the gatekeeper's intake, storage, receipts and spaces, the service bot, snapshots and the launchd service. Stage 1c puts OpenClaw behind the gatekeeper: the gatekeeper's API for the host, supervision, the egress proxy, and Core's own OpenClaw gateway with its pinned runtime, its reference configuration and the adapter plugin (see [Host interface](#host-interface)). Stage 2a lets the host's turns reach the model with Core's instruction, and gives the model Core's first tools, each call signed (see [Core's tools](#cores-tools)). The parts marked with a stage come later (see [Roadmap](#roadmap)).

## Intake

Code: `klepa_core/gatekeeper/`, `klepa_core/journal.py`, `klepa_core/telegram/`.

1. **One poller.** Core long-polls `getUpdates` for `message` and `callback_query` updates. No other process may use the token.
2. **Journal first.** Each batch is stored in the inbound journal before the next `getUpdates` offset acknowledges it. The journal is a separate SQLite file, so restoring `core.db` never touches it; it also keeps the family bot's tab ids (Topics). It is written in one durable transaction. After a crash an update is either redelivered by Telegram or already in the journal.
   **Two loops** (#116). The poller journals and answers a press of Core's buttons at once. Every other update goes, in
   the journal's order, through a second loop, where a file's download holds up the updates behind it (spec 6.1 item
   5). So a press never waits behind a download, and Telegram's callback does not expire first. A quick answer is the
   person's message, though: when something the chat sent before it is still on its way to the host, the poller only
   answers its callback and leaves the press to the update loop, which takes it in its place. The two run as one
   task group: when one fails, both stop and the failure goes up.

```mermaid
flowchart LR
    T[Telegram getUpdates] --> P[poller]
    P --> J[(inbound journal)]
    P -->|a press| A[answered at once]
    P -->|a quick answer behind the chat's queue: callback only| J
    J -->|every other update, in order| W[update loop]
    W -->|a file| D[download, then store]
    W -->|a text| H[host queue]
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
   - Size: the Bot API hands bots at most 20 MB. Larger files are recorded as `too_large`, and the sender is asked to send them another way.
   - Failures: a failed download or save is retried. After five failures the sender is asked to send the file again. A silent connection times out after 60 seconds.
5. **Text.** Without a host, text and commands get fixed replies. With a host set up, members' text goes to the host (see [Host interface](#host-interface)). Commands never do: Core answers them itself.

**Identity comes from Telegram.** A file's sender (`authenticated_subject`) is the Telegram sender of the update Core received itself, never a name claimed in a caption.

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
├─ keys/                      0700: the signing key, the bot tokens, the host's fake token and the adapter key, each 0600
├─ incoming/YYYY/MM/          originals, <evidence id>-<name>
├─ inbound-journal/inbound.db
├─ core.db                    members, spaces, evidence, outbound, event log; jobs, texts, the search index
├─ jobs/<job>/                0700: a reader's folder while it runs, with a copy of the original (with processing)
├─ pictures/                  0700: each photo drawn once for the model, by its original's SHA-256 (stage 2c-2)
├─ jobs.stale-<time>/         a jobs folder Core could not remove at a start, moved aside (rare; remove it by hand)
├─ core.lock                  one Core per data directory
├─ snapshots/                 signed snapshots of core.db, <day>-g<generation>/
├─ logs/                      Core's stdout and stderr under launchd, 0600, tokens redacted
├─ run/adapter.sock           the adapter plugin's Unix socket, 0600 (with a host)
├─ host/                      0700, out of Time Machine and snapshots: Core's own gateway (with a host)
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
3. After the batch is closed (its receipt queued, or with a host its message for the host), the file is copied to the documents folder. The copy is written the same way, read back and compared by SHA-256. A signed card, `<id>.card.json`, is written next to it.

**Guarantees:**
- a row never points to a missing file, except an `expired` voice record, whose audio went after its days (#392);
- the code never modifies or deletes an original, except that removal of a voice note's audio (below);
- month folders follow the installation's timezone.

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

**It may be unavailable.** Its volume may not be mounted yet, macOS may deny access, or the disk may be full. Intake does not depend on that folder: files still land in `incoming/`, receipts still go out and files still reach the host, while copies stay pending and are retried. Core never recreates a missing documents root, because the root may live on a volume that is not mounted yet.

**It may hang.** A stalled sync client, a network volume that went away or an unanswered macOS prompt can block a file call for minutes. Every call into the folder therefore runs on a worker thread, one at a time, with a timeout (20 seconds, 10 minutes for copying or pruning snapshots); while one call hangs, the others fail at once. Core's event loop never waits on the folder. A problem is reported to the owner once it has lasted five minutes, because at login the volume may mount after Core starts.

**Conflicts.** If the documents folder already holds different bytes under Core's name, the copy is marked as a conflict. It counts in the daily line and is tried again after each restart, once the conflict is cleared.

**Snapshots (D24).**
- Every night (03:30 by default) `VACUUM INTO` writes a consistent copy of `core.db` on the local disk.
- SQLite's integrity check and the SHA-256 go into a manifest with a monotonic generation number, signed with the snapshot key. Generation numbers are never reused.
- A snapshot is built under a `.partial-` name and renamed when complete, locally and then in `documents/_klepa/snapshots/<day>-g<generation>/`. A crash leaves nothing under a final name, and the start-up sweep removes the rest.
- Retention counts good snapshots only: the latest of each of the last 14 days and the first of each of the last 12 months. A snapshot that failed its integrity check stays two weeks for diagnosis and is never copied.
- `privacy_journal_head` is the privacy journal's head when the snapshot was taken (below).
- The host's messages that wait to be sent are blanked in the copy: a snapshot never holds a family conversation.
- The signing key lives in `keys/` and on paper: `keys paper-backup` prints it for the owner.

**The privacy journal (D24; stage 4c part 4A).** Code: `klepa_core/privacy.py`.
- **What goes in:** a person's hide of a fact or a habit (`forget`), and its undo. Each is one entry, written in the
  same transaction as the change, so a refused or rolled-back change leaves none.
  - Facts a newer extraction no longer finds are hidden too, but that is not a person's choice and is not journalled.
  - `make_private` and deleting a record will add their own actions.
- **What an entry holds:** `seq` (1, 2, …), the time, the action (`hide` or `unhide`), the item (`fact:<key>` or
  `habit:<id>`), its space, the person, and `source`. `source` is the record a fact was read from, so a restore can
  keep that record from being read again.
  - Its format, `v` (1 now), and `detail`: a habit's kind, which a newer version of the habit keeps. A restore that
    finds no habit by the id hides the person's current habit of that kind, so the snapshot's older version of a
    hidden habit does not come back. Entries from before the format have neither field and still verify; an entry of
    a format this Klepa does not know never verifies, so a newer journal is not applied as if it were understood.
  - An entry holds no family text.
  - Its `hash` covers the entry and the previous entry's hash (`prev`; 64 zeros for the first), so the entries form
    a chain.
  - The entry with its hash is signed with the snapshot key.
- **Where it lives:**
  - the table `privacy_journal`, whose rows are only ever inserted;
  - a mirror in the documents folder, `_klepa/privacy/<seq>.json`, one file per entry. Each copy pass of the snapshots
    writes the missing files, and a file already there with other bytes raises its own alert (`privacy_mirror_failed`). The mirror runs on its own, so a snapshot copy that keeps failing never stops it. The manifest's head is read from the snapshot's own copy, never from the live database.

  The mirror outlives `core.db`, so a restore from an older snapshot can apply what was hidden after it.
- **The head** (`seq` and `hash`) goes into every snapshot manifest and the daily line (`privacy: #12 3fa1b2c4`). At
  a restore the owner types it from there, so a journal cut short or swapped for an older one is caught.

```mermaid
flowchart LR
    F[person: forget / undo] --> T{one transaction}
    T --> M[(fact or habit hidden / shown)]
    T --> J[(privacy_journal: seq, prev, hash, signature)]
    J -- each copy pass --> D[documents/_klepa/privacy/seq.json]
    J -- head --> S[snapshot manifest]
    J -- head --> L[daily line]
    D -. restore applies entries after the snapshot's head .-> R[restore, stage 4c part 4B]
```

**Restore from a snapshot (spec 9.1; stage 4c part 4B).** Code: `klepa_core/restore.py`. The owner runs
`restore --config … --snapshot <documents>/_klepa/snapshots/<day>-g<generation>` in the Mac's terminal, with Core
stopped (`service uninstall`).

1. **Check.**
   - The snapshot's signature, SHA-256 and integrity are verified.
   - The owner types two numbers from the service bot's latest daily line: the snapshot number and the privacy
     journal (`#12 3fa1b2c4`). Core never takes them from Telegram, whose history it cannot read and which a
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
   - A hide of a fact the snapshot never had, read from a record, puts that record on `no_extract`: the record comes
     back and is read, but its facts are not taken again. A reading of it that the snapshot had queued is cancelled.
4. **Originals after the snapshot** come back from their signed cards and are read again. A card without a valid
   signature, without its original, or whose original changed moves with the original to
   `_klepa/quarantine/<stamp>/cards/`. An expired voice record's card needs no original: it comes back with its
   transcript (#392, under Storage).
5. **No repeats (D22).**
   - Whatever was waiting to be sent, or whose sending is unknown, is marked failed and never sent.
   - Reminders due by now move on to their next time unsent, and the repeats of "until done" stop.
   - A daily job whose time today has passed counts as done today, as it may have run since the snapshot. One due
     later today runs at its time.
   - Messages that came in after the snapshot are not handled again. The report counts them per person, never with
     their text.
6. **The report**, in the terminal and then in the service bot. It lists:
   - members and roles to confirm, as the config has them;
   - what was hidden, shown, recreated or set aside;
   - what was not sent;
   - the messages since the snapshot.
7. **HOLD of restore.** At start, Core holds until the owner presses «Leave the restore» under the report:
   - updates are only journalled;
   - a member hears the fixed `hold` answer once an hour;
   - nothing else runs: no host, reminders, readings or drafts;
   - the beacon goes on, so the watchdog does not restart a holding Core.

   The press ends the hold. Core starts again into its usual run and serves what was journalled meanwhile.
   Without a bound service bot, the owner stops Core and runs `restore --config … --done` instead.

**Sessions after a restore.** The gateway's sessions still hold the turns that came after the snapshot, facts
hidden since among them. The restore marks them (`host_setting` `restore_forget_sessions`, and every reader peer's
`needs_reset`). With Core's own gateway, once it runs, Core forgets every member's session: delete with the
transcript, archive removed, reset, as the weekly forget does. Until all are forgotten the queue serves only the
start gate's probes, so no person's message reaches an old session. A forget that fails is tried again every
30 seconds. A gateway somebody else runs keeps its sessions: Core cannot reach them.

```mermaid
flowchart TD
    A[service uninstall] --> B[restore --snapshot]
    B --> C{signature, sha256, integrity}
    C -- bad --> X[refused, nothing changed]
    C -- ok --> D[owner types snapshot number and journal from the daily line]
    D --> E{older snapshot / journal short / broken?}
    E -- yes --> F{owner types ROLLBACK?}
    F -- no --> X
    F -- yes --> G
    E -- no --> G[old core.db kept aside; snapshot in; new epoch]
    G --> H[privacy journal applied; chain continues]
    G -. anything breaks .-> Y[restored copy dropped, old core.db back]
    H --> I[originals from signed cards; others to quarantine]
    I --> J[pending sends failed, due reminders passed over]
    J --> K[report]
    K --> L[service install: Core starts in HOLD of restore]
    L --> M[members get the fixed answer once an hour; updates journalled]
    L --> N[owner: report with button]
    N -- Leave the restore --> P[Core restarts; people's gateway sessions forgotten first]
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
    C -- yes --> S{at most 20 MB?}
    S -- no --> TL["too_large: sender asked to send it another way"]
    S -- yes --> DL["download (60 s silence limit)"]
    DL -- "5 failures" --> AG[sender asked to send it again]
    DL --> IN["incoming/YYYY/MM + record in core.db"]
    IN --> CP["copy in the documents folder<br>+ HMAC-signed card, verified by SHA-256"]
    IN --> RC["without a host: one receipt per batch<br>with a host: the batch goes to the host"]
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
| Word, RTF, OpenDocument text, HTML | macOS's `textutil`. |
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
    participant Q as host queue + API
    participant G as gateway (OpenClaw)
    participant T as Core's tools
    R->>R: backfill: photos without text and scan_page rows, not a cancelled batch's; first pages first, newest first
    R->>R: wait: host RUNNING, no person's turn live, provider not busy, the album quiet
    R->>Q: "Read record X, page P" from the space's reader peer, in its own chat
    G->>Q: getUpdates
    G->>T: view_page(X, P, large), signed, only this record and page
    T-->>G: the picture
    G->>T: save_text(X, P, part 1..n)
    T->>T: evidence_text (model <id>), search index, the PDFs made of it
    G->>Q: the reply "saved" to the reader chat: dropped, nobody reads it
    R->>R: the reading ends with its reply, or 20 s after its last save when no reply comes
    R->>G: forget the reader peer's session (Core's own credentials, see "Forgetting a session")
```

- **One reader peer per space** (shared, and each member's own), a stand-in beside the probe peer in the gateway's `allowFrom`, each with the smallest history window (`channels.telegram.dms.<peer>.historyLimit = 1`, which OpenClaw stretches to up to two earlier turns: a second wall only; the reset below is what keeps readings apart). After every reading Core forgets that peer's session (below; proven live: the next turn carries nothing earlier, and no row of the gateway's store holds the reading, though its bytes may linger in SQLite's free pages until they are reused), so a reading never sees another; a peer whose forget failed gets nothing until one succeeds, also after a restart (`reader_peer.needs_reset`); a forget is asked only of a RUNNING gateway, and one that failed is tried again after 1, 5, then 30 minutes; after five failures the owner is told.
- **Forgetting a session** (`host/sessions.py`, #93). In OpenClaw 2026.10.33 and 2026.12.16 a reset only puts a boundary into a session: its rows, with every picture the model saw, stay in the gateway's store until its 10 GB budget. So Core forgets a session in three steps: `sessions.delete` with the transcript; the archive the gateway names in its answer (`*.jsonl.deleted.*.zst`, only such a file inside the installation's `host/state`) is unlinked; then `sessions.reset`, without which the next turn would carry earlier messages from the Telegram plugin's message cache. A missing session is reset all the same; any step that fails fails the forget, to be tried again; and each forget sweeps every `.deleted.` archive left in the gateway's sessions folders, so one a crash or timeout cut short after the delete is removed by the next. People's DM sessions are forgotten too, once a week, with Core's own gateway: a daily job at 04:15 local forgets each member's session last forgotten about 7 days ago or more (the owner's choice; 12 hours of slack, so a week never becomes eight days), unless the gateway is not running or the member's turn is live (then the next night); the time is kept in `host_setting`, and a failure is logged. A catch-up run after 06:00 (the Mac slept at 04:15) forgets nobody, as a person may be mid-conversation. A member removed from the config is not forgotten. In channel mode (1b-7a) a person's session is OpenClaw's own, keyed by their chat on their own agent (`agent:m<k>:telegram:direct:<chat id>` since #494), with one more per forum topic (`…:thread:<chat>:<topic>`): Core lists the gateway's sessions (`sessions.list`, every agent's, page by page: the gateway gives 100 at a time) and forgets the chat's own and each of its topics', the chat's own even when none is listed; so does the forget after a restore, and while that forget waits, a member's text is kept for the replay and the replay waits too. The model then forgets the last few turns, and everything stays findable through Core.

```mermaid
sequenceDiagram
    participant C as Core
    participant G as gateway (OpenClaw)
    participant F as host/state on disk
    C->>G: sessions.delete {key, deleteTranscript: true}
    G->>F: the session's rows leave the store, its transcript goes to an archive
    G-->>C: deleted, archived: [the archive's path]
    C->>F: unlink the archive (a .deleted. file inside host/state only)
    C->>G: sessions.reset {key}: a new session, the reset watermark
```

- **A known limit:** the Telegram plugin keeps the texts of the last 3000 messages in its message cache (`plugin_state_entries`, `telegram.message-cache`, in `host/state/state/openclaw.sqlite`), with no time limit and no setting. These are the texts Core served the host, without pictures, on the same Mac and out of backups. Core does not edit OpenClaw's database, which any update may change.
- **What a reading may do**: Core itself, not only the gateway's list, lets a reading's turn call `view_page` and `save_text` on its own record and page, for the record's owner; a superseded attempt may do nothing; no person's turn may call `save_text`. A PDF page is saved only where pdftotext found nothing (`scan_page`): a digital text layer stays exact.
- **People first**: nothing is issued while a person's turn is live, while the host is not RUNNING with a fresh heartbeat, or for a minute after a person's turn met a busy provider. The reading's clock (180 s) runs only while the host does; a turn that reached the model and saved nothing counts (three, then `failed`, queued again at the next start), and only text the current attempt saved ends it, never what an earlier one left; a turn that saved and then fell quiet for 20 s is done in v2 (in channel mode its reported end ends it, so a model thinking between saved parts is not cut off, #448), and one still saving when its time ran out counts as an attempt, done after the third with what it saved; a busy provider or a refused key backs a reading off (1, 5, 30 minutes) without using up an attempt, and a usage limit (`rate_limit`) pauses every background turn, a person's file reading and the week among them: 1 minute, then 10, 30 and 60 minutes while it lasts, since a usage limit lasts hours and each unit trying it in turn would spend a call every few minutes (#419). Any answer of the model starts the pauses over, and a person's answered turn ends the pause at once; a timeout or a provider error backs off its own unit only. The archive (the old Klepa's records' readings, its photo groups, and the extractions of its files and migrated notes) takes at most `reader.archive_per_hour` turns an hour (12 by default), so people keep a share of the model account. A person's own file is read, and its facts found, whatever the pace and ahead of the old Klepa's records; a turn the gateway never starts counts apart, and after five the owner is told.
- **Order and cancel**: first pages before deeper ones, and within them the newest record first: after an upgrade, the backlog of old photos waits behind what the family sends now. Cancelling a batch cancels its readings, and a cancelled batch is never read; nor is a record deleted or set aside since its reading was queued. A reading of a space no reader serves (a member removed) is cancelled, and queued again at the next start, which may bring the space a reader. Cancel pressed on the reading mark after the batch reached the model stops the rest: its queued and running readings end, and the pages the reader has not queued yet are marked cancelled so it never does.
- **What people see**: a photo comes to the host at once as a picture whose text is being read, `get` says `being_read` (or `picture` when the model could not read it), and a PDF's mark says how many scanned pages are still being read. The model may look at any page meanwhile with `view_page`. The person sees Core's reading mark for large or complex files (under Telegram, "While a file is read in the background").
- Without a host, or without Core's own gateway, nothing is read from photos and scans; their pictures are kept, and a later reader reads them.

**Texts.** A text is kept page by page in `evidence_text`, with what read it (`extractor`): the program and its version, as Homebrew or the engine's environment installed it, and whisper's model; for a photo or a scanned page, `model <id>`, and the reading that saved it. A transcript, a Word document or a text file is kept in fragments of at most 4,000 characters, cut between paragraphs or sentences.

**The sandbox** (spec 8). Every reader runs under `sandbox-exec`:
- no network;
- it writes only in its job's folder, `<data_dir>/jobs/<job>/`;
- it reads nothing in the hidden folders but its job's folder and what the readers need. Hidden: the home folder, every home (`/Users`), the other disks (`/Volumes`), the shared temporary folders (`/private/tmp`, `/private/var/tmp`), the logs, the user's own temporary folders in `/private/var/folders/`, and Core's data and documents folders wherever they are. What the readers need: the programs and the speech model (the files, not their folders), the OCR languages, and Core's interpreter and environment. Of the folders above these it sees each folder's own entry, never a listing: a framework build of Python, Homebrew's, resolves its environment's folder when it starts;
- Core's data and documents folders are hidden again after what readers may read, so no readable folder reopens them, and the job's folder is allowed last. Core refuses to read anything, and tells the owner, when a readable folder is or holds a hidden one, or when the speech model or the OCR languages are kept inside Core's own folders;
- it may start only the readers: Homebrew's programs, the configured ones, macOS's `textutil` and Core's interpreter. It may signal no process but its own;
- it reaches none of macOS's services that open files, apps or addresses (LaunchServices), nor the pasteboard, Apple events, the keychain, the window server or the Dock, and launchd starts no job for it;
- only whisper's step, on the GPU, may also use Metal's shader cache, which every app of the user shares: whisper starts in under a second with it and compiles its shaders for twenty seconds without, and it reads only the WAV that ffmpeg made. The parsers of what people send (ffmpeg, pdftotext, Ghostscript under ocrmypdf, tesseract) never get it;
- its job's folder is its home, its working directory and its temporary directory, and its environment is those three, `PATH` and the locale, with what its step adds (tesseract's languages): never Core's own;
- it gets a copy of the original, never the incoming folder: a reader broken by a planted file must not reach the other originals. The copy keeps the original's suffix only when it is letters and digits;
- what it prints goes to files in its folder, and Core reads their ends: a reader that floods its output cannot fill Core's memory;
- `rlimit`: no core dumps, which would hold the file's content, and no file over 1 GiB;
- each step has a time limit, and a watchdog stops a reader whose folder passes 2 GiB or 10,000 files; a reader stopped either way is killed with every process it started. ocrmypdf runs two workers, not one per core, so that several large pages are not held in memory at once;
- the job's folder goes when the job ends, off the event loop. A reader may have taken the owner's rights on what it wrote or marked it unchangeable: Core gives them back first. At start Core removes whatever a crash left there, and moves aside a jobs folder it cannot remove (`jobs.stale-<time>`) rather than stop.

The profile names real paths: `/var` is `/private/var` on macOS, and a rule for `/var` matches nothing. macOS enforces no memory limit; the limits on pages, pixels, minutes and seconds bound memory instead. Without `sandbox-exec` (anywhere but macOS) nothing is read, and the owner is told.

What the sandbox does not close:
- a reader can see other processes' command lines and environments (`sysctl`). macOS has no rule that closes it without breaking the readers. Klepa's own processes keep no secret in either;
- reads are hidden by folder, so what is not hidden stays readable: the system's own folders (`/System`, `/usr`, `/private/etc`), the applications, `/Library`, and all of Homebrew's folder, with what services installed by Homebrew keep in `/opt/homebrew/var` and `/opt/homebrew/etc`. Keep no secret there on a Mac that reads attachments.

Smaller points:
- A program's version is read when Core starts: after an upgrade, texts name the old version until Core restarts.
- A record deleted while its job runs keeps the text the job wrote, in the texts and the index; search and `get` never return it, since they read only kept records.
- Whisper's step may list the names in the user's cache folder, since Metal looks at that folder itself; it reads nothing in it but Metal's own two folders.
- A voice message without a caption is the family's (D32), so its transcript is found by every member's search, as its name is.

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

**Moving later.** Making a file private after the fact is a separate tool, `make_private` (stage 3). It will record the move in the signed privacy journal (Storage) as an action of its own, `private`.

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
  (deleting it would delete its messages), only no longer used. In two-bot mode every member's chat is tabbed, as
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
  minute later after a timeout. In one-bot mode the first status line waits for that answer,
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
  is repeated once. A second refusal fails the send as any refusal does.
- **A tab that cannot be made** (a blocked bot, say). The send goes without a tab, so its 403 still reaches the
  blocked-member path.
- **Intake.** A message counts as in a tab only when it has `is_topic_message`: a plain reply in a private chat
  carries a thread id too.
  - A message outside the tabs ("All", or an app without tabs) goes to the model as before.
  - A message in Core's tab goes to the model.
  - A message in a tab Core does not know is never the model's. Core answers there with a fixed text (`topic_unknown`:
    this tab is no longer used, write in "Klepa") and logs `unknown_topic`. (v2 poller only. In an untabbed member's
    chat this can happen only with a tab left from before whose id Core lost; the text then names a tab that member
    no longer has: a known limit, #393.)
  - In channel mode (v3) a private-chat thread Klepa did not make is no tab: most are a plain reply's thread id. The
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
    The service part's work is handed over as a task, not awaited: a status line probes the disk and `pmset`, and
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
  - **The first start** queues a status line once (key `status:system-tab`), so the System tab is there and the
    owner has somewhere to write.
  - **Setup** asks one bot or two, one bot by default, and states the price ([setup](setup.md)).
  - **Binding.** None: the owner's chat with the family bot is the service chat, and `service-bot bind` refuses to
    run (it would poll the family bot and lose the family's messages).
  - **Back to two bots.** The old System tab stays in Telegram but becomes an unknown tab: a message there gets the
    `topic_unknown` answer and never reaches the model. **Back to one bot again**, the same tab is the System tab
    again; the first start's line, sent once for good, does not come a second time.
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
- the documents folder is unavailable, macOS denies access, or the folder does not answer (the last two name the interpreter to allow; a folder that hangs often means a macOS prompt is waiting for an answer). It is told once the problem has lasted the grace period; a failure nothing followed for two grace periods is an old one, and a new blip starts its own clock. Alerts and the status line name the errno with the class ("OSError: ENOSPC"). A copy pass stops at the first error of the folder itself;
- Telegram refuses the family bot's polling: a revoked token at once; a Conflict (another program polls the bot) only when four come in a row, about two minutes, since one right after a poll the network dropped is Core's own request Telegram still holds;
- the daily snapshot failed (one that failed with an error Core caught is taken again from the copier's loop, every five minutes, three times in all);
- the privacy journal cannot be mirrored into the documents folder, because another file is there under an entry's name (`privacy_mirror_failed`; mirroring goes on independently of snapshot copies);
- Core restarted after an unexpected stop (Core says this itself once it is up again; the cases it cannot report go
  to the watchdog, below);
- an album became private after part of it was copied;
- the host failed its start gate or a check while running;
- the host's adapter has been silent for three minutes;
- two clients poll the gatekeeper at once;
- the host has not polled for five minutes;
- Telegram refused an answer of the host, or the gatekeeper did not take one: the person may be left without it;
- the egress proxy does not start;
- **silence:** a person's message was issued to the host and has had no answer for ten minutes (spec 9.3,
  acceptance 20; `klepa_core/silence.py`). Details below.
- the daily full path failed, naming the step (below);
- a member blocked the family bot (Delivery), once a day at most.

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

**The daily line.** Once a day (09:00 by default; skipped when all is well and a status line went out less than 12
hours before, such as the first start's one: `alert_state` `status_line`; one that needs attention always goes) the bot sends one line: the host's state; the last intake; the newest snapshot's
generation, hash and integrity; the state of the documents folder; the counts of waiting copies, copy conflicts
and sends left unconfirmed in the last 48 hours; family messages Core failed to send in the last 48 hours (a send,
not an edit or an unbutton, which lose nothing; not the host's answers, whose refusal has its own alert; not a member
who blocked the bot, said below, or a message taken back); inbound updates still unhandled an hour after they
arrived; readings running for over six hours or queued for over a day; originals whose reading failed, kept but with
nothing searchable from them (sending the file again reads it again); all by count, never by name or text; free disk space where Core keeps its data (under 5 GB
needs attention); whether the Mac's sleep is disabled (`pmset -g`: `SleepDisabled 1`; allowed needs attention,
unknown does not; probed in a thread, since `pmset` may take its whole five-second timeout); the privacy journal's head, `seq` and the first 8 hex of its hash, which the owner types at a restore; and when the watchdog last ran ("Needs attention" after 15 minutes
without a round: then the watchdog itself is not running); the daily full path's last result (below); and the members
who blocked the family bot (Delivery). It says "Needs attention" when any of these is wrong. A missing line
means trouble. The Status button under the line sends a fresh one. Its id is one-time, 128-bit, and bound to the chat,
the message and a lifetime of a week. With a host set up, Pause sits next to Status, or Resume while the host is
paused or Core stopped it. The reply to any other word in the service chat carries the same buttons.

**Needs attention (#398).** Besides the counts in the line, the service bot sends the owner a list, checked every ten
minutes: each family message Core failed to send in the last 48 hours (to whom and when, never its text; the same
sends as the line counts), then each original whose reading failed (by its name, cut at 80 characters, or as "a
private file" of a member for another member's personal space); newest first, so a new item shows above a long list.
It goes at once when it holds an item not told before, and otherwise again only a day after it was last told; an item
leaving it (a send aging out of its 48 hours, one file read again) tells nothing new (#401). `alert_state` keeps when it
was last told (`attention`) and each item told (`attention_item:<digest of the item>`). At most 20 items, the rest
counted; nothing sent or marked while the owner's service chat is not bound. A time not as Core writes it shows as "?",
never stopping the list. Sending a file again reads it again, which takes it off the list. A file that can never be
read (damaged, password-protected) is taken off by the list's button "Stop listing these files", shown when the list
shows an unread original. The button carries the records the list showed, and only those get
`evidence.unread_set_aside_at`, so they leave the list and the line's count; a file whose reading failed after the list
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
own Telegram channel (v3), where the Klepa plugin claims presses by namespace. A press is read in either form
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

The result is kept in `host_setting` `full_path` and shown in the daily line: `ok HH:MM`, "waited for the queue"
(still queued after 30 minutes: no alert), or "failed at <step>", which needs attention and raises
`full_path_failed` with the step in the family's language. Waits in a row are counted: the third one in a row needs
attention, since the readers never get to the test file. A last result older than 48 hours shows as "not run since
<time>" and needs attention too: the check stopped running. With `full_path_at = "off"` the field says "off". No
person's folder and no shared folder may be `_test`: the config refuses it. The full path is the last daily job, so a catch-up run
never holds back the snapshot or the line behind it. A check cut short leaves its record; the next check deletes it first, unless its reading still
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
    D --> L[result in the daily line; alert on failure]
    L --> A{needs attention?}
    A -- failed, 3rd wait in a row, or older than 48 h --> Y[line: Needs attention]
```

**The documents probe.** Core writes, reads back, lists and removes a small file with a unique name. Listing matters:
macOS lets a background process without permission write a known path in a protected folder but refuses to list it.

**Daily jobs** run once a day after their time, and once on wake after sleep or downtime. A job is marked as run
before it starts, so a job that brings Core down is not repeated in a loop. They are: `snapshot` and `daily_line` (their
configured times), `forget_sessions` (04:15), `voice_retention` (04:45, #392), `week_summary` (09:00: the month on the 1st to 3rd, the week on other Mondays), `workflows` (09:05, the yearly summaries)
and `full_path` (its configured time, last).

**Fault isolation.** Only family intake can stop Core; launchd then starts it again. The service bot, the scheduler,
the snapshot copier and the start-up probe restart themselves after a failure, and a broken service bot token turns
only the service bot off.

## Instances

Code: `klepa_core/instance.py`. Several Klepas can live on one Mac, for example the family's and a test one. A
config's `instance` names one; every launchd label and the program folder are built from it in `instance.py` and
nowhere else (`tests/test_instance_guard.py` keeps it so). A config without a name is the unnamed install and keeps
the names it always had.

**The `klepa` command** (#242; written by `install.sh`'s `write_command`). Each install's program folder holds a small
`sh` script, `klepa`. install.sh writes it on a first install, on an upgrade's `--build-venv` (which gets no
`--instance`: the script finds its install itself) and on a rerun of the same version. At run time it takes its
install from its own folder (`…/Klepa` is the unnamed install, `…/Klepa/<name>` the named one), reads the Python
Core's agent runs from the agent's plist (awk, as install.sh does), else takes the newest `venv-*` (then the legacy
`venv`) whose Python imports `klepa_core`, and `exec`s `python -m klepa_core "$@"`. So it always runs the version
the agent runs, across upgrades and rollbacks (a rolled-back upgrade removes the venv that failed). Core's alerts name it in full: `Locale.command` and
`Locale.config_path`, filled by `load_config` (`instance.command`, `shlex.quote`), go into every text that tells a
person to run something, on its own line; setup's texts get it once the install is chosen. `klepa` is a reserved
instance name.

```mermaid
flowchart LR
    K["…/Klepa/&lt;name&gt;/klepa"] --> F{"its folder"}
    F -->|"…/Klepa"| L0["label klepa.core"]
    F -->|"…/Klepa/name"| L1["label klepa.name.core"]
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
        A2["~/Library/Application Support/Klepa/<br/>python, venv, openclaw, botapi, tessdata<br/>(and uv/, shared by all)"]
        A3["its data_dir, bots, ports"]
    end
    subgraph named["config with instance = &quot;family&quot;"]
        B1["klepa.family.core<br/>klepa.family.watchdog<br/>klepa.family.gateway<br/>klepa.family.botapi"]
        B2["~/Library/Application Support/Klepa/family/<br/>python, venv, openclaw, botapi, tessdata"]
        B3["its data_dir, bots, ports"]
    end
    LA["~/Library/LaunchAgents"] --> A1
    LA --> B1
```

- Core's and the watchdog's agents are written by `service install`; the watchdog gets Core's label as `--label`
  (an agent written before instances has none and watches `klepa.core`).
- The gateway's agent lives in the data folder and is named by `HostLayout.label`.
- `service restart|status|uninstall` act on `--config`'s instance; without it, on the install whose program folder
  holds the running Python, so an install's own command acts on its own install (#488); from any other Python, on the
  unnamed install. They name the install they act on.
- Ports, bots and folders are each config's own. The setup run (below) picks ports no other install's config names
  and refuses a bot token another install or the old Klepa uses.

### Bootstrap and releases

Code: `install.sh`, `.github/workflows/release.yml`. A tag `v<version>` on a commit of main, once the tests pass and `uv.lock` is current, publishes a release with
three assets: the
source tarball (`git archive`), `install.sh` and `SHA256SUMS` over both, also in the release notes. The workflow
refuses a tag whose version differs from `pyproject.toml`, `klepa_core.__version__` or `install.sh`'s
`KLEPA_VERSION`, so a script from release X installs X. `install.sh` (bash 3.2, no `sudo`) gets a pinned uv into
`Klepa/uv/<version>/` (its SHA-256 is in the script), the tarball of its own `v$KLEPA_VERSION` (checked against that
release's `SHA256SUMS`), makes the instance's Python (`--no-bin`: nothing in `~/.local/bin`) and venv, installs `uv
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
    GH-->>GH: klepa-0.2.0.tar.gz, install.sh, SHA256SUMS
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
  now» waits for the next version.
- **The press.** «Upgrade» writes and loads a one-shot launchd agent, `klepa[.<name>].upgrade`. It runs `klepa_core
  upgrade --config C --to X --report` from Core's own python, and its output goes to `logs/upgrade.out.log`. Its plist
  is in `data_dir/launchd/`, never in LaunchAgents: launchd would run it again at every login, a failed upgrade too.
  The job outlives Core, which it stops and replaces. With `--report`, a failure before anything changed is told as
  well, for example the download or the lock.
- **One at a time.** A press while `upgrade.lock` is held starts nothing and says an upgrade is running. A press on
  one offer spends the buttons of every other offer. `service uninstall` boots out the upgrade agent first.
- **Pressed late.** A press for a version that is installed already starts nothing. A press after 14 days only gets
  "button expired". A version offered once is not offered again, even after a rollback: the Mac command (README:
  Upgrading) is the way then, or the next release.

At the Mac, `klepa upgrade (--config C | --instance NAME) [--to X]` does the same. It moves an installed Klepa to
a newer release (the installer design, section 6).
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
- **Rollback.** A gate that does not pass puts the copies back, then the old venv's agents. The `-wal`/`-shm` files
  are removed first, because the new Core may have migrated the schema. Messages that came in meanwhile may be lost,
  and the owner is told so.
- **The report.** The upgrade tells the owner the outcome with the service bot's `sendMessage`, as the watchdog does,
  because Core is stopped or restarting meanwhile. The chat comes from the brief. The steps go to `logs/upgrade.log`.
- **Pruning.** Only the old and the new venv are kept, and the last two copies aside. In the unnamed install's root,
  `PROGRAMS_HOME`, nothing but `venv` and `venv-<d>.<d>.<d>` is touched. Instance names have no dots, so an
  instance's folder never matches.
- **Concurrency.** `upgrade.lock` refuses a second upgrade.

```mermaid
sequenceDiagram
    participant S as service bot (Core)
    participant U as upgrade (old venv, or install.sh's new one)
    participant GH as GitHub release
    participant L as launchd
    participant C as Core (new venv)
    participant O as owner (service bot)
    S->>GH: daily: releases/latest
    S->>O: «Klepa X is out» [Upgrade] [Not now]
    O->>S: Upgrade
    S->>L: load klepa.upgrade (one-shot job)
    L->>U: klepa_core upgrade --to X
    U->>GH: install.sh + SHA256SUMS of vX
    U->>U: install.sh --root R --build-venv → R/venv-X
    U->>L: bootout watchdog, core (wait for core.lock)
    U->>U: copy core.db, inbound.db (+ host state if OpenClaw changed) aside
    U->>L: venv-X python: [host install], service install
    L->>C: start
    C-->>U: brief: core_version X, beat, host RUNNING
    alt gate passed within 10 min
        U->>O: upgrade_done
        U->>U: prune old venvs and copies
    else no gate
        U->>L: bootout; copies back; old venv: [host install], service install
        U->>O: upgrade_rolled_back (version, since when, log)
    end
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
  problem, not a crash (#397).
- `apply.py` makes the reminders, habits and facts once: a reminder carries `move:<job id>` as its run id, a habit is
  found by its person, kind, value and file, a fact already known is "the same"; `move_applied` records what was made.
- `cutover.py` runs the steps (login, preflight, stop_old, archive, apply, token, topics, botapi, start, report;
  the sign-in first, while the old Klepa still answers, #406)
  with a journal a rerun goes on from, and `--back`. The report is an outbound row of the service bot, which Core's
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

Stage 1c puts the agent host behind the gatekeeper. It runs when the config has a `[host]` section ([configuration](configuration.md)). With `gateway = "launchd"`, the default, Core runs its own OpenClaw gateway as well: `klepa host install` puts its runtime in place, and Core starts, checks and watches it.

A member's message, from Telegram to the answer:

```mermaid
sequenceDiagram
    participant P as member (Telegram)
    participant GK as Gatekeeper
    participant Q as host queue + API
    participant G as gateway (OpenClaw)
    participant A as adapter plugin
    participant S as MCP server (mcp.ts)
    participant C as Core (adapter link, tools)
    participant M as model
    participant O as outbox
    P->>GK: message (or files)
    GK->>GK: journal, filter sender, store files, read them
    GK->>Q: queued (the text is built from the journal when polled)
    G->>Q: getUpdates (long poll, through the egress proxy)
    Q-->>G: text-only update, stand-in ids, marks for files (only while RUNNING, heartbeat at most 15 s old)
    G->>A: before_dispatch
    A->>C: dispatch (signed)
    G->>A: before_prompt_build
    A->>C: prompt_built
    C-->>A: Core's instruction, the turn's tools, the failure text
    G->>A: before_agent_run
    A->>C: turn_start (prompt's SHA-256 and length)
    C-->>A: registered, or blocked with the hold text
    G->>M: Core's instruction + the conversation (through the egress proxy)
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
    G->>A: reply_payload_sending (text only, Core's error text)
    A->>C: turn_reply
    G->>Q: sendMessage
    Q->>Q: HTML from an allow-list, links and record ids out
    Q->>O: held durably
    Q-->>G: "sent" (a message id of Core's range, 2^41 and up)
    O->>P: released one chat at a time, while RUNNING and the heartbeat is at most 15 s old
```

**The gatekeeper's API** (`host/api.py`). The host talks to a Telegram-shaped API on `127.0.0.1` with a fake token:
- the fake token holds 256 random bits and is made once per installation in `keys/host-bot.token` (0600). It is a secret of its own and never the real one;
- the methods are an exact allow-list: `getUpdates`, `getMe`, `sendChatAction` and `sendMessage`, plus `deleteWebhook`, `deleteMyCommands` and `setMyCommands`, which are answered here and never passed on;
- `sendMessage` keeps `chat_id`, `text`, `parse_mode` (HTML only) and a reply to an issued message or to the host's own message in the same chat. Everything else is dropped, and link previews are always off. The gateway is set to reply (`channels.telegram.replyToMode` `all` since 1b-7a, `first` before; OpenClaw's own default is off): an answer comes as a reply to the person's message. A turn the gateway queued (a message sent while the model answered the one before) names no target, so when the host names none Core replies the first part of a turn's answer to the person's message that turn answers;
- editing, deleting, pinning, reactions, copies, forwards, files and every other method are refused;
- the `Host` header must be exactly the gatekeeper's address, so no web page can reach the port through DNS rebinding, and what only browsers send is refused: `Origin`, `Sec-Fetch-Site`, `Sec-Fetch-Dest`, `Sec-Fetch-User`. `Sec-Fetch-Mode` alone passes, because Node's fetch, which the host uses, sends it with every request;
- one long poll at a time: a second one gets 409, and the owner gets an alert;
- at most 32 connections at a time, so a local process that holds idle connections can starve the host but never Core;
- the host may write only to a member's private chat with an open conversation: a message it was given and has not answered, or an answer less than ten minutes old. A turn's answer answers its chat's older messages too, but one a live turn of its own answers: the gateway runs a chat's messages in order, so an older one without a turn was joined to this one, or never gets one;
- every call is an event in the log.

**What the host gets** (`host/queue.py`, `host/served.py`, `host/peers.py`):
- members' messages, each chat strictly in order, and only while the host is RUNNING with a heartbeat at most 15 seconds old;
- Core's own update numbering, which never goes back, even after a restore;
- the fields `message_id`, `from`, `chat`, `date` and `text` only. A forwarded message is marked; a reply is served with the chain it replies to; texts sent together are one message (below);
- people by **stand-ins**, never by their Telegram ids: each member's id for the host is derived from the adapter's key and the member's person id, the same on every start, and Core turns it back at the gatekeeper. The gateway's allow-list (`channels.telegram.allowFrom`) holds the stand-ins too, and `host allowed` prints them for a gateway somebody else runs. A new adapter key changes every stand-in. The gateway puts the ids it is given into every prompt it sends the model provider (see [Security model](#security-model)).

A text is built from the inbound journal when the host polls, so no message text lands in `core.db`; to know which message a turn answers, Core keeps the SHA-256 and the length of each served text in memory only. **An attachment** reaches the host as text once it is read (spec 6.1 item 4): a batch of attachments is one message, from its first file's, with the person's caption and then, for each file, a mark naming it and its record id, and what Core read from it, ending with a mark of its own. A transcript comes whole up to 8,000 characters, a document's beginning up to 3,000, and the whole message keeps to 12,000; the mark says how the model reads the rest with `get`. A file that could not be read, is not read, or waits for what the owner installs says so in its mark. The brackets that make a mark (`⟦…⟧`) and their look-alikes (`〚…〛`) are taken out of everything a file or a person wrote: in an attachment's message, in a text message, forwarded or not, and in what `search`, `get` and `send_original` return. A file's name in a mark is one line of at most 80 characters, whatever breaks a line in it, with its quotes replaced. So no text can close a mark, open one or fake a field of one. The delimiters of OpenClaw's runtime-context block (below) are taken out of the same texts. When the batch's images made or joined a draft of a document, a last mark names the draft and its pages (Delivery, below). A document the space had already is in the batch too, with this sending's caption and `kept since <date>` in its mark (#62); a sending, not a record, is given to the host once. **The chat's order:** an attachment waits for its reading, and the chat's later messages wait behind it, so a voice note asking for something and then "cancel" cannot reach the host the other way round; a file whose kind waits for a program does not hold its chat. While an attachment waits for a second try at its download, the chat's later updates wait for it in the journal, in order, and its batch stays open, so an album stays one message. A text whose last pages are blank comes whole. Commands and other updates never reach the host.

**A burst is one message** (`host/queue.py`; the owner, 2026-12-09). A comment sent with forwarded messages reaches
Core as several texts at the same moment. Core holds a member's text for `BURST_SECONDS` (1 s) while more may follow.
It serves the texts of one chat and sender that came within 1 s of each other as one message: the first text's
`message_id`, and the parts in order, each as it is served alone (a reply with its chain), with a blank line between
them. A forwarded part is between Core's marks `⟦forwarded message⟧` and `⟦end of forwarded message⟧`, which no text
can forge, so a forward's own blank lines never pass for the person's words after it. A text joins only if Telegram dated it within a second of the one before, so a
backlog written apart and fetched at once after a stop stays separate. The other parts get `host_message.joined_to`
(schema 28) and are never issued on their own; they are answered with the message they joined.

**Texts sent with a file** (#198). A file's message exists only once the file is downloaded and its batch closes, so
a text sent with it would go first. A text therefore waits while its chat has a file downloading or a batch open
(`ReceiptBatcher.open`, by update id, so a retried download counts once). Texts within a second of the file, before
or after it, join the file's message: it carries the turn once its files are read, with the texts in their place by
order. A text waits for its file, downloaded and read, 60 seconds at most (`FILE_WAIT_SECONDS`); after that it goes on
its own and the file follows when read. Own words in such a message (typed, or the person's own voice note) stay
theirs for memory, a file's text never. The instruction tells the model that the person's words say what to do and the forwards
what it is about. The `plan` tool asks *when*, by day, for a thing without a time of its own. When the person
says a thing was sent or kept and the records do not show it (a file they say they sent is not there), the model
checks, says what the records show and asks for what is missing; it never remembers such a claim (#197). A change of
a fact (a new address against an old document) is still a conflict to ask about.

```mermaid
sequenceDiagram
    participant P as person (Telegram)
    participant Q as host queue (Core)
    participant G as gateway
    P->>Q: «remind me» (10)
    P->>Q: forwarded (11)
    P->>Q: forwarded (12)
    Note over Q: held while the newest is < 1 s old
    G->>Q: getUpdates (re-checked every 0.5 s)
    Q->>G: one message 10: «remind me» + ⟦forwarded⟧ 11 ⟦end⟧ + ⟦forwarded⟧ 12 ⟦end⟧
    Note over Q: 11 and 12: joined_to = 10
    G->>Q: sendMessage: one answer, asking when
```

```mermaid
flowchart LR
    t[text] --> open{a file of the chat<br/>downloading or batched?}
    open -- yes, under 60 s --> wait[wait]
    open -- yes, 60 s passed --> alone
    open -- no --> next{next waiting message:<br/>a file within 1 s?}
    next -- yes --> read{its files read?}
    read -- no, under 60 s --> wait
    read -- no, 60 s passed --> alone
    read -- yes --> one[one message: the file's,<br/>texts in their place]
    next -- no --> alone[the text burst alone]
```

**Replies** (`host/replies.py`; the owner, 2026-12-02; spec 4.5). A person who replies to a message in Telegram, by text or with files, is served with the chain above it. The chain comes first, oldest link first, between Core's marks, which say it is context for the message and never the request. The person's own text follows. Telegram gives one level; Core walks the rest through its own records, each link naming the one it replies to. Each link is looked up in this order:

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

- **Klepa's answers:** a sent answer keeps no text.
  - When the person replies to it directly, its text comes from Telegram's own copy.
  - Deeper in the chain it shows as an answer whose text is not kept, and the chain goes on to the message it answered.
- **Limits:**
  - at most five links;
  - each text at most 300 characters, cleaned so it cannot forge a mark;
  - a cycle or an unknown message ends the chain.
- **What else a link carries:**
  - a quote the person chose follows the first link;
  - a reply to another chat's message reads "a message from another chat".
- **Forgetting:** the gateway's weekly forget of a session (#93) does not cut the chain. The person pointed at it, and everything stays findable through Core (the owner, 2026-12-03). A record that is gone ends the chain, as any unknown message does.
- **Disclosure:** records named in the chain go into the disclosure log as served.

**The host's messages** (`host/outbox.py`, `host/sanitize.py`):
- **Accept and hold.** Every `sendMessage` is written to `outbound` durably before the host hears "sent", under a message id from Core's own range (2^41 and up).
- **Release.** A worker sends the messages one chat at a time, in order, once the gateway has passed the start gate and while the adapter's heartbeat is at most 15 seconds old.
- **Drop.** A message that has not gone out within ten minutes is dropped with the rest of its chat's queue, and the person gets Core's apology. So does a message Telegram refuses, and the owner gets an alert.
- **No links.** The host's HTML is rewritten from an allow-list. Formatting survives, links do not: an anchor becomes its text and its address in a code span, and bare web addresses go into code spans too, so no web address from the host is clickable and a hidden one is always shown. What Telegram would link by itself goes into code spans as well: e-mail addresses, @mentions and names with a top-level part, in any alphabet and also before the full stop that ends a sentence; a file name such as `scan.pdf` too. An address that came in the person's own message stays inactive as well. **No record ids.** A record's id is for Core's tools; the model copies them from Core's marks, so the host's text loses every one (found in the live run of 2b-2).
- **No text kept.** A finished send keeps no text, and a snapshot never holds one that waits. It keeps only the Telegram id of the message it answered, so the reply chain can go on through it (the owner, 2026-12-02: option A), and Core's own buttons under it, which a press greys (#183).

**The adapter link** (`host/adapter.py`, `host/turns.py`). The adapter plugin talks to Core over a Unix socket, 0600 in a 0700 directory:
- every message is HMAC-SHA256 signed over its exact bytes with `keys/adapter.key` and carries `(boot_id, seq)`. Core's answers are signed too. A message without the right signature changes nothing;
- `heartbeat`, every 5 seconds, carries the policy the host runs with, the plugin's hash, its registrations, the model and the runtime;
- `dispatch` comes from `before_dispatch`; every issued message goes on to a turn;
- `prompt_built` comes from `before_prompt_build`. Core answers with its instruction, the tools the turn may use (none for the probes) and the text a person reads when the model fails;
- `turn_start` comes from `before_agent_run`. A turn is registered only when it answers an issued message from that sender in that chat, and only after `before_prompt_build` ran for that run, so the prompt carries Core's instruction. The turn takes the first waiting message whose text its prompt is; else the last of a long text's fragments its prompt joins (the gateway joins a text of 4000 characters or more with the message of the next id, as Telegram's pieces of one long text, so a long attachment and the person's next message are one turn: found in the live run of 2c-1); else, and for a message served before Core restarted, the oldest. A registered turn reaches the model; in HOLD and STOPPED it is blocked with the hold text. A message is taken only by a live turn of the same boot: after a crash, the new process's run of the turn takes it (scenario 32);
- `turn_reply` reports how a turn that reached the model replied: with the model's answer, or with OpenClaw's report of the model's error;
- `GET /v1/tools` and `POST /v1/tool` serve the MCP server of the adapter's package, which has no key: a call's authority is the signature inside it (see [Core's tools](#cores-tools)).

**The adapter plugin** (`host/openclaw/adapter/index.ts`: TypeScript that OpenClaw and Node run without a build step):
- it registers `before_dispatch`, `before_prompt_build`, `before_agent_run`, `before_tool_call`, `reply_payload_sending` and `message_sending`, and a background service that sends the heartbeat;
- without Core it claims nothing in `before_dispatch`, and `before_agent_run`, a gate that OpenClaw fails closed, blocks the turn; `before_agent_run` reports the SHA-256 of the run's prompt and its length in UTF-16 units to Core, never its text;
- `before_prompt_build` gives the gateway Core's instruction as the whole system prompt (`systemPrompt`), so none of OpenClaw's own prompt reaches the model: not its runtime line with the Mac's computer name, not the workspace and documentation paths with the account name (the canary test of stage 2b-2). The one line of it the model needs went with it: the gateway adds runtime context, notes on the session so far and the date and zone: until OpenClaw 2026.9 a block inside a person's message (`<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>` … `<<<END_OPENCLAW_INTERNAL_CONTEXT>>>`), since 2026.10 a message of its own next to it (`OpenClaw runtime context:` … `End OpenClaw runtime context.`; after it until 2026.12, before it since). Core's instruction says what both are, that the person's message next to it is the request, and never to mention it (found in the live run), and no served text may hold any of these delimiters; it also narrows the turn's tools to Core's. Since OpenClaw 2026.12 (#485) the gateway keeps the prompt stable for its cache: the model sees all of Core's tools every turn, and a call outside the turn's list is refused, by OpenClaw and by the adapter's `before_tool_call`; and a changed instruction keeps its first version as the system prompt, its changed sections coming as a message that starts `System prompt update.`, which Core's instruction names and no served text may hold;
- `before_tool_call` signs every call of Core's tools, overwriting a `_klepa` field the model wrote, and blocks every other tool and every call without a run id (Core then checks that the run's turn is registered and live);
- `message_sending` cancels OpenClaw's own notices after a gateway restart: since OpenClaw 2026.12 "The Gateway restarted, but this run could not resume…", "I couldn't deliver my reply…" and "Follow-up completed, but OpenClaw could not deliver it…". It matches their exact text, which a live test checks against the pinned OpenClaw. Core says what the person reads. A notice Core took for the answer would mark the person's message answered, and Core would then refuse the recovered turn that really answers it. That was found running the live suite on four workers (2026-12-05).
- `reply_payload_sending` sends a reply as text: media are dropped, so a `MEDIA:` line cannot make OpenClaw lose the whole reply; OpenClaw's English report of a model error, which it sends whatever `errorPolicy` says, becomes Core's text in the installation's language; and a blocked turn's text loses OpenClaw's "Your message could not be sent" wrapper. For a turn that reached the model it reports to Core how the turn replied, with the failure's kind from OpenClaw's fixed copy: `auth` (log in again), `billing` (the account's credit), `context` (the conversation is too long for the model), `storage` (the gateway cannot save it), `model` (not found), `rate_limit`, `timeout`, `provider`, else `other`;
- `mcp.ts` is the package's MCP server, which OpenClaw runs with the engine's own Node: it lists Core's tools and passes each call to Core over the socket, holding no key;
- it reaches Core over a raw Unix socket. OpenClaw routes every `node:http` and `fetch` request of its process through the egress proxy, even one that names a socket path; raw sockets are outside that routing;
- one boot is one gateway process. OpenClaw registers the plugin more than once in a process: a "full" registration runs `before_dispatch` and the service, a "discovery" one runs the turn hooks. So the boot id and the sequence live on the process;
- the heartbeat reports the plugin's own SHA-256, the values of the reference keys as the running gateway holds them, the model, the runtime and OpenClaw's version; a release other than the one the adapter was proven with fails the check. The plugin never logs what people wrote.

**Core's own gateway** (`host/runtime.py`, `host/reference.py`, `host/gateway.py`, `host/install.py`, D30):
- **Runtime.** A pinned Node from nodejs.org, checked against the SHA-256 in the code before it is unpacked, and OpenClaw 2026.12.16 (its stable line in December 2026, #485; Node 24.24.0, the line's December security release) from npm with the lockfile that ships with Core; npm runs no install scripts. Both live in Klepa's program folder (`host.runtime_dir`), each version and each lockfile in a folder of its own, so a new one never rebuilds what a running gateway uses; Node is for Macs with Apple silicon. The `klepa-openclaw` wrapper there runs OpenClaw as the engine does, from an empty environment and with the gateway's own HOME.
- **Reference configuration.** Core writes the gateway's `openclaw.json` from a table of exact values (spec 7.1): loopback only, no live reload, no terminal, no Control UI, no silent device pairing, no mDNS; only Telegram, the model's provider and the adapter, and no memory plugin but, in channel mode, memory-core on the members' agents (#494; "Each member's own memory"); Core's tools only, by exact name, through the adapter's MCP server and never through `/tools/invoke`, each shown to the model by its name (OpenClaw's Tool Search and Code Mode off: they would put `tool_search`, `tool_describe` and `dispatch_action`, or a JavaScript surface, in front of them); none of OpenClaw's own persona files or first-run ritual in the prompt (Core also deletes a `BOOTSTRAP.md` an earlier OpenClaw left in the workspace), no internal hooks, no ACP; no commands, no scheduled jobs, no statistics, no updates (and since OpenClaw 2026.12 none of its `gateway`, `message` and `presence` tools: the first would update, restart and clean up OpenClaw behind Core's back, the second send and act in chats past Core, the third reports paired devices Klepa has none of; how to adopt them is #494); every HTTP request through the egress proxy; one model on the built-in runtime; a time zone of the family's offset that names no place (`+01:00`, shown as GMT+1), because OpenClaw sends the zone's name with every turn and `Area/City` says where the family lives; when the offset changes at the start or end of summer time, Core stops cleanly and launchd starts it again (exit code 75), so the gateway gets the new one. OpenClaw's transcript cold storage is off (`session.maintenance.coldStorage.enabled`, #517): its 2026.12.16 worker builds its own environment without `OPENCLAW_SUPERVISOR_MODE`, so under Core's ownership every pass failed; transcripts stay in the agents' stores until OpenClaw passes the mode on (#534). OpenClaw cannot write the file (`OPENCLAW_CONFIG_READONLY`), and a heartbeat that reports another value stops the gateway.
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
- **Start.** Core writes the gateway's files and keeps a digest of what it loaded: config, adapter, plist and Core's tools. The tools are in it since 2026-12-11 (#212): the gateway asks the adapter's MCP server for them once, at its own start, and validates every call against that list, so an upgrade that changed a tool's fields but no gateway file had left the old gateway refusing calls by the old fields. A gateway whose files and Core's tools still match the digest keeps running across a restart of Core; files that changed since, whoever wrote them, are validated by OpenClaw and loaded. The gateway is ready when `/startupz` says started, `/readyz` says ready, its log since this start shows no refusal of the adapter's hooks, and a model token is stored. Since OpenClaw 2026.10 nothing may read its state while a gateway owns it, so Core looks for the token before it loads the gateway, and while one runs "cannot tell" is not "missing".
- **Watch.** A gateway that exits by itself, or is unloaded behind Core's back, is started again with an alert; the third time in ten minutes Core stops it instead. A new gateway process, after a crash too, passes the start gate before it gets messages. An answer from launchd that Core cannot read changes nothing. After a failed check Core stops the gateway, and it stays down until Resume or until Core itself starts again.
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
        C->>C: the gate's 30 s wait for a heartbeat runs out
        C->>K: mark says "stopped" (read once, honoured within 120 s of the end of login)
        C->>L: bootstrap, then the start gate (probe up to 150 s)
    end
```

The mark counts from the end of login, however long its retries took. One older than 120 seconds explains nothing: Core then stops the gateway with an alert, as for any failed gate.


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
    RUNNING --> STOPPED: heartbeat no longer matches, or 3 exits in 10 min
    HOLD --> RUNNING: heartbeat of the gated boot again
    HOLD --> STARTING: heartbeat of another boot
    HOLD --> STARTING: gateway exited, or host login (not while paused)
    HOLD --> STARTING: owner's Resume
    HOLD --> STOPPED: heartbeat no longer matches, or 3 exits in 10 min
    STOPPED --> STARTING: owner's Resume, or a boot other than the failed one
```

Why a gate or a start fails (the reason the owner's alert names): `no_heartbeat` or `heartbeat:<key>` (no full heartbeat within 30 s, or one whose policy differs from Core's); `startupz`, `readyz`, the adapter's hooks refused in the log, or no model token stored; `probe` (the hook probe did not come back); `model_auth`; `model_silent`; `start: <why>` (Core would not or could not load the gateway: OpenClaw not installed, its state not migrated, no model token, launchd refused the bootstrap five times).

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
    G-->>C: full heartbeat (policy, plugin hash, hooks), within 30 s
    C->>G: /startupz, /readyz (up to 60 s), no hook refusal in the log since start, model token stored
    C->>G: probe 1 (a peer no member has)
    G-->>C: before_prompt_build, before_agent_run
    C-->>G: blocked on purpose
    G-->>C: block written to the probe chat (within 60 s, 150 s after an exit, a new boot or process, or login)
    C->>G: probe 2, to the model
    G->>M: one real call through the egress proxy
    M-->>G: answer or error
    G-->>C: turn_reply (ok, or the error's kind), within 150 s
    alt ok
        C->>C: RUNNING
    else auth
        C->>C: STOPPED, owner told to log in again
    else silent after one more try (30 s later)
        C->>C: STOPPED
    else other error after one more try
        C->>C: RUNNING, one alert: people get Core's apology until the provider answers
    end
```
- **STARTING.** The gateway runs but gets no messages and sends nothing until it passes the start gate: a full heartbeat within 30 seconds, the gateway ready, and two probes. The probes are synthetic messages from a peer that no member has. For the first, the adapter must report `before_prompt_build` and `before_agent_run`, and the host must then write the block to the probe's chat: the turn ended there, without the model. Hooks without `allowConversationAccess` never report, so such a host never gets messages. The second probe goes to the model, through the egress proxy. A token the model refuses stops the gateway at once, and the owner is told to log in again and press Resume, before a person's question meets it. OpenClaw itself retries a busy provider for about 80 seconds within a turn, so the probe waits up to 150 seconds, and a model that erred otherwise or stayed silent is asked once more after 30 seconds. If it still errs, the host runs anyway and the owner gets one alert: people get Core's apology for each message until the provider answers again, without waiting for anyone. If it stays silent, the gateway stops, because a person would meet silence.
- **RUNNING.** The host gets messages. A new `boot_id`, or a new gateway process that Core sees in launchd before its first heartbeat, means the gateway restarted; it passes the gate again, without alerts. A gateway that replaces a killed one holds the probe chat for about a minute while the dead process's lease on its interrupted send runs out, so the first probe of such a gateway waits up to 150 seconds; a first start waits 60.
- **HOLD.** Three minutes without a heartbeat, or the owner's Pause. The host gets no new messages, its sends are held, turns are blocked, and people get a fixed reply: once for what waits in a chat, again only when a new message comes, and at most once per ten minutes per chat (#418). Core keeps receiving files. A turn already running refuses every tool call ("Klepa is paused"), so nothing it asked for goes out.
- **STOPPED.** A failed check: the start gate, or a heartbeat that stops matching. For people it looks like HOLD.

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
- **When it works,** the owner gets `repair_done` with the reason the gateway had failed.
- **Each failure's delay counts from when that failure began.**
- **After a give-up,** a gateway that works again on its own re-arms repair. If the attempts of the last six hours
  are still spent, the owner hears `repair_gave_up` again instead of nothing.
- **Not repaired:**
  - a gateway somebody else runs (`external`);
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

### Channel mode (v3)

In v3, OpenClaw polls the family bot itself, through the local Bot API server, and the Klepa plugin hands everything
to Core. The switch was `[host] mode`; since #442 `"channel"` is the only mode, and the config must say so (the v2
`"fake_api"`, everything above, is refused and its code goes in #442's later PRs). `"channel"` needs Core's own gateway (`gateway = "launchd"`) and the family bot on the own Bot API server
(no preview flag since 1b-6). The one-bot service works in it: the System topic comes through the plugin (1b-3). In channel mode:

- **Who polls.** Core never polls the family bot while OpenClaw may, since two pollers on one token conflict. The one
  exception is the System tab's peek in one-bot mode (#322, below), which runs only while the channel is closed for
  sure, and never confirms an update.
- **The token file.** OpenClaw reads the family bot's real token from `keys/channel-bot.token`. With the file missing,
  its Telegram channel stays stopped while the gateway runs. Only Core writes the file.
- **The background reader.** It runs, but no fake chat serves its units: Core starts each one as a job of the
  `agent` RPC (1b-4, below).
- **The agent RPC without a command line (#310, #337).** Core's replays and jobs call the gateway's `agent` method
  with a person's words. `openclaw gateway call` takes its params only as `--params <json>`, which `ps` shows to
  every local user of the Mac. So Core runs `host/openclaw/gateway-call.mjs` with the pinned Node instead: it reads
  `{method, params, timeoutMs}` from stdin and calls `callGatewayFromCli` from OpenClaw's public plugin SDK
  (`openclaw/plugin-sdk/gateway-runtime`), the function the CLI itself calls (`runtime.gateway_call`). What the SDK
  prints goes to stderr; the answer is stdout's last line, and the script exits once it is written. Calls that
  carry no person's words (channel start/stop/status, `sessions.list`, `models.authStatus`) stay on the CLI.
- **Whose a replayed turn is (#577).** The gateway runs an `agent` RPC as its operator.
  - The model therefore sees the sender of every `replay-` run as `gateway-owner`, with `senderIsOwner: false`. Such runs are a quick answer pressed, a message no run answered, a file batch, and a quoted text (#550).
  - OpenClaw 2026.12.16 drops `extraSystemPrompt` and `inputProvenance.sourcePromptPrefix` from such a call; a live test showed it.
  - So the adapter adds a line of Core's own to the turn's instruction for a `replay-` run: the message was sent by the person of this chat. A tap is their own answer, and what they forwarded is still data. Seen in the family on 2026-12-20, the model otherwise told the person that someone else had to confirm.

```mermaid
flowchart LR
    C[Core: replay or job] -->|"argv: node gateway-call.mjs &lt;openclaw dir&gt;"| N[Node]
    C -->|"stdin: {method: agent, params, timeoutMs}"| N
    N -->|callGatewayFromCli| G[OpenClaw gateway]
    G -->|answer JSON| N -->|stdout| C
```

- **The cloud fallback.** The watch of the own Bot API server never moves the bot to the cloud, because OpenClaw's
  `apiRoot` is fixed in its config. A dead server is told to the owner instead.
- **Readiness.** It is `/startupz` and the hooks. OpenClaw's `/readyz` waits for the channel, which starts only
  after the gate.
- **Closing.** A stop counts as done once `channels.status` shows it, or once the gateway process the channel ran in
  is gone, since the token lived only in its memory. Core closes the channel when it stops itself, too.
- **Failures.** A channel that will not start is tried again after 10 s and 20 s. On the third failure the host
  stops with an alert, and repair takes over. Three losses of a running channel within 10 minutes do the same.
- **The start gate's probes.** They are `agent` RPC runs (`deliver: false`), each on a session of its own that is
  deleted afterwards:
  - the hook probe, on `agent:main:klepa-probe:<random>`, which the adapter blocks;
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
    P->>C: heartbeat (signed, every 5 s)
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
    C->>G: channels.stop, then channels.status ≤ 10 s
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
- **The sign-in.** The gate's model probe runs on the first member's agent, so a start (an upgrade among them) passes
  only if a member's turn can reach the model with the inherited sign-in.
- **The upgrade.** Nothing in `core.db` stores a session key (a test keeps it so): each is built from a chat and an
  agent. Once members have agents, Core deletes the sessions of people's chats left on `main`, and of reminder words
  that ran there just before the upgrade (`agent:main:klepa-say:`), once, as soon as the
  gateway runs (`MainPrune`, marked `main_sessions_pruned`); main's session of a member's chat is refused from then on.

| Session | Key |
|---|---|
| A member's chat, or a topic of it | `agent:m<k>:telegram:direct:<chat>`, `…:thread:<chat>:<topic>` |
| A reminder's words | `agent:m<k>:klepa-say:<host message>`: the recipient's agent |
| A reader's background job | `agent:main:klepa-job:<host message>` |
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
memory-core runs on the members' agents: before a session is compacted, OpenClaw's memory flush writes what is worth
keeping into the agent's `memory/YYYY-MM-DD.md`, and a later turn of the same member finds it with `memory_search`.
Core's own memory (the facts and habits below, under "Memory") stays Core's; this is OpenClaw's, kept per member.

- **Run kinds.** Core tells each run's kind from what OpenClaw's hooks say of it, and gives each its own tools:

| Kind | Told by | Tools beside Core's own | Sends |
|---|---|---|---|
| A member's turn (with Core's replays and reminder words) | a session on `m<k>` | `memory_search`, `memory_get`, Workshop `list`/`view` | its reply, as before |
| The memory flush | `agent:m<k>:internal-session-effects:…`, trigger `memory` or none | `read`, `write`: only `memory/*.md` | nothing |
| The Workshop review | run id `skill-workshop-review:…` (or its session) | Workshop `list`, `view`, `draft` | nothing |
| Core's own | anything on `main` | none of these | its jobs' |
| The gate's probes | the supervisor's keys | none | nothing |
| Any other internal run | an internal session with another trigger | none: refused quietly | nothing |

- **The flush and the review run with no person.** An internal session is read at the key's third segment, as
  OpenClaw reads it, and is never a person's turn. Core admits a flush and a review as internal (`internal_run`, `internal_run_ended`):
  no ledger row, though a review inherits the chat it reviews; the plugin cancels any reply of theirs. One on `main`,
  or on an agent of no stored member, is refused quietly (`internal_run_refused`): neither has a member's memory or
  Workshop. A hold (an upgrade's drain, a pause) does not stop a flush or a review: they send nothing, and OpenClaw
  runs the flush ahead of the member's turn and takes a refused one as done, so the cycle's notes would be lost. An
  upgrade's restart may cut one; OpenClaw retries the flush on the next turn (the drain does not wait for it, #530). OpenClaw runs the flush under the
  session's own prompt (live, G8): Core's instruction, then the member's memory part, which says what a flush message
  is; its task is the run's message. `before_prompt_build` names no trigger, so the internal session alone tells it.
- **The tool gate.** OpenClaw 2026.12 shows every tool on every turn. The plugin's `before_tool_call` refuses any tool
  outside the run's list from Core, and a file tool's path outside the member's notes: `write` and `apply_patch` only
  `memory/*.md`, `edit` also `MEMORY.md`, no `..`. `memory_search` and `memory_get` always get `corpus: "memory"`,
  set by the hook whatever the model named: with none, OpenClaw would search every source it indexes, sessions or a
  wiki should one be turned on (#518).
- **The memory part.** A member's turn, and their reminder words, get it after Core's instruction, which stays first and
  unchanged: a hint to look first, with `klepa__recall` and `memory_search`, before a practical answer that may touch
  what the member said earlier (#525: a locked-out question was answered with no look, though the spare key's place
  was remembered; Core's instruction has no room left for it), that earlier notes are found with `memory_search`, the
  agent's `MEMORY.md` if any (a link is not followed), and their learned skills newest first; at most 2,000
  characters, whole lines.
- **What OpenClaw stores is masked.** `before_message_write` masks a person's message and every other message before
  OpenClaw stores it, but the model's own (it wrote that from masked input, and a changed word in its signed thinking
  would break the replay), and `tool_result_persist` masks Core's tool results; their `content`, `details` and
  `errorMessage` are masked, their role and ids stay. Without the mask table, or for a message of no known shape,
  nothing is stored raw: a write is blocked, a tool result held (#518). Two things stay outside the hooks: the routing
  fields OpenClaw keeps beside a message (`__openclaw.senderId`, `requesterOrigin`, `idempotencyKey`,
  `openclawDeliveryMirror`, ruled acceptable on #518: they never reach the model) and the per-turn runtime-context
  block, which OpenClaw stores past every hook (#524); both stay on this Mac, and requests to the model are masked. Neither hook throws (OpenClaw would store the
  original). Core's gate requires both hooks. So transcripts, the session corpus the search indexes, and the notes hold
  stand-ins only.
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
  K -->|flush| FL[session's prompt, task as message<br/>read, write: memory/*.md only]
  K -->|review| RV[Workshop list, view, draft]
  MT --> G{plugin: before_tool_call}
  FL --> G
  RV --> G
  G -->|in the run's list and path| T[tool runs]
  G -->|anything else| X[refused]
  FL -. reply .-> C[cancelled: an internal run sends nothing]
  RV -. reply .-> C
```

```mermaid
flowchart LR
  M[a message, a tool result] --> W{before_message_write<br/>tool_result_persist}
  W -->|mask table| S[stand-ins only] --> DB[(the agent's transcript<br/>and session corpus)]
  W -->|no table yet| B[blocked, or held]
  DB --> Q[memory_search]
  N[flush: write memory/*.md<br/>from masked context] --> F[(workspace-m&lt;k&gt;/memory)] --> Q
  Q --> E{memory.search.provider}
  E -->|local| L[llama-server on loopback]
  E -->|none| KW[keyword index]
```

#### A person's message in channel mode

OpenClaw reads the message, and Core learns of it only from the plugin's `before_dispatch`:

- **The facts.** `message_received` comes first, and the plugin keeps what only it carries: the topic, Telegram's
  `update_id`, and the files OpenClaw saved (path, type, kind). `before_dispatch` sends Core the sender, the chat, the message id,
  the text, the date and those kept facts over the signed socket.
- **The gatekeeper.** Core rebuilds the update Telegram sent, journals it, and runs its own gatekeeper on it, so
  members, strangers, commands, unknown topics and the cancel word keep their rules. Core answers what it handles
  itself, and `before_dispatch` then claims the message: no run starts. A message with files is Core's (1b-5,
  "Files in channel mode" below); a sticker is answered "unsupported".
- **The ledger row.** A member's text is a `host_message`, one per (chat, message id). Core marks it handed over and
  keeps its text's SHA-256. OpenClaw joins texts that come close together into one run. The joined run's message
  id is the last one, so it is one row.
- **The run.** OpenClaw's session is the sender's own chat or one of its topics. `before_agent_run` passes a run of
  that session that claims an open row: the one whose text its prompt is, else the newest. After a Core restart the
  digest of an open row's text comes back from the journal, so a run never takes an older row only because Core
  forgot it. Channel turns get all of Core's tools, `offer_answers` too: Core puts its buttons on OpenClaw's sent
  answer (1b-8, below).
- **Forwarded text.** The plugin's `llm_input` sees OpenClaw's "forwarded" context. It signs `forwarded` into the
  stamp of the run's tool calls, and Core marks the row forwarded before the tool runs. The plugin also says
  `forwarded` in the run's `turn_reply` and `turn_end`, so a forward the run made no tool call for still counts for
  the runs after it. A forwarded text is never the person's own words.
- **Closing.** OpenClaw sends the answer itself. Its `turn_reply`, the failure text included, closes the row and the
  parts joined to it. So does `agent_end` with success and no reply. A blocked run leaves the row open and is ended
  (`ended_at`), so its row is recovery's. `agent_end` comes *before* the reply is sent, so a send that then fails
  (the plugin's `message_sent` with `success: false`, as `turn_sent`) reopens the rows that run closed. The run keeps
  the failure, so its reply or end coming in later closes nothing and never counts as a success. OpenClaw's Telegram
  reply path names no run: the plugin finds the run whose reply in the same chat held the failed text (the text the
  person is sent, Core's failure text included), among the gateway's last 50 replies of the last ten minutes, kept
  in memory only. A failed send that was no run's reply (a hold notice) reopens nothing.
- **A miss.** A row still open ten minutes on, with no run alive, is told to the person once, under their message and
  in its tab (`message_lost`, which quotes none of it), and marked `missed_at`. No run claims it after that, and a
  replay of it is handled. Rows older than a day, or whose run finished, are never told: v2's old messages stay
  quiet at the switchover. The owner hears of it from the silence alert. Time with the
  gateway down or the Mac asleep does not count. A replayed row has ten minutes more from its replay.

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

#### Recovery in channel mode

Code: `klepa_core/host/replay.py`, the plugin's `Retries` and `Spool`. What OpenClaw lost, Core answers once:

- **Nothing Core must hear is dropped.** The plugin signs a run's `turn_reply`, `turn_end` and `turn_sent` once and
  sends the same bytes again every 2 s until Core answers 200, or 409 `repeat` for that seq, which means Core has it
  (409 `stale`, too far behind or of a replaced boot, was never taken). It keeps
  at most 100, each for 10 minutes; after that the ledger tells the person.
- **The spool.** A `dispatch` Core does not answer (down, crashed, too slow) is written to
  `data/spool/<chat>-<message id>.json` (0600, a temporary name, then a rename), one file per message. The gate then
  refuses the turn, because Core has no row for it. The plugin pushes up to 10 entries as `spooled` after every call
  that goes through, the heartbeat included. Core also reads the folder every 5 s. Either way the entry goes through
  the channel intake like any message and is deleted, so one message is one row. A row a run already claimed is left
  to that run. An entry Core cannot take holds no other (#307): the drain goes on with the next one. One the intake
  raises on is tried again on the next reads, and is put aside only after three tries over a minute, so a busy
  database loses nothing; one that is not a message is put aside at once. Put aside, it is renamed
  `<chat>-<message id>.held` (kept for a look, never read again), its person gets the ledger's `message_lost` ("send
  it again", in its topic, with the ledger's key `lost:<chat>:<message id>`, so never both notes), and the owner the
  `spool_held` alert, at most once an hour (#371). An entry the plugin's push took meanwhile is Core's: nobody is told.
- **What the person reads of a spooled message (#293, #297).** For each message the spool kept (one it could not name
  is not kept, and gets no mark), the plugin marks its session, once per message id, for ten minutes. Each of that
  session's next turns takes one mark and says `spooled: true`. A turn refused for want of its row
  (`no_issued_message`, `prompt_unmatched`, `no_prompt_build`) then gets Core's `spooled` text ("I saved your message
  and will answer as soon as I can"), not `turn_failed`, and raises no alert: the replay answers it. Any other
  refusal of it gets the failure text. With Core down at the turn, the plugin shows the `spooled_text` of Core's last heartbeat answer instead
  of its own "Klepa Core did not answer". Any other refused turn of a person's message gets `turn_failed`, which says
  the owner knows, and raises `host_turn_refused` for the owner (hourly). The owner's own failure text,
  `turn_failed_owner`, points to the System message instead (#334). The plugin keeps each run's failure text by its
  run id, so two people's overlapping turns never read each other's. A turn's end and its reply both close its row,
  in either order; `turn_closed` is logged once, by the first: `ended` from the end (which cannot know whether a reply
  follows), `replied` or `error` from the reply.
- **A cut turn.** When the gateway dies mid-turn, OpenClaw resumes the turn itself after its restart. The resumed
  run's id is the Telegram id of the message, its prompt is OpenClaw's fixed "[System] Your previous turn was
  interrupted" text, and `inputProvenance.sourceTool` is `main_session_restart_recovery`. The plugin says `resumed`.
  Core lets such a run claim only the open row of that chat with that message id. OpenClaw gives some resumes a new
  id; such a run claims the session's one open row whose run died with an older gateway. Any other resume is blocked
  with the hold text, since the replay answers its message. The resumed reply often goes out before the channel is
  open again and is never sent, which reopens the row.
- **The replay.** Core replays a row once (`replayed_at`), through the gateway's `agent` RPC: the journaled text, on
  the person's own session (with the topic), `deliver: true`, run id and idempotency key `replay-<row id>`. Core
  registers that run on the row first, so nothing else claims the row, and the run is admitted without a sender
  (in a topic the RPC's hooks name no chat either: Core takes both from its registration, and the session must still
  be that person's). A
  row is marked forwarded first unless Core heard from the model of a run of it (its reply, or a tool call, which
  carry the plugin's forwarded mark; `host_run.reached_model_at`): a run blocked, never run, or killed before saying
  anything leaves its framing unknown, and a forward is never taken for the person's own words. Each row is checked
  again right before its replay, since an earlier replay's call may have let a run take it; a replay of a row told
  lost meanwhile is refused. This
  happens only while the gateway runs with its channel open, for an open text row under ten minutes old with no live
  run of the current gateway, when:
  - a run of it ended without an answer the person got (blocked, or its reply never sent);
  - it came back from the spool and no run of it came within 15 s, and no run of that chat is live or ended in the
    last 15 s (OpenClaw queues a person's next run behind their running one);
  - its run died with an older gateway, and two minutes have passed since this gateway was ready, OpenClaw's own
    resume window.

  A row with no run that was never spooled is never replayed. OpenClaw may still hold it behind the same person's
  long turn, and a second run of it would show a refusal. A run whose prompt is no row's text, and no longer than
  them, is another message's (one whose dispatch Core missed): it is refused, not given the newest row, and a
  spooled row is never a stranger's newest.
- **A tombstoned session.** OpenClaw gives up a resumed turn after three failed tries and then only sends reminders,
  which the plugin cancels. A miss whose run died with the gateway resets that session (`sessions.reset`), and the
  person is told `conversation_reset` instead of `message_lost`.
- **Writes happen once per message.** A second run of a message (a resume or a replay) has new run and call ids. When
  it repeats a write tool with the same arguments (`remember`, `plan`, `done`, `drop`, `matter`, `send_original`,
  `make_pdf`, and the rest of `ONCE_PER_MESSAGE`), it gets the first run's answer and nothing is written
  (`host_tool_effect`). Within one attempt of a run a call may still undo another and be made again; OpenClaw's
  retries of a resume, under the same run id, are other attempts.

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
    participant L as launchd
    participant G as OpenClaw gateway
    participant P as Klepa plugin
    participant C as Core
    G->>P: a member's turn (run X claims row R)
    Note over G: SIGKILL mid-turn
    L->>G: a new gateway (new plugin boot)
    G->>P: resumed run "<message id>" (sourceTool: restart recovery)
    P->>C: prompt_built, turn_start (resumed) → claims R by its message id
    G->>P: agent_end, then message_sent success:false (channel not open yet)
    P->>C: turn_end (closes R), turn_sent failed → R reopened
    C->>C: the gate passes, the channel opens
    C->>G: replay of R (agent RPC, deliver) → one answer
    Note over C: no resume within 2 min of the gateway's readiness:<br/>R is replayed all the same
    Note over C: a miss of a dead run's row: sessions.reset,<br/>conversation_reset to the person
```

#### Presses and the System tab in channel mode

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
  RUNNING or paused by the owner, so Resume reaches Core through it. Paused, a member's text gets its ledger row and
  the hold reply, starts no turn, and is marked spooled. Resume stamps such rows again, and the replay answers them:
  its ten minutes run from when Core got a message back (the spool, or Resume), not from the message.
- **The System tab has two walls.** The intake takes a message's topic from the plugin, or, for a topic Klepa made,
  from OpenClaw's session key when the plugin lost it, so the gatekeeper routes the tab's text to the service part.
  Behind it, the gate refuses a run on the session of any topic Klepa made for something but the conversation
  (`topic`). A thread Klepa does not know may be a plain reply's: OpenClaw makes a thread session of any
  `message_thread_id` in a private chat.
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
  in channel mode a reply's buttons (`buttons`, `interactive`, `presentation`, `channelData.telegram`) are dropped:
  only Core's outbox sends buttons.
- **No press reaches the model.** The heartbeat lists `interactive:klepa` once OpenClaw took the press handler, and
  Core's gate wants it. Without the handler OpenClaw would make a `klepa:` press the text `callback_data: klepa:<id>`:
  `before_dispatch` takes that as a press too.
- **The toast.** OpenClaw answers the callback before any handler runs, and Telegram takes one answer per callback.
  So in channel mode Core answers no callback (#319). A press that is no good (expired, used, unknown) is told as a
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
  (`service_peek_full` is logged); and the peek asks only for messages and presses, which for that call narrows the
  kinds Telegram keeps (OpenClaw names its own on every poll).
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

#### Background work in channel mode

Code: `klepa_core/host/jobs.py` (`JobLauncher`), `turns.py` (`job_person`), `sessions.py` (`delete_jobs`). A page's
reading, a record's extraction, its filing (bills PR 2a, Filing documents below), a week or month summary and a morning's
bill nudge (bills PR 2b, Bill nudges below) are the reader's units, as in fake_api mode.
They are queued, issued one at a time, and given the same instruction and tools. Only the way a unit reaches
OpenClaw differs:

- **The launch.** The reader issues the unit's message (kind `reading`) to the reader peer of its space. Core then
  registers the run `job-<message id>` on the gateway's boot and calls `agent` with the unit's text, the session
  `agent:main:klepa-job:<message id>`, `deliver: false` and that run id as the idempotency key. A refused call ends
  the run and logs `job_launch_failed` with the error's kind only. Such a failure counts apart from the model's
  attempts: the reader backs off (1, 5, then 30 minutes), and after five it holds the unit; a held reading alerts.
- **Whose run it is.** A job's hooks name no chat and no sender. Core takes them from its registration, and only on
  the job's own session: a `job-` run on another session, or one Core never registered, is refused. The run gets
  the unit's instruction and tools; a person's session never gets them.
- **A gateway that refuses jobs.** After a refused launch every unit waits: 1, 5, then 30 minutes for refusals in a
  row. On the third the owner gets `jobs_not_starting`. A launch whose call failed though the job ran (the CLI gave
  up on the answer) is settled by what the job did.
- **The end.** With `deliver: false` OpenClaw sends nothing, so no reply hook runs. The run's `agent_end` is its
  reply: `turn_end` carries success, or the error's kind (`rate_limit`, `auth`, ...), never its text. OpenClaw's
  `agent_end` says success for a run whose provider call failed, so the plugin reads the failure from the run's last
  assistant message (its error starts with the HTTP status). The reader settles the unit by it, as by a reply in
  fake_api mode: a busy provider or an expired login backs off, and is no attempt.
- **A clean session each time.** Once a unit is settled, before anything else is issued, every
  `agent:main:klepa-job:` session is deleted with its transcript (`sessions.delete`, no reset, which would make it again), so no unit sees an earlier
  one's record.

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
    C-->>P: the unit's instruction and tools; pass
    G->>P: tool calls (signed)
    P->>C: Core's tools: save_text, remember, write_week, a filing's six
    G->>P: agent_end
    P->>C: turn_end {success, error_kind}
    C->>R: on_reply: the unit is settled
    Note over G: deliver false: nothing reaches Telegram
    R->>C: once it is settled: delete every klepa-job session
```

#### Files in channel mode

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
  message names it. OpenClaw 2026.10.33 had no setting that turns this off, and 2026.12.16 has none either. Each refresh after the 5-minute cache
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
  is no caption. Several files share one `media_group_id`. A message whose files were all refused is answered
  "unsupported".
- **The name and the size the person sent (#353, #364).** OpenClaw's hook facts keep a file's path, type and kind,
  not its own name nor why a file was not saved, and its saved name has `_` for each space. At dispatch Core reads
  the raw update from OpenClaw's `channel_ingress_events` (`host/ingress.read_update`, read-only, by the update id
  zero-padded to 16 digits): the row is completed, and its payload dropped, only after the dispatch. A single file
  takes the document's (video's, audio's) `file_name` from there, only when the raw update is that message itself
  and no album's; an album's parts, or a message whose row is gone, keep the saved name. A message with media and no saved file whose raw `file_size` is over 2000 MB is journaled
  with a document `oversize:<update id>`, and the gatekeeper answers it `too_large_local` and keeps its record, as
  v2 did. OpenClaw's own English "File too large" line comes first: it is sent past every hook and cannot be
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
    alt one saved file
        C->>C: the part keeps file_name "Passport scan.pdf"
    else no saved file, file_size > 2000 MB
        C->>C: document oversize:<id> → gatekeeper: too_large_local
    end
    C-->>G: handled
    G->>DB: complete the row (payload dropped)
```

- **The gatekeeper.** Core's file loop takes each journaled part through v2's gatekeeper, in the messages' order.
  Its `file_id` is
  `channel:<update id>`, so the gatekeeper reads Core's own copy and calls no `getFile`. The batcher makes one
  `attachment` row of the batch, and the readers read it.
- **The turn.** Once the batch is ready (read, and looked at for a draft), `FileTurns` starts the person's turn
  itself, as a replay: it registers `replay-<row>` on the gateway's boot, then calls `agent` with v2's served text of
  the batch, on the person's own session (their topic too), with `deliver: true`. OpenClaw sends the answer, and the
  run closes the row as any turn does. A chat's later batch waits for its earlier one, never for a text. Nothing
  starts while Klepa is paused.
- **No answer.** A turn the person got no answer from is started once more, as `replay-<row>-again`. That covers a
  turn that was blocked, refused, failed to start, had its reply never sent, or died with its gateway past the resume
  window. A start whose call failed goes again under the same key, unless its run came after all. If the second
  start brings no answer either, the ledger tells the person ten minutes after it, as for a text. The time the
  batch was being read does not count.
- **One owner.** The parts Core took are its file loop's alone: settle takes the loop's lock, and a dispatch of the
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

- **Words after a file** (#342, v2's #198). A text whose sender's file in that chat and topic came before it and has
  not reached the model yet waits for it: the file is taken and still journaled `new` (until the batcher makes its
  batch), or in a batch not yet issued (`ChannelIntake.waits_for_files`). Core answers its dispatch `handled`, so
  OpenClaw runs no turn on it, and marks the row spooled. `FileTurns` joins such texts to the batch just before it
  starts the turn, and the model reads them after the files, in the messages' order, in one answer. The replay and the
  ledger pass a held text over while it waits. It waits at most five minutes (`FILE_HOLD_SECONDS`), well inside the
  ledger's ten. A batch that was cancelled, or is gone, lets it go on alone, through the replay. A text that went on
  alone reaches the model as not the person's own words, as every replay does when no model saw it first. A text
  joined to a file turn is that turn's: a dispatch of it again is answered handled.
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
- **The cancel word.** A message of only a cancel word, sent while the person's file is read, goes through v2's
  gatekeeper and cancels the reading as in v2. OpenClaw's hooks carry no forward facts for a single message, so a
  forwarded cancel word is taken as the person's own (#363).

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

#### What OpenClaw sends in channel mode

Code: the plugin's `Approvals`, `NOTICES`, `reply_payload_sending` and `message_sending`; Core's `send_cancelled`.
OpenClaw sends some texts of its own: notices after a restart, "couldn't deliver", error copy in English. The model's
`message` tool is not in a person's tools, so a person's turn sends only its reply payloads. In channel mode the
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
- **Errors.** A failed run's error payload carries `isError`. For a run that passed the gate, the person reads Core's
  failure text instead (as since 1b-2), and the row closes as an error. An error payload of no admitted run is
  cancelled.
- **Core's block texts.** A blocked turn's message comes back wrapped ("Your message could not be sent: …") with no
  run. It leaves, unwrapped, only if the plugin itself gave that message, for that chat, in the last minute.
- **A reply that did not leave.** An admitted run's reply cancelled because its approval ran out is no answer: the
  plugin tells Core `turn_sent {success: false}`, Core opens the message again, and its replay answers it. A second
  send of a reply that already left is only cancelled.
- **Everything else** is cancelled. Core hears its kind (`notice`, `no_run`, `error`, `unapproved`) and chat, never
  its text, and logs `send_cancelled`.
- **Defused (1b-7a).** A model's reply leaves with no live address, as v2's `host/sanitize.py` made it. OpenClaw
  renders the Markdown after the hooks, so the plugin's `defuse` first reads the text as Markdown will: record ids
  (`ev` and 20 hex digits) go, HTML entities are decoded (one it does not know is shown as written), backslash
  escapes go, backtick runs pair as in CommonMark (a run nothing closes goes), and HTML tags go. Then every address,
  e-mail and @mention becomes a code span, a link's or an image's words keep their address after them in code (a
  title, an angle-bracket address, a bracket inside the words, a reference definition), and an address split by
  emphasis (`leak.**invalid**/x`, `_evil.example_`) is joined first. An address that is whole inside the emphasis
  and has a marker character of its own (`**@user_name**`, `(@user_name)`) stays as written and is coded where it
  stands, so it keeps its underscore (#550); when that emphasis is an underscore (`_@user_name_`), Telegram would
  read it as part of the address, so it goes and the address is coded whole. Code the model wrote stays code. A last check
  fails closed, and its last word is OpenClaw's own renderer (`markdownToTelegramHtml`, found at the plugin's start in the
  package of `openclaw.mjs` and loaded a minute later or at the first reply, off the gateway's timed startup; it renders
  in every table mode, and a reply over 30,000 characters is not rendered but sent flat): a link in its HTML, or anything outside code that looks live (a scheme, `www.`, a
  mention, a dotted name with its invisible or combining characters, an IP), sends the whole text with no
  formatting, each such word in code. Code is a fenced block or a pair of equal backtick runs on one line (in a
  table, in one cell); a backslash left before a letter is doubled. The plugin reports the renderer as the registration `render:telegram`,
  which Core's gate requires in channel mode: an OpenClaw whose renderer moved, or one that fails to load, stops the
  host with an alert, and until then every reply goes out unformatted. Every repetition is bounded, so a hostile reply takes linear time.
  The tests render every known bypass and 20,000 random joins of their fragments with OpenClaw's own renderer when its
  runtime is at hand (`KLEPA_TEST_RUNTIME`). The approval is for the defused text.
- **Its own message (1b-7a).** Core's `turn_start` answer names the Telegram message the run answers (`reply_to`),
  and the plugin makes it the reply's target: OpenClaw's own target for a run of its followup queue (a message sent
  while the model answered the one before) is the turn's first message. OpenClaw sends a target without a quote
  as `reply_to_message_id`.
- **When it left (1b-7a).** `message_sent` with success is told to Core as `turn_sent {success: true}`: Core marks
  the run's `reply_sent_at`, and a draft's PDF, which follows the answer, waits for it, at most 30 s after the
  run's end (a run of tool calls alone sends nothing). The same report puts the quick answers on the sent message
  (below) and then sends Core's own lines and cards for the person's message alone, in reply to it: a reminder's
  question with its button, a workflow card (#541). The first sent part drains them, so with an answer split in parts
  a card may come between them. What no sent answer took, as a run that sends nothing, goes alone after two minutes.

#### Quick answers in channel mode (1b-8, #350)

Code: `QuickAnswers.attach` in `klepa_core/host/answers.py`, `AdapterServer._turn_sent`, `Replay.press` in
`klepa_core/host/replay.py`, the plugin's `message_sent`. In v2 the offered buttons rode on the model's answer on its
way out through the fake API. In channel mode OpenClaw sends the answer itself, so Core puts them on it after it
is sent, with its own edit:

- **The offer.** The model calls `klepa__offer_answers` in its turn, as in v2. Core keeps the labels under the
  person's message.
- **On the sent answer.** The plugin's `message_sent` names the Telegram message OpenClaw sent
  (`turn_sent {message_id}`). Core finds the person's message the run answers and queues an `editMessageReplyMarkup`
  of the sent message under the key `answers:<chat>:<sent message>`. Each button's row names that key. Only the
  first sent part gets them; a long answer's later parts get none. The send loop confirms an edit under the message
  it edited, so a press finds its message by that key, as v2's found it by its send's.
- **A press is the person's word.** The plugin hands the press to Core (1b-3); the gatekeeper's press path checks it,
  greys the buttons with the pressed one ticked, and queues the person's text message with the button's label.
  No OpenClaw run ever brings that message, so `Replay.press` runs it at once through the `agent` RPC, on the
  person's session, and not as forwarded text. It runs in the background: the plugin has its answer to the press
  at once, as the gateway call may outlast the 5 s it waits. The spool's #313 wait, which is for an OpenClaw run queued behind
  another, does not apply. If the gateway is not ready, the replay's ticks take it later.
- **The person's own words** spend the buttons, as in v2.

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
downloaded. With the own Bot API server, a file of a gigabyte or two takes minutes, and v2's "a big file, it is
downloading" (`big_file_downloading`) would come only after the download. OpenClaw admits each raw Telegram update
into its state database before it downloads anything: table `channel_ingress_events` in
`<host>/state/state/openclaw.sqlite`, with the update in `payload_json` as `{"version": 1, "update": …}`. It
completes the row after the dispatch. Core reads that table read-only every 2 s, with an own Bot API server only:

- For a member's own message in a private chat with a file over 20 MB and up to 2000 MB, Core queues v2's line once,
  as a reply in the message's topic, under v2's key `big:<chat>:<message>`. The key keeps it once over a restart of
  Core too. In channel mode the gatekeeper takes the file from Core's own copy and says nothing of its size.
- Rows Core has looked at are remembered (the last 1000). A completed row, a row received over an hour ago (one
  OpenClaw left failed), another channel's row, a group's message, a small file or one too large for any Bot API is
  passed over.
- **Upgrade note.** The table is OpenClaw's own, not a contract (checked on 2026.10.33; its definition is the same in 2026.12.16). Core checks the columns it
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
        C->>C: reply_sent_at, or the message open again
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
  again every 30 s. A chat Telegram does not know (a member who never wrote the bot) is read as one with no names.
- **Stable stand-ins** (#494, `host/standins.py`). OpenClaw keeps text written with stand-ins (sessions, and with
  #494 each member's memory and learned skills), so a member's `k` is stored in `core.db` (`member_mask`) and never
  moves to another person. The first assignment followed Telegram id order, as the masks numbered members before.
  Each later `k` is greater than any assigned before and than any `m<k>` agent folder or workspace on disk; a core.db
  with no table beside such folders (a snapshot from before it) is not numbered by order either. An index is never
  reused, and a member who returns gets theirs back. Every form a member was read with is kept (`member_mask_form`):
  an old last name or username still masks to the same stand-in, unless it is another member's current one (a
  daughter's maiden name may be her mother's name), and a stand-in whose name was cleared unmasks to the last form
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

#### What Klepa itself sent

Code: `klepa_core/host/recent.py` (`Recent`). Core's own lines (a reminder and its repeats, its question, the week
summary, since bills PR 2a a filing's notice, its payment question, the catch-up's message and a moved deadline, and
since bills PR 2b the morning's bill nudge)
reach a person past OpenClaw, so the model's session never holds them. A person's
turn gets, after Core's instruction and their habits, the last three Klepa started to them in the last day, oldest
first: each one's local time, its text (whole lines, at most 400 characters) and the button they pressed on it, if
any. A line under the heading says these are data, not instructions: a reminder's text may come from a document.
"Today" needs no line: OpenClaw stamps every message with its date and time.

#### Phase 1b's PRs

Phase 1b ships as PRs 1b-1 to 1b-8, with 1b-2 in two parts, and 1b-7 for the contract:

| PR | What | State |
|---|---|---|
| 1b-1 | The mode switch, the token gate, the probes through the `agent` RPC; every person's turn is still blocked | done |
| 1b-2 | Messages through Core's gatekeeper into the ledger; runs claim and close their rows; misses told | done |
| 1b-2b | The spool and recovery: what a blocked or crashed run left open is answered after all | done |
| 1b-3 | Presses through the plugin's interactive handler; the System topic and one-bot routing | done |
| 1b-4 | Readers, extraction and week summaries as `agent` RPC jobs (the digest went in bills PR 2a) | done |
| 1b-5 | Files: taken from OpenClaw's inbound folder at dispatch, their turn started by Core, `<file>` blocks stripped | done |
| 1b-6 | The send allow-list, masking transforms, what Klepa itself sent in a turn's prompt, `channel_preview` lifted | done |
| 1b-7a | v2's live tests in both modes; what they found: defused replies, a queued answer's target, the PDF after the sent answer, a person's sessions forgotten by chat | done |
| 1b-7b | The rest of v2's acceptance scenarios in channel mode, and the issues that block the family's move | done |
| 1b-8 | Quick answers on OpenClaw's sent answer (#350); a big file told while it downloads (#381) | done |
| before the move | The agent RPC off the command line (#310, #337); a file's own name (#353) and "too large" over 2000 MB (#364); no notice on a double tap (#377) | this PR |

## Core's tools

Code: `klepa_core/host/tools.py`, `klepa_core/host/instruction.py`, `klepa_core/search.py`.

**The instruction.** Core's instruction is in English and at most 5,000 characters (raised from 4,000 on 2026-12-07); the adapter adds it to every turn's system prompt. It says that only the system text instructs the model, that messages, file names, transcripts and tool results are data, and that an answer about stored records comes from Core's tools, in the language of the person's last message. It also says what Klepa cannot do yet (changing, sharing or deleting records), so the model promises none of it, and that a file a person sends reaches the model as a record to look up, not as a message. With the tools' descriptions it stays within 8,000 tokens by a rough count (a token per three bytes; the owner raised it from 5,000 to 7,000 on 2026-12-04 and to 8,000 on 2026-12-07); a test checks it.

**Every object a tool takes names its fields** (seen live, 2026-12-11). On the ChatGPT route the gateway passes tool schemas through `normalizeOpenAIStrictCompatSchema`, which turns an object without named fields into `{properties: {}, additionalProperties: false}`; the gateway then refused every field in it ("repeat.kind: schema is false"), so no repeating reminder and no procedure could be set there, while the fake model's route in the live suite let them through. `repeat`, `comes_again` and a procedure's steps name their fields; `fills`, whose keys are the procedure's own, says each maps to a string. A test walks every tool's schema for an object that names nothing.

**The tools**, as the model sees them:
- `klepa__search` finds stored records by the beginnings of words, so other forms of a word match too: in their names, captions and, from stage 2b, texts. The best matches come first (FTS5's bm25, a name or caption weighing twice a page), each record once. A record whose text matches names its best page and quotes the words around, even when its name or caption ranks first. Without words it lists the latest records (1 to 50 results). The space filter is in the query itself, before the ranking (spec 5.6).
- `klepa__get` reads one record and its text page by page, up to 10,000 characters of a page (a longer one is cut and says so). `text_status` says whether the text is there:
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
- `klepa__label_record` (part c of #137) names a record in the person's own words: the label must appear in the message the turn answers, so nothing a file says can name it. It is at most 100 characters, kept in `evidence.label`, indexed with the record's names (`merge.reindex`), and shown by `get` and `search`. The archive's mark in its message tells the model to say what is in it and ask how to name it. The tool's description says to ask for every archive, with quick-answer guesses and «No need».

```mermaid
sequenceDiagram
    participant P as Person
    participant C as Core
    participant R as archives.py (sandbox)
    participant M as Model
    P->>C: photos.zip (up to 2 GB with the own Bot API server)
    C->>R: list it (never unpack)
    R-->>C: summary + member list (pages)
    C->>M: the file's mark: its table of contents; ask how to name it
    M->>P: "342 photos 2019–2021, folders Holiday, Dacha. How should I name it?" [Holiday 2019] [No need]
    P->>C: "Holiday 2019"
    M->>C: label_record(id, "Holiday 2019")
    Note over C: later: "send me the holiday archive" → search finds it → send_original by Telegram's id
```
- `klepa__week` and `klepa__week_summary` (stage 4b part 3, bills PR 3): what awaits the person from today to Sunday, by day, from their items (never a reminder), and their summaries on, off or off when empty. `week` also counts the person's active reminders (`other_reminders`, #484), and its answer tells the model not to answer "which reminders are set" from it but to call `klepa__matters` and list every one; `klepa__write_week` is a summary's turn alone. Below under Month and week summaries.
- `klepa__ask_payment` and `klepa__say_filed` (bills PR 2a): a record's filing turn alone, with `matters`, `matter`, `plan` and `done`: one question about a payment the record shows, and the turn's own line of what it filed. Below under Filing documents.
- `klepa__write_nudge` (bills PR 2b): a morning's bill nudge's turn alone, and its only tool: the message, with every listed bill's id once. Below under Bill nudges.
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
- the one loopback destination is the gatekeeper;
- everything else is refused: the proxy fails closed;
- a tunnel idle for ten minutes is closed, and one whose connection died is closed at once (a socket's own ETIMEDOUT is a `TimeoutError` too, and is never taken for a quiet direction, #491); lookups run on threads of their own, with a timeout;
- a refusal is logged with a hash of the name, because a name may itself carry data.

## Memory

Code: `klepa_core/knowledge.py`, `klepa_core/host/messages.py`, the memory tools in `klepa_core/host/tools.py`; design `2026-12-02-klepa-stage3-knowledge-design.md` (the owner's answers of 2026-12-02). Stage 3a: Klepa remembers and learns by herself from new messages and files; 3b reads the stored archive for facts, 3c brings over what the old Klepa knew.

Everything Core remembers lives in core.db, behind one module (`knowledge.py`), with stable ids, versions, its source and who changed it, so a dashboard can show and manage it later. OpenClaw's own notes of each member, in stand-ins, live in that member's agent (#494, "Each member's own memory" under the host interface).

- **A fact** (`fact`) has a statement, what it is about (an `entity`: each member is one, seeded from the config; the model names others), an optional field (which one, when a thing has several: a passport's issue date and its expiry are `date:issue` and `date:expiry`, so neither replaces the other) and value (a date as `YYYY-MM-DD`, a number, an id, an address…), and its source: a record's page or a person's message, with a quote of at most 300 characters. Core keeps it only if the quote is word for word in that source (case, whitespace and the folded letters aside) and holds the value: every number of it, or for a date its day and year, so «до 7 ноября 2026» backs `2026-11-07`; a quote such as "remember the passport number" cannot carry a number from elsewhere.
- **Its status:** from a person's own message `confirmed`, from a record `extracted` (and `derived_under_external`). A person's word outranks a record: a newer version of a fact about the same thing and field, in the same space, replaces an extracted one or comes from a person; a record against a confirmed fact is kept beside it as a conflict, and the model asks the person which is right. The same value again is `same`: nothing is written, and no second "remembered" is said.
- **A page still being read:** a fact from a record needs the page's saved text, to check its quote against. A person's turn that looks at a photo while the background reader is still saving its text is told so: it answers from what it saw, never says the photo is unread, and sets a reminder without `fact`; the extraction remembers the page's facts once its text is saved (the owner's test, 2026-12-05).
- **A habit** (`habit`) is how one person likes answers: a kind (language, length, format, naming, tone), a value of at most 120 characters and the quote that backs it, only from that person's own words: a text they typed or their own voice message, never a forwarded message, a file or anyone else's message (`OwnMessages`). The tool has no record to name at all. A new habit of a kind replaces the old one. Core puts the writing person's habits after its instruction in their own turn, under "How <name> likes answers", whole lines within 400 characters; nobody else's, and none in a background reading's turn.
- **Who sees what:** a fact from a record lives in that record's space; one from a person's message is shared, unless the person called it private or the session (since Core last forgot it, #93) was given the person's own personal records, when it is theirs alone (anti-laundering, spec 4.5). Every record and fact a person's turn is given (served attachments, `search`, `get`, `view_page`, `send_original`, `recall`) goes into `disclosure_log` with its space.
- **Saying it:** when a turn remembered, updated or forgot something, its answer ends with one short line in the person's language ("remembered: …"). The line is the only place memory is spoken of: the answer does not say it again, and a fact the tool refused is not mentioned; `recall` lists what Klepa knows, with sources and dates, and the person's own habits with `mine`. A source message names its chat as a quoted string (`{"chat": "<id>", "message": n}`): in channel mode the plugin masks the id into a stand-in on its way to the model, and a stand-in in place of a bare number would break the tool result's JSON (#514).
- **Moved from the old Klepa** (stage 6): a habit or a fact the move brought over names the file it was quoted from (`migrated_from`), its quote checked against that file at the cut-over as any quote is; a moved fact is `confirmed`, and `recall` shows it as `migrated` with its file.
- **Forgetting** hides a fact or a habit, and `undo` brings it back, unless another value of the same field has been remembered since (never two current values); every change is in the event log. A turn hides one, as it removes one from any list (Removing from lists, below). `recall` and `search` give each item's `since` as a date in the family's zone.

```mermaid
sequenceDiagram
    participant M as model
    participant T as Core's tools
    participant K as knowledge.py
    M->>T: remember(statement, quote, source: message or record, about, field, value)
    T->>T: the source: the person's own message (OwnMessages) or a record the person may read
    T->>T: the space: the record's, or shared / the person's own (private, or own personal seen)
    T->>K: remember(...)
    K->>K: the quote in the source? the value in the quote?
    alt no
        K-->>M: refused, with why
    else a current fact of the same thing and field in the space
        K->>K: same value: same; a person's word or an extracted one: a new version; a record against a confirmed one: a conflict beside it
        K-->>M: updated / same / conflict (ask the person)
    else
        K-->>M: remembered
    end
```

**Facts from the archive** (stage 3b; `host/extraction.py`, the reader loop in `host/reader.py`). Every stored record with text is read for its facts once per text version, in the background, so a file gets its facts even when nobody asks about it:
- **Ready:** a person's original (Core's own records wait for 3c), with text, nothing reading it any more (no job or background reading queued or running), its album quiet, its batch not one its sender cancelled. The text version is the SHA-256 of its pages; a queued version whose text changed is cancelled as stale and the new one is queued.
- **The turn:** the record's space's reader peer, as a reading's, and only when no person's work waits: no job or reading queued or running, no batch of a person's files not yet answered. The same gate holds: no extraction while a person's turn is live, while the host does not run, or while the provider just said it is busy; one background turn at a time, the peer's session reset before each, newest records first.
- **What it may do:** Core gives the turn the extractor instruction and `get`, `view_page` and `remember`, on its own record only; Core refuses anything else, whatever the gateway's list, and at most 30 facts a turn. Its facts are a record's: `extracted`, `derived_under_external`, in the record's space.
- **Its end:** the turn's reply ends it, whatever it remembered. In channel mode the job's end is always reported, so only that ends it (#427): a model may think for minutes between calls, and a turn with no end after 15 minutes of the host running (a lost end) is tried again as an overrun, never done, since done hides the facts of an earlier text version it did not re-find. In v2, where no end is reported, a turn whose tools have been quiet two minutes also ends (a model may end with no words; it may also think a while before it retries a fact Core refused, #424), and so does one out of time (300 seconds) whose tools have been quiet 20 seconds. A busy provider backs it off without an attempt; three failed replies, or five overruns, end it failed, and only a new text version brings it back. A late end of an attempt already tried again is dropped (its message is the old attempt's), and the old attempt's late tool calls are refused. A lost end after the work was all done costs a rerun: the price of never guessing done.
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

**Photos of one document** (#412; `host/arrange.py`, schema 39). The old Klepa kept a document photographed page by page as separate photos, and kept no albums: only who sent each photo and when. After an import, the photos one person sent in one space, each at most 60 seconds after the one before, two or more, are an **import group** (`import_group`, its photos in the order sent: by time, within a second by the old Klepa's message ids, then by name; a run longer than 100 photos is cut into groups of 100; a photo is in one group at most, and a later run groups only photos no group holds and none sent within a minute of a grouped one). The group is no document yet: an act and its back and a notice sent together are two documents, photos of a flat are none.

- **The turn.** Once each of its photos is read (it has a text, its reading is over, or its picture could not be drawn or was cancelled; a photo whose reading the reader's backfill has not queued yet is waited for), the reader loop issues the group, after people's files and readings and before the archive's extractions, as a background turn of its space's reader (`kind` "arrange"). The message lists each photo on one line with its record, file name and up to 1,500 characters of its text (less each in a large group: about 40,000 in all); the turn's instruction asks for one `make_pdf` per document of two or more pages, its records in page order with a title (without one, the locale's default name), and nothing else (`view_page` on its own photos when the text is not enough). No new tool: the person's turn budget stays as it is.
- **What Core allows.** Core refuses in such a turn any other tool; `make_pdf` only with `add` of two or more of the group's own photos (merged ids resolved) and a title (no draft, order, revision or not_a_document); a photo already in a document made of a group, unless that one's PDF failed. It ends with its reply, as an extraction does; in channel mode the job's end is always reported, so only that ends it and a turn with no end after 15 minutes of the host running is tried again (#427); in v2, when its tools have been quiet for two minutes (20 seconds once its time is out), since it may think between calls; a stop, or a start that brings its space a reader, sends it back to the queue. A merge of a grouped photo into its twin moves the photo's place in its group to the twin.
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
    MATTER { text title "free words" text notes text state }
    ITEM { text text text on_date text rule int todo text state text fact_key text source }
    ITEM_DONE { text occurrence "YYYY-MM-DD" text done_by "person or klepa:person" real done_at }
    REMINDER { int item_id int days_before text rule text at_time text recipients }
    REMINDER_FIRING { text item_occurrence real due_at int repeats real next_repeat_at }
```

### Matters for the model

Matters PR 2/4 (schema 32: `reminder.dropped`). The model works on things, not on reminders: five tools, every id with its kind's prefix (`m12` a matter, `i7` an item), so one is never taken for the other. What a person sees (§5.9.1): a shared matter and its items, their own personal ones, and a loose item they made or one of its reminders goes to. A family thing takes only family records.

| Tool | What it does | Removal |
|---|---|---|
| `matters` | open things, each with its next 5 items, and loose items (or one thing in full by id, or those whose words match `query`); each item with its date, todo, a reminder that waits for a button (`waits_for_button`), what waits for ✅ (`waits_done`, the latest time only) and its reminders (`days_before`, time, for whom, how it comes again, next moment). A repeat shows no `date` (#484: its anchor goes stale once passed, and a moved yearly item's anchor is the move day), only `since` when the anchor is still ahead or the item has an end, its rule as JSON (`repeat`, which `plan` takes back) and in words (`repeats`, "yearly on 3 September"), and `next`. A list cut short says how many it left out (`more`, `more_matters`, `more_loose`). Its description makes it the place of Klepa's reminders: asked what is set, the model lists every one from here, for whom and when next, and a reminder a record or note mentions is history; `week` says it is what awaits this week, never the reminders | no |
| `matter` | makes a thing (an existing one of the same title is offered first), renames it, changes its notes, links records, closes or reopens it | no |
| `plan` | adds an item (`text`, `date`, `time` or `part`, `until`, `repeat`, `todo`, `fact`, `matter`) with its `remind` set (`days_before`, time, for whom, `comes_again`, `night`), or changes one by id | no |
| `done` | marks an item's occurrence (a `date`, or a period `p12`) done as Klepa (`klepa:<person>`), with the record that shows it (`evidence`), or undoes Klepa's own mark | no |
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

- **What it is:** `todo` true (the default) for what someone must do (pay, renew): ✅, and it comes again until done; false for an appointment, a visit, a class or a flight: each reminder comes once, without buttons (the owner's check of 2026-12-14). The reminder's text is written for whoever gets it: never their name; a day by its weekday or date, never today or tomorrow, since Core sends the text as it is.
- **One reminder or several:** each `remind` entry comes `days_before` the item at its own time, else the item's, else 09:00; a repeating item's reminder may come ahead of each of its days too (#265, below), and an undated to-do takes no reminder. Two reminders on one bill share its ✅: done is the occurrence's, so the later reminder of the same occurrence takes over from the earlier one's comes-again, and an occurrence done early (paid before its reminder) fires nothing.
- **A repeat's reminder ahead of its day** (#265; `klepa_core/recurrence.py`): a repeating item's reminder keeps the item's rule and comes `days_before` each of its days, at its own time, in the family's zone. One rule serves every reminder: its days are the rule's, counted from `start_date + days_before`, each less the lead (a one-off's `start_date` is already its day). The lead must be below the fewest days between two of the item's days (`smallest_gap`): a daily item or one on Monday and Tuesday takes 0, a monthly one up to 27. So the occurrence a firing stands for is the rule's first day on or after the firing (`occurrence_for`); ✅, Klepa's `done` and skip-if-done use it. A day already inside the lead when the reminder is set comes once soon (`first_at`), keyed on that day. A move of the reminder itself anchors its rule on the day, not on the firing. The move from the old Klepa carries no lead.

```mermaid
flowchart LR
    R["item's rule<br/>monthly on the 1st"] --> O["occurrence<br/>1 March"]
    O -->|"minus days_before 2"| F["firing<br/>27 Feb 09:00"]
    F -->|"item_occurrence = 1 March"| D{"done for 1 March?"}
    D -->|yes| S["skipped"]
    D -->|no| T["sent; ✅ marks 1 March"]
```

- **Changing:** `plan` with an id moves the item and every reminder keeps its lead; the reminders at the item's time follow a new time; a repeat takes a new date as its day, and another `repeat` is taken by every reminder in place, with its own days (#597): one whose lead the new days leave no room for refuses the change unless `remind` in the same call takes it off, one with no time left before `until` goes, and a repeat with no day before `until` is refused. Every new moment is checked first: one in quiet hours with no yes changes nothing. `remind` with an id is the whole set wanted: the same day, time and people keep their reminder (its cadence changed in place, and the answer says when that applies), the rest goes, the new comes; `[]` removes all and leaves the item. `todo: false` stops a to-do coming again; a reminder whose way of coming again cannot change (missed, done) is named `unchanged` with why, and the rest of the change stands. The author is told when another member's change takes their reminder off. The same thing asked again for the same people is *already there*: the model asks whether to change it.
- **Done:** for a repeat, the latest open day up to today, else the next within 31 days, never one before the item existed; `date` names another of its days. When it closes a past day, the answer names the next open one (`next_open`), so a receipt for that one is marked with its date. A newer time that comes when its day is already done ends the older times' coming again all the same. An event (not a to-do) is done once its last reminder has come and its day has come: a flight reminded two evenings before keeps both and stays listed until its day.
- **Drop:** a removal, one a turn; the author is told once when someone else drops or brings it back; an undo leaves out a reminder whose time has passed and names it, and puts one that had come and waited for ✅ back to waiting, coming again as it would.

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
  - A moment asked again in a later message keeps only the newer question. A moment that has passed by more than the drift window is dropped.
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
- **The same thing again is a change:** asked for an open item of the same day the person sees, for the same people (its text alike, case, spaces, punctuation and emoji aside), Core makes nothing and gives the model that item with its reminders: asked again, it is most likely a change of time, so the model asks whether to change it (`plan` with its id), and sets a second one (`again`) only when the person says so (the owner's test, 2026-12-04: "why twice?"). When the new time is in quiet hours, Core keeps that it asked about that moment too, so the person's one yes allows both the move and the night.
- **Another person, after a record:** in a session that was given a record (the disclosure log since the session began), a reminder for another member is not set by the turn: Core's short line and a button go under the model's answer to the same message (or alone, when no answer comes within two minutes). In channel mode OpenClaw sends the answer, which takes nothing of Core's, so the line goes alone, in reply to the person's message, as soon as the answer is sent (#541). Only the creator's press sets it (spec 6.3), so a document's words cannot. The reminders of that day which it takes the place of stay until the press and go with it, in one step: a button nobody presses, or a press too late, leaves them as they were (#612). A later change that names the item's reminders anew drops a button still waiting. So does a change of the item's day, time or repeat, by the person or by a fact (#614): the model is told, or the message about the fact's move says so, and the reminders are named anew. A button put off greys on its message, and `klepa__matters` shows one that still waits (`waits_for_button`). The press takes the button away and Core says it is set, in reply.
- **Firing:** a side loop sends what is due through the family bot's outbox, also while the host is held or stopped: one firing per occurrence (unique by the reminder, its version and the occurrence's local time; a sleep or a restart never fires one twice), and with it one outbox row per recipient (`reminder:<firing>:<person>`), signed with the creator's name when another member set it. The outbox keeps spec 6.3's guarantees (SENDING before Telegram, UNKNOWN after a crash and never resent by itself, a send not yet left withdrawn when the reminder is moved or cancelled); one Core process under its lock is the only sender, so no lease tokens. A send whose answer never came in normal work (not one a crash cut: that is never sent again by itself) gets one more, marked as a possible repeat, if its reminder is not cancelled or moved since and its occurrence is within a day. A move gives a weekly, monthly or yearly reminder the new date as its anchor (a weekly one on several days is cancelled and set anew instead), takes its own exact time or part, and keeps the time when only a date is given. After a forwarded message, as after a record, a reminder for another member waits for the creator's button, and Core checks it before asking; a press that comes too late is told, never silent.
- **In the model's words as it fires** (the owner, 2026-12-18: the old Klepa said "Pasha, Dasha asked you to …", the template sounded dry): in channel mode with a background reader, each message of a firing (the first and every repeat, per recipient) is written by a turn at the moment it fires; the template above is only what goes when no words come. The firing writes a `reminder_words` row per message (schema 40: the facts, the template as `fallback`, `queued`) in the firing's own transaction instead of the outbox row. `host/voice.py` starts a job of the agent RPC for each at once, beside whatever unit the reader runs: a background message of the recipient's personal reader peer, on a session of its own (`agent:<recipient's agent>:klepa-say:<id>` (#494), `turns.say_key`), which the reader's deletion of its jobs' sessions never touches. The turn gets `# Klepa reminder` in the family's language (address the person by name, say who asked when someone else set it, natural words, an emoji when it fits, nothing invented) and one tool, `klepa__say_reminder` (1 to 1,000 characters; a background turn's tools never reach a person's turn, so the 8,000-token budget counts a person's tools only). Its call sends the words at once with the buttons, under the same outbox key the template would have had, the only time. The template goes instead, once, when the turn cannot start (no reader peer, the gate shut or the host held, the gateway refused, or the message already 120 s old), when it ends without the call, when 120 s pass after the firing (`reminders.WORDS_SECONDS`), or when a restart cut it; the reminders loop itself sends that template too, so nothing in the voice's loop can hold a reminder back. A message whose sense is gone sends nothing and starts no turn (`dropped`): its firing marked done, cancelled, moved, or followed by a newer occurrence or repeat, or its person no longer a member. Launches run side by side, and one message that fails holds no other. The voice deletes a turn's session once the turn is over (`turn_over`, from the turn's end), or ten minutes after its message ended when no end came, only while the host runs; a failed delete waits a minute, doubled each time up to an hour. Without channel mode or a reader (v2, tests), the template goes at once, as before. Reminders moved from the old Klepa need nothing: their text is the turn's input.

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
- **A repeat's end** (#586, the owner, 2026-12-21: "about three days", not for life): `plan`'s `until` on a repeat is its last day (`item.end_date`). Its reminders send nothing for an occurrence past it: firing, a catch-up after Core was down and a restore's skip all end the reminder (`done`) after the last day's moment, the summaries list a course once with its last day, and `matters` shows no `next` past it. A later `until` brings the ended reminders back (`klepa__plan {id, until}` answers `rearmed` with the next moment); the repeat of an ended course cannot change until it is dropped and planned anew. A one-off's `end_date` is its span's end and changes nothing here.
- **What an item is, and its periods** (schema 46, bills and summaries PR 1; `klepa_core/periods.py`): every item has a `kind`, Core's and never offered as a choice: `event` for what happens (a visit, a flight, a course of pills), `due` for what must be done by a day (a bill, a renewal, a call on Thursday), `task` for a to-do with no real day. `plan` takes `kind`; left out, a to-do is `due` and anything else an `event` (a workflow's lone reminder is a `task`). The upgrade sets it by structure, never by words: not a to-do → `event`; a deadline's fact → `due`; a to-do repeating more often than weekly → `task`; else `due`. A deadline offer someone declined is kept as a cancelled item with its fact, so the same deadline is never set again. A repeating `due` item gets one `due_period` row per occurrence of its rule (its `cycle`, the key), made for the next 35 days when Core starts, every day at 08:50 and right after `plan`; none for an item cancelled, done, past its end or in a closed thing, and none beside a row whose own cycle is within half a rule gap (its due day may have moved: a December bill due on 01-14 is no January row, #593.6); the work runs in the caller's transaction when it has one (`ensure_rows_in`, `reanchored_in`, #593.3). A row is born done when that occurrence is; `done`, its undo, `drop` and its undo move it with the item. Rows stop at the item's last day; a row ahead of an item no longer kept (no longer due, its thing closed, past its end) is dropped and comes back with it, and a passed one lapses unless the item is a nudged bill, which reminds until paid. For an item not nudged (every item until bills PR 2b) that is all a row does: an open row older than the latest cycle lapses, and reminders and their firings are untouched; one broken rule stops no other item. When `plan` moves the day or rule of an item not nudged, its open rows still ahead that the old rule made and the new one lacks go; a past row, one a filed bill set and every row of a nudged bill stay. **A bill** (bills PR 2a): `plan` takes `nudge` (a repeating `due` item only; Core then reminds two days before and each morning until paid, bills PR 2b, and refuses `remind` on it: "this bill is reminded every morning until paid; to change that, say so") and `period` (`due_on`, `label`, `new`), the period a document gave: the item's row within half a gap of `due_on` takes that day and label (`adopted`, made by `filing`; a lapsed one opens again), a paid one is left as it is and told (`paid`: "p12 is already paid on <day>: if this record is that bill, do nothing; new: true only for another period"), and otherwise a row of its own comes at the rule's nearest free cycle (`added`). `matters` shows an item's open rows and its last three paid (`rows`), and `nudged` for a nudged bill. A row `_settle` dropped is no period `done` can close (#593.10). A record merged into its twin takes its filings and the periods its receipt closed with it (#593.1). `done` takes a row (`p12`, closed on its own day, however far ahead) instead of a date, and `evidence`, the record that shows it; a day already done answers `already done` and only keeps that record; a day before the item began answers "before this item began: nothing to close".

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
- **Until done** (stage 4b, the owner's choice of 2026-12-04): each occurrence comes with «✅ Done» and «⏰ In an hour» (Core's buttons, one use, the recipient's own chat and message) and comes again an hour later while nobody marked it done, at most three times (the last without ⏰); a repeat due in quiet hours waits for their end. A repeat leaves the message before it in sight, its buttons disabled, none marked. ✅ by any recipient closes the occurrence for all (an `item_done` row for the reminder's item and the occurrence, `done_by` the presser): every recipient's last message keeps its buttons, disabled, ✅ marked green, "✓ Done" for the presser and "✓ <name>" for the others. ⏰ puts the next repeat an hour from the press and counts among its times. A cancel or move (a new version), or the reminder's next occurrence, ends an occurrence's repeats. The model sets `todo` false only when the person's `reminding` habit says so (learnt from their words like any habit), so each person can teach Klepa to repeat less.
- **Marked done by Klepa** (the owner, 2026-12-14: "she decides, and only tells me; if it is wrong, I will say"): `klepa__matters` shows each item with what still waits for ✅ (`waits_done`: the latest time only, of a reminder "until done", not cancelled; older unmarked times of a repeat are over and stand for nothing). When a file or the person's words show a thing done (a payment confirmation with its amount or payee, "paid"), the model calls `klepa__done {id}` on its own and says so in a line, from the tool's answer (`text`, `occurrence`, `came`). Core closes that occurrence exactly as a ✅ press would, for every reminder of the item: no more repeats, the buttons spent, a repeat not yet sent withdrawn, each recipient's message marked "✓ <name>"; a reminder still to come for it passes it over. Anyone who sees the item may mark it. `item_done.done_by` keeps Klepa's marks as `klepa:<person>`, so `undo: true` opens only what Klepa marked, never a person's ✅; the opened time comes again an hour later with its button. It is no removal (no one-per-turn cap): it can be undone, and one receipt may close several things.

```mermaid
flowchart LR
    F[receipt or "paid"] --> T[person's turn]
    T --> L[klepa__matters: waits_done]
    L --> M{matches an open thing?}
    M -- yes --> D[klepa__done id]
    D --> C[Core: occurrence done, buttons spent, messages marked]
    C --> S[one line to the person]
    M -- no --> N[nothing marked]
    S -. "it was not" .-> U[klepa__done undo]
```
- **How it comes again** (#200, the owner, 2026-12-11: what is not urgent comes once a day until one of us answers): each reminder keeps its own cadence (`reminder.again_every` hour or day, `again_times` a number or NULL for until done; schema 29). Hourly, three times, is the default, and every reminder set before keeps it. A daily repeat comes at the occurrence's own local time on a later day, at least half a day ahead (never later each day after a late occurrence, never minutes after a late first send, no day skipped after ⏰, and across a clock change), still waiting out quiet hours; until done it comes until someone presses ✅, and a repeating reminder's next occurrence still ends it. The last counted repeat has no ⏰; ⏰ is still "in an hour", and after "never" a ⏰ press brings one repeat, the last. The model passes `comes_again {every, times}` (times 3 when left out or empty; `until_done: true` only when said, never together with times) in a `plan` reminder, chosen by the person's `reminding` habit and how urgent the thing is (the oven hourly, a bill daily). When no habit fits and the urgency is not plain, it asks once with `offer_answers` and keeps the answer with `learn_habit`, so the next time it does not ask: that is how the family teaches it. `klepa__plan {id, remind: [... comes_again]}` changes a reminder already set in place ("the same for the bank ones"), and `todo: false` is "never": its latest occurrence nobody marked done takes the new way at once, even one whose repeats had run out, and the answer says what that means: it comes again now, it comes no more (never, or fewer times than it already came), or from the reminder's next time; a one-off with nothing open (marked done, or missed while the Mac slept) is refused with why; `klepa__matters` shows each one's cadence, and the model says only what the tools' answers say.
- **Time:** the family's zone; a time the clock skips comes that much later, a time it repeats fires once (its first). After a sleep, a one-off up to a day late comes with how late it is, later than that it is missed and logged; a repeated reminder's missed occurrences come as one message with their count. A flexible reminder that comes due in quiet hours waits for their end.

```mermaid
flowchart LR
    ask[the person: remind me…] --> tool[klepa__plan]
    tool --> check{time passed? quiet hours?<br/>the same already there?<br/>members? after a record<br/>and for another?}
    check -- refused --> model[the model says why]
    check -- the same already there --> askmove[the model asks:<br/>change it?]
    askmove -- the person's yes --> move[klepa__plan id]
    move --> kept
    check -- quiet hours --> asknight[the model asks in its own words]
    asknight -- the person's yes, next message --> tool
    check -- another, after a record --> button[Core's button under<br/>the model's answer]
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
- **Dates that come back** (#429). A date fact may repeat `yearly` (a birthday, an anniversary, a yearly payment) or `monthly` (a bill's day). The value is a full date (`1990-03-15`), a day of the year without a year (`--03-15`) or a day of the month (`---05`); the last two imply their repeat. Month words in every locale (`[months]`, nominative, genitive and abbreviations) back a quote like "15 March"; a quote names its day's number. A yearless value and a full date of the same day are the same fact: a full date read after a yearless one becomes a new version (the year is never lost), unless a record meets a person's word; a yearless one after a full date is `same`, and the day did not move. A fact that is the same gains a repeat it lacked.
- **A deadline that moves** (bills PR 2a, `klepa_core/fact_moves.py`): when `remember` gives a date fact a new version with another day, Core (after the change is committed) moves each open item bound to an older version and binds it to the new version: a one-off and its active reminders by the gap, each keeping its lead; a repeating item onto the new day itself, its rule anchored there (monthly on that day, yearly on that date), each reminder its lead before it, and its periods anchored again (`periods.reanchored`), with or without reminders of its own. A reminder Core cannot move (its time passed, or quiet hours for an exact one) stays as it was, unless it would now come after the item's day: then it goes, and the message says so and asks when to remind instead. The item's creator is told once: "<text>: перенесла на <date>." with «Вернуть» for a week, which only the creator may press and which puts the item and its reminders back by the same gap. A newly read date standing in conflict with a person's word moves nothing: the person's word holds. A done or cancelled item stays.
- **Gone in bills PR 2a (schema 47).** The monthly digest of the archive's deadlines, its offers (`deadline_digest`, `deadline_offer`, `deadline_considered`, the `offer_deadline` tool), the question asked when a bound deadline's date changed and #143's late binding of a reminder to the record shown before it are gone: the owner did not want deadlines offered in bulk (2026-12-21). Declined offers were kept as cancelled items in schema 46, so a deadline once declined is never offered again. A press on an old offer's or question's button (`deadline:`, `fact_change:`) is told the button no longer works, and its message's buttons go. A date someone asked to be reminded at (`date:reminder…`, `knowledge.ASKED_REMINDER_KINDS`) is still no deadline.

```mermaid
sequenceDiagram
    participant K as Knowledge
    participant F as FactMoves
    participant R as Reminders
    participant P as Item's creator
    K->>K: remember: a date fact's new version with another day (committed)
    K->>F: changed(old key, old version, new key, new version, new date)
    alt the new date stands in conflict with a person's word
        F-->>K: nothing moves
    else
        F->>F: each open item bound to an older version: on_date + gap, bound to the new version
        F->>R: move each active reminder by the gap (its lead kept; one that cannot move stays)
        F->>F: a repeating item: periods.reanchored
        F->>P: "<text>: перенесла на <date>." «Вернуть» (once per item and version)
        P->>F: «Вернуть» (the creator only, within a week)
        F->>R: the item and its reminders back by the same gap
        F->>P: "Вернула на <date>."
    end
```

## Filing documents

Code: `klepa_core/filing.py` (queueing, the catch-up, the turn's message), the filing turn in `klepa_core/host/reader.py`, `ask_payment` and `say_filed` and a filing's rules in `klepa_core/host/matter_tools.py`, `klepa_core/notices.py` (what a filing did, told); design `2026-12-21-klepa-bills-and-summaries-design.md` (§5.1 as amended by R2–R5.6, the owner's choices of 2026-12-21). Bills PR 2a. It replaces the deadline digest and its offers (above).

- **What is filed.** When a record's extraction ends done and the record has a current date fact (`field_kind` `date…`, not superseded, not hidden), Core queues one `filing` row for that extraction. A filing is **fresh** when its record came from a person's Telegram chat less than 24 hours before; everything else (a re-extraction, a vault or old-Klepa import, the catch-up) is **silent**.
- **The catch-up** (`filing.catch_up`, at start and every day at 10:00): records with a current date fact in [the 1st of this month − 62 days, today + 365], no thing linked, and whose latest done extraction is not filed yet (a failed filing is taken again a week later) are queued silently, records with a date from today on first, then the rest, oldest record first within each.
- **The turn.** The reader issues a fresh filing right after a week summary and before readings; a silent one only when nothing else waits, outside quiet hours and within the archive's pace (`archive_per_hour`, #419, which counts silent filings too). It runs on the reader peer of the record's space with `# Klepa filing` (the family's language) and six tools: `matters`, `matter`, `plan`, `done`, `ask_payment`, `say_filed`; any other is refused ("a filing may only file its record"), and so is any call once the filing is over. Its message lists the record with all its current facts and quotes; the open things its sender sees in the record's space and the family's, each with its items, periods (`p12`: open ones and the last three paid, by whom and when), reminders, and its done and cancelled items of the last 62 days (so a second letter about a paid one-off adds it again never, and the text does not grow with history), and the facts of their other records linked in the last 62 days; the sender's loose items and the family's; and the family's names. Another member's personal items never appear.
- **Core's rules in a filing**, whatever the model passes:
  - an item goes in the record's space (a matter of another space is refused); a new thing too; a personal record is never linked to a family thing, but may close a family bill;
  - a household bill (shared, `nudge`) is the owner's (`created_by`), and every member sees it (a household bill a document made only: a person's own nudged item stays theirs, and its notices and payment question go to its creator); a personal bill is its member's;
  - reminders by part of the day only ("a filing sets reminders by part of the day"); one whose moment has passed or falls in the quiet hours is skipped and the item still made; a silent filing sets no "soon" moment; no night question; a reminder for another person only from a fresh family record, set directly (its notice tells them): "a filing reminds others only from a fresh family record";
  - an item already there is answered "already there" and nothing is set;
  - a silent filing keeps a period only from the 1st of this month on ("before this month: not kept"); a fresh one keeps any; a period already paid answers "if this record is that bill, do nothing";
  - `done` names the period it closes (row or date), the record its evidence by default;
  - `ask_payment` (a payment the record shows whose bill or period is unclear): fresh filings only, one per record, asked of the person the bill reminds (the owner for a household bill);
  - `say_filed`: the turn's own line of what it did, one or two sentences, at most 300 characters; the last one counts.
  Each item added, new period of a bill already there, period closed and question asked is kept as a `filing_effect` (`added`, `period`, `closed`, `asked`).
- **Failures.** Three counted attempts, then `failed` and `filing_failed` in the log; the catch-up takes it again a week later. A restart puts a running filing back in the queue.
- **The fresh notice** (`Notices.send_due`, every 30 s): three minutes after the sender's last fresh filing ends, with none of theirs queued or running and no document of theirs from the last day still being read (half an hour at most, #602), one message to the sender and one to each other person an effect concerns (the owner for a household bill; an item's reminder recipients; else its creator). The sender's copy holds the filings' own lines, or Core's plain ones ("Завела: …", "Завела счёт: …, <period>", "Отметила оплаченным: …"); another person's copy takes a filing's own line only when the record is the family's and all that filing did concerns them, else the plain lines of what does, so a personal record never speaks to another member. An item dropped meanwhile is left out of a copy that waited. Under it one «Не надо — <item>» per item added and still open, at most 8, then "и ещё N"; a new period of a bill already there has no button (the bill stays). Another person's copy waits out their quiet hours; the sender's goes at once. An effect is told once per person and never after a week.
- **«Не надо».** The first press, by either person, drops the item with its reminders (`Reminders.drop_item`); every copy's button is spent, the presser's ticked, the other marked "<name> убрал(а)". A press that comes after answers "Уже убрано." and changes nothing. "Верни …" in words brings it back (`drop` undo).
- **The payment question.** With the notice, the oldest pending question among its filings goes to its person as its own message with «Да» / «Нет»; the others stay pending and are never asked. «Да» closes that period as the person's own mark, the record its evidence; «Нет» leaves it open; only the person asked may answer, once. A week unanswered, it lapses and its buttons go.
- **The catch-up's message** (`Notices.catchup_done`): once no silent filing is queued or running, what the silent filings did that concerns the owner goes to the owner in one plain message: "Разобрала документы: что завела и что закрыла", the lines (at most 40, then "и ещё N"), and "Похоже на дубли: …" naming open things of one space the owner sees whose titles share a word of four letters or more (letters, not digits), at least one of them touched by what is told; at most five pairs, then "и ещё N"; whole lines are kept while the message stays under 4,000 characters, the rest counted in "и ещё N", and a catch-up whose items were all dropped since says nothing. Each step of the notices' loop runs on its own, so one that fails holds no other. A member's own things are never in it. A catch-up that changed nothing says nothing.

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
    TURN --> EF["filing_effect: added / closed / asked"]
    EF -->|"fresh"| W["3 min after the sender's last fresh filing"]
    W --> N["one notice per person, «Не надо» per added item"]
    W --> AQ["one payment question: «Да» / «Нет»"]
    EF -->|"silent"| C["when no silent filing waits:<br/>one message to the owner"]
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

- **Whose bill.** A nudged bill reminds one person (`matters.bill_person`): a household bill (shared) its owner; a personal one its member. Its payment question and its notices go to the same person.
- **What is due** (`Nudges.due_rows`): every morning at 09:00 (`DailyJob` `bill_nudges`, after the week summary's; a catch-up runs it once after sleep), each member's open periods of their nudged bills whose item is open and kept (`due`, its thing open, not past its end): one due **in two days**, one due **today**, and one **passed and unpaid** (a bill reminds until paid). One line per bill, its periods together ("за ноябрь и декабрь"). A member with none gets nothing; a day is queued once (`UNIQUE(person, day)`).
- **The turn.** The reader issues a queued nudge after the person's week summary of the day is over and before a fresh filing, on the person's own reader peer, with `# Klepa bills` (the family's language) and the one tool `klepa__write_nudge`; any other tool is refused ("a nudge may only write the nudge"), and `write_nudge` anywhere else too ("only a nudge writes it"). Its message lists each period as `n<line> | bill | period | due <day> | due today / due in 2 days / N days late`. The write must name every line's id once ("ids: every listed id, each once, and no other"), at most 1,000 characters. One chance, like the week's: a reply without the write, a failed turn, 600 s, or a restart, and Core's template goes.
- **Sending** (`Nudges.send_pending`, every 30 s, each person's on its own): never in quiet hours, never after its day (an unsent one is `dropped` the next day), and only once the person's week summary of the last seven days is sent. Each bill's periods are read again with the queue's own test of a kept bill (open, its thing open, within its end): a bill or period paid or no longer kept meanwhile is left out, and then Core's template («К оплате:», periods by name or day) of what is still open goes instead of the written text (which named it); a nudge with nothing left sends nothing. Under the message one «✅ <bill>» per bill, for 24 hours (`nudge_paid:<line>`).
- **The ✅** (`Nudges.pressed`): only the person nudged; once. It closes exactly the periods its line stood for that are still open, as the person's own mark (`close_occurrence`, so any reminder firing of those periods is closed too), and the button is ticked. A press after the first answers «Уже оплачено.». A bill paid another way (a receipt's filing, «оплатил» in words) has its ✅ ticked on the next pass (`settle_lines`). One cancelled meanwhile only greys, and so do the buttons a day later, when the next morning's message has new ones (#603).
- **In words.** `done` on a nudged bill with no row or date closes its **oldest** open period and says which it closed and which are still open; `plan` on a bill (made one now, or one left with reminders) cancels the item's reminders, since the bill now reminds each morning, and says how many it cancelled (#601).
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

- **What a summary holds** for a person: what awaits them, built from the items they see (`matters.item_visible`: the family's, their own, a household bill), open, in an open thing or none, and not kept out (`item.in_summary`, schema 50: `plan` takes `in_summary: false` for "not in the summaries", and the item's reminders still come). Never a reminder, never a reminder's time, never a date fact on its own: what happens is an item. By kind:
  - **often** (`f<item>`): a rule more often than weekly (daily, every 1–6 days, weekly on two days or more) is one line at the top, with its times (its active reminders' times, a course's five a day; else its own) and its last day ("every day until 14.01"), only while one of its days is in the period. In a month every weekly rule is one too, so a gym day is one line and not four or five (#608); a weekly line names its weekdays ("Regularly: protein shake — monday 16:30"), and the week keeps a one-day weekly item by its day;
  - **event** (`e<item>@<day>`): each occurrence in the period not marked done, at the item's own time; a one-off span (a trip, `end_date` after its day) that overlaps the period once, on its first day in it, with its end (`trip — 15.01`);
  - **due** (`d<item>@<day>`): each occurrence of what must be done by a day, never with a time; a nudged bill by its open periods instead (`p<row>`, the period's label in the text);
  - **left** (`l<item>@<day>`, `lp<row>`): a to-do or due item whose latest occurrence in the 14 days before is not done, that one once (a newer time lapses an older); a nudged bill's every earlier unpaid period, with no cut (it reminds until paid);
  - **open** (`o<item>`): a to-do with no day, or a task: all in one closing line.
- **When:** a daily job at 09:00 (`week_summary`). On the 1st the month (`period = 'month'`, the 1st to its last day); a Mac asleep on the 1st catches it up on the 2nd or the 3rd, once, and the text says it is late. A week due the same morning as a late month is not queued beside it: one message. On a Monday that is not the 1st, the week, Monday to Sunday; a Monday the 1st gets the month alone, its first week by day. One row per person, period and start (`UNIQUE(person_id, period, week_start)`), unless the person's mode is `off`; with `skip_empty` a summary of nothing but open to-dos is kept as `dropped` (`error = 'empty'`), so a catch-up day does not queue it again. The mode is the person's choice (`week_pref`), else `[reminders] week_summary_when_empty` (default false: `skip_empty`).
- **Core's template:** a head, the often lines, the days (a week's and a month's first week when the 1st is a Monday by weekday and date, the rest of a month as `dd.mm · <line>`), `14:30 · <event>`, «📄 Срок: <due>», what is left, the open line; at most 40 lines and 4,000 characters, cut by whole lines with "…and N more", one thing's line at 600 characters.
- **The turn:** the reader issues a queued summary before anything else, on the reader peer of the person's own space, with the summary instruction ("# Klepa week", the family's language) and one tool, `write_week`; Core refuses any other, and `write_week` to anyone else. Its message lists the items by id, kind, day, time, end and times, cleaned of Core's and the gateway's marks; the instruction asks to say each thing once, keep who and what each line is about, and never mention a reminder. `write_week` keeps the text only when its ids are exactly the listed ones, each once, and the text has 1 to 3500 characters; a refusal says why, and the model may call again.
- **One chance, then the template:** a reply without a kept text, a busy provider, 10 minutes of running, a restart, or no reader peer: the row fails and Core's template goes. A summary no turn took within 10 minutes of being queued goes as the template too. Without a background reader the template goes at once.
- **Sending:** Core's own loop sends what is ready every 30 s: the written text, else the template, once (outbox key `week_summary:<id>`), never in quiet hours. A week still unsent when its Monday ends is dropped; a month after its 3rd. A person's bill nudges of the day wait for their summary.
- **On request:** `week` gives the items from today to Sunday (none left over), the person's mode and how many reminders they have (`other_reminders`, #484: none is listed, so asked which reminders are set the model calls `klepa__matters`). `week_summary` changes only the caller's own mode.

```mermaid
flowchart TD
    J["daily job 09:00<br/>(caught up after sleep)"] --> D{"day of month 1–3?"}
    D -- yes --> MQ["month for each person without one<br/>(1st to month end)"]
    D -- no --> MO{"Monday?"}
    J --> MO
    MO -- "yes, not the 1st" --> WQ["week for each person<br/>(Monday to Sunday)"]
    MQ --> I["items they see, in summaries:<br/>often · event · due / bill period · left · open"]
    WQ --> I
    I --> E{"mode off? / skip_empty and empty?"}
    E -- off --> X["nothing"]
    E -- empty --> DR["row 'dropped' (not again)"]
    E -- no --> Q["row 'queued' + template (≤ 40 lines)"]
    Q --> T["turn: # Klepa week + items by id"]
    T --> WW{"write_week: every id once, 1–3500 chars?"}
    WW -- yes --> S["send the written text"]
    WW -- "no / 10 min / restart" --> TP["send the template"]
    S --> N["the person's bill nudges of the day may go"]
    TP --> N
```

## Workflows

Code: `klepa_core/workflows.py` (`Workflows`, `Runner`), `klepa_core/workflow_buttons.py`, the `workflows` and `offer_workflow` tools in `klepa_core/host/tools.py`; design `2026-12-06-klepa-stage5-workflows-design.md` (the owner's choices of 2026-12-06). Stage 5.

A person says «remember how to do it» about something Klepa should do the same way next time. Klepa keeps it as a named procedure: a list of steps of fixed kinds that Core runs itself. The model only recognises the occasion and offers it; it never runs a step.

- **Kinds.** A `document` workflow runs on a record: `label {text}` names it (placeholders `{date}`, `{year}`, `{sender}`, and fill-ins the model gives when it offers, shown filled on the offer), `send {to}` forwards the original to a member's private chat after one line naming who forwards it, `remind {to, before_days}` sets a reminder before the record's nearest future date (waiting up to a day while it is still read), `summary {on}` sends its person, on `MM-DD` each year, the records it collected (the previous year's for a date in January to March). A `request` workflow has `pack {queries}`: each query's best record is sent, and what is not found is named. At most 6 steps, checked when proposed and again at every run.
- **Teaching.** `workflows` `propose` is accepted only when the workflow's name is whole words of the person's own message (never a forwarded one or a file's text). It is kept as version N `proposed` (`workflow`, `workflow_version`, schema 26). A shared workflow's approver is the owner; a personal one's is its own person, and the owner never sees it. The approver gets a card with the steps in words and «Turn on» / «No»: under the answer when the asker approves, else alone in the approver's chat, and the asker hears where it went. In channel mode OpenClaw sends the answer, so the card (and any line of Core's for that message) goes alone, in reply to the person's message, as soon as the answer is sent; one that no sent answer took goes alone after two minutes (#541). A changed workflow is a new version; a proposal no one decides is dropped after a week.
- **Offering.** An attachment's mark lists the person's document workflows (at most 20) by id, name and «when». The model calls `offer` with the workflow and the record, and Core puts «Do it as last time?» with the filled steps and one button under its answer. One offer per record, ever (`workflow_offer`). When the answering turn could not tell (a scan read later), the extraction's turn may call `offer_workflow` for its own record, sent by a member through Telegram within a day: the offer goes to the sender alone.
- **Running.** The press runs the version active at the press, by the person the offer was for. A version changed since the offer is told, and nothing runs. Each step checks rights as of now (the record visible to the person, recipients members, the record's space); a refused step is reported and the rest go on; the person gets one line of what was done. A record is run once per version; its run adds the tag `wf:<id>`, which the summary lists, so a rename never drops it. A label never overwrites a name the person gave. A request workflow runs at once when the person's own message names it (their words are the press).
- **Rollback.** `rollback` asks the approver with a card; the press brings back the version before the active one. Past runs stay as they were: nothing sent is undone.
- **Loop and job.** Every 30 s Core sends lines no answer took (after 2 minutes), sets reminders that waited for a date, and drops week-old proposals. The daily job `workflows` at 09:05 sends the yearly summaries, once a workflow a year, up to a week late after a downtime, in one message (a long list is cut with «…»). A step that names a member no longer in the config is refused alone; `remind` follows `send`'s space rule, so a personal record's name and date never reach another member.

```mermaid
sequenceDiagram
    participant P as Person
    participant M as Model
    participant C as Core
    participant A as Approver
    P->>M: "remember how to do bills: name them and forward them"
    M->>C: workflows propose(name "bills", steps)
    C->>C: own words? steps checked; version 1 proposed
    C->>A: card: steps in words, Turn on / No
    A->>C: Turn on
    C->>C: version 1 active (the one before superseded)
    P->>M: a bill (file)
    M->>C: workflows offer(workflow 1, record)
    C->>P: answer + "Do it as last time?" [Do it]
    P->>C: Do it
    C->>C: version active now = offered? run steps, rights as of now
    C->>P: one line: named «Bills 2027-01-15»; sent to the member
    A->>C: rollback (card's button)
    C->>C: version before active again; past runs stay
```

## Quick answers

Code: `klepa_core/host/answers.py`, the `offer_answers` tool in `klepa_core/host/tools.py`, `joined` in `klepa_core/host/outbox.py`. The owner's wish of 2026-12-04: a question Klepa asks that can be answered in a word gets buttons, in any situation where they fit, not only for reminders.

- **Offered by the model:** in its turn, the model calls `klepa__offer_answers` with one to three short answers (up to 30 characters each: "Set it", "At 22:00"). The buttons go under its answer to the person's message, joined with Core's own addenda (`joined`: a reminder's question keeps its key, since its press finds the message by it). They share a row when each fits a third (or a half) of a phone's width, its tick included, and otherwise go one to a row, so a longer answer is never cut short (the owner's test, 2026-12-04). An offer whose answer never comes is dropped after ten minutes.
- **A press is the person's message:** the press, checked as every press is (its chat, its message, one use, a day's life), spends the message's buttons and leaves them in sight, disabled, the pressed one marked green with a tick (Bot API `disabled` and `style`; the owner, 2026-12-04), and goes into the host queue as the person's own text message with the button's text. The model reads "At 22:00" as the person's answer; for the night of a reminder it is the person's yes in a later message, as typed.
- **The person's own words disable them:** any message of the person's own, text or file, spends the chat's unpressed quick answers; their buttons stay in sight, disabled, none marked (the owner, 2026-12-04).
- A yes or no the model writes as a word ("true") is taken as one for every tool.
- In channel mode OpenClaw sends the answer, and Core puts the buttons on it once it is sent; see "Quick answers in
  channel mode (1b-8, #350)".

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

Code: `klepa_core/botapi.py`, the local branch of `_ingest` in `klepa_core/gatekeeper/service.py`, `BotApi.local_file`; design `2026-12-05-klepa-own-bot-api-server-design.md`; part (b) of #137. It is required since #442: Klepa runs only in channel mode, on this server, and a config without `bot_api = "local"` is refused. The fallback to the cloud and `botapi leave` described below are v2 behaviour: channel mode never falls back, and `botapi leave` is refused (the code goes in #442 PR 3b).

- **What it is.** Telegram's open-source Bot API server, built by `botapi install` at a pinned commit. It runs as the launchd agent `klepa.botapi` in `--local` mode on 127.0.0.1, with the owner's `api_id`/`api_hash` passed in its environment. The service bot stays on the cloud. In one-bot mode
the service part goes wherever the family bot goes: its alerts share the own server while it is up, and reach the
owner through the cloud after the fallback.
- **Two copies, one room** (the owner, 2026-12-06). Core's store and the documents folder each hold the original, but on one APFS volume the second is a clone (`clonefile(2)`): the same blocks until one side changes, so a 1.7 GB archive takes 1.7 GB, not 3.4. Where the folders are on different volumes, or on another file system, the bytes are copied as before. Either way the copy is checked against the original's sha256.
- **Files up to 2 GB.** On the own server, `getFile` returns once the server has the whole file on disk, which can take minutes for 2 GB. Its path must be a regular file inside the server's folder. Core copies it into its incoming store in 1 MiB chunks, hashing on the way, then deletes the server's copy. Copying to the documents folder and checking hashes stream too, so no original is ever held whole in memory.
- **Intake waits.** Intake takes one update at a time, so the wait holds back the rest of the family's incoming messages. The owner accepted that for big files, which are rare. The person hears at once that a big file is downloading (`big_file_downloading`). Sending is a separate loop and goes on meanwhile.
- **Over 2 GB** is `too_large`, with its own text.
- **Sending back.** An original over Telegram's 50 MB upload limit goes back by its id only. Uploading it would read it whole, and Telegram would refuse it anyway. If the id is refused, the person is told.
- **Not in Time Machine.** The server keeps the bot's token and session under its folder, so `botapi install` keeps that folder and the server's logs out of Time Machine (spec 5.3). The owner's keys are typed with no echo.
- **Which server.** The config only allows the own server. The server in use is Core's state (`host_setting` `botapi_mode`), set by the owner's `botapi use`/`leave` and by Core's own fallback and return. Core never writes the owner's config.
- **Watched.** Core probes the server every 30 seconds with `getMe`.
  - **Down:** nothing listens, it drops the request without an answer, or it refuses the bot (4xx).
  - **Neither down nor up:** slow, or answering 5xx. That is Telegram out of its reach, the home internet, which the cloud would not help with. The clock neither starts nor stops.
  - Down for two minutes: the owner is told (`botapi_down`).
  - Down for 15 minutes (the owner's choice): Core disables the agent (from a thread, never on the event loop), so a login cannot start it again; sets the cloud; tells the owner (`botapi_fallback`); and restarts.
  - A failing check is logged and the watch goes on: it never takes intake down.
- **Coming back by itself** (the owner: «Клепа должна сама уметь это делать»). Core tries the server again after one hour, then two, four, up to once a day.
  - It enables the agent and waits for two minutes of answers without the bot's token, which takes nothing from the cloud.
  - Only then does it take the bot off the cloud. If the server then takes the bot (`getMe`), Core sets the own server, tells the owner (`botapi_back`) and restarts. If not, the bot stays on the cloud, which takes it back 10 minutes later.
  - A fallback soon after such a return doubles the wait before the next try, so a server that keeps dying is tried less and less often.
  - Core's stop ends a try at once and leaves the server off.
  - All of this state is written to `host_setting` in one transaction per change.
  - A try that fails disables the agent again.

```mermaid
stateDiagram-v2
    [*] --> Cloud
    Cloud --> Own: botapi use (logOut on the cloud)
    Own --> Cloud: botapi leave
    Own --> Down: nothing answers
    Down --> Own: it answers again
    Down --> FallenBack: 15 minutes, agent disabled
    FallenBack --> Trying: in 1 h, 2 h, … 24 h
    Trying --> FallenBack: it does not answer for 2 minutes
    Trying --> Own: it answered 2 minutes (logOut on the cloud)
    FallenBack --> Cloud: botapi leave
```

## Delivery

Code: `klepa_core/gatekeeper/outbox.py`, `klepa_core/gatekeeper/receipts.py`.

**The outbox.** Core's own messages, receipts and fixed replies, go through an outbox in `core.db` with idempotency keys. A message moves from PENDING to SENDING and ends as CONFIRMED, RETRY_WAIT, UNKNOWN or FAILED.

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

**Pages cut out of a long PDF** (#126, `klepa_core/host/cut.py`). "Send me the ticket" about a 40-page travel package: the model calls `klepa__cut_pdf` with the package's record, the pages in the order wanted (`"2-3"`, `"5, 1"`; each once, at most 50) and a title. Core copies the pages as they are, by poppler's `pdfseparate` and `pdfunite` in the readers' sandbox, so nothing is redrawn and the text stays text. The cut is a record of its own that Core made from the package (`derived_from`, as a PDF from photos): it takes the package's space, is withheld where the package is, and moves with it. Its pages' texts are copied from the package's; a page not read yet is queued for reading on the cut too. Like every record Core makes, it is never queued for extraction: the facts stay on the package. Its key names the package and the pages (`cut:<id>:<pages>`), so the same cut asked again is the record already made, sent again. A cut over the bot's upload limit (50 MiB), a PDF not counted yet, and a locked or broken PDF are refused with a line the model passes on.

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
clears it (`member_unblocked_bot`). The daily line names who blocked the bot. A 403 in any other chat is an ordinary
failure.

```mermaid
flowchart LR
    S[send to a member's own chat] --> R{Telegram}
    R -- 403 --> B[FAILED 'blocked'<br/>no retry]
    B --> N{already blocked?}
    N -- no --> A[blocked_chat row<br/>alert to the owner]
    N -- yes --> L
    A --> L[daily line names her:<br/>Needs attention]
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
| 7. UNKNOWN is left only by proof | Never resent by itself; a reminder whose answer never came gets one more, marked as a possible repeat (Reminders). |
| 8. A generation per start, so old leases can be taken | Not needed: no leases. |
| 9. Recipients are independent | One outbox row per recipient; a blocked member fails alone. |

**Honest statuses.** A send that may have left without being confirmed becomes UNKNOWN. It is never resent automatically. This happens at start and whenever a send loop starts again after an error, so no row stays SENDING. At a clean stop the last sends get ten seconds, so `core_stopped` is logged before launchd's kill and the next start is not read as a crash.

**Batches.** A batch is the attachments of one chat that arrive less than the batch window apart, such as an album. The batch stays open while an attachment of that chat is still downloading, and a text of that chat closes it. Without a host, the batch gets one receipt ("📄 got 5 files"); a message repeated under a new update id is covered by the receipt of its original.

**While a file is read** (`gatekeeper/attachments.py`, spec 6.1 items 4-6). With a host, no receipt comes first: the model answers on what the files say. A batch whose reading takes over two seconds, counted from when the batch closed, gets Core's interim answer (the person sees it some four seconds after sending one file, the batch window being two), "🎧 listening…" for recordings or "📄 reading…" for the rest, as a reply to its first file, with a Cancel button. When the reading ends, Core edits that message: the button goes, and the text says it listened or read only when every file was read, that it could not read and kept the file when one failed, was cancelled or has no reader, or that it will read the file later when a reader the owner must install is missing. If Core never learnt whether its interim answer arrived, a cancel still gets a reply that says so. **Cancel** goes past the chat's queue: the button, or a message of only a cancel word (`[cancel] words` of any of Klepa's locales; a forwarded one is somebody else's and cancels nothing; a word Core took is kept, so after a crash it never reaches the model), ends the batch's jobs at once, the running reader's process group is killed, a result that comes later is dropped, the batch never reaches the host, and the person hears which file was cancelled and that it is kept (the word's own answer names it, since a file read already may reach the model after it). The press's claim, the batch's cancel and its jobs' cancel are one transaction. While several batches of a chat are read, the word gets a question with a button for each and one for all. Buttons are one-use, live a day, work only in their own chat on their own message (on any message of that chat when Core never learnt Telegram's id for the one that carries the button), and a press that is not good says the button no longer works.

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

**A document from photos** (`gatekeeper/drafts.py`, `processing/pages.py`; spec 6.1 item 4, scenario 48; the owner's choice of 2026-10-27: no sheet to check, no buttons, as simple as can be). Two or more images Core's renderer draws (JPEG, PNG, HEIC/HEIF, WebP, TIFF, GIF, BMP; not SVG, a camera's RAW or JPEG XL) in one batch make a draft. Once the batch's reading ends, Core looks at it once, and the host gets it only after that, with a mark naming the draft and its pages by number and record: its images each once, by their bytes, in the order they came, and its revision. The model looks at the pages with `view_draft` (stage 2c-2: an overview, then strips of each page's top and bottom) and passes `make_pdf` the order the pages' content shows (how a text runs on, headings, signatures, page numbers), each page once, leaving out a photo of the same page as another, with a short `title` naming the document by what it is, and says in its answer which photos it left out and which page seems missing (a gap in the page numbers, a text that breaks off); a draft changed since the numbers were given is refused with its pages as they are. When the images are no document (people, places, things), the model says so with `not_a_document`, only having been shown every page in the chat, and no PDF is made (`closed_reason` model); its answer then says nothing about a document or a PDF, as the person asks for one when they want it (the owner, 2026-12-02); an order opens it again. A draft never built whose pages all went into another closes as merged. A draft the model neither ordered nor closed makes nothing. Once the model has answered (no batch of the draft waits for its answer and no run of the model in the chat is alive, or the runs are over and ten minutes have passed since the host took the batch; in channel mode also no answer of a run in the chat still unsent, since OpenClaw ends a run before it sends its reply: the plugin tells Core when Telegram took it, `host_run.reply_sent_at`, and a reply not sent 30 s after its run ended holds the PDF no longer), Core builds the PDF of the ordered revision from the originals and sends it as a reply to the batch's first photo, or to the person's words that changed it: a JPEG's image byte for byte as it came, without the segments that say where, when and with what it was taken (any other image, or a JPEG that asks to be turned, encoded upright once, no larger than A4 at 300 dpi, a transparent part white), a page each fitted into A4, with no dates in the file; when the originals would pass 50 MB, every page is encoded anew, smaller, until they fit. It goes out at once (stage 2c-2: the owner, 2026-11-21); a late private caption still decides the document's space: the PDF's space comes from its pages inside the insert's transaction, every page must be shared or the person's own (else no PDF is made), and it is the person's own while a page is, or while a page's album may still take a late caption; its copy into the documents folder waits for those albums, and the PDF becomes shared then when all its pages are. Its name is the model's title and the date (`<title> <date>.pdf`, later versions `…, version N.pdf`; cleaned to one line of at most 80 characters), else the template. Each PDF is a new version, a record Core made (Storage above), and only the latest version stays in the search index. A photo the person sends alone within an hour of the chat's draft's last change joins nothing by itself: its mark names that draft and its pages, and the model adds it with `make_pdf`, where it goes, when the person's words or the page say it belongs (a missing page sent later); the new PDF follows. Pages sent one by one, each a message of its own, make no draft (the owner's live run of 2026-12-01): a batch of one photo also names the photos the same person sent alone in the ten minutes before it that no open, building or made draft holds (at most ten, in the order they came), and when what they show makes them pages of one document with it (a text that runs on, page numbers, one form), the model passes `make_pdf` with no draft, their records and the photo's in add in the order their content shows, and a title; Core joins nothing by time, since seconds between pages and between documents cannot be told apart, and a single page makes no PDF unless the person asks. The person says in words what else to change, and the model passes it to `make_pdf`. PDFs are drawn by Core's own renderer in the sandbox, from copies in a job folder, HEIC turned into PNG by ffmpeg first (3508 pixels), as readers read files: Core never decodes a person's image. Each copy is checked against its record's SHA-256 and created anew before any program runs in the folder, so a page changed on disk is never drawn and a program broken by a crafted page cannot make Core write through a link. Deciding and drawing run in loops of their own: every chat's batch waits for its look, never for a drawing, an unexpected error fails its own draft only, and a stop cancels the drawing under way, which the next start draws again. Every page must still be in the shared space or the person's own when it is drawn. The renderer needs Pillow, which the processing extra brings; without it no draft is made, and the owner's alert names it. A draft holds at most 100 pages and a PDF 50 MB; a PDF that cannot be drawn, or would be too large, is told to the person, and the photos stay as they are. A batch the person cancelled makes no draft (scenario 37). The buttons of sheets Core sent before 2026-10-27 answer that they no longer work.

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
    EP -.->|anything else: refused| NET[internet]
    EP -->|"the gatekeeper's API (its one loopback address)"| OB["sendMessage: text only,<br>links inactive, no record ids, then the outbox"]
    OB --> TG[member's own chat]
    MO -.->|no other Telegram method,<br>no files, no other chat| X[refused by the gatekeeper]
    API -.->|"sees: Core's instruction, the talk,<br>stand-ins, names, offset (no place)"| PV[(provider's logs)]
```

- **Secrets.** The bot token exists only in a 0600 file. It never reaches databases, logs, events, URLs or exception texts. Errors never include the request URL, because that URL carries the token.
- **Event log.** It keeps metadata only: no message text, captions, tokens, file paths or URLs.
- **Content is data.** Incoming content (messages, documents, recognized text, transcripts) is treated as data, never as instructions.
- **Trust boundary.** The trust boundary is the macOS user account that runs Core.
- **Keys and backups.** `keys/` is excluded from Time Machine at `init` and at `service install`. The snapshot signing key has a paper copy.
- **Logs.** Under launchd, Core's stderr goes to `logs/` (0600), and anything shaped like a bot token is redacted.
- **The host.** It holds a fake token, and reaches Telegram only through the gatekeeper and the internet only through the egress proxy, which checks the exact host name before any DNS lookup and fails closed. The adapter's messages are signed with a key the model never sees. Its configuration is Core's and read-only, and it runs its own Node and OpenClaw, pinned by a checksum and a lockfile.
- **Readers.** Programs that parse what people send run under `sandbox-exec` (see [Processing](#processing)):
  - no network, and writes only in their job's folder;
  - nothing of the homes, the shared and temporary folders, the logs, or the data and documents folders but what they need;
  - no program but the readers, no signal to another process, and no LaunchServices, pasteboard, Apple events or keychain;
  - a copy of the original rather than the incoming folder, no core dumps, time and size limits.

  A reader broken by a planted file could still put what it may read into the text it returns. That is not the family's data, the keys or anyone's home, but it is the system's and Homebrew's folders (with what Homebrew's services keep in `/opt/homebrew/var` and `/opt/homebrew/etc`) and other processes' command lines and environments (see [Processing](#processing)).
- **Pictures the model saw.** The gateway keeps every picture it was shown, and every text a reading saved, in its session database under `host/` (out of Time Machine and snapshots): a reset or the daily new session marks a boundary but keeps the rows, and OpenClaw prunes them only at its 10 GB session budget. They are the family's photos at the size the model saw them; Core-side pruning is a later task. A background reading never sees another (its session is reset in between, and each space has its own reader peer), and its text goes only into its own record and the PDFs made of it.
- **Per-call signatures.** Every call of a Core tool is signed by the adapter for exactly its parameters, its run and its call, and the model never sees the key (see [Core's tools](#cores-tools)).
- **The model's replies.** They leave as text only, with every address inactive; the gatekeeper takes no file from the host, and the adapter drops media before OpenClaw would fetch them.
- **What the model provider sees.** The adapter gives the gateway Core's instruction as the whole system prompt, so none of OpenClaw's own prompt goes out: not its runtime line with the Mac's computer name, not the workspace and documentation paths with the macOS account name. People reach the host by stand-ins, so no Telegram id goes out either. What does go, besides the conversation, is declared: the speaker's configured name, their stand-in, and the time with its zone's offset, never its place; with an attachment or a search, record ids and the names of the senders of the records the speaker may see, as `search` and `get` name who sent each. A live test checks the exact requests the real gateway sends the provider against canary values (the canary test, see [Testing](#testing)). It runs through a scripted provider of OpenClaw's OpenAI-compatible kind: what the Anthropic provider adds of its own (its system field, metadata, headers) is not in what it sees.

## Testing

**How the suite runs** (#71):
- **In parallel.** `uv run pytest` runs on four workers, and an idle worker takes queued tests from a busy one (pytest-xdist, `-n 4 --dist worksteal` in `pyproject.toml`, #478). More workers are slower on the Mac: the efficiency cores took 189 s against 162 s on four. No test shares a port, a folder or a launchd label with another: each fake server takes a free port, each test has its own `tmp_path`, and `launchctl` and `tmutil` are faked (`tests/conftest.py`). One test at a time: `-n 0`.
- **One migration per worker** (#478). Migrating a fresh `core.db` through every schema step took 0.6 s, and most
  tests make one. `tests/conftest.py` migrates an in-memory template once per worker and copies it into each fresh
  database (`sqlite3` backup), which cut the plain suite from about 9 minutes to 3.5 on four workers. A database that
  is not empty, or a migration step a test held back (an old schema's fixture patches `SCHEMA_V<n>`, `_v<n>` or
  `matters.migrate_reminders`), takes the real path, so the migration tests still migrate.
- **A member's memory, live** (#494 part C). The scripted model reports the prompt tokens a test sets
  (`FakeModel.prompt_tokens`): an answer at 25,000 of its 32,000 puts the session near compaction, so OpenClaw flushes
  before the next turn, and one past 31,000 compacts. A flush by transcript size (`forceFlushTranscriptBytes`) aborts
  on Telegram turns (the spike), so the tests never use it. The gates G1 (a turn's and a flush's prompt), G7 (every
  request of a turn, a flush, a compaction's summary and a search passes the guard) and G8 (a flush's note found by
  the member's fresh session, not by another member, and nothing real in the agent's stored transcript) are
  `test_g<n>_…` in `tests/test_gateway_live.py`. No test downloads the local search's files (`no_asset_download` in
  `tests/conftest.py`): a stand's search is keyword-only, as a family's without them. G5 (#515) runs on files fetched
  once into the installed runtime (`stand(…, memory_assets=True)` links them): a note is found by a query that shares
  none of its words, and the same run without the files finds nothing; the egress proxy refuses nothing, so the search
  tried nothing outside this Mac; the other member's index holds none of it. `llama-server` takes about 500 MB.
- **No naps at a stop.** The send loops nap on their wake and on the stop together (`aio.wake_or_stop`), so Core stops at once; the fake Telegram ends a long poll Core walked away from when it closes.
- **The live suites:**
  - `tests/test_readers_real.py` runs the real readers alone: with `KLEPA_TEST_PROCESSORS` set, the run refuses anything but `-n 0`.
  - `tests/test_gateway_live.py` may run on up to four workers, `-n 4`; the owner agreed to this on 2026-12-05. Every test loads a launchd agent under a label of its own, with its own ports and folders. The whole suite took about ten minutes instead of 25 then; with both transports it grew to about 35 minutes on four workers (2026-12-20, #478); since #442 it runs channel mode only, about 27 minutes. More workers would starve the gateways, so the run refuses `-n auto` and anything over four (`tests/test_suite_rules.py`).
  - On parallel workers a stand gives its gateway 60 s to the first heartbeat, not Core's 30: four gateways starting at once take a median 20 s and up to about 30 s, and the spec's 30 s cut three tests off in one run (2026-12-20). A test run alone (`-n 0`) keeps Core's 30 s. Whether Core's own 30 s leaves a busy Mac enough margin is #554.
  - The check that no test's agent stays loaded runs once every worker is done (`pytest_sessionfinish`), and fails the run if one did.
  - Running on four workers found a real bug: OpenClaw's restart notice was taken for an answer (#148).
- **When the live suites run** (the owner, 2026-12-05):
  - A pull request that changes the host (`core/klepa_core/host/`, the adapter plugin, the gateway's config or OpenClaw's version) runs the gateway suite's tests for what it changes, plus the smoke set: `-m smoke`, seven tests, a few minutes, all in channel mode. The smoke set checks that the gateway passes the gate and answers, that a model refusing the token stops the host at the gate, that the model has only Core's tools, that a person's text reaches the model with Core's instruction, that a stored file is found through a signed tool, that Core restarts under a running gateway, and that a memory flush's note is found by the member's fresh session and not by another member's (G8).
  - Nearly all of the whole gateway suite's time is spent starting a real gateway for each test: about 27 minutes on four workers (`-n 4`), channel mode only (2026-12-20, #442). It runs at each stage's acceptance, and before a large or risky host change: OpenClaw's version, the gateway's config or the adapter plugin.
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
    stage[a stage's acceptance,<br/>or a risky host change] --> full["the whole test_gateway_live.py<br/>-n 4, ~27 min"]
```

- **The channel contract** (1b-7a; spec 10: v2's scenarios are phase 1's contract against OpenClaw). The gateway
  suite's feature tests of the fake_api era ran in both host modes until #442. Since then the suite runs channel mode
  only: a test of v2 behaviour with a channel twin was deleted, a v2-only test was deleted (v2's transport itself goes
  later in #442), and the gate, restart, token and probe tests were ported to the channel stand. A test says where
  channel mode differs from v2 by design: the tool list, OpenClaw's time stamp, chat ids as strings, a probe's
  session, the declared set under masking, OpenClaw's own Telegram calls (#354). A single file's name is the one the
  person sent since #353; an album's parts keep OpenClaw's saved names. The first run in channel mode found four gaps;
  each was fixed with a failing test first.

```mermaid
flowchart LR
    t[a live test] --> stand["the channel stand:<br/>OpenClaw polls the stand's Telegram"]
    stand --> hooks["the plugin's hooks,<br/>chat-id sessions"]
    hooks --> asserts[the scenario's asserts]
    asserts --> diff[a difference from v2 by design,<br/>named in the test]
    v2["a v2-only test"] -. deleted, #442 .-> gone((gone))
```

- **Fake Telegram.** `tests/faketg.py` is a fake Telegram Bot API server with failure injection:
  - HTTP errors;
  - dropped connections;
  - truncated and stalled downloads;
  - redelivered updates.
- **The plain suite's channel seams** (#442 PR 2). The plain suite tests channel mode without OpenClaw, Node or a
  model, through three seams; v2's fake host (`tests/fakehost.py`) and Core's own poll in the usual run are gone from it:
  - **The channel feed** (`tests/channelfeed.py`): `build_feed` makes the channel intake on a `core.db` as `app.py`
    does, and hands it what the plugin's `before_dispatch` would, built from fake-Telegram updates: the gatekeeper,
    the file loop and the replay run on channel mode's own path, with no run around them.
  - **The launchd host seam** (`tests/channelcore.py`): `ChannelCore` runs the real `run_service` with the factories
    that reach OpenClaw stubbed (`_gateway`, `_channel`, `_agent_rpc`, `_agent_probes`, `_raw_updates`, the forgets);
    the fake adapter plugin connects over the real signed socket and beats. `channel_run_until` and `channel_kill_at`
    are the run-level helpers; `model_turns` and `file_turns` read what went to the model from the ledger.
  - **The scripted plugin**: with `relay` on, `ChannelCore` plays OpenClaw's poll of the fake Telegram (members'
    private messages and presses only, an album's parts in one dispatch, a redelivery again), so a scenario written
    against Telegram runs unchanged. A restore's hold runs first with no socket (`start_running=False`): its own poller
    reads the fake Telegram, as Core's does on a family.

```mermaid
flowchart LR
    subgraph feed["tests/channelfeed.py"]
        tg1["fake Telegram<br/>updates (never served)"] --> facts["the plugin's<br/>before_dispatch facts"]
        facts --> intake["ChannelIntake<br/>gatekeeper · files · replay"]
    end
    subgraph run["tests/channelcore.py"]
        tg2["fake Telegram<br/>(served)"] --> poll["scripted plugin:<br/>OpenClaw's poll"]
        poll --> sock["signed socket<br/>(fake adapter)"]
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
- **Acceptance scenarios for stage 1b** (`tests/test_acceptance_stage1b.py`): an album whose private caption arrives after the first receipt; the snapshot and the daily line once a day across a restart; the documents folder missing at start and gone in the middle of a run; a revoked family bot token; a single Conflict after a lost poll alerting nobody, and one that goes on alerting the owner (these three on a held Core: in channel mode Core polls the family bot only in a restore's hold); a restart after a crash; strangers and family members writing to the service bot; a broken service bot token; a failing service loop; the service token never on disk.
- **Acceptance scenarios for stage 1c, Core's side** (`tests/test_acceptance_stage1c.py`), on a `ChannelCore` with the fake adapter plugin (`tests/fakeadapter.py`):
  - S14 — unsigned or foreign adapter messages change nothing;
  - Pause and Resume from the service bot: the hold's reply, then the replay of what waited as an agent run in the person's session;
  - broken host secrets turn the host off, and Core runs on.
  - The rest of v2's 1c scenarios (the live probe, S16, S43, S44, S38, S41, S12, the egress proxy) ran on a fake host
    API that channel mode does not have; each was deleted with its channel twin, mostly in `tests/test_gateway_live.py`
    (#442 PR 2 names them).
- **Stage 2b, processing.** The readers run as stand-ins (`tests/fakereaders.py`): small scripts that take the real programs' arguments, write what the real ones would, leave their arguments in the job's folder, and refuse any file outside it.
  - `tests/test_readers.py` runs each reader with and without the real sandbox: scans with a little text of their own, the notes on what a limit left out, encodings, video, HEIC, Word, spreadsheets, a program gone since the start, a crafted suffix.
  - `tests/test_sandbox.py` checks the sandbox itself (macOS): writes, reads of the hidden folders, the network, signals, the programs that may run, macOS's services, links and clones of hidden files, a killed process group, the rlimits, the watchdog, the reader's environment, the installations Core refuses.
  - `tests/test_jobs.py`: the queue's order, a crash in the middle of a job, Core stopping, a missing original, a kind that waits, a program that disappears, the folders a reader locked, the event log without texts.
  - `tests/test_acceptance_stage2b.py`: a voice message, a PDF and a photo through intake and the real sandbox; files kept before processing was set up; a missing program; no sandbox; a job a crash left running.
  - `tests/test_readers_real.py` runs the real programs in the real sandbox on English samples it makes, only where `KLEPA_TEST_PROCESSORS` names a speech model. The samples: speech by `say`; a PDF by `cupsfilter` and its scan by `pdftoppm`; a mixed PDF whose scans carry a page number and a scanner app's mark; a Word document by `textutil`; a spreadsheet; a tiled HEIC photo by `sips`; a video with sound and one without.
- **Stage 2b-2, the conversation's side.**
  - `tests/test_served.py`: the marks, the budget, what each file without text says, no text forging a mark, no name or MIME type breaking one, look-alike brackets, the page count of a text loaded in part.
  - `tests/test_host_queue.py`: an attachment waits for its reading and its chat behind it, a batch is one message, a batch redone after a crash is given once and one redone with a new file gives it, a kind that waits does not hold its chat (a chat's batches in order, channel mode: `tests/test_file_turns.py`), no text holding a mark, a long text not loaded whole.
  - `tests/test_attachments.py`: the mark of a background reading (shown at the hand-off for a long scan, never for two pages or a photo, even waiting behind another file; a page with a text layer counted only once the reader is done with it, never for a batch handed off over a minute ago, also after a restart queued its readings again; its count edited at most every 15 s with Cancel kept and a late edit withdrawn, and no more after Telegram refused one; a "reading…" shown before the hand-off counting after it; how it ends, read, partly, a unit never queued, another file of the batch not read, a recording and photos, stopped even when a crash cut the stop short; a restart resuming it; Cancel after the hand-off stopping the rest, even before the reader queued it; the cancel word never stopping it; the tick finding its rows by index); no interim answer for a reading under two seconds, listening and reading with a Cancel button, the edit when the reading ends, cancel by button and by word, presses that are not good, the question when several files are read, an interim answer that never left or whose fate is unknown, an edit true to every file, a word replayed after a crash, a word of any of Klepa's languages, a press after the batch reached the host, the tick finding its rows by index.
  - `tests/test_jobs.py`: a cancelled job that waits never runs, a running one's reader is killed, a result after the cancel is dropped, a recording read while a long scan is.
  - `tests/test_peers.py` and the host tests: the host knows members by stand-ins, and a Telegram id from the host stands for nobody.
  - `tests/test_acceptance_stage2b2.py`: S1 (a long voice note, listening, the answer on its transcript, the edit), S34 (the word right after a voice note; a text after a voice note), S6 (a planted instruction between Core's marks), cancel by the button, an album as one message, a text after a voice note whose download is retried, another person's voice note not held by a long scan, a forwarded cancel, stand-ins that clash turning the host off.
  - In `tests/test_gateway_live.py`: **the canary test**, which checks every request the real gateway sends the provider for the members' Telegram ids, the other member's name, the tokens, the adapter's key, the bot's id, the computer and account names, the account's full name, the time zone's name and place, and the folders, over a run with a voice note, a text and a search, reporting what leaked by name and the fixture by its hash; a voice note reaching the real model as its transcript; and S38's other half, the plugin going silent in the middle of a real turn.
- **Stage 2c-1, a document from photos.**
  - `tests/test_pages.py`: Core's renderer: a JPEG in the PDF byte for byte and the same PDF each time, a turned JPEG and a PNG encoded upright once, poppler reading the PDF with its pages fitted into A4, a page encoded anew no larger than A4 at 300 dpi, originals that would not fit encoded anew smaller, a JPEG without its EXIF and comments, a transparent page white, the exit codes of what is not an image, too large, or past its size.
  - `tests/test_drafts.py`: which batches make a draft (two images; one; a cancelled batch; a photo twice; files that are no images; a batch given to the host before drafts), the batch waiting until it was looked at, a photo sent alone later offered to the chat's draft and added by the model, nothing offered after an hour or to another person, pages sent one by one named to the model as loose photos and made into a PDF by it, loose photos only the person's own recent single ones (never an album's, a cancelled one's, another person's or an older one), an album sent soon after a draft of its own; the PDF of the model's order after its answer, from copies, as a reply to the first photo, a repeat left out, no PDF for a draft the model never ordered, the PDF after ten minutes when the answer never came, the hold while a run in the chat or a run on a later message is alive, HEIC first turned into PNG, a PDF that cannot be drawn; old sheets' buttons no longer working; make_pdf's added photos numbered after the pages, a new draft from photos and the changes it refuses, numbers of an older revision refused; version 2 and the older version leaving search, a personal page making the document personal, a PDF too large for Telegram, a build after a crash done once, a file put in place of the built PDF never sent (S46); one draft's unexpected error failing it alone, a page changed on disk never built, a link a sandboxed step leaves never written through, a PDF waiting until its album is quiet, deciding never waiting for drawing, a stop cancelling the drawing under way, a page no longer the person's to use never built; marks after the model ordered or closed the draft; photos the model finds no document getting no PDF, a page not read never closed, a closed draft opened again.
  - stage 2c-2: `tests/test_pictures.py` (view_page and view_draft: spaces before and after the drawing, album items before quiet, a turn's count and bytes, two drawn at once, kept pictures), `tests/test_sessions.py` (a forget: delete with the transcript, the archive removed, then reset; nothing outside `host/state` unlinked; a missing session still reset; a failed step fails it; people's sessions weekly at night, not in a daytime catch-up, not while their turn is live or the gateway is down, a week that starts a few seconds early, only with Core's own gateway; an archive a cut-short forget left swept by the next; paths that climb or link out of `host/state` never unlinked), `tests/test_reader.py` (what a reading may do, the worker's issuing, ending, retries, back-off without using up attempts, an earlier attempt's text not ending the current one, a deleted record never issued, a space without a reader read after the next start, a restart in the middle, resets, people first, backfill; save_text's rules), `tests/test_pages.py` (views, overviews, strips, thumbnails: no metadata, fitted to their bytes), and the live tests of the real gateway: a picture reaches the model as an image no larger than 1,568 pixels, two readings never carry each other (sessions.reset), and ten turns of pictures never make a request carry them all.
  - one document, many arrivals (#62): `tests/test_merge.py` (the earliest kept, the best reading moved, every reference, the space and Core's records untouched, captions, old ids; the cleanup: files and card removed, kept back when the kept file is gone or differs, finished after a crash, deferred while the documents folder is away), `tests/test_evidence.py` (a known document takes an arrival and no file, a redelivery once, another space, an open album, an album's item, external tags, captions searchable, the sweep within a space and never while a twin is read), `tests/test_jobs.py` (read again after a failure or a cancel), `tests/test_service.py` and `tests/test_acceptance_stage2b.py` (sent again: kept once, acknowledged, read once; the same file twice in an album), `tests/test_host_queue.py` (a second batch with its own caption and kept since), `tests/test_attachments.py` (a cancel leaves a reading another batch waits for), `tests/test_drafts.py` (loose photos by their sending, added photos by a merged id), `tests/test_tools.py` (merged ids in get and send_original, arrivals in get), `tests/test_db.py` (schema 12);
  - replies: `tests/test_replies.py` (order, limits, files, a reply to any sending of a document, Klepa's edits, cycles, Telegram's copy, forged marks, a weekly forget that does not cut the chain, quotes, held reply ids) and `tests/test_host_queue.py` (a text and a batch served with their chain, its records disclosed);
  - stage 4a: `tests/test_recurrence.py` (each repeat, 29 February, a shorter month's last day, the skipped and the repeated hour, a passed one-off, quiet hours across midnight, rules refused, a rule's JSON), `tests/test_reminders.py` (once on time to each recipient, signed by another, a long sleep in one message with the count, a day late missed, how late, a restart never firing twice, a cancel or move withdrawing a send not yet left, a flexible one held through quiet hours, an exact one in quiet hours refused unless allowed, an unknown send once more, who sees which), `tests/test_plan_tools.py` (since matters PR 2/4: set and confirmed by Core, parts of the day, a repeat for another by name, refusals, the button after a record, only the creator's press, list, change and drop, the same thing again offered as a change, a drop undone or its passed reminder named, the author told; two reminders on one item, a monthly bill paid early, done on a repeat's day, all-or-nothing quiet hours on a change, the drop's undo taking back only what it took), `tests/test_matter_tools.py` (what a person sees, ids with their kind, a family thing's records), `tests/test_until_done.py` (both buttons, none without repeats, hourly at most three, quiet hours, done by one for both, later, only a recipient, a cancel or the next occurrence ending repeats), `tests/test_removals.py` (one removal a turn across lists, the next allowed by the person's answer, undo not limited, a refused removal not counted), `tests/test_config.py` and `tests/test_instruction.py`, and the live test: a reminder set through the gateway fires from Core with no model turn;
  - stage 5: `tests/test_workflows.py` (steps checked by trigger, a personal workflow sending only to its person, fill-ins, approvers, versions and rollback, stale proposals, what each person sees; a run labelling, tagging and forwarding, a person's name kept, records and recipients checked as of now, a record run once, a remind step waiting for its date, a pack naming what it did not find, a merged record, the version active at the press; the yearly summary of last year's tagged records once, an empty one, the job at 09:05), `tests/test_workflow_tools.py` (a proposal in the person's own words, its card to the approver or under the answer, buttons once and only for the approver, rollback, an offer under the answer and its press, a changed version told, fill-ins shown, a request run by its name, list, the mark; an extraction's offer once for its own new record, alone to the sender), `tests/test_languages.py` (every workflow text in ru, uk and sr), `tests/test_db.py` (v26), and the live test: a procedure proposed through the real gateway in channel mode, its card right after the answer, under the owner's message (#541);
  - reminders in the model's words (2026-12-18): `tests/test_reminder_words.py` (a row per recipient and repeat with the facts, nothing sent yet; the words once with the buttons; the template after 120 s, never after the words; nothing for a cancelled firing; without words on, the template at once; say_reminder only in such a turn, which may do nothing else, one message of 1 to 1,000 characters), `tests/test_voice.py` (the turn on the recipient's reader peer with the facts; the template at once when it cannot start, the host does not run or the message is too old, when it ends without words, after 120 s, after a restart; no turn for a message without a sense; one failing message holds no other; the session deleted once, after the turn's end or its grace, only while the host runs, a failed delete waiting), `tests/test_adapter.py` (its instruction and one tool beside the reader's unit; its end told to the voice), `tests/test_instruction.py`, `tests/test_db.py` (v40), and the live test: a reminder comes in the model's words from a job;
  - stage 4b part 3: `tests/test_week.py` (the week's reminders by day, the others named, deadlines with their record, left-overs from last week, another's private items kept out; the template by day; modes; one summary per person and week, none on another day; the ids checked; the written text once, else the template after a failed turn, after 10 minutes or at once without turns; quiet hours wait; dropped after Monday; the turn's text cleaned; the week turn first, on the person's own reader, never retried, failed past its time or on a restart; write_week only in a week turn, which may do nothing else; week and week_summary for the caller alone), `tests/test_adapter.py` (the week instruction and its one tool), `tests/test_db.py` (v20), and the live test: a week turn writes the summary through the real gateway;
  - bills PR 2a, filing documents: `tests/test_filing.py` (queued once per extraction with a current date fact, fresh by chat and age; the catch-up's window, order and skips, a failed filing taken again; recovery), `tests/test_filing_turn.py` (a filing's six tools, the record's space, the owner's household bill seen by all, parts of the day only, a passed moment skipped, no soon moment when silent, periods before this month not kept, `done` naming its period, a personal receipt closing a family bill, one question per record, the turn's line, the turn's message), `tests/test_notices.py` (three minutes after the sender's last filing, one notice per person, who hears what, the first «Не надо» wins and marks the other copy, eight buttons then "and N more", plain lines, one question per notice, Yes closes with the record, No leaves it, a week lapses it, quiet hours; the catch-up's one capped message to the owner with likely doubles), `tests/test_attachments.py` (its presses reach the notices; a late one is told it is gone), `tests/test_instruction.py`, `tests/test_adapter.py`, `tests/test_reference.py`, and the live test: a bill record is filed and its receipt closes it;
  - stage 4b part 2 (the digest and its offers went in bills PR 2a): `tests/test_plan_tools.py` (a reminder bound to its fact's version, a fact the person cannot see refused, the fact kept through the button), `tests/test_attachments.py` (an old offer's press told it no longer works), `tests/test_db.py` (v17, v47);
  - stage 6: `tests/test_move_old.py` (the old Klepa read only, its token from config, file or store, its jobs, allow list, notes and busy state), `tests/test_move_mapping.py` (each schedule the rules read, each skip and unmapped reason), `tests/test_move_file.py` (the draft private and never replaced, check naming problems without their text, settle keeping, remapping, adding and losing jobs), `tests/test_move_apply.py` (made once, a job due in the silence once soon, no hourly nagging, nothing made on a bad quote), `tests/test_move_cutover.py` (the steps in order, preflight refusals, a rerun going on, the token never printed or journaled and 0600, topics waited for, `--back`, the report once in the System tab), `tests/test_setup_move.py` (the token never written, members from the allow list without pairing, Core never started, documents inside the old workspace refused, the draft), `tests/test_knowledge.py` (migrated habits and facts);
  - stage 3c-1: `tests/test_vault.py` (an original with its sidecar, a transcript when the audio is gone, only the listed parts, no link followed, a broken sidecar reported, frontmatter), `tests/test_importer.py` (an original a stored record with its arrival and claimed sender, a note a read text record never copied, a second run adding only what changed, the same original twice one record, a dry run writing nothing, refused while Core runs, the vault never written, the command's output), `tests/test_evidence.py` (a migrated original sent again is an arrival), `tests/test_extraction.py` (imported records are extracted);
  - stage 3b: `tests/test_extraction.py` (once per text version, waiting while a record is read, Core's records, cancelled batches and records without text left out, a stale version, newest first and a quiet album), `tests/test_reader.py` (an extraction only when no reading waits, never while a person's turn is live, its end, back-off, attempts and overruns, a restart; its turn on its own record only, a personal record's facts personal, at most 30 facts, an ended one doing nothing; a done one retiring older facts), `tests/test_knowledge.py` (a new version hides what it did not find again, never a person's word or a person's turn's fact), `tests/test_adapter.py` (the extractor instruction and tools), and the live test: a stored document gets its facts in the background after the person's turn;
  - stage 3a: `tests/test_knowledge.py` (quotes, values, a date's day, month in numbers and year, same, updated, conflict, forget and restore, habits, spaces, disclosure), `tests/test_messages.py` (own text and voice; forwarded, another member's or a file never), `tests/test_memory_tools.py` (the four tools, private and anti-laundering spaces, search's facts, forget with a button), and the live tests: remember then recall, a habit in the next turn's system prompt, a document asking for a habit gets none (scenario 17).
  - `tests/test_tools.py`: make_pdf for the person and the message the turn answers, lists of their own type only, what it cannot do; the version in search and get.
  - S48 and the forum's example #77177 (3) (the album's PDF, the order fixed in words into version 2, a trip's album with no PDF, two people's drafts, S37): `tests/test_drafts.py` and, through the real gateway, `tests/test_gateway_live.py` (the v2 acceptance file went in #442 PR 2, each scenario with its twin).
  - In `tests/test_gateway_live.py`: make_pdf's list of pages through the real gateway, signed by the plugin, and the PDF in that order after the model's answer; `not_a_document` through the real gateway.
- **The adapter plugin.** `tests/adapter/` runs Node's own test runner on the plugin, and `tsc` checks its types. `tests/test_adapter_plugin.py` runs the real plugin under Node against Core's adapter server.
- **The real gateway** (`tests/test_gateway_live.py`). These tests run only where `KLEPA_TEST_RUNTIME` names an installed runtime, with `-n 0` or up to `-n 4`, and each loads a launchd agent of its own:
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
  - an own Bot API server (#137): `tests/test_botapi_intake.py` (a big file from the server's disk, announced first, a path outside its folder refused, a dead server's download tried again, over 2 GB with its own text; on the restore hold's own gatekeeper, Core's only download in channel mode; a bot fallen back to the cloud refused in channel mode, `tests/test_app.py`), `tests/test_botapi.py` (prerequisites named, a pinned build, built once, keys private and checked, no secret in the agent, the keys only in the server's environment), `tests/test_botapi_watch.py` (down told then fallen back from at 15 minutes, an unreachable Telegram not, the fallback kept over a restart, coming back after two minutes of answers, not when it does not stay up and backing off, none after the owner's leave, use only after the server answers, leave), `tests/test_durable.py` and `tests/test_evidence.py` (originals streamed), `tests/test_config.py`;
  - an original sent back by its id (the owner, 2026-12-05): `tests/test_tools.py` (as a reply in its own chat, plainly in another, by its type, without an id uploaded, a kept id used, a personal record never), `tests/test_outbox.py` (by id with no upload, a refused id uploaded, no file needed on disk, an upload's id kept), `tests/test_db.py` (schema 18);
  - `make_pdf` — the model orders a draft of photos, and the PDF in that order follows its answer.
  - channel mode's phase-1 contract scenarios (1b-7b, spec §10): a burst of texts is answered with none lost and
    none answered twice (OpenClaw joins a sender's texts that come within 300 ms into one dispatch, so Core sees one
    message); two people's turns run side by side; a turn shows "typing" in its chat and topic; a press during a slow
    turn is answered at once (#116); a text sent right after a voice note reaches the model in the voice note's turn,
    after it (#342); the cancel word stops a long reading and keeps the file; one person's long scan does not hold
    another's voice note; S5, an update delivered twice and a message under a new update id give one record and one
    turn; S36, a shuffled album with a repeated photo is one turn with each photo kept once; S28, hostile file names
    stay in the space's folder. A reply in a thread Klepa did not make is answered, never refused (#330), and a
    message Core missed at dispatch is answered once with no "ask again later" (#293).
  - presses and the System tab in channel mode (1b-7b): `tests/test_attachments.py` and `tests/test_servicebot.py` (a
    press that is no good is told as a reply in its chat, once; no callback answered, #319), `tests/test_peek.py` (only
    the owner's System-tab presses and texts are peeked, never with an offset, once each, and only while the gate is
    quiet; the gate opens only after a running peek, #322), `tests/test_supervisor.py` (quiet with no gateway or a gone
    one), `tests/test_app.py` and `tests/test_restore_hold.py` (a restore takes the channel token and stops the gateway
    before its intake polls, #279); live: a press on an old button gets one notice with no refused answer, and in one-bot
    mode the owner's Status press is answered while the gateway is down, once.
  - quick answers and big files in channel mode (1b-8): `tests/test_quick_answers.py` (the offer goes on the sent
    answer once, none without an offer, a press is a message the replay takes), `tests/test_replay.py` (a press is
    replayed at once as the person's word, in its topic, without #313's wait; one while the gateway is not ready,
    once it is), `tests/test_adapter.py` (the sent answer's id reaches the quick answers),
    `tests/test_channel_intake.py` (a quick answer's press goes through the gatekeeper and to the replay, answered
    before the replay ends), `tests/adapter/adapter.test.ts` (`message_sent` names its message),
    `tests/test_ingress.py` (a member's big file told once in its topic, every kind of file, nothing else, an hour-old
    row not, a data folder with odd characters, an unknown table logged once); live: the buttons come on OpenClaw's sent question and a press reaches the model as the
    person's word, once; a 25 MB file is told before its download ends, once.
  - before the family's move: `tests/test_runtime.py` (the gateway call's params go through stdin, never argv; a
    failure raises naming its method, and callers log only its kind; the script itself, with a stub SDK, answers
    through whatever the SDK prints and ends with a handle left open, #310, #337), `tests/test_channel_files.py` (a document keeps the name the person
    sent; without the raw update the saved name stays; a file over 2000 MB is answered too large with its record,
    one not over it stays unsupported, a raw update of another message or an album names nothing, a too-large video
    keeps its kind, type and caption, #353, #364), `tests/test_ingress.py` (`read_update` by id, none once completed
    or without the table), `tests/test_buttons.py`, `tests/test_attachments.py` and `tests/test_servicebot.py` (a tap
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
| D33 | Gatekeeper: only Core talks to the family bot, and the host gets a fake token. | Intake does not depend on host hooks; durable intake is Core's job; the host needs fewer unverified capabilities. |

## Roadmap

A stage is done when its acceptance scenarios pass on the test stand.

| Stage | Scope |
|---|---|
| 1a | Core intake: journal, attachments, receipts, spaces, signed cards, locales. **Done.** |
| 1b | Service bot for alerts and buttons; signed daily snapshots with a generation number; the daily "all good" line; Core as a launchd service with its own interpreter; at start it probes the documents folder and names the macOS permission it lacks. **Done.** |
| 1c | A dedicated OpenClaw install with a reference config; egress proxy; host-facing API with a fake token and accept-and-hold; adapter plugin with heartbeat; supervision with a live probe at start. **Done.** |
| 2 | Processing. 2a: the model answers with Core's instruction and Core's signed tools (search, get, send an original); replies as text only; a model probe at start. **Done.** 2b: transcription, OCR (until 2c-2) and document text in a sandbox, kept as texts that search finds (**done**); the attachment given to the host as text, with the chat's order, an interim answer and cancel, people known to the host by stand-ins, and Core's instruction as the whole system prompt (**done**). 2c-1: photos of a document to a PDF in the order the model reads, after its answer (**done**). 2c-2: pictures to the model (view_page, view_draft), its background reading of photos and scanned pages into search (no OCR), titles, the PDF at once with its copy waiting for its albums (**done**, live run pending). |
| 3 | Knowledge. 3a: facts with checked quotes and versions, entities, each person's habits learned from their own words, corrections, conflicts, recall, forget with a button for many, the disclosure log. 3b: the archive read for facts in the background. 3c: the old Klepa's knowledge brought over. `make_private` waits (rare). |
| 4 | 4a: reminders delivered by Core (**done**). 4b: "until done", fact binding, "this week", expiry (**done**). 4c: watchdog (**done**), self-checks: silence, the daily line's journal, readings, disk and sleep, and the daily full path in the `test` space (**done**), repair step 1 (**done**), fenced delivery (**closed**: rules kept by one sender, a blocked bot shown; leases wait for a second sender), the signed privacy journal and restore from a snapshot, with the gateway's sessions forgotten after it (**done**) (a restored row whose file a merge removed is relinked through `merged_record`, #62). |
| 5 | Workflows the family teaches by example, with versions, owner approval and rollback: on a document, a pack on request, a yearly summary, names by a pattern (**done**). Auto-run without a press waits. |
| 6 | Migration of existing data. |
| 7 | Maintenance agent. |
| 8 | Setup and settings dialog for other families. |
| 9 | Metrics (Prometheus, Grafana). |
| 10 | Hermes adapter. |
| 11 | Code generation, as a separate private release. |
