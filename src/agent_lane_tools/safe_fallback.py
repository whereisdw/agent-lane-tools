"""safe-fallback: try several AI coding CLIs in order, but never re-run a task
on the next CLI once the previous attempt has already changed something.

A failed attempt is only handed to the next CLI when it provably had no side
effects (no file edits, no non-read-only shell commands, no unknown tools).
Otherwise the chain stops with exit code 6 so the same instruction is not
executed twice (double commits, double migrations, half-applied edits).

Usage:
  safe-fallback [options] PROMPT        (PROMPT "-" reads it from stdin)

Options:
  --chain A,B,C          order of CLIs to try (default: claude,codex,gemini)
  --cmd NAME=COMMAND     define or override a CLI; the prompt is appended as the
                         last argument. Built-in names: claude, codex, gemini.
  --parser NAME=KIND     output parser for a custom CLI: claude | codex | gemini | none
                         (default: the built-in parser for built-in names, else none)
  -C DIR                 working directory for every attempt (default: current)
  --timeout SECONDS      per-attempt time limit (default: 1800)
  --unknown assume|git   how to judge a CLI whose output cannot be parsed:
                         assume = treat as side effects (default, safest),
                         git    = side effects only if the git work tree changed
  --strict-shell         count every shell command as a side effect (do not try
                         to recognise read-only commands such as `ls` or `git status`)
  --log-dir DIR          keep each attempt's raw stdout/stderr there
  --report FILE          write a JSON summary of all attempts to FILE
  -h, --help             show this help

Exit codes:
  0  an attempt succeeded (its answer is printed on stdout)
  2  usage error
  3  every attempt failed and none of them had side effects
  6  an attempt failed AFTER side effects; the chain was stopped on purpose.
     Inspect the working tree, then continue by hand.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_ALL_FAILED = 3
EXIT_SIDE_EFFECTS = 6

BUILTIN = {
    "claude": ("claude -p --output-format stream-json --verbose", "claude"),
    "codex": ("codex exec --json", "codex"),
    "gemini": ("gemini --output-format stream-json -p", "gemini"),
}

# Tools that only read. Anything not listed here counts as a side effect.
CLAUDE_READONLY = {
    "Read",
    "Glob",
    "Grep",
    "LS",
    "WebFetch",
    "WebSearch",
    "TodoWrite",
    "TodoRead",
    "NotebookRead",
    "ToolSearch",
    "ListMcpResourcesTool",
    "ReadMcpResourceTool",
    "BashOutput",
    "TaskOutput",
    "ExitPlanMode",
    "EnterPlanMode",
    "AskUserQuestion",
}
CLAUDE_SHELL = {"Bash"}
GEMINI_READONLY = {
    "read_file",
    "read_many_files",
    "list_directory",
    "glob",
    "search_file_content",
    "grep",
    "grep_search",
    "google_web_search",
    "web_fetch",
    "write_todos",
}
GEMINI_SHELL = {"run_shell_command"}
CODEX_EFFECT_ITEMS = {"command_execution", "file_change", "mcp_tool_call", "collab_tool_call"}

# Read-only shell commands (first word of each pipeline segment).
READONLY_CMDS = {
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "grep",
    "rg",
    "egrep",
    "fgrep",
    "pwd",
    "echo",
    "printf",
    "true",
    "file",
    "stat",
    "du",
    "df",
    "which",
    "type",
    "tree",
    "sort",
    "uniq",
    "cut",
    "tr",
    "basename",
    "dirname",
    "realpath",
    "readlink",
    "date",
    "diff",
    "cmp",
    "nl",
    "jq",
    "column",
    "test",
    "[",
}
READONLY_GIT = {
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
    "ls-files",
    "blame",
    "branch",
    "describe",
    "shortlog",
    "grep",
    "cat-file",
    "ls-tree",
}
DANGEROUS_FLAGS = {"-i", "--in-place", "-delete", "-exec", "-execdir", "-ok", "-fprint"}
SHELL_WRAPPERS = {"bash", "sh", "zsh", "/bin/bash", "/bin/sh", "/bin/zsh", "/usr/bin/bash"}


def shell_is_readonly(command: str | list) -> bool:
    """Conservative check: True only if every part of the command is a known reader."""
    if isinstance(command, list):
        argv = [str(a) for a in command]
        if len(argv) >= 3 and argv[0] in SHELL_WRAPPERS and argv[1] in ("-c", "-lc", "-ic"):
            command = argv[2]
        else:
            command = shlex.join(argv)
    else:
        try:
            argv = shlex.split(command)
        except ValueError:
            return False
        if len(argv) == 3 and argv[0] in SHELL_WRAPPERS and argv[1] in ("-c", "-lc", "-ic"):
            command = argv[2]
    if not command.strip():
        return False
    # redirections, substitutions and background jobs may write or hide anything
    if re.search(r">|`|\$\(|<\(|(?<![&|])&(?![&])", command):
        return False
    for seg in re.split(r"\|\||&&|\||;|\n", command):
        seg = seg.strip()
        if not seg:
            continue
        try:
            words = shlex.split(seg)
        except ValueError:
            return False
        while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
            words = words[1:]  # leading VAR=value assignments
        if not words:
            return False
        head = os.path.basename(words[0])
        if any(w in DANGEROUS_FLAGS or w.startswith("--in-place") for w in words[1:]):
            return False
        if head == "git":
            sub = next((w for w in words[1:] if not w.startswith("-")), "")
            if sub not in READONLY_GIT:
                return False
            if sub == "branch" and any(w in ("-d", "-D", "-m", "-M", "--delete") for w in words):
                return False
            continue
        if head == "sed":
            if not any(w == "-n" for w in words[1:]):
                return False
            continue
        if head == "find":
            continue  # dangerous find flags were rejected above
        if head == "cd":
            continue
        if head not in READONLY_CMDS:
            return False
    return True


@dataclass
class Parsed:
    side_effects: int = -1  # -1 = could not tell
    denied: int = 0
    failed: bool | None = None  # failure signalled inside the stream
    answer: str | None = None
    details: list = field(default_factory=list)


def _json_lines(text: str):
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            yield json.loads(line)
        except ValueError:
            continue


def parse_claude(text: str, strict_shell: bool = False) -> Parsed:
    p = Parsed()
    uses: dict[str, tuple[str, dict]] = {}
    denied_ids: set[str] = set()
    seen = False
    for e in _json_lines(text):
        seen = True
        if e.get("type") == "assistant":
            for block in (e.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    uses[block.get("id") or str(len(uses))] = (block.get("name") or "?", block.get("input") or {})
        elif e.get("type") == "result":
            p.failed = bool(e.get("is_error")) or (e.get("subtype") not in (None, "success"))
            if isinstance(e.get("result"), str):
                p.answer = e["result"]
            for d in e.get("permission_denials") or []:
                if d.get("tool_use_id"):
                    denied_ids.add(d["tool_use_id"])
    if not seen:
        return p
    p.side_effects = 0
    for tid, (name, inp) in uses.items():
        if tid in denied_ids:
            p.denied += 1
            continue
        if name in CLAUDE_READONLY:
            continue
        if name in CLAUDE_SHELL and not strict_shell and shell_is_readonly(inp.get("command", "")):
            continue
        p.side_effects += 1
        p.details.append(name)
    return p


def parse_codex(text: str, strict_shell: bool = False) -> Parsed:
    p = Parsed()
    items: dict[str, dict] = {}
    seen = False
    for e in _json_lines(text):
        seen = True
        t = e.get("type", "")
        if t in ("item.started", "item.updated", "item.completed"):
            it = e.get("item") or {}
            items[it.get("id") or str(len(items))] = it
        elif t in ("turn.failed", "error"):
            p.failed = True
        elif t == "turn.completed" and p.failed is None:
            p.failed = False
    if not seen:
        return p
    p.side_effects = 0
    for it in items.values():
        kind = it.get("type")
        if kind == "agent_message":
            p.answer = it.get("text", p.answer)
            continue
        if kind not in CODEX_EFFECT_ITEMS:
            continue
        if kind == "command_execution":
            if it.get("status") == "declined":
                p.denied += 1
                continue
            if not strict_shell and shell_is_readonly(it.get("command", "")):
                continue
        p.side_effects += 1
        p.details.append(kind)
    return p


def parse_gemini(text: str, strict_shell: bool = False) -> Parsed:
    p = Parsed()
    uses: dict[str, tuple[str, dict]] = {}
    chunks: list[str] = []
    seen = False
    for e in _json_lines(text):
        seen = True
        t = e.get("type")
        if t == "tool_use":
            uses[e.get("tool_id") or str(len(uses))] = (e.get("tool_name") or "?", e.get("parameters") or {})
        elif t == "message" and e.get("role") == "assistant":
            chunks.append(e.get("content") or "")
        elif t == "result":
            p.failed = e.get("status") not in (None, "success")
        elif t == "error" and e.get("severity") == "error":
            p.failed = True
    if not seen:
        return p
    p.answer = "".join(chunks) if chunks else None
    p.side_effects = 0
    for name, params in uses.values():
        if name in GEMINI_READONLY:
            continue
        if name in GEMINI_SHELL and not strict_shell and shell_is_readonly(params.get("command", "")):
            continue
        p.side_effects += 1
        p.details.append(name)
    return p


PARSERS = {"claude": parse_claude, "codex": parse_codex, "gemini": parse_gemini}


def git_fingerprint(cwd: str) -> str | None:
    """Hash of the work tree state (tracked diff + untracked file list), None if not a repo."""
    if not shutil.which("git"):
        return None
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=20
        )
        if top.returncode != 0:
            return None
        h = hashlib.sha256()
        for args in (
            ["git", "status", "--porcelain=v1", "-uall"],
            ["git", "diff", "HEAD", "--binary"],
            ["git", "rev-parse", "HEAD"],
            ["git", "stash", "list"],
        ):
            r = subprocess.run(args, cwd=cwd, capture_output=True, timeout=60)
            h.update(r.stdout)
        st = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=cwd, capture_output=True, timeout=60
        )
        for rel in st.stdout.split(b"\0"):
            if rel:
                try:
                    s = os.stat(os.path.join(top.stdout.strip(), rel.decode(errors="replace")))
                    h.update(rel + f"{s.st_size}:{s.st_mtime_ns}".encode())
                except OSError:
                    pass
        return h.hexdigest()
    except (OSError, subprocess.SubprocessError):
        return None


@dataclass
class Attempt:
    name: str
    command: list
    exit_code: int | None = None
    seconds: float = 0.0
    ok: bool = False
    side_effects: int = -1
    denied: int = 0
    git_changed: bool | None = None
    note: str = ""


def run_one(argv: list, cwd: str, timeout: float, log_prefix: str | None):
    """Run argv in its own process group. Returns (exit_code or None, stdout, stderr, timed_out)."""
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError:
        return None, "", f"command not found: {argv[0]}", False
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            out, err = proc.communicate(timeout=10)
        except (subprocess.TimeoutExpired, ProcessLookupError):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, err = proc.communicate()
    if log_prefix:
        with open(log_prefix + ".stdout", "w", encoding="utf-8") as fh:
            fh.write(out or "")
        with open(log_prefix + ".stderr", "w", encoding="utf-8") as fh:
            fh.write(err or "")
    return proc.returncode, out or "", err or "", timed_out


def say(msg: str) -> None:
    print(f"safe-fallback: {msg}", file=sys.stderr, flush=True)


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="safe-fallback", add_help=False)
    ap.add_argument("-h", "--help", action="store_true")
    ap.add_argument("--chain", default="claude,codex,gemini")
    ap.add_argument("--cmd", action="append", default=[])
    ap.add_argument("--parser", action="append", default=[])
    ap.add_argument("-C", dest="cwd", default=os.getcwd())
    ap.add_argument("--timeout", type=float, default=1800)
    ap.add_argument("--unknown", choices=("assume", "git"), default="assume")
    ap.add_argument("--strict-shell", action="store_true")
    ap.add_argument("--log-dir")
    ap.add_argument("--report")
    ap.add_argument("prompt", nargs="?")
    return ap.parse_args(argv)


def build_chain(args):
    cmds = {k: v[0] for k, v in BUILTIN.items()}
    parsers = {k: v[1] for k, v in BUILTIN.items()}
    for spec in args.cmd:
        name, sep, cmd = spec.partition("=")
        if not sep or not name or not cmd.strip():
            raise ValueError(f"--cmd needs NAME=COMMAND, got {spec!r}")
        cmds[name] = cmd
        parsers.setdefault(name, "none")
    for spec in args.parser:
        name, sep, kind = spec.partition("=")
        if not sep or kind not in (*PARSERS, "none"):
            raise ValueError(f"--parser needs NAME=claude|codex|gemini|none, got {spec!r}")
        parsers[name] = kind
    chain = []
    for name in [n.strip() for n in args.chain.split(",") if n.strip()]:
        if name not in cmds:
            raise ValueError(f"unknown CLI {name!r} in --chain (define it with --cmd {name}=...)")
        chain.append((name, shlex.split(cmds[name]), parsers.get(name, "none")))
    if not chain:
        raise ValueError("--chain is empty")
    return chain


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    if args.help:
        print(__doc__)
        return EXIT_OK
    if args.prompt is None:
        say("missing PROMPT (use - to read it from stdin). See --help")
        return EXIT_USAGE
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    if not prompt.strip():
        say("empty prompt")
        return EXIT_USAGE
    try:
        chain = build_chain(args)
    except ValueError as exc:
        say(str(exc))
        return EXIT_USAGE
    cwd = os.path.abspath(args.cwd)
    if not os.path.isdir(cwd):
        say(f"-C {cwd}: not a directory")
        return EXIT_USAGE
    if args.log_dir:
        os.makedirs(args.log_dir, exist_ok=True)

    attempts: list[Attempt] = []
    code = EXIT_ALL_FAILED
    answer = None
    for i, (name, base, kind) in enumerate(chain, 1):
        argv_i = base + [prompt]
        att = Attempt(name=name, command=base)
        attempts.append(att)
        say(f"attempt {i}/{len(chain)}: {name}")
        before = git_fingerprint(cwd)
        t0 = time.time()
        log_prefix = os.path.join(args.log_dir, f"{i:02d}-{name}") if args.log_dir else None
        rc, out, err, timed_out = run_one(argv_i, cwd, args.timeout, log_prefix)
        att.seconds = round(time.time() - t0, 1)
        att.exit_code = rc
        if rc is None:  # binary missing: it cannot have done anything
            att.side_effects, att.note = 0, "not installed"
            say(f"{name}: not installed, skipping")
            continue
        parsed = PARSERS[kind](out, args.strict_shell) if kind in PARSERS else Parsed()
        after = git_fingerprint(cwd)
        att.git_changed = None if before is None or after is None else before != after
        att.denied = parsed.denied
        effects = parsed.side_effects
        if effects == -1 and args.unknown == "git" and att.git_changed is not None:
            effects = 1 if att.git_changed else 0
        if effects == 0 and att.git_changed:
            effects = 1  # the stream said nothing, but the work tree moved
            parsed.details.append("git work tree changed")
        att.side_effects = effects
        failed = timed_out or rc != 0 or bool(parsed.failed)
        if not failed:
            att.ok = True
            answer = parsed.answer if parsed.answer is not None else out
            code = EXIT_OK
            say(f"{name}: ok in {att.seconds}s (side effects: {effects if effects >= 0 else 'unknown'})")
            break
        why = "timed out" if timed_out else f"exit {rc}" if rc != 0 else "reported an error"
        tail = " ".join((err or "").strip().splitlines()[-2:])[:200]
        att.note = why
        say(f"{name}: failed ({why}){': ' + tail if tail else ''}")
        if effects != 0:
            what = f"{effects} side effect(s)" if effects > 0 else "unknown side effects"
            det = f" [{', '.join(parsed.details[:5])}]" if parsed.details else ""
            say(
                f"stopping: {name} failed after {what}{det}. Re-running the same prompt on "
                f"another CLI could repeat them. Inspect {cwd} and continue by hand."
            )
            code = EXIT_SIDE_EFFECTS
            break
        if i < len(chain):
            say(f"{name} made no changes; falling back to {chain[i][0]}")
    else:
        say("every CLI in the chain failed without side effects")

    if answer is not None:
        sys.stdout.write(answer if answer.endswith("\n") else answer + "\n")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump({"exit_code": code, "cwd": cwd, "attempts": [asdict(a) for a in attempts]}, fh, indent=2)
    return code


if __name__ == "__main__":
    sys.exit(main())
