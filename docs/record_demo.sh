#!/usr/bin/env bash
set -euo pipefail

# Record a short (<30s, <=2MB) real terminal demo of safe-fallback + lane-watch
# using an isolated temporary HOME and temporary working directory (no user paths/tokens).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT_GIF="$SCRIPT_DIR/demo.gif"

for cmd in asciinema agg python3; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "missing required tool: $cmd" >&2
    exit 1
  fi
done

TMP_ROOT="$(mktemp -d /tmp/alt-demo.XXXXXX)"
cleanup() {
  rm -rf "$TMP_ROOT"
}
trap cleanup EXIT

DEMO_HOME="$TMP_ROOT/home"
WORK_DIR="$TMP_ROOT/project"
MOCK_BIN="$TMP_ROOT/mocks"
TOOL_BIN="$TMP_ROOT/tools"
CAST_FILE="$TMP_ROOT/demo.cast"

mkdir -p "$DEMO_HOME" "$WORK_DIR/out/reviews" "$MOCK_BIN" "$TOOL_BIN"
ln -s "$REPO_ROOT/scripts/safe-fallback" "$TOOL_BIN/safe-fallback"
ln -s "$REPO_ROOT/scripts/lane-watch" "$TOOL_BIN/lane-watch"

cat > "$MOCK_BIN/claude" <<'EOF'
#!/usr/bin/env python3
import json, os, sys, time

time.sleep(0.25)
mode = os.environ.get("ALT_DEMO_CLAUDE_MODE", "readonly")
print(json.dumps({"type": "system", "subtype": "init"}))
if mode == "mutate":
    print(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "login.py"}}]}
    }))
else:
    print(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "auth.py"}}]}
    }))
print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": ""}))
sys.exit(1)
EOF

cat > "$MOCK_BIN/codex" <<'EOF'
#!/usr/bin/env python3
import json, time

time.sleep(0.25)
for ev in (
    {"type": "thread.started"},
    {"type": "item.completed", "item": {"id": "1", "type": "command_execution", "command": "rg -n token auth.py", "status": "completed"}},
    {"type": "item.completed", "item": {"id": "2", "type": "agent_message", "text": "LGTM: verified auth.py with 0 side effects."}},
    {"type": "turn.completed"},
):
    print(json.dumps(ev))
EOF

chmod +x "$MOCK_BIN/claude" "$MOCK_BIN/codex"

cat > "$WORK_DIR/auth.py" <<'EOF'
def verify(token: str) -> bool:
    return bool(token)
EOF

cat > "$TMP_ROOT/run_session.py" <<'PY'
import os, subprocess, sys, time

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
GREEN = "\033[32m"
RED = "\033[31m"

def type_cmd(cmd: str):
    sys.stdout.write(f"{BOLD}{CYAN}$ {RESET}")
    sys.stdout.flush()
    for ch in cmd:
        sys.stdout.write(ch)
        sys.stdout.flush()
        time.sleep(0.015)
    sys.stdout.write("\n")
    sys.stdout.flush()
    time.sleep(0.15)

def comment(text: str):
    sys.stdout.write(f"{DIM}{text}{RESET}\n")
    sys.stdout.flush()
    time.sleep(0.25)

def run_live(cmd: list[str], extra_env: dict[str, str] | None = None) -> int:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
    rc = proc.wait()
    color = GREEN if rc == 0 else RED
    sys.stdout.write(f"{color}-> exit {rc}{RESET}\n\n")
    sys.stdout.flush()
    return rc

comment("# 1) Failed read-only attempt falls back cleanly (0 side effects)")
type_cmd('safe-fallback --chain claude,codex "Review auth.py"')
run_live(["safe-fallback", "--chain", "claude,codex", "Review auth.py"], {"ALT_DEMO_CLAUDE_MODE": "readonly"})
time.sleep(1.3)

comment("# 2) Failed write attempt stops chain immediately (prevents double edits)")
type_cmd('safe-fallback --chain claude,codex "Refactor login.py"')
run_live(["safe-fallback", "--chain", "claude,codex", "Refactor login.py"], {"ALT_DEMO_CLAUDE_MODE": "mutate"})
time.sleep(1.5)

comment("# 3) Token-free wait wakes when worker drops a .done marker")
type_cmd("(sleep 1.2 && printf 'PASS\\n' > out/reviews/job1.md && : > out/reviews/job1.done) &")
subprocess.Popen(
    ["sh", "-c", "sleep 1.2 && printf 'PASS\\n' > out/reviews/job1.md && : > out/reviews/job1.done"],
    cwd=os.getcwd(),
)
type_cmd("lane-watch wait --done-dir out/reviews --interval 0.2 --timeout 10s")
run_live(["lane-watch", "wait", "--done-dir", "out/reviews", "--interval", "0.2", "--timeout", "10s"])
time.sleep(1.8)
PY

env -i \
  HOME="$DEMO_HOME" \
  USER="demo" \
  LOGNAME="demo" \
  TERM="xterm-256color" \
  PATH="$TOOL_BIN:$MOCK_BIN:/opt/homebrew/bin:/usr/bin:/bin" \
  PYTHONUNBUFFERED="1" \
  asciinema rec \
    --headless \
    --overwrite \
    --window-size 100x27 \
    --idle-time-limit 1.8 \
    --capture-env TERM \
    --command "sh -c 'cd \"$WORK_DIR\" && python3 \"$TMP_ROOT/run_session.py\"'" \
    "$CAST_FILE"

python3 - "$CAST_FILE" "$TMP_ROOT" <<'PY'
import os, sys
p, tmp_root = sys.argv[1], sys.argv[2]
data = open(p, encoding="utf-8").read()
data = data.replace(os.path.realpath(tmp_root), "/tmp/demo").replace(tmp_root, "/tmp/demo")
open(p, "w", encoding="utf-8").write(data)
PY

agg \
  --theme github-dark \
  --font-size 15 \
  --line-height 1.35 \
  --cols 100 \
  --rows 27 \
  --fps-cap 20 \
  --idle-time-limit 1.8 \
  --last-frame-duration 2.2 \
  "$CAST_FILE" \
  "$OUT_GIF"

ls -lh "$OUT_GIF"
