# codex-async

**简体中文** · [English](README.en.md) · [使用指南](docs/guide.md)　[![CI](https://github.com/Solost475/codex-async/actions/workflows/ci.yml/badge.svg)](https://github.com/Solost475/codex-async/actions/workflows/ci.yml)

**让 Codex 在后台跑长任务，完成后自动唤醒原对话。**

跑测试、打包或训练模型时，本机负责等待，省去模型轮询进度的 token 开销。Codex 验证结果后继续下一步，只有需要你操作时才会中途提醒，最后统一汇报。

![测试和打包演示。进度从 1/4 更新到 4/4，24 项测试全部通过后，Codex 在原对话给出安装包位置。](docs/images/progress.zh.gif)

支持内嵌卡片的 Codex Desktop 会在同一张清单里更新进度。也可以[在终端实时查看](docs/guide.md#查看进度)。

## 安装

需要 Git、Python 3.10+ 和已登录的 Codex CLI。**推荐直接把下面这段话发给 Codex。**

```text
请帮我安装 https://github.com/Solost475/codex-async
克隆仓库，运行 install.py，再用 codex-async doctor 检查安装结果。
```

<details>
<summary>手动安装 · Windows、macOS、Linux</summary>

**Windows（PowerShell）**

```powershell
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python install.py
```

**macOS / Linux（含 Ubuntu）**

```bash
git clone https://github.com/Solost475/codex-async.git
cd codex-async
python3 install.py
```

[使用 uv 或 pip 安装](docs/guide.md#使用-uv-或-pip-安装)

</details>

安装一次即可跨项目使用。默认包含命令行工具、Codex 技能、进度卡片和用户级指令。[安装选项](docs/guide.md#安装选项)

## 快速上手

在项目里新开一个 Codex 对话，试试这条请求。

```text
用 $codex-async 在后台跑项目测试。全部通过就打包，告诉我安装包在哪。
如果有测试失败，帮我定位原因。
```

你也可以让 Codex [并行执行任务](docs/guide.md#并行任务)、[训练模型](docs/guide.md#后台训练和代码审查)，或[等你保存文件后自动继续](docs/guide.md#等你完成操作后继续)。

[常见问题](docs/guide.md#常见问题) · [卸载](docs/guide.md#卸载) · [MIT 许可证](LICENSE)
