# MKV Ripper: notes for Claude

A Windows and Mac front end for MakeMKV that rips the titles you pick and names them for Plex.
It was started in a regular Claude chat and is continued in Claude Code.

## Where things are

- `mkv_core.py`: disc scanning, ripping, splitting, track trimming, tool installs (winget / Homebrew) and
  self-update from GitHub Releases. No GUI code, so it can be tested on its own.
- `mkv_ripper.py`: the `Api` class the page calls (`pywebview.api.<name>`), plus window setup.
- `web/index.html`: the whole UI (HTML, CSS and JS in one file), shown by pywebview
  (WebView2 on Windows, WebKit on a Mac).
- `.github/workflows/release.yml`: builds Windows (exe and installer) and Mac (Apple Silicon and Intel
  .dmg/.zip), runs smoke checks, and publishes the `latest` release titled with the build number.
- `MKVRipper.spec`, `packaging/`: PyInstaller, Inno Setup and .dmg layout.

## Status (as of 2026-12-18)

- Build 28 is the current release; everything is on `main`.
- Confirmed with real discs: splitting episodes on Windows; a movie ripped on a Mac to a network drive.
- Not confirmed yet:
  1. The saved file keeps only the audio/subtitle tracks that were ticked.
  2. Details shows "Ripping to this computer first" when saving to a network drive.
  3. Saving from Windows to a network drive.

## Rules

- **Releases:** every push to `main` that isn't docs-only publishes a new release, and installed copies
  offer it as an update. (The workflow skips `**.md`, `.gitignore`, `LICENSE` and `docs/**`.)
  Work on a branch and ask the user before merging. Pushing a branch builds the Windows and Mac apps
  but doesn't publish them (the release job only runs on `main`); the built apps can be downloaded from the
  run's page for 3 days. Every run, branch builds included, uses up a build number. (Branch builds came in
  with `feature/keep-chapters`; on branches made from an older `main`, start the workflow by hand.)
- **Commit email:** this repo uses `vagend <vagend@users.noreply.github.com>` (set in the repo's git config);
  GitHub rejects pushes that carry the user's private email.
- **Movie folders:** movies save flat in the chosen folder by default (`Movie (Year).mkv`). The per-movie
  folder is an option and stays off by default. Don't change this to match Plex's advice.
- **No Python or command line for users:** the app installs and updates its own tools (MakeMKV,
  MKVToolNix) and itself.
- **Both platforms:** keep Windows and Mac working. Platform branches live in `mkv_core.py` (`IS_MAC`,
  `sys.platform == "win32"`) and in the page (`isMac()`).
- **Talking to the user:** explain things in plain language, and explain speed trade-offs (e.g. extra
  copies or remux passes over a multi-GB file, network writes) before changing anything.
- **Check before claiming:** verify things before saying they're true.
