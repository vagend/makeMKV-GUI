"""
MKV Ripper core: talks to MakeMKV (makemkvcon) and MKVToolNix (mkvmerge), names files for Plex,
installs/updates the tools with winget, and updates the app from GitHub Releases.
No GUI code here, so it can be tested on its own.
"""

import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

IS_MAC = sys.platform == "darwin"

DEFAULT_MAKEMKVCON = [
    "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon",
    os.path.expanduser("~/Applications/MakeMKV.app/Contents/MacOS/makemkvcon"),
    r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe",
    r"C:\Program Files (x86)\MakeMKV\makemkvcon.exe",
    r"C:\Program Files\MakeMKV\makemkvcon64.exe",
    r"C:\Program Files\MakeMKV\makemkvcon.exe",
]

DEFAULT_MKVMERGE = [
    r"C:\Program Files\MKVToolNix\mkvmerge.exe",
    r"C:\Program Files (x86)\MKVToolNix\mkvmerge.exe",
]

# TINFO attribute ids (AP_ItemAttributeId in MakeMKV's apdefs.h)
ATTR_NAME = 2
ATTR_CHAPTERS = 8
ATTR_DURATION = 9
ATTR_SIZE = 10
ATTR_SIZE_BYTES = 11
ATTR_SOURCE = 16
ATTR_SOURCE_TITLE = 24   # the disc's own title number on DVDs (what VLC's Title menu shows)
ATTR_OUTPUT_NAME = 27
# stream (SINFO) attributes, from MakeMKV's apdefs.h
S_TYPE, S_NAME, S_LANG, S_LANG_NAME, S_CODEC, S_CODEC_SHORT = 1, 2, 3, 4, 5, 6
S_CHANNELS, S_TREE_INFO, S_FLAGS_TEXT = 14, 30, 39
STREAM_TYPES = {"6201": "video", "6202": "audio", "6203": "subtitles"}

INVALID_FILENAME_CHARS = '<>:"/\\|?*'


# ----------------------------------------------------------------------------
# makemkvcon helpers (no GUI code here, so they can be tested on their own)
# ----------------------------------------------------------------------------

def find_makemkvcon():
    for p in DEFAULT_MAKEMKVCON:
        if os.path.isfile(p):
            return p
    found = shutil.which("makemkvcon64") or shutil.which("makemkvcon")
    return found or ""


def _mac_mkvmerge():
    """MKVToolNix.app (Homebrew's mkvtoolnix-app) or a versioned MKVToolNix-NN.app from the DMG, newest first.
    Apps opened from Finder don't get Homebrew's folders on PATH, so look there too."""
    import glob
    hits = []
    for apps in ("/Applications", os.path.expanduser("~/Applications")):
        hits += glob.glob(os.path.join(apps, "MKVToolNix*.app", "Contents", "MacOS", "mkvmerge"))
    nums = lambda p: [int(n) for n in re.findall(r"\d+", os.path.basename(p.split("/Contents/")[0]))] or [10 ** 6]
    hits.sort(key=nums, reverse=True)
    hits += [p for p in ("/opt/homebrew/bin/mkvmerge", "/usr/local/bin/mkvmerge") if os.path.isfile(p)]
    return hits[0] if hits else ""


def find_mkvmerge():
    for p in DEFAULT_MKVMERGE:
        if os.path.isfile(p):
            return p
    if IS_MAC:
        p = _mac_mkvmerge()
        if p:
            return p
    return shutil.which("mkvmerge") or ""


def find_vlc():
    """VLC, used to preview a title or chapter from the disc before ripping it."""
    if IS_MAC:
        cands = ["/Applications/VLC.app/Contents/MacOS/VLC",
                 os.path.expanduser("~/Applications/VLC.app/Contents/MacOS/VLC")]
    elif sys.platform == "win32":
        cands = [os.path.join(os.environ.get(v, ""), "VideoLAN", "VLC", "vlc.exe")
                 for v in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432") if os.environ.get(v)]
    else:
        cands = []
    for p in cands:
        if os.path.isfile(p):
            return p
    return shutil.which("vlc") or ""


def vlc_dvd_address(root, title_no, chapter=None):
    """What VLC opens to play DVD title `title_no` (the disc's own number, as VLC's Title menu shows it)
    from `chapter`, straight from the disc in folder `root` (e.g. 'D:\\' or '/Volumes/DISC')."""
    path = root.replace("\\", "/").rstrip("/") + "/"
    if not path.startswith("/"):
        path = "/" + path                                  # dvd:///D:/ on Windows, dvd:///Volumes/X/ on a Mac
    return f"dvd://{path}#{int(title_no)}" + (f":{int(chapter)}" if chapter else "")


_vlc_proc = None            # the VLC that the last preview started


def close_vlc():
    """Close the VLC that a preview started (not one the person opened themselves). It holds the disc,
    so this runs before a scan or rip, before the next preview opens, and when MKV Ripper closes.
    On a Mac it asks VLC to quit (like VLC > Quit); anywhere, it's forced closed if still open after 3 s."""
    global _vlc_proc
    p, _vlc_proc = _vlc_proc, None
    if not p or p.poll() is not None:
        return
    asked = False
    if IS_MAC:
        try:
            import AppKit
            app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(p.pid)
            asked = bool(app and app.terminate())
        except Exception:  # noqa: BLE001 - fall back to the signal below
            asked = False
    try:
        if not asked:
            p.terminate()          # Mac: asks VLC to quit; Windows: closes it
        p.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        try:
            p.kill()
            p.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


def open_in_vlc(vlc, address):
    """Play address in VLC, closing the VLC the previous preview opened, so there's only ever one."""
    global _vlc_proc
    close_vlc()
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    args = [vlc, address]
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        # VLC's "one instance" setting would pass the video to an open VLC and exit, and then this
        # preview's VLC couldn't be closed later
        args = [vlc, "--no-one-instance", address]
    else:
        kwargs["start_new_session"] = True
    _vlc_proc = subprocess.Popen(args, **kwargs)


def eject_disc(device=""):
    """Open the drive's tray. device is what MakeMKV reported for the drive (e.g. 'D:' or '/dev/rdisk4').
    Returns '' if it worked, or why not, in plain words."""
    if IS_MAC:
        r = subprocess.run(["/usr/bin/drutil", "eject"], capture_output=True, text=True)
        if r.returncode == 0:
            return ""
        if device.startswith("/dev/"):
            r = subprocess.run(["/usr/sbin/diskutil", "eject", device.replace("/dev/rdisk", "/dev/disk")],
                               capture_output=True, text=True)
            if r.returncode == 0:
                return ""
        return "macOS wouldn't eject the disc. Another app may still be using it: quit VLC or DVD Player and try again."
    if sys.platform == "win32":
        import ctypes
        letter = (device or "")[:2]
        if len(letter) != 2 or letter[1] != ":":
            return "Couldn't tell which drive letter the disc is in."
        mci = ctypes.windll.winmm.mciSendStringW
        if mci(f"open {letter} type cdaudio alias mkvripdrive", None, 0, None) != 0:
            return f"Windows couldn't open drive {letter}."
        try:
            if mci("set mkvripdrive door open", None, 0, None) != 0:
                return f"Windows wouldn't open drive {letter}. Another program may still be using the disc."
        finally:
            mci("close mkvripdrive", None, 0, None)
        return ""
    return "Ejecting isn't supported here."


def tool_in_app(path, kind):
    """On a Mac people pick MakeMKV.app or MKVToolNix.app; use the command-line tool inside it."""
    if path.endswith(".app") and os.path.isdir(path):
        inner = os.path.join(path, "Contents", "MacOS", "makemkvcon" if kind == "makemkv" else "mkvmerge")
        if os.path.isfile(inner):
            return inner
    return path


# ----------------------------------------------------------------------------
# Dependencies (winget) and app self-update (GitHub Releases)
# ----------------------------------------------------------------------------

def _read_stamp(name):
    """A value stamped in by GitHub Actions ('' when running the .py from source)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(base, name)) as f:
            return f.read().strip()
    except OSError:
        return ""


def _read_build():
    """Build number stamped in by GitHub Actions (0 when running the .py from source)."""
    try:
        return int(_read_stamp("APP_BUILD"))
    except ValueError:
        return 0


APP_BUILD = _read_build()
APP_COMMIT = _read_stamp("APP_COMMIT")    # the exact code this build was made from (builds 30 and later)
GITHUB_REPO = "vagend/makeMKV-GUI"
EXE_ASSET = "MKVRipper.exe"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"


def _ssl_context():
    """HTTPS that works on any Windows PC. Python's own check only trusts certificates already in the
    Windows store, but Windows downloads missing root certificates only when something asks it to verify a
    site, so on some PCs GitHub fails with 'unable to get local issuer certificate'. truststore asks
    Windows itself to verify (fetching roots as needed, and trusting antivirus HTTPS scanners the PC trusts);
    certifi's certificate list is the backup."""
    import ssl
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # noqa: BLE001
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _urlopen(req, timeout):
    import ssl
    try:
        return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, "reason", None), ssl.SSLError):
            raise
        try:                                           # try certifi's list before giving up
            import certifi
            return urllib.request.urlopen(req, timeout=timeout,
                                          context=ssl.create_default_context(cafile=certifi.where()))
        except ImportError:
            raise e from None
WINGET_IDS = {"MakeMKV": "GuinpinSoft.MakeMKV", "MKVToolNix": "MoritzBunkus.MKVToolNix", "VLC": "VideoLAN.VLC"}
# Mac: Homebrew can install MKVToolNix; it dropped MakeMKV (it failed Apple's Gatekeeper check), so MakeMKV
# comes from its website.
BREW_CASKS = {"MKVToolNix": "mkvtoolnix-app", "VLC": "vlc"}
TOOL_PAGES = {"MakeMKV": "https://www.makemkv.com/download/",
              "MKVToolNix": "https://mkvtoolnix.download/downloads.html#macosx",
              "VLC": "https://www.videolan.org/vlc/"}


def find_brew():
    for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if os.path.isfile(p):
            return p
    return shutil.which("brew") or ""


def installer_for(package):
    """'winget', 'brew', or 'page' (open the download page) for this computer."""
    if IS_MAC:
        return "brew" if package in BREW_CASKS and find_brew() else "page"
    return "winget"


def brew_run(action, package, on_line=None):
    """Install or upgrade a Homebrew cask. Returns (exit code, last lines of output)."""
    args = [find_brew(), "upgrade" if action == "upgrade" else "install", "--cask", BREW_CASKS[package]]
    env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", NONINTERACTIVE="1",
               PATH="/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", ""))
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
                            errors="replace")
    tail = []
    for line in proc.stdout:
        line = line.strip()
        if line:
            tail = (tail + [line])[-6:]
            if on_line:
                on_line(line)
    proc.wait()
    return proc.returncode, tail


def find_winget():
    w = shutil.which("winget")
    if w:
        return w
    p = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps", "winget.exe")
    return p if os.path.isfile(p) else ""


def winget_run(action, package, on_line=None):
    """action is 'install' or 'upgrade'. Returns (exit code, last lines of output)."""
    winget = find_winget()
    if not winget:
        raise RuntimeError("winget (Windows Package Manager) isn't available. Install or update "
                           "'App Installer' from the Microsoft Store, then try again.")
    args = [winget, action, "--id", WINGET_IDS[package], "-e", "--silent",
            "--accept-package-agreements", "--accept-source-agreements"]
    proc = _popen(args)
    tail = []
    for line in proc.stdout:
        line = line.strip().strip("\x08").strip()
        if not line or set(line) <= set("-\\|/ ") or any(c in line for c in "█▒░"):  # spinner/progress noise
            continue
        tail = (tail + [line])[-6:]
        if on_line:
            on_line(line)
    proc.wait()
    return proc.returncode, tail


def parse_build(title):
    m = re.search(r"build\s+(\d+)", title or "", re.I)
    return int(m.group(1)) if m else 0


def update_asset():
    """The release file this copy of the app updates from."""
    if IS_MAC:
        import platform
        return "MKVRipper-mac-AppleSilicon.zip" if platform.machine() == "arm64" else "MKVRipper-mac-Intel.zip"
    return EXE_ASSET


def latest_release():
    """Return (build number, download URL of this platform's file or None) for GitHub's latest release.
    Reads BUILD.txt from the release's normal download link, which isn't rate limited; GitHub's API
    allows only 60 requests an hour per address, so it's only the fallback."""
    base = f"https://github.com/{GITHUB_REPO}/releases/latest/download/"
    try:
        req = urllib.request.Request(base + "BUILD.txt", headers={"User-Agent": "MKVRipper"})
        with _urlopen(req, timeout=15) as r:
            build = int(r.read(64).decode("ascii", "replace").strip())
        return build, base + update_asset()
    except urllib.error.HTTPError as e:
        if e.code != 404:                      # 404: an older release without BUILD.txt
            raise
    except ValueError:
        pass
    req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "MKVRipper"})
    with _urlopen(req, timeout=15) as r:
        data = json.load(r)
    url = next((a["browser_download_url"] for a in data.get("assets", [])
                if a.get("name", "").lower() == update_asset().lower()), None)
    return parse_build(data.get("name", "")), url


def latest_commit():
    """The code version the latest release was built from ('' if the release doesn't say)."""
    req = urllib.request.Request(f"https://github.com/{GITHUB_REPO}/releases/latest/download/COMMIT.txt",
                                 headers={"User-Agent": "MKVRipper"})
    try:
        with _urlopen(req, timeout=15) as r:
            sha = r.read(64).decode("ascii", "replace").strip()
    except urllib.error.HTTPError:
        return ""
    return sha if re.fullmatch(r"[0-9a-f]{7,40}", sha) else ""


_NOT_NEWS = ("readme", "claude.md", "merge ")   # changes that don't change the app


def changes_between(old, new):
    """What changed from code version `old` to `new`: [{"title", "details"}], newest first, from the
    commit messages on GitHub. Leaves out documentation-only changes and the co-author lines."""
    req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/compare/{old}...{new}",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "MKVRipper"})
    with _urlopen(req, timeout=15) as r:
        data = json.load(r)
    out = []
    for c in reversed(data.get("commits", [])):
        lines = (c.get("commit", {}).get("message") or "").strip().splitlines()
        if not lines or lines[0].lower().startswith(_NOT_NEWS):
            continue
        body = [ln.strip() for ln in lines[1:]
                if not re.match(r"(co-authored-by|signed-off-by|claude-session):", ln.strip(), re.I)]
        text = []                                # undo the hard line wrapping, keeping paragraphs and bullets
        for ln in body:
            if not ln:
                text.append("")
            elif text and text[-1] and not ln.startswith(("- ", "* ")):
                text[-1] += " " + ln
            else:
                text.append(ln)
        out.append({"title": lines[0].strip(), "details": re.sub(r"\n{3,}", "\n\n", "\n".join(text)).strip()})
    return out


def changes_page(old, new):
    """The page on GitHub that shows the same changes."""
    if old and new:
        return f"https://github.com/{GITHUB_REPO}/compare/{old}...{new}"
    return f"https://github.com/{GITHUB_REPO}/commits/main"


def tool_version(text):
    """'2.0.0' from 'MakeMKV v2.0.0 win(x64-release) started', '103.0' from 'mkvmerge v103.0 (...)'."""
    m = re.search(r"\bv(\d+(?:\.\d+)+)", text or "")
    return m.group(1) if m else ""


def mkvmerge_version(mkvmerge):
    try:
        proc = _popen([mkvmerge, "--version"])
        out, _ = proc.communicate(timeout=20)
        return tool_version(out)
    except Exception:  # noqa: BLE001 - only shown as information
        return ""


def is_frozen():
    return bool(getattr(sys, "frozen", False))


def app_bundle():
    """Mac: the 'MKV Ripper.app' folder this copy runs from ('' if not in a bundle)."""
    p = os.path.dirname(os.path.dirname(os.path.dirname(sys.executable)))   # X.app/Contents/MacOS/exe
    return p if p.endswith(".app") else ""


def mac_outside_applications():
    """Mac: True when this copy isn't in an Applications folder (e.g. run from Downloads, the .dmg, or the
    hidden read-only copy macOS makes of a freshly downloaded app). It can't update itself from there."""
    b = app_bundle()
    if not (IS_MAC and is_frozen() and b):
        return False
    homes = ("/Applications/", os.path.expanduser("~/Applications/"))
    return not b.startswith(homes)


def _copy_app(src, dst):
    if os.path.isfile("/usr/bin/ditto"):           # keeps the code signature, links and permissions
        subprocess.run(["/usr/bin/ditto", src, dst], check=True)
    else:
        shutil.copytree(src, dst, symlinks=True)


def move_to_applications(targets=None):
    """Copy the running app into Applications (or ~/Applications if that isn't writable), clear the
    download flag so macOS runs it in place, and return the new path. The caller opens it and quits.
    A copy run straight from Downloads is removed; one in macOS's hidden read-only copy or on the .dmg
    can't be, so the original stays where it was."""
    src = app_bundle()
    name = os.path.basename(src)
    targets = targets or ["/Applications", os.path.expanduser("~/Applications")]
    last = None
    for folder in targets:
        dst = os.path.join(folder, name)
        try:
            os.makedirs(folder, exist_ok=True)
            if not os.access(folder, os.W_OK):
                raise PermissionError(f"can't write to {folder}")
            old = dst + ".old"
            if os.path.exists(dst):                # an older copy already there: replace it
                shutil.rmtree(old, ignore_errors=True)
                os.rename(dst, old)
            try:
                _copy_app(src, dst)
            except Exception:
                shutil.rmtree(dst, ignore_errors=True)
                if os.path.exists(old):
                    os.rename(old, dst)
                raise
            shutil.rmtree(old, ignore_errors=True)
            if os.path.isfile("/usr/bin/xattr"):
                subprocess.run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", dst],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            read_only = "/AppTranslocation/" in src or src.startswith("/Volumes/")
            if not read_only:
                shutil.rmtree(src, ignore_errors=True)
            return dst
        except (OSError, subprocess.CalledProcessError) as e:
            last = e
    raise RuntimeError(f"couldn't copy MKV Ripper to Applications ({last})")


def cleanup_old_exe():
    if not is_frozen():
        return
    try:
        if IS_MAC:
            if app_bundle() and os.path.isdir(app_bundle() + ".old"):
                shutil.rmtree(app_bundle() + ".old", ignore_errors=True)
        else:
            os.remove(sys.executable + ".old")
    except OSError:
        pass


def refresh_icons():
    """Make Explorer redraw icons (taskbar pins, Start menu, shortcuts). Windows caches the icon it drew
    for an exe path, so after an update replaces MKVRipper.exe in place it keeps showing the old one."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)   # SHCNE_ASSOCCHANGED
    except Exception:  # noqa: BLE001 - cosmetic only
        pass
    try:
        subprocess.run(["ie4uinit.exe", "-show"], timeout=20, creationflags=0x08000000,   # CREATE_NO_WINDOW
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


def _install_mac_update(url):
    """Download the zipped .app, swap it in for the running bundle, and open the new one."""
    bundle = app_bundle()
    if not bundle:
        raise RuntimeError("MKV Ripper isn't running from an app bundle")
    tmp = tempfile.mkdtemp(prefix="mkvripper-update-")
    try:
        z = os.path.join(tmp, "update.zip")
        req = urllib.request.Request(url, headers={"User-Agent": "MKVRipper"})
        with _urlopen(req, timeout=300) as r, open(z, "wb") as f:
            shutil.copyfileobj(r, f)
        if os.path.getsize(z) < 1_000_000:
            raise RuntimeError("The downloaded update looks incomplete; nothing was changed.")
        out = os.path.join(tmp, "x")
        subprocess.run(["/usr/bin/ditto", "-x", "-k", z, out], check=True)
        new = next((os.path.join(out, n) for n in os.listdir(out) if n.endswith(".app")), "")
        if not new:
            raise RuntimeError("The update didn't contain the app; nothing was changed.")
        old = bundle + ".old"
        shutil.rmtree(old, ignore_errors=True)
        os.rename(bundle, old)                    # macOS lets a running app's folder be moved
        try:
            shutil.move(new, bundle)
        except Exception:
            os.rename(old, bundle)                # put the working copy back
            raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    subprocess.Popen(["/usr/bin/open", "-n", bundle])


def install_update(url):
    """Download the new version, swap it in for the running one, and start it."""
    if IS_MAC:
        return _install_mac_update(url)
    exe = sys.executable
    new, old = exe + ".new", exe + ".old"
    req = urllib.request.Request(url, headers={"User-Agent": "MKVRipper"})
    with _urlopen(req, timeout=120) as r, open(new, "wb") as f:
        shutil.copyfileobj(r, f)
    if os.path.getsize(new) < 1_000_000:
        os.remove(new)
        raise RuntimeError("The downloaded update looks incomplete; nothing was changed.")
    if os.path.exists(old):
        os.remove(old)
    os.replace(exe, old)        # Windows allows renaming a running exe
    os.replace(new, exe)
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    subprocess.Popen([exe], env=env, close_fds=True)


def find_mkvextract(mkvmerge=""):
    """mkvextract comes with mkvmerge in MKVToolNix."""
    if mkvmerge:
        p = os.path.join(os.path.dirname(mkvmerge), "mkvextract.exe" if sys.platform == "win32" else "mkvextract")
        if os.path.isfile(p):
            return p
    return shutil.which("mkvextract") or ""


def chapter_times(mkvextract, src):
    """Start time in seconds of each chapter in an MKV, in order (chapter 1 first)."""
    out = os.path.join(os.path.dirname(src), "chapters.txt")
    proc = _popen([mkvextract, src, "chapters", "--simple", out])
    proc.communicate()
    times = []
    try:
        with open(out, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"CHAPTER(\d+)=(\d+):(\d+):(\d+(?:\.\d+)?)", line.strip())
                if m:
                    times.append(int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4)))
    except OSError:
        pass
    return times


def media_duration(mkvmerge, src):
    """Length of an MKV in seconds from mkvmerge's JSON identification (0 if unknown)."""
    try:
        proc = _popen([mkvmerge, "-J", src])
        out, _ = proc.communicate()
        ns = json.loads(out).get("container", {}).get("properties", {}).get("duration") or 0
        return ns / 1e9
    except Exception:  # noqa: BLE001
        return 0


def auto_split_points(times, total, episodes):
    """Chapters (1-based) where episodes 2..N start, picked as the chapter starts closest to
    equal-length episodes. E.g. a 2:22:07 title with chapters at 0:47:19 and 1:34:19 -> [7, 13]."""
    if episodes < 2 or len(times) < episodes or total <= 0:
        return None
    points, prev = [], 1
    for k in range(1, episodes):
        target = total * k / episodes
        # only chapters after the previous cut, leaving room for the remaining episodes
        choices = range(prev + 1, len(times) - (episodes - 1 - k) + 1)
        if not choices:
            return None
        best = min(choices, key=lambda c: abs(times[c - 1] - target))
        points.append(best)
        prev = best
    return points


def _mkv_time(s):
    """Seconds -> mkvmerge's HH:MM:SS.nnn."""
    return f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{s % 60:06.3f}"


def chapter_cut(times, first, last):
    """mkvmerge --split value that keeps only chapters first..last (1-based, inclusive) of a file whose
    chapters start at `times`. Returns (value, start seconds, end seconds or None for the end of the file)."""
    if not times:
        raise RuntimeError("the ripped file has no chapters")
    if not 1 <= first <= last <= len(times):
        raise RuntimeError(f"the ripped file has {len(times)} chapters, so chapters {first}-{last} aren't all there")
    start = times[first - 1]
    end = times[last] if last < len(times) else None
    return f"parts:{_mkv_time(start)}-{_mkv_time(end) if end is not None else ''}", start, end


def ranges_cut(times, ranges):
    """mkvmerge --split value that makes one file per chapter range, e.g. [(9, 9), (10, 10), (11, 11)] makes three
    files and leaves the other chapters out. Ranges must be in order and not overlap."""
    parts, last_end = [], -1
    for first, last in ranges:
        value, start, end = chapter_cut(times, first, last)
        if start < last_end:
            raise RuntimeError("the episodes' chapters overlap")
        parts.append(value[len("parts:"):])
        last_end = end if end is not None else float("inf")
    return "parts:" + ",".join(parts)


def parse_split_points(text, chapters=None):
    """'6, 11' -> [6, 11]. Each number is a chapter where a NEW episode starts."""
    text = text.strip()
    if not text:
        return []
    points = []
    for part in re.split(r"[,\s]+", text):
        if not part:
            continue
        if not part.isdigit():
            raise ValueError(f"'{part}' isn't a chapter number.")
        points.append(int(part))
    points = sorted(set(points))
    if points[0] < 2:
        raise ValueError("Chapter 1 is already the start of the first episode; list where the NEXT episodes start (2 or higher).")
    if chapters and points[-1] > chapters:
        raise ValueError(f"This title only has {chapters} chapters.")
    return points


def guess_split_points(chapters, episodes):
    """Even split by chapter count, or None if chapters don't divide evenly."""
    if episodes < 2 or chapters < episodes or chapters % episodes:
        return None
    step = chapters // episodes
    return [1 + step * k for k in range(1, episodes)]


def split_file(mkvmerge, src, points, work_dir, on_progress=None, extra_args=()):
    """Split src before the given chapters (lossless), or by a ready-made --split value (a string, e.g. from
    ranges_cut). extra_args (e.g. which tracks to keep) go in the same pass. Returns the part files in order."""
    os.makedirs(work_dir, exist_ok=True)
    out = os.path.join(work_dir, "part.mkv")
    value = points if isinstance(points, str) else "chapters:" + ",".join(map(str, points))
    args = [mkvmerge, "-o", out, "--split", value] + list(extra_args) + [src]
    proc = _popen(args)
    tail = []
    for line in proc.stdout:
        line = line.strip()
        m = re.search(r"(\d+)%", line)
        if m and on_progress:
            on_progress(int(m.group(1)))
        elif line:
            tail = (tail + [line])[-5:]
    proc.wait()
    check_stop()
    if proc.returncode >= 2:  # mkvmerge: 0 ok, 1 warnings, 2 error
        raise RuntimeError("mkvmerge failed:\n" + "\n".join(tail))
    parts = sorted(os.path.join(work_dir, f) for f in os.listdir(work_dir)
                   if f.startswith("part-") and f.lower().endswith(".mkv"))
    if not parts and os.path.isfile(out):        # a split that makes only one file keeps the plain name
        parts = [out]
    return parts


def parse_robot_line(line):
    """Split one robot-mode line into (kind, [fields]). Returns (None, []) if unparseable."""
    line = line.rstrip("\r\n")
    if ":" not in line:
        return None, []
    kind, rest = line.split(":", 1)
    try:
        fields = next(csv.reader([rest], delimiter=",", quotechar='"',
                                 escapechar="\\", doublequote=False))
    except (csv.Error, StopIteration):
        return None, []
    return kind, fields


# ---- Stop: ends a rip or join part-way ----
class Stopped(BaseException):
    """The person pressed Stop. A BaseException, so the 'save the whole title anyway' fallbacks
    (which catch Exception) don't catch it; the clean-up in finally blocks still runs."""


_stop = threading.Event()
_procs = []                 # MakeMKV / MKVToolNix processes started since the last reset_stop()
_procs_lock = threading.Lock()


def reset_stop():
    """Call when a new rip or join starts."""
    _stop.clear()
    with _procs_lock:
        _procs[:] = [p for p in _procs if p.poll() is None]


def request_stop():
    """Stop at once: end any running MakeMKV or MKVToolNix process; the work in progress then raises Stopped."""
    _stop.set()
    with _procs_lock:
        running = [p for p in _procs if p.poll() is None]
    for p in running:
        try:
            p.kill()
        except OSError:
            pass


def stop_requested():
    return _stop.is_set()


def check_stop():
    if _stop.is_set():
        raise Stopped()


def _popen(args):
    check_stop()
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                  text=True, encoding="utf-8", errors="replace", bufsize=1)
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW: no console flashing
    proc = subprocess.Popen(args, **kwargs)
    with _procs_lock:
        _procs[:] = [p for p in _procs if p.poll() is None] + [proc]
    if _stop.is_set():          # Stop pressed while it was starting
        proc.kill()
    return proc


def run_robot(args, on_line=None):
    """Run makemkvcon, yield parsed lines to on_line, return (returncode, all parsed lines)."""
    proc = _popen(args)
    lines = []
    for raw in proc.stdout:
        kind, fields = parse_robot_line(raw)
        if kind is None:
            continue
        lines.append((kind, fields))
        if on_line:
            on_line(kind, fields)
    proc.wait()
    check_stop()
    return proc.returncode, lines


def list_drives(exe, on_line=None):
    """Return [(index, drive_name, disc_name, device path)] for drives that exist."""
    _, lines = run_robot([exe, "-r", "--cache=1", "info", "disc:9999"], on_line)
    drives = []
    for kind, f in lines:
        # DRV:index,visible,enabled,flags,drive name,disc name[,device path e.g. D: or /dev/sr0]
        if kind == "DRV" and len(f) >= 6 and f[4].strip():
            drives.append((int(f[0]), f[4], f[5], f[6] if len(f) > 6 else ""))
    return drives


# ---- DVD chapter times, read from the disc's IFO files (not encrypted) ----

def _be16(b, o):
    return int.from_bytes(b[o:o + 2], "big")


def _be32(b, o):
    return int.from_bytes(b[o:o + 4], "big")


def _bcd(x):
    return (x >> 4) * 10 + (x & 0x0F)


def _dvd_time(b):
    """DVD playback time: 4 BCD bytes hh mm ss ff, top two bits of ff give the frame rate."""
    fps = {1: 25.0, 3: 30000 / 1001}.get(b[3] >> 6, 30.0)
    return _bcd(b[0]) * 3600 + _bcd(b[1]) * 60 + _bcd(b[2]) + _bcd(b[3] & 0x3F) / fps


def dvd_root(device="", label=""):
    """Folder holding VIDEO_TS for the drive MakeMKV reported (e.g. 'D:'), or the only DVD found.
    On a Mac discs mount under /Volumes, named after the disc (MakeMKV's disc name)."""
    cands = []
    if device and not device.startswith("/dev/"):
        cands.append(device if device.endswith(("\\", "/")) else device + os.sep)
    if cands and os.path.isfile(os.path.join(cands[0], "VIDEO_TS", "VIDEO_TS.IFO")):
        return cands[0]
    if sys.platform == "win32":
        found = [f"{c}:\\" for c in "DEFGHIJKLMNOPQRSTUVWXYZ"
                 if os.path.isfile(f"{c}:\\VIDEO_TS\\VIDEO_TS.IFO")]
        if len(found) == 1:
            return found[0]
    if IS_MAC and os.path.isdir("/Volumes"):
        found = [os.path.join("/Volumes", v) for v in sorted(os.listdir("/Volumes"))
                 if os.path.isfile(os.path.join("/Volumes", v, "VIDEO_TS", "VIDEO_TS.IFO"))]
        named = [f for f in found if label and os.path.basename(f).lower() == label.lower()]
        if named:
            return named[0]
        if len(found) == 1:
            return found[0]
    return ""


def dvd_chapter_times(root, title_no):
    """(chapter start times in seconds, total seconds) for DVD title `title_no` (1-based, the
    number VLC shows), read from VIDEO_TS.IFO and the title set's IFO. None if it can't be read."""
    try:
        vts_dir = os.path.join(root, "VIDEO_TS")
        with open(os.path.join(vts_dir, "VIDEO_TS.IFO"), "rb") as f:
            vmg = f.read()
        tt = _be32(vmg, 0xC4) * 2048                    # title search pointer table
        if not 1 <= title_no <= _be16(vmg, tt):
            return None
        e = tt + 8 + (title_no - 1) * 12
        n_ptt, vtsn, ttn = _be16(vmg, e + 2), vmg[e + 6], vmg[e + 7]
        with open(os.path.join(vts_dir, f"VTS_{vtsn:02d}_0.IFO"), "rb") as f:
            v = f.read()
        ptt = _be32(v, 0xC8) * 2048                     # part-of-title (chapter) table
        pgcit = _be32(v, 0xCC) * 2048                   # program chain table
        if not 1 <= ttn <= _be16(v, ptt):
            return None
        # count chapters from the title list: some discs leave the table's end address empty
        start = ptt + _be32(v, ptt + 8 + 4 * (ttn - 1))
        chapters = [(_be16(v, p), _be16(v, p + 2)) for p in range(start, start + 4 * n_ptt, 4)]
        if not chapters:
            return None

        def pgc_at(n):
            return pgcit + _be32(v, pgcit + 8 + (n - 1) * 8 + 4)

        def cell_time(pgc, cell):                       # cell is 1-based; skips extra angle cells
            c = pgc + _be16(v, pgc + 0xE8) + (cell - 1) * 24
            block_mode, block_type = v[c] >> 6, (v[c] >> 4) & 0x03
            if block_type == 1 and block_mode not in (0, 1):
                return 0.0
            return _dvd_time(v[c + 4:c + 8])

        durations = []
        for i, (pgcn, pgn) in enumerate(chapters):
            pgc = pgc_at(pgcn)
            n_prog, n_cells = v[pgc + 2], v[pgc + 3]
            if not 1 <= pgn <= n_prog:
                return None
            pmap = pgc + _be16(v, pgc + 0xE6)
            first = v[pmap + pgn - 1]
            nxt = chapters[i + 1] if i + 1 < len(chapters) else None
            stop = v[pmap + nxt[1] - 1] if nxt and nxt[0] == pgcn else n_cells + 1
            durations.append(sum(cell_time(pgc, c) for c in range(first, stop)))
        starts, t = [], 0.0
        for d in durations:
            starts.append(round(t, 2))
            t += d
        return starts, round(t, 2)
    except (OSError, IndexError, ValueError, ZeroDivisionError):
        return None


def scan_titles(exe, disc_index, minlength, on_line=None):
    """Return list of title dicts. 'id' is the index makemkvcon's mkv command expects."""
    args = [exe, "-r", f"--minlength={minlength}", "info", f"disc:{disc_index}"]
    _, lines = run_robot(args, on_line)
    titles = {}
    for kind, f in lines:
        # TINFO:title_index,attribute_id,code,value
        if kind == "TINFO" and len(f) >= 4:
            try:
                tid, attr = int(f[0]), int(f[1])
            except ValueError:
                continue
            t = titles.setdefault(tid, {"id": tid})
            value = f[3]
            if attr == ATTR_NAME:
                t["name"] = value
            elif attr == ATTR_CHAPTERS:
                t["chapters"] = value
            elif attr == ATTR_DURATION:
                t["duration"] = value
            elif attr == ATTR_SIZE_BYTES and value.strip().isdigit():
                t["bytes"] = int(value)
            elif attr == ATTR_SIZE:
                t["size"] = value
            elif attr == ATTR_SOURCE_TITLE and value.strip().isdigit():
                t["dvd"] = int(value)
            elif attr == ATTR_SOURCE:
                t["source"] = value
            elif attr == ATTR_OUTPUT_NAME:
                t["output"] = value
        # SINFO:title_index,stream_index,attribute_id,code,value
        elif kind == "SINFO" and len(f) >= 5:
            try:
                tid, sn, attr = int(f[0]), int(f[1]), int(f[2])
            except ValueError:
                continue
            t = titles.setdefault(tid, {"id": tid})
            s = t.setdefault("_streams", {}).setdefault(sn, {"n": sn})
            code, value = f[3], f[4]
            if attr == S_TYPE:
                s["type"] = STREAM_TYPES.get(code, value.lower())
            elif attr == S_LANG:
                s["lang"] = value.lower()
            elif attr == S_LANG_NAME:
                s["lang_name"] = value
            elif attr == S_CODEC:
                s["codec"] = value
            elif attr == S_CODEC_SHORT:
                s["codec_short"] = value
            elif attr == S_CHANNELS and value.isdigit():
                s["channels"] = int(value)
            elif attr == S_NAME:
                s["name"] = value
            elif attr == S_TREE_INFO:
                s["desc"] = value
            elif attr == S_FLAGS_TEXT:
                s["flags"] = value
    out = []
    for k in sorted(titles):
        t = titles[k]
        streams = t.pop("_streams", {})
        t["tracks"] = [streams[n] for n in sorted(streams) if streams[n].get("type") in ("audio", "subtitles")]
        out.append(t)
    return out


# ---- choosing audio and subtitle tracks ----
# MakeMKV's command-line tool rips the tracks its own selection rule picks; MKV Ripper then keeps only
# the tracks the person ticked, with mkvmerge (in the same pass as splitting episodes).

# MakeMKV's default track rule (what it uses when its preference has never been changed)
MAKEMKV_DEFAULT_RULE = "-sel:all,+sel:(favlang|nolang|single),-sel:(havemulti|havecore),-sel:mvcvideo,=100:all,-10:favlang"
COPY_ALL_RULE = "+sel:all"
_MAKEMKV_KEY = r"Software\MakeMKV"


def makemkv_rule():
    """MakeMKV's 'Default selection rule' preference, or None where it can't be read (a Mac).
    Windows keeps MakeMKV's preferences in the registry, shared by MakeMKV and its command-line tool."""
    if sys.platform != "win32":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _MAKEMKV_KEY) as k:
            return str(winreg.QueryValueEx(k, "app_DefaultSelectionString")[0]) or MAKEMKV_DEFAULT_RULE
    except OSError:
        return MAKEMKV_DEFAULT_RULE


def rule_copies_all(rule):
    """True if a MakeMKV selection rule ends up selecting every track ('+sel:all' with nothing
    taking tracks away after it)."""
    if not rule:
        return False
    toks = [t.strip() for t in rule.split(",") if t.strip()]
    last = max((i for i, t in enumerate(toks) if t == "+sel:all"), default=-1)
    harmless = {"-sel:mvcvideo"}            # only drops 3D video, never audio or subtitles
    return last >= 0 and not any(t.startswith("-sel") and t not in harmless for t in toks[last + 1:])


def set_makemkv_rule(rule):
    """Change MakeMKV's 'Default selection rule' (Windows). Returns the previous value ('' if unset)."""
    import winreg
    old = ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _MAKEMKV_KEY) as k:
            old = str(winreg.QueryValueEx(k, "app_DefaultSelectionString")[0])
    except OSError:
        pass
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _MAKEMKV_KEY) as k:
        if rule:
            winreg.SetValueEx(k, "app_DefaultSelectionString", 0, winreg.REG_SZ, rule)
        else:
            try:
                winreg.DeleteValue(k, "app_DefaultSelectionString")
            except OSError:
                pass
    return old


def _norm_codec(c):
    c = (c or "").upper()
    return "A_PCM" if c.startswith(("A_LPCM", "A_PCM")) else c


def file_tracks(mkvmerge, path):
    """Tracks in a ripped file: [{"id", "type", "lang", "codec", "channels"}] from mkvmerge -J."""
    proc = subprocess.run([mkvmerge, "-J", path], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", creationflags=0x08000000 if sys.platform == "win32" else 0)
    data = json.loads(proc.stdout or "{}")
    out = []
    for t in data.get("tracks", []):
        p = t.get("properties", {})
        out.append({"id": t.get("id"), "type": t.get("type"), "lang": (p.get("language") or "und").lower(),
                    "codec": p.get("codec_id", ""), "channels": p.get("audio_channels")})
    return out


def match_tracks(disc, ripped):
    """Pair the disc's tracks (from the scan) with the ripped file's tracks, per type.
    Returns {disc stream n: file track id}. If MakeMKV ripped every track of a type, they pair in
    order; otherwise each disc track pairs with the next file track of the same language and format."""
    pairs = {}
    for kind in ("audio", "subtitles"):
        d = [t for t in disc if t.get("type") == kind]
        f = [t for t in ripped if t.get("type") == kind]
        if len(d) == len(f):
            pairs.update({a["n"]: b["id"] for a, b in zip(d, f)})
            continue
        j = 0
        for a in d:
            for k in range(j, len(f)):
                b = f[k]
                same_lang = a.get("lang", "und") in (b["lang"], "und") or b["lang"] == "und"
                same_codec = not a.get("codec") or not b["codec"] or _norm_codec(a["codec"]) == _norm_codec(b["codec"])
                same_ch = not a.get("channels") or not b.get("channels") or a["channels"] == b["channels"]
                if same_lang and same_codec and same_ch:
                    pairs[a["n"]] = b["id"]
                    j = k + 1
                    break
    return pairs


def track_label(t):
    """Short human description of a disc track, e.g. 'English · Dolby Digital 5.1'."""
    if t.get("desc"):
        return t["desc"]
    bits = [t.get("lang_name") or t.get("lang") or "Unknown language", t.get("codec_short") or t.get("codec") or ""]
    if t.get("name"):
        bits.append(t["name"])
    return " · ".join(b for b in bits if b)


def track_filter(disc, chosen, ripped):
    """mkvmerge options that keep only the chosen tracks, plus labels of chosen tracks MakeMKV didn't rip.
    Returns (args, missing). args is [] when the file already holds exactly what was chosen."""
    pairs = match_tracks(disc, ripped)
    chosen = set(chosen)
    args, missing = [], [track_label(t) for t in disc if t["n"] in chosen and t["n"] not in pairs]
    for kind, keep_opt, none_opt in (("audio", "--audio-tracks", "--no-audio"),
                                     ("subtitles", "--subtitle-tracks", "--no-subtitles")):
        in_file = [t["id"] for t in ripped if t["type"] == kind]
        keep = sorted(pairs[t["n"]] for t in disc if t.get("type") == kind and t["n"] in chosen and t["n"] in pairs)
        if sorted(in_file) == keep:
            continue
        args += [keep_opt, ",".join(map(str, keep))] if keep else [none_opt]
    return args, missing


def _run_mkvmerge(args, on_progress=None):
    """Run mkvmerge, reporting its % progress. Raises with its last lines if it fails."""
    proc = _popen(args)
    tail = []
    for line in proc.stdout:
        line = line.strip()
        m = re.search(r"(\d+)%", line)
        if m and on_progress:
            on_progress(int(m.group(1)))
        elif line:
            tail = (tail + [line])[-5:]
    proc.wait()
    check_stop()
    if proc.returncode >= 2:  # mkvmerge: 0 ok, 1 warnings, 2 error
        raise RuntimeError("mkvmerge failed:\n" + "\n".join(tail))


def remux_tracks(mkvmerge, src, dst, args, on_progress=None):
    """Copy src to dst keeping only some tracks (lossless)."""
    _run_mkvmerge([mkvmerge, "-o", dst] + args + [src], on_progress)


# ---- joining files ----

def _track_kinds(t):
    return f"{t['type']} ({t['codec'] or 'unknown format'})"


def join_problem(mkvmerge, sources):
    """Why these files can't be joined end to end, in plain words, or '' if they look fine.
    mkvmerge can only append a file whose tracks match the first file's (same kinds, same formats,
    in the same order). It makes the final call; this just gives a clearer message first."""
    first = file_tracks(mkvmerge, sources[0])
    want = [_track_kinds(t) for t in first]
    for src in sources[1:]:
        have = [_track_kinds(t) for t in file_tracks(mkvmerge, src)]
        if have != want:
            name, ref = os.path.basename(src), os.path.basename(sources[0])
            if len(have) != len(want):
                return (f"{name} has {len(have)} tracks but {ref} has {len(want)}. Files can only be joined "
                        "when they have the same video, audio and subtitle tracks.")
            diff = next(i for i in range(len(want)) if have[i] != want[i])
            return (f"Track {diff + 1} of {name} is {have[diff]}, but in {ref} it's {want[diff]}. Files can "
                    "only be joined when their tracks match.")
    return ""


def join_files(mkvmerge, sources, dest, on_progress=None):
    """Join MKV files end to end, in the order given, into dest. Lossless: nothing is re-encoded, so it
    takes about as long as copying the files. Written under a hidden name beside dest, then renamed, so
    a half-written file never shows up (e.g. in Plex)."""
    folder = os.path.dirname(dest)
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, ".mkvjoin_" + os.path.basename(dest))
    args = [mkvmerge, "-o", tmp, sources[0]]
    for src in sources[1:]:
        args += ["+", src]                       # "+": append to the previous file
    try:
        _run_mkvmerge(args, on_progress)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def build_names(prefix, start, count, ext=".mkv"):
    return [f"{prefix}{start + i}{ext}" for i in range(count)]


def build_multi_name(prefix, first, last, ext=".mkv"):
    """One file holding several episodes, in Plex's multi-episode form: S1E1-E3, S01E01-E03."""
    m = re.search(r"[Ee](0*)$", prefix)
    pad = m.group(1) if m else ""
    return f"{prefix}{first}-E{pad}{last}{ext}"


def build_movie_names(movie, count, ext=".mkv", folder=False):
    """First checked title is the movie; any others are extras. Paths are relative to the output folder.
    folder=True:  '<movie>/<movie>.mkv', '<movie>/Extra 1-other.mkv', ...
    folder=False: '<movie>.mkv', '<movie> - Extra 1-other.mkv', ... straight in the output folder."""
    if not folder:
        names = [f"{movie}{ext}"] if count else []
        return names + [f"{movie} - Extra {i}-other{ext}" for i in range(1, count)]
    names = [os.path.join(movie, f"{movie}{ext}")] if count else []
    names += [os.path.join(movie, f"Extra {i}-other{ext}") for i in range(1, count)]
    return names


def find_play_all(titles):
    """Find a 'Play all' title: a long title whose length matches a run of shorter titles
    back to back (e.g. title 1 = titles 3+4+5). Returns {play_all_id: [episode ids]}."""
    secs = {t["id"]: duration_seconds(t.get("duration", "")) for t in titles}
    ordered = sorted(titles, key=lambda t: t.get("dvd", t["id"]))
    found = {}
    for big in titles:
        total = secs[big["id"]]
        if total < 50 * 60:
            continue
        cands = [t for t in ordered if t["id"] != big["id"] and 10 * 60 <= secs[t["id"]] <= total * 0.75]
        best = None
        for i in range(len(cands)):
            run = 0
            for j in range(i, len(cands)):
                run += secs[cands[j]["id"]]
                if run > total + 120:
                    break
                if j > i and abs(run - total) <= max(90, total * 0.02):
                    if best is None or abs(run - total) < best[0]:
                        best = (abs(run - total), [c["id"] for c in cands[i:j + 1]])
        if best:
            found[big["id"]] = best[1]
    return found


def check_prefix(prefix):
    bad = [c for c in prefix if c in INVALID_FILENAME_CHARS]
    return "".join(sorted(set(bad)))


def local_work_dir(out_dir, size_bytes=0):
    """Where to rip before saving: this computer's temp folder when the save folder is on another drive
    (e.g. a network share) and there's room, so trimming and splitting read a local file and the
    finished files cross the network once. None = rip straight into the save folder."""
    root = tempfile.gettempdir()
    try:
        if os.stat(root).st_dev == os.stat(out_dir).st_dev:
            return None                         # same drive: ripping in place is already one write
        need = (size_bytes * 1.15 if size_bytes else 15e9) + 2e9
        if shutil.disk_usage(root).free < need:
            return None
    except OSError:
        return None
    return root


def folder_problem(folder):
    """Plain-language reason the app can't save into folder (creating it if needed), or None if it can.
    Checked before a rip starts, so a read-only folder fails at once instead of after the disc work."""
    try:
        os.makedirs(folder, exist_ok=True)
        probe = tempfile.mkdtemp(prefix=".mkvrip_check_", dir=folder)
        os.rmdir(probe)
        return None
    except PermissionError:
        why = ("macOS won't let MKV Ripper write there. In Finder, choose the folder, then File > Get Info; "
               "under Sharing & Permissions your account needs Read & Write. Or pick another folder."
               if IS_MAC else "Windows won't let MKV Ripper write there. Pick another folder, "
               "or check the folder's Security settings.")
        return f"Can't save to {folder}: {why}"
    except OSError as e:
        return f"Can't save to {folder}: {e.strerror or e}"


def _copy_with_progress(src, dst, on_progress=None):
    total = os.path.getsize(src) or 1
    done, last = 0, -1
    with open(src, "rb") as f, open(dst, "wb") as g:
        while True:
            check_stop()
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                break
            g.write(chunk)
            done += len(chunk)
            pct = done * 100 // total
            if on_progress and pct != last:
                on_progress(pct)
                last = pct


def rip_title(exe, disc_index, minlength, title_id, final_paths, on_line=None,
              mkvmerge=None, split_points=None, on_split_progress=None, fallback_path=None,
              on_review=None, tracks=None, notes=None, size_bytes=0, on_copy_progress=None, chapters=None):
    """Rip one title into a temp folder, optionally split it at chapters, then move the
    result(s) to final_paths (one path, or one per episode when splitting).
    If splitting fails and fallback_path is given, the whole rip is saved there instead
    (a multi-episode file like S1E1-E3.mkv). Returns 'ok' or 'fallback: <reason>'.
    chapters = (first, last): keep only those chapters (1-based, inclusive), cut losslessly after ripping
    (MakeMKV rips whole titles). If the cut fails, the whole title is saved at fallback_path.
    tracks = (the title's disc tracks from the scan, stream numbers to keep): only those audio and
    subtitle tracks are kept. Anything worth telling the person is appended to notes."""
    notes = notes if notes is not None else []
    if isinstance(final_paths, str):
        final_paths = [final_paths]
    out_dir = os.path.dirname(final_paths[0])
    local = local_work_dir(out_dir, size_bytes)
    # tmp: where MakeMKV rips. dest_tmp: a hidden folder in the save folder where finished files are
    # written, then renamed into place (instant on the same drive), so Plex never sees a half-written file.
    tmp = tempfile.mkdtemp(prefix="mkvrip_" if local else ".mkvrip_", dir=local or out_dir)
    dest_tmp = tempfile.mkdtemp(prefix=".mkvrip_", dir=out_dir) if local else tmp
    if local and on_line:
        on_line("MSG", ["", "", "", f"Ripping to this computer first ({tmp}); the finished files are then "
                                    "written to the save folder once"])

    def place(src, dest):
        """Move a finished file into place; across drives, copy it into the save folder first."""
        check_stop()
        if not local:
            os.replace(src, dest)
            return
        part = os.path.join(dest_tmp, "copy-" + os.path.basename(dest))
        _copy_with_progress(src, part, on_copy_progress)
        os.replace(part, dest)
        os.remove(src)
    try:
        args = [exe, "-r", "--progress=-same", f"--minlength={minlength}",
                "mkv", f"disc:{disc_index}", str(title_id), tmp]
        code, _ = run_robot(args, on_line)
        mkvs = [f for f in os.listdir(tmp) if f.lower().endswith(".mkv")]
        if not mkvs:
            raise RuntimeError(f"MakeMKV produced no file for title {title_id} (exit code {code}).")
        ripped = os.path.join(tmp, max(mkvs, key=lambda f: os.path.getsize(os.path.join(tmp, f))))

        keep_args = []
        if tracks is not None:
            disc_tracks, chosen = tracks
            have_merge = bool(mkvmerge) and os.path.isfile(mkvmerge)
            if not have_merge:
                notes.append("MKVToolNix isn't installed, so every audio and subtitle track MakeMKV ripped was kept")
            else:
                try:
                    keep_args, missing = track_filter(disc_tracks, chosen, file_tracks(mkvmerge, ripped))
                    if missing:
                        notes.append("MakeMKV didn't rip " + "; ".join(missing) +
                                     ". Its own track rule leaves some tracks out: see Audio & subtitles")
                except Exception as e:  # noqa: BLE001 - keep everything rather than lose a track
                    keep_args = []
                    notes.append(f"Couldn't sort out the tracks ({e}), so all of them were kept")
            if keep_args and on_line:
                on_line("MSG", ["", "", "", "Keeping chosen tracks: mkvmerge " + " ".join(keep_args)])

        def save_whole(dest):
            """Save the rip as one file, keeping only the chosen tracks."""
            check_stop()
            if keep_args:                      # read the local rip, write the trimmed file to the save folder
                trimmed = os.path.join(dest_tmp, "tracks.mkv")
                remux_tracks(mkvmerge, ripped, trimmed, keep_args, on_split_progress)
                os.replace(trimmed, dest)
            else:
                place(ripped, dest)

        if chapters and not split_points:
            first, last = chapters
            try:
                if not mkvmerge or not os.path.isfile(mkvmerge):
                    raise RuntimeError("MKVToolNix (mkvmerge) isn't installed")
                extract = find_mkvextract(mkvmerge)
                if not extract:
                    raise RuntimeError("mkvextract (part of MKVToolNix) wasn't found")
                cut, start, end = chapter_cut(chapter_times(extract, ripped), first, last)
                if on_line:
                    to = _mkv_time(end)[:8] if end is not None else "the end"
                    on_line("MSG", ["", "", "", f"Keeping chapters {first}-{last} ({_mkv_time(start)[:8]} to {to})"])
                trimmed = os.path.join(dest_tmp, "chapters.mkv")
                _run_mkvmerge([mkvmerge, "-o", trimmed, "--split", cut] + keep_args + [ripped], on_split_progress)
                os.replace(trimmed, final_paths[0])
                return "ok"
            except Exception as e:
                if not fallback_path:
                    raise
                try:
                    save_whole(fallback_path)
                except Exception:  # noqa: BLE001 - don't lose the rip over the track trimming
                    place(ripped, fallback_path)
                return f"fallback: {e}"

        if not split_points:
            save_whole(final_paths[0])
            return "ok"

        try:
            if not mkvmerge or not os.path.isfile(mkvmerge):
                raise RuntimeError("MKVToolNix (mkvmerge) isn't installed")
            if isinstance(split_points, dict) and split_points.get("ranges"):
                # {"ranges": [[first, last], ...]}: one episode per chapter range; chapters not listed are left out
                extract = find_mkvextract(mkvmerge)
                if not extract:
                    raise RuntimeError("mkvextract (part of MKVToolNix) wasn't found")
                ranges = [tuple(r) for r in split_points["ranges"]]
                if on_line:
                    on_line("MSG", ["", "", "", "Making episodes from chapters " + ", ".join(
                        f"{a}" if a == b else f"{a}-{b}" for a, b in ranges)])
                split_points = ranges_cut(chapter_times(extract, ripped), ranges)
            elif isinstance(split_points, dict):
                # {"episodes": n, "pts": [..] or None (= automatic), "total": seconds, "review": bool}
                extract = find_mkvextract(mkvmerge)
                if not extract:
                    raise RuntimeError("mkvextract (part of MKVToolNix) wasn't found")
                times = chapter_times(extract, ripped)
                total = media_duration(mkvmerge, ripped) or split_points.get("total") or (times[-1] if times else 0)
                n = split_points["episodes"]
                pts = split_points.get("pts") or auto_split_points(times, total, n)
                if split_points.get("review") and on_review:
                    answer = on_review(times, total, pts, n)    # waits for the person to check the lengths
                    if answer == "whole":
                        save_whole(fallback_path)
                        return "whole"
                    pts = answer
                if not pts:
                    raise RuntimeError(f"couldn't find {n} episodes in {len(times)} chapters")
                if on_line:
                    fmt = lambda t: f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"
                    on_line("MSG", ["", "", "", "Splitting before chapters " + ", ".join(
                        f"{c} ({fmt(times[c - 1])})" for c in pts)])
                split_points = pts
            parts = split_file(mkvmerge, ripped, split_points, os.path.join(dest_tmp, "parts"), on_split_progress,
                               keep_args)
            if len(parts) != len(final_paths):
                raise RuntimeError(f"expected {len(final_paths)} episodes but the split made {len(parts)}")
        except Exception as e:
            if not fallback_path:
                raise
            try:
                save_whole(fallback_path)
            except Exception:  # noqa: BLE001 - don't lose the rip over the track trimming
                place(ripped, fallback_path)
            return f"fallback: {e}"
        if len(parts) != len(final_paths):
            # Don't lose the rip: keep the unsplit file so it can be split by hand.
            base, ext = os.path.splitext(final_paths[0])
            keep = f"{base} (unsplit){ext}"
            place(ripped, keep)
            raise RuntimeError(f"Expected {len(final_paths)} episodes from title {title_id} but the split "
                               f"made {len(parts)}. The unsplit rip was kept as:\n{keep}")
        for part, dest in zip(parts, final_paths):
            os.replace(part, dest)
        return "ok"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if dest_tmp != tmp:
            shutil.rmtree(dest_tmp, ignore_errors=True)


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------

CHECK_ON, CHECK_OFF = "\u2611", "\u2610"

SETTINGS_FILE = os.path.join(
    os.path.expanduser("~/Library/Application Support") if IS_MAC else (os.environ.get("APPDATA") or os.path.expanduser("~")),
    "MKVRipper", "settings.json")


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass


def tlabel(t):
    """Title number to show: the disc's own number (matches VLC) when MakeMKV reports it."""
    return str(t.get("dvd", t["id"]))


def duration_seconds(text):
    try:
        parts = [int(p) for p in text.split(":")]
    except ValueError:
        return 0
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    return secs
