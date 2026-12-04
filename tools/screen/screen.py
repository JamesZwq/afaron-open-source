#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The webssh authors
"""
Drive this Mac's own screen through its Screen Sharing (VNC on 127.0.0.1:5900), so that an
agent on this Mac can look at the screen and answer what only a person at the screen could:
a permission dialog ("… would like to access files on a removable volume"), a password prompt
of macOS. Clicks and keys sent through Screen Sharing count as a person's, which is why this
works where clicks made by software are ignored. It runs on the Mac itself: no network delay.

The Mac's account password is read from the login Keychain (`key get MAC_LOGIN_PASSWORD`) at the
moment it is needed, inside this process; it is never printed, logged or written anywhere.
Every action is noted (without any typed text) in ~/.config/webssh/screen-actions.log.

  screen.py shot [--zoom X Y W H]     save a screenshot (and print where); coordinates of the
                                      other commands are in the pixels of the last screenshot. A zoom's
                                      box is in the pixels of the last full screenshot
  screen.py click X Y [--double] [--right] [--expect TEXT] [--zoom | --shot] [--unchecked]
                                      after a zoom, --zoom or --shot says which picture X Y were
                                      measured on (without it the click is refused); a point outside
                                      that picture is refused. The click is refused when the screen
                                      around the point has changed since that picture (something came
                                      in front; --unchecked for a scripted run), and with --expect when
                                      those words are not at the point (macOS text recognition)
  screen.py type "text"               type text (not for passwords)
  screen.py key Return | Escape | Tab | cmd+space | cmd+q …
  screen.py password [--enter]        type the stored Mac password into the focused field
  screen.py serve                     for webssh's Screen view: one connection kept open, commands
                                      as JSON lines on stdin, answers as JSON lines on stdout
  screen.py ask "LABEL" [--detail TEXT] [--enter]
                                      ask the owner for another password in the webssh app (a
                                      sheet on their phone/iPad), then type it into the focused
                                      field; it passes through memory only, once
  screen.py verify X Y W H [--label TEXT] [--detail TEXT] [--margin PX]
                                      hand a CAPTCHA or human check to the owner. Use the box in
                                      the last screenshot's pixels. Margin is in screen pixels.
                                      The agent must leave the check to the owner and continue
                                      only when verify exits 0 (the owner tapped Done).

  serve op delta accepts optional "region": [x, y, w, h] in whole-screen fractions. The
  returned region describes the rounded pixel crop. Changing region sends a whole frame.
  serve op gesture takes "points": [[x, y, t], ...] from the owner's drag. Coordinates are
  whole-screen fractions; t is milliseconds from the press. A tap uses the existing click op.
"""

import argparse
import getpass
import hashlib
import signal
import http.cookies
import shutil
import time
import io
import urllib.error
import urllib.request
import asyncio
import datetime
import json
import math
import os
import re
import subprocess
import tempfile
import sys
from pathlib import Path


def check_expired(signum, frame):
    # Even a blocked stdin or library cleanup must finish within the check's deadline.
    os.write(1, b'{"ok": false, "why": "failed"}\n')
    os._exit(5)


if sys.argv[1:] == ["check"]:
    signal.signal(signal.SIGALRM, check_expired)
    signal.alarm(15)

import asyncvnc
from PIL import Image

USER = os.environ.get("SCREEN_USER") or getpass.getuser()
BUNDLED = Path(__file__).resolve().parent.parent.parts[-2:] == ("Resources", "runtime")
APP_TOOL = BUNDLED or bool(os.environ.get("WEBSSH_SCREEN_KEYCHAIN"))
HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("WEBSSH_CONFIG_DIR") or HOME / ".config" / "webssh")
STATE_DIR = CONFIG_DIR / "screen"
LOG = CONFIG_DIR / "screen-actions.log"
# Another screen than this Mac's own (a demo virtual machine, for filming): SCREEN_TARGET=<name>
# reads ~/.config/webssh/screen/targets/<name>.json: {"host", "port", "user"?, "vnc_password",
# "login_password"}. Everything of that screen (its helper, its screenshots) is kept apart, and
# `password` types THAT screen's login password: the Mac's own password never goes there.
TARGET = "" if APP_TOOL else os.environ.get("SCREEN_TARGET", "")
TARGET_CONFIG: dict = {}
if TARGET:
    TARGET_CONFIG = json.loads((STATE_DIR / "targets" / f"{TARGET}.json").read_text())
    STATE_DIR = STATE_DIR / "targets" / TARGET
HOST = str(TARGET_CONFIG.get("host", "127.0.0.1"))
PORT = int(os.environ.get("WEBSSH_SCREEN_PORT") or TARGET_CONFIG.get("port", 5900))
LAST = STATE_DIR / "last.json"
# Screenshots are made smaller than the screen (Retina is 3000+ pixels wide): enough to read a
# dialog, and quick to look at. `--zoom` gives a close look at a part at full resolution.
SHOT_WIDTH = 1600

# A connection over which the screen no longer sends pictures (see current() in daemon()).
STALLED = "the screen stopped sending pictures"
STALL_SECONDS = 4.0


def ask_whole(client) -> None:
    """Ask the screen for all of itself at once (a non-incremental FramebufferUpdateRequest),
    which a server answers even when it no longer answers the requests for changes."""
    width, height = client.video.width, client.video.height
    client.video.writer.write(b"\x03\x00" + (0).to_bytes(2, "big") * 2 + width.to_bytes(2, "big") + height.to_bytes(2, "big"))


def ask_corner(client) -> None:
    """Ask for one pixel of the screen (non-incremental): a cheap question a working connection
    answers at once. Used to tell a quiet screen from a connection that stopped working."""
    client.video.writer.write(b"\x03\x00" + (0).to_bytes(2, "big") * 2 + (1).to_bytes(2, "big") * 2)


# Quiet for longer than this, the connection is checked before an action is sent over it: the
# Screen Sharing of macOS VMs was seen (2026-11-24) to stop answering now and then, often right
# after a key had switched apps, and the keys and clicks sent then were lost without a word.
# A check is one round trip for one pixel.
QUIET_SECONDS = 1.0

MAX_VIEWER_FRAMES = 8
MAX_VIEWER_BYTES = 64 * 1024 * 1024
VIEWER_IDLE_SECONDS = 60

MODIFIERS = {"cmd": "Super_L", "command": "Super_L", "ctrl": "Control_L", "control": "Control_L", "alt": "Alt_L", "option": "Alt_L", "opt": "Alt_L", "shift": "Shift_L"}
KEYS = {"enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete", "left": "Left", "right": "Right", "up": "Up", "down": "Down"}


def note(what: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {f'[{TARGET}] ' if TARGET else ''}{what}\n")


def mac_password() -> str:
    """This Mac's account password, read inside this process at the moment it is needed; never printed or logged."""
    if APP_TOOL:
        # In the Mac app: the item the owner stored in the app (This Mac > Screen).
        service = os.environ.get("WEBSSH_SCREEN_KEYCHAIN") or "app.webssh.mac.screen"
        missing = "The Mac password is not stored in webssh: open webssh on this Mac, This Mac > Screen."
        if not BUNDLED and os.environ.get("WEBSSH_KEYCHAIN") == "off":
            sys.exit(missing)
        # `security` prints a password of plain characters as it is and any other one (an é, a 中, a backslash) in
        # hexadecimal; with -w it does so without saying which, and a password may itself look like hexadecimal.
        # With -g it says: `password: "plain"` or `password: 0xC3A9…`.
        result = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-a", USER, "-g"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        found = ""
        for line in result.stderr.decode("utf-8", "replace").splitlines():
            if line.startswith("password: 0x"):
                try:
                    found = bytes.fromhex(line[len("password: 0x"):].split()[0]).decode("utf-8")
                except ValueError:
                    found = ""
            elif line.startswith('password: "') and line.endswith('"') and len(line) > len('password: ""'):
                found = line[len('password: "'):-1]
        if result.returncode != 0 or not found:
            sys.exit(missing)
        return found
    result = subprocess.run([str(HOME / ".local" / "bin" / "key"), "get", "MAC_LOGIN_PASSWORD"], capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout:
        sys.exit("The Mac password is not in the Keychain: run  ~/.local/bin/key set MAC_LOGIN_PASSWORD --no-load")
    return result.stdout


def screen_login() -> tuple[str | None, str]:
    """Who to sign in to the screen as: this Mac's user with the Keychain password, or the target's own."""
    if TARGET:
        return TARGET_CONFIG.get("user"), str(TARGET_CONFIG["vnc_password"])
    return USER, mac_password()


# Linux with no VNC server: the X11 screen itself (x11screen.py), its display named here by the server
# (the desktop's own, or the virtual screen it started for the agents).
X11_DISPLAY = "" if TARGET else os.environ.get("WEBSSH_SCREEN_X11", "")


def open_screen():
    """The one connection to the screen: VNC (a Mac's Screen Sharing, a VM, a Linux desktop's VNC), or X11 on Linux."""
    if X11_DISPLAY:
        import x11screen

        return x11screen.connect(X11_DISPLAY)
    who, secret = screen_login()
    return asyncvnc.connect(HOST, PORT, who, secret)


# A new connection to Screen Sharing takes the keyboard away from whatever had it (seen 2026-11-25 on macOS 26.5: a
# dialog's field was typed into by a helper that was already running, and got nothing, or the last two letters, from
# one that had just connected; a click on the field first, and all of it arrived). So what types something secret
# never starts a helper by itself: the click that puts the keyboard in the field is what starts it, and the same
# helper then types.
# Where the stored Mac password may be typed. The keyboard must be in a secure (password) field, and the process
# that holds it must be macOS's own authentication: an administrator, installer or keychain prompt (SecurityAgent),
# the lock screen (loginwindow), or the small unlock panel of System Settings. Then a tricked agent cannot have the
# password typed into a web page, a document, or the user-name field of a prompt (where it would show in clear and
# could be read from a screenshot). Asked of macOS itself, with nothing installed and no permission: Secure Event
# Input and who holds it, and that holder's windows (measured on macOS 26.5, 2026-11-26: every password field of the
# three passes, every user-name field, Safari's password fields and Terminal's Secure Keyboard Entry do not).
PASSWORD_FIELD_JXA = r"""
ObjC.import('CoreGraphics'); ObjC.import('AppKit'); ObjC.import('Carbon');
const SYSTEM = {
  'com.apple.SecurityAgent': ['/System/Library/Frameworks/Security.framework/Versions/A/MachServices/SecurityAgent.bundle/Contents/MacOS/SecurityAgent', 1000],
  'com.apple.loginwindow': ['/System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow', 2000],
  // On a Mac with Touch ID the system's "Touch ID or enter your password" sheet is this one. (Its path is as on
  // macOS 26.5; no Mac with Touch ID was at hand to see its windows, so any window of its own on screen counts.)
  'com.apple.LocalAuthentication.UIAgent': ['/System/Library/Frameworks/LocalAuthentication.framework/Support/coreautha.bundle/Contents/MacOS/coreautha', -100000],
};
const SETTINGS = ['com.apple.systempreferences', '/System/Applications/System Settings.app/Contents/MacOS/System Settings'];
// Whether process `pid` is macOS's own authentication with a window of its own on screen: { ok, why, windows } (its
// windows that count, by number and place, so that a caller can tell the same dialog from another one later).
function judge(pid) {
  const a = $.NSRunningApplication.runningApplicationWithProcessIdentifier(pid);
  const bundle = a && !a.isNil() && !a.bundleIdentifier.isNil() ? ObjC.unwrap(a.bundleIdentifier) : '';
  const path = a && !a.isNil() && !a.executableURL.isNil() ? ObjC.unwrap(a.executableURL.path) : '';
  const name = a && !a.isNil() && !a.localizedName.isNil() ? ObjC.unwrap(a.localizedName) : 'another program';
  const windows = (ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1 | 16, 0))) || []).filter((w) => w.kCGWindowOwnerPID === pid);
  const seen = (list) => list.map((w) => [w.kCGWindowNumber, w.kCGWindowBounds.X, w.kCGWindowBounds.Y, w.kCGWindowBounds.Width, w.kCGWindowBounds.Height]);
  const rule = SYSTEM[bundle];
  if (rule) {
    const mine = windows.filter((w) => w.kCGWindowLayer >= rule[1]);
    return rule[0] === path && mine.length > 0 ? { ok: true, why: bundle, windows: seen(mine) } : { ok: false, why: 'the password field belongs to ' + name };
  }
  if (bundle === SETTINGS[0] && path === SETTINGS[1]) {
    const mine = windows.filter((w) => w.kCGWindowLayer === 0);
    const sizes = mine.map((w) => w.kCGWindowBounds);
    const biggest = Math.max(0, ...sizes.map((b) => b.Width * b.Height));
    // Its unlock panel is a small window of its own, 260 points wide on macOS 26.5 and as tall as its words need
    // (323 points in Users & Groups, some 370 for "Privacy & Security is trying to modify your system settings":
    // the release check of 2026-11-26 met that one and was refused by a narrower rule). Other password fields of
    // System Settings (a Wi-Fi password, another account's) stand in wider sheets, some with "Show password".
    const panels = mine.filter((w) => { const b = w.kCGWindowBounds; return b.Width >= 240 && b.Width <= 300 && b.Height >= 260 && b.Height <= 480 && b.Width * b.Height < biggest; });
    return panels.length > 0 && mine.length >= 2 ? { ok: true, why: 'System Settings unlock panel', windows: seen(panels) } : { ok: false, why: 'the password field is a field of System Settings, not its unlock panel' };
  }
  return { ok: false, why: 'the password field belongs to ' + name };
}
function run() {
  const answer = (verdict) => JSON.stringify(verdict);
  if (!$.IsSecureEventInputEnabled()) return answer({ ok: false, why: 'the keyboard is not in a password field' });
  let pid = null;
  try {
    const app = Application.currentApplication(); app.includeStandardAdditions = true;
    const m = app.doShellScript('/usr/sbin/ioreg -l -w 0 -d 4 -c IOResources -k IOConsoleUsers').match(/"kCGSSessionSecureInputPID"=(\d+)/);
    if (m) pid = Number(m[1]);
  } catch (e) {}
  const held = pid === null ? { ok: false, why: 'macOS does not say which program has the password field' } : judge(pid);
  if (held.ok) return answer({ ok: true, why: held.why });
  // Another app can hold macOS's secure input for days (WeChat did, 2026-12-04), and macOS then names it while a
  // dialog's password field has the keyboard. The keyboard is the front app's: when that is macOS's own
  // authentication, whether its password field (not its user-name field) has the keyboard is for the caller to make
  // sure of by what the dialog says (password_field_at, and the check after the first character).
  // (Only when macOS did name a holder, and only for its authentication prompts and the lock screen: an unlock panel
  // of System Settings is told from its other sheets by its size alone.)
  const front = $.NSWorkspace.sharedWorkspace.frontmostApplication;
  const frontPid = front && !front.isNil() ? front.processIdentifier : null;
  if (pid !== null && frontPid !== null && frontPid !== pid) {
    const shown = judge(frontPid);
    if (shown.ok && shown.why === 'System Settings unlock panel') return answer({ ok: false, why: held.why });
    const display = $.CGDisplayBounds($.CGMainDisplayID());
    if (shown.ok) return answer({ ok: false, why: held.why, front: shown.why, windows: shown.windows, display: [display.size.width, display.size.height] });
  }
  return answer({ ok: false, why: held.why });
}
"""
INPUT_OPS = ("move", "click", "drag", "scroll", "key", "type", "password", "typed")
ONLY_SYSTEM_FIELDS = ("the stored Mac password is typed only into a password field of macOS itself (an administrator or keychain "
                      "prompt, the lock screen, the unlock panel of System Settings)")


def system_password_field() -> tuple[bool, str, dict | None]:
    """Is the keyboard of THIS Mac in a password field of macOS's own authentication? (ok, why, front). Anything unclear
    is a no. `front`, with a no: macOS's own authentication is the app in front while another app holds the secure
    input macOS would name the field's owner by ({"app", "windows"}: its dialog windows, by number and place); whether
    the keyboard is in its password field is then for the caller to make sure of (password_field_at, after_first)."""
    try:
        out = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", PASSWORD_FIELD_JXA], capture_output=True, text=True, timeout=10)
        verdict = json.loads(out.stdout.strip() or "{}")
        front = ({"app": str(verdict["front"]), "windows": verdict["windows"], "display": verdict.get("display")}
                 if verdict.get("front") and verdict.get("windows") else None)
        return verdict.get("ok") is True, str(verdict.get("why") or "macOS gave no answer"), front
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "macOS could not be asked where the keyboard is", None


# The words that mark a field as the password's, as a label beside it or as the hint inside it, and those of a field
# that shows what is typed. (macOS's dialogs in English and Chinese.)
PASSWORD_WORDS = re.compile(r"^(?:enter\s+(?:your\s+)?|输入|輸入)?(?:pass(?:word|code)|密\s*[码碼]|口令)\s*[:：]?$", re.IGNORECASE)
NAME_WORDS = re.compile(r"^(?:user\s*name|name|account(?:\s+name)?|用户名|用戶名|名称|名稱|帐户|帳戶|账户)\s*[:：]?$", re.IGNORECASE)
DOTS = re.compile(r"^[\s•●·∙⋅*.…]+$")


def read_lines(image) -> list[dict] | None:
    """The lines of text in a PIL image ([{"text", "x", "y", "w", "h"}], image pixels), or None when there is no way to read."""
    program = reader()
    if program is None or sys.platform != "darwin":
        return None
    with tempfile.NamedTemporaryFile(dir=STATE_DIR, suffix=".png", delete=False) as temp:
        image.save(temp, format="PNG")
    try:
        done = subprocess.run([str(program), temp.name], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        os.unlink(temp.name)
    if done.returncode != 0:
        return None
    try:
        return [line for line in json.loads(done.stdout or "[]") if isinstance(line.get("text"), str)]
    except ValueError:
        return None


def shown_in_clear(before: list[dict], after: list[dict], ch: str) -> bool:
    """Whether the dialog read again after the first character may show it (it went into a field that shows what is
    typed, a user name's): any words it did not have before, or a reading that no longer has most of its words (then
    nothing can be told). Only dots, and words gone (the hint of the field typed into), are what a password field does."""
    same = lambda text: re.sub(r"\s+", "", text).casefold()
    had = {same(line["text"]) for line in before if same(line["text"])}
    now = {same(line["text"]) for line in after if same(line["text"])}
    if any(not DOTS.match(line["text"]) and same(line["text"]) and same(line["text"]) not in had for line in after):
        return True
    return len(had & now) * 2 < len(had)


def password_field_at(lines: list[dict], x: int, y: int) -> str | None:
    """Why the field at (x, y) of a dialog read as `lines` (in the same pixels) is not marked as the password's, or None
    when it is: on its row, a "Password"/"密码" label to its left or that hint inside it, and no user-name label."""
    row = [line for line in lines if line["y"] - line["h"] * 0.75 <= y <= line["y"] + line["h"] * 1.75 and line["x"] <= x + 400]
    if any(NAME_WORDS.match(line["text"].strip()) for line in row):
        return "the field clicked is the user name's"
    marks = [line for line in row if PASSWORD_WORDS.match(line["text"].strip())]
    if not marks:
        return "the field clicked is not marked as a password field"
    # In the field itself: right of a label that ends in a colon ("Password:"), or on the hint inside the field (which
    # starts a little inside its left edge). A click beside it leaves the keyboard where it was (the user name's field).
    if not any(x > line["x"] + line["w"] if line["text"].strip()[-1:] in ":：" else x >= line["x"] - 24 for line in marks):
        return "the click was beside the password field, not in it"
    return None


CLICK_FIRST = ("click the field first (shot, then click X Y on it) and repeat this: a new connection to the screen "
               "takes the keyboard away from the field, and what is typed next would arrive nowhere")


# Said after a key or text that went out on a connection where no click has placed the keyboard yet.
NO_CLICK_YET = "\nnote: no click has placed the keyboard on this connection yet; if nothing happened, click the target first"


def untypable(text: str) -> str:
    """The characters of `text` that Screen Sharing's keyboard has no key for (a 中, an emoji): typing sends keys."""
    return "".join(sorted({ch for ch in text if ch != "\n" and ch not in asyncvnc.key_codes}))


class CannotType(Exception):
    """Said before anything was typed, so that no half of a text or a password is left in a field."""


def typable(text: str, secret: bool) -> str:
    bad = untypable(text)
    if bad:
        # (Which characters of a password they are is nobody's to read in a log or a conversation.)
        raise CannotType(
            f"nothing was typed: {len(bad)} of its characters cannot be typed through Screen Sharing (letters outside the Latin alphabet, emoji)"
            if secret
            else f"nothing was typed: Screen Sharing's keyboard has no key for {' '.join(bad[:12])}; put the text on the clipboard instead (printf '%s' \"…\" | LC_ALL=en_US.UTF-8 pbcopy), click the field, and press cmd+v"
        )
    return text


def login_password() -> str:
    """The password `password` types: this Mac's, or (for a target) that screen's own account password."""
    if TARGET:
        if "login_password" not in TARGET_CONFIG:
            sys.exit(f"screen: the target {TARGET} has no login_password set")
        return str(TARGET_CONFIG["login_password"])
    return mac_password()


def last_shot(frame=LAST) -> dict:
    try:
        return json.loads((frame if frame.exists() else LAST).read_text())
    except (OSError, ValueError):
        sys.exit("Take a screenshot first (screen.py shot): coordinates are in its pixels.")


def last_scale(state: dict | None = None, frame=LAST) -> tuple[float, int, int]:
    """Screen pixels per screenshot pixel, and the offset of a zoomed shot."""
    try:
        if state is None:
            state = last_shot(frame)
        return float(state["scale"]), int(state.get("x", 0)), int(state.get("y", 0))
    except Exception:
        sys.exit("Take a screenshot first (screen.py shot): coordinates are in its pixels.")


def records(frame) -> tuple[Path, Path, Path]:
    """This caller's record of its last full screenshot, and where its own copies of the last shot and zoom are kept
    (shot.png and zoom.png are the helper's, shared with whoever looks next)."""
    base = frame if frame is not None else LAST
    return (base.with_name(base.stem + "-shot.json"), base.with_name(base.stem + "-shot.png"),
            base.with_name(base.stem + "-zoom.png"))


def measured_on(args, frame) -> dict:
    """The picture this command's coordinates were measured on. After a zoom the caller says which one (--zoom or
    --shot): on 2 Dec 2026 coordinates measured on the full screenshot were taken in a zoom's pixels, and the click
    landed somewhere else entirely."""
    last = last_shot(frame)
    if last.get("kind") not in ("shot", "zoom"):
        sys.exit("screen: nothing done: take a new screenshot first (screen.py shot); the last one was taken by an "
                 "older version of this tool")
    if getattr(args, "in_zoom", False):
        if last["kind"] != "zoom":
            sys.exit("screen: nothing done: --zoom, but the last picture is a full screenshot (shot.png)")
        return last
    if last["kind"] == "shot":
        return last
    if getattr(args, "in_shot", False):
        try:
            return json.loads(records(frame)[0].read_text())
        except (OSError, ValueError):
            sys.exit("screen: nothing done: no full screenshot yet; take one (screen.py shot)")
    w, h = last.get("size", ("?", "?"))
    sys.exit(f"screen: nothing done: the last picture is a zoom (zoom.png, {w}x{h}). Say which picture these "
             "coordinates were measured on: --zoom for the zoom, --shot for the last full screenshot (shot.png)")


def on_screen(state: dict, x: float, y: float) -> tuple[int, int]:
    """A point of the picture `state` describes, in screen pixels; a point outside that picture is refused."""
    w, h = state.get("size", (0, 0))
    if not (0 <= x < w and 0 <= y < h):
        which = "zoom" if state.get("kind") == "zoom" else "screenshot"
        sys.exit(f"screen: nothing done: {x},{y} is outside the {which} it was measured on ({w}x{h})")
    scale, ox, oy = last_scale(state)
    return int(ox + x * scale), int(oy + y * scale)


# The area around a click compared with the picture it was measured on (in that picture's pixels, each way), the
# difference a pixel may show and still count as the same (compressed frames differ a little), and the share of
# the area that may differ (a caret, a spinner).
SAME_RADIUS, SAME_LEVEL, SAME_SHARE = 24, 48, 0.25
# Around a click, how far the words of --expect are looked for, and how far from the point they may stand (screen
# pixels): a button's label is near its middle, a link's words are where it is clicked.
READ_BOX, READ_NEAR = (900, 260), 60


def look(box: tuple[int, int, int, int]):
    """The screen as it is now, in a box of screen pixels: (the box as the helper clipped it, an RGB image)."""
    import base64
    reply = call({"op": "look", "box": list(box)})
    x0, y0, x1, y1 = reply["box"]
    return (x0, y0, x1, y1), Image.frombytes("RGB", (x1 - x0, y1 - y0), base64.b64decode(reply["rgb"]))


def unchanged(state: dict, x: float, y: float, now, now_box) -> str | None:
    """Why the screen around (x, y) no longer looks as in the picture it was measured on, or None when it does."""
    import numpy
    try:
        picture = Image.open(state["picture"]).convert("RGB")
    except (KeyError, OSError):
        return "the picture it was measured on is gone; take a new screenshot"
    scale, ox, oy = last_scale(state)
    box = (max(0, round(x) - SAME_RADIUS), max(0, round(y) - SAME_RADIUS),
           min(picture.width, round(x) + SAME_RADIUS), min(picture.height, round(y) + SAME_RADIUS))
    then = picture.crop(box)
    sx0, sy0, sx1, sy1 = (round(ox + box[0] * scale), round(oy + box[1] * scale),
                          round(ox + box[2] * scale), round(oy + box[3] * scale))
    part = now.crop((sx0 - now_box[0], sy0 - now_box[1], sx1 - now_box[0], sy1 - now_box[1]))
    if part.size != then.size:
        part = part.resize(then.size, Image.LANCZOS)
    differs = (numpy.abs(numpy.asarray(part, dtype="int16") - numpy.asarray(then, dtype="int16")).max(axis=2) > SAME_LEVEL)
    share = float(differs.mean())
    if share > SAME_SHARE:
        return f"{round(share * 100)}% of the area around the point looks different from the picture"
    return None


def tesseract_lines(image: str) -> str:
    """Linux: the lines of text Tesseract finds in an image, in screen-ocr's JSON ([{"text", "x", "y", "w", "h"}])."""
    done = subprocess.run([shutil.which("tesseract") or "tesseract", image, "-", "-l", tesseract_languages(), "tsv"],
                          capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"exit {done.returncode}")
    lines: dict = {}
    for row in done.stdout.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or not cols[11].strip() or cols[0] != "5":
            continue
        x, y, w, h = (int(cols[i]) for i in (6, 7, 8, 9))
        key = (cols[1], cols[2], cols[3], cols[4])
        line = lines.setdefault(key, {"text": [], "x": x, "y": y, "r": x + w, "b": y + h})
        line["text"].append(cols[11])
        line["x"], line["y"] = min(line["x"], x), min(line["y"], y)
        line["r"], line["b"] = max(line["r"], x + w), max(line["b"], y + h)
    return json.dumps([{"text": " ".join(l["text"]), "x": l["x"], "y": l["y"], "w": l["r"] - l["x"], "h": l["b"] - l["y"]} for l in lines.values()])


def tesseract_languages() -> str:
    """English, and Simplified Chinese when its data is installed (as screen-ocr reads both)."""
    try:
        have = subprocess.run([shutil.which("tesseract") or "tesseract", "--list-langs"], capture_output=True, text=True, timeout=10).stdout.split()
    except OSError:
        have = []
    return "+".join(lang for lang in ("eng", "chi_sim") if lang in have) or "eng"


def reader() -> Path | None:
    """The text-recognition helper (ocr.swift): built next to this script for the Mac app, or built here once from
    its source where the Mac has Apple's command line tools. None when neither is possible. (On Linux: Tesseract,
    when it is installed: read_near calls it itself.)"""
    if sys.platform != "darwin":
        found = shutil.which("tesseract")
        return Path(found) if found else None
    beside = Path(__file__).with_name("screen-ocr")
    if beside.is_file() and os.access(beside, os.X_OK):
        return beside
    source = Path(__file__).with_name("ocr.swift")
    if not source.is_file():
        return None
    built = CONFIG_DIR / "screen" / "bin" / ("screen-ocr-" + hashlib.sha256(source.read_bytes()).hexdigest()[:16])
    if built.is_file():
        return built
    # (Asking xcrun without the command line tools installed would put macOS's offer to install them on screen.)
    if subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True).returncode != 0:
        return None
    built.parent.mkdir(parents=True, exist_ok=True)
    temp = built.with_suffix(".building")
    made = subprocess.run(["/usr/bin/xcrun", "swiftc", "-O", str(source), "-o", str(temp)], capture_output=True, timeout=300)
    if made.returncode != 0 or not temp.is_file():
        return None
    os.replace(temp, built)
    return built


def read_near(text: str, sx: int, sy: int, now, now_box) -> str | None:
    """Why the words `text` are not at screen point (sx, sy), or None when they are."""
    import re
    program = reader()
    if program is None:
        if sys.platform != "darwin":
            return "text recognition is not available on this computer: install Tesseract (sudo apt install tesseract-ocr), or click without --expect"
        return "text recognition is not available on this Mac (no screen-ocr helper, and it cannot be built here)"
    with tempfile.NamedTemporaryFile(dir=STATE_DIR, suffix=".png", delete=False) as temp:
        now.save(temp, format="PNG")
    try:
        if sys.platform != "darwin":
            try:
                done = subprocess.CompletedProcess([], 0, tesseract_lines(temp.name), "")
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as err:
                done = subprocess.CompletedProcess([], 1, "", str(err))
        else:
            done = subprocess.run([str(program), temp.name], capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(temp.name)
    if done.returncode != 0:
        return "text recognition failed: " + (done.stderr.strip() or f"exit {done.returncode}")
    flat = lambda words: re.sub(r"\s+", "", words).casefold()
    want = flat(text)
    seen = []
    for line in json.loads(done.stdout or "[]"):
        x0, y0 = now_box[0] + line["x"], now_box[1] + line["y"]
        dx = max(x0 - sx, 0, sx - (x0 + line["w"]))
        dy = max(y0 - sy, 0, sy - (y0 + line["h"]))
        distance = math.hypot(dx, dy)
        if want and want in flat(line["text"]) and distance <= READ_NEAR:
            return None
        seen.append((distance, line["text"]))
    near = " · ".join(f"“{words}”" for _, words in sorted(seen)[:4])
    return f"“{text}” is not at that point" + (f"; nearest: {near}" if near else "; no words found near it")


def before_click(args, state: dict, x: float, y: float, sx: int, sy: int) -> None:
    """Refuse a click whose target is not what the caller saw (or, with --expect, not the words it means)."""
    if getattr(args, "unchecked", False) and not getattr(args, "expect", None):
        return
    half = (READ_BOX[0] // 2, READ_BOX[1] // 2) if getattr(args, "expect", None) else (SAME_RADIUS * 4, SAME_RADIUS * 4)
    now_box, now = look((sx - half[0], sy - half[1], sx + half[0], sy + half[1]))
    problems = []
    if not getattr(args, "unchecked", False):
        changed = unchanged(state, x, y, now, now_box)
        if changed:
            problems.append(f"the screen there has changed since the picture ({changed}): something may have come "
                            "in front, or the page moved")
    if getattr(args, "expect", None):
        missing = read_near(args.expect, sx, sy, now, now_box)
        if missing:
            problems.append(missing)
    if problems:
        note(f"click at screen {sx},{sy} refused: " + "; ".join(problems))
        sys.exit("screen: nothing done: " + "; ".join(problems) + ". Take a new screenshot and measure again"
                 + ("" if getattr(args, "unchecked", False) else " (a scripted run whose screen changes on purpose "
                    "can pass --unchecked)") + ".")


def keys_of(spec: str) -> list[str]:
    """"cmd+space" -> ["Super_L", "space"]; other names are X keysyms ("F5", "Page_Down")."""
    names = []
    for raw in spec.split("+"):
        token = raw.strip()
        low = token.lower()
        names.append(MODIFIERS.get(low) or KEYS.get(low) or (low if len(low) == 1 else token))
    return names


def key_description(spec: str) -> str:
    """What the action log says about one key press: never a character that was typed.
    A named key (Return, Escape, an arrow) and a shortcut held with cmd or ctrl are not text, and stay readable;
    a letter, a digit, a space, and those with shift or option (which type a character) are "a key"."""
    parts = [part for part in spec.lower().split("+") if part]
    last = parts[-1] if parts else ""
    held = set(parts[:-1])
    if held & {"cmd", "command", "ctrl", "control"} or (last in KEYS and last != "space" and not held & {"alt", "option"}):
        return f"key {spec}"
    return "a key"


WEBSSH = os.environ.get("WEBSSH_URL", "http://127.0.0.1:8722")
ROOT = HOME / "webssh"


def accepted_by(server_port: int, client_port: int) -> int | None:
    """Linux: who accepted this connection (the server's end of it, from the kernel's table). Another user of the
    computer could hold the port while webssh is down: what this tool sends goes only to its own user's server."""
    try:
        lines = Path("/proc/net/tcp").read_text().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        f = line.split()
        if len(f) >= 10 and f[1] == f"0100007F:{server_port:04X}" and f[2] == f"0100007F:{client_port:04X}" and f[3] == "01":
            return int(f[7])
    return None


def webssh_request(method: str, path: str, body=None, cookie: str = "", timeout: float = 70, capability: str = ""):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Origin": WEBSSH, "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if capability:
        headers["X-Webssh-Secret-Capability"] = capability
    if sys.platform.startswith("linux"):
        # (Imported under names of their own: an `import urllib…` here would make `urllib` local to the whole function.)
        from http.client import HTTPConnection
        from urllib.parse import urlparse

        url = urlparse(WEBSSH)
        conn = HTTPConnection(url.hostname, url.port, timeout=timeout)
        try:
            conn.connect()
            if accepted_by(url.port, conn.sock.getsockname()[1]) != os.getuid():
                raise RuntimeError(f"another user's program answers on 127.0.0.1:{url.port}, not your Afaron; nothing was sent to it")
            conn.request(method, path, body=data, headers=headers)
            res = conn.getresponse()
            payload = res.read()
            if res.status >= 400:
                raise urllib.error.HTTPError(WEBSSH + path, res.status, res.reason, res.headers, io.BytesIO(payload))
            return json.loads(payload or b"{}"), res.headers
        finally:
            conn.close()
    req = urllib.request.Request(WEBSSH + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read() or b"{}"), res.headers


def webssh_login() -> str:
    node = shutil.which("node") or "/opt/homebrew/bin/node"
    command = [node, str(ROOT / "server" / "index.ts"), "--print-token"]
    if os.environ.get("WEBSSH_TOKEN_CMD"):
        command = json.loads(os.environ["WEBSSH_TOKEN_CMD"])
        if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
            sys.exit("webssh: invalid sign-in command")
    token = subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()
    _, headers = webssh_request("POST", "/api/login", {"token": token})
    jar = http.cookies.SimpleCookie(headers.get("Set-Cookie", ""))
    return "; ".join(f"{k}={v.value}" for k, v in jar.items())


def asking_process() -> dict:
    pane = os.environ.get("TMUX_PANE")
    return {"pid": os.getpid(), **({"pane": pane} if pane else {})}


def ask_owner(label: str, detail: str) -> str | None:
    """Ask the owner in the webssh app; the password, or None when they declined or did not answer."""
    cookie = webssh_login()
    answer, _ = webssh_request("POST", "/api/secret/ask", {"label": label, "detail": detail, **asking_process()}, cookie)
    ask_id = answer["ask"]["id"]
    note(f"asked the owner for a password: {label}")
    print(f"asked in the webssh app: {label} (waiting up to 5 minutes)", flush=True)
    deadline = time.time() + 330
    while time.time() < deadline:
        stay()
        # (The Mac answers within 50 seconds when nothing came: the helper is told to stay well inside its two minutes.)
        result, _ = webssh_request("GET", f"/api/secret/wait?id={ask_id}", None, cookie, capability=answer.get("capability", ""))
        if result.get("state") == "answered":
            return result["value"]
        if result.get("state") in ("declined", "expired"):
            print(f"the owner {'declined' if result['state'] == 'declined' else 'did not answer in time'}")
            note(f"no password given ({result['state']}): {label}")
            return None
    return None


def screen_box(x: float, y: float, w: float, h: float, sw: int, sh: int) -> tuple[int, int, int, int]:
    """Clipped pixel edges, keeping at least 2% of each screen dimension even at its far edge."""
    min_w, min_h = math.ceil(sw / 50), math.ceil(sh / 50)
    left = max(0, min(round(x), sw - min_w))
    top = max(0, min(round(y), sh - min_h))
    return (left, top, max(left + min_w, min(round(x + w), sw)),
            max(top + min_h, min(round(y + h), sh)))


def verify(args, frame=LAST) -> bool:
    note("reading the last screenshot's coordinates for a human check")
    state = measured_on(args, frame)
    on_screen(state, args.x, args.y)
    scale, ox, oy = last_scale(state)
    sw, sh = state.get("screen", (0, 0))
    if sw <= 0 or sh <= 0:
        sys.exit("Take a screenshot first (screen.py shot): its screen size is needed.")
    w, h = args.w * scale, args.h * scale
    margin = max(80, 0.25 * max(w, h)) if args.margin is None else args.margin
    if w <= 0 or h <= 0 or not math.isfinite(margin) or margin < 0:
        sys.exit("screen: verify needs a positive width and height and a non-negative margin")
    left, top, right, bottom = screen_box(ox + args.x * scale - margin, oy + args.y * scale - margin,
                                          w + 2 * margin, h + 2 * margin, sw, sh)
    region = {"x": left / sw, "y": top / sh, "w": (right - left) / sw, "h": (bottom - top) / sh}
    note(f"human check at screen {left},{top} to {right},{bottom}; signing in to webssh")
    cookie = webssh_login()
    note("requesting the owner's help with the human check")
    answer, _ = webssh_request("POST", "/api/human/ask", {"label": args.label, "detail": args.detail, "region": region, **asking_process()}, cookie)
    check_id = answer["check"]["id"]
    note("the owner was asked to complete the human check")
    print("Asked the owner in webssh to complete the human check (waiting up to 5 minutes).", flush=True)
    deadline = time.monotonic() + 300
    while (remaining := deadline - time.monotonic()) > 0:
        note("waiting for the owner's answer to the human check")
        try:
            result, _ = webssh_request("GET", f"/api/human/wait?id={check_id}", None, cookie, timeout=min(70, remaining))
        except TimeoutError:
            continue
        outcome = result["state"]
        if outcome != "waiting":
            break
    else:
        outcome = "expired"
    message = {"done": "The owner says the human check is done.", "declined": "The owner declined the human check.",
               "expired": "The human check expired."}[outcome]
    note(message)
    print(message)
    return outcome == "done"


async def serve() -> None:
    """
    Keep one connection to the screen open and follow its changes. Commands, one JSON object per
    line on stdin, each answered by one JSON line on stdout (several may be under way at once):

      {"id": 1, "op": "delta", "client": "c1", "width": 1280, "quality": 55, "full": false, "wait": 15}
          what changed on the screen since this client's last frame, as JPEG rectangles at
          `width` pixels wide; waits up to `wait` seconds for a change when nothing has changed.
          Optional "region": [x, y, w, h] crops before scaling. The first frame, a new width
          or region, `full`, or a change over most of the frame: one whole frame.
      {"id": 2, "op": "click", "x": 0.5, "y": 0.25, "double": false, "right": false}   (0..1)
      {"id": 3, "op": "key", "spec": "cmd+space"}   {"id": 4, "op": "type", "text": "hello"}
      {"id": 5, "op": "gesture", "points": [[0.5, 0.25, 0], [0.6, 0.28, 180]]}

    Ends after two minutes without a command (webssh starts it again when needed).
    """
    import base64
    import io

    import numpy as np

    loop = asyncio.get_running_loop()
    stdin = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(stdin), sys.stdin)

    def answer(message: dict) -> None:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

    TILE = 32
    clients: dict[str, dict] = {}

    def prune_frames() -> None:
        cutoff = loop.time() - VIEWER_IDLE_SECONDS
        size = sum(state["frame"].nbytes for state in clients.values())
        # Completed frames are inserted in time order, with the oldest first.
        for name, state in list(clients.items()):
            if len(clients) <= MAX_VIEWER_FRAMES and size <= MAX_VIEWER_BYTES and state["used"] > cutoff:
                continue
            # A long poll can still hold the metadata. Release its pixels here too.
            size -= state.pop("frame").nbytes
            del clients[name]

    async with open_screen() as client:
        changes = 0
        last_change = loop.time()
        changed = asyncio.Condition()
        pointer_lock = asyncio.Lock()
        # Set when the screen stopped sending pictures: this helper then ends.
        stalled = asyncio.Event()

        async def follow() -> None:
            nonlocal changes, last_change
            client.video.refresh()
            while True:
                kind = await client.read()
                if kind is asyncvnc.UpdateType.VIDEO:
                    async with changed:
                        changes += 1
                        last_change = loop.time()
                        changed.notify_all()
                    client.video.refresh()  # incremental from now on: only what changes

        async def answered(ask) -> None:
            """Send a non-incremental request and wait for the answer, or give up on this
            connection (see the daemon's answered(): this helper then ends, and webssh starts a
            new one when the screen is next wanted)."""
            before = changes
            ask(client)
            # Asked once more before the connection is given up: Screen Sharing can be slow to answer for a moment while
            # macOS takes a password (the release check of 0.1.20, 2026-12-04: a key after the stored password typed
            # into System Settings' unlock panel found the connection "stopped", three times out of three).
            end, again = loop.time() + STALL_SECONDS, True
            while changes == before:
                if loop.time() > end:
                    if again:
                        again = False
                        ask(client)
                        end = loop.time() + STALL_SECONDS
                        continue
                    stalled.set()
                    raise RuntimeError(STALLED)
                await asyncio.sleep(0.02)

        async def alive() -> None:
            """Before a click, a drag, a key or typing: a connection quiet for a while is checked."""
            if loop.time() - last_change > QUIET_SECONDS:
                await answered(ask_corner)

        async def keepalive() -> None:
            while not stalled.is_set():
                await asyncio.sleep(10)
                prune_frames()
                try:
                    await alive()
                except RuntimeError:
                    return

        def frame_at(width: int, box: tuple | None) -> np.ndarray:
            image = Image.fromarray(client.video.as_rgba())
            if box is not None:
                image = image.crop(box)
            image = image.convert("RGB")
            if width < image.width:
                image = image.resize((width, max(1, round(image.height * width / image.width))), Image.BILINEAR)
            return np.asarray(image)

        def jpeg(pixels: np.ndarray, quality: int) -> str:
            buffer = io.BytesIO()
            Image.fromarray(pixels).save(buffer, "JPEG", quality=quality, optimize=True)
            return base64.b64encode(buffer.getvalue()).decode()

        def changed_rects(before: np.ndarray, now: np.ndarray) -> tuple[list[tuple[int, int, int, int]], float]:
            """Rectangles (x, y, w, h) covering the tiles that differ, and the share of tiles that do."""
            h, w = now.shape[:2]
            rows, cols = -(-h // TILE), -(-w // TILE)
            pad = np.zeros((rows * TILE, cols * TILE), bool)
            pad[:h, :w] = np.any(before != now, axis=2)
            dirty = pad.reshape(rows, TILE, cols, TILE).any(axis=(1, 3))
            share = float(dirty.mean())
            # Runs of dirty tiles in each row; a run continues downwards while the row below has
            # exactly the same run.
            runs: dict[tuple[int, int], list[int]] = {}
            rects = []
            for r in range(rows):
                c = 0
                current = {}
                while c < cols:
                    if dirty[r, c]:
                        start = c
                        while c < cols and dirty[r, c]:
                            c += 1
                        key = (start, c)
                        top = runs.get(key, [r])[0]
                        current[key] = [top]
                    else:
                        c += 1
                for key, (top,) in runs.items():
                    if key not in current:
                        rects.append((key[0], top, key[1] - key[0], r - top))
                runs = current
            for key, (top,) in runs.items():
                rects.append((key[0], top, key[1] - key[0], rows - top))
            out = []
            for c0, r0, cw, rh in rects:
                x, y = c0 * TILE, r0 * TILE
                out.append((x, y, min(cw * TILE, w - x), min(rh * TILE, h - y)))
            return out, share

        async def delta(command: dict) -> dict:
            name = str(command.get("client", "default"))[:40]
            region = command.get("region")
            width = max(1 if region is not None else 320, min(int(command.get("width", 1280)), client.video.width or 4000))
            quality = max(25, min(int(command.get("quality", 55)), 90))
            prune_frames()
            state = clients.get(name)
            whole = bool(command.get("full")) or state is None or state["width"] != width
            why = "asked" if command.get("full") else "first" if state is None else "width" if whole else ""
            if not whole and region != state["region"]:
                whole, why = True, "region"
            began = loop.time()
            limit = began + max(0.0, min(float(command.get("wait", 15)), 25))
            if client.video.data is None:
                async with changed:
                    await asyncio.wait_for(changed.wait_for(lambda: client.video.data is not None), timeout=5)
            if whole:
                # A whole frame shows the screen as it is NOW: ask for all of it and wait until it
                # has come (a server can stop sending the changes).
                await answered(ask_whole)
            while True:
                if not whole and state["seen"] >= changes and loop.time() < limit:
                    try:
                        async with changed:
                            await asyncio.wait_for(changed.wait_for(lambda: changes > state["seen"]), timeout=limit - loop.time())
                    except asyncio.TimeoutError:
                        pass
                seen = changes
                sw, sh = client.video.width, client.video.height
                box = None
                if region is not None:
                    rx, ry, rw, rh = region
                    box = screen_box(rx * sw, ry * sh, rw * sw, rh * sh, sw, sh)
                now = frame_at(width, box)
                h, w = now.shape[:2]
                rects: list[tuple[int, int, int, int]] = []
                if not whole:
                    if "frame" not in state:
                        whole, why = True, "first"
                    elif state["frame"].shape != now.shape:
                        whole, why = True, "shape"
                    else:
                        rects, share = changed_rects(state["frame"], now)
                        why = f"share {share:.2f}"
                        if share > 0.6:
                            whole = True
                # A change too small to show at this size: keep waiting for one that does.
                if whole or rects or loop.time() >= limit:
                    break
                state["seen"] = seen
                del now
            waited = loop.time() - began
            if whole:
                rects = [(0, 0, w, h)]
            previous = clients.pop(name, None)
            if previous is not None:
                del previous["frame"]
            if now.nbytes <= MAX_VIEWER_BYTES:
                clients[name] = {"width": width, "region": region, "frame": now, "seen": seen, "used": loop.time()}
                prune_frames()
            parts = [{"x": x, "y": y, "w": rw, "h": rh, "jpeg": jpeg(now[y:y + rh, x:x + rw], quality)} for x, y, rw, rh in rects]
            reply = {"size": [w, h], "screen": [sw, sh], "full": whole, "rects": parts, "waited": round(waited * 1000), "why": why}
            if box is not None:
                left, top, right, bottom = box
                reply["region"] = [left / sw, top / sh, (right - left) / sw, (bottom - top) / sh]
            return reply

        async def handle(command: dict) -> None:
            ident = command.get("id")
            op = command.get("op")
            try:
                if follower.done():
                    raise RuntimeError("the connection to the screen ended")
                if op in ("click", "gesture", "key", "type"):
                    await alive()
                width, height = client.video.width, client.video.height
                if op == "delta":
                    answer({"id": ident, **(await delta(command))})
                elif op == "click":
                    x = int(max(0.0, min(1.0, float(command["x"]))) * (width - 1))
                    y = int(max(0.0, min(1.0, float(command["y"]))) * (height - 1))
                    async with pointer_lock:
                        client.mouse.move(x, y)
                        await asyncio.sleep(0.08)
                        button = 2 if command.get("right") else 0
                        client.mouse.click(button)
                        if command.get("double"):
                            await asyncio.sleep(0.08)
                            client.mouse.click(button)
                    note(f"click at screen {x},{y} (webssh screen view)")
                    answer({"id": ident, "ok": True})
                elif op == "gesture":
                    points = command["points"]
                    async with pointer_lock:
                        x, y, _ = points[0]
                        client.mouse.move(int(x * (width - 1)), int(y * (height - 1)))
                        await asyncio.sleep(0.05)
                        with client.mouse.hold():
                            pressed = loop.time()
                            for x, y, t in points[1:]:
                                delay = pressed + t / 1000 - loop.time()
                                if delay > 0:
                                    await asyncio.sleep(delay)
                                client.mouse.move(int(x * (width - 1)), int(y * (height - 1)))
                    note(f"gesture of {len(points)} points over {points[-1][2]} ms (webssh screen view)")
                    answer({"id": ident, "ok": True})
                elif op == "key":
                    client.keyboard.press(*keys_of(str(command["spec"])))
                    note(f"{key_description(str(command['spec']))} (webssh screen view)")
                    answer({"id": ident, "ok": True})
                elif op == "type":
                    # (secret: a password the owner gave for a system dialog, typed a character at a time by webssh
                    # after asking where the keyboard is: not one word of it in this log, nor in an error.)
                    secret = command.get("secret") is True
                    text = typable(str(command["text"])[:2000], secret=secret)
                    client.keyboard.write(text)
                    if not secret:
                        note(f"typed {len(text)} characters (webssh screen view)")
                    answer({"id": ident, "ok": True})
                else:
                    answer({"id": ident, "error": f"unknown op {op}"})
            except Exception as err:  # noqa: BLE001 - reported to the caller
                answer({"id": ident, "error": str(err) or type(err).__name__})

        follower = asyncio.create_task(follow())
        keeper = asyncio.create_task(keepalive())
        tasks: set[asyncio.Task] = set()
        note("screen view opened (webssh)")
        reading: asyncio.Future | None = None
        try:
            while True:
                # The next command, two idle minutes, or the screen no longer sending pictures (then
                # this helper ends, and webssh starts a new one, with a new connection, when needed).
                if reading is None:
                    reading = asyncio.ensure_future(stdin.readline())
                stall = asyncio.ensure_future(stalled.wait())
                done, _ = await asyncio.wait({reading, stall}, timeout=120, return_when=asyncio.FIRST_COMPLETED)
                stall.cancel()
                if stalled.is_set():
                    note(f"{STALLED}: the screen view's connection ends")
                    await asyncio.sleep(0.2)  # the answer saying so goes out first
                    break
                if reading not in done:
                    break
                line = reading.result()
                reading = None
                if not line:
                    break
                try:
                    command = json.loads(line)
                except ValueError:
                    continue
                task = asyncio.create_task(handle(command))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            if reading is not None:
                reading.cancel()
            follower.cancel()
            keeper.cancel()
            for task in tasks:
                task.cancel()
            note("screen view closed (webssh)")


SOCK = STATE_DIR / "daemon.sock"
DAEMON_LOG = STATE_DIR / "daemon.log"


async def daemon() -> None:
    """
    The helper behind the commands: ONE connection to the screen, kept open between commands.
    (A new connection for every command made macOS announce "Your screen is being controlled"
    each time, and that took the keyboard away from a password dialog between the click and the
    typing.) Listens on a socket only this user can open; ends after two minutes without a command.
    """
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    SOCK.unlink(missing_ok=True)
    loop = asyncio.get_running_loop()
    async with open_screen() as client:
        last_update = loop.time()
        last_command = loop.time()
        got_frame = asyncio.Event()
        # Whether a click has put the keyboard somewhere on this connection (see CLICK_FIRST).
        clicked = False
        # Where that click was (screen pixels): the field a password typed next goes into.
        last_click: tuple[int, int] | None = None
        input_lock = asyncio.Lock()
        # Set when the screen stopped sending pictures: this helper then ends (see current()).
        stalled = asyncio.Event()
        pointer = [client.video.width // 2, client.video.height // 2]
        recording: dict = {}

        async def glide(x: int, y: int, seconds: float) -> None:
            """Move the pointer there along a straight line, easing in and out (for filming)."""
            x0, y0 = pointer
            steps = max(1, int(seconds * 60))
            for i in range(1, steps + 1):
                t = i / steps
                e = t * t * (3 - 2 * t)
                px, py = round(x0 + (x - x0) * e), round(y0 + (y - y0) * e)
                client.mouse.move(px, py)
                pointer[0], pointer[1] = px, py
                if steps > 1:
                    await asyncio.sleep(seconds / steps)

        async def record(path: str, fps: int, cursor: bool, width: int, full_refresh: float = 0.0) -> None:
            """The screen as a video file: the framebuffer sampled `fps` times a second into ffmpeg."""
            from PIL import ImageDraw

            await asyncio.wait_for(got_frame.wait(), timeout=8)
            sw, sh = client.video.width, client.video.height
            w = min(width, sw) if width else sw
            h = round(sh * w / sw)
            proc = await asyncio.create_subprocess_exec(
                shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", path,
                stdin=asyncio.subprocess.PIPE)
            recording["proc"] = proc
            recording["frames"] = 0
            began = loop.time()
            refreshed = began
            # A plain arrow, drawn where the pointer is: the framebuffer does not carry the cursor.
            arrow = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]
            k = max(1, round(sh / 900))
            try:
                while not recording.get("stop"):
                    image = Image.fromarray(client.video.as_rgba()).convert("RGB")
                    if cursor:
                        px, py = pointer
                        ImageDraw.Draw(image).polygon([(px + ax * k, py + ay * k) for ax, ay in arrow], fill=(255, 255, 255), outline=(0, 0, 0))
                    if w != sw:
                        image = image.resize((w, h), Image.BILINEAR)
                    # Hold to the wall clock: when a frame took longer than 1/fps to get (a busy
                    # screen, a whole-screen refresh), repeat it so the video's time stays real time.
                    due = max(1, int((loop.time() - began) * fps) + 1 - recording["frames"])
                    data = image.tobytes()
                    for _ in range(due):
                        proc.stdin.write(data)
                        await proc.stdin.drain()
                    recording["frames"] += due
                    # Opt-in: some VNC servers (macOS in a VM) leave stale patches after a menu or
                    # panel closes; a whole-screen (non-incremental) request every so often clears them.
                    if full_refresh and loop.time() - refreshed >= full_refresh:
                        refreshed = loop.time()
                        client.video.writer.write(b"\x03\x00" + (0).to_bytes(2, "big") * 2 + sw.to_bytes(2, "big") + sh.to_bytes(2, "big"))
                    # Keep to the clock: frame n is due at began + n / fps.
                    await asyncio.sleep(max(0.0, began + recording["frames"] / fps - loop.time()))
            finally:
                proc.stdin.close()
                await proc.wait()

        async def follow() -> None:
            nonlocal last_update
            client.video.refresh()
            while True:
                kind = await client.read()
                if kind is asyncvnc.UpdateType.VIDEO:
                    last_update = loop.time()
                    got_frame.set()
                    client.video.refresh()

        async def settled(quiet: float = 0.25, longest: float = 1.5) -> None:
            """Until the screen has stopped changing for a moment (so a screenshot shows the result of the last action)."""
            await asyncio.wait_for(got_frame.wait(), timeout=8)
            end = loop.time() + longest
            while loop.time() < end and loop.time() - last_update < quiet:
                await asyncio.sleep(0.05)

        async def answered(ask) -> None:
            """Send a non-incremental request and wait for the screen's answer, or give up on this
            connection (this helper then ends; the next command connects afresh)."""
            await asyncio.wait_for(got_frame.wait(), timeout=8)
            before = last_update
            ask(client)
            # Asked once more before the connection is given up: Screen Sharing can be slow to answer for a moment while
            # macOS takes a password (the release check of 0.1.20, 2026-12-04: a key after the stored password typed
            # into System Settings' unlock panel found the connection "stopped", three times out of three).
            end, again = loop.time() + STALL_SECONDS, True
            while last_update == before:
                if loop.time() > end:
                    if again:
                        again = False
                        ask(client)
                        end = loop.time() + STALL_SECONDS
                        continue
                    stalled.set()
                    raise RuntimeError(STALLED)
                await asyncio.sleep(0.02)

        async def current() -> None:
            """The picture as the screen is NOW: ask for all of it, not only what changed, and wait
            until it has come. A Screen Sharing server was seen to stop answering the requests for
            changes; a screenshot would then show the screen as it was minutes ago."""
            await answered(ask_whole)

        async def alive() -> None:
            """Before a click, a key or typing: a connection quiet for a while is checked first."""
            if loop.time() - last_update > QUIET_SECONDS:
                await answered(ask_corner)

        async def keepalive() -> None:
            """A small question every ten seconds keeps an idle connection working."""
            while not stalled.is_set():
                await asyncio.sleep(10)
                try:
                    await alive()
                except (RuntimeError, asyncio.TimeoutError):
                    return

        async def write(text: str, delay: float = 0.05) -> None:
            for ch in text:
                if ch == "\n":
                    client.keyboard.press("Return")
                else:
                    client.keyboard.write(ch)
                await asyncio.sleep(delay)

        async def front_dialog(front: dict) -> tuple[tuple[int, int, int, int] | None, list[dict] | None, str]:
            """The window of macOS's own authentication in front (system_password_field) that the last click was in,
            read: (its box in screen pixels, its lines of text in screen pixels, why not when either is None)."""
            await current()
            await settled()
            pixels = client.video.as_rgba()
            height, width = pixels.shape[:2]
            points = front.get("display") or [0, 0]
            # (Only a screen that is this Mac's main display: the windows' places are in its points.)
            if not points[0] or not points[1] or abs(width / height - points[0] / points[1]) > 0.01:
                return None, None, "the screen shared is not just this Mac's main display, so where the dialog is cannot be told"
            scale = width / float(points[0])
            boxes = [(int(w[1] * scale), int(w[2] * scale), int((w[1] + w[3]) * scale), int((w[2] + w[4]) * scale)) for w in front["windows"]]
            mine = [b for b in boxes if last_click and b[0] <= last_click[0] < b[2] and b[1] <= last_click[1] < b[3]]
            if not mine:
                return None, None, f"the last click was not on the dialog of {front['app']} in front"
            x0, y0, x1, y1 = max(0, mine[0][0]), max(0, mine[0][1]), min(width, mine[0][2]), min(height, mine[0][3])
            if x1 - x0 < 20 or y1 - y0 < 20:
                return None, None, "its dialog is not on the screen"
            lines = await asyncio.to_thread(read_lines, Image.fromarray(pixels[y0:y1, x0:x1, :3].copy()))
            if lines is None:
                return (x0, y0, x1, y1), None, "its dialog could not be read to see which field has the keyboard"
            return (x0, y0, x1, y1), [{**line, "x": line["x"] + x0, "y": line["y"] + y0} for line in lines], ""

        async def do(command: dict) -> dict:
            nonlocal clicked, last_click
            op = command.get("op")
            if op == "keyboard":
                # Has a click put the keyboard somewhere since this helper connected? (See CLICK_FIRST.)
                return {"ok": True, "clicked": clicked}
            if op in ("password", "typed") and not clicked:
                return {"error": f"nothing was typed: {CLICK_FIRST}"}
            if op in ("move", "click", "drag", "scroll", "key", "type", "password", "typed"):
                await alive()
            if op in ("drag", "scroll", "key", "type", "typed"):
                last_click = None  # (the keyboard may be elsewhere now: a password needs a click on its field first)
            if op in ("move", "click", "drag"):
                # A point past the screen's edge is not clamped onto it: the edge itself does things (an auto-hidden
                # Dock comes up, a hot corner fires). On 2 Dec 2026 three clicks at y 2022-2058 of a 1964-high
                # screen raised the hidden Dock and brought a Chrome window to the front.
                width, height = client.video.width, client.video.height
                points = [(command.get("x"), command.get("y"))] + ([(command.get("x2"), command.get("y2"))] if op == "drag" else [])
                for x, y in points:
                    if width and height and not (0 <= int(x) < width and 0 <= int(y) < height):
                        return {"error": f"nothing done: {int(x)},{int(y)} is outside the screen ({width}x{height}). Coordinates are in the pixels of the last shot or zoom; take a new shot and measure again"}
            if op == "stay":
                # Nothing to do: a command that waits for its owner (ask) says so now and then, and this helper
                # (which ends after two minutes without a command) stays, with the keyboard where a click put it.
                return {"ok": True}
            if op == "shot":
                await current()
                await settled()
                return save_shot(client.video.as_rgba(), command.get("zoom"), command.get("base"), command.get("observing", False))
            if op == "look":
                # The screen as it is now, in one box of screen pixels (RGB, row by row): what a click is about to
                # hit, to compare with the picture its coordinates were measured on and to read its words.
                await current()
                await settled()
                pixels = client.video.as_rgba()
                height, width = pixels.shape[:2]
                x0, y0, x1, y1 = (int(v) for v in command["box"])
                x0, y0, x1, y1 = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
                if x1 <= x0 or y1 <= y0:
                    return {"error": "nothing to look at: the box is outside the screen"}
                import base64
                crop = pixels[y0:y1, x0:x1, :3].copy()
                return {"box": [x0, y0, x1, y1], "rgb": base64.b64encode(crop.tobytes()).decode()}
            if op == "move":
                await glide(int(command["x"]), int(command["y"]), float(command.get("seconds", 0)))
                return {"ok": True}
            if op == "scroll":
                lines = int(command["lines"])
                scroll = client.mouse.scroll_down if lines > 0 else client.mouse.scroll_up
                scroll(abs(lines))
                note(f"scrolled {lines} wheel ticks")
                return {"ok": True}
            if op == "record_start":
                if recording.get("task") and not recording["task"].done():
                    return {"error": "already recording"}
                recording.clear()
                recording["path"] = str(command["path"])
                recording["task"] = asyncio.create_task(record(str(command["path"]), int(command.get("fps", 30)), bool(command.get("cursor", True)), int(command.get("width", 0)), float(command.get("full_refresh", 0))))
                note(f"recording the screen to {command['path']}")
                return {"ok": True}
            if op == "record_stop":
                task = recording.get("task")
                if not task:
                    return {"error": "not recording"}
                recording["stop"] = True
                try:
                    await task
                finally:
                    # Also when the recording failed (no ffmpeg, a bad path, no frame): it is over.
                    frames, path = recording.get("frames", 0), recording.get("path", "")
                    recording.clear()
                note(f"recording ended ({frames} frames)")
                return {"ok": True, "frames": frames, "path": path}
            if op == "click":
                x, y = int(command["x"]), int(command["y"])
                await glide(x, y, float(command.get("glide", 0)))
                await asyncio.sleep(0.15)
                button = 2 if command.get("right") else 0
                client.mouse.click(button)
                if command.get("double"):
                    await asyncio.sleep(0.08)
                    client.mouse.click(button)
                await asyncio.sleep(0.3)
                note(f"{'double-' if command.get('double') else ''}{'right-' if command.get('right') else ''}click at screen {x},{y}")
                clicked = True
                last_click = (x, y)
                return {"ok": True}
            if op == "drag":
                # Press at one point, glide to the other, let go: moves a window by its title bar.
                await glide(int(command["x"]), int(command["y"]), 0)
                await asyncio.sleep(0.15)
                with client.mouse.hold():
                    await asyncio.sleep(0.15)
                    await glide(int(command["x2"]), int(command["y2"]), float(command.get("seconds", 0.6)))
                    await asyncio.sleep(0.15)
                await asyncio.sleep(0.3)
                note(f"drag from screen {command['x']},{command['y']} to {command['x2']},{command['y2']}")
                return {"ok": True}
            if op == "key":
                client.keyboard.press(*keys_of(str(command["spec"])))
                await asyncio.sleep(0.2)
                note(key_description(str(command["spec"])))
                return {"ok": True, "clicked": clicked}
            if op == "type":
                await write(typable(str(command["text"]), secret=False), float(command.get("delay", 0.05)))
                note(f"typed {len(str(command['text']))} characters")
                return {"ok": True, "clicked": clicked}
            if op == "password" and not TARGET:
                # (Asked at the last moment: the keyboard can have moved since the click.)
                allowed, why, front = await asyncio.to_thread(system_password_field)
                read: list[dict] | None = None
                if not allowed and front is not None:
                    # Another app holds macOS's secure input (WeChat does for days), so macOS cannot say whose field
                    # has the keyboard; macOS's own authentication is in front. Its dialog says which field the click
                    # put the keyboard in: the one marked "Password" ("密码"), not the user name's. (The click must be
                    # the last thing done on this connection: a key or text since can have moved the keyboard.)
                    if last_click is None:
                        why = f"{why}, and no click on its password field came last on this connection (a key, text or a scroll since may have moved the keyboard)"
                    else:
                        _, read, problem = await front_dialog(front)
                        if read is not None:
                            problem = password_field_at(read, *last_click) or ""
                        if problem:
                            why = f"{why}, and {problem}"
                        else:
                            allowed = True
                if not allowed:
                    note(f"the stored login password was NOT typed: {why}")
                    return {"error": f"nothing was typed: {ONLY_SYSTEM_FIELDS}; now {why}. Click the password field of the system's own dialog and repeat; for any other password use `ask`"}
                # And asked again before every character (the first too: reading the dialog took a moment): something
                # that takes the keyboard away while the password is being typed (a window opened meanwhile) gets at
                # most the character that was on its way. Found by its dialog, it must stay that same dialog (the
                # same windows in the same places, still in front), whatever macOS says of secure input meanwhile.
                secret = typable(login_password(), secret=True)
                sent = 0
                try:
                    for index, ch in enumerate(secret):
                        now_ok, now_why, now_front = await asyncio.to_thread(system_password_field)
                        still = now_ok if front is None or read is None else (now_front is not None and now_front["app"] == front["app"] and now_front["windows"] == front["windows"])
                        if not still:
                            note(f"typing the stored login password was stopped after {sent} characters: {now_why}")
                            if not sent:
                                return {"error": f"nothing was typed: the keyboard left the system's password field before the first character ({now_why}). Look at the screen and repeat"}
                            return {"error": f"typing stopped after {sent} characters: the keyboard left the system's password field ({now_why}). Look at the screen: clear whatever holds the typed characters, and tell the user that part of the Mac password may have been typed outside a password field"}
                        await write(ch, 0.02)
                        sent += 1
                        if index == 0 and read is not None:
                            # The dialog read again after the first character: had it gone into a field that shows what
                            # is typed (the user name's kept the keyboard), it shows; a reading that tells nothing stops too.
                            await asyncio.sleep(0.25)
                            _, again, _ = await front_dialog(front)
                            if again is None or shown_in_clear(read, again, ch):
                                note("typing the stored login password was stopped after one character: it may show in the dialog")
                                return {"error": "typing stopped after 1 character: " + ("the dialog could not be read again to check that it went into the password field" if again is None else "the dialog's words changed, so it may have gone into a field that shows what is typed") + ". Look at the screen: clear that field (if it shows a character, tell the user one character of the Mac password was shown), click the password field itself and repeat"}
                except Exception as err:  # noqa: BLE001 - what was typed is said, whatever went wrong
                    if not sent:
                        raise
                    note(f"typing the stored login password was stopped after {sent} characters: {type(err).__name__}")
                    return {"error": f"typing stopped after {sent} characters ({err}). Look at the screen: clear whatever holds the typed characters, and tell the user that part of the Mac password may have been typed outside a password field"}
                finally:
                    del secret
                note("typed the stored login password")
                if command.get("enter"):
                    await asyncio.sleep(0.2)
                    client.keyboard.press("Return")
                    await asyncio.sleep(0.2)
                return {"ok": True}
            if op in ("password", "typed"):
                # This screen's own password (the Mac's is read here, from the Keychain), or one the owner just gave.
                await write(typable(login_password() if op == "password" else str(command["text"]), secret=True), float(command.get("delay", 0.05)))
                note("typed the stored login password" if op == "password" else f"typed a password the owner gave for: {command.get('label', '')}")
                if command.get("enter"):
                    await asyncio.sleep(0.2)
                    client.keyboard.press("Return")
                    await asyncio.sleep(0.2)
                return {"ok": True}
            return {"error": f"unknown op {op}"}

        async def on_client(reader, writer) -> None:
            nonlocal last_command
            try:
                line = await reader.readline()
                if not line:
                    return
                last_command = loop.time()
                try:
                    command = json.loads(line)
                    if command.get("op") in INPUT_OPS:
                        # (One at a time: a click from another caller must not land between two characters of a password.)
                        async with input_lock:
                            reply = await do(command)
                    else:
                        reply = await do(command)
                except Exception as err:  # noqa: BLE001 - reported to the caller
                    reply = {"error": str(err) or type(err).__name__}
                last_command = loop.time()
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_unix_server(on_client, path=str(SOCK))
        os.chmod(SOCK, 0o600)
        follower = asyncio.create_task(follow())
        keeper = asyncio.create_task(keepalive())
        note("screen helper started")
        try:
            # Kept alive while a recording is really under way (a failed one does not count), or
            # for two minutes after the last command.
            # A connection that stopped bringing pictures ends: the next command makes a new one.
            while ((recording.get("task") is not None and not recording["task"].done()) or loop.time() - last_command < 120) and not follower.done() and not stalled.is_set():
                await asyncio.sleep(0.25)
        finally:
            server.close()
            follower.cancel()
            keeper.cancel()
            SOCK.unlink(missing_ok=True)
            note("screen helper ended" + (f" ({STALLED})" if stalled.is_set() else ""))


def start_daemon() -> None:
    import socket

    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = open(DAEMON_LOG, "a")
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "daemon"], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    deadline = time.time() + 12
    while time.time() < deadline:
        time.sleep(0.15)
        if SOCK.exists():
            try:
                probe = socket.socket(socket.AF_UNIX)
                probe.connect(str(SOCK))
                probe.close()
                # macOS announces the new connection; give that a moment before the first action.
                time.sleep(1.0)
                return
            except OSError:
                pass
    tail = DAEMON_LOG.read_text()[-400:] if DAEMON_LOG.exists() else ""
    sys.exit("screen: the helper did not start" + (": Screen Sharing refused the stored Mac password" if "Auth failed" in tail else f" ({tail.strip().splitlines()[-1] if tail.strip() else 'no output'})"))


def keyboard_placed() -> bool:
    """Is a helper running, and has a click put the keyboard somewhere on its connection? Never starts one."""
    import socket

    try:
        connection = socket.socket(socket.AF_UNIX)
        connection.settimeout(5)
        connection.connect(str(SOCK))
        connection.sendall(b'{"op": "keyboard"}\n')
        data = b""
        while not data.endswith(b"\n"):
            chunk = connection.recv(4096)
            if not chunk:
                break
            data += chunk
        connection.close()
        return json.loads(data or b"{}").get("clicked") is True
    except (OSError, ValueError):
        return False


def stay() -> None:
    """Tell a running helper to stay (it ends after two minutes without a command). Never starts one."""
    import socket

    try:
        connection = socket.socket(socket.AF_UNIX)
        connection.settimeout(5)
        connection.connect(str(SOCK))
        connection.sendall(b'{"op": "stay"}\n')
        connection.recv(4096)
        connection.close()
    except OSError:
        pass


def call(command: dict, timeout: float = 40, again: bool = True) -> dict:
    import socket

    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(timeout)
    try:
        connection.connect(str(SOCK))
    except OSError:
        start_daemon()
        connection = socket.socket(socket.AF_UNIX)
        connection.settimeout(timeout)
        connection.connect(str(SOCK))
    connection.sendall((json.dumps(command) + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = connection.recv(65536)
        if not chunk:
            break
        data += chunk
    connection.close()
    reply = json.loads(data or b"{}")
    if reply.get("error") == STALLED and not again and command.get("op") in ("password", "typed", "type", "key"):
        # (A click or a screenshot is simply sent again on the new connection, below. A key is not: it would go to
        # whatever has the keyboard after the new connection took it away, see CLICK_FIRST.)
        what = "pressed" if command.get("op") == "key" else "typed"
        sys.exit(f"screen: nothing was {what}: the connection to the screen had stopped, and a new one does not have the keyboard; {CLICK_FIRST}")
    if reply.get("error") == STALLED and again:
        # That helper's connection stopped bringing pictures and it is ending: once it has, a new
        # one connects afresh, and the command is sent again.
        deadline = time.time() + 5
        while SOCK.exists() and time.time() < deadline:
            time.sleep(0.1)
        note("the screen stopped sending pictures to the helper; connecting again")
        return call(command, timeout, again=False)
    if reply.get("error"):
        sys.exit(f"screen: {reply['error']}")
    return reply


def save_shot(pixels, zoom, base=None, observing=False) -> dict:
    image = Image.fromarray(pixels).convert("RGB")
    if zoom:
        scale, ox, oy = last_scale(base)
        x, y, w, h = zoom
        box = (int(ox + x * scale), int(oy + y * scale), int(ox + (x + w) * scale), int(oy + (y + h) * scale))
        image = image.crop(box)
        coords = {"scale": 1.0, "x": box[0], "y": box[1]}
    else:
        scale = max(1.0, image.width / SHOT_WIDTH)
        image = image.resize((round(image.width / scale), round(image.height / scale)), Image.LANCZOS)
        coords = {"scale": scale, "x": 0, "y": 0}
    coords["screen"] = [pixels.shape[1], pixels.shape[0]]
    out = STATE_DIR / (("looking-" if observing else "") + ("zoom.png" if zoom else "shot.png"))
    image.save(out)
    if not observing:
        LAST.write_text(json.dumps(coords))
    note(f"screenshot{' (zoom)' if zoom else ''}")
    return {"path": str(out), "size": [image.width, image.height], "screen": coords["screen"], "coords": coords}


def check() -> None:
    def read_password():
        if not sys.stdin.isatty():
            return sys.stdin.readline().removesuffix("\n")
        # Also read from stdin when someone runs the check at a terminal. Restore the
        # terminal's original echo setting on success, interrupt, or deadline.
        import termios
        fd = sys.stdin.fileno()
        original = termios.tcgetattr(fd)
        quiet = list(original)
        quiet[3] &= ~termios.ECHO

        def expired(signum, frame):
            termios.tcsetattr(fd, termios.TCSANOW, original)
            check_expired(signum, frame)

        handler = signal.signal(signal.SIGALRM, expired)
        try:
            termios.tcsetattr(fd, termios.TCSANOW, quiet)
            return sys.stdin.readline().removesuffix("\n")
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, original)
            signal.signal(signal.SIGALRM, handler)

    async def size(password):
        async with asyncvnc.connect("127.0.0.1", PORT, USER, password) as client:
            # Only Apple's account authentication sets host_key. A guest session or a
            # shared VNC password cannot establish that the supplied Mac password worked.
            if client.host_key is None:
                raise ValueError()
            return {"ok": True, "width": client.video.width, "height": client.video.height}

    try:
        reply = asyncio.run(size(read_password()))
        code = 0
    except PermissionError:
        reply, code = {"ok": False, "why": "refused"}, 3
    except ConnectionRefusedError:
        reply, code = {"ok": False, "why": "off"}, 4
    except Exception:
        reply, code = {"ok": False, "why": "failed"}, 5
    finally:
        signal.alarm(0)
    print(json.dumps(reply))
    sys.exit(code)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("shot")
    p.add_argument("--zoom", nargs=4, type=int, metavar=("X", "Y", "W", "H"))
    sub.add_parser("check")
    sub.add_parser("serve")
    # (The same commands in the Mac app as on a Mac that runs webssh from its sources: what the owner of the Mac
    # set up in the app, their agents can use.)
    p = sub.add_parser("click")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--double", action="store_true")
    p.add_argument("--right", action="store_true")
    p.add_argument("--glide", type=float, default=0, help="seconds the pointer takes to get there (for filming)")
    p = sub.add_parser("move")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--seconds", type=float, default=0.5)
    p = sub.add_parser("scroll")
    p.add_argument("lines", type=int, help="wheel ticks at the pointer; positive scrolls down, negative up")
    p = sub.add_parser("drag")
    for name in ("x", "y", "x2", "y2"):
        p.add_argument(name, type=int)
    p.add_argument("--seconds", type=float, default=0.6)
    p = sub.add_parser("record")
    p.add_argument("what", choices=["start", "stop"])
    p.add_argument("path", nargs="?")
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--no-cursor", action="store_true")
    p.add_argument("--width", type=int, default=1920, help="width of the video in pixels (0: the screen's own)")
    p.add_argument("--full-refresh", type=float, default=0.0, help="ask for the whole screen every N seconds while recording (clears stale patches some servers leave)")
    p = sub.add_parser("type")
    p.add_argument("text")
    p.add_argument("--delay", type=float, default=0.05, help="seconds between characters")
    p = sub.add_parser("key")
    p.add_argument("spec")
    p = sub.add_parser("password")
    p.add_argument("--enter", action="store_true")
    p.add_argument("--delay", type=float, default=0.05, help="seconds between characters")
    sub.add_parser("daemon")
    p = sub.add_parser("ask")
    p.add_argument("label")
    p.add_argument("--detail", default="")
    p.add_argument("--enter", action="store_true")
    p = sub.add_parser("verify")
    for name in ("x", "y", "w", "h"):
        p.add_argument(name, type=int)
    p.add_argument("--label", default="A human check (CAPTCHA) on the Mac's screen")
    p.add_argument("--detail", default="")
    p.add_argument("--margin", type=float, help="margin on each side, in screen pixels")
    # Linux: start a program with its windows on this screen (the desktop's, or the virtual one).
    p = sub.add_parser("open")
    p.add_argument("program", nargs=argparse.REMAINDER)
    for action in ("click", "key", "type", "password", "ask", "drag", "scroll", "move", "verify", "open"):
        sub.choices[action].add_argument("--wait", type=float, default=90, metavar="SECONDS")
    for action in ("click", "drag", "move", "verify"):
        which = sub.choices[action].add_mutually_exclusive_group()
        which.add_argument("--zoom", dest="in_zoom", action="store_true", help="the coordinates are in the last zoom's pixels")
        which.add_argument("--shot", dest="in_shot", action="store_true", help="the coordinates are in the last full screenshot's pixels")
    for action in ("click", "drag"):
        sub.choices[action].add_argument("--expect", metavar="TEXT", help="click only if these words are at the point (macOS text recognition)")
        sub.choices[action].add_argument("--unchecked", action="store_true", help="do not compare the point with the picture (a scripted run whose screen changes on purpose)")
    sub.add_parser("wait").add_argument("--minutes", type=float, default=10)
    sub.add_parser("done")
    sub.add_parser("seat")
    args = parser.parse_args()
    if args.command == "password" and sys.platform != "darwin":
        sys.exit("password types a Mac's login password into macOS's own dialogs; there is no such thing here. "
                 "Never type this computer's account password (sudo, a keyring, a login screen): tell the user what needs it.")
    if args.command == "open" and (not X11_DISPLAY or not args.program):
        sys.exit("open starts a program on this computer's X11 screen (Linux); give the program: open firefox https://…")
    if hasattr(args, "wait") and (not math.isfinite(args.wait) or args.wait < 0):
        parser.error("--wait needs a non-negative number of seconds")

    if args.command in ("check", "serve", "daemon", "record"):
        return run(args)

    # The shared module ships inside the signed app. Import it without writing beside it.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "profiles"))
    looking = args.command == "shot"
    frame = None
    acted = False
    failed = None
    try:
        from seat import configured
        seat = configured(TARGET)
        # A spectator's zoom must not move the holder's next click.
        key = {k: v for k, v in seat.session.items() if k != "name"}
        frame = STATE_DIR / ("last-" + hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:24] + ".json")
        if looking:
            notice = seat.look()
        elif args.command == "seat":
            print(seat.status())
        elif args.command == "done":
            print(seat.done())
        elif args.command == "wait":
            if not 0 <= args.minutes <= 60:
                parser.error("--minutes must be between 0 and 60")
            seat.take(args.minutes * 60)
            print(seat.status())
        else:
            with seat.working(args.wait):
                # (An error of the action itself is not a lock error: it is raised below, after the turn is closed.)
                try:
                    run(args, frame, seat=seat)
                    acted = True
                except Exception as err:
                    failed = err
    except Exception as err:
        if getattr(err, "code", None) == 75:
            print(err, file=sys.stderr)
            sys.exit(75)
        notice = "The computer lock could not be checked."
        if not looking:
            sys.exit(notice + (" The action finished before the lock error." if acted else
                               " The action failed before the lock error." if failed else " The action was not done."))
    if failed:
        raise failed
    if looking:
        run(args, frame, observing=bool(notice))
        if notice:
            print(notice)


def run(args, frame=LAST, observing=False, seat=None) -> None:
    if args.command == "open":
        # (Its window takes the keyboard: only while this agent holds the screen, as for a click.)
        env = {**os.environ, "DISPLAY": X11_DISPLAY}
        started = subprocess.Popen(args.program, env=env, cwd=str(HOME), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        note(f"open {Path(args.program[0]).name}")
        print(f"started {Path(args.program[0]).name} on the screen {X11_DISPLAY} (pid {started.pid}); take a shot to see its window")
        return
    if args.command == "check":
        check()
    elif args.command == "serve":
        try:
            asyncio.run(serve())
        except PermissionError:
            # Screen Sharing refused the stored password: said by the exit status, which webssh's server reads.
            sys.exit(3)
    elif args.command == "daemon":
        asyncio.run(daemon())
    elif args.command == "verify":
        sys.exit(0 if verify(args, frame) else 1)
    elif args.command == "shot":
        base = None
        if args.zoom:
            # A zoom's box is measured on the last full screenshot, whatever was looked at since.
            try:
                base = json.loads(records(frame)[0].read_text())
            except (OSError, ValueError):
                sys.exit("screen: take a full screenshot first (screen.py shot): a zoom's box is in its pixels")
            zx, zy, zw, zh = args.zoom
            sw, sh = base.get("size", (0, 0))
            if zw <= 0 or zh <= 0 or zx < 0 or zy < 0 or zx + zw > sw or zy + zh > sh:
                sys.exit(f"screen: nothing done: the box {zx},{zy} {zw}x{zh} is not inside the last full screenshot ({sw}x{sh})")
        reply = call({"op": "shot", "zoom": args.zoom, "base": base, "observing": observing})
        if "coords" in reply:
            shot_record, shot_copy, zoom_copy = records(frame)
            state = dict(reply["coords"], kind="zoom" if args.zoom else "shot", size=reply["size"])
            # (This caller's own copy of what it saw: a click is compared with it, and shot.png is shared.)
            copy = zoom_copy if args.zoom else shot_copy
            shutil.copyfile(reply["path"], copy)
            state["picture"] = str(copy)
            for target in ([frame or LAST] if args.zoom else [frame or LAST, shot_record]):
                with tempfile.NamedTemporaryFile(dir=STATE_DIR, mode="w", delete=False) as temp:
                    json.dump(state, temp)
                os.replace(temp.name, target)
        print(f"{reply['path']}  ({reply['size'][0]}x{reply['size'][1]}; screen {reply['screen'][0]}x{reply['screen'][1]})")
    elif args.command == "click":
        state = measured_on(args, frame)
        sx, sy = on_screen(state, args.x, args.y)
        before_click(args, state, args.x, args.y, sx, sy)
        call({"op": "click", "x": sx, "y": sy, "double": args.double, "right": args.right, "glide": args.glide})
        print(f"clicked at screen {sx},{sy}")
    elif args.command == "move":
        sx, sy = on_screen(measured_on(args, frame), args.x, args.y)
        call({"op": "move", "x": sx, "y": sy, "seconds": args.seconds})
        print("moved")
    elif args.command == "scroll":
        call({"op": "scroll", "lines": args.lines}, again=False)
        print(f"scrolled {args.lines} wheel ticks")
    elif args.command == "drag":
        state = measured_on(args, frame)
        (sx, sy), (ex, ey) = on_screen(state, args.x, args.y), on_screen(state, args.x2, args.y2)
        before_click(args, state, args.x, args.y, sx, sy)
        call({"op": "drag", "x": sx, "y": sy, "x2": ex, "y2": ey, "seconds": args.seconds})
        print(f"dragged from screen {sx},{sy} to {ex},{ey}")
    elif args.command == "record":
        if args.what == "start":
            if not args.path:
                sys.exit("screen: record start needs a file to write")
            call({"op": "record_start", "path": str(Path(args.path).expanduser().resolve()), "fps": args.fps, "cursor": not args.no_cursor, "width": args.width, "full_refresh": args.full_refresh})
            print(f"recording to {args.path}")
        else:
            reply = call({"op": "record_stop"}, timeout=120)
            print(f"recorded {reply.get('frames')} frames to {reply.get('path')}")
    elif args.command == "type":
        reply = call({"op": "type", "text": args.text, "delay": args.delay}, timeout=40 + len(args.text) * (args.delay + 0.05), again=False)
        print(f"typed {len(args.text)} characters" + NO_CLICK_YET * (reply.get("clicked") is False))
    elif args.command == "key":
        reply = call({"op": "key", "spec": args.spec}, again=False)
        print(f"pressed {key_description(args.spec)}" + NO_CLICK_YET * (reply.get("clicked") is False))
    elif args.command == "password":
        if not keyboard_placed():
            sys.exit(f"screen: nothing was typed: {CLICK_FIRST}")
        call({"op": "password", "enter": args.enter, "delay": args.delay}, again=False)
        print("typed the stored login password" + (" and pressed Return" if args.enter else ""))
    elif args.command == "ask":
        if not keyboard_placed():
            sys.exit(f"screen: the owner was not asked: {CLICK_FIRST}")
        given = ask_owner(args.label, args.detail)
        if given is None:
            sys.exit(1)
        if not keyboard_placed():
            # (It ended while the owner was asked, whatever kept it from staying: typing now would go nowhere.)
            note(f"a password the owner gave was not typed (the connection to the screen had ended): {args.label}")
            sys.exit(f"screen: the owner answered, but nothing was typed: the connection to the screen ended meanwhile; {CLICK_FIRST}")
        if not seat.held():
            note("the asking session no longer holds the screen; its answer was not typed")
            sys.exit("The asking session no longer holds the screen. Nothing was typed.")
        call({"op": "typed", "text": given, "label": args.label, "enter": args.enter}, again=False)
        print("typed the password the owner gave" + (" and pressed Return" if args.enter else ""))


if __name__ == "__main__":
    main()
