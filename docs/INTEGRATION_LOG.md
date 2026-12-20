# 真实接口兼容性记录

本文件记录在真实本机环境做过的接口验证，而不是仅凭文档或 mock 推断。
每次升级 OpenCode / WorkBuddy 后建议按本清单重跑并更新日期。

## 环境

| 项 | 值 |
| --- | --- |
| 日期 | 2026-11-23 / 2026-11-27 |
| OS | Windows 11 |
| Python | 3.12.7 |
| OpenCode | 1.19.0 |
| WorkBuddy Desktop | 2.165.0 |
| 模型 | `opencode-go/deepseek-v4.1-flash` |
| 协调器 | conversation_AS 0.6.x ~ 0.33.1 |

## OpenCode

已验证：

- `GET /path`、`GET /config/providers`、`GET /api/provider`；
- legacy：`POST /session`、`POST /session/{id}/prompt_async`、
  `GET /session/{id}/message`、`POST /session/{id}/abort`；
- v2：`POST /api/session`、`POST /api/session/{id}/prompt`、
  `POST /api/session/{id}/wait`、`GET /api/session/{id}/message`；
- Basic Auth：用户名 `opencode`、密码来自 `OPENCODE_SERVER_PASSWORD`；
- 真实检查任务：OpenCode `plan` 在工作目录内读取 9 个 `.py` 文件、执行
  pyflakes/AST，审查通过；
- 真实生成任务：OpenCode `build` 生成 `index.html`（Three.js，26 KB），
  `node --check` 通过；
- 超时场景：Worker 在写出文件后卡在验证命令，协调器 300s 超时并中止会话；
  随后将默认超时提高到 600s。（0.11.0 起改为超时只停止本地等待、不自动 abort，
  默认单次响应 3600s；HTTP 轮询/取消有独立上限。）

未验证/不可用：

- 不同 OpenCode 版本间的兼容性；
- 未经协调器直接运行 `opencode serve` 的密码轮换场景。

## WorkBuddy

### 桌面端本地 IPC（当前默认）

已验证：

- 发现文件 `~/.workbuddy/wbipc/endpoint.json`；
- `workbuddy_ipc.connect(client_kind="skill")`；
- pipe `wb.request` → `http.fetch` → `POST /v2/chat/completions`（SSE）；
- 真实 Planner/Reviewer 调用，返回结构化审查 JSON；
- `WorkBuddy × OpenCode` 完整流程：分析 → 执行 → 审查并 approved；
- 超时/隔离与恢复逻辑（fake server + 真实 IPC 健康检查）。

限制：

- 内部接口，无版本兼容承诺；
- 只有 chat 能力，没有桌面端工具/文件权限；
- 无历史轮次关联，重启后不能恢复 IPC 轮次；
- 不纳入与 OpenCode 同等级的故障恢复保证。

## 权限交互与取消（0.9.0）

- `ask` 权限通过 Web UI 的 `/api/permissions` 挂起确认，120 秒超时拒绝；
- `auto_approve` 只选择 `allow_once`；
- 取消运行会尝试 OpenCode abort / ACP session/cancel，并把 run 标记 `cancelled`；
- 只读验证增加文件内容 SHA-256、符号链接目标、扫描限制与统计；非 git 工作区
  或扫描超限返回 `verification_unavailable` 并停止只读运行。
- ACP 不确定提交进入 QUARANTINED，保持会话锁，禁止后续 prompt 覆盖流式消息归属。
- OpenCode 等待增加无进展超时，错误中显示最近工具/命令；执行提示词禁止截图、
  浏览器/GUI 等易挂起操作。
- 0.11.0：拆分 Agent 响应超时与 HTTP 请求/取消超时；超时不再自动中止远端，
  UNKNOWN 消息可继续等待原任务、核对恢复或明确中止；无活动检测只在没有运行中工具时
  生效且默认关闭；WorkBuddy ACP 记录 chunk/工具活动并采用同样的超时语义。
- 0.12.0：接入 OpenCode 权限桥。轮询 `/permission?directory=...`，工作区和系统临时
  目录的 `external_directory` 自动回复 `once`；其他外部路径走 Web UI 确认；无 UI 或
  超时按拒绝处理。修复外部临时目录读写请求一直挂起的问题。
- 0.12.1：修正 `start.bat` 顺序。即使 UI 已在 8765 运行，双击脚本也会先检查并启动
  4097 的 OpenCode，再打开页面；同时修正连接错误里硬编码的 4096 提示。
- 0.13.0：Web UI 增加「额外允许的外部目录」；随 run 保存、继续任务时复用，并用
  `localStorage` 记住。后端通过 `StartRunRequest.external_directory_allow` 注入
  OpenCode 权限白名单。
- 0.13.1：修复 OpenCode 401。`start.bat` 在 4097 已运行时不再用外部环境变量覆盖
  `data/opencode-password.txt`，并校验 4097 健康状态；密码不一致时提示重启
  OpenCode 窗口/UI。
- 0.14.0：增加 md 交付物与继承。每次 run 结束生成
  `data/deliverables/<workspace-hash>/<run_id>.md`；启动时可选择继承同工作区上一次
  交付物，并把内容注入 Planner/Worker/Reviewer。继承只限 md，不共享完整对话。
- 0.14.1：OpenCode 权限桥覆盖 `task` 子代理。通过 `/session/{id}` 的 parentID
  判断子会话归属，只处理当前 run 的会话；避免子代理访问外部目录时权限无人处理，
  主任务一直等到 3600s 超时。
- 0.15.0：增加 WorkBuddy 模型选择。读取桌面端
  `/v2/enterprises/personal/models` 的 CLI 模型列表，前端按 run 选择 Planner/
  Reviewer 模型；写入 run 元数据，继续任务时复用。
- 0.15.1：加强目标对齐。Planner 不得把实现/新建/修复任务降级为文档复核；
  Reviewer 会收到用户原始目标，目标要求改代码但零源码改动时必须 blocked/revision。
- 0.16.0：新增双 Agent 讨论阶段。WorkBuddy 提出/修订方案，独立 OpenCode 只读会话
  质疑；支持最少/最多讨论轮数、共识标记和 ImplementationContract。讨论完成后才
  进入 build 实施；UI 默认 build，并修复 Windows/POSIX 外部路径识别。
- 0.17.0：增加自治级别（supervised/workspace/full）、独立验收（必须代码改动/
  预期文件）和讨论卡片；workspace 对白名单测试命令自动放行，危险操作仍审批。
- 0.18.0：增加 OpenCode question 桥。默认按推荐选项自动回答；也可选择页面人工
  作答或拒绝提问，避免 Worker 卡在 question 工具直到超时。
- 0.18.1：WorkBuddy IPC 长响应保护。超过字符预算压缩历史；接近 640KB inline
  限制时要求精简；`E_PAYLOAD_TOO_LARGE` 自动压缩上下文重试。超长交付物
  （>120,000 字符）拆分为 `<run_id>.parts/part-NN.md`。
- 0.18.2：契约响应仍超限时使用讨论摘要生成降级 ImplementationContract，
  避免讨论完成后因 WorkBuddy 输出上限直接失败；记录 `contract_fallback`。
- 0.18.3：讨论未收敛时直接 blocked（`discussion_not_converged`），不启动 Worker；
  收敛契约统一写入 `CONSENSUS: YES`，避免 Worker 依据 `NO` 自行停摆。
- 0.18.4：页面加载后自动打开最新 run 的交付物，避免刷新后停留在旧运行。
- 0.19.0：拆分用户交付摘要与内部报告。`<run_id>.user.md` 只放结论/要点/建议，
  `<run_id>.md` 保留方案/契约/审查/证据；Reviewer 可输出 `user_summary`，UI 优先展示
  用户摘要并自动打开最新 run。
- 0.19.1：前端校验 plan 只读与“必须产生代码改动”冲突，避免提交必然 acceptance_failed
  的任务。
- 0.19.2：plan + 不要求代码改动自动进入分析模式；Planner/Worker/Reviewer 使用分析
  提示词，输出改进要点清单，不再把“先列要点”误当作实施契约。
- 0.20.0：分析模式支持双 Agent 讨论，生成 `AnalysisBrief` 而非实施契约；新增
  `min_rounds`「最少审查轮数」，首轮 approved 后仍可强制复核，适合系统级审查。
- 0.21.0：收紧双 Agent 讨论可靠性：只解析最后一个非空行的 `CONSENSUS: YES/NO`
  并忽略正文中的同名文本；讨论开启但无独立 Discussant 时明确拒绝而非静默跳过；
  最终契约提示显式纳入 Agent A 最终方案与 Agent B 最后一轮质疑/确认；讨论按节点
  持久化 `pending_proposal/rounds/history/awaiting/contract`，可从检查点继续；修复
  UI 重复 ID；校验讨论轮数且不再静默调整。
- 0.22.0：打通讨论检查点与消息级恢复：讨论请求发出前持久化
  `pending_kind/pending_agent/pending_message_id/pending_round`；`/continue` 在父
  run 有未确认消息时返回 409，不创建子 run；`/resume` 和 `/wait` 恢复讨论回复后
  回填 workflow；恢复出 COMPLETED 回复时直接复用而不重发，UNKNOWN/ACKNOWLEDGED
  继续阻断，FAILED/CANCELLED 才安全重试；UI 按 `discussion.status` 显示讨论状态并
  展示当前轮次、等待角色、最新方案/质疑与契约，仍有未确认消息时禁用继续按钮。
- 0.23.0：统一恢复适配器构建 `build_run_adapters()`，按 run 元数据恢复 OpenCode
  模型、工作目录、执行角色、自治权限、提问策略、WorkBuddy 模型和外部目录，并重建
  动态 Discussant；`/resume`、`/wait`、`/release`、`/abort` 和 CLI `resume`/`release`
  统一使用该逻辑，无法重建原 Discussant 时明确拒绝；讨论检查点引用消息缺失时
  改为 fail-closed，禁止自动重新提交。
- 0.24.0：交付物改写到用户工程目录 `<workspace>/.conversation_as/`（内部报告、
  用户摘要与分片），未指定工作区时回退 `data/deliverables/`；`.conversation_as`
  默认从工作区验证快照排除；旧交付物路径仍可读取和继承。
- 0.25.0：工作区校验支持非 git 工程：git 不可用或目录不是仓库时自动切换文件内容
  指纹模式（`vcs=filesystem`），仍可独立判定 `require_code_change` 与只读违规；
  UI/Reviewer/交付物显示校验模式与指纹；只有缺少工作区或扫描失败才
  `verification_unavailable`。
- 0.26.0：继承交付物改为优先读取上一次的 `<run_id>.user.md` 用户摘要（约 1–2KB），
  不再注入完整内部报告；旧 run 缺少用户摘要时最多回退读取 4000 字符旧报告，降低
  长 Prompt 触发 WorkBuddy 超长响应的风险。
- 0.27.0：从源头治理 WorkBuddy IPC `E_PAYLOAD_TOO_LARGE`（response 640KB）：
  请求默认携带 `max_tokens=2048`、`reasoning_effort=low`；遇到超限自动压缩上下文
  并把 `max_tokens` 收紧到 `compact_max_tokens=1024` 再重试；配置项可在
  `workbuddy_ipc` 段覆盖。
- 0.28.0：WorkBuddy 超限保护升级为统一的有界重试：`retry_max_tokens` 默认
  `[1024, 512, 256]`（最多 4 次尝试），逐次加强压缩与输出限制；响应软限制改为
  UTF-8 字节数并同时计入 reasoning，默认 262144 bytes；记录逐次诊断并保存到
  回复消息 `metadata.adapter.workbuddy_diagnostics`；所有调用统一受保护。
- 0.29.0：补齐真实 `WbipcError → _map_wbipc_error → _invoke → send_message`
  链路测试；消息页展示「适配器诊断」；新增输入字节预算 `max_task_bytes=32768` /
  `max_input_bytes=65536`；文档明确当前 IPC 宿主无流式接口，长响应可切换已有
  `workbuddy_acp` 适配器。
- 0.30.0：输入字节预算在压缩指令追加后统一结算并预留指令空间；默认拒绝静默
  任务截断（可配置/可告警）；混合异常保留全部前置诊断且不改变异常分类；UI 展示
  截断告警与 ACP 回退提示；新增可选 `fallback_acp`，IPC 全部重试耗尽后自动切换
  ACP 长响应通道，并补充对应测试与 UI 诊断集成测试。
- 0.31.0：修复 ACP 回退会话生命周期：`_mark_unknown` 读取数据库最新 metadata，
  不再覆盖 `ref` 恢复信息；ACP 保存 task/rpc/session 引用并支持新适配器重连原任务；
  session 首次切换 ACP 后固定使用 ACP 且每个 session 独立 ACP 适配器；ACP 创建/
  提交/等待失败保留 IPC 诊断与异常分类；输入预算按最高压缩级别一次性预留；
  新增真实 ACP 回退、多消息固定通道与重启恢复测试。
- 0.31.1：首次从 IPC 切换到 ACP 时，将已有 IPC 历史对话作为上下文合并进首条 ACP
  请求；后续消息固定在 ACP 会话中发送，不重复注入历史。
- 0.32.0：检测 WorkBuddy IPC 截断回复（`finish_reason=length` 或
  `completion_tokens` 达到 `max_tokens`）；截断时不作为成功结果继续讨论，配置
  `fallback_acp` 时自动切换 ACP，否则明确报截断错误；修复 `discussion_not_converged`
  由 Planner 输出被 1024 tokens 预算截断引起的空转。
- 0.33.0：无 ACP 权限时的 IPC 长回复方案：截断后自动“从断点续写”多段
  （`continue_on_truncation=true`，每段默认 1024 tokens，最多 4 段）并拼接成
  完整回复；续写片段仍超限时降低预算重试，全部片段仍截断则明确失败；续写过程
  记录在诊断中。
- 0.33.1：将默认最大续写段数提高到 8（可配置到 10），修复较长 Planner 方案在
  第 4 段续写后仍未完成导致的 `WorkBuddy 回复多段续写后仍被截断` 失败。

### 官方 OAuth 本地助理 / 云端 ACP

未做真实接口验证：个人开发者在开放平台无法申请硬件接入 Scope
（`user.localassistant.*` / `user.task.*`），需要企业认证。
对应适配器由 mock/fake server 测试覆盖，保留给有企业资质的环境。

## 手工回归清单

升级后至少执行：

```powershell
python -m pytest
python -m agentorchestrator --config config.yaml health
python -m agentorchestrator --config config.yaml send --agent opencode --text "只回复 OK"
python -m agentorchestrator --config config.yaml send --agent workbuddy --text "只回复 OK"
```

再做一次只读检查任务（`plan` + 指定目录），确认：

1. OpenCode 会话 `directory` 为目标项目；
2. 执行结果包含真实文件/命令证据；
3. 工作区 git 状态未变化；
4. 审查返回结构化 JSON 并通过。

再做一次生成任务（`build`），确认超时、产物和继续任务按钮行为。
