# AI 工作群

一个在本机运行的 Claude Code 和 OpenAI Codex 协作工具。Windows 用户可以下载并解压仓库，在项目根目录双击 `Start.cmd`。想先体验群聊，可以在同一目录运行 `.\Start.cmd --demo -w ../ai-groupchat-demo`，演示模式使用模拟成员。

你是发布任务的人，Claude 和 Codex 是群里的两个同事：你在群里提要求，Claude 拆任务、@Codex 派活、回答 Codex 的问题、审核结果；Codex 动手干活，拿不准就 @Claude 问。整个过程就是一段群聊，你随时可以插话、暂停或停止。

```
你：     把 data 里的气温数据清洗一下，画月度趋势图
Claude： 收到，我先让 Codex 处理数据和画图。
         📋 任务 #1  @Codex 清洗 data/temp.csv，按月平均后画趋势图……
Codex：  @Claude 收到。日期有两种写法，按 日/月/年 解析可以吗？
Claude： @Codex 按 日/月/年。解析失败的行单独存起来。
Codex：  @Claude 做好了，图在 figures/monthly.png，重跑脚本结果一致。   [▸ 运行记录] [▸ 改动]
Claude： ✗ 需要返工 #1  @Codex 坐标轴少了单位，补上 °C。
Codex：  @Claude 已补。
Claude： ✓ 通过 #1  @Codex 没问题。
Claude： 🏁 @你 完成了，图在 figures/monthly.png。
```

## 准备（只做一次）

1. **Python 3.10 以上**
2. **Claude Code**：装好并登录（订阅账号或 `ANTHROPIC_API_KEY` 都可以）。在终端运行 `claude` 能正常对话就行。
3. **Codex** 可用 Windows 桌面应用自带的命令行程序，也可以用 `npm install -g @openai/codex` 安装独立命令行版。先登录一次。群聊会自动查找 Windows 当前注册的 Codex 应用，更新桌面应用后重启群聊即可。
4. **Git 2.31 以上**用于保存检查点和审核差异。Windows 版会优先使用 PATH 上的 Git，也会查找常规安装和 Codex 桌面运行时自带的 Git。
5. Windows 可直接使用下面的 `Start.cmd`。使用其他系统或自行管理 Python 环境时，在本文件夹运行：
   ```
   pip install -r requirements.txt
   ```
   依赖包括连接 Claude 的 `claude-agent-sdk` 和接收网页附件的 `python-multipart`。

## 运行

**Windows 双击使用**：解压后双击 `ai-groupchat` 文件夹里的 **Start.cmd**。首次启动会在你的“文档”下自动创建 `Codex\群聊项目`，然后打开网页。以后双击会回到同一个项目。把需要两位成员使用的文件放在这里，在群聊里告诉 Claude 要做什么。使用期间请保留服务窗口，结束时可在其中按 Ctrl+C。

点击 **新对话**，框架会在群聊根目录的 `对话项目` 下创建项目文件夹。发送第一条任务说明后，它会把说明首行中的任务名放在文件夹名最前面，日期和编号保留在后面。也可以把第一行写成 `任务名：整理实验记录`，从第二行开始写要求。只发附件时取第一个附件的文件名。后续追问沿用同一个目录。已有任务继续使用原来的路径。

Claude 和 Codex 在该目录里读写文件，附件、聊天记录和任务板也保存在这里。切回历史对话会回到对应目录。模型和思考强度沿用群聊的设置。当前任务运行时，请等待它结束，或先点 **停止** 再切换。

点击群聊顶部的 **项目文件夹**，可以查看和复制完整路径，也可以直接用文件管理器、Claude 或 Codex 打开当前项目。安装过开始菜单快捷方式的用户，还可以单独打开 **群聊项目 - Claude** 或 **群聊项目 - Codex**。即使群聊已关闭，它们也会打开上次选中的项目。`.\Start.cmd --open-in claude` 和 `.\Start.cmd --open-in codex` 提供相同的入口。群聊和独立应用共享磁盘上的文件，各自保留聊天记录。

**模型和思考强度**：点群聊顶部的 **模型**，为 Claude（派单、审核）和 Codex（执行）分别选模型和思考强度，再点保存。强度选项随模型变化。只想调强度时，可以保留默认模型。Claude 从下一次发言、Codex 从下一次执行起使用新设置。项目会在 `.groupchat/models.json` 里记住选择。

Codex 的可选模型和思考强度由本机登录账号的 [App Server 模型列表](https://learn.chatgpt.com/docs/app-server#list-models-modellist) 提供。例如，账号支持 GPT-6.3-Astra（`gpt-6.3-astra`）时，在 **模型 → Codex** 中选中它并保存即可。升级群聊会保留原先的选择。

也可以从 PowerShell 带着任务启动：

```powershell
.\Start.cmd -w "$env:USERPROFILE\Documents\groupchat-hello" "让 Codex 创建 hello.py，实际运行并回传 hello，请 Claude 验收"
```

首次启动会在框架目录创建本地 `.venv` 并安装依赖，之后会复用。也可以省略末尾的任务说明，打开群聊后再发。

先看演示（假成员，不花 token，用来熟悉界面）：
```
python run.py --demo -w ../ai-groupchat-demo
```

真实使用：
```
python run.py --workspace "D:/项目/某个任务文件夹"
```
浏览器会自动打开 `http://127.0.0.1:8765`。在底部输入项目目标，Claude 就开始拆任务。也可以把目标直接写在命令里：
```
python run.py -w "D:/项目/某个任务文件夹" "把 data 里的 csv 清洗后画出月度趋势图"
```

## 你在群里能做什么

- **发布任务 / 插话**：任何时候都能发消息。你的话都发给 Claude，由它决定怎么安排；即使你写了"@Codex"，也由 Claude 转达，这样不会出现两个人同时给 Codex 下矛盾指令的情况。
- **暂停 / 继续**：当前这一步做完后停下；Codex 正在执行的任务不会被打断。
- **停止**：中断 Codex 当前的任务，结束本轮工作。之后发消息可以重新开始。
- **回答提问**：Claude 遇到不可逆或有歧义的决定时会 @你（带 ❓），整个流程会等你回复。
- **追加需求**：一个阶段结束后，直接发新需求，Claude 会在原有任务板的基础上继续。

## 一轮是怎么跑的

```
你给目标
  → Claude 查看项目，用 dispatch_task 派任务（写明验收标准、负责的文件、依赖）
  → 调度器把就绪的任务交给 Codex
  → Codex 干活，消息实时显示在群里；拿不准时停下来 @Claude 提问（【提问】），
    Claude 用 answer_question 回答后，Codex 在同一会话里接着做（提问不算返工次数，每个任务最多问 3 次）
  → 调度器对比开工和完工快照，把 Codex 的汇报与本轮 diff 交给 Claude
  → Claude 核对真实改动，用 review_task 通过或打回（打回时 Codex 在同一会话里返工）
  → …直到 Claude 调用 finish_project
```

Claude 用 Read、Grep、Glob 查看文件，用 inspect_git 查看 Git 状态、差异与提交。团队工具负责派单、问答和审核。所有改动都必须派给执行者，这样分工清晰，每次改动也都有记录。

## 文件结构

```
run.py                          启动入口
config.json                     成员、模型、上限设置
groupchat/
  orchestrator.py               调度循环（替代原来的协作锁）
  board.py                      任务板（状态、依赖）
  bus.py                        消息总线（SQLite + 实时推送）
  gitops.py                     git 检查点
  windows_packages.py           查询 Windows 注册的 Codex 应用和运行时
  web.py, static/index.html     群聊网页
  agents/
    base.py                     执行者 / 决策者统一接口
    claude_lead.py              Claude 决策层（含团队工具和系统提示词）
    codex_appserver.py          Codex App Server 适配器
    mock.py                     演示用假成员
```

运行时，项目文件夹里会多出一个 `.groupchat/` 目录，里面是聊天记录、任务板和每次的完整 diff。这个目录已经自动加进 git 的本地排除列表，不会改动你的 `.gitignore`。重启后聊天记录和任务板都会接着显示。

在网页输入框旁点击附件按钮，或直接把文件拖进群聊。可以一次选多个文件，写好要求再一起发送，也可以只发文件。附件不限扩展名，原样保存在共享项目的 `.groupchat/attachments/` 下，Claude 和 Codex 可以按消息中的路径读取。具体格式能否解析取决于本机工具。每条消息最多 64 个文件，合计默认 256 MiB，可在 `config.json` 的 `web.max_upload_mb` 调整大小上限后重启。

## 重试和恢复

- Claude 派单时提供 `request_id`。同一个请求重发会拿到原编号；同一个标识配上不同内容会收到冲突提示。确需另做一次时使用新标识。
- 重启后，原先处于“执行中”的任务会显示为“中断待核对”。在群里发“核对上次中断的任务”，Claude 可以根据现场改动通过、打回或取消。核对之前依赖任务会继续等待。
- 用户点停止或任务超时，调度器会等待对应回合结束。没有收到终止确认时，Windows 版关闭此执行者的 Job Object，并核对其中的进程数。确认后进入审核；如果清理本身失败，网页保留状态并阻止新派单。下一次工作前会再次尝试清理。
- Windows 请使用原生 Codex 可执行文件或调用原生 Node 的 npm 启动脚本。某些商店应用或执行别名可能由系统代理在作业之外创建进程；Job Object 只能核对归入该作业的进程。
- 提问、续做和返工分别保存执行段的差异文件。最终审核报告列出该任务的历史差异。重启执行者时会尝试恢复原会话；旧会话不存在时会提示并用任务说明和已有问答新开会话。
- 在框架目录运行 `python -m unittest discover -s tests -v` 可以执行离线回归测试。

## 常用设置（config.json）

| 位置 | 作用 |
|---|---|
| `lead.model` / `executors[].model` | 指定模型；`null` 表示用各自的默认模型 |
| `lead.max_turns_per_step` | Claude 每轮最多调用多少次工具 |
| `executors[].effort` | Codex 推理强度，例如 `"high"` |
| `executors[].prefer_mxc` | Windows 发布配置默认优先使用 Microsoft Execution Containers，沿用工作区写入范围和审批设置 |
| `limits.max_rounds` | 一次最多跑多少轮，到了自动停下 |
| `limits.max_attempts_per_task` | 同一个任务最多返工几次，超过就标记为失败 |
| `limits.task_timeout_sec` | 单个任务的超时时间 |
| `limits.max_lead_cost_usd` | Claude 花费上限；`0` 表示不限（订阅账号显示的是估算值） |
| `limits.max_parallel` | 并行任务数。大于 1 时，只有负责文件互不重叠、且分给不同成员的任务才会同时跑 |

## 以后加 Gemini 等新成员

1. 在 `groupchat/agents/` 里新建一个文件，例如 `gemini_cli.py`，写一个继承 `Executor` 的类，实现 `run(task, prompt)`：调用 Gemini，把过程消息 `self.bus.post(...)` 发到群里，最后返回 `ExecResult`。可以照着 `mock.py`（最简单）或 `codex_appserver.py` 来写。
2. 在 `groupchat/agents/__init__.py` 的 `EXECUTOR_TYPES` 里加一行登记。
3. 在 `config.json` 的 `executors` 里加一个成员，写好 `description`（比如"长文本创作、报告撰写"）。Claude 会根据这个描述决定派什么活给它。

调度器、任务板、网页都不用改。

## 安全

- Codex 运行在 `workspace-write` 沙箱里，只能改项目文件夹；它越权请求审批时，一律自动拒绝，并在群里提示。
- **Git 检查点**：选择普通项目文件夹时，框架会新建仓库，并把已有项目文件存为初始提交。如果目录已经属于 Git 仓库，请选择该仓库的根目录。已有仓库里的暂存和未暂存草稿会保留，包括尚无首次提交的仓库。
- **如果你自己有没提交的草稿**：为了不碰你的草稿，这几轮不往分支上提交（群里会提示一次），只保存开工和完工时的快照。查看快照用 `git for-each-ref refs/groupchat/`；把文件恢复到某个快照用 `git restore --source=<快照编号> --worktree -- .`。当工作区与暂存区都已干净，后续执行可恢复自动提交。恢复命令会改写当前工作文件，快照之后新增的未跟踪文件会保留。
- 审核用的 diff 对比的是开工快照和完工快照，开工前已有的内容不会当作本轮新增。执行者自行提交的文件变化也会显示。若有人在执行期间同时改同一工作区，差异会包含这些同期变化。
- 设有轮数上限、返工次数上限和超时，避免两个 AI 互相打回、无限循环。
- 网页只监听 `127.0.0.1`，局域网里的其他设备访问不到。

## 排错

- **找不到 Codex 或缺少新模型**。先看群聊中“Codex 已连接”显示的路径。手动指定的 `command` 完整路径和 PATH 上的独立 CLI 优先。Windows 自动查找桌面版时会先查当前注册的 `OpenAI.Codex` 应用，再尝试旧的 `%LOCALAPPDATA%\OpenAI\Codex\bin` 缓存。若连接到旧的独立 CLI，请更新该 CLI，或在 `config.json` 里指定新版 `codex.exe` 的完整路径，再关闭服务窗口并重新启动。
- **核对实际使用的 CLI**：启动握手成功后，群里会显示可执行文件的路径。比较单独运行和框架运行时，请记录同一路径的 `--version`、工作目录、启动环境及沙箱设置。握手成功只证明协议可用；写入任务还需要核对磁盘文件、命令退出状态和输出。
- **Windows 进程管理**：`windows_job` 设在 `executors[]` 下，与 `sandbox` 独立。默认的 `allow_breakaway` 会清理仍属于作业的进程；明确申请脱离作业的子进程可能继续运行。`strict` 限制作业内子进程主动脱离。`off` 用于诊断，此时框架只能直接结束它启动的根进程。

- **端口被占用**：加 `--port 8766`。
- **Claude 启动失败**：先在终端运行 `claude` 确认已经登录。
- **Codex 能回答但不能执行命令**：Windows 用户沿用旧的自定义配置时，可以在 Codex 执行者设置下加入 `"prefer_mxc": true`。用一次真实写文件和运行命令核对结果。可参考 [OpenAI 的 Windows 沙箱说明](https://learn.chatgpt.com/docs/windows/windows-sandbox#enable-mxc)。
- **沙箱里的 Python**：项目有自己的虚拟环境时，可直接指定其中的解释器。若 PATH 上的 `python.exe` 指向 Windows 商店应用，框架会在 Codex 子进程中优先选用 PATH 上的普通 Python，再尝试已安装的 Codex 缓存解释器。缓存解释器的版本和已安装的依赖可能与系统 Python 不同。
- **Codex 启动失败**：运行 `codex app-server --help` 确认版本够新，并且已经 `codex login`。
- 如果 Codex App Server 的协议以后有变动，需要改的只有 `codex_appserver.py` 这一个文件。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。Claude Code 和 OpenAI Codex 由各自的提供方分发，真实模式使用你自己的账号。
