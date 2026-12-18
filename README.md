# codex-async

**Stop OpenAI Codex from burning tokens on `sleep` / `write_stdin` polling loops.**

`codex-async` brings **event-driven async suspension & reactive wakeup** (inspired by Google Antigravity) to **OpenAI Codex CLI & Codex Desktop** across **Linux, macOS, WSL2, and Windows** — written in **zero-dependency Python 3.10+ standard library** so every line is trivial to audit.

---

## The Problem: Polling Loops Waste Tokens & Pollute Context

When Codex launches a long-running build, test suite, ML/RL training job, or evaluation script, native background execution does not yet wake an idle session automatically upon process exit ([`openai/codex#32188`](https://github.com/openai/codex/issues/32188)). As a result, the model repeatedly calls `write_stdin` / `sleep` / `tail` to poll progress — burning inference quota on empty turns and flooding the conversation context.

| Without `codex-async` | With `codex-async` |
| :--- | :--- |
| Model stays active calling `sleep` / `write_stdin` every few seconds | Model submits job, **ends its turn immediately**, and consumes **0 idle tokens** |
| Polling output & status checks bloat the context window | Supervisor delivers **one compact wakeup** (exit code, duration, bounded tail, log path) |
| Background jobs risk dying with the shell or leaving orphan GPU workers | Detached OS process group (`setsid` / Win32 Job Object) survives turn exit & kills whole trees cleanly |
| Parallel experiments or subagents wake and interrupt haphazardly | Debounced coalescing + batch barrier (`--wake-mode all`) delivers **one aggregated summary** |

---

## Key Features

- **Sync-to-Async Window (`--wait-ms`)**: Fast commands return synchronously within the wait window (zero spurious wakeup). Slower commands automatically detach into a local supervisor and release the turn immediately.
- **Event-Driven Reactive Wakeup**: Captures exit code, elapsed duration, and an ANSI-stripped bounded log tail, then wakes the exact originating thread via official `codex queue --resume --thread "$CODEX_THREAD_ID" --message "..."`.
- **Anti-Polling Codex Skill**: Ships a drop-in `$CODEX_HOME/skills/codex-async/SKILL.md` that instructs Codex to offload long/uncertain commands and suspend immediately instead of polling.
- **Complete Task Lifecycle**: `list`, `status`, `logs` (bounded `--tail`/`--head`/`--offset`), interactive `send-input` (owner-only Unix Socket / authenticated loopback IPC), `kill` (full process-tree cleanup), `--notify-timeout` still-running reminders, and `--daemon` mode for dev servers/watchers.
- **Background Subagents & Aggregated Batch Fan-Out**: Dispatch detached `codex exec` subagents (`agent`) or parallel multi-command / multi-subagent batches (`batch --wake-mode all`) that sleep silently until every sibling finishes and wake the parent once with an aggregated report.
- **Battle-Tested Edge-Case Guards**:
  - **Zero Ghost Wakeups**: `kill` / `kill-batch` atomically suppresses wakeup in SQLite *before* signaling the process tree.
  - **Concurrent Coalescing**: Multiple tasks finishing at once for the same thread are debounced and merged via a portable SQLite lease.
  - **Anti-Duplicate Consumption**: Manually checking `status`/`logs` on a finished task suppresses redundant pending wakeups.
  - **Cross-Platform & WSL2 Safe**: Resolves native Linux/macOS/Windows `codex` binaries directly — avoiding WSL `/mnt/c` interop misrouting, missing `nvm`/`fnm` `PATH` in detached shells, and Windows `.cmd` multiline argument truncation.
  - **100% Auditable**: Zero third-party packages (`dependencies = []`), pure Python stdlib + SQLite WAL.

---

## Architecture

```text
Codex Session (inherits $CODEX_THREAD_ID)
  │  codex-async run / agent / batch
  ▼
CLI ──(finishes inside --wait-ms)──► returns sync result (wakeup suppressed)
  │
  └──(exceeds --wait-ms)──► prints [ASYNC_TASK_STARTED] ──► Codex ends turn (0 idle tokens)
                                    │
                          Detached OS Supervisor
                     (setsid+pgid / Win32 Job Object)
                          ├── streams logs -> output.log
                          ├── ControlServer (send-input / eof / kill)
                          ├── SQLite WAL state + batch barrier + debounce lease
                          └── on exit / timeout ─► codex queue --resume
                                                          │
                                                          ▼
                                             Original Codex Thread Wakes Up
```

---

## Requirements

- **Python 3.10+** (no pip dependencies required)
- **OpenAI Codex CLI `0.166.0+`** (with `codex queue --resume`)
- For standalone Codex CLI sessions (outside Codex Desktop / remote WSL app-server), start the local daemon once so `--resume` can reload idle/unloaded threads:
  ```bash
  codex app-server daemon start
  ```

---

## Installation

### Option 1: Zero-pip Cross-Platform Installer (Recommended)

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async

# Linux / macOS / WSL / Windows
python3 install.py

# On Windows, install to BOTH Windows and WSL2 in one command:
python install.py --wsl
```

This installs the package to `$CODEX_HOME/codex-async/app`, creates the `codex-async` launcher in `~/.local/bin`, installs the Skill into `$CODEX_HOME/skills/codex-async/SKILL.md`, and runs `codex-async doctor`.

### Option 2: `pip` / `pipx` / `uv tool`

```bash
pip install git+https://github.com/Solost475/codex-async.git
# or: uv tool install git+https://github.com/Solost475/codex-async.git

codex-async install-skill
codex-async doctor
```

### Uninstall

```bash
python3 install.py --uninstall          # keeps task logs/history
python3 install.py --uninstall --purge  # removes everything including history
```

---

## Quick Start

```bash
# 1. Verify native codex binary, app-server daemon, PATH, and skill
codex-async doctor

# 2. Run a build/test/training command (returns sync if <3s, detaches & wakes thread if longer)
codex-async run --wait-ms 3000 --notify-timeout 1800 --name "pytest" --shell "pytest -q"

# 3. Launch a long ML/RL experiment immediately in background
codex-async run --wait-ms 0 --notify-timeout 3600 --name "train" --shell "python train.py"

# 4. Run a dev server / file watcher without completion wakeups
codex-async run --daemon --name "dev-server" --shell "npm run dev"

# 5. Dispatch a background `codex exec` subagent (wakes parent with bounded summary)
codex-async agent --role "Code Reviewer" --sandbox read-only \
  --prompt "Review src/ for race conditions and summarize key findings."

# 6. Parallel fan-out (multi-seed experiments or multi-subagents -> ONE aggregated wakeup)
codex-async batch --name "seed-sweep" --notify-timeout 3600 \
  --cmd "python train.py --seed 1" \
  --cmd "python train.py --seed 2"

# 7. Inspect, send stdin, or kill entire process tree cleanly (zero ghost wakeups)
codex-async list
codex-async status <task_id>
codex-async logs <task_id> --tail 80
codex-async send-input <task_id> --text "y" --newline
codex-async kill <task_id>
codex-async kill-batch <batch_id>
```

---

## 中文简介

**彻底解决 OpenAI Codex 执行长耗时任务时反复轮询（`sleep` / `write_stdin`）浪费 token、污染上下文的问题。**

- **零依赖纯 Python 标准库**（无需安装第三方黑盒守护进程，代码精简可逐行审计），原生支持 **Linux / macOS / WSL2 / Windows**。
- **短任务同步直返、长任务自动转后台挂起**：提交后主对话立即结束 turn（等待期间零推理、零轮询）；后台监督进程独立存活，任务退出或超时后通过官方 `codex queue --resume --thread "$CODEX_THREAD_ID"` 自动把精简摘要投递回原线程并拉起下一轮。
- **完整生命周期与边界保护**：支持 `list` / `status` / `logs`（有界截断）/ `send-input` / `kill`（整棵进程树清理 + 抑制幽灵唤醒）/ `--daemon` / 并发 debounce 合并 / 手动消费去重 / 后台 `codex exec` 子 Agent 与多任务批次单次汇总唤醒。
- **一键安装**：克隆仓库后运行 `python3 install.py`（Windows + WSL 双端可用 `python install.py --wsl`），配套反轮询 Skill 自动写入 `$CODEX_HOME/skills/codex-async/SKILL.md`。

---

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT
