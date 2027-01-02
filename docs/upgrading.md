# Upgrading Klepa

When a new version is out, the service bot says so once, with what is new in it, «Upgrade» and «Not now». The press is all it takes.
To look at once, or to have a version offered again that you put off, press «Check for updates» under the status in the service chat.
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

The service bot tells you how it went, with a few words of Klepa's own on what is new for your family. Every step is in `logs/upgrade.log` in the data folder.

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
[the by-hand steps](configuration.md#telegram) under 0.3.65 instead: set `bot_api = "local"` and
`mode = "channel"`, then `botapi keys`, `botapi install` and `botapi use`.
[docs/architecture.md](architecture.md#upgrade) has the details.
