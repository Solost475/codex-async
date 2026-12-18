# codex-async

[![CI](https://github.com/Solost475/codex-async/actions/workflows/ci.yml/badge.svg)](https://github.com/Solost475/codex-async/actions/workflows/ci.yml)
[Quick start](#quick-start) · [How it works](#how-it-works) · [Troubleshooting](#troubleshooting) · [中文指南](#中文指南)

`codex-async` runs commands and subagents in the background and wakes the **same Codex conversation** when the work finishes. The agent can end its turn while a build, test suite, or training job runs. The full log stays on disk. Codex receives the exit code, elapsed time, a short excerpt, and a path to the log.

Inspired by Google Antigravity’s asynchronous tasks. Works with Codex CLI and Desktop on Linux, macOS, Windows, and WSL2. Requires Python 3.10+ and uses only the standard library.

## Quick start

### 1. Install on the host where Codex runs

Use a signed-in Codex CLI with `codex app-server proxy` or `codex queue --resume`. If Desktop connects to WSL, run the installer inside that WSL distribution.

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python3 install.py
```

On Windows, run `python install.py` in PowerShell. Use `python install.py --wsl` to install on Windows and in the default WSL distribution together.

The installer creates the launcher in `~/.local/bin`, installs the [Codex skill](codex_async/skill_template/SKILL.md), and runs `codex-async doctor`. Add the launcher directory to `PATH` if the installer reports it missing.

<details>
<summary>Install with uv or pip instead</summary>

Choose one package manager.

```bash
uv tool install git+https://github.com/Solost475/codex-async.git
```

```bash
python3 -m pip install git+https://github.com/Solost475/codex-async.git
```

Then install the skill and check the local setup.

```bash
codex-async install-skill
codex-async doctor
```

</details>

### 2. Try it in a Codex chat

Open this repository in Codex and send the following prompt.

> Use $codex-async to run the unit tests in the background. End the turn once the job starts. When the result arrives, check the exit code, summarize any failures, and tell me how many tests ran.

To run the same test suite directly from a Codex shell, use the following command.

```bash
codex-async run --wait-ms 0 --name tests -- python3 -m unittest discover -s tests
```

Use `python` on Windows. Codex normally supplies `CODEX_THREAD_ID` to its shell. From an external terminal, pass `--thread THREAD_ID` before `--` to target an existing conversation. Check the launch output for `reactive wakeup armed`. With wakeups disabled, the process still runs and records its result locally.

### 3. Check the result in the original thread

The skill asks Codex to verify the output and continue the next authorized step. You can keep chatting while the job runs. For a progress check, ask Codex to show `codex-async steps` or pass a task or batch ID.

In a v0.2.0 test on WSL, a local regression suite and a GitHub CI watcher ran in parallel. The local suite finished after 27 seconds. The batch finished after 48.8 seconds and sent **one native tool result** to the original conversation. Codex then verified all six CI jobs and marked the plan complete. [View the CI run](https://github.com/Solost475/codex-async/actions/runs/50234527508)

```text
2/2 steps
- [x] GitHub CI
- [x] Long-path IPC regression tests
```

## Choose when Codex wakes up

| Goal | Command or option | What happens |
| --- | --- | --- |
| Let fast commands finish inline | `run --wait-ms 3000` | The default window is three seconds. A fast result returns directly. A longer job continues in the background. |
| Start a long job immediately | `run --wait-ms 0` | The caller gets a task ID and log path. |
| Check for a stalled job | `run --notify-timeout 1800` | One reminder fires if the job is still running 30 minutes after handoff. The job keeps running. |
| Run independent workers | `batch --wake-mode all` | One summary arrives after every worker finishes, including failed attempts. Use `each` for individual results or `none` for silent execution. |
| Delegate a review | `agent --role ... --prompt ...` | A separate `codex exec` process returns a report excerpt and the path to its final message. |
| Keep a server running | `run --daemon` | The server detaches immediately with completion notifications disabled. |
| Record a job silently | `run --no-wake` | Inspect the result locally by task ID. |

### Parallel tests, one wakeup

Run these two independent suites from the repository root in Bash. Each worker gets its own log. With the default `all` policy, the first worker can finish while the main conversation stays idle.

```bash
codex-async batch --name regression --wake-mode all --spec - <<'JSON'
[
  {"name":"Runtime", "cmd":["python3","-m","unittest","discover","-s","tests","-p","test_runtime.py"]},
  {"name":"CLI", "cmd":["python3","-m","unittest","discover","-s","tests","-p","test_codex_async.py"]}
]
JSON
```

### Training and review

Adapt the training command to your project. For a workflow with dependencies, ask Codex to verify the checkpoint before it starts evaluation. The plan can keep the same step open across failed attempts and retries.

```bash
codex-async run --wait-ms 0 --notify-timeout 3600 --name train -- python3 train.py
```

```bash
codex-async agent --role "Code reviewer" --sandbox read-only \
  --prompt "Review the current changes for race conditions and summarize the findings."
```

## Inspect and control jobs

Replace `TASK_ID` and `BATCH_ID` with the IDs printed at launch.

```bash
codex-async list --running
codex-async list --batches
codex-async steps BATCH_ID
codex-async status TASK_ID --no-consume
codex-async logs TASK_ID --tail 40 --no-consume
codex-async send-input TASK_ID --text "yes" --newline
codex-async kill TASK_ID
codex-async kill-batch BATCH_ID
```

**Use `--no-consume` to keep a pending wakeup.** By default, `status` and `logs` mark a finished result as read and suppress its pending notification. `steps` preserves notifications. Cancellation suppresses pending delivery before signaling the process tree.

## How it works

```mermaid
sequenceDiagram
    participant C as Codex conversation
    participant S as Local supervisor
    participant W as Worker
    C->>S: Submit work with thread ID
    S->>W: Start process and capture logs
    alt Finishes within the wait window
        W-->>S: Exit
        S-->>C: Return result inline
    else Continues in the background
        S-->>C: Return task ID and log path
        Note over C: End the turn or continue independent work
        W-->>S: Exit
        S->>S: Save result and pending event together
        S-->>C: Deliver result to the original thread
    end
    C->>C: Verify outcome and advance the plan
```

The [supervisor](codex_async/supervisor.py) waits for process exit through the operating system. Local IPC handles startup, stdin, cancellation, and the handoff from synchronous to background execution. The [SQLite store](codex_async/store.py) records results and pending events in a single transaction. A per-thread delivery lock lets the [dispatcher](codex_async/wakeup.py) combine nearby completions.

The [native client](codex_async/app_server.py) sends `turn/start.toolOutput` through `codex app-server proxy`. An idle thread can resume, and an active turn can receive the queued result. Set `CODEX_ASYNC_TRANSPORT` to `native` or `queue` to select a transport explicitly. The default `auto` falls back to `codex queue --resume` when the native service is unavailable or rejects a request. [Codex App Server reference](https://learn.chatgpt.com/docs/app-server)

### Conversation plans

The [skill](codex_async/skill_template/SKILL.md) records a plan for multi-stage work. It uses the host’s plan tool when available and otherwise shows a checklist in chat. Job completion and plan acceptance are separate events. For example, a training command can exit successfully while its checkpoint still needs verification.

| Plan state | Meaning |
| --- | --- |
| `in_progress` | The agent is working on the current revision. |
| `waiting_for_tasks` | One or more linked tasks are active. |
| `waiting_for_subagents` | All remaining workers are subagents. |
| `ready_for_review` | Results are ready for the agent to inspect. |
| `fully_idle` | The agent has marked every step done. |

<details>
<summary>Record a plan manually and inspect its history</summary>

Run these commands in the same Codex thread. Start a new plan before launching a job.

```bash
codex-async update-steps --new <<'JSON'
[
  {"title":"Run tests","status":"in_progress"},
  {"title":"Check results","status":"pending"}
]
JSON
codex-async run --wait-ms 0 --name tests -- python3 -m unittest discover -s tests
```

After checking the result, submit the full updated plan. Use the revision printed when you created the plan. For example, `r1` becomes `--after 1`.

```bash
codex-async update-steps --after 1 <<'JSON'
[
  {"title":"Run tests","status":"done"},
  {"title":"Check results","status":"in_progress"}
]
JSON
codex-async steps --history --json
```

`--after` rejects stale updates. Each task retains its original plan revision, so late results from a previous objective remain identifiable. Use `codex-async steps --history` to review attempts and delivery receipts.

</details>

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The launcher is missing | Run `codex-async doctor` after adding `~/.local/bin` to the shell’s `PATH`. On Windows the launcher is `%USERPROFILE%\.local\bin\codex-async.cmd`. |
| The job ran but the chat stayed idle | Run `codex-async doctor` inside the target Codex session. Check the thread ID, skill, and daemon on that host. For a standalone CLI setup, start the daemon with `codex app-server daemon start`. |
| A session or supervisor stopped unexpectedly | Run `codex-async steps --history`, then `codex-async recover` in the original thread. Recovery retries pending or failed deliveries and leaves the original command alone. |
| A receipt shows `queued_only` | The CLI queued the message and reported a resume warning. Reopen the target thread. |
| A receipt shows `uncertain` | The sender lost the acknowledgement. Check the thread before taking further action. Recovery skips automatic replay for these events. |

By default, task logs and SQLite history live under `$CODEX_HOME/codex-async`, usually `~/.codex/codex-async`. Use the same state directory when launching and inspecting a task.

## 中文指南

`codex-async` 让 Codex 在长任务运行时结束当前回合。后台进程负责等待，任务结束后把退出码、耗时、日志摘要和文件路径送回原对话。你可以继续聊天，也可以让 Codex 等结果回来再做下一步。

**安装**　需要 Python 3.10+ 和已登录的 Codex CLI。桌面端连接 WSL 时，在对应的 WSL 发行版里安装。

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python3 install.py
codex-async doctor
```

Windows 用户可在 PowerShell 里运行 `python install.py`。加上 `--wsl` 会同时安装到 Windows 和默认 WSL 发行版。

**在 Codex 里试一次**　打开这个仓库，把下面这句话发给 Codex。

> 用 $codex-async 在后台并行跑运行时测试和 CLI 测试。启动后结束当前回合，两组都完成时汇总唤醒一次。检查失败原因和测试数量，更新进度清单。

训练场景可以这样描述。

> 用 $codex-async 按已确认的配置后台训练。运行一小时还没结束时提醒我一次。训练完成后先检查 checkpoint，确认能加载再启动评测，最后汇总结果。

- **看进度**　`codex-async steps` 查看当前计划，`codex-async steps --history` 查看每次尝试和投递回执。
- **保留通知**　查看日志时用 `codex-async logs TASK_ID --tail 40 --no-consume`。直接查看已完成任务的 `status` 或 `logs` 会消费待发通知。
- **排查唤醒**　在原对话里运行 `codex-async doctor`，核对线程 ID 和服务状态。中断后用 `codex-async recover` 补发待投递或明确失败的事件。回执为 `uncertain` 时，先检查原对话是否已经收到结果。

## Run the tests

The test suite uses a fake Codex CLI and simulated App Server responses. Run it from the repository root.

```bash
python3 -m unittest discover -s tests -v
```

## Uninstall

For installations made with `install.py`, run `python3 install.py --uninstall` to keep logs and history. Add `--purge` to delete the local state as well.

## License

[MIT](LICENSE)
