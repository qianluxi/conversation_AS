# WorkBuddy + OpenCode 双智能体编排器

[![CI](https://github.com/qianluxi/conversation_AS/actions/workflows/ci.yml/badge.svg)](https://github.com/qianluxi/conversation_AS/actions/workflows/ci.yml)

一个本地 Python 协调器：**不**让两个智能体直接互发消息，而是由协调器统一管理
会话映射、消息协议、状态机、结构化审查、持久化与故障恢复。

项目名 `agentorchestrator`，当前版本 `0.35.0`，要求 Python `>=3.11`
（与 `pyproject.toml` 一致；构建后端为 setuptools>=68）。

> 首次使用请看 **[docs/USER_GUIDE.md](docs/USER_GUIDE.md)**（安装、配置、
> OAuth、命令、故障处理手册）。

```
用户目标
   │
   ▼
Orchestrator（本仓库）
   ├── WorkBuddyAdapter   ──► 本地助理 REST（OAuth 2.1，远端状态门）
   ├── WorkBuddyIpcAdapter ─► 桌面端本地 IPC（实验性，无 OAuth，见 docs/WORKBUDDY_IPC.md）
   ├── WorkBuddyACPAdapter ─► 云端任务 ACP（SSE + JSON-RPC 2.0，会话串行）
   ├── OpenCodeAdapter    ──► opencode serve（REST，legacy 或 v2）
   └── SQLite（runs / sessions / messages / steps / run_events）
```

## 快速开始（离线，不需要任何凭据）

核心依赖（`httpx` / `pydantic` / `PyYAML`）随 `pip install -e .` 安装；
测试依赖 `pytest` 属于 `.[dev]`，图形界面依赖 FastAPI/uvicorn 属于 `.[web]`。

```powershell
python -m pip install -e .
python -m agentorchestrator demo
python -m agentorchestrator transcript --run-id <run_id>
python -m agentorchestrator events --run-id <run_id>
```

安装后也可用等价的控制台入口 `agentorchestrator`（`pyproject.toml` 的
`[project.scripts]`）替代 `python -m agentorchestrator`。

## 图形界面（推荐给普通用户）

Windows 用户可以直接双击仓库根目录的 **`start.bat`**：它会检查 Python/依赖、
确认 WorkBuddy 是否运行、在 4097 启动一个专用 OpenCode 服务，然后启动界面并打开
`http://127.0.0.1:8765/`。OpenCode 访问密码保存在 `data/opencode-password.txt`
（已 gitignore），下次启动复用。

也可以手动启动（需要自己先运行 `opencode serve`）：

```powershell
python -m pip install -e ".[web]"
python -m agentorchestrator ui
```

`start.bat` 支持透传 UI 参数，例如：

```bat
start.bat --port 8766 --token my-password
```

注意：它使用 4097 的专用 OpenCode 服务。如果已有旧 `config.yaml`，请把
`agents.opencode.base_url` 写成
`${OPENCODE_BASE_URL:-http://127.0.0.1:4096}`（或删除后从示例重新复制），
否则 `start.bat` 设置的 4097 不会生效。

默认自动打开 `http://127.0.0.1:8765/`，包含：

- 一键检查各 agent 连接状态；
- 填写目标任务，选择 Planner / Worker / Reviewer、**OpenCode 工作目录**与
  **OpenCode 模型**；目录决定实际检查/修改哪个项目的代码，默认取启动 UI 的目录；
  模型默认优先选择已配置的 `opencode-go` 模型，避免默认模型鉴权失败；
- **OpenCode 执行角色**：`plan`（只读检查，默认）/ `build`（可修改代码）；
- 点击「开始协作」后实时查看运行状态、步骤耗时、消息全文、状态机事件；
- **执行结果 / 最终交付物**置顶显示（可一键复制）；审查卡只显示判定，不重复正文；
- 结构化审查结果（结论、findings、evidence、confidence）；
- 待处理/隔离消息的「核对恢复」与「强制释放」；
- ACP 工具授权请求会在界面弹出确认（允许一次/允许/拒绝，超时自动拒绝）；
- 运行中的任务可以「取消运行」；
- 历史运行列表，点击回看。

界面默认只监听 `127.0.0.1`，不对外暴露。常用参数：
`--host 127.0.0.1`、`--port 8765`、`--no-browser`。

安全限制：如果监听非回环地址（例如 `--host 0.0.0.0`），必须同时提供
`--token <密码>` 或环境变量 `AGENTORCHESTRATOR_UI_TOKEN`，否则拒绝启动。
启用 token 后，页面、`/api/*` 与 `/api/docs` 都要求 HTTP Basic Auth
（用户名任意，密码为 token）。详细说明见
[docs/USER_GUIDE.md 第 6.1 节](docs/USER_GUIDE.md#61-图形界面推荐)。

## 核心可靠性设计（v0.9）

### 1. 结构化审查（无关键字放行）

审查者必须返回 JSON，`agentorchestrator/review.py` 使用 Pydantic 严格校验：

```json
{
  "decision": "approved | revision_required | blocked",
  "summary": "不能为空",
  "findings": [
    {"severity": "high", "file": "a.py", "location": "L42",
     "problem": "存在数据泄漏", "suggested_action": "调整时间窗口"}
  ],
  "evidence": ["pytest -q 输出"],
  "citations": [
    {"type": "criterion | command | artifact", "id": "criterion/command id",
     "path": "artifact 绝对路径", "sha256_prefix": "前 12 位", "passed": true}
  ],
  "confidence": 0.9
}
```

- 只接受整段合法 JSON 或单一 ```json 代码块；不再扫描正文中的 `{...}`、不再自动给未转义引号补反斜杠。
  解析失败会携带具体 ValidationError 原文最多做 1 次格式纠错重试，仍失败则 fail-closed；
- 未知字段、缺字段、空 `summary` → 非法；
- `approved` 必须至少一条非空 `evidence`，且 `confidence >= 0.8`；可选 `citations` 由协调器逐项严格校验；
- 存在 `high`/`critical` finding 时禁止 `approved`；
- 「我不认为已经达到 APPROVED 的标准」无法解析，按失败处理，不会误批准；
- Planner 不得把实现/新建/修复任务降级为文档复核；Reviewer 会拿到用户原始目标，
  若目标要求改代码但执行结果没有源码改动，必须 blocked/revision，不能 approved。

### 2. 持久化状态机与审计

```
created → analyzing → executing → reviewing
                          ├── revision_required → executing ...
                          └── approved → completed
任意阶段 → failed / cancelled
```

- 终态（completed / failed / cancelled）不可回退，`transition_run()` 在同一个
  SQLite 事务里更新状态并写入 `run_events`；
- `steps` 记录每个节点开始/结束时间、attempt、输入/输出消息和错误；
- 消息状态：`created / sending / sent / acknowledged / completed / failed /
  unknown / cancelled`。

```powershell
python -m agentorchestrator events --run-id <run_id>
```

### 3. 结果不确定时不猜：UNKNOWN + 恢复

- 连接建立前失败、明确的 4xx → `FAILED`（未送达，可安全重试）；
- ReadTimeout / WriteTimeout / WriteError / RemoteProtocolError / 5xx →
  `AdapterUncertain` → 消息 `UNKNOWN`（可能已执行，禁止自动重发）；
- 等待响应超时 → `UNKNOWN`；**超时只停止本地等待，不自动中止远端任务**；
- 未确认消息可在 UI/CLI 继续等待同一远端消息、核对恢复或明确请求中止；
- `dedupe_key` 唯一索引只保证本地幂等，远端恢复依赖 `recover_reply()`。

```powershell
python -m agentorchestrator pending
python -m agentorchestrator resume  --run-id <id>                    # 只核对
python -m agentorchestrator resume  --run-id <id> --resend-unstarted # 仅重发 attempt=0
python -m agentorchestrator release --run-id <id> --message-id <id> --force
```

### 3.1 长任务超时分层

- `timeout`：单次 Agent 响应上限，Planner / Worker / Reviewer 分别计时，默认 3600s；
- `request_timeout`：单次 HTTP 查询/控制请求上限，默认 30s，轮询不会绕过总截止时间；
- `cancel_timeout`：用户明确请求中止时的短上限，默认 8s；
- `inactivity_timeout`：可选的无活动检测，默认 0（关闭）；只在没有运行中工具时生效，
  运行 `npm install` / 构建 / 测试等长命令不会因为暂时无输出被误杀。
- OpenCode 超时后保留 `provider_message_id` 与会话信息，可继续等待原任务，不重发；
  UI 提供「继续等待 / 核对恢复 / 中止远端 / 强制释放」。

### 3.2 双 Agent 讨论、分析纲要与审查轮数

UI 默认启用「双 Agent 讨论」（可关闭）：

- Agent A（WorkBuddy/Planner）提出方案、回应质疑、汇总契约；
- Agent B（独立 OpenCode 只读会话）先读取实际代码，再提出反驳、替代方案和风险；
- 开启讨论时必须有独立 Discussant；当前只有 OpenCode Worker 可派生只读讨论会话，
  其他 Worker 组合会被 API 明确拒绝，不会静默跳过讨论；
- `min_discussion_rounds` 默认 2、最小 1，`max_discussion_rounds` 默认 5；
  `min > max` 会被 UI/API 拒绝，不再静默提升上限；
- 只解析 Agent B 最后一个非空行，且必须严格等于 `CONSENSUS: YES` 或
  `CONSENSUS: NO`；正文中出现的 `CONSENSUS: YES` 不会误判为收敛；
- 达到最少轮数且最后一行为 `CONSENSUS: YES` 才提前收敛，否则继续到上限；
- 讨论达到上限仍未收敛时，协调器以 `discussion_not_converged` 结束，不会让
  Worker 在“契约无效”的情况下自行猜测执行；
- 最终契约提示显式附带 Agent A 最终方案与 Agent B 最后一轮质疑/确认，并要求逐项
  回应、保留已接受意见、明确未解决分歧；契约末尾统一写入最终 `CONSENSUS`；
- 每轮方案、质疑、共识与消息 ID 都会写入 `workflow.discussion` 检查点（含
  `pending_proposal`、`rounds`、`history`、`awaiting`、`contract`），中断后可通过
  继续/恢复机制从已有检查点接着讨论，不重复已完成节点；
- 讨论请求发出前另外保存 `pending_kind`、`pending_agent`、`pending_message_id`、
  `pending_round`；父 run 仍有未确认消息时，`/continue` 返回 409，不创建子 run；
  先通过 `/resume`、`/wait` 或 `/release` 处理原消息；
- 恢复出已完成的讨论回复时，`/resume`/`/wait` 把回复回填到 workflow，后续继续直接
  复用该回复并推进 critique/proposal/contract，不重新向远端提交；UNKNOWN/
  ACKNOWLEDGED 仍阻断并提示等待，只有 FAILED/CANCELLED 才安全重试；
- 讨论检查点引用的消息在数据库中不存在时按 fail-closed 处理，禁止自动重新提交；
- `/resume`、`/wait`、`/release`、`/abort` 及 CLI `resume`/`release` 统一通过
  `build_run_adapters()` 重建适配器：恢复原 OpenCode 模型、工作目录、执行角色、
  外部目录、自治权限、提问策略、WorkBuddy 模型，并动态重建 `<worker>_discuss`
  只读 Discussant；无法重建原 Discussant 时明确拒绝恢复；
- 实现任务生成 `ImplementationContract`；分析模式生成只读的 `AnalysisBrief`，
  讨论提示同样只要求检查范围、证据要求和分析维度，不提实施步骤；
- Worker 仍按 `max_rounds`（界面「最大修订轮数」）进行实施/分析 + 审查返工；
- `min_rounds`（界面「最少审查轮数」）默认 1；设为 2 时，即使 Reviewer 首轮
  approved，也会强制再执行一轮复核后才结束；
- 讨论会话始终使用 `plan` 只读模式，Worker 默认 `build`；
- `plan` 且未勾选「必须产生代码改动」时自动进入**分析模式**：Planner/Worker 只输出
  基于代码证据的改进要点，Reviewer 不要求源码改动，避免把“列要点”误判为实施任务；
- Agent 提问策略：`recommended`（自动按推荐选项回答）、`ask`（页面中人工作答）、
  `reject`（拒绝提问）。默认 recommended，避免无人值守时卡在 question 工具。

### 3.3 自治级别与独立验收

前端可选择自治级别：

- `supervised`：读自动，写/测试/网络/执行需确认，删除/安装拒绝；
- `workspace`：工作区读写、测试和白名单命令自动放行；网络/安装需确认，删除拒绝；
- `full`：高自治，仍建议限定工作区。

独立验收条件由协调器检查，不依赖模型自述：

- 「必须产生代码改动」：要求实现时，工作区快照未变化则直接失败；
- 「预期交付文件」：每行一个相对/绝对路径，执行后必须存在；
- 交付物 md 仍会生成，但它是运行报告，不等同于业务产物。

### 3.4 产品实测评估器与证据审查（P0）

流程升级为：`计划/讨论 → Worker 修改 → 协调器独立实测 → 未通过回到 Worker → 独立 Reviewer 证据审查 → 通过`。

- 配置 `evaluation.commands` 后，每轮 Worker 完成后协调器会在工作区**直接执行真实产品命令**
  （不经过 Agent、不解析 shell），支持 `capture` / `visual:diff` / `bench` / 无头浏览器 CDP /
  输入回放等；命令参数可使用 `{workspace}`、`{artifact_dir}`、`{run_id}`、`{round}`、`{python}`。
- 内置项目评估器（`evaluation.project_type`）：`auto / generic / game / web / data / quant / writing`。
  例如 `game` 必须覆盖 `runtime_stability、visual_quality、interaction_flow、performance、gameplay_flow`；
  `web` 覆盖运行、视觉、交互、可访问性/响应式与性能；`auto` 会根据依赖和脚本探测项目类型。
- 每条命令记录退出码、stdout/stderr 日志、耗时、超时；每个产物记录绝对路径、文件大小、
  SHA-256 与是否**本次运行新生成**（过期基线截图不能冒充实测产物）；验收维度必须同时有
  通过的实测命令与本轮产物，缺一项即失败。完整报告写入
  `data/evaluations/<run_id>/round-N/evaluation.json`（可用 `evaluation.artifact_dir` 覆盖）。
- **失败关闭**：配置了命令但缺少某个必需维度的命令/工作区不可用/报告无法写入 → 直接以
  `evaluation_unavailable` 失败；实测命令失败或产物缺失 → 通过 `REVISION_REQUIRED` 把失败维度、
  命令退出码、日志与产物要求反馈给 Worker 重做多轮；达到最大轮数仍失败 → `evaluation_failed`。
  未配置命令时若请求或界面勾选 `require_product_evidence`，同样失败关闭而不是跳过验收。
- Reviewer 使用**独立 Reviewer 会话**（不复用 Planner/Worker 上下文），禁止显式指定
  `Reviewer == Planner`；自动选择优先第三个独立 Agent，仅有两个 Agent 时回退到 Planner 的模型配置
  但建立隔离的 `:reviewer` 会话。Reviewer 会收到协调器实测报告；`approved` 的 `evidence` 必须
  引用报告中的验收维度 ID、命令 ID、产物路径或哈希，否则协调器拒绝批准
  （`review_evidence_uncited`），不能把“测试通过/代码变了”当作产品通过。
- 界面新增「要求产品实测验收」勾选与「产品实测验收」证据面板；`/api/runs` 接收
  `require_product_evidence`，CLI `run --require-product-evidence` 使用同一失败关闭语义。
- 计划、讨论与 Worker 提示词已允许并鼓励用项目已有 smoke/capture/visual:diff/bench 或无头
  浏览器/CDP 获取截图、输入轨迹、控制台与性能证据；仍禁止打开需要人工交互的长驻 GUI 或
  留下未清理的服务。讨论阶段新增产品体验/宏观设计质疑与真实运行验收要求，避免只做局部优化。
- 配置示例见 `config.example.yaml` 的 `evaluation` 段；项目没有产品命令时保留 `commands: []`
  即不启用产品实测门禁，但 Planner/Reviewer 仍会收到对应项目类型的验收维度指引。

### 3.5 安全、证据与持久化加固（0.35.0，P0/P1）

- **OpenCode 命令白名单**（`adapters/opencode_permissions.py`）：自动放行不再用前缀匹配，
  改为 `shlex.split` 后按（可执行文件、子命令）精确判定；禁止 `; & | \` > < $` 与换行等 shell
  元字符；`python -m` 仅允许 pytest/unittest/py_compile/compileall/mypy 且拒绝 `-c/eval`；
  `npm test` / `npm run test|lint|build|typecheck` 校验参数不含危险 flag/脚本路径；`node` 仅
  `--test/--check` 且不接受额外选项；`git` 仅只读子命令并屏蔽 `--ext-diff/--output` 等。
  `deny` 规则在 evaluate 权限前硬拦截，`full` 自治也不能绕过 delete/execute deny；
  `read/list/glob/grep` 的 patterns 为空时改为 `ask` 而非自动 allow。
- **评估器沙箱与进程树**：`evaluation.py` 的产物匹配解析后强制落在工作区或评估输出目录内
  （拒绝绝对路径越界、`../` 逃逸和指向外部的 symlink）；实测命令在独立进程组/新会话运行，
  超时或取消时 POSIX `killpg`、Windows `taskkill /T /F` 杀整棵子进程树。
- **Web 安全边界**：所有 POST/PUT/DELETE/PATCH 要求 `Content-Type: application/json`，
  若带 `Origin/Referer` 必须匹配当前 Host 或回环白名单；Host 仅允许回环地址及显式配置
  （`create_app(allowed_hosts=...)` 或 `AGENTORCHESTRATOR_ALLOWED_HOSTS`，CLI 自动加入 `--host`）。
  非回环部署仍强制 UI token。
- **WorkBuddy 本地锁**：`aclose()` 在非 IDLE 状态保留跨进程锁，隔离/运行状态写入相邻
  `.state.json` 锁元数据（重启可恢复 QUARANTINED/RUNNING）；只在 `recover_reply()` 成功或
  `release_quarantine(force=True)` 后释放。
- **工作区验证**：`capture_workspace` 通过 `asyncio.to_thread` 移出事件循环；git 仓库只对
  `git status --porcelain` 的变更/未跟踪/忽略文件计算内容哈希并纳入 `git diff --cached`，
  非 git 工作区才退回全树指纹；失败原因（`too_many_files`、`scan_timeout`、`file_too_large` 等）
  原样写入错误；`expected_files` 落在 `data/dist/build` 等排除目录时自动放开对应顶层目录。
- **审查与讨论**：Reviewer 可选结构化 `citations`（criterion/command/artifact）逐项严格匹配，
  旧文本 evidence 只能命中产物 SHA-256 前 12 位、报告清单文件名或带 PASS 状态的精确 ID；
  双 Agent 回退显式标记 `reviewer_mode=same_model_isolated_session`，游戏/Web 项目在该模式下
  没有通过的产品实测硬门禁会拒绝批准。讨论未收敛时早退阻断，不再浪费一次契约生成 LLM 调用；
  提示词中的长方案/质疑改为保留头尾、中间标注省略字节数。
- **存储一致性**：SQLite 开启 `PRAGMA foreign_keys=ON`；新增 `Store.patch_run_metadata()`
  在单事务内深合并元数据，`save_workflow()` 与 `finish()` 不再整块覆盖并发字段；
  `update_run()` 的状态/阶段修改统一走 `transition_run()`。
- **启动自愈**：新增 `pending_requests` 表持久化权限审批与提问（含 expires_at/status）；
  服务启动调用 `reconcile_on_startup()`，旧进程遗留挂起请求置为 `expired`，无活跃句柄的
  `running` run 标记 `recovering` 并写入 `recovery_needed` 元数据与审计事件。
- **适配器能力标志**：`AgentAdapter` 声明 `supports_streaming / supports_remote_abort /
  supports_filesystem / supports_read_only_sessions / requires_global_remote_gate /
  max_response_bytes` 并提供 `capabilities()`；讨论会话派生和本地助理全局门优先按能力判断。

讨论记录保存在 workflow 和消息中，每轮 A/B 节点都有持久化检查点；运行详情
「双 Agent 讨论」卡片按状态显示进行中/已收敛/未收敛已阻断/异常终止，并展示当前
轮次、等待角色、最新方案、最新质疑和 ImplementationContract/AnalysisBrief。存在
未确认消息时，继续栏提示先在待处理/隔离消息中恢复，不提供直接继续按钮。

### 4. 原子完成，消除回复丢失窗口

`Store.complete_exchange()` 在**同一个事务**内完成：

1. 插入回复消息；2. 原消息标为 completed；3. 收尾 step；4. 更新 current_turn；
5. 写入 message_completed / step_completed 事件。

任一步失败全部回滚；`resume` 还会修复历史不一致（消息 completed 但回复缺失时
将 step 标为 failed）。

数据归属校验：

- `dedupe_key` 唯一索引为 `(run_id, dedupe_key)`，查询也限定当前 run，
  避免跨 run 命中；
- `complete_exchange()` 校验消息、回复、step、run 的归属一致；
- `release()` 在引擎和数据库两层校验消息必须属于当前 run；
- 终态 run 不允许重试 `FAILED` 消息，必须新建 run。

### 5. WorkBuddy 本地助理：显式远端状态门

```
IDLE → SUBMITTED → RUNNING → IDLE
                       └────> QUARANTINED（超时/断线/取消等待）
```

- 同一 `base_url` 的所有适配器共享一个 `LocalAssistantGate`；
- 同一 `base_url` 还会使用 `lock_file` 跨进程互斥，防止两个协调器同时操作
  同一个本地助理；
- 等待超时**不释放**远端占用，而是进入 `QUARANTINED`，新消息被立即拒绝；
- `restore/recover/release` 状态会持久化到锁文件相邻 `.state.json`，重启后恢复隔离/运行态；
  只有 `recover_reply()` 查到回复或 `release --force` 人工确认才释放跨进程锁；
- `aclose()` 在隔离/运行态不会提前释放 `_file_lock`；
- 跨 run 保护：只要数据库里存在 `workbuddy_local` 的未确认消息，`ask()` 就会拒绝；
- 三种取消语义：`cancel_wait()`（只停本地）、`remote_abort()`（不支持，明确抛错）、
  `cancel()`（保守等于 `cancel_wait()`）。

### 5.1 独立工作区证据与只读保护

协调器在 Worker 前后独立执行工作区快照，并对纳入范围的文件计算 **内容 SHA-256**
（不只是 mtime/size），把“协调器实测工作区”写入 Reviewer 提示词和
`workflow.verification`。这不依赖模型自报的证据：

- git 仓库：使用 `git status --porcelain` + `git diff --cached`，仅对变更/未跟踪/忽略文件
  计算内容指纹（干净仓库不扫全树）；非 git 工作区或 git 不可用：自动切换为文件内容指纹模式
  （`vcs=filesystem`），前后文件树新增/修改/删除同样可判定，`require_code_change` 不需要先
  `git init`。快照采集在 `asyncio.to_thread` 中执行，不阻塞 FastAPI 事件循环。
- `expected_files` 位于被排除目录（如 `dist/app.js`）时自动放开对应顶层目录，保证交付物变化
  可被检测；快照失败会报告真实的 `too_many_files / scan_timeout / file_too_large` 等原因。

当 OpenCode 执行角色为 `plan`（只读）时：

- 前后快照发生变化 → 运行失败，原因 `read_only_violation`；
- 无法采集快照（缺少工作区、扫描超限、文件树不可读等）→ 运行失败，原因
  `verification_unavailable`（fail-closed，不把“无法验证”当作通过）。

文件树指纹默认排除 `.git`、`data`、`logs`、`.venv`、`node_modules` 等目录
（可通过 `verification.exclude_dirs` 配置，并在 UI 校验信息中展示）；
目录符号链接会以“路径 + readlink 目标”纳入指纹，不跟随读取外部目录。
扫描有文件数/总字节/单文件大小/超时限制（`verification.max_*`、
`scan_timeout`），超限返回 `verification_unavailable`，不会跳过文件后仍宣称通过。
UI 会显示扫描文件数、字节数和耗时。

### 6. 工具权限：token/能力匹配

按 operation 分类，不做子串匹配：

| 工具 | operations | 默认 |
| --- | --- | --- |
| `read_file` | read | allow |
| `spreadsheet.write` | write | ask |
| `thread.create` | write | ask |
| `execute_command` / `Bash` | execute | deny |
| `file.remove` | delete | deny |
| 无法识别 | — | ask |

复合操作取最严格（`read+delete` → deny）；`deny` 优先于 `auto_approve`。

`ask` 在 Web UI 中会挂起并等待人工确认（默认 120 秒，超时拒绝）；CLI 没有交互
通道时按拒绝处理。`auto_approve: true` 只自动选择 `allow_once`，不会自动选择
`allow_always`。配置：

```yaml
permissions:
  allow: [read]
  ask: [write, test, network]
  deny: [execute, delete, install]
```

### 7. 并发关联

- 本地助理：全局状态门，禁止两个任务同时占用；
- ACP：`send_message → wait_response` 期间持有会话锁，第二条 prompt 直接报错，
  避免 `agent_message_chunk` 关联到错误轮次；
- OpenCode v2 恢复：仅当"基线之后恰好一条 assistant 消息"时才恢复，多候选
  一律返回 `None` 保留 UNKNOWN。

## 接入 OpenCode

OpenCode 的会话绑定一个工作目录：优先使用界面/`opencode_directory`，其次
`config.yaml` 的 `agents.opencode.directory`，最后才是 OpenCode 服务端默认目录。
WorkBuddy 只做方案与审查，不接触文件；**实际检查/修改哪个仓库由该目录决定**，
建议显式填绝对路径（例如 `F:/PyProjects/conversation_AS`）。

执行角色决定权限边界：`plan` 为只读检查，`build` 可修改甚至提交代码。
自然语言里的“只读/不要修改”只是提示，不是权限控制；检查代码请使用 `plan`。

```powershell
$env:OPENCODE_SERVER_PASSWORD = "your-strong-password"
opencode serve --hostname 127.0.0.1 --port 4096

Copy-Item config.example.yaml config.yaml
python -m agentorchestrator --config config.yaml health
python -m agentorchestrator --config config.yaml send --agent opencode --text "介绍这个仓库"
```

已核对本机 OpenCode 1.19.0 的接口（以 `/doc` OpenAPI 为准）：

| 用途 | legacy（默认） | v2 |
| --- | --- | --- |
| 创建会话 | `POST /session` | `POST /api/session` |
| 异步发送 | `POST /session/{id}/prompt_async` | `POST /api/session/{id}/prompt` |
| 同步发送 | `POST /session/{id}/message` | — |
| 查询消息 | `GET /session/{id}/message` | `GET /api/session/{id}/message` |
| 等待空闲 | 轮询 | `POST /api/session/{id}/wait` |
| 中止 | `POST /session/{id}/abort` | `POST /api/session/{id}/interrupt` |
| 待处理权限 | `GET /permission?directory=...` | `GET /api/permission/request` |
| 回复权限 | `POST /permission/{id}/reply` | `POST /api/session/{id}/permission/{id}/reply` |

### OpenCode 工作区外权限

OpenCode 对工作区外路径会生成 `external_directory` 权限请求。协调器会在等待
响应期间轮询当前 session 的权限列表，并沿 `parentID` 同时处理主会话派生的
`task` 子代理权限；不会处理其他 run 的子会话。

- 工作区、系统临时目录和 `opencode.external_directory_allow` 中的路径自动放行
  （回复 `once`，不持久化）；
- Web UI 启动表单可直接填写「额外允许的外部目录（每行一个）」，会随 run 保存并
  在「继续此任务」时复用；输入内容用浏览器 `localStorage` 记住；
- 其他外部路径在 Web UI 弹出确认：允许一次 / 始终允许该路径 / 拒绝；
- 无 UI（CLI）或超时未确认时按拒绝处理；
- `read/list/glob/grep` 在允许目录内自动放行；`bash/execute` 等按现有权限策略
  进入 UI 确认或拒绝。

```yaml
opencode:
  external_directory_allow:
    - D:/scratch
```

### 交付物与继承

每个 run 结束会生成两份 md。指定了工作区时，交付物写入用户工程目录：

```text
<workspace>/.conversation_as/<run_id>.md        # 内部报告
<workspace>/.conversation_as/<run_id>.user.md   # 用户交付摘要
```

未指定工作区（或工作区目录不存在）时，回退到：

```text
data/deliverables/<workspace-hash>/<run_id>.md
data/deliverables/<workspace-hash>/<run_id>.user.md
```

`.conversation_as` 默认从工作区校验快照中排除，避免运行报告被当作源码变更；
旧版本保存在 `data/deliverables/` 的交付物仍可通过 `run.metadata` 路径读取和继承。

- 用户摘要只包含目标、结论/要点/建议；UI 的「用户交付摘要」显示这份内容。
- 内部报告包含方案/契约、执行明细、审查、证据和工作区验证；路径记录在
  `run.metadata.deliverable_path`。
- 用户摘要路径记录在 `run.metadata.user_deliverable_path`。
- 页面加载后自动选中最新 run；避免刷新后停留在旧交付物；
- 继承时只读取用户摘要，避免把完整内部报告（约 12KB）注入下一轮讨论导致模型输出过大。

启动表单可勾选「继承同工作区上一次的用户交付摘要」：

- 默认关闭；
- 优先读取同工作区最近一个 run 的 `<run_id>.user.md` 用户摘要（约 1–2KB）；
- 不注入完整内部报告；仅当旧 run 没有用户摘要时，才回退读取截断到 4000 字符的旧报告；
- 截断后注入 Planner / Worker / Reviewer 的提示词；
- 不继承完整聊天记录、旧 session 或未写入 md 的推理；
- 继承来源记录为 `inherited_from_run_id` / `inherited_deliverable_path`。

## 接入 WorkBuddy

### 个人开发者：桌面端本地 IPC（实验性，无需 OAuth）

个人账号无法申请硬件接入的 `user.localassistant.*` Scope。作为替代，
`workbuddy_ipc` 通过 WorkBuddy 桌面端自带的本地 IPC（`wbipc`）调用内置
`POST /v2/chat/completions`，复用桌面端登录态，不需要企业认证。

```yaml
agents:
  workbuddy:
    type: workbuddy_ipc
    model: auto
```

Web UI 的「WorkBuddy 模型（Planner / Reviewer）」会读取桌面端
`/v2/enterprises/personal/models` 的 CLI 模型列表，并按 run 选择；未选择时使用
配置中的 `model`（默认 `auto`）。模型列表与桌面端登录账号/版本相关。

WorkBuddy IPC 有约 640 KB 的单次响应 inline 限制。适配器会：

- 请求体默认携带输出预算 `max_tokens: 2048` 与 `reasoning_effort: low`，
  从源头限制模型输出和 SSE 响应体积，避免长讨论时生成 >640KB 的响应；
- 当前 WorkBuddy 宿主只开放 `http.fetch`（没有分块/流式 pipe），一次返回完整
  SSE 的 640KB inline 硬限制仍由 WorkBuddy 侧决定；本适配器通过递减输出预算与
  有界重试降低失败概率，长期替代方案是官方 ACP 等真正可流式读取的通道；
- 超过 `max_history_chars` 时压缩最旧历史；
- 上次响应接近限制时，下一次请求自动附加“精简输出”约束；
- 捕获 `E_PAYLOAD_TOO_LARGE` 后执行有上限的递减重试：`retry_max_tokens` 默认
  `[1024, 512, 256]`（加首次请求最多 4 次尝试），每次进一步压缩历史/输出要求并
  保持 `reasoning_effort: low`；
- 每次尝试记录诊断信息（agent、session、attempt、max_tokens、reasoning_effort、
  输入字符/字节、响应字节、结果），写入日志并保存在回复消息的
  `metadata.adapter.workbuddy_diagnostics`；失败消息的
  `metadata.error_payload.diagnostics` 也会持久化，并可在 UI「消息」页展开
  「适配器诊断」查看逐次尝试；
- 输入字节预算：当前任务消息限制 `max_task_bytes=32768`，历史 + 当前任务总量限制
  `max_input_bytes=65536`；压缩指令的输出限制文本也计入最终字节预算，不会被截断；
  默认 `reject_task_truncation=true`，当前任务超限时明确拒绝发送而不是静默截断；
  设为 `false` 时保留首尾截断并在消息诊断中显示 `task_truncated` 告警；
- 全部 IPC 重试耗尽后，如配置了 `fallback_acp`（`workbuddy_acp`），自动切换到
  ACP SSE 长响应通道；首次切换时把已有 IPC 对话历史作为上下文同步到首条 ACP
  请求，之后该 session 固定走同一 ACP 会话，不再来回切换造成双上下文；每个 IPC
  session 使用独立 ACP 适配器实例；
- ACP 创建会话、提交消息、等待响应任一阶段失败都保留前序 IPC 诊断且不改变
  AdapterTimeout/AdapterUncertain 等异常分类；UNKNOWN 消息会保留 ref 中的
  `task_id/rpc_id/acp_session_id`，新适配器可通过控制面重新获取 link/token、
  重连原任务并按 ACP task/rpc 引用恢复等待；
- 输入字节预算在首次请求前按所有重试级别的最大压缩指令预留一致空间，避免同一
  任务首次可通过、重试时却因附加指令被拒绝；
- 响应软限制使用 UTF-8 字节数，同时统计 `content` 与 `reasoning`；默认
  `response_soft_limit_bytes=262144`，远低于 640KB 硬限制；
- 所有 Planner/Reviewer/讨论调用都在适配器层统一获得上述保护，不再只覆盖契约生成；
- 讨论契约仍然超限时，使用讨论摘要生成降级的 ImplementationContract/AnalysisBrief，
  继续执行；
- 解析 SSE 的 `finish_reason` 与 `completion_tokens`：发现 `length`/达到预算的
  截断回复时不再当作成功交给 Planner/Reviewer；配置了 `fallback_acp` 时自动切换
  ACP 长响应通道；未配置 ACP 时默认启用**分片续写**：以
  `continuation_max_tokens=1024` 从断点续写，默认最多
  `max_truncation_continuations=8` 段（可配置到 10）并拼接完整回复；全部片段
  仍截断则明确失败；可用 `continue_on_truncation=false` 关闭续写并要求显式失败；
- 所有重试仍失败时明确报错（包含尝试次数、预算序列、最后错误与诊断），不静默丢失；
- 交付物 md 超过 120,000 字符时拆分到同目录的 `<run_id>.parts/part-NN.md`，主文件保留
  头部和分片链接。

```powershell
# WorkBuddy 桌面端保持运行并已登录
python -m agentorchestrator health
python -m agentorchestrator send --agent workbuddy --text "只回复 OK"
python -m agentorchestrator run --goal "..." --planner workbuddy --worker opencode
```

注意：内部接口、无兼容性承诺；只有 chat 能力，没有桌面端工具/文件能力；
详见 [docs/WORKBUDDY_IPC.md](docs/WORKBUDDY_IPC.md)。

### 官方 OAuth 2.1（需企业认证）

```powershell
python -m agentorchestrator auth url
# 浏览器授权后，从回调地址同时复制 code 与 state
python -m agentorchestrator auth exchange <code> --state <state>
python -m agentorchestrator auth status
```

`auth url` 会把 state 写入本地（10 分钟有效）；`auth exchange` 校验通过后才会
交换 token，缺失或不匹配会直接拒绝，防止 CSRF/复制错误。

token 保存在 `data/workbuddy_token.json`（已 gitignore），过期自动刷新。

### 本地助理

```powershell
python -m agentorchestrator send --agent workbuddy --text "帮我查一下今天的日程"
```

### 云端任务 ACP（可选）

```powershell
python -m agentorchestrator send --agent workbuddy_acp --text "分析这个项目的风险"
```

`POST /openapi/v2/tasks` → 轮询 `link/token` → SSE（`Acp-Connection-Id`）→
`initialize` / `session/load` / `session/prompt`。限制：单连接、单活动 prompt、
重启后无法恢复历史轮次。

## 常用命令

> 全局参数（`--config` / `--log-level`）需放在子命令之前。

```powershell
python -m agentorchestrator agents
python -m agentorchestrator health
python -m agentorchestrator send --agent workbuddy --text "..."
python -m agentorchestrator chat
python -m agentorchestrator run --goal "审查特征工程模块" --max-rounds 2
python -m agentorchestrator transcript [--run-id <id>]
python -m agentorchestrator events --run-id <id>
python -m agentorchestrator pending [--provider workbuddy_local]
python -m agentorchestrator resume --run-id <id> [--resend-unstarted]
python -m agentorchestrator release --run-id <id> --message-id <id> [--force]
```

## 设计要点

- **适配器隔离**：工作流只依赖 `AgentAdapter`（`health_check / create_session /
  send_message / wait_response / recover_reply / cancel / cancel_wait /
  remote_abort`）。
- **三 ID 分离**：`run_id`、`provider_session_id`、`message_id` 严格区分。
- **Outbox 式记录**：先写 `created`，发送前 `sending`，服务端接受后
  `acknowledged`，完成才 `completed`；超时/断线保留 `unknown`。
- **幂等**：`dedupe_key` 唯一索引；`FAILED` 可安全重试，`UNKNOWN` 必须核对或人工释放。
- **可扩展**：新增智能体只需实现 `AgentAdapter` 并在
  `agentorchestrator/adapters/__init__.py` 注册。

## 目录

```
agentorchestrator/
├── adapters/            # base / opencode / workbuddy_local / workbuddy_acp / workbuddy_ipc / mock
├── api/                 # FastAPI + 单页 Web UI（server.py / static/index.html）
├── messaging/schema.py  # Message / Run / Step / RunEvent / 迁移表
├── storage/database.py  # SQLite（WAL、迁移兼容、事务化完成）
├── orchestrator/engine.py
├── review.py            # 结构化审查协议
├── evaluation.py        # 项目类型评估器、真实命令实测、产物哈希与证据报告
├── auth.py              # WorkBuddy OAuth 2.1
├── sse.py
├── config.py
└── cli.py
docs/USER_GUIDE.md
docs/WORKBUDDY_IPC.md
tests/                   # 单元 + 产品实测门禁 + fake server + 故障注入 + API/UI
```

## 继续上次任务（工作流检查点）

每次运行在 `run.metadata.workflow` 保存检查点：`stage`（plan/work/review）、
`round`、`plan`、`work`、`issues`、审查结果。

- 失败在 Worker：`stage=work`，已完成的 Plan 不重跑；
- 失败在 Reviewer：`stage=review`，Worker 结果不重跑，只重跑审查；
- 界面点击 **「继续此任务」** 会创建一个新 run（`parent_run_id`），
  从检查点继续，原 run 保持原状态（不会原地重开终态 run）；
- 若 Worker 结果未知（`stage=work` 且无 `work`），继续前需要确认
  `retry_unknown`，因为节点可能已经执行；
- 旧 run 没有检查点时，会从消息中推导 checkpoint。

API：`POST /api/runs/{run_id}/continue`。`resume` 仍只负责消息级恢复。

## 测试

```powershell
python -m pytest
```

测试不需要真实凭据，覆盖：结构化审查拒批（缺 evidence/低置信度/高危 finding）、
产品实测评估器（真实命令/失败/超时/缺失或过期产物/失败关闭/产物哈希与清单）、
实测失败回到 Worker 修订、Reviewer 独立会话与证据引用门禁、产品讨论/视觉实测提示词、
权限误分类（`spreadsheet.write`、`thread.create`）、超时后隔离与恢复、
UNKNOWN 不重发、完成事务回滚、终态不可逆、跨 run dedupe/release 隔离、
OAuth state 校验、UI Basic Auth、ACP 并发 prompt、OpenCode v2 多候选恢复等。

## 已知边界（当前版本）

- Planner/Reviewer（WorkBuddy）没有文件系统访问能力，可能误判仓库现状；
  Planner 也可能把“读取 README 第一行”误解成“重写 README”。
- Reviewer 会拿到协调器独立采集的 git HEAD/status/diff 快照和产品实测评估报告（退出码、
  日志、产物路径/SHA-256/新鲜度、验收维度通过状态），并由协调器强制校验引用与通过状态；
  但评估器只验证配置的真实命令与产物契约，不能自动判断截图的审美质量或“是否好玩”。
  游戏/UI 项目应配置 `visual:diff`、`capture`、`bench` 等阈值检查作为 `evaluation.commands`，
  并保留人工试玩验收；未配置实测命令的任务不会自动获得产品实测证据。
- 只读任务依赖 OpenCode `plan` + 工作区快照；git 仓库使用 git + 文件内容指纹，
  非 git 工作区自动使用文件内容指纹模式，不会因缺少 `.git` 被判为无法验证。
  忽略目录（如 `data`、`node_modules`、`.conversation_as`）不在文件树指纹范围内。
- 继续任务会创建新 run，不会原地重开已失败的 terminal run；若要“同 run 续跑”
  需要进一步放宽状态机，当前不做。父 run 有未确认消息时必须先做消息级恢复/释放，
  不能直接创建子 run 重发；讨论检查点会复用已恢复回复。
- 生成类任务可能已经写出文件，但仍在跑验证命令；等待超时会标记 UNKNOWN，但不会
  自动中止远端任务。先检查工作目录和时间戳，再用「继续等待」或「核对恢复」；只有
  用户明确选择「中止远端」时才调用远端 abort。
- OpenCode 等待分为总超时（默认 3600s）、HTTP 请求上限（默认 30s）、可选中止上限
  （默认 8s）和可选无活动检测（默认关闭）。有运行中工具时不会触发无活动检测；长
  命令可正常执行。Worker 提示词允许在合理限时内运行构建/测试、smoke/capture/bench 与
  无头浏览器/CDP 采集截图/复盘证据，并要求保存日志、检查退出码与清理进程；只禁止打开
  需要人工交互的 GUI、常驻服务、交互式程序或文件监视器。

## 后续（阶段三）

1. 工作流 YAML 化（检查点续跑已支持，当前仍是固定 分析→执行→审查 流程）。
2. 跨进程互斥（文件锁）与持久化任务队列。
3. 角色与品牌解耦、第三/第四个智能体、并行执行（代码写入保持单写者）。

## License

MIT，见 [LICENSE](LICENSE)。

真实接口兼容性记录见 [docs/INTEGRATION_LOG.md](docs/INTEGRATION_LOG.md)。
