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

## Status (as of 2026-12-19)

- Everything is on `main`; the release built from the merge of `feature/keep-chapters-cstrzt` (build 35
  or the next number) is the current one. The user is the only known user.
- Confirmed with real discs: splitting episodes on Windows; a movie ripped on a Mac to a network drive;
  keep chapters on Windows (Mickey's Magical Christmas, title 1, chapters 9–11) and on an Apple Silicon Mac
  (3 chapters of title 1, one file that plays in VLC); Stop during a real rip on the Mac.
- Not confirmed yet:
  1. The saved file keeps only the audio/subtitle tracks that were ticked.
  2. Details shows "Ripping to this computer first" when saving to a network drive.
  3. Saving from Windows to a network drive.
  4. Keep chapters to a network drive; the update window and change list in an installed app (the first
     real test is updating to this release); the time-left estimate on a real rip.

## What's in the current release (new since build 28)

- **Close buttons:** every non-modal window has a corner ✕; Audio & subtitles Cancel works. The mid-rip
  "Check the episodes" window deliberately has no ✕.
- **Join files** (top-bar button): pick MKVs, order them (drag or ↑/↓), name the result; mkvmerge appends
  them with no re-encode. `join_problem()` refuses files whose tracks don't match.
- **Keep chapters:** click a title's chapter count to keep only chapters a–b. MakeMKV still rips the whole
  title (it can't rip part of one); mkvmerge `--split parts:` then cuts the range. If the cut fails, the whole
  title is saved as `<name> (whole title).mkv`. Windows test: about 44 s disc setup, 8¾ min rip, 1¾ min cut.
- **Updates and versions:** top-bar chips show `MKV Ripper build N`, MakeMKV and MKVToolNix versions.
  The app checks for a new build at startup and opens an update window (list of changes from the GitHub
  compare API, Update and restart / Not now / Skip this build). Builds stamp `APP_COMMIT`; releases upload
  `COMMIT.txt`. The change list only works for copies built from this code onward.
- **Stop:** a Stop button (with a confirm) beside the progress bar during a rip or join. `request_stop()`
  kills the running MakeMKV/mkvmerge; work raises `Stopped` (a BaseException, so the "save the whole title"
  fallbacks don't catch it) and the temp folders are removed. Closing the window also calls `request_stop()`:
  before, makemkvcon kept ripping after the app quit and held the drive on the Mac.
- **Time left:** the status line shows "about N min left" for the current step, worked out in the page.
- **Save folder check:** `folder_problem()` stops a rip or join at once if the save folder can't be
  written to (seen on a Mac with a `~/tmp` the user couldn't write to).
- Movies save flat if the `movie_folder` setting is missing (the old fallback was the per-movie folder).
- **Workflow:** every branch push builds; only `main` publishes; concurrency is per branch.

## On `feature/keep-chapters-cstrzt` since build 35 (not merged yet; ask before merging)

- **Preview in VLC:** a ▶ on each DVD title row and on each chapter in the Chapters window opens VLC at
  `dvd:///<disc folder>/#<DVD title>:<chapter>` (`vlc_dvd_address()`; the title is MakeMKV's source title
  number, which matches VLC's). Off while ripping or scanning (two readers would slow the rip a lot).
  DVDs only: Blu-rays are mostly copy-protected for VLC. If VLC is missing the app offers to install it
  (winget `VideoLAN.VLC`, Homebrew cask `vlc`, else the download page). Not tried with a real disc yet.
  Each ▶ closes the VLC the previous preview opened (`close_vlc()`), and a scan, a rip or closing the app
  closes it too: on a Mac via `NSRunningApplication.terminate()` (a proper Quit), else a signal; forced
  after 3 s. On Windows VLC is started with `--no-one-instance` so it can't hand off and exit.
- **Mac first click:** `_mac_first_click()` adds `acceptsFirstMouse:` to pywebview's `WebKitHost`, so a click
  on the window while another app (e.g. VLC) is in front works at once; before, Rip needed extra clicks.
  The smoke check line ends `first-click:True` on Macs. `startRip()` ignores clicks while one is pending.
- **Episodes window fixes:** reopening a title set to split automatically crashed the window's setup, so
  nothing in it worked (no way to edit or undo the split); and "I'll enter the chapters" couldn't be chosen.
- **Episodes by chapter range:** "I'll pick each episode's chapters" takes one entry per episode
  (`9, 10, 11` = three one-chapter episodes; `1-4, 5-8` = two), and chapters not listed are left out. It used
  to take the chapters where new episodes start, which the user found confusing. Sent as
  `{"ranges": [[a, b], ...]}`; `ranges_cut()` makes one mkvmerge `--split parts:` value with a range per
  episode. Tested with real mkvmerge on a 13-chapter test file. `split_file()` now also handles a split
  that makes one file (mkvmerge keeps the plain name then, no `-001`).

- **Eject button** (beside the drive list): closes the preview's VLC, makes sure no MakeMKV of ours is
  running, then `eject_disc()` opens the tray (Mac: `drutil eject`, then `diskutil eject`; Windows: winmm
  MCI `set ... door open` on the drive letter) and clears the titles. The user's drive was hard to open
  after the app had used it. Not tried on real hardware yet.

## Known small issues

- The Mac "Check the app opens" step sometimes times out at 90 s on GitHub's runners (builds 38 and 39,
  one Mac each); re-running the failed job passed both times.

- Files cut with `parts:` (keep chapters, episodes by range) end with an empty chapter mark at their very end
  (the next chapter's start). Harmless; not fixed yet.

## Ideas not started

- Combine picks from several titles into one file; Blu-ray chapter times; Stop for a disc scan.

## Testing needs this PC

Real-disc tests need the Windows PC with the DVD drive (D:) and the network share (Z:\plex_movie).
A cloud session can edit code, push branches and read build results, but can't rip discs or reach Z:.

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
