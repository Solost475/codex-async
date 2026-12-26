# codex-async

[简体中文](README.md) · **English** · [Installation](#installation) · [Quick start](#quick-start) · [Manual installation](#manual-installation) · [How it works](#how-it-works) · [Troubleshooting](#troubleshooting)

[![CI](https://github.com/Solost475/codex-async/actions/workflows/ci.yml/badge.svg)](https://github.com/Solost475/codex-async/actions/workflows/ci.yml)

`codex-async` runs long jobs in the background for Codex CLI and Desktop. **When a job finishes, the result returns to the original conversation so Codex can continue with the next step.**

- Codex can end its turn during builds, tests, or training runs, **saving the tokens spent on repeated progress checks**.
- **Advance automatically and summarize once.** Each verified stage gets a ✅ in the same checklist. Codex continues to the next step and interrupts only when it needs your input.
- **Follow one live checklist.** Codex Desktop clients with inline cards show elapsed time, pending verification, failed exit codes and steps that need your input.
- Run multiple commands or subagents in parallel and **wake the conversation once** when they all finish.
- When you need to sign in, save a file, or change a setting, Codex can detect the result and resume without a “done” reply.

## Installation

**Ask your agent to install it (recommended).** Paste this into Codex or a coding assistant that can run commands on your machine.

```text
Install codex-async from https://github.com/Solost475/codex-async
Clone the repo and run install.py to set up the CLI, skill, local progress card and handoff preference.
Run codex-async doctor to check the skill, progress_card, handoff_guidance and wakeup service.
```

Requires Git, Python 3.10+, and a signed-in Codex CLI. Silent wakeups require support for `codex app-server proxy` and `turn/start.toolOutput`. You can also follow the [manual installation instructions](#manual-installation).

**Install once for all your projects.** The default setup appends a removable handoff preference to your `$CODEX_HOME/AGENTS.md`, or to the active `AGENTS.override.md` if present. New Codex conversations receive guidance to look for a completion signal before asking you to reply “done.” Detection depends on the task, permissions and client capabilities. [Codex user instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md)

The installer registers the local `codex_async` card through `codex mcp add`. After upgrading, start a new conversation and check `progress_card` in `codex-async doctor`. Both `install.py` and `codex-async install-skill` accept `--no-card` to skip the card and `--no-guidance` to skip the user preference.

## Quick start

Send this prompt in a Codex chat in any project. If `$codex-async` is missing, restart Codex to load the new skill.

```text
Use $codex-async to check my Python version in the background with --wait-ms 0.
End the turn after launch. When the result arrives, report the Python version and exit code.
```

Look for `reactive wakeup armed` in the launch output. Codex receives an internal receipt, checks the Python version and exit code locally, then answers in the original conversation. You can also ask Codex to run the equivalent command directly. On Windows, replace `python3` with `python`.

```bash
codex-async run --wait-ms 0 --name python-version -- python3 --version
```

For project work, include the follow-up action in your request.

> Use $codex-async to run this project's unit tests in the background. Report how many passed and failed. If any failed, identify the cause and suggest a fix.

Codex normally supplies `CODEX_THREAD_ID` to its shell. From an external terminal, add `--thread THREAD_ID` before `--` to target an existing conversation. With no target thread, the job still runs and records its result locally.

### Automatic stage progression

> Prepare the data, train, evaluate, and generate a report. Verify each output before continuing. Ask me only when you need a decision and send one summary at the end.

Codex calls `show_progress` once when it creates a plan. Clients with [MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview) display one checklist in the original conversation. Background jobs update that card in place, with a local elapsed timer. Each verified step gets a ✅ and the next step starts automatically. Codex asks when it needs your input and summarizes once at the end.

The card shows 🔄 running, 🔍 ready for review, ⏸️ action needed, ❌ failed and ⚠️ lost supervision. Failures include the exit code when available. If the supervisor has stopped and the child is still alive, check the original job before retrying. On disconnection the card marks its state as stale and offers a reconnect button.

```text
2/4 steps
- ✅ Prepare data
- ✅ Train
- 🔄 Evaluate
- ⏳ Generate report
```

In a terminal, use `codex-async steps` for a snapshot or `codex-async steps --watch` for a live view. Press Ctrl+C to leave the view. Outside Codex, pass `--thread THREAD_ID`. In `steps --json`, `current_report_path` follows the latest plan for this conversation and `report_path` holds the Markdown checklist for a specific plan.

Use `pipeline` for known commands. Run this Bash example at the repository root to execute two suites in order and wake the original thread once at the end.

```bash
codex-async pipeline --spec - <<'JSON'
[
  {"title":"Runtime tests","cmd":["python3","-m","unittest","discover","-s","tests","-p","test_runtime.py"]},
  {"title":"CLI tests","cmd":["python3","-m","unittest","discover","-s","tests","-p","test_codex_async.py"]}
]
JSON
```

- Each stage has a `title` and a `cmd` argument array. Add an optional `verify` argument array for acceptance checks. Both commands must succeed to earn a check mark. Failure preserves completed stages, stops subsequent commands and returns control to Codex for diagnosis.
- For a user decision, replace `cmd` with `ask`, for example `{"title":"Release","ask":"Publish now?"}`. The pipeline pauses and sends one question. After explicit approval use `codex-async resume TASK_ID --after REVISION`, or stop with `codex-async kill TASK_ID` if declined.
- When later work depends on interpreting the results, Codex uses `codex-async advance --after REVISION` after verification to check off the current step and activate the next pending one. Use the latest checklist revision.

## Manual installation

Choose the commands for the environment where Codex runs. The installer sets up the CLI and [Codex skill](codex_async/skill_template/SKILL.md), then runs `codex-async doctor`. The project uses only the Python standard library.

### macOS and Linux (including Ubuntu)

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python3 install.py
```

### Windows (PowerShell)

```powershell
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python install.py
```

If your shell cannot find the command, add the launcher directory to `PATH`. Use `~/.local/bin` on macOS and Linux or `%USERPROFILE%\.local\bin` on Windows.

<details>
<summary>Install with uv or pip</summary>

Choose one package manager. On Windows, use `python` in place of `python3` in the examples below.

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

## Choose when Codex wakes up

| Goal | Command or option | What happens |
| --- | --- | --- |
| Return fast results inline | `run --wait-ms 3000` | The default window is three seconds. Longer jobs continue in the background. |
| Start a long job immediately | `run --wait-ms 0` | The caller gets a task ID and log path. |
| Get one progress reminder | `run --notify-timeout 1800` | If the job is still running 30 minutes after handoff, Codex gets one reminder. The job keeps running. |
| Run independent jobs | `batch --wake-mode all` | By default, one summary covers all successes and failures. Choose `each` for individual results or `none` for silent execution. |
| Delegate a code review | `agent --role ... --prompt ...` | A separate `codex exec` process saves the report locally for Codex to review. |
| Continue after sign-in | `wait-login` | The original thread wakes to verify the session when the target page and controls appear. |
| Continue after another user action | `wait-for` | Send one notification when a file, process, page or window meets the condition. |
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

### Resume after a user action

When a step needs your input, the skill looks for an observable completion signal. With the default preference enabled, describe the task in a new chat in any project.

> I'll export the data manually. When I save report.csv in this directory, check the columns and row count, then summarize the data.

Codex arms the observer before asking you to act. The original conversation resumes to check the saved file. Existing files, empty files and unrelated changes do not count as success.

| Action | Example | Trigger |
| --- | --- | --- |
| Save or download | `codex-async wait-for --file report.csv` | A new or updated file in an existing directory is nonempty and briefly stable. |
| Finish an installer | `codex-async wait-for --pid 1234` | The specified process exits. Codex then checks the installation. |
| Complete a web step | `codex-async wait-for --url https://example.org/app --marker "Saved"` | A control appears or becomes enabled at the target URL on the original tab. Use `--from-origin` for cross-site redirects. |
| Change a desktop setting | `codex-async wait-for --window 1234 --marker "Connected"` | A control becomes visible and enabled in the specified window. |

File and process observers support Linux, macOS and Windows. Page and window observers require a Windows desktop, with Chrome or Edge for browser events. Substitute the actual process ID or window handle and the control's exact accessible name.

Each thread can have one pending human handoff. The default timeout is 15 minutes. Set `--timeout` in seconds or cancel the observer with `codex-async kill TASK_ID`. A signal triggers verification. Codex asks directly when a reliable signal is missing or a decision requires your explicit consent.

### Wait for browser sign-in

On a Windows desktop, Codex can hand Chrome or Edge over to you for sign-in. Sign in on the original tab. Codex automatically returns to verify the account and page before continuing the authorized work.

> Open the resource manager. If I need to sign in, use $codex-async to wait, then continue checking the resource list.

Start the observer with the login tab selected. Substitute the actual login origin, destination and control name.

```powershell
codex-async wait-login --login-origin https://login.example.org --url https://console.example.org/resources --marker "Manage resources"
```

- Chrome is the default. For Edge add `--browser msedge`. Omit `--login-origin` for same-origin sign-in. Supply only the scheme, host and path.
- `--marker` is the exact accessible name of a visible control unique to the signed-in view. Repeat it to require all markers. The observer listens to Windows UI Automation events for the original window and tab. Enter credentials directly in the browser.
- The default limit is 15 minutes. Set `--timeout` in seconds. A timeout prompts a recheck. Sign-in only triggers verification. Separate confirmations for transactions or data deletion remain with you.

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

![Fast jobs return in the current turn. Longer jobs run in the background, save the result, and wake the original Codex thread for review.](docs/images/task-flow.en.svg)

The [supervisor](codex_async/supervisor.py) waits for process exit through the operating system. Local IPC handles startup, stdin, cancellation, and the handoff to background execution. The [SQLite store](codex_async/store.py) records results and pending events in one transaction. The [dispatcher](codex_async/wakeup.py) coordinates delivery per thread and combines nearby completions.

The [native client](codex_async/app_server.py) sends a short receipt as tool output via `turn/start.toolOutput` through `codex app-server proxy`. An idle conversation resumes, and an active turn can receive the queued result. [Codex App Server reference](https://learn.chatgpt.com/docs/app-server)

`CODEX_ASYNC_TRANSPORT` defaults to `auto`. If the local listener is offline, the worker tries to start a local App Server and reconnect. Set `native` to use an existing service only. Both modes send tool results exclusively. A confirmed delivery failure leaves the result on disk for `codex-async recover`. Only explicit `queue` mode sends `codex-async result NUMBER` as a chat message. The dispatcher filters late receipts for already verified steps before sending.

The [progress card](codex_async/progress.html) reads steps, status, timing and exit codes from a local stdio service. While visible, it uses an app-only tool to wait for file events and checks process health when renewing the subscription. Display updates require no model calls. Previously sent chat text is static. Live updates start with the newly created card.

### Conversation plans

The [Codex skill](codex_async/skill_template/SKILL.md) records a plan for multi-stage work. A step can span several attempts. For example, after a build exits, Codex verifies the package before marking the build step complete. The `report.kind` field in `update-steps --json` stays `silent` during intermediate stages and returns `summary` once when the plan is complete.

| Plan state | Meaning |
| --- | --- |
| `in_progress` | The agent is working on the current revision. |
| `waiting_for_tasks` | One or more linked tasks are active. |
| `waiting_for_subagents` | All remaining workers are subagents. |
| `waiting_for_login` | Waiting for browser sign-in. |
| `waiting_for_user` | Waiting for a user action signal or an answer to a question. |
| `blocked` | A stage failed or was cancelled. Subsequent steps have not run. |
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
| Progress card missing | Ask Codex in a new conversation to display the existing plan with `show_progress`. If the tool is missing, check `progress_card` and the client’s MCP Apps support. |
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

If you used `install.py`, run the command for your platform from the repository root. Logs and history are preserved by default. Add `--purge` to remove local state as well.

Uninstall removes the unmodified card registration and preference block added by this project and preserves your existing instructions. For uv or pip installations, run `codex-async uninstall-skill` before removing the package.

| Platform | Command |
| --- | --- |
| macOS / Linux | `python3 install.py --uninstall` |
| Windows | `python install.py --uninstall` |

## License

[MIT](LICENSE)
