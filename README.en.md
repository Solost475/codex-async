# codex-async

[简体中文](README.md) · **English** · [Quick start](#quick-start) · [How it works](#how-it-works) · [Troubleshooting](#troubleshooting)

**Run training, builds, and tests in the background. When a job finishes, Codex wakes up in the same conversation and continues with the next step.**

Step away or keep chatting. Codex can end its turn while it waits, saving the tokens and context that polling would use. Full logs stay local. Codex receives the exit code, elapsed time, a short excerpt, and the log path.

> Use $codex-async to train the model in the background. When it finishes, check that the checkpoint loads, then run evaluation and report the results here.

**In a WSL run**, a local regression suite finished in 27 seconds while a GitHub CI watcher ran alongside it. The batch took 48.8 seconds and woke the original conversation **once**. Codex then verified all six CI jobs. [View the CI run](https://github.com/Solost475/codex-async/actions/runs/50234527508)

[![CI](https://github.com/Solost475/codex-async/actions/workflows/ci.yml/badge.svg)](https://github.com/Solost475/codex-async/actions/workflows/ci.yml)

## Quick start

Inspired by Google Antigravity’s asynchronous tasks, the project works with Codex CLI and Desktop on Linux, macOS, Windows, and WSL2. It needs only the Python 3.10+ standard library and a signed-in Codex CLI. Automatic wakeups require support for `codex app-server proxy` or `codex queue --resume`.

### 1. Install where Codex runs commands

If Desktop connects to WSL, run these commands inside that WSL distribution.

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python3 install.py
```

In Windows PowerShell, replace the last line with `python install.py`. Use `python install.py --wsl` to install on Windows and in the default WSL distribution together.

The installer creates the launcher in `~/.local/bin`, installs the [Codex skill](codex_async/skill_template/SKILL.md), and runs `codex-async doctor`. Add the launcher directory to `PATH` if the installer reports it missing.

<details>
<summary>Install with uv or pip</summary>

Choose one package manager.

```bash
uv tool install git+https://github.com/Solost475/codex-async.git
```

```bash
python3 -m pip install git+https://github.com/Solost475/codex-async.git
```

Then install the skill and check the setup.

```bash
codex-async install-skill
codex-async doctor
```

</details>

### 2. Try it in a chat

Open this repository in Codex and send this prompt to try the full workflow.

> Use $codex-async to run this repository’s unit tests in the background. End the turn after launch. When the result arrives, tell me how many tests ran and which ones failed.

You can also ask Codex to run this command directly. Use `python` in place of `python3` on Windows.

```bash
codex-async run --wait-ms 0 --name tests -- python3 -m unittest discover -s tests
```

### 3. Confirm the conversation resumes

Look for `reactive wakeup armed` in the launch output. On completion, Codex checks the result in the original conversation and continues the next step you requested. A batch can return a single checklist.

```text
2/2 steps
- [x] GitHub CI
- [x] Long-path IPC regression tests
```

Codex normally supplies `CODEX_THREAD_ID` to its shell. From an external terminal, add `--thread THREAD_ID` before `--` to target an existing conversation. With no target thread, the job still runs and records its result locally.

## Choose when Codex wakes up

| Goal | Command or option | What happens |
| --- | --- | --- |
| Return fast results inline | `run --wait-ms 3000` | The default window is three seconds. Longer jobs continue in the background. |
| Start a long job immediately | `run --wait-ms 0` | The caller gets a task ID and log path. |
| Get one progress reminder | `run --notify-timeout 1800` | If the job is still running 30 minutes after handoff, Codex gets one reminder. The job keeps running. |
| Run independent jobs | `batch --wake-mode all` | By default, one summary covers all successes and failures. Choose `each` for individual results or `none` for silent execution. |
| Delegate a code review | `agent --role ... --prompt ...` | A separate `codex exec` process returns a report excerpt and the full report path. |
| Keep a dev server running | `run --daemon` | The server detaches immediately with completion notifications disabled. |
| Record a job silently | `run --no-wake` | Inspect the result locally by task ID. |

### Run two suites in parallel with one wakeup

Run this in Bash from the repository root. Each suite gets its own log. The batch sends one summary once both finish.

```bash
codex-async batch --name regression --wake-mode all --spec - <<'JSON'
[
  {"name":"Runtime", "cmd":["python3","-m","unittest","discover","-s","tests","-p","test_runtime.py"]},
  {"name":"CLI", "cmd":["python3","-m","unittest","discover","-s","tests","-p","test_codex_async.py"]}
]
JSON
```

### Background training and code review

Replace `python3 train.py` with your training command. The example requests a single reminder if training is still running an hour after handoff.

```bash
codex-async run --wait-ms 0 --notify-timeout 3600 --name train -- python3 train.py
```

For an independent review, delegate the work to a read-only subagent.

```bash
codex-async agent --role "Code reviewer" --sandbox read-only \
  --prompt "Review the current changes for race conditions and summarize the findings."
```

## Inspect and control jobs

Replace `TASK_ID` and `BATCH_ID` with the IDs printed at launch. Use each command independently.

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

The [supervisor](codex_async/supervisor.py) waits for process exit through the operating system. Local IPC handles startup, stdin, cancellation, and the handoff to background execution. The [SQLite store](codex_async/store.py) records results and pending events in one transaction. The [dispatcher](codex_async/wakeup.py) coordinates delivery per thread and combines nearby completions.

The [native client](codex_async/app_server.py) sends `turn/start.toolOutput` through `codex app-server proxy` to deliver results as tool output. An idle conversation resumes, and an active turn can receive the queued result. [Codex App Server reference](https://learn.chatgpt.com/docs/app-server)

`CODEX_ASYNC_TRANSPORT` defaults to `auto`. If the native service is unavailable or explicitly rejects the request, delivery falls back to `codex queue --resume`. Set it to `native` or `queue` to choose a transport explicitly.

### Conversation plans

The [Codex skill](codex_async/skill_template/SKILL.md) records a plan for multi-stage work. It uses the host’s plan tool when available and otherwise shows a checklist in chat. A training step can span multiple retries. Even after a successful exit, Codex checks the checkpoint before marking that step complete.

| Plan state | Meaning |
| --- | --- |
| `in_progress` | The agent is working on the current revision. |
| `waiting_for_tasks` | One or more linked tasks are active. |
| `waiting_for_subagents` | All remaining workers are subagents. |
| `ready_for_review` | Results are ready for Codex to inspect. |
| `fully_idle` | The agent has marked every step done. |

<details>
<summary>Record a plan manually and inspect its history</summary>

In Bash within the same Codex thread, create a plan before launching the job.

```bash
codex-async update-steps --new <<'JSON'
[
  {"title":"Run tests","status":"in_progress"},
  {"title":"Check results","status":"pending"}
]
JSON
codex-async run --wait-ms 0 --name tests -- python3 -m unittest discover -s tests
```

Once the tests finish, submit the full updated plan. Replace the example number with the revision printed at creation. For example, `r1` becomes `--after 1`.

```bash
codex-async update-steps --after 1 <<'JSON'
[
  {"title":"Run tests","status":"done"},
  {"title":"Check results","status":"in_progress"}
]
JSON
codex-async steps --history --json
```

`--after` rejects stale updates. Each task retains its original plan revision, so late results from a previous objective remain identifiable. Use `codex-async steps` to see the current plan and `codex-async steps --history` to review attempts and delivery receipts.

</details>

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The shell can't find `codex-async` | Add `~/.local/bin` to `PATH` and run `codex-async doctor`. The Windows launcher is `%USERPROFILE%\.local\bin\codex-async.cmd`. |
| The job ran but the chat stayed idle | Ask Codex to run `codex-async doctor` inside the target session. Check the thread ID, skill, and daemon on that host. For a standalone CLI setup, start the daemon with `codex app-server daemon start`. |
| A session or supervisor stopped unexpectedly | Run `codex-async steps --history`, then `codex-async recover` in the original thread. Recovery retries pending or failed deliveries without rerunning the command. |
| A receipt shows `queued_only` | The CLI queued the message and reported a resume warning. Reopen the target thread. |
| A receipt shows `uncertain` | The sender lost the acknowledgement. Check the thread before taking further action. Recovery skips automatic replay for these events. |

By default, task logs and SQLite history live under `$CODEX_HOME/codex-async`, usually `~/.codex/codex-async`. Use the same state directory when launching and inspecting a task.

## Run the tests

The test suite uses a fake Codex CLI and simulated App Server responses. Run it from the repository root.

```bash
python3 -m unittest discover -s tests -v
```

## Uninstall

For installations made with `install.py`, run `python3 install.py --uninstall` to keep logs and history. Add `--purge` to delete the local state as well.

## License

[MIT](LICENSE)
