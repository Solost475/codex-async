---
name: codex-async
description: Run long-running commands, experiments, daemons, or background subagents asynchronously via `codex-async` with event-driven reactive wakeup, eliminating polling and idle token waste. Use whenever a command may take more than ~60 seconds, has uncertain duration (builds, tests, ML/RL training, evaluations, downloads), needs to stay alive as a dev server/watcher, or benefits from parallel subagent/experiment fan-out with automatic aggregated wakeup.
metadata:
  short-description: Async task/subagent supervisor with reactive wakeup (no polling)
---

# `codex-async`: Event-Driven Async Execution & Reactive Wakeup

Use `codex-async` instead of synchronous blocking shells or polling loops whenever a task may run longer than ~60 seconds, has uncertain duration, runs as a background server, or fans out into parallel background jobs/subagents.

## Hard Rules (Anti-Polling Contract)

1. **Submit long or uncertain work through `codex-async`**:
   - Builds, test suites, training/eval runs, heavy scripts, package installs, large downloads -> `codex-async run`.
   - Dev servers, watchers, tunnels -> `codex-async run --daemon`.
   - Independent background investigations/implementations -> `codex-async agent` or `codex-async batch`.
2. **Immediately suspend after async handoff**:
   - The moment `codex-async` prints `[ASYNC_TASK_STARTED]`, `[ASYNC_SUBAGENT_STARTED]`, or `[ASYNC_BATCH_STARTED]` (and you have no other independent work to submit right now), **end your turn immediately** with a brief status line (task/batch ID and log path).
   - **NEVER** call `sleep`, `write_stdin` polling loops, `tail -f`, or repeated `codex-async status` checks to wait for completion. The local supervisor automatically wakes this exact thread via `codex queue --resume` when the task finishes or reaches `--notify-timeout`.
3. **Protect context on wakeup**:
   - When woken by `[codex-async wakeup]` or `[codex-async reminder]`, act on the provided exit code, duration, and bounded excerpt first.
   - Only read additional lines via `codex-async logs <task_id> --tail 80` (or the report file path) when you actually need deeper diagnostics. Never dump whole multi-megabyte logs into context.

## Command Quick Reference

### 1. Run a command (sync-to-async window + reactive wakeup)
```bash
# Fast commands finish inside --wait-ms and return immediately; slower ones detach automatically.
codex-async run --wait-ms 5000 --notify-timeout 1800 --name "pytest-suite" --shell "pytest -q"

# Immediate backgrounding for known long ML/RL experiments:
codex-async run --wait-ms 0 --notify-timeout 3600 --name "rl-train" --cwd /path/to/repo --shell "python train.py"

# Long-running dev server / watcher (no completion wakeup):
codex-async run --daemon --name "dev-server" --shell "npm run dev"
```

### 2. Dispatch background subagents or parallel batches (aggregated wakeup)
```bash
# Single background subagent:
codex-async agent --role "Test Auditor" --sandbox read-only --prompt "Audit tests/ for flaky cases and summarize findings."

# Parallel multi-seed / multi-command batch (wakes ONCE when all finish):
codex-async batch --name "ablation-seeds" --notify-timeout 3600 \
  --cmd "python train.py --seed 1" \
  --cmd "python train.py --seed 2"

# Heterogeneous / multi-subagent batch from JSON stdin (wakes ONCE with all reports):
codex-async batch --name "parallel-review" --spec - <<'EOF'
[
  {"type": "agent", "role": "Security Reviewer", "sandbox": "read-only", "prompt": "Review auth/ for vulnerabilities."},
  {"type": "agent", "role": "Perf Reviewer", "sandbox": "read-only", "prompt": "Check hot paths in engine/."}
]
EOF
```

### 3. Manage running or finished tasks
```bash
codex-async list                     # Active and recent tasks
codex-async list --running           # Only currently running tasks
codex-async list --batches           # Batch summary
codex-async status <task_id>         # Metadata + bounded log tail
codex-async logs <task_id> --tail 80 # Bounded log inspection (--head, --offset, --max-chars)
codex-async send-input <task_id> --text "y" --newline  # Interactive stdin
codex-async kill <task_id>           # Kill entire process tree (suppresses ghost wakeup)
codex-async kill-batch <batch_id>    # Cancel batch (suppresses batch wakeup)
codex-async doctor                   # Verify native codex binary, daemon, and wakeup health
```

## Operational Notes
- If `wakeup_armed: false` appears (e.g. `CODEX_THREAD_ID` is unavailable in the current environment), inform the user instead of silently entering a polling loop.
- On `kill` or `kill-batch`, ghost wakeups are suppressed automatically before terminating the process tree (including child workers like Ray/vLLM/pytest subprocesses).
- If a `[codex-async reminder]` arrives because `--notify-timeout` elapsed, inspect `codex-async logs <task_id> --tail 60` to decide whether to keep waiting (end turn again), send stdin, or kill and retry.
