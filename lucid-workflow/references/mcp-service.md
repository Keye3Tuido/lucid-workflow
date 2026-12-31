# 默认推荐的 MCP 协调服务

## 当前状态

新项目和明确迁移的项目默认推荐使用 MCP。Lucid Workflow 已包含单实例 MCP 协调服务，提供真实 Streamable HTTP 工具、项目外事务状态、多 Agent 原子认领、租约接管和按会话隔离的问答。既有 CLI 项目保持原状，不自动迁移。

安装结果的 `connections` 列出各宿主的注册情况。请在新会话检查工具可用性，用户级注册本身不授予开发写入权限。

## 架构

```text
Agent A／B／C → MCP → 用户级单实例服务 → 项目外 SQLite、会话状态和事件
```

请求显式携带项目、会话和执行者身份，不依赖 MCP 连接保存业务会话。协调服务由宿主或系统服务管理；模型不负责启动、保活或重启进程。

## 安装

默认安装入口会安装共享 Skill、准备隔离依赖，并复用或启动单实例服务：

```bash
python3 <解包目录>/lucid-workflow/scripts/coordination/install_mcp.py
```

已有健康实例直接复用；Skill 版本变化时先停止旧实例，再启动同版本新实例。依赖安装、服务状态和虚拟环境均在项目外。

## 开发授权

安装器为检测到的 Codex 和 Claude Code 注册本机 stdio 连接。连接使用服务虚拟环境启动，初始化时核实服务或启动实例，后续请求重新读取本机端口。默认保留审批规则，不安装交付提醒。已有不同连接或已禁用连接时保留原配置，返回 `registered: false`，请人工核对。显式授权遇到此类冲突会报错。

需要自动记录时运行 `lucid-workflow install --enable-development`。只配置一个宿主时，在共享安装目录运行 `python3 scripts/coordination/install_mcp.py --host codex --enable-development`，也可将宿主名改为 `claude-code`。该选项对所选宿主的所有项目生效。仅在可信环境启用。

- 放行 Lucid 的 `tasks.add/claim/heartbeat/complete/release`、`requirements.upsert`、`knowledge.upsert` 和 `workflow.checkpoint`。Claude Code 另放行 `workflow.bootstrap_readonly`、`knowledge.read`、`forest.validate`、`forest.locate_readonly`、`tasks.list` 和 `requirements.list_readonly`。文件编辑和命令执行仍受宿主审批约束。工具授权按名称生效，`workflow.checkpoint` 也支持带验收依据的任务验收和清理。只希望逐次批准这些操作时，请保留默认审批规则。
- Codex 使用 `~/.codex/config.toml` 和 `hooks.json`，请在 `/hooks` 核对并信任命令。Claude Code 使用 `~/.claude.json` 和 `~/.claude/settings.json`。指定 `CODEX_HOME` 或 `CLAUDE_CONFIG_DIR` 时，在对应自定义目录检测宿主、安装指导文件并注册连接。配置后重启宿主。已配置文档森林的项目在提交提示时收到只读初始化参数。Claude Code 若未检测到当前项目的只读初始化，会在首次 Edit、Write 或 MultiEdit 前暂缓并提示补登记。初始化后立即恢复，若服务离线，首次暂缓满 60 秒后重试仍由宿主审批。首次编辑成功后触发提醒，结束前至多追加一次复核，直接通过 shell 编辑可能漏报。权限不足时请核对交付缺口。
- 撤销时仅删除本次增加的 Codex 工具审批表或 Claude Code 的 `mcp__lucid-workflow__` 授权项，以及指向 `codex_guard.py` 的处理器。普通重装保留已有授权。要断开连接可单独移除对应的 `lucid-workflow` 服务条目。

## 依赖与手动管理

需要 Python 3.10 或更高版本，以及 `scripts/coordination/requirements.txt` 中固定的 `mcp==2.3.0`、`PyYAML==6.0.3`。默认入口会在服务专用虚拟环境安装依赖，不进入项目，也不污染全局 Python。需要分开管理时，仍可使用以下手动步骤。

macOS／Linux 示例：

```bash
SKILL="$HOME/.agents/skills/lucid-workflow"
STATE="$HOME/.local/state/agent-workflow/service"
python3 -m venv "$STATE/venv"
"$STATE/venv/bin/python" -m pip install \
  -r "$SKILL/scripts/coordination/requirements.txt"
```

Windows 使用虚拟环境的 `Scripts/python.exe`，服务状态根目录为 `%LOCALAPPDATA%\agent-workflow\service`。

## 服务生命周期

```bash
# 已健康则复用，不存在或失效才启动
<服务Python> <共享Skill>/scripts/coordination/service_control.py ensure

# 检查真实 MCP 身份、协议和端点
<服务Python> <共享Skill>/scripts/coordination/service_control.py status

# 核验身份后停止当前实例
<服务Python> <共享Skill>/scripts/coordination/service_control.py stop
```

默认状态目录为 `$HOME/.local/state/agent-workflow/service`；Windows 为 `%LOCALAPPDATA%\agent-workflow\service`。可用 `--state-dir` 指定隔离测试目录。

`ensure` 先读取并核验 `endpoint.json`，再使用 MCP 客户端检查协议与服务身份。健康实例直接复用；失效端点会触发有界启动与健康检查。停止前同样核验身份，不因陌生端口或 PID 直接终止进程。

服务进程持有 `service.lock` 的独占锁，直到退出或崩溃。重复或并发启动只能有一个实例监听；客户端退出不会停止服务。系统服务的 KeepAlive／Restart 策略需要在真实安装时另行配置和验收。

## MCP 工具

| 工具组 | 入口与职责 |
| --- | --- |
| 会话与检查点 | `workflow.bootstrap_readonly` 读取要求、任务、开放问题和待落实决定。`workflow.bootstrap` 支持初始化会话要求。`workflow.status` 查询状态。`workflow.bind_project` 合并已知项目别名。`workflow.checkpoint` 保存本轮要求复核结果，复核通过后验收和清理待办 |
| 要求 | `requirements.list_readonly` 查询要求及其版本。`requirements.list`、`requirements.upsert`、`requirements.remove`、`requirements.review`、`requirements.inherit`，复用现有 YAML 校验、锁和审计 |
| 任务 | `tasks.add`、`tasks.claim`、`tasks.claim_next`、`tasks.heartbeat`、`tasks.release`、`tasks.complete`、`tasks.set_blocked`、`tasks.accept`、`tasks.clean_accepted`、`tasks.list` |
| 问题 | `questions.ask`、`questions.answer`、`questions.apply`、`questions.list`。同一会话内同类型和同文本的问题复用原记录 |
| Forest | `forest.locate_readonly` 不使用持久化缓存。`forest.locate` 默认使用缓存。定位会从原文提取限定名中的标识符，显式 `keywords` 优先。默认展开一项，宽泛查询另附最多 9 个 `alternative_paths`。显式 `max_results` 指定展开上限并关闭附加路径。`first_tests` 最多推荐 3 个首轮测试，优先对应文件名，再查唯一匹配的符号。无把握时省略。默认首项给 Python 函数原名与 `definitions` 行段，含装饰器，起止均从 1 开始且包含末行。已扫描的首个测试文件有直接符号引用时，`test_ranges` 最多给两个相关测试行段。解析失败回退到 `lines`。原文包含单一有效相对路径或显式给定单文件锚点，有唯一同名测试时只读该文件正文。显式指定 `max_results` 可恢复扩展扫描。需要完整命中依据、知识路径与行号、其他相关测试、评分和扫描统计时传 `details=true`。`forest.validate` 执行结构检查 |
| 项目知识 | `knowledge.read` 按 ID 读取或按任务搜索，可用 `kind` 限定类型，`knowledge.upsert` 写入项目共享条目。见[项目知识](content-guidance.md#项目知识) |
| 透明审计 | `events.list` 查询协调事件，不重复保存完整验收原话 |

所有工具使用明确的输入、输出类型和结构化结果。任务创建必须有非空 `acceptance_criteria`，完成必须有验证证据，验收必须有明确任务范围和非空验收依据（验证、提交短哈希或用户原话）。

### 只读工具与审批

只读调用通过 MCP 的 `readOnlyHint` 声明。服务适用于支持该协议的客户端，具体是否提示审批由客户端策略决定。查询优先用 `workflow.bootstrap_readonly`、`requirements.list_readonly`、`forest.locate_readonly`，结构检查用 `forest.validate`。待办、问题、事件和状态查询也有只读声明。

尚未初始化的会话，`workflow.bootstrap_readonly` 返回 `requirements: null`，`requirements.list_readonly` 返回 `document: null`，两者的 `revision` 均为 `null`。已有记录损坏、缺失或归属不一致时会报错。登记第一条要求时，`requirements.upsert` 会初始化会话。只需保存新会话的空复核时，可向 `workflow.checkpoint` 提交 `project_root` 和 `requirement_results: []`，服务会初始化会话。验收任务或复核已有会话时，须传当前 `revision`。

已发布的 `workflow.bootstrap`、`requirements.list` 和 `forest.locate` 保留原有初始化、登记和缓存行为。需要利用持久化缓存时，选用 `forest.locate`。

### 项目标识与现有任务

项目以解析后的绝对根目录为规范标识。任务可记录执行者，项目归属与 Agent 无关。只读恢复推荐仅传 `project_root` 和 `session_id`。将响应的 `project` 原样传给任务、问答与交付工具，不要从路径截取目录名。写入式 `workflow.bootstrap` 仍要求传 `project` 和 `project_root`。

为兼容旧调用，只读恢复可以接收与根目录末级同名、没有历史队列且未绑定的短名。该次查询只读取绝对路径对应的项目，不登记别名。若出现 `project_mismatch`，先确认目录和旧队列归属，使用规范路径重试。参数错误不代表服务离线。

如果同一项目过去使用过短名，先核实短名所属项目，再调用 `workflow.bind_project(project_root, legacy_aliases)`。`workflow.bootstrap` 只读取规范根目录或已绑定的别名。绑定事务合并任务、依赖和问答，返回 `relocated_ids`，给旧短名下的记录分配新编号。规范队列原有的编号保留。按旧短名查列表会看到合并后的数据。使用规范根目录与新编号处理已迁移记录。旧版共享问答的回答入口仍支持旧短名和旧编号。旧事件保留原始项目标识。v1.4.2 以原始绝对路径登记的旧队列在绑定前仍按原路径访问，以免混淆重复编号。若旧队列仍有有效认领，则先完成或释放任务再绑定。短名已绑定到其他根目录时，服务拒绝再次绑定。上线迁移前备份状态，并在复制的库上核验编号、任务引用和记录数。

会话恢复和要求列表的 `task_reference_conflicts` 会列出尚未确认归属的旧任务编号及迁移候选。冲突会暂停该会话的交付复核。核对归属后，用 `requirements.upsert` 更新该要求的 `task_ids`。用 `<规范根目录>::TASK-001` 明确选择规范队列的编号，用 `<旧别名>::TASK-001` 明确选择旧队列的编号，服务按迁移映射解析该引用。

### 会话与逐条复核

- 每轮开工前调用 `workflow.bootstrap_readonly(project_root=项目绝对路径, session_id=会话标识)` 获取本会话要求、`revision`、开放问题和已回答待落实的决定。工作结束后使用 `questions.list` 查阅同一会话的历史回答。旧版标为项目共享的问题仍归原会话，其他会话默认看不到。
- `requirements.upsert` 返回 `result.id` 和锁内生成的 `result.revision`。掌握完整要求时可直接用于复核。发生版本冲突时重新读取并核对变化。收到非空 `task_ids` 且未指定 `scope` 时，会使用 `task` 范围。任务要求未填写失效条件时，默认为所有关联任务均已验收或取消后。更新时会保留已有条件，除非调用方提供替换值。
- `questions.ask` 保存当前会话的问题、类型、原因、必要背景和关联的会话要求 ID。`kind="decision"` 需要说明不确定性影响什么。`questions.answer` 和 `questions.apply` 校验会话 ID。升级前创建的项目共享问题仍接受旧式回答参数。客户端重新发现工具后，对会话问题传入其所属 `session_id`。先落实决定，再标记 `applied`。
- 用户明确要求沿用旧记录时，调用 `requirements.inherit(session_id, project_root, source_session_id, source_item_id, user_evidence)`。同一项目的有效要求或已回答问答会在目标会话生成一项要求，附来源会话、原条目编号和用户依据。沿用要求时保留原范围、关联任务与失效条件。复核仍需在目标会话重新做。没有旧编号时，可在原会话查找。迁移过的编号按 `workflow.bind_project` 返回的 `relocated_ids` 查找。
- 交付或提交前调用 `workflow.checkpoint(project, session_id, project_root=…, revision=…, requirement_results=…)`；需要由检查点验收时同时传 `task_ids` 和非空 `user_evidence`，只做交付复核时不传。独立保存复核使用 `requirements.review`，也要传入 `revision`。要求在取证期间增删改过时，服务拒绝旧版本。为每项当前有效要求提交 `requirement_id`、`status` 和实际 `evidence`。`status` 可为 `met`、`not_applicable` 或 `unmet`。后者另填 `reason`。无要求时传空数组。未满足项会被保存，同时阻止本次验收。`tasks.accept` 也需要 `session_id`、`project_root`、`revision`、`requirement_results`，并使用 `evidence`（不是 `user_evidence`），执行相同检查。验收须提供明确的任务范围和非空依据（`tasks.accept` 用 `evidence`，`workflow.checkpoint` 用 `user_evidence`），可写验证、提交短哈希或用户原话。
- 验收任务时，服务同时核对同一项目各会话中仍关联该任务的任务级要求。这些要求须在所属会话复核为 `met`，编号引用也须明确。更改要求后须重新复核。检查只返回被阻止的任务编号，要求正文仍按会话隔离。服务按项目登记会话归属，验收只读取该项目的要求文件。该项目已登记的要求文件缺失或损坏时，须恢复文件后再验收。旧会话在启动时登记。如果旧文件连会话 ID 或项目根目录都无法确认，服务暂停验收，直到文件恢复到可确认归属的状态。
- 普通状态检查可以省略交付参数，此时 `requirements_passed` 为 `null`。请求由检查点验收任务时必须一并提交有效复核。验收和清理在同一个任务事务中执行。清理失败会回滚任务状态和验收事件，故障解除后可重试。
- 收到 `review_invalid` 时按提示补齐本会话的要求复核。收到 `project_mismatch` 时核对会话和项目根目录。批量验收先检查待复核知识条目，存在时返回 `knowledge_review_required`；知识复核通过后，验收阶段会同时报告范围错误（`acceptance_invalid`）和关联复核或引用阻塞（`task_requirements_blocked`）。按编号在所属会话核对证据和引用，条件改变后批量重试。不要逐项试写、原样重试或用其他会话的复核替代原记录。
- 验收预检使用当前请求的复核结果和其他会话已保存的记录。范围、关联要求或清理检查失败时保留原复核。明确提交 `unmet` 时保存本轮复核并停止验收，本次提交的知识复核说明同样生效。
- 验收期间，服务在会话目录临时保存 `acceptance.pending.json`，任务事务同时登记操作编号。提交失败时按原内容还原复核。服务重启或写入前按编号恢复，不重复执行验收和清理。
- 成功结果中的 `warning` 若含 `audit_pending`，验收已完成，请保留返回的清理清单，不要重试验收。使用 `workflow.bootstrap` 恢复审计。若出现 `recovery_pending`，请检查该会话的恢复记录、审计日志与文件权限，保留原件。

### 任务认领与暂停

- 新任务立即执行时用 `tasks.add(project, title, acceptance_criteria, agent=…, session_id=…)`，一次返回任务 ID 和 `claimed=true`。依赖未完成、执行者忙或写入范围冲突时整笔回滚。只登记待办时同时省略两个参数。
- 已知任务 ID 时用 `tasks.claim`。从队列取候选时用 `tasks.claim_next`。同一项目中，每个执行者在每个会话最多持有一项有效认领。无法认领时返回空 `task_id` 和 `reason`。常见原因是 `executor_busy`、`not_found`、`already_claimed`、`blocked`、`dependency_pending`、`write_scope_busy`、`no_eligible_tasks`。
- 默认认领有效期为 300 秒。长操作建议每 120 秒调用 `tasks.heartbeat` 续期。续期和完成均要求认领所用的 `agent` 和 `session_id`。收到 `lease_lost` 时先调用 `tasks.claim`，认领成功后再提交。相同非空 `write_scope` 互斥。
- 等待用户或外部结果前调用 `tasks.release(project, agent, task_id, session_id, reason)`。任务返回带阻塞原因的 `todo` 并释放认领。条件满足后，用 `tasks.set_blocked` 清除原因，再按 ID 认领。依赖完成前任务继续等待。

### 项目知识复核

仅启用文档森林的项目参与。首次认领时记录知识版本、标题、关联关系和文件属性；`tasks.claim`、`tasks.claim_next` 在空队列或重复认领同一任务时跳过扫描，`tasks.add` 立即认领时会先扫描再写入任务，扫描失败仍创建任务并记录不可用基线、返回 `knowledge_invalid` 警告，不阻止认领修复任务。只检查关联文件和关联目录下的文件属性，不读取源码正文。目录检查合计最多访问 4096 项，跳过符号链接、`.git`、`.doc-forest` 和 `__pycache__`、`.venv`、`node_modules` 目录。未传 `changed_paths` 时，目录超限、读取失败或关联路径本身经过符号链接会提示 `knowledge_scan_partial`。扫描目录时遇到的内部符号链接会直接跳过，也不会单独提示。单个关联路径无法读取或目录扫描超限时，该路径的文件属性不参与变更比较，其他路径和任务文本仍会核对。并行开发或目录很大时，在 `tasks.complete` 传项目相对路径 `changed_paths` 限定实际改动，此时不比较文件属性。可混传源码和文档路径，服务比对关联路径时自动排除 `.doc-forest/` 下的文件。空列表表示本次没有改动文件：不比较文件属性，也不按路径或缺失条目触发复核，但标题、验收条件或验证说明里含变更表述的条目，以及按 ID 显式引用的条目仍会核对。非空列表即使只含 `.doc-forest/` 下的文件，仍会按标题报告缺失条目。

- 完成时根据改动路径、任务标题、验收条件和验证说明识别相关约束。仅路径相关的 `knowledge_hint` 不阻塞交付。出现 `targets` 时核对目标数值，服务只检查条目标题或正文中是否出现目标数字，不比较单位，也不能判断业务含义。版本号等无关数字也可能匹配，交付前请核实数字对应的实际约束。
- 出现 `knowledge_review` 表示任务已完成，交付前仍有条目待核对。单个改动文件直接关联唯一有效规格时，任务完成提示会给出候选编号。先读全文核对是否属于同一规则，再决定更新或新增。验证说明中重复的同一上限会与验收条件合并核对，其他主题或不同上限仍需单独检查。用 `knowledge.upsert` 保存已确认的变化。每项任务最多显示 3 条，按需用状态查询 `workflow.checkpoint(project, session_id, knowledge_offset=next_offset)` 翻页。多个任务各有不同的 `next_offset` 时，用 `knowledge_offsets={任务ID: next_offset}` 分别传入，未列出的任务沿用 `knowledge_offset`（默认从头显示）。偏移量超出末尾或之后已无待核对项时，从头显示仍未解决的条目。跨会话查询指定 `task_ids`。
- 森林无法解析时，认领和完成仍可继续并返回 `knowledge_invalid` 警告。完成时无法读取森林的任务会延迟复核：保留传入的 `changed_paths`，未传入时还保留完成时的文件属性。若项目目录也不可用，首次恢复复核时补扫并提示 `knowledge_scan_partial`，补扫可能包含任务完成后的改动；森林恢复后首次状态查询或交付检查按认领时基线和任务文本补算待核对条目并保存，交付前同样需要更新条目或说明原因。森林仍无法解析时交付检查返回 `knowledge_invalid`，需先修复。
- 仅当项目目录可访问且 `.doc-forest.yml` 已移除时才会停用森林。项目目录或已登记的外层 `.doc-forest` 镜像目录暂时不可用、配置路径为目录、失效的符号链接或配置不可读时，服务保留待复核项，恢复目录或修复配置后继续核对。首次使用时，若服务尚未登记外层镜像且该目录不存在，按空知识库处理，首次写入才创建目录。只读检索、定位和校验见过的镜像仅在服务进程内记忆。认领、复核、启用缓存的定位或写入时发现外层镜像会持久登记其存在。已登记的镜像缺失时，定位提示 `knowledge_error`，知识读写返回 `knowledge_invalid`，请先恢复原目录。内层知识目录 `.doc-forest/.doc-forest/` 允许首次写入时创建。停用后，已完成任务残留的知识复核在交付检查或验收时自动标记 `forest_disabled` 放行，完成时也不再计算复核。重新启用森林不会恢复已清除的复核。
- 验收条件直接描述金额门槛、返回结果等行为时，即使没有明确的变更动词，服务也会单独复核 `spec`，与架构决策等其他条目同时检查。显式提供的路径只有测试、说明文档或森林文件时，不触发这项补充检查。省略路径时仍根据行为描述检查。
- 用 `knowledge.upsert` 保存确认过的业务规则，关联实际源码路径。更新同一行为时用 `knowledge.read(entry_id=…)` 读取原文，传回 `entry_id` 和最新 `revision` 并省略 `topic`。新增规格与相同源码的旧规格标题相同或正文中的数值发生变化时，可能返回 `existing_spec`。先检查提示中的候选 ID，仅在确认是独立规则时才传 `distinct_from`，将每个已核对的条目 ID 映射到其最新版本。版本变化时需重新读取。交付时若返回 `candidate_id` 和 `missing_numbers`，请核对对应规格是否遗漏边界示例与单位。若返回 `topic_mismatch`，核对 `subject` 所指的行为。多语言项目可以在规格中保留原文关键术语，不能仅凭数值相同认定是同一条规则。匹配行为规格会核对主题和描述中的数值，只有路径相同不足以证明已记录。主题匹配是启发式判断，请核对数值的单位和例外条件。若同时出现多项规格，按返回的键逐项核对。
- 宿主拒绝写入时应报告未保存的内容，不得当作无需变更。服务识别到完成证据或原因中报告写入失败时，未解决的知识复核不能通过说明原因清除。恢复写入后保存缺失条目，重新提交交付检查。
- 交付时 `workflow.checkpoint` 复查当前会话和本次验收任务。已更新的条目及被替代的 ADR 自动通过。关联条目缺失或回退时重新提示，更新条目或说明原因后保存复核结果并清除复核依据。`tasks.accept` 同样检查，也接受 `knowledge_unchanged`。
- 交付通过或验收前服务重新全量校验已启用的森林。收到 `forest_invalid` 时用 `forest.validate` 查看完整报告，补齐新目录的镜像及父目录索引后重试。失败不清理任务或消费本次复核依据。仅查询状态或报告未满足的要求时仍可继续。
- 无需再更新的条目逐项说明原因。若缺少主题或路径线索而无法自动确认，可在原因里引用已核对的条目 ID，避免重复新增。已有条目用 `id`，待新增项有 `key` 时用原样返回的键，否则用 `kind`。引用已有条目 ID 仅适用于按类型整体核对的条目；同一类型分多个主题核对时，请使用返回的 `key`。同类多个主题分别核对，例如 `knowledge_unchanged={"TASK-001":{"spec-1234567890abcdef":"仅重构内部实现","adr#2":"库存方案尚未采纳"}}`。遇到 `knowledge_review_required`，补齐后一次提交全部原因。

### 分页与保留

`tasks.list`、`questions.list`、`events.list` 默认每页 50 条，可请求 1 至 100 条。有下一页时将 `next_after` 作为下一次的 `after`。会话恢复只返回活跃待办和当前会话待处理问题，使用 `next_task_after`、`next_question_after` 翻页。已完成待验收任务通过 `tasks.list` 读取。

- 按[提交前核对](workflow.md#提交前核对)读取完整任务队列、扫描历史。复核通过的转换直接用 `tasks.accept` 验收，`evidence` 写验证、提交短哈希或用户原话，再列表通知用户。展示清理项后用 `tasks.clean_accepted` 清理并核对返回的编号。收到未验收任务的取消指令时，说明现有服务缺少取消入口并保留记录。
- 每个项目保留最近 1,000 条认领、续期和过期事件。任务与问答状态变更记录继续保留。要求审计仍按会话滚动保留。
- 服务进程为每个见过镜像的项目保留一个路径哈希，不保留镜像内容。重复访问同一路径不会增加记录。为防止自动重建暂时移走的镜像，这些哈希不按时间或数量淘汰，内存占用随不同项目路径的数量增长。进程退出后释放，已持久登记的镜像继续受保护。
- Forest 缓存在查询后清理，淘汰 30 天未使用的文件，并按最近使用顺序将总量控制在 64 MiB。服务自身的 Uvicorn 和 MCP 运行期错误写入 `service.log`，以 1 MiB 轮转，保留 3 份旧日志。后台启动器把启动输出写入 `startup.log`。由系统服务接管的 stdout 和 stderr 由宿主配置保留规则。
- 保存会话要求、确认决定和待验收任务以支持显式引用与提交前验收。这些长期记录仍会累积。已验收任务可按既有入口清理，历史会话保留期限由用户指定。

## 项目内外文件边界

服务状态目录包含：

- `coordination.sqlite`：任务、依赖、问题、计数器、事件和要求会话的项目归属；
- `sessions/<会话哈希>/requirements.yml` 及现有要求审计和锁；
- `cache/<项目哈希>.sqlite`：Forest 派生缓存；
- `knowledge/.<项目哈希>.lock` 是知识写入锁，确认无读写进程后可删除。`knowledge/<项目哈希>.mirror` 是外层镜像曾存在的空标记，需随服务状态保留。如果缺少标记且当前进程也未见过镜像，服务无法区分首次使用和镜像临时移走。
- `service.lock`、`endpoint.json`、`service.log`；
- 可选的服务专用虚拟环境。

项目内只保留 `.doc-forest.yml` 和 `.doc-forest/`。MCP 模式不会在项目根目录创建 `.todos.yml`、项目审计、待办锁或 `.cache/agent-workflow/`。

## 禁止在线混写

同一项目必须明确选择现有 CLI 模式或 MCP 模式。服务不可用时不得自动改用 CLI 写入另一套状态，否则会造成任务和要求分叉。CLI 可用于旧模式、管理和显式迁移；自动降级只允许只读查询。正式切换前需要完成导入、导出和迁移验收。

## 更新与异常

只有默认状态目录下、从共享安装目录启动的 MCP 单实例会自动更新。服务发布端点后在后台检查一次。新会话、工具调用和服务运行时长都不会触发检查。10 分钟内重复启动会复用上次检查结果，手动 `lucid-workflow check` 和 `lucid-workflow update` 不受限制。可在服务启动环境设置 `LUCID_WORKFLOW_NO_UPDATE=1` 关闭自动更新。

下载和验证期间旧服务继续响应。校验安装包并按需准备依赖后，候选进程从临时目录启动，使用独立的本机端口和端点文件，共用项目外的协调数据库与会话目录。候选进程不检查更新。服务在 30 秒内核验进程、版本、MCP 协议、服务身份和非空工具列表。

验证通过后，新请求短暂排队，旧请求最多有 30 秒完成。若等待超时或候选退出，旧服务继续处理请求。交接时备份并替换共享目录，由已验证的进程直接处理后续请求。旧请求不会重放。`endpoint.json` 中的 `url` 与管理进程 `pid` 保持不变，`worker_pid` 记录新版进程，`instance_id` 和 `service_version` 随之更新。交接成功后 `update-state.json` 记为 `updated`。

已接管的进程若意外退出，管理进程也会停止，由宿主或系统的重启策略决定是否重新启动当前安装版本。不会自动切回旧版本。

检查、下载或预检失败时保留原安装。后台错误写入 `service.log`，本次服务的 `workflow.bootstrap_readonly` 通过可选字段 `update_notice` 提示异常。手动替换代码或依赖后仍需重启服务并让客户端重新发现。宿主指导文件的维护见[路径与文件生命周期](paths.md)。

从 v1.4.2 升级时，先备份服务状态，更新服务后刷新宿主的工具定义，再传入新版工具要求的参数。要求文件沿用 v1.4.2 的字段。若已经执行别名绑定，回退协调状态时一并恢复绑定前的 SQLite 与会话文件快照，并先保存在新版期间新增的工作记录。

## 尚未覆盖

当前服务身份为 `lucid-workflow-coordination-poc`，用于可选预览。其他宿主注册、系统服务安装、宿主心跳、Agent 自动创建或唤醒、旧协议与其他 SDK、远程访问、身份认证、层级路径冲突、语义问题去重、生产迁移和灾难恢复均需另行验证。详细证据见 [mcp-validation.md](mcp-validation.md)。

## 低成本维护

完整校验随 `forest.validate` 返回最多三条 `stale_links`，仅提示活动知识中缺失的关联路径，不改变结构校验结果。先确认移动或删除，再按 ID 和当前版本更新。纯提交引用和被替代的记录不提示。重复提交相同内容仍校验版本，随后直接返回。

源码和知识均未命中时，可用已有提交引用的标题辅助定位。仅当多个有效词共同指向唯一最佳文件时才补充路径，且不附带提交正文。无须为此新增提交记录。

## Codex 本地交付提醒（可选）

Lucid 在 MCP 握手、只读恢复和待复核结果中提示开发步骤。模型未调用工具时，服务看不到编辑。使用本地 Codex 的项目可以另外启用 [Codex 命令钩子](https://developers.openai.com/codex/hooks/)。仅在当前目录或祖先目录有 `.doc-forest.yml` 时生效。

将以下事件合并到 Codex 用户配置的 `hooks.json` 的 `hooks` 对象中，保留已有事件处理器。把示例路径换成已核实的共享安装绝对路径，使用 Python 3.10 或更高版本。在 Codex 的 `/hooks` 中核对并信任相应命令。手动添加提醒不改变工具审批规则。

```json
{
  "UserPromptSubmit": [{
    "hooks": [{"type": "command", "command": "python3 -IB /absolute/path/lucid-workflow/scripts/codex_guard.py"}]
  }],
  "PostToolUse": [{
    "matcher": "^(apply_patch|Edit|Write|mcp__lucid[-_]workflow__workflow[._]checkpoint)$",
    "hooks": [{"type": "command", "command": "python3 -IB /absolute/path/lucid-workflow/scripts/codex_guard.py"}]
  }],
  "Stop": [{
    "hooks": [{"type": "command", "command": "python3 -IB /absolute/path/lucid-workflow/scripts/codex_guard.py"}]
  }],
  "Interrupt": [{
    "hooks": [{"type": "command", "command": "python3 -IB /absolute/path/lucid-workflow/scripts/codex_guard.py"}]
  }]
}
```

`UserPromptSubmit` 只读取工作目录和宿主会话标识来生成初始化参数，不保存提示正文。项目根目录与宿主会话标识共同决定建议的 Lucid 会话标识。同项目同会话跨轮复用，切换项目或新开会话时分开。已有任务继续使用其原有会话，不自动迁移。提醒不代替模型调用工具。

首次编辑后提醒会话核对任务和知识，复核前连续编辑不重复提示。成功的交付复核清除标记，单纯查询不清除。若当前会话还有进行中的任务，即使要求已核对通过也会返回提醒。完成任务后用最新会话版本重新复核。未复核就结束时请求继续一次，写入被拒时应报告缺口。直接通过 shell 写文件不触发这个提醒。它不读取会话历史或修改源码，只在 `~/.local/state/agent-workflow/codex-turns` 以项目和会话轮次的散列值保存空标记。停用时移除上述处理器即可。非交互环境还需由使用者按项目授权 `knowledge.upsert`，提醒不会授予权限。
