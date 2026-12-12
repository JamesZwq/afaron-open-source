# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The webssh authors
"""One seat per computer. The screen CLI and both MCPs use this module."""
import contextlib
import fcntl
import json
import math
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, unquote


def output(command):
    # (A helper that is slow or missing answers nothing: it must never take the tool, or the server's session list, down.)
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, timeout=5, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (subprocess.SubprocessError, OSError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


# Linux: a process is read from /proc, and known by its start in clock ticks after boot. procps's lstart is worked
# out from the boot time on every run, which a clock set since boot moves (server/platform.ts says the same).
LINUX = sys.platform.startswith("linux")


def proc_read(pid, name):
    try:
        with open(f"/proc/{pid}/{name}", "rb") as file:
            return file.read().decode("utf-8", "replace")
    except OSError:
        return None


def proc_info(pid, command):
    text = proc_read(pid, "stat")
    # The name in parentheses may hold spaces and parentheses itself: the fields start after the LAST ")".
    # fields[0] is the state, [1] the parent, [4] the terminal (0: none), [19] the start.
    fields = text[text.rfind(")") + 1:].split() if text else []
    if len(fields) < 20 or not fields[19].isdigit() or fields[0] == "Z":
        return None
    info = int(fields[1]), {"pid": pid, "start": fields[19]}
    if not command:
        return info
    words = [word for word in (proc_read(pid, "cmdline") or "").split("\0") if word]
    return (*info, fields[4] if fields[4] != "0" else "?", " ".join(words))


def process_info(pid, command=False):
    if not isinstance(pid, int) or pid < 1:
        return None
    if LINUX:
        return proc_info(pid, command)
    columns = "ppid=,stat=,lstart=" + (",tty=,command=" if command else "")
    fields = output(["/bin/ps", "-ww", "-o", columns, "-p", str(pid)]).split(None, 8)
    if len(fields) < 7 or fields[1].startswith("Z"):
        return None
    info = int(fields[0]), {"pid": pid, "start": " ".join(fields[2:7])}
    return (*info, *fields[7:]) if command else info


def tmux_binary():
    return (os.environ.get("WEBSSH_TMUX") or shutil.which("tmux") or
              next((str(p) for p in (Path(__file__).resolve().parents[2] / "tmux",
                    Path("/opt/homebrew/bin/tmux"), Path("/usr/local/bin/tmux")) if p.is_file()), "tmux"))


def tmux(socket, target):
    fields = output([tmux_binary(), "-S", socket, "display-message", "-p", "-t", target,
                     "#{pid}|#{session_id}|#{session_name}"]).split("|", 2)
    if len(fields) == 3 and fields[0].isdigit() and fields[1].startswith("$"):
        return {"socket": os.path.realpath(socket), "server": int(fields[0]), "id": fields[1], "name": fields[2]}
    return None


def unix_sockets(pid):
    """The paths of the Unix sockets process `pid` holds: lsof on macOS; /proc on Linux, which seldom has lsof."""
    if not LINUX:
        lines = output(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-U", "-Fn"]).splitlines()
        return [line[1:] for line in lines if line.startswith("n/")]
    held = set()
    try:
        descriptors = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return []
    for fd in descriptors:
        try:
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if link.startswith("socket:["):
            held.add(link[8:-1])
    # Each row: Num RefCount Protocol Flags Type St Inode Path (a path may hold spaces).
    rows = (proc_read("net", "unix") or "").splitlines()[1:]
    return [row[7] for row in (line.split(None, 7) for line in rows) if len(row) == 8 and row[6] in held and row[7].startswith("/")]


def agent_command(command):
    executable = re.sub(r"^(?:\S*/)?node\s+", "", command)
    match = (re.search(r"(?:^|/)(claude|codex|gemini)(?:\.exe|\.js|/versions/\d+(?:\.\d+)+)?(?=\s|$)", executable)
             or re.search(r"/@anthropic-ai/(claude)-code/cli\.js(?=\s|$)", executable))
    if not match:
        return False
    file = executable[:match.end()]
    first = file.split()[0]
    return first == file or (os.path.isabs(file) and os.path.exists(file) and not os.path.isfile(first))


def identity():
    where, pane = os.environ.get("TMUX"), os.environ.get("TMUX_PANE")
    if where and pane:
        # (A tmux server that cannot be reached from here, as inside an agent's sandbox, or a pane that is gone, must not
        # stop the tool altogether, looking included: the caller is then told apart by its process, as outside tmux.)
        try:
            socket, server, _ = where.rsplit(",", 2)
            who = tmux(socket, pane)
        except Exception:
            who = None
        if who and str(who["server"]) == server:
            return who
    pid = os.getpid()
    tty = terminal = leader = agent = child = None
    sid = os.getsid(0)
    while True:
        info = process_info(pid, command=True)
        if not info:
            if agent:
                return agent
            raise RuntimeError("Could not identify the calling process.")
        parent, who, device, command = info
        if agent is None and agent_command(command):
            agent = who
        # Codex can strip TMUX from its MCP children. The pane process is a direct
        # child of its tmux server, even when the MCP itself has no terminal.
        if agent and re.match(r"^(?:\S*/)?tmux(?:[:\s]|$)", command):
            for socket in unix_sockets(pid):
                panes = output([tmux_binary(), "-S", socket, "list-panes", "-a", "-F", "#{pane_pid}|#{pane_id}"])
                for row in panes.splitlines():
                    process, _, pane_id = row.partition("|")
                    if process == str(child) and pane_id.startswith("%"):
                        owner = tmux(socket, pane_id)
                        if owner and owner["server"] == pid:
                            return owner
            return agent
        if tty is None:
            tty = device
        if device == tty and device not in ("??", "?"):
            terminal = who
        if pid == sid:
            leader = who
        if parent <= 1:
            return agent or terminal or leader or who
        child, pid = pid, parent


def same(a, b):
    if not a or not b:
        return False
    if "id" in a:
        return (a["id"] == b.get("id") and a["server"] == b.get("server") and
                (a["socket"] == b.get("socket") or os.path.realpath(a["socket"]) == os.path.realpath(b["socket"])))
    return a == b


def alive(who):
    if "pid" in who:
        info = process_info(who["pid"])
        return bool(info and info[1] == who)
    return same(who, tmux(who["socket"], who["id"] + ":"))


def name(who):
    return who.get("name") or f"PID {who['pid']}"


class Busy(Exception):
    code = 75


# The lock's clock stops while the computer sleeps (macOS: CLOCK_UPTIME_RAW; Linux: CLOCK_MONOTONIC).
LOCK_CLOCK = getattr(time, "CLOCK_UPTIME_RAW", time.CLOCK_MONOTONIC)
# The clock Node's process.hrtime reads (libuv): mach_continuous_time on macOS, CLOCK_MONOTONIC on Linux.
NODE_CLOCK = time.CLOCK_MONOTONIC_RAW if sys.platform == "darwin" else time.CLOCK_MONOTONIC


class Seat:
    def __init__(self, config, target, session, *, clock=time.time, alive=alive, sleep=time.sleep, worker=None):
        self.folder = Path(config) / "seats"
        self.computer = target or ("This Mac" if sys.platform == "darwin" else "This computer")
        self.file = self.folder / (("vm-" + quote(target, safe="") if target else "mac") + ".json")
        self.session = session
        self.clock, self.alive, self.sleep = clock, alive, sleep
        self.elapsed = (lambda: time.clock_gettime(LOCK_CLOCK)) if clock is time.time else clock
        # For the webssh server only (its Node clock, libuv's mach_continuous_time, also runs while the Mac
        # sleeps): the same moment on CLOCK_MONOTONIC_RAW, which is that clock. The lock itself uses elapsed.
        # (On Linux libuv reads CLOCK_MONOTONIC, and the lock uses that one too.)
        self.continuous = (lambda: time.clock_gettime(NODE_CLOCK)) if clock is time.time else clock
        self.worker = worker

    def read(self):
        try:
            return json.loads(self.file.read_text())
        except FileNotFoundError:
            return {"holder": None, "since": 0, "last": 0, "waiting": []}

    def idle_seconds(self, state):
        # An old Python can rewrite lastAwake on a different clock, preserving unknown
        # fields. Tie the clock declaration to this particular action's wall timestamp.
        last = state.get("lastAwake")
        if state.get("uptimeForLast") == state["last"] and isinstance(last, (int, float)):
            age = self.elapsed() - last
            if last >= 0 and math.isfinite(age) and age >= 0:
                return age
        return 0

    def touch(self, state):
        last = self.clock()
        state.update(last=last, lastAwake=self.elapsed(), awakeForLast=last, uptimeForLast=last,
                     lastContinuous=self.continuous(), continuousForLast=last)

    def prune(self, state):
        if state["holder"] and (self.idle_seconds(state) >= 180 or not self.alive(state["holder"])):
            state["holder"] = None
        state["waiting"] = [w for w in state["waiting"] if self.alive(w["worker"]) and self.alive(w["session"])]
        return state

    def snapshot(self):
        # Atomic replacement lets a reader look without taking a turn or touching the record.
        return self.prune(self.read())

    @contextlib.contextmanager
    def update(self):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.folder.stat().st_mode & 0o077:
            self.folder.chmod(0o700)
        # Lock a stable inode: the JSON file itself is replaced on each change.
        fd = os.open(self.file.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.read()
            before = json.dumps(state)
            yield self.prune(state)
            if json.dumps(state) == before:
                return
            if not state["holder"] and not state["waiting"]:
                self.file.unlink(missing_ok=True)
                return
            fd, temp = tempfile.mkstemp(dir=self.folder)
            try:
                with os.fdopen(fd, "w") as out:
                    json.dump(state, out)
                os.replace(temp, self.file)
            finally:
                Path(temp).unlink(missing_ok=True)

    def attempt(self, queue):
        if self.worker is None:
            self.worker = process_info(os.getpid())[1]
        with self.update() as state:
            holder, waiting = state["holder"], state["waiting"]
            own = same(holder, self.session)
            if own or (not holder and (not waiting or same(waiting[0]["session"], self.session))):
                if not own:
                    state["since"] = self.clock()
                state["holder"] = self.session
                self.touch(state)
                state["waiting"] = [w for w in waiting if not same(w["session"], self.session)]
                return True
            ticket = {"session": self.session, "worker": self.worker}
            if queue and ticket not in waiting:
                waiting.append(ticket)
            if not queue and ticket in waiting:
                waiting.remove(ticket)
            self.blocker = holder or waiting[0]["session"]
            self.idle = max(0, int(self.idle_seconds(state)))
            self.queued_only = holder is None
            return False

    def take(self, seconds, cancelled=lambda: False):
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Give a non-negative wait in seconds.")
        end = self.elapsed() + seconds
        while not cancelled():
            if not self.alive(self.session):
                raise RuntimeError("The calling session has ended.")
            remaining = end - self.elapsed()
            if self.attempt(queue=remaining > 0):
                return
            if remaining <= 0:
                if self.queued_only:
                    reason = f"The session “{name(self.blocker)}” is next in line for {self.computer}"
                else:
                    reason = (f"{self.computer} is still being operated by the session “{name(self.blocker)}” "
                              f"(its last action was {self.idle} s ago)")
                raise Busy(reason + ", so nothing was done. It is your turn when it has finished: run "
                           "`screen.py wait` (waits up to 10 minutes; give the command a longer time limit), "
                           "then go on. Do not use another way to reach the same screen meanwhile.")
            self.sleep(min(1, remaining))
        raise RuntimeError("The waiting caller has ended.")

    def held(self):
        return same(self.snapshot()["holder"], self.session)

    def renew(self):
        with self.update() as state:
            if same(state["holder"], self.session):
                self.touch(state)

    @contextlib.contextmanager
    def action_guard(self, mode):
        fd = os.open(self.file.with_suffix(".active"), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as guard:
            fcntl.flock(guard, mode)
            yield

    @contextlib.contextmanager
    def working(self, seconds=90, *, interval=30, cancelled=lambda: False):
        # A second call from this session can say done while its first call is still
        # typing or asking the owner. Complete the in-flight action before handing off.
        end = self.elapsed() + seconds
        self.take(seconds, cancelled)
        while True:
            with self.action_guard(fcntl.LOCK_SH):
                if self.held():
                    with self.heartbeat(interval):
                        yield
                    return
            self.take(max(0, end - self.elapsed()), cancelled)

    @contextlib.contextmanager
    def heartbeat(self, interval):
        stop = threading.Event()
        errors = []
        def heartbeat():
            while not stop.wait(interval):
                try:
                    self.renew()
                except Exception:
                    # The action guard still holds the turn. Report the failure on
                    # the caller's thread when it finishes instead of a traceback.
                    errors.append("The computer lock could not be renewed.")
                    return
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
            self.renew()
            if errors:
                raise RuntimeError(errors[0])

    def done(self):
        if self.held():
            with self.action_guard(fcntl.LOCK_EX), self.update() as state:
                if same(state["holder"], self.session):
                    state["holder"] = None
                    return f"Finished with {self.computer}."
        return f"This session does not hold {self.computer}."

    def status(self):
        holder = self.snapshot()["holder"]
        return (f"{name(holder)} is operating {self.computer}." if holder else f"{self.computer} is free.")

    def look(self):
        holder = self.snapshot()["holder"]
        return f"{name(holder)} is operating {self.computer}. The picture may change." if holder and not same(holder, self.session) else ""


def configured(target=""):
    return Seat(os.environ.get("WEBSSH_CONFIG_DIR") or Path.home() / ".config/webssh", target, identity())


def main():
    action = sys.argv[1]
    if action == "snapshots":
        folder = Path(sys.argv[2])
        result = {}
        for file in (folder / "seats").glob("*.json"):
            target = "" if file.stem == "mac" else unquote(file.stem.removeprefix("vm-"))
            state = Seat(folder, target, None).snapshot()
            if state["holder"]:
                result[file.stem] = state
        print(json.dumps(result))
        return
    parent = os.getppid()
    seat = configured()
    if action == "look":
        print(seat.look())
    elif action == "done":
        print(seat.done())
    elif action in ("take", "work"):
        seconds = float(sys.argv[2])
        def cancelled():
            return os.getppid() != parent
        if action == "work":
            with seat.working(seconds, cancelled=cancelled):
                print("ready", flush=True)
                sys.stdin.buffer.read()
        else:
            seat.take(seconds, cancelled)
            print(seat.status())

if __name__ == "__main__":
    try:
        main()
    except Busy as err:
        print(err, file=sys.stderr)
        sys.exit(err.code)
    except (RuntimeError, ValueError, OSError) as err:
        sys.exit(str(err))
