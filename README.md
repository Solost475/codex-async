# codex-async

**简体中文** · [English](README.en.md) · [安装](#安装) · [快速上手](#快速上手) · [手动安装](#手动安装) · [工作原理](#工作原理) · [常见问题](#常见问题)

[![CI](https://github.com/Solost475/codex-async/actions/workflows/ci.yml/badge.svg)](https://github.com/Solost475/codex-async/actions/workflows/ci.yml)

`codex-async` 让 Codex CLI 和 Desktop 在后台运行长任务。**任务结束后，结果会自动送回原对话，Codex 可以接着执行下一步。**

- 构建、测试或训练期间，Codex 可以结束当前回合，**省去轮询进度消耗的 token**。
- **自动推进，最后汇总**。每个阶段验收后在同一份进度清单中打 ✅，直接执行下一步。只有需要你介入时才会提前提醒。
- **一张清单跟到结束**。支持内嵌卡片的 Codex Desktop 会原位显示运行时长、等待验收、失败退出码和需要你操作的步骤。
- 多个命令或子 Agent 可以并行运行，**全部结束后只唤醒一次**。
- 需要你登录、保存文件或更改设置时，Codex 可以等到指定状态出现后自动继续，省去手动回复“好了”。

## 安装

**推荐让 AI 安装。** 把下面这段话发给 Codex 或其他能在本机执行命令的编程助手。

```text
请帮我安装 https://github.com/Solost475/codex-async
克隆仓库，用 install.py 安装命令行工具、Codex 技能、本地进度卡片和自动交接偏好。
运行 codex-async doctor，检查技能、progress_card、handoff_guidance 和唤醒服务。
```

需要 Git、Python 3.10+ 和已登录的 Codex CLI。静默唤醒需要 CLI 支持 `codex app-server proxy` 和 `turn/start.toolOutput`。也可以按平台[手动安装](#手动安装)。

**安装一次，跨项目使用。** 默认安装会在当前用户的 `$CODEX_HOME/AGENTS.md` 追加一段可移除的交接偏好。如果有生效的 `AGENTS.override.md`，则写入该文件。在新对话里，Codex 会收到提示，在请你回复“好了”之前先尝试自动检测。是否能启动监听取决于任务、权限和客户端能力。[Codex 用户级指令](https://learn.chatgpt.com/docs/agent-configuration/agents-md)

安装程序通过 `codex mcp add` 注册本地 `codex_async` 进度卡片。升级后开启新对话，运行 `codex-async doctor` 查看 `progress_card` 是否已注册。`install.py` 和 `codex-async install-skill` 都支持 `--no-card` 跳过卡片、`--no-guidance` 跳过用户级偏好。

## 快速上手

在任意项目的 Codex 对话里发送下面的请求。如果找不到 `$codex-async`，重启 Codex 加载新技能。

```text
用 $codex-async 在后台查询本机 Python 版本，设置 --wait-ms 0。
启动后结束当前回合，等结果回来再告诉我 Python 版本和退出码。
```

启动信息中的 `reactive wakeup armed` 表示已启用自动唤醒。Codex 收到内部回执后会在本地核实版本号和退出码，最后在原对话回答。你也可以让 Codex 直接执行等效命令，Windows 上将 `python3` 换成 `python`。

```bash
codex-async run --wait-ms 0 --name python-version -- python3 --version
```

在实际项目里，可以把任务和后续操作一起交给 Codex。

> 用 $codex-async 在后台跑项目的单元测试。完成后汇总通过和失败的数量，如果有失败，先定位原因再给出修复建议。

Codex 通常会为命令设置 `CODEX_THREAD_ID`。从外部终端启动时，在 `--` 前加上 `--thread THREAD_ID` 指定目标对话。未指定对话时，任务仍会运行，结果保存在本地。

### 自动推进多个阶段

> 依次准备数据、训练、评测并生成报告。每一步先验证产物，自动进入下一步。只在需要我决定时提醒，最后给我一份总结。

Codex 在创建计划时调用一次 `show_progress`。支持 [MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview) 的客户端会在原对话中显示一张清单。后台进程更新同一张卡片，计时器在本地运行。每次验收后，当前步骤打上 ✅，下一步自动开始。通常只在需要你操作时提问，最后汇总一次。

清单显示 🔄 运行中、🔍 等待验收、⏸️ 等待操作、❌ 执行失败和 ⚠️ 失联。失败时可以看到退出码。监督进程失联且子进程仍在运行时，先核对原任务，再决定是否重试。连接中断时，卡片会标明状态待确认，并提供重新连接按钮。

```text
2/4 steps
- ✅ 准备数据
- ✅ 训练
- 🔄 评测
- ⏳ 生成报告
```

文字终端里用 `codex-async steps` 查看一次，或用 `codex-async steps --watch` 在原地刷新。按 Ctrl+C 退出查看。外部终端可指定 `--thread THREAD_ID`。在 `steps --json` 中，`current_report_path` 始终指向本对话的最新计划，`report_path` 指向特定计划的 Markdown 清单。

对于已确定的命令，使用 `pipeline`。下面的 Bash 示例在本仓库根目录运行，按顺序执行两组测试，最后只唤醒原对话一次。

```bash
codex-async pipeline --spec - <<'JSON'
[
  {"title":"Runtime tests","cmd":["python3","-m","unittest","discover","-s","tests","-p","test_runtime.py"]},
  {"title":"CLI tests","cmd":["python3","-m","unittest","discover","-s","tests","-p","test_codex_async.py"]}
]
JSON
```

- 每个阶段使用 `title` 和 `cmd`，可加 `verify` 指定验收命令。命令使用参数数组。执行和验收都成功才打勾。失败时保留已完成的步骤，停止后续命令，交给 Codex 诊断。
- 需要人工决定时，用 `ask` 替代 `cmd`，例如 `{"title":"发布","ask":"现在发布吗？"}`。流程暂停并提醒一次。明确同意后执行 `codex-async resume TASK_ID --after REVISION`，拒绝时用 `codex-async kill TASK_ID` 停止。
- 需要根据结果判断下一步时，Codex 在验收后运行 `codex-async advance --after REVISION`，自动勾选当前步骤、激活下一个待办并继续工作。版本号取自最新清单。

## 手动安装

在运行 Codex 的环境中选择对应命令。安装脚本会配置命令行工具和 [Codex 技能](codex_async/skill_template/SKILL.md)，并自动运行 `codex-async doctor`。项目只依赖 Python 标准库。

### macOS 和 Linux（Ubuntu 等）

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

如果终端找不到命令，请将启动脚本所在目录加入 `PATH`。macOS 和 Linux 使用 `~/.local/bin`，Windows 使用 `%USERPROFILE%\.local\bin`。

<details>
<summary>使用 uv 或 pip 安装</summary>

任选一种包管理器。Windows 上可将下方示例中的 `python3` 换成 `python`。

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

## 选择唤醒时机

| 你想做什么 | 命令或选项 | 实际效果 |
| --- | --- | --- |
| 快命令直接返回 | `run --wait-ms 3000` | 默认等 3 秒，超出后自动转后台。 |
| 长任务立即转后台 | `run --wait-ms 0` | 返回任务 ID 和日志路径。 |
| 长时间运行时提醒一次 | `run --notify-timeout 1800` | 转后台 30 分钟后若仍在运行，提醒一次，任务继续执行。 |
| 并行执行多个任务 | `batch --wake-mode all` | 默认等全部结束后汇总成功和失败。`each` 逐项通知，`none` 静默执行。 |
| 委托子 Agent 审查代码 | `agent --role ... --prompt ...` | 独立的 `codex exec` 进程把报告保存在本地，供 Codex 验收。 |
| 等你登录后继续 | `wait-login` | 目标页面和指定控件出现后，唤醒原对话核对登录状态。 |
| 等你完成其他操作 | `wait-for` | 监听文件、进程、网页或窗口的变化，满足条件后通知一次。 |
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

### 等你完成操作后继续

当某一步需要你亲自操作时，技能会优先选择可核对的完成信号。启用默认偏好后，在任意项目的新对话里直接描述任务即可。

> 我要手动导出数据。等我把文件保存到当前目录的 report.csv 后，检查列名和行数，再生成摘要。

Codex 会先启动监听，再请你操作。文件保存后，原对话自动恢复并检查文件。旧文件、空文件和其他文件的变化都不会直接触发成功。

| 操作 | 命令示例 | 触发条件 |
| --- | --- | --- |
| 保存或下载 | `codex-async wait-for --file report.csv` | 现有目录中的目标文件新建或更新，非空且短暂稳定。 |
| 完成安装向导 | `codex-async wait-for --pid 1234` | 指定进程退出。Codex 随后检查安装结果。 |
| 完成网页操作 | `codex-async wait-for --url https://example.org/app --marker "Saved"` | 原标签页进入目标地址，指定控件新出现或变为可用。跨站跳转时可加 `--from-origin`。 |
| 更改桌面设置 | `codex-async wait-for --window 1234 --marker "Connected"` | 指定窗口中新出现可见且可用的控件。 |

文件和进程监听支持 Linux、macOS 和 Windows。网页和窗口监听使用 Windows 桌面，浏览器支持 Chrome 和 Edge。将示例数字替换为实际进程 ID 或窗口句柄，控件使用准确的无障碍名称。

每个对话同一时间只等待一次人工操作。默认等待 15 分钟，使用 `--timeout` 指定秒数，使用 `codex-async kill TASK_ID` 取消监听。信号只触发复核。缺少可靠信号或需要本人明确决定时，Codex 会直接询问。

### 等待浏览器登录

在 Windows 桌面上，Codex 可以把 Chrome 或 Edge 交给你登录。你在原标签页完成登录后，Codex 会自动回来核对账号和页面，再继续已授权的工作。

> 打开资源管理页。如果需要我登录，请用 $codex-async 等待，登录后继续检查资源列表。

在登录页处于选中状态时启动监听。把示例中的登录站点、目标地址和控件名换成实际值。

```powershell
codex-async wait-login --login-origin https://login.example.org --url https://console.example.org/resources --marker "Manage resources"
```

- 默认使用 Chrome，Edge 加 `--browser msedge`。登录页和目标页同源时可省略 `--login-origin`。地址只填协议、主机和路径。
- `--marker` 是登录后才会出现的可见控件的确切无障碍名称。重复指定时须全部匹配。监听器通过 Windows UI Automation 接收事件，绑定原窗口和标签页。登录信息由你在浏览器中输入。
- 默认等待 15 分钟，可用 `--timeout` 指定秒数。超时会提示重新核对。登录成功只触发状态检查，交易或数据删除等额外确认仍由你完成。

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

![短任务在当前回合返回。长任务转入后台运行，保存结果后唤醒原对话，由 Codex 检查结果并继续下一步。](docs/images/task-flow.zh.svg)

[监督进程](codex_async/supervisor.py) 调用操作系统的等待接口，进程退出时才返回。本地进程间通信负责启动、标准输入、取消和后台交接。[SQLite 存储层](codex_async/store.py) 在同一个事务里记录结果和待发事件。[分发器](codex_async/wakeup.py) 按对话协调投递，把相近时间完成的任务合并汇报。

[原生客户端](codex_async/app_server.py) 通过 `codex app-server proxy` 调用 `turn/start.toolOutput`，将简短回执作为工具输出送回对话。空闲对话会被唤醒，正在执行的回合会收到排队的结果。[Codex App Server 文档](https://learn.chatgpt.com/docs/app-server)

`CODEX_ASYNC_TRANSPORT` 默认使用 `auto`。本地监听器离线时，程序尝试启动本机 App Server 并重新连接。设为 `native` 可以只连接已有服务。两种模式都只投递工具结果。投递明确失败时，结果保留在本机，使用 `codex-async recover` 补投。只有显式选择 `queue` 才会调用文字队列并在聊天里显示 `codex-async result NUMBER`。已验收步骤的迟到回执会在发送前被过滤。

[进度卡片](codex_async/progress.html) 通过本机标准输入输出服务读取步骤、状态、时长和退出码。显示期间，卡片使用应用专用工具等待文件变更，定期续订时核对进程状态。更新画面无需调用模型。已发送的普通聊天文字是静态记录，实时刷新从新建的卡片生效。

### 对话计划

[Codex 技能](codex_async/skill_template/SKILL.md) 会为多阶段任务记录计划。一个步骤可以包含多次尝试。例如，构建命令退出后，Codex 会先验证安装包，再将构建步骤标记为完成。`update-steps --json` 中的 `report.kind` 在中间阶段为 `silent`，全部验收后仅一次返回 `summary`。

| 计划状态 | 含义 |
| --- | --- |
| `in_progress` | 正在执行当前版本的计划。 |
| `waiting_for_tasks` | 仍有关联任务在运行。 |
| `waiting_for_subagents` | 剩余工作都在等子 Agent 完成。 |
| `waiting_for_login` | 正在等用户完成浏览器登录。 |
| `waiting_for_user` | 正在等人工操作的完成信号或需要用户回答的问题。 |
| `blocked` | 阶段失败或已取消，后续步骤尚未执行。 |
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
| 看不到进度卡片 | 在新对话中让 Codex 用 `show_progress` 显示已有计划。若工具缺失，检查 `progress_card` 和客户端的 MCP Apps 支持。 |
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

使用 `install.py` 安装后，在仓库根目录运行对应命令即可卸载。默认保留日志和历史记录，加上 `--purge` 会一并删除本地状态。

卸载会移除本项目添加且未经修改的卡片注册和偏好段落，保留用户原有指令。通过 uv 或 pip 安装时，在卸载软件包前先运行 `codex-async uninstall-skill`。

| 平台 | 命令 |
| --- | --- |
| macOS / Linux | `python3 install.py --uninstall` |
| Windows | `python install.py --uninstall` |

## 许可证

[MIT](LICENSE)
