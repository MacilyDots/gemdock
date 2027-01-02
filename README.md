# GemDock

**简体中文（默认）** | [English](README.en.md)

Windows 原生 **官方 Gemini 桌面端（Task 模式）→ CLI / stdio MCP 子代理**。

> **状态（v0.2.0）**：已在 Windows 11 x64 + 官方 Gemini 桌面端 `1.29.3`（简体中文界面）上端到端实测通过，支持同一 Gemini 桌面端窗口内多 Task 对话并行（默认 3 路、上限 5 路），并完成 Codex 与 Antigravity 两个 MCP 宿主真实接入。英文界面已内置常见文案匹配，但尚未实测。MIT 协议，按需维护，欢迎 PR 适配英文界面与后续客户端版本。

## 为什么做这个项目

原版 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) 仅支持 Apple Silicon macOS。本项目面向 Windows，直接驱动官方 `Gemini.exe` 的任务模式（Task Mode），不读取浏览器 Cookie、不抓包反代、不要求额外的公网隧道或 .NET 编译工具链，除 `comtypes` 外仅使用 Python 标准库。

GemDock 的所有能力描述以真实端到端实测为准，并明确写明单窗口多 Task 会话并发、短时抢焦点、搜索索引延迟与后台可见性等边界。

## 并发行为（v0.2.0）

v0.2.0 的核心变化是支持在**同一个 Gemini 桌面端 OS 窗口内**并行运行多个 Task 对话会话。这里所说的“多路并发”指的是同一 Gemini 窗口里的多个任务会话，不是多个 Gemini 进程或多个 OS 窗口。

- **并发槽位与排队**：默认 3 路并发，上限 5 路。可通过环境变量 `GEMDOCK_MAX_CONCURRENT` 设置为 `1–5`（超过 `5` 按 `5` 计）。取不到并发槽位的任务保持 `queued`，待已有任务进入终态释放槽位后自动启动。
- **短时全局 UI 锁 + 后台并行生成**：启动、切换会话、附加文件夹、发送消息、审批确认卡与取消操作由短时全局 `ui.lock` 串行保护，发送完成后立即释放。随后各任务在各自的 Task 会话中后台生成，每个 worker 只轮询自己任务目录下的 `result.md`。某个会话正在生成时，`dispatch` 仍可在同一窗口内新开 Task 对话，不会打断正在生成的会话。
- **唯一会话标记与 24 小时内同对话续办**：每个任务提示词末尾都会附带唯一的 `GDOCK-<task_id>` 标记。`followup` 在距所属对话首条任务不足 24 小时、且能够定位原任务标记时，会通过 Gemini 内置的“搜索对话内容”切回原 Task 会话（已在目标会话则不切换），验证标记后在同一对话中续办并沿用 `conversation_id` 与 `conversation_started_at`。超过 24 小时、旧任务无标记或无法定位时，自动新开对话并引用上一轮 `result.md`。任务状态中会记录 `conversation_id`、`conversation_started_at`、`reused_conversation` 与 `slot_index`。
- **防误停的定向取消**：`cancel` 会先在短时 `ui.lock` 内切到该任务的 Task 会话（后台会话通过搜索定位）并验证 `GDOCK-<task_id>` 标记，确认匹配后再点击“停止回答”并自动处理二次确认框（“要取消生成回答吗？”→“是，取消”），避免误停其他会话；确认目标会话空闲后标记 `cancelled` 并释放并发槽位。
- **升级兼容**：若升级过程中仍有旧单槽版本 worker 持有 `dispatch.lock`，新版本 worker 会先等待旧任务结束，再获取并发槽位。
- **并发读写保护**：状态 JSON 的原子替换会对 Windows 并发读取冲突做短暂重试，避免高频 `status` 轮询导致 worker 异常退出。

## 核心特性

- **纯 Python + `CUIAutomation8`（`AutoSetFocus=0`）**：无需编译 C# helper。提示词通过 `ValuePattern.SetValue` 写入，不模拟键盘输入文本、不碰剪贴板。
- **单次短暂前置发射（按任务）**：在 Gemini 1.29.3 上，Chromium 后台 UIA 树可能休眠或残留过期的“停止回答”按钮，且文件夹选择与发送按钮的后台 `Invoke/Select` 会被静默忽略。因此每个任务在启动阶段仅做**一次**短暂前置（约 2–4 秒），在同一 `foreground_session` 内按需新建对话或切回原会话、确保任务模式、确认文件夹作用域并发送，完成后立即释放 `ui.lock` 并还原原前台窗口与光标位置。
- **严格文件夹作用域**：读取 Gemini 的 `connected_folders.json` 与当前激活账号，经 `realpath` 规范化后校验目标目录（兼容 Windows 8.3 短路径别名）必须位于已连接文件夹内；派发前先清空已有附加文件夹，再精确挂载目标目录，避免暴露无关目录。
- **任务书内联 + 存档**：`dispatch` / `followup` 会把完整任务说明直接内联到提示词中，同时将原文写入 `<项目>/.gemini-task/<task_id>/brief.md` 存档（`prompt.md` 记录实际发送内容），既便于审计，也规避了 Gemini 1.29.3 安全策略拒绝读取工作区任务指令文件的问题。
- **草稿保护 & `MAYBE_SENT`**：输入框存在用户未发送草稿时立即中止，绝不覆盖或清空；发送后无法确认是否送出时报错 `MAYBE_SENT`，绝不自动重试或重复派发。
- **状态机与僵尸任务自愈**：状态覆盖 `queued / connecting / running / cancelling / needs_approval / done / failed / timeout / cancelled / incomplete`。查询 `status` 时若发现非终态任务的 worker PID 已退出，会自动收敛为 `done`（若 `result.md` 末行已含 `DONE`）或 `failed`（退出码 `137`）。
- **超时 / 半成品 UI 诊断快照**：进入 `timeout` 或 `incomplete` 时，尽力抓取当前模型名（`last_ui_model`）与对话区末尾摘录（`last_ui_excerpt`，最多 800 字）写入状态与日志；仅在该任务会话当前可见时抓取，避免误读其他并发会话。
- **可选半成品空闲回收（`idle_grace_sec`）**：默认严格等待 `result.md` 末行独立出现 `DONE`。启用 `--idle-grace-sec N` 后，若该任务的 `result.md` 已写出但缺 `DONE`、文件 mtime 静默满 `N` 秒且该任务会话当前可见，会短暂前置确认界面空闲，然后标记 `incomplete`（退出码 `16`）并释放并发槽位，保留部分结果而不误判成功。
- **按钮白名单审批（当前可见会话）**：当任务会话当前显示在 Gemini 窗口中时，worker 会检测同时包含正向与负向按钮的确认卡（如“要运行吗 / 需要你的批准 / Allow once / Deny”），暂停并进入 `needs_approval`。调用方核对后通过 `approve(task_id, button)` 提交精确按钮名，拒绝白名单外的任意字符串。
- **开箱即用的 stdio MCP**：提供 `dispatch`、`followup`、`status`、`approve`、`cancel` 五个工具，强制 UTF-8 + LF、独立于宿主 `PYTHONUTF8` 与工作目录，协议协商支持 `2024-11-05` / `2025-03-26` / `2025-06-18`，线程池并行处理 `tools/call`（等待期间可随时调用 `status`）。

## 明确没做（v0.2.0 边界）

- 不提供网页端（Chrome/Edge CDP）回退，仅驱动官方 Windows Gemini 桌面端。
- 不支持多个 Gemini OS 窗口或独立 profile/账号并发；并发仅针对同一 Gemini 窗口内的多个 Task 会话。暂不做模型切换、质量门、定时重启、会话重命名与中途插话。
- `followup` 仅复用同一任务线程；若距所属对话首条任务已满 24 小时、旧任务没有 `GDOCK-` 标记或搜索切回失败，会新开对话并引用上一轮 `result.md`。`dispatch` 始终新开对话。`conv_id` 仍等于 `task_id`，`conversation_id` 用于标识共享的 Gemini 对话。

## 环境要求

- Windows 11 x64（已实测；交互式桌面，未锁屏）。Windows 10 尚未实测。
- 已安装并登录官方 [Gemini Windows 桌面端](https://gemini.google/desktop)，且已在任务模式中连接目标工作区文件夹。
- Python 3.11+（已在 Python 3.12 与 3.14 实测）。
- `comtypes`：通过 `python gemdock.py setup` 显式安装到状态目录下的 `pylibs`，不污染全局 Python 环境；MCP 运行期缺包直接报错，不会静默联网安装（除非显式设置 `GEMDOCK_AUTO_INSTALL=1`）。

## 快速开始

### 1. 安装依赖并自检

```powershell
cd <path-to-gemdock>

# 显式安装 comtypes 到状态目录
python .\gemdock.py setup --json

# 只读检查（不切前台、不改界面）
python .\gemdock.py check --json

# 若提示 Chromium 网页 UIA 树未启用，短暂激活预热一次
python .\gemdock.py check --warm --json

# 检查目标目录是否位于已连接文件夹内
python .\gemdock.py resolve-mount --dir <path-to-your-project> --json
```

### 2. CLI 用法

```powershell
# 前台派发（等待终态或 needs_approval）
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --timeout-min 15 --json

# 后台派发（立即返回 task_id；可连续提交多个任务并行或排队）
python .\gemdock.py dispatch --dir <path-to-your-project> --brief-text "检查 README 中的错别字" --background --json

# 24 小时内同一任务续办（可定位标记时切回原会话复用；超时或无法定位时新开）
python .\gemdock.py followup --task-id <task_id> --text "继续完成剩余项" --json

# 可选：启用半成品空闲回收（result.md 缺 DONE 且静默 60s、且会话可见时确认空闲）
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --idle-grace-sec 60

# 查询状态 / 审批确认卡 / 取消排队或运行中任务
python .\gemdock.py status --task-id <task_id> --json
python .\gemdock.py approve --task-id <task_id> --button "允许一次"
python .\gemdock.py cancel --task-id <task_id>

# 运行本地离线回归测试（纯 mock，不向 Gemini 发送真实消息）
python .\test_gemdock.py
```

### 3. 接入 MCP 宿主

通用 stdio MCP 配置示例：

```json
{
  "mcpServers": {
    "gemdock": {
      "command": "<path-to-python.exe>",
      "args": ["<path-to-gemdock>\\gemdock_mcp.py"]
    }
  }
}
```

**Codex CLI 示例**：

```powershell
codex mcp add gemdock -- "<path-to-python.exe>" "<path-to-gemdock>\gemdock_mcp.py"
codex mcp list
codex mcp get gemdock
```

**Antigravity CLI 示例**：

```powershell
$agy = "<path-to-antigravity-cli>\agy.exe"
& $agy mcp add gemdock "<path-to-python.exe>" "<path-to-gemdock>\gemdock_mcp.py"
& $agy mcp list
```

MCP 工具说明：

- `dispatch`：参数包括 `dir`、`brief_text`、`timeout` / `timeout_min`（分钟，有限正数，默认 `15`）、`background`、`wait_seconds`（默认 `145`，同步上限 `165` 秒，超时仅返回 `task_id` 不杀后台任务）、`idle_grace_sec`。
- `followup`：参数包括 `conv_id`（原任务 ID）、`dir`、`text` 以及相同的超时与后台参数；`status` 会返回 `conversation_id`、`conversation_started_at`、`reused_conversation` 与 `slot_index`。
- `status`：可按 `task_id` 查看单任务详情、审批卡按钮与 `result.md`，或不传 `task_id` 查看任务列表（`all=true` 返回全部历史）。
- `approve` / `cancel`：分别用于提交确认卡按钮名和取消排队或运行中的任务。
- 非交互 CLI 模式（如 `codex exec` 或 `agy --print`）下 MCP 工具默认需要显式授权；交互模式下按宿主审批提示放行即可。

## 环境变量

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `GEMDOCK_MAX_CONCURRENT` | `3` | 同窗口 Task 会话并发槽位上限，可设 `1–5`；超过 `5` 按 `5` 计，对宿主、CLI 及新启动的 worker 生效。 |
| `GEMDOCK_STATE_DIR` | Windows 用户本地应用数据目录下的 `GemDock` | 覆盖状态文件、锁文件与 `pylibs` 目录位置，worker 会自动继承。 |
| `GEMDOCK_AUTO_INSTALL` | 未启用 | 设为 `1` 时允许运行期自动安装 `comtypes`；默认关闭，建议通过 `python gemdock.py setup` 显式安装。 |
| `GEMDOCK_USER_ALIAS` | 自动读取 Gemini 当前激活账号 | 可选覆盖读取 `connected_folders.json` 时使用的账号别名。 |

## 安全边界

- **零凭据触碰**：不读取 Cookie/Token，不反代网络流量，除首次 `setup` 安装 `comtypes` 外无外部网络请求。
- **最小目录暴露**：派发前强制移除已有附加文件夹，移除或附加失败直接中止，不带着多余目录运行。
- **不破坏用户操作**：有草稿不覆盖、正在生成不打断、发送状态不明不重发。
- **严格完成契约**：仅认 `<项目>/.gemini-task/<task_id>/result.md` 末行独立 `DONE` 为成功，绝不把无 `DONE` 的半成品当完成。
- **按钮白名单审批**：`approve` 只接受当前任务状态中记录的确认卡按钮名，拒绝任意字符串。

## 实测状态与已知限制

### 已实测通过（v0.2.0，Windows 11 + Gemini Desktop 1.29.3 中文界面）

- **43 项离线单元 / MCP 测试全部通过**：在 Python 3.12 与 3.14 上全部通过，覆盖挂载解析、Windows 8.3 短路径别名、内联任务书、24 小时同对话复用与超时/无法定位回退、按标记切回原会话、文件夹作用域恢复、3 路并发与第 4 个排队、5 路并发与第 6 个排队、旧单槽 `dispatch.lock` 兼容等待、状态 JSON 并发写重试、草稿保护、`MAYBE_SENT`、审批状态机、取消（含后台切回）、僵尸任务自愈、超时/半成品 UI 诊断、单次前置序列，以及无 `PYTHONUTF8` 干净环境下的长中文 UTF-8/LF MCP 通信。
- **真实 3 路并发 + 排队**：同时提交 4 个任务，实测最大同时 `running=3`，第 4 个任务保持 `queued`，在首个任务完成后约 `0.3` 秒自动启动，最终 4 个任务全部 `done` 且产出各自的结果文件与带 `DONE` 的 `result.md`。
- **真实同对话续办与按标记切回**：在切换到另一个 Task 会话后发起 `followup`，worker 通过“搜索对话内容”按 `GDOCK-<task_id>` 标记切回原会话并验证 `reused_conversation=True`，沿用同一 `conversation_id` 完成续办；无法定位时按设计回退为新开对话并引用上一轮 `result.md`。
- **真实取消闭环（当前会话与后台切回）**：当前会话取消验证了“停止回答”与二次确认框“是，取消”；切走后的后台任务取消通过搜索安全重试切回原会话并停止生成，最终以 `cancelled/130` 释放槽位。
- **端到端派发、MCP 宿主接入与诊断自愈**：CLI 完整派发闭环、Codex 与 Antigravity 双 MCP 宿主接入、僵尸 `running` 任务自愈，以及超时后的 `last_ui_model` / 页面尾摘录抓取均已验证。

### 未验证 / 已知限制

- **仅支持单窗口内多 Task 会话并发**：不支持多个 Gemini OS 窗口或独立 profile/账号并发。
- **后台确认卡可见性限制**：后台并发任务若停在确认卡上，worker 不会主动切换会话去检测，需要先在 Gemini 中点开该任务对话，worker 才会识别 `needs_approval` 并接受 `approve`。
- **空闲回收与超时诊断的可见性限制**：`idle_grace_sec` 与超时 UI 诊断仅在该任务会话当前可见时生效，不会为后台任务强行切换界面。
- **新会话搜索索引延迟**：刚创建的 Task 会话在 Gemini“搜索对话内容”中可能延迟数十秒才可检索。后台取消与续办会安全重试，且不会点击不匹配的旧会话（后台取消在索引就绪前可能停留在 `cancelling`）。
- **真实确认卡点击尚未触发验证**：在 Gemini 1.29.3 上，沙箱内常规操作直接放行、受限命令在策略层直接拒绝，尚未实际弹出逐命令审批卡；首次遇到建议人工核对 `status --json` 返回的按钮列表。
- **英文界面未实测**：英文 UI 文案已内置兼容匹配，但未在真实英文客户端上做端到端回归。
- **任务模式策略与前台占用**：Gemini 1.29.3 会拒绝读取被要求执行的任务指令文件，因此默认内联任务书（`brief_text` 过长时建议保持精炼）；派发、取消、审批与空闲确认会短暂切前台并模拟鼠标点击，不适合持续键鼠交互时段，也不支持锁屏挂机。

## 许可与致谢

本项目采用 [MIT License](LICENSE)，全部源码为独立实现（详见 [NOTICE.md](NOTICE.md)）。设计参考并致谢：

- [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)（原版契约与 `result.md` 流程）
- [MineRPi/geminidock-win](https://github.com/MineRPi/geminidock-win)（MCP 参数兼容、文件夹解析、草稿与 `MAYBE_SENT` 思路）
- [PAImouxing/geminidock-win](https://github.com/PAImouxing/geminidock-win)（`AutoSetFocus=0` 与确认卡审批思路）
