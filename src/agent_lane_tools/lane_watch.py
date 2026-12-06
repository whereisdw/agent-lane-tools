"""lane-watch: wait for hand-off work without spending model tokens, and stop
Claude Code from ending its turn while handed-off work is unwatched.

Usage:
  lane-watch wait [--done-dir DIR]... [--pid PID]... [--timeout 90m] [--interval 5]
                  [--stall N --progress PATH|--progress-cmd CMD [--stall-every 5m]]
                  [-- COMMAND ...]
      Sleeps (no model calls) until the first of:
        a new DIR/*.done marker appears      -> prints "DONE <marker> [result <file>]"
        a watched PID exits                  -> prints "PID_EXIT <pid>"
        COMMAND (run as a child) exits       -> prints "CMD_EXIT <code>"
        N progress samples in a row unchanged -> prints "STALLED <n>"     (exit 5)
        the timeout passes                   -> prints "TIMEOUT"          (exit 2)
      Exit 0 on DONE / PID_EXIT / CMD_EXIT. Markers already reported are listed in
      DIR/.seen, so the next `wait` only wakes for new ones. While waiting it leaves
      DIR/.lane-watch.<pid>.pid so the Stop hook knows the lane is being watched.
      Run it as a background job: when it exits, your agent harness wakes the session.

  lane-watch stall-check --key KEY (--progress PATH | --progress-cmd CMD) --max N
      For cron / loops. Records a progress fingerprint per KEY. Prints "PROGRESS",
      "NO_PROGRESS <k>/<N>" (exit 0) or "STALLED <N>" (exit 5) after N calls in a row
      without change.

  lane-watch stop-hook
      Claude Code Stop hook (reads hook JSON on stdin). Blocks the stop once when a
      lane listed in .lane-watch.json has pending markers but nobody is waiting on it.

  lane-watch status
      Lists configured lanes, pending markers and live watchers.

Config (.lane-watch.json, searched from the working directory upwards, or $LANE_WATCH_CONFIG):
  {"lanes": [{"name": "reviews", "dir": "out/reviews", "pending": "*.pending"}]}
  A pending marker X.pending (any glob) is resolved once X.done exists in the same dir.
  Set LANE_WATCH=0 to disable the hook.
"""

from __future__ import annotations

import argparse
import atexit
import fnmatch
import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time

EXIT_OK = 0
EXIT_TIMEOUT = 2
EXIT_STALLED = 5
EXIT_USAGE = 64
CONFIG_NAME = ".lane-watch.json"
HOOK_BUDGET_SEC = 2


def parse_duration(s: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", str(s).strip())
    if not m:
        raise ValueError(f"bad duration {s!r} (use e.g. 30s, 5m, 2h)")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


# ---------------------------------------------------------------- markers


def read_seen(d: str) -> set:
    try:
        with open(os.path.join(d, ".seen"), encoding="utf-8") as fh:
            return {line.strip() for line in fh if line.strip()}
    except FileNotFoundError:
        return set()


def check_done(d: str):
    """Return report lines for *.done markers in d not yet listed in d/.seen, and record them."""
    seen = read_seen(d)
    new = sorted(f for f in glob.glob(os.path.join(glob.escape(d), "*.done")) if os.path.basename(f) not in seen)
    if not new:
        return None
    with open(os.path.join(d, ".seen"), "a", encoding="utf-8") as fh:
        for f in new:
            fh.write(os.path.basename(f) + "\n")
    lines = []
    for f in new:
        stem = f[:-5]
        results = [r for r in sorted(glob.glob(glob.escape(stem) + ".*")) if not r.endswith((".done", ".pending"))]
        lines.append(f"DONE {f}" + (f" result {results[0]}" if results else ""))
    return "\n".join(lines)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie child of ours counts as exited
        wpid, _ = os.waitpid(pid, os.WNOHANG)
        return wpid == 0
    except ChildProcessError:
        pass
    try:  # someone else's zombie (exited, not yet reaped) also counts as exited
        r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return not r.stdout.strip().startswith("Z")
    except (OSError, subprocess.SubprocessError):
        return True


def progress_fingerprint(path: str | None = None, cmd: str | None = None, cap: int = 20000) -> str:
    h = hashlib.sha256()
    if cmd:
        r = subprocess.run(cmd, shell=True, capture_output=True, timeout=120)
        h.update(r.stdout)
        h.update(str(r.returncode).encode())
        return h.hexdigest()
    if path is None:
        raise ValueError("need a progress path or command")
    if os.path.isfile(path):
        st = os.stat(path)
        h.update(f"{st.st_size}:{st.st_mtime_ns}".encode())
        return h.hexdigest()
    n = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(x for x in dirs if x != ".git")
        for name in sorted(files):
            if name == ".seen" or name.startswith(".lane-watch."):
                continue
            p = os.path.join(root, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            h.update(f"{os.path.relpath(p, path)}:{st.st_size}:{st.st_mtime_ns}\n".encode())
            n += 1
            if n >= cap:
                return h.hexdigest()
    return h.hexdigest()


# ---------------------------------------------------------------- wait


def cmd_wait(args) -> int:
    if not (args.done_dir or args.pid or args.command):
        print("lane-watch wait: give --done-dir, --pid or -- COMMAND", file=sys.stderr)
        return EXIT_USAGE
    if args.stall and not (args.progress or args.progress_cmd):
        print("lane-watch wait: --stall needs --progress or --progress-cmd", file=sys.stderr)
        return EXIT_USAGE
    try:
        timeout = parse_duration(args.timeout)
        stall_every = parse_duration(args.stall_every)
        interval = max(0.2, float(args.interval))
    except ValueError as exc:
        print(f"lane-watch wait: {exc}", file=sys.stderr)
        return EXIT_USAGE

    dirs = [os.path.abspath(os.path.expanduser(d)) for d in args.done_dir]
    pidfiles = []
    for d in dirs:
        os.makedirs(d, exist_ok=True)
        pf = os.path.join(d, f".lane-watch.{os.getpid()}.pid")
        with open(pf, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        pidfiles.append(pf)

    def cleanup(*_):
        for pf in pidfiles:
            try:
                os.remove(pf)
            except OSError:
                pass

    atexit.register(cleanup)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, lambda *_: (cleanup(), os._exit(130)))

    child = None
    if args.command:
        child = subprocess.Popen(args.command)

    start = time.time()
    last_fp, same, next_sample = None, 0, start
    while True:
        for d in dirs:
            out = check_done(d)
            if out:
                print(out, flush=True)
                return EXIT_OK
        for pid in args.pid:
            if not pid_alive(pid):
                print(f"PID_EXIT {pid}", flush=True)
                return EXIT_OK
        if child is not None and child.poll() is not None:
            print(f"CMD_EXIT {child.returncode}", flush=True)
            return EXIT_OK
        now = time.time()
        if args.stall and now >= next_sample:
            fp = progress_fingerprint(args.progress, args.progress_cmd)
            same = same + 1 if fp == last_fp else 0
            last_fp, next_sample = fp, now + stall_every
            if same >= args.stall:
                print(f"STALLED {same}", flush=True)
                return EXIT_STALLED
        if now - start >= timeout:
            print("TIMEOUT", flush=True)
            return EXIT_TIMEOUT
        time.sleep(min(interval, max(0.05, timeout - (now - start))))


# ---------------------------------------------------------------- stall-check


def state_dir() -> str:
    base = os.environ.get("LANE_WATCH_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "lane-watch"
    )
    os.makedirs(base, exist_ok=True)
    return base


def cmd_stall_check(args) -> int:
    if not (args.progress or args.progress_cmd) or args.max < 1:
        print("lane-watch stall-check: need --progress/--progress-cmd and --max >= 1", file=sys.stderr)
        return EXIT_USAGE
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", args.key)
    path = os.path.join(state_dir(), f"stall-{key}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        st = {}
    fp = progress_fingerprint(args.progress, args.progress_cmd)
    count = st.get("count", 0) + 1 if st.get("fp") == fp else 0
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"fp": fp, "count": count, "at": int(time.time())}, fh)
    if count >= args.max:
        print(f"STALLED {count}")
        return EXIT_STALLED
    print("PROGRESS" if count == 0 else f"NO_PROGRESS {count}/{args.max}")
    return EXIT_OK


# ---------------------------------------------------------------- config / hook


def find_config(cwd: str):
    env = os.environ.get("LANE_WATCH_CONFIG")
    if env:
        return env if os.path.isfile(env) else None
    d = os.path.abspath(cwd)
    while True:
        p = os.path.join(d, CONFIG_NAME)
        if os.path.isfile(p):
            return p
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def load_lanes(cwd: str):
    path = find_config(cwd)
    if not path:
        return []
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    base = os.path.dirname(os.path.abspath(path))
    lanes = []
    for i, lane in enumerate(cfg.get("lanes") or []):
        d = os.path.expanduser(lane.get("dir") or "")
        if not d:
            continue
        lanes.append(
            {
                "name": lane.get("name") or f"lane{i + 1}",
                "dir": d if os.path.isabs(d) else os.path.normpath(os.path.join(base, d)),
                "pending": lane.get("pending") or "*.pending",
            }
        )
    return lanes


def pending_markers(lane) -> list:
    d = lane["dir"]
    try:
        names = os.listdir(d)
    except OSError:
        return []
    done = {n[:-5] for n in names if n.endswith(".done")}
    out = []
    for n in sorted(names):
        if n.endswith(".done") or n.startswith("."):
            continue
        if fnmatch.fnmatch(n, lane["pending"]) and os.path.splitext(n)[0] not in done:
            out.append(n)
    return out


def live_watchers(lane) -> list:
    pids = []
    for pf in glob.glob(os.path.join(glob.escape(lane["dir"]), ".lane-watch.*.pid")):
        m = re.search(r"\.lane-watch\.(\d+)\.pid$", pf)
        if m and pid_alive(int(m.group(1))):
            pids.append(int(m.group(1)))
    return pids


def watched_by_background_task(lane, tasks) -> bool:
    for t in tasks or []:
        if str(t.get("status", "running")).lower() not in ("running", "pending", "in_progress", ""):
            continue
        cmd = str(t.get("command") or "")
        if "lane-watch" in cmd and "wait" in cmd and (lane["dir"] in cmd or os.path.basename(lane["dir"]) in cmd):
            return True
    return False


def hook_decision(data: dict, env=None):
    """Return the JSON object to print, or None to let the stop proceed."""
    env = os.environ if env is None else env
    if env.get("LANE_WATCH") == "0":
        return None
    if data.get("stop_hook_active") or data.get("agent_id"):
        return None  # already continuing because of a stop hook, or a subagent
    lanes = load_lanes(data.get("cwd") or os.getcwd())
    unwatched = []
    for lane in lanes:
        pend = pending_markers(lane)
        if not pend:
            continue
        if live_watchers(lane) or watched_by_background_task(lane, data.get("background_tasks")):
            continue
        unwatched.append((lane, pend))
    if not unwatched:
        return None
    parts, cmds = [], []
    for lane, pend in unwatched:
        shown = ", ".join(pend[:3]) + (f" +{len(pend) - 3}" if len(pend) > 3 else "")
        parts.append(f"{lane['name']} ({len(pend)} pending: {shown})")
        cmds.append(f"--done-dir {lane['dir']}")
    reason = (
        "[lane-watch] Handed-off work is still pending and nothing is waiting for it: "
        + "; ".join(parts)
        + f". Start `lane-watch wait {' '.join(cmds)} --timeout 90m` as a background job "
        "before ending the turn, or remove the stale .pending markers."
    )
    return {"decision": "block", "reason": reason}


def cmd_stop_hook(_args) -> int:
    def bail(*_):
        os._exit(0)

    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, bail)
        signal.alarm(HOOK_BUDGET_SEC)
    try:
        data = json.load(sys.stdin)
        out = hook_decision(data if isinstance(data, dict) else {})
        if out:
            print(json.dumps(out))
    except Exception:  # a broken hook must never trap the user
        pass
    sys.stdout.flush()
    return EXIT_OK


def cmd_status(_args) -> int:
    lanes = load_lanes(os.getcwd())
    if not lanes:
        print(f"no {CONFIG_NAME} found from {os.getcwd()} upwards")
        return EXIT_OK
    for lane in lanes:
        pend = pending_markers(lane)
        w = live_watchers(lane)
        print(f"{lane['name']}\t{lane['dir']}\tpending={len(pend)}\twatchers={len(w)}")
    return EXIT_OK


def build_parser():
    ap = argparse.ArgumentParser(prog="lane-watch", add_help=False)
    ap.add_argument("-h", "--help", action="store_true")
    sub = ap.add_subparsers(dest="sub")
    w = sub.add_parser("wait", add_help=False)
    w.add_argument("--done-dir", action="append", default=[])
    w.add_argument("--pid", action="append", type=int, default=[])
    w.add_argument("--timeout", default="90m")
    w.add_argument("--interval", default="5")
    w.add_argument("--stall", type=int, default=0)
    w.add_argument("--progress")
    w.add_argument("--progress-cmd")
    w.add_argument("--stall-every", default="5m")
    s = sub.add_parser("stall-check", add_help=False)
    s.add_argument("--key", required=True)
    s.add_argument("--progress")
    s.add_argument("--progress-cmd")
    s.add_argument("--max", type=int, default=3)
    sub.add_parser("stop-hook", add_help=False)
    sub.add_parser("status", add_help=False)
    return ap


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1 :]
    try:
        args = build_parser().parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    if args.help or not args.sub:
        print(__doc__)
        return EXIT_OK if args.help else EXIT_USAGE
    if args.sub == "wait":
        args.command = command
        return cmd_wait(args)
    if command:
        print("lane-watch: `-- COMMAND` only works with wait", file=sys.stderr)
        return EXIT_USAGE
    return {"stall-check": cmd_stall_check, "stop-hook": cmd_stop_hook, "status": cmd_status}[args.sub](args)


if __name__ == "__main__":
    sys.exit(main())
