# CraftDeck

Dark-themed, Shockbyte-style control panel for local Minecraft servers on Windows.
One window instead of a pile of command prompts.

![CraftDeck — console, server running](docs/screenshots/console-running.png)

## Screenshots

| | |
|---|---|
| **Console (running)** — live colored log, uptime, CPU/RAM, command box | **Update available** — amber badge + one-click update |
| ![Console running](docs/screenshots/console-running.png) | ![Update badge](docs/screenshots/update-badge.png) |
| **Files** — browse and edit configs in place | **Properties** — server.properties editor |
| ![Files](docs/screenshots/files.png) | ![Properties](docs/screenshots/properties.png) |
| **Players** — ops/whitelist/bans + action buttons | **Backups** — one-click world zips |
| ![Players](docs/screenshots/players.png) | ![Backups](docs/screenshots/backups.png) |
| **Settings** — server info, FTB modpack updater | **Console (stopped)** — clean idle state |
| ![Settings](docs/screenshots/settings.png) | ![Console stopped](docs/screenshots/console-stopped.png) |

## Run

Double-click `start.bat` (or `python app.py`).

Requires: Python 3.12, `customtkinter`, `psutil`, `pystray` (already installed on this machine).

## Features

- **Multi-instance sidebar** — each server has a status dot; add any server folder,
  or use **Discover servers** to auto-find them on all drives. First launch auto-adds
  what it finds (e.g. `G:\FTB Evolution 2`).
- **Start / Stop / Restart / Kill** — Stop sends the graceful `stop` command over stdin;
  Kill force-terminates the process tree.
- **Live status header** — status badge, uptime, CPU % and RAM usage of the server process.
- **System tray** — closing the window doesn't quit: CraftDeck hides to the system tray
  (a notification appears the first time). Double-click the tray icon to reopen, right-click
  for **Open CraftDeck** / **Quit CraftDeck**; the tray tooltip shows how many servers are
  running. Quitting from the tray asks before stopping running servers.
- **Console** — colored live log (warnings amber, errors red) with a command box
  (Enter to send) for running servers.
- **Files** — browse the server folder and edit text files in place (configs, banned lists…).
- **Properties** — friendly `server.properties` editor (save, then restart to apply).
- **Players** — live **Online Now** list (polls the server's `list` command every 5 s while
  running, hidden from the console), plus ops / whitelist / ban list / known players;
  Op, Deop, Whitelist ±, Kick, Ban, Pardon run as console commands against the running server.
- **Backups** — one-click zip of `world/` into `craftdeck-backups/` with progress;
  list and delete backups.
- **Settings** — server info, auto-restart-after-crash switch, remove instance, and a
  **Modpack Updater** for FTB packs (queries the FTB API, runs `serverinstall_*.exe`
  with `-auto` and streams the output).
- **Seamless modpack updates** — CraftDeck checks the FTB API on launch and every 3 hours.
  When a new release exists, an amber `⬆ Update X available` chip appears in the header
  (and on the instance card). One click runs the whole flow:
  1. Stops the server gracefully and waits for the world to save (if it was running)
  2. Zips `world/` into `craftdeck-backups/` and saves the old `.manifest.json`
  3. Runs the FTB installer to the new version
  4. Removes the installer-appended `-Xmx<recommended>M` line from `user_jvm_args.txt`
  5. Re-detects the instance and restarts the server if it was running

  There is also an **Auto-update modpack** switch (Settings → Instance): when enabled,
  a detected update is applied automatically as soon as the server is stopped.
  Rollback = re-run the installer with the old versionId (see saved `manifest-*.json`).

## Notes

- Each instance stores `path`, `min_ram` / `max_ram` (GB) in `instances.json`. RAM is
  passed on the java command line (`-Xms`/`-Xmx`) *after* `user_jvm_args.txt`, so it wins
  over anything in that file — the file itself is never modified.
- Servers with a bundled `jre/` (FTB installs) use that Java; plain jar servers use
  `java` from PATH.
- `run.bat` scripts with `pause` are avoided: CraftDeck launches `java` directly from
  `user_jvm_args.txt` + NeoForge/Forge `win_args.txt`, or `java -jar server.jar nogui`.
- Closing the window hides CraftDeck to the system tray — servers keep running. Use the
  tray icon's right-click **Quit CraftDeck** to actually exit (asks before stopping any
  running servers first).
