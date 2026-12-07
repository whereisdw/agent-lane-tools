import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_lane_tools import safe_fallback as sf

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "scripts" / "safe-fallback"


def jl(*events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


def claude_stream(tools, ok=True, answer="done", denied=()):
    events = [{"type": "system", "subtype": "init"}]
    for i, (name, inp) in enumerate(tools):
        events.append(
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}]},
            }
        )
    events.append(
        {
            "type": "result",
            "subtype": "success" if ok else "error_during_execution",
            "is_error": not ok,
            "result": answer,
            "permission_denials": [{"tool_use_id": d} for d in denied],
        }
    )
    return jl(*events)


# ------------------------------------------------------------------ parsers


def test_claude_readonly_tools_are_not_side_effects():
    p = sf.parse_claude(claude_stream([("Read", {}), ("Grep", {}), ("Bash", {"command": "git status"})]))
    assert p.side_effects == 0 and p.failed is False and p.answer == "done"


def test_claude_edit_and_write_shell_count():
    p = sf.parse_claude(claude_stream([("Edit", {}), ("Bash", {"command": "rm -rf build"})], ok=False))
    assert p.side_effects == 2 and p.failed is True


def test_claude_denied_tool_is_not_a_side_effect():
    p = sf.parse_claude(claude_stream([("Write", {})], denied=["t0"]))
    assert p.side_effects == 0 and p.denied == 1


def test_claude_strict_shell_counts_readonly_bash():
    p = sf.parse_claude(claude_stream([("Bash", {"command": "ls"})]), strict_shell=True)
    assert p.side_effects == 1


def test_unparsable_output_is_unknown():
    assert sf.parse_claude("Error: overloaded\n").side_effects == -1


def test_codex_events():
    text = jl(
        {"type": "thread.started"},
        {
            "type": "item.completed",
            "item": {"id": "1", "type": "command_execution", "command": "bash -lc 'rg foo src'", "status": "completed"},
        },
        {
            "type": "item.completed",
            "item": {"id": "2", "type": "command_execution", "command": "bash -lc 'npm install'", "status": "declined"},
        },
        {"type": "item.completed", "item": {"id": "3", "type": "agent_message", "text": "hi"}},
        {"type": "turn.completed"},
    )
    p = sf.parse_codex(text)
    assert (p.side_effects, p.denied, p.failed, p.answer) == (0, 1, False, "hi")
    text2 = jl(
        {
            "type": "item.completed",
            "item": {
                "id": "1",
                "type": "file_change",
                "status": "completed",
                "changes": [{"path": "a", "kind": "update"}],
            },
        },
        {"type": "turn.failed", "error": {"message": "x"}},
    )
    p2 = sf.parse_codex(text2)
    assert p2.side_effects == 1 and p2.failed is True


def test_gemini_events():
    text = jl(
        {"type": "init"},
        {"type": "tool_use", "tool_name": "read_file", "tool_id": "a", "parameters": {}},
        {"type": "tool_use", "tool_name": "replace", "tool_id": "b", "parameters": {}},
        {"type": "message", "role": "assistant", "content": "ok", "delta": True},
        {"type": "result", "status": "error"},
    )
    p = sf.parse_gemini(text)
    assert p.side_effects == 1 and p.failed is True and p.answer == "ok"


@pytest.mark.parametrize(
    "cmd,ro",
    [
        ("ls -la", True),
        ("git status && git diff --stat", True),
        ("rg foo | head -5", True),
        ("sed -n 1,20p a.txt", True),
        ("bash -lc 'cat a | wc -l'", True),
        (["bash", "-lc", "grep -n x f"], True),
        ("echo hi > f", False),
        ("sed -i s/a/b/ f", False),
        ("find . -delete", False),
        ("git commit -m x", False),
        ("git branch -D old", False),
        ("cat $(echo f)", False),
        ("npm test", False),
        ("sleep 5 &", False),
        ("", False),
    ],
)
def test_shell_classifier(cmd, ro):
    assert sf.shell_is_readonly(cmd) is ro


# ------------------------------------------------------------------ end to end

FAKE = """
import json, os, sys, pathlib
mode = sys.argv[1]
if mode == "fail-clean":
    print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True}))
    sys.exit(1)
if mode == "fail-dirty":
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "x", "name": "Edit", "input": {}}]}}))
    sys.exit(1)
if mode == "ok":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": "answer from " + sys.argv[2]}))
    sys.exit(0)
if mode == "raw-fail":
    print("boom", file=sys.stderr); sys.exit(1)
if mode == "touch-fail":
    pathlib.Path("touched.txt").write_text("x"); sys.exit(1)
"""


@pytest.fixture
def fake(tmp_path):
    f = tmp_path / "fake_cli.py"
    f.write_text(FAKE)
    return f"{sys.executable} {f}"


def run(args, cwd):
    r = subprocess.run([sys.executable, str(BIN), *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


def test_falls_back_when_first_failed_cleanly(fake, tmp_path):
    rc, out, err = run(
        [
            "--cmd",
            f"a={fake} fail-clean",
            "--parser",
            "a=claude",
            "--cmd",
            f"b={fake} ok",
            "--parser",
            "b=claude",
            "--chain",
            "a,b",
            "hello",
        ],
        tmp_path,
    )
    assert rc == 0, err
    assert out.strip() == "answer from hello"
    assert "falling back to b" in err


def test_stops_with_exit_6_after_side_effects(fake, tmp_path):
    report = tmp_path / "r.json"
    rc, out, err = run(
        [
            "--cmd",
            f"a={fake} fail-dirty",
            "--parser",
            "a=claude",
            "--cmd",
            f"b={fake} ok",
            "--parser",
            "b=claude",
            "--chain",
            "a,b",
            "--report",
            str(report),
            "hello",
        ],
        tmp_path,
    )
    assert rc == 6
    assert "stopping" in err and out == ""
    data = json.loads(report.read_text())
    assert [a["name"] for a in data["attempts"]] == ["a"]


def test_unknown_output_is_assumed_dirty(fake, tmp_path):
    rc, _, _ = run(["--cmd", f"a={fake} raw-fail", "--cmd", f"b={fake} ok", "--chain", "a,b", "x"], tmp_path)
    assert rc == 6


def test_unknown_output_with_git_policy(fake, tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    rc, out, _ = run(
        [
            "--unknown",
            "git",
            "--cmd",
            f"a={fake} raw-fail",
            "--cmd",
            f"b={fake} ok",
            "--parser",
            "b=claude",
            "--chain",
            "a,b",
            "x",
        ],
        tmp_path,
    )
    assert rc == 0 and "answer from x" in out


def test_git_change_overrides_clean_stream(fake, tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    rc, _, err = run(
        [
            "--unknown",
            "git",
            "--cmd",
            f"a={fake} touch-fail",
            "--cmd",
            f"b={fake} ok",
            "--parser",
            "b=claude",
            "--chain",
            "a,b",
            "x",
        ],
        tmp_path,
    )
    assert rc == 6, err


def test_all_fail_cleanly_and_missing_binary(fake, tmp_path):
    rc, _, err = run(
        [
            "--cmd",
            "ghost=definitely-not-installed-cli-xyz",
            "--cmd",
            f"a={fake} fail-clean",
            "--parser",
            "a=claude",
            "--chain",
            "ghost,a",
            "x",
        ],
        tmp_path,
    )
    assert rc == 3
    assert "not installed" in err


def test_usage_errors(tmp_path):
    assert run([], tmp_path)[0] == 2
    assert run(["--chain", "nope", "x"], tmp_path)[0] == 2
    assert run(["--help"], tmp_path)[0] == 0
