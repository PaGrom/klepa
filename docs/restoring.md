# Restoring from a snapshot

Every night Core keeps a signed snapshot of its database, with what it noted about each member, in `<documents>/_klepa/snapshots/`. The documents folder
alone is enough to bring Klepa back on another Mac:

`KLEPA_HOME` below is the program folder: `~/Library/Application Support/Klepa/<instance>` for a Klepa made by
`install.sh`, `~/Library/Application Support/Klepa` for an unnamed one made by hand.

A hand-made install has no `klepa` command (install.sh writes it), so these steps run Core's Python itself.

1. On a new Mac, install by hand up to the service ([manual install](manual-install.md), steps 1–8 of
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

See «Restore from a snapshot» under [Storage](architecture.md#storage) for what is kept, what is set aside and what is never sent again.
