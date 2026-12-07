# agent-lane-tools

Two tools for running AI coding agents unattended:

- **safe-fallback**: halts a CLI fallback chain (exit 6) if a failed attempt already caused side effects.
- **lane-watch**: waits for background jobs without tokens and stops Claude Code from exiting with unwatched pending work.

Tested end to end on macOS with Claude Code CLI. Codex and Gemini CLIs are parser-tested with fixed inputs only; Linux is not tested; Windows is not supported.

## Install

Installing the Claude Code plugin adds only the `lane-watch` `Stop` hook; `safe-fallback` and the `lane-watch` CLI are installed separately via the CLI command below.

### 1. Claude Code Plugin (`lane-watch` Stop hook only)

```sh
claude plugin marketplace add whereisdw/agent-lane-tools && claude plugin install agent-lane-tools@agent-lane-tools
```

Add `.lane-watch.json` in your project root (or set `LANE_WATCH_CONFIG`) so the hook knows which lane directories to check:

```json
{
  "lanes": [{ "name": "reviews", "dir": "out/reviews", "pending": "*.pending" }]
}
```

Without `.lane-watch.json` in the project (or a parent directory), the `Stop` hook exits 0 with no output and lets the turn end.

### 2. CLI (`safe-fallback` and `lane-watch`)

```sh
uv tool install git+https://github.com/whereisdw/agent-lane-tools.git
```

Or inside a Python virtual environment: `pip install git+https://github.com/whereisdw/agent-lane-tools.git`. Without a package manager, clone the repo and add `scripts/` to `PATH`.

```sh
safe-fallback --help
lane-watch --help
```

![safe-fallback and lane-watch demo](docs/demo.gif)

_Mock demo: recorded with stub `claude`/`codex` commands in [docs/record_demo.sh](docs/record_demo.sh), not live CLI runs._

## What It Does and What It Does Not Do

- **Runs locally only**: reads local job state files and invokes only the AI CLI command you configure as a subprocess.
- **No network calls**: no telemetry or analytics, and `network.hosts` is empty in `.claude-plugin/plugin.json`.
- **No credential access**: reads only `LANE_WATCH_*` and `XDG_STATE_HOME` from the environment.
- **Verified scope**: tested end to end on macOS with Claude Code CLI; Codex and Gemini CLIs are parser-tested with fixed inputs only; Linux is not tested; Windows is not supported.
- **MIT licensed**: Python 3.10+ standard library only (`safe-fallback`, `lane-watch`).

### Running the tests

```sh
uv run pytest        # or: python3 -m pytest with PYTHONPATH=src
uv run ruff check .
```

## safe-fallback

```sh
safe-fallback "Fix the failing test in tests/test_api.py"
safe-fallback --chain codex,claude -C ~/code/myapp --timeout 900 "Add a CHANGELOG entry"
echo "long prompt" | safe-fallback -
```

Each CLI in `--chain` (default `claude,codex,gemini`) is run in turn with the prompt as its last argument:

| name   | command (override with `--cmd NAME=...`)           | how side effects are counted                                  |
|--------|----------------------------------------------------|---------------------------------------------------------------|
| claude | `claude -p --output-format stream-json --verbose`  | `tool_use` blocks except read-only tools; permission denials excluded |
| codex  | `codex exec --json`                                 | `command_execution`, `file_change`, `mcp_tool_call` items; declined commands excluded |
| gemini | `gemini --output-format stream-json -p`             | `tool_use` events except read-only tools                      |

Shell commands (`Bash`, `command_execution`, `run_shell_command`) that are clearly read-only (`ls`, `rg`, `git status`, `sed -n`, ... with no redirection or substitution) are not counted. Use `--strict-shell` to count every shell command.

On top of that, if the working directory is a git repository, a change in the work tree (diff, untracked files, HEAD, stash) during the attempt always counts as a side effect.

Outcomes:

| exit | meaning |
|------|---------|
| 0 | an attempt succeeded; its final answer is on stdout |
| 3 | every attempt failed and none had side effects (or the CLIs are not installed) |
| 6 | an attempt failed after side effects; the chain stopped on purpose. Check the working tree and continue by hand |
| 2 | usage error |

Your own CLI or wrapper:

```sh
safe-fallback --cmd fast="claude -p --model haiku --output-format stream-json --verbose" \
              --cmd local="my-agent run" --parser local=none --unknown git \
              --chain fast,local "Summarise TODO.md"
```

A CLI with `--parser none` cannot be inspected. By default (`--unknown assume`) a failure from it is treated as having side effects; `--unknown git` trusts the git work tree instead.

Permissions are not touched: pass the flags you want (for example `--permission-mode acceptEdits` for claude, `--sandbox workspace-write` for codex, `--approval-mode auto_edit` for gemini) through `--cmd`.

`--log-dir DIR` keeps every attempt's raw output and `--report FILE` writes a JSON summary of all attempts.

## lane-watch

### Wait without tokens

Start it as a background job from your agent (for Claude Code: a Bash command with `run_in_background`). It sleeps until something happens, prints one line and exits, which wakes the session.

```sh
lane-watch wait --done-dir out/reviews --timeout 90m      # DONE out/reviews/job1.done result out/reviews/job1.md
lane-watch wait --pid 12345                               # PID_EXIT 12345
lane-watch wait --timeout 2h -- make e2e                  # CMD_EXIT 0
lane-watch wait --done-dir out --stall 3 --progress out --stall-every 10m   # STALLED 3 (exit 5)
```

Exit codes: 0 done, 2 timeout, 5 stalled, 64 usage error. Markers already reported are remembered in `<dir>/.seen`.

### Stop hook: do not end the turn with unwatched work

Using `.lane-watch.json` in the project (searched upwards from the session's working directory, or set `LANE_WATCH_CONFIG`; see [Install](#install) and [examples/lane-watch.json](examples/lane-watch.json)):

Convention: when you hand work off, create `out/reviews/job1.pending`; whoever does the work writes `out/reviews/job1.done` (and optionally `job1.md`). When Claude tries to stop while a `.pending` marker has no matching `.done` and no `lane-watch wait` is watching that directory, the hook returns `{"decision": "block", "reason": "..."}` telling Claude to start the waiter first.

The hook (installed by the plugin, or add `python3 /path/to/scripts/lane-watch stop-hook` as a `Stop` command hook yourself):

- never blocks twice in a row (`stop_hook_active`), never blocks subagents;
- treats a running `lane-watch wait` as a watcher (pid file in the lane dir, or a running background task);
- lets the stop through on any error, bad config or after 2 seconds;
- is disabled with `LANE_WATCH=0`.

### What the plugin's Stop hook does on your machine

The only component the plugin installs is one `Stop` command hook: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/lane-watch" stop-hook` (source: `src/agent_lane_tools/lane_watch.py`, functions `hook_decision` and `cmd_stop_hook`). When Claude is about to end a turn it:

- reads the hook input JSON from stdin (`cwd`, `stop_hook_active`, `agent_id`, `background_tasks`);
- looks for `.lane-watch.json` from `cwd` upwards (or `LANE_WATCH_CONFIG`) and, if none exists, exits without output;
- lists file names in the lane directories that config names, and checks whether the pid in any `.lane-watch.<pid>.pid` file is still alive (`os.kill(pid, 0)`, which sends no signal, and `ps -o stat= -p <pid>`);
- prints at most one `{"decision": "block", "reason": ...}` line.

It writes no files, makes no network connections, reads no file contents other than the config, sends no telemetry, and stops itself after 2 seconds. Nothing it does leaves your machine. `safe-fallback` and the other `lane-watch` subcommands run only when you call them yourself.

### Stop after N checks without progress

For cron jobs or loops that keep feeding an agent:

```sh
lane-watch stall-check --key nightly --progress-cmd "git rev-parse HEAD" --max 3 || notify "agent is stuck"
```

Prints `PROGRESS`, `NO_PROGRESS k/N`, or `STALLED N` (exit 5).

## Limits

- Side-effect counting relies on each CLI's documented JSON stream. If a CLI changes its format, attempts become "unknown" and are treated as dirty (safe, but no fallback).
- Side effects outside the working tree (network calls, other directories, databases) are only seen through tool calls, not through git.
- The read-only shell classifier is deliberately conservative; it may call a harmless command a side effect, never the other way round on the patterns it knows. Use `--strict-shell` if you want no guessing at all.
- safe-fallback does not retry or resume; after exit 6 a human or the calling agent decides what to do.
- The Stop hook uses `SIGALRM` and `os.kill`; Windows is not supported.
- `lane-watch wait` polls (default every 5 s); it is not an inotify/FSEvents watcher.

## Tested environments

- macOS (Apple silicon), Python 3.13, Claude Code CLI: unit tests plus real `claude -p` runs (read-only task: 0 side effects; file-writing task: side effect detected and fallback blocked), and the Stop hook blocking once via `--plugin-dir`.
- Codex CLI and Gemini CLI: parsed from their documented JSON output formats with fixed test inputs only. Not yet run end to end.
- Linux: not tested yet. Windows: not supported.

## License

MIT, see [LICENSE](LICENSE).

---

Related: [Lidnight](https://lidnight.app/en/?from=github), a Mac menu bar app that keeps Claude Code and Codex running with the lid closed, picks sessions back up after a limit resets, and lets you approve prompts from your phone.
