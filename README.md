# codex-async

**Stop OpenAI Codex from burning tokens on `sleep` / `write_stdin` polling loops.**

`codex-async` brings **event-driven async suspension & reactive wakeup** (inspired by Google Antigravity) to **OpenAI Codex CLI & Codex Desktop** across **Linux, macOS, WSL2, and Windows** — written in **zero-dependency Python 3.10+ standard library** so every line is trivial to audit.

---

## The Problem: Polling Loops Waste Tokens & Pollute Context

When Codex launches a long-running build, test suite, ML/RL training job, or evaluation script, a detached process can outlive the current turn ([`openai/codex#32188`](https://github.com/openai/codex/issues/32188)). Without a completion signal, the model may repeatedly call `write_stdin` / `sleep` / `tail` to poll progress — burning inference quota on empty turns and flooding the conversation context.

| Without `codex-async` | With `codex-async` |
| :--- | :--- |
| Model stays active calling `sleep` / `write_stdin` every few seconds | Model submits job, **ends its turn immediately**, and consumes **0 idle tokens** |
| Polling output & status checks bloat the context window | Supervisor delivers **one compact wakeup** (exit code, duration, bounded tail, log path) |
| Background jobs risk dying with the shell or leaving orphan GPU workers | Detached OS process group (`setsid` / Win32 Job Object) survives turn exit & kills whole trees cleanly |
| Parallel experiments or subagents wake and interrupt haphazardly | Debounced coalescing + batch barrier (`--wake-mode all`) delivers **one aggregated summary** |

---

## Key Features

- **Sync-to-Async Window (`--wait-ms`)**: Fast commands return synchronously within the wait window (zero spurious wakeup). Slower commands automatically detach into a local supervisor and release the turn immediately.
- **Event-Driven Reactive Wakeup**: Captures exit code, elapsed duration, and an ANSI-stripped bounded log tail, then delivers the result to the originating thread using [App Server tool output](https://learn.chatgpt.com/docs/app-server). Older clients can use `codex queue --resume`.
- **Conversation plans**: `update-steps` records the agent’s decisions. `steps --history` shows which jobs, retries and deliveries belong to each revision.
- **Anti-Polling Codex Skill**: Ships a drop-in `$CODEX_HOME/skills/codex-async/SKILL.md` that instructs Codex to offload long/uncertain commands and suspend immediately instead of polling.
- **Complete Task Lifecycle**: `list`, `status`, `logs` (bounded `--tail`/`--head`/`--offset`), interactive `send-input` (owner-only Unix Socket / authenticated loopback IPC), `kill` (full process-tree cleanup), `--notify-timeout` still-running reminders, and `--daemon` mode for dev servers/watchers.
- **Background Subagents & Aggregated Batch Fan-Out**: Dispatch detached `codex exec` subagents (`agent`) or parallel multi-command / multi-subagent batches (`batch --wake-mode all`) that sleep silently until every sibling finishes and wake the parent once with an aggregated report.
- **Battle-Tested Edge-Case Guards**:
  - **Pending wakeups**: `kill` / `kill-batch` atomically suppresses wakeup in SQLite *before* signaling the process tree.
  - **Concurrent Coalescing**: Multiple tasks finishing at once for the same thread are debounced and merged via a portable SQLite lease.
  - **Anti-Duplicate Consumption**: Manually checking `status`/`logs` on a finished task suppresses redundant pending wakeups.
  - **Cross-Platform & WSL2 Safe**: Resolves native Linux/macOS/Windows `codex` binaries directly — avoiding WSL `/mnt/c` interop misrouting, missing `nvm`/`fnm` `PATH` in detached shells, and Windows `.cmd` multiline argument truncation.
  - **Dependencies**: Python standard library and SQLite WAL.

---

## How a conversation resumes

```mermaid
flowchart TD
    A[Agent records a plan revision] --> B[Run a command, subagent or batch]
    B --> C{Finished within wait window?}
    C -->|Yes| D[Return result to caller]
    C -->|No| E[Yield the chat turn]
    E --> F[Supervisor waits for process exit]
    F -->|One-shot reminder| G[Send a bounded progress event]
    F -->|Exit| H[Commit result and pending event together]
    H --> I[Apply batch barrier and combine simultaneous events]
    I --> J[Deliver tool output to the original thread]
    G --> J
    D --> K[Agent verifies the result]
    J --> K
    K -->|Retry or next step| A
    K -->|All outcomes verified| L[Mark plan done]
```

The CLI and supervisor exchange start and finish signals over local IPC. The supervisor drains logs, handles input and cancellation, and blocks in the operating system's process wait. An optional reminder uses a one-shot timer. The CLI can return a fast result while SQLite arbitrates which side owns delivery at the timeout boundary.

The dispatcher uses `codex app-server proxy` and `turn/start.toolOutput` to deliver an event as tool data. An idle thread resumes, and an active turn can receive the queued result. `CODEX_ASYNC_TRANSPORT` accepts `auto` (default), `native`, or `queue`. In auto mode, an unavailable server or a rejected RPC selects the CLI queue. A lost acknowledgement leaves the event `uncertain` to prevent accidental duplicate turns.

### Plan and recovery example

The bundled skill handles this flow in chat. To exercise the same interface manually, use a shell with the originating `CODEX_THREAD_ID` and the same state directory for every command.

```bash
codex-async update-steps --new <<'JSON'
[
  {"title":"Run tests","status":"in_progress"},
  {"title":"Check the results","status":"pending"}
]
JSON
codex-async run --wait-ms 0 --name tests -- python -m unittest discover -s tests
```

After receiving the event, the agent checks the result. A failed attempt can be retried under the same revision. After success the agent passes the returned revision number and a complete updated checklist. For example, if the plan was created at revision 1:

```bash
codex-async update-steps --after 1 <<'JSON'
[
  {"title":"Run tests","status":"done"},
  {"title":"Check the results","status":"in_progress"}
]
JSON
codex-async steps --history
```

- `steps` shows the current plan. `steps <task_id|batch_id>` shows execution progress. Both preserve pending wakeups. Add `--json` for structured data.
- The runtime distinguishes `in_progress`, `waiting_for_tasks`, `waiting_for_subagents`, `ready_for_review`, and `fully_idle`. A process exit provides evidence for review. Only an explicit plan update marks a step done.
- `--new` starts a separate objective. Jobs keep their original revision. A delayed event for an older objective is labelled, and `--after` rejects stale writes.
- After interruption, `codex-async recover` reconciles dead supervisors and retries pending or failed deliveries for the current thread. It never executes the original command. Check `steps --history --json` for receipts. A `queued_only` event reached the CLI queue with a resume warning. Open that thread to resume it. For `uncertain`, check the thread before deciding how to proceed.
- The skill mirrors plans through the host's plan tool when exposed and otherwise uses an in-chat checklist. The background process runs independently between events. Intermediate reminders require `--notify-timeout`.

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
- **短任务同步直返、长任务自动转后台挂起**：提交后主对话立即结束 turn（等待期间零推理、零轮询）；后台监督进程独立存活，任务退出或触发一次性提醒时，优先通过 App Server 的 `turn/start.toolOutput` 把精简结果送回原线程。原生接口不可用时回退到 `codex queue --resume`。
- **对话内继续执行**：`update-steps` 保存整份计划，同一步可以包含多次尝试。主对话恢复后验收结果、更新清单并执行下一步。用 `steps --history` 查看计划、执行和投递记录，意外中断后可用 `recover` 补投待送达的事件。
- **完整生命周期与边界保护**：支持 `list` / `status` / `logs`（有界截断）/ `send-input` / `kill`（整棵进程树清理 + 抑制幽灵唤醒）/ `--daemon` / 并发 debounce 合并 / 手动消费去重 / 后台 `codex exec` 子 Agent 与多任务批次单次汇总唤醒。
- **一键安装**：克隆仓库后运行 `python3 install.py`（Windows + WSL 双端可用 `python install.py --wsl`），配套反轮询 Skill 自动写入 `$CODEX_HOME/skills/codex-async/SKILL.md`。

---

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT
