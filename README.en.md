# codex-async

[简体中文](README.md) · **English** · [User guide](docs/guide.en.md)　[![CI](https://github.com/Solost475/codex-async/actions/workflows/ci.yml/badge.svg)](https://github.com/Solost475/codex-async/actions/workflows/ci.yml)

**Run long jobs in the background and wake the original Codex conversation when they finish.**

Your machine waits for tests, builds, or training runs to finish, saving the tokens Codex would spend polling. Codex verifies each step, asks only when it needs your input, and gives one final summary.

![Testing and packaging demo. One checklist advances from 1/4 to 4/4. After all 24 tests pass, Codex reports the package location in the original conversation.](docs/images/progress.en.gif)

Codex Desktop clients with inline cards update the same checklist in place. You can also [follow progress in your terminal](docs/guide.en.md#track-progress).

## Installation

Requires Git, Python 3.10+, and a signed-in Codex CLI. **The easiest way to install is to paste this into Codex.**

```text
Please install https://github.com/Solost475/codex-async
Clone the repo, run install.py, then check the setup with codex-async doctor.
```

<details>
<summary>Manual installation · Windows, macOS, Linux</summary>

**Windows (PowerShell)**

```powershell
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python install.py
```

**macOS / Linux (including Ubuntu)**

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python3 install.py
```

[Install with uv or pip](docs/guide.en.md#install-with-uv-or-pip)

</details>

Install once for all your projects. The default setup includes the CLI, Codex skill, progress card, and user-level instructions. [Installation options](docs/guide.en.md#installation-options)

## Quick start

Open a new Codex conversation in your project and try this request.

```text
Use $codex-async to run the project tests in the background. If they all pass,
build the package and tell me where to find it. If any fail, find the cause.
```

You can also ask Codex to [run jobs in parallel](docs/guide.en.md#parallel-jobs), [train a model](docs/guide.en.md#background-training-and-code-review), or [resume when you save a file](docs/guide.en.md#resume-after-a-user-action).

[Troubleshooting](docs/guide.en.md#troubleshooting) · [Uninstall](docs/guide.en.md#uninstall) · [MIT license](LICENSE)
