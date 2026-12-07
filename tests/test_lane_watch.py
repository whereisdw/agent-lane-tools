import json
import os
import subprocess
import sys
import time
from pathlib import Path

from agent_lane_tools import lane_watch as lw

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "scripts" / "lane-watch"


def run(args, cwd, stdin=None, env=None, timeout=30):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run(
        [sys.executable, str(BIN), *args], cwd=cwd, input=stdin, capture_output=True, text=True, timeout=timeout, env=e
    )
    return r.returncode, r.stdout, r.stderr


# ------------------------------------------------------------------ wait


def test_wait_wakes_on_new_done_marker(tmp_path):
    d = tmp_path / "out"
    d.mkdir()
    proc = subprocess.Popen(
        [sys.executable, str(BIN), "wait", "--done-dir", str(d), "--interval", "0.2", "--timeout", "20s"],
        stdout=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.6)
    assert list(d.glob(".lane-watch.*.pid")), "watcher should leave a pid file"
    (d / "job1.md").write_text("result")
    (d / "job1.done").write_text("")
    out, _ = proc.communicate(timeout=10)
    assert proc.returncode == 0
    assert out.strip() == f"DONE {d / 'job1.done'} result {d / 'job1.md'}"
    assert not list(d.glob(".lane-watch.*.pid")), "pid file removed on exit"
    # already reported markers do not wake the next wait
    rc, out, _ = run(["wait", "--done-dir", str(d), "--timeout", "1s", "--interval", "0.2"], tmp_path)
    assert (rc, out.strip()) == (2, "TIMEOUT")


def test_wait_on_command_and_pid(tmp_path):
    rc, out, _ = run(
        ["wait", "--timeout", "10s", "--interval", "0.1", "--", sys.executable, "-c", "import sys; sys.exit(3)"],
        tmp_path,
    )
    assert (rc, out.strip()) == (0, "CMD_EXIT 3")
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
    rc, out, _ = run(["wait", "--pid", str(sleeper.pid), "--timeout", "10s", "--interval", "0.1"], tmp_path)
    sleeper.wait()
    assert (rc, out.strip()) == (0, f"PID_EXIT {sleeper.pid}")


def test_wait_stalls_after_n_unchanged_samples(tmp_path):
    (tmp_path / "work").mkdir()
    rc, out, _ = run(
        [
            "wait",
            "--pid",
            str(os.getpid()),
            "--stall",
            "2",
            "--progress",
            str(tmp_path / "work"),
            "--stall-every",
            "0.2s",
            "--interval",
            "0.1",
            "--timeout",
            "10s",
        ],
        tmp_path,
    )
    assert (rc, out.strip()) == (5, "STALLED 2")


def test_wait_usage(tmp_path):
    assert run(["wait"], tmp_path)[0] == 64
    assert run(["wait", "--pid", "1", "--stall", "2"], tmp_path)[0] == 64
    assert run(["wait", "--pid", "1", "--timeout", "soon"], tmp_path)[0] == 64


# ------------------------------------------------------------------ stall-check


def test_stall_check_counts_consecutive_no_progress(tmp_path):
    f = tmp_path / "progress.txt"
    f.write_text("1")
    env = {"LANE_WATCH_STATE_DIR": str(tmp_path / "state")}
    args = ["stall-check", "--key", "k", "--progress", str(f), "--max", "2"]
    assert run(args, tmp_path, env=env)[1].strip() == "PROGRESS"
    assert run(args, tmp_path, env=env)[1].strip() == "NO_PROGRESS 1/2"
    rc, out, _ = run(args, tmp_path, env=env)
    assert (rc, out.strip()) == (5, "STALLED 2")
    time.sleep(0.01)
    f.write_text("22")
    assert run(args, tmp_path, env=env)[1].strip() == "PROGRESS"


# ------------------------------------------------------------------ stop hook


def setup_lane(tmp_path):
    (tmp_path / ".lane-watch.json").write_text(
        json.dumps({"lanes": [{"name": "reviews", "dir": "out/reviews", "pending": "*.pending"}]})
    )
    d = tmp_path / "out" / "reviews"
    d.mkdir(parents=True)
    return d


def hook(tmp_path, payload=None, env=None):
    data = {"hook_event_name": "Stop", "cwd": str(tmp_path), "stop_hook_active": False, "background_tasks": []}
    data.update(payload or {})
    rc, out, _ = run(["stop-hook"], tmp_path, stdin=json.dumps(data), env=env)
    assert rc == 0
    return json.loads(out) if out.strip() else None


def test_hook_blocks_when_pending_and_unwatched(tmp_path):
    d = setup_lane(tmp_path)
    (d / "job1.pending").write_text("")
    out = hook(tmp_path)
    assert out["decision"] == "block"
    assert "reviews" in out["reason"] and "lane-watch wait --done-dir" in out["reason"]


def test_hook_passes_when_done_or_nothing_pending(tmp_path):
    d = setup_lane(tmp_path)
    assert hook(tmp_path) is None
    (d / "job1.pending").write_text("")
    (d / "job1.done").write_text("")
    assert hook(tmp_path) is None


def test_hook_passes_when_watcher_alive(tmp_path):
    d = setup_lane(tmp_path)
    (d / "job1.pending").write_text("")
    (d / f".lane-watch.{os.getpid()}.pid").write_text(str(os.getpid()))
    assert hook(tmp_path) is None


def test_hook_ignores_dead_watcher_pidfile(tmp_path):
    d = setup_lane(tmp_path)
    (d / "job1.pending").write_text("")
    (d / ".lane-watch.999999.pid").write_text("999999")
    assert hook(tmp_path)["decision"] == "block"


def test_hook_passes_with_background_task(tmp_path):
    d = setup_lane(tmp_path)
    (d / "job1.pending").write_text("")
    task = {"id": "1", "type": "shell", "status": "running", "command": f"lane-watch wait --done-dir {d}"}
    assert hook(tmp_path, {"background_tasks": [task]}) is None


def test_hook_never_loops_or_traps(tmp_path):
    d = setup_lane(tmp_path)
    (d / "job1.pending").write_text("")
    assert hook(tmp_path, {"stop_hook_active": True}) is None
    assert hook(tmp_path, {"agent_id": "sub"}) is None
    assert hook(tmp_path, env={"LANE_WATCH": "0"}) is None
    rc, out, _ = run(["stop-hook"], tmp_path, stdin="not json")
    assert (rc, out) == (0, "")
    (tmp_path / ".lane-watch.json").write_text("{broken")
    assert hook(tmp_path) is None


def test_hook_decision_unit(tmp_path):
    d = setup_lane(tmp_path)
    (d / "a.pending").write_text("")
    out = lw.hook_decision({"cwd": str(tmp_path / "out")}, env={})  # config found by walking up
    assert out and out["decision"] == "block"


def test_plugin_files_are_valid_json():
    for p in [".claude-plugin/plugin.json", ".claude-plugin/marketplace.json", "hooks/hooks.json"]:
        json.loads((ROOT / p).read_text())
    hooks = json.loads((ROOT / "hooks/hooks.json").read_text())
    assert "${CLAUDE_PLUGIN_ROOT}/scripts/lane-watch" in hooks["hooks"]["Stop"][0]["hooks"][0]["command"]
