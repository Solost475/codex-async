# codex-async

**简体中文** · [English](README.en.md) · [快速上手](#快速上手) · [工作原理](#工作原理) · [常见问题](#常见问题)

**让 Codex 在后台跑训练、构建和测试，任务结束后自动唤醒原对话，继续下一步。**

你可以离开，也可以继续聊天。等待期间，Codex 无需反复调用模型查进度，节省 token 和上下文。完整日志留在本机，原对话只收到退出码、耗时、摘要和日志路径。

> 用 $codex-async 在后台训练模型。完成后检查 checkpoint，确认能加载再跑评测，最后把结果发回这里。

**实测** · 在 WSL 上并行跑本地回归测试和 GitHub CI 监控。第一项用时 27 秒，整个批次用时 48.8 秒。两个任务合计只唤醒原对话 **1 次**，Codex 随后核对了 6 项 CI 结果。[查看 CI 记录](https://github.com/Solost475/codex-async/actions/runs/50234527508)

[![CI](https://github.com/Solost475/codex-async/actions/workflows/ci.yml/badge.svg)](https://github.com/Solost475/codex-async/actions/workflows/ci.yml)

## 快速上手

项目借鉴了 Google Antigravity 的异步任务机制，支持 Codex CLI 和 Desktop，适用于 Linux、macOS、Windows 和 WSL2。只需 Python 3.10+ 标准库和已登录的 Codex CLI。自动唤醒需要 CLI 支持 `codex app-server proxy` 或 `codex queue --resume`。

### 1. 安装到 Codex 执行命令的环境

如果桌面端连接的是 WSL，请在对应的 WSL 发行版里运行下面的命令。

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python3 install.py
```

在 Windows PowerShell 里，将最后一行换成 `python install.py`。用 `python install.py --wsl` 可以同时安装到 Windows 和默认 WSL 发行版。

安装器会把启动脚本放到 `~/.local/bin`，安装 [Codex 技能](codex_async/skill_template/SKILL.md)，并运行 `codex-async doctor`。如果提示找不到启动脚本，把该目录加入 `PATH`。

<details>
<summary>使用 uv 或 pip 安装</summary>

任选一种包管理器。

```bash
uv tool install git+https://github.com/Solost475/codex-async.git
```

```bash
python3 -m pip install git+https://github.com/Solost475/codex-async.git
```

然后安装技能并检查环境。

```bash
codex-async install-skill
codex-async doctor
```

</details>

### 2. 在对话里试一次

用 Codex 打开这个仓库，发送下面这句话就能体验完整流程。

> 用 $codex-async 在后台跑这个仓库的单元测试。启动后结束当前回合，等结果回来再告诉我跑了多少项、哪些失败了。

也可以让 Codex 直接执行这条命令。Windows 上用 `python` 替换 `python3`。

```bash
codex-async run --wait-ms 0 --name tests -- python3 -m unittest discover -s tests
```

### 3. 确认原对话能自动继续

启动信息中的 `reactive wakeup armed` 表示已启用回传。任务结束时，Codex 会在原对话里检查结果，继续你已交代的下一步。多个任务可以合并成一份清单。

```text
2/2 steps
- [x] GitHub CI
- [x] Long-path IPC regression tests
```

Codex 通常会给它启动的命令传入 `CODEX_THREAD_ID`。如果从外部终端启动，请在 `--` 前加上 `--thread THREAD_ID` 指定目标对话。没有目标对话时，任务仍会运行，结果保存在本机。

## 选择唤醒时机

| 你想做什么 | 命令或选项 | 实际效果 |
| --- | --- | --- |
| 快命令直接返回 | `run --wait-ms 3000` | 默认等 3 秒，超出后自动转后台。 |
| 长任务立即转后台 | `run --wait-ms 0` | 返回任务 ID 和日志路径。 |
| 长时间运行时提醒一次 | `run --notify-timeout 1800` | 转后台 30 分钟后若仍在运行，提醒一次，任务继续执行。 |
| 并行执行多个任务 | `batch --wake-mode all` | 默认等全部结束后汇总成功和失败。`each` 逐项通知，`none` 静默执行。 |
| 委托子 Agent 审查代码 | `agent --role ... --prompt ...` | 独立的 `codex exec` 进程返回报告摘要和完整报告路径。 |
| 常驻开发服务器 | `run --daemon` | 立即转后台，关闭完成通知。 |
| 静默记录任务 | `run --no-wake` | 通过任务 ID 在本地查看结果。 |

### 并行跑两组测试，汇总唤醒一次

在仓库根目录用 Bash 运行。两组测试各自保存日志，全部结束后统一汇报。

```bash
codex-async batch --name regression --wake-mode all --spec - <<'JSON'
[
  {"name":"Runtime", "cmd":["python3","-m","unittest","discover","-s","tests","-p","test_runtime.py"]},
  {"name":"CLI", "cmd":["python3","-m","unittest","discover","-s","tests","-p","test_codex_async.py"]}
]
JSON
```

### 后台训练和代码审查

把 `python3 train.py` 换成你项目的训练命令。如果一小时后训练还在运行，Codex 会收到一次提醒。

```bash
codex-async run --wait-ms 0 --notify-timeout 3600 --name train -- python3 train.py
```

需要独立审查时，可以把任务交给只读子 Agent。

```bash
codex-async agent --role "Code reviewer" --sandbox read-only \
  --prompt "Review the current changes for race conditions and summarize the findings."
```

## 查看和控制任务

把 `TASK_ID` 和 `BATCH_ID` 替换成启动时返回的任务或批次 ID。下面每条命令都可以单独使用。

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

**想保留完成通知，查看日志时就加 `--no-consume`。** 默认情况下，`status` 和 `logs` 会把已完成的结果标为已读，取消尚未发出的通知。`steps` 会保留通知。取消任务时，程序先阻止待发通知，再向进程树发送终止信号。

## 工作原理

```mermaid
sequenceDiagram
    participant C as Codex 原对话
    participant S as 本地监督进程
    participant W as 工作进程
    C->>S: 提交任务和对话 ID
    S->>W: 启动进程并记录日志
    alt 在等待窗口内完成
        W-->>S: 进程退出
        S-->>C: 在当前回合返回结果
    else 任务转入后台
        S-->>C: 返回任务 ID 和日志路径
        Note over C: 结束当前回合或继续独立工作
        W-->>S: 进程退出
        S->>S: 同时保存结果和待发事件
        S-->>C: 将结果送回原对话
    end
    C->>C: 验收结果并推进计划
```

[监督进程](codex_async/supervisor.py) 调用操作系统的等待接口，进程退出时才返回。本地进程间通信负责启动、标准输入、取消和后台交接。[SQLite 存储层](codex_async/store.py) 在同一个事务里记录结果和待发事件。[分发器](codex_async/wakeup.py) 按对话协调投递，把相近时间完成的任务合并汇报。

[原生客户端](codex_async/app_server.py) 通过 `codex app-server proxy` 调用 `turn/start.toolOutput`，将结果作为工具输出送回对话。空闲对话会被唤醒，正在执行的回合会收到排队的结果。[Codex App Server 文档](https://learn.chatgpt.com/docs/app-server)

`CODEX_ASYNC_TRANSPORT` 默认为 `auto`。原生服务不可用或明确拒绝请求时，会回退到 `codex queue --resume`。也可以设为 `native` 或 `queue` 来指定投递方式。

### 对话计划

[Codex 技能](codex_async/skill_template/SKILL.md) 会为多阶段任务记录计划。客户端提供原生计划工具时优先使用它，其他情况下在对话里显示清单。一次训练可以经历多次重试。即使进程正常退出，Codex 也要检查 checkpoint 后才把这一步标为完成。

| 计划状态 | 含义 |
| --- | --- |
| `in_progress` | 正在执行当前版本的计划。 |
| `waiting_for_tasks` | 仍有关联任务在运行。 |
| `waiting_for_subagents` | 剩余工作都在等子 Agent 完成。 |
| `ready_for_review` | 结果已返回，等待 Codex 验收。 |
| `fully_idle` | 所有步骤都已标为完成。 |

<details>
<summary>手动记录计划和查看历史</summary>

在同一个 Codex 对话的 Bash 环境里，先创建计划，再启动任务。

```bash
codex-async update-steps --new <<'JSON'
[
  {"title":"Run tests","status":"in_progress"},
  {"title":"Check results","status":"pending"}
]
JSON
codex-async run --wait-ms 0 --name tests -- python3 -m unittest discover -s tests
```

确认测试结束后，提交整份更新后的计划。用创建计划时返回的版本号替换示例中的数字。比如输出是 `r1`，就用 `--after 1`。

```bash
codex-async update-steps --after 1 <<'JSON'
[
  {"title":"Run tests","status":"done"},
  {"title":"Check results","status":"in_progress"}
]
JSON
codex-async steps --history --json
```

`--after` 会拒绝基于过期版本的更新。每个任务都保留提交时的计划版本，方便识别迟到的结果。`codex-async steps` 查看当前计划，`codex-async steps --history` 查看历次尝试和投递回执。

</details>

## 常见问题

| 遇到的问题 | 处理方法 |
| --- | --- |
| 找不到 `codex-async` | 把 `~/.local/bin` 加入 `PATH` 后运行 `codex-async doctor`。Windows 启动脚本位于 `%USERPROFILE%\.local\bin\codex-async.cmd`。 |
| 任务完成了，对话还没继续 | 让 Codex 在目标对话里运行 `codex-async doctor`，检查线程 ID、技能和本机服务。单独使用 CLI 时，可用 `codex app-server daemon start` 启动服务。 |
| 会话或监督进程意外中断 | 在原对话里先运行 `codex-async steps --history`，再运行 `codex-async recover`。恢复操作只补投待发送或明确失败的事件，避免重跑原命令。 |
| 回执显示 `queued_only` | 消息已入队，但 CLI 唤醒对话时有警告。重新打开目标对话。 |
| 回执显示 `uncertain` | 发送端丢失了确认信息。先检查原对话是否已收到结果。恢复操作会跳过这类事件，避免重复投递。 |

任务日志和 SQLite 历史记录默认保存在 `$CODEX_HOME/codex-async`，通常是 `~/.codex/codex-async`。启动和查看任务时请使用同一个状态目录。

## 运行测试

测试套件使用模拟的 Codex CLI 和 App Server 响应。在仓库根目录执行以下命令。

```bash
python3 -m unittest discover -s tests -v
```

## 卸载

通过 `install.py` 安装的用户可以运行 `python3 install.py --uninstall`，保留日志和历史记录。加上 `--purge` 会一并删除本地状态。

## 许可证

[MIT](LICENSE)
