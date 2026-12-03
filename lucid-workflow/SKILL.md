---
name: lucid-workflow
description: Maintain session requirements, user questions, project todos, and .doc-forest summaries; locate task-relevant files and lines. Use for AGENTS.md rules, uncertainty questions, session recovery, project-write checks, context discovery, pre-commit cleanup, and one-command installation.
---

# Lucid Workflow

常驻 `AGENTS.md` 保存规则；本 Skill 提供操作。脚本检查结构和定位证据，AI 核验语义。不使用 Hook，不区分主、子 Agent 权限。

`assets/AGENTS.template.md` 是权威指导模板。源仓库任何目录都不保留可自动加载的 `AGENTS.md`，也不保存自身的 todos、审计或文档森林；只有应用工作流的目标项目才使用这些状态文件。文件持久化、维护和清理规则见 [paths.md](references/paths.md)。

## 会话开始检查更新

宿主加载规则后、实质工作前运行：

```bash
python3 <共享Skill>/scripts/update_skill.py check
```

固定查询公开 API `https://api.github.com/repos/Keye3Tuido/lucid-workflow/releases/latest`，不调用 `gh`。仅 `update_available: true` 时执行 `apply`；更新器校验资产并保留旧目录备份。无更新或更新成功时不发送常规聊天提示；需要重新加载 Skill、复核模板或出现异常时明确说明。磁盘更新不视为当前会话已加载。Skill 更新不自动覆盖共享 `AGENTS.md`，模板变化须按宿主规则复核接入。失败时使用当前版本，不重复请求。

## 默认 MCP 模式

新项目和明确迁移的项目默认使用 MCP，先读 [mcp-service.md](references/mcp-service.md)。宿主尚未配置时应明确提示一次性接入，不得静默改用 CLI 写入。服务启动、保活、停止和更新由宿主或系统服务负责，Agent 不执行服务启动脚本。按下方每轮流程恢复、记录和验证。

既有 CLI 项目不自动迁移。服务不可用时不得自动改用 CLI 写入另一套状态；只读查询可降级，写入失败应报告。禁止把两种模式的状态当作同一份数据自动合并。

## 每轮维护要求

1. 每条用户消息到达后、实质处理前，先恢复当前会话。MCP 以项目根目录为 `project` 调用 `workflow.bootstrap_readonly`，读取本会话有效要求、`revision`、开放问题和待落实决定。旧服务仅提供 `workflow.bootstrap` 时沿用该入口。只读恢复返回空 `revision` 时，本会话尚无要求记录；首次登记要求由 `requirements.upsert` 初始化。确需在没有要求条目时保存交付复核，先用 `workflow.bootstrap` 显式初始化。核实旧短名归属后，按 MCP 文档显式绑定并核对编号映射。先处理恢复结果中的 `task_reference_conflicts`，再按任务编号开展工作。CLI 读取会话目录中的 `requirements.yml` 和 `questions.yml`，核对会话 ID 和项目根目录，使用 `questions list --active` 查看待处理问题。没有可用的会话状态入口时说明缺口，状态不写进项目。
2. 行动前记录本轮新增或修改的交付物、范围、禁止项和明确验收条件。MCP 使用 `requirements.upsert`／`requirements.remove`，CLI 使用同名状态命令。修改沿用原 ID，取消或到期即删除，临时要求注明失效条件。将用户给出的验收条件与执行它的任务关联，建议经用户采纳后才记为要求。
3. 跟进已有回答。决策回答改变要求或验收条件时，先写回相应要求和任务，或记录实际执行结果，再标记 `applied`。相关任务按需读取本会话的背景回答。只有用户明确要求沿用其他会话的要求或决定时，才通过 `requirements.inherit` 引用条目并保存来源。CLI 模式也须记录来源说明。新会话重新验证。
4. 交付答复或提交前，以当前要求列表逐条核对本轮实际证据。每项写 `met`、`unmet` 或 `not_applicable` 和具体证据。成功用实际测试结果、产出或查证事实支持；不适用说明为什么超出本轮范围；未满足记录原因并在交付时指出缺口。MCP 将本轮结果、`project_root` 和取证时的 `revision` 一起传给 `workflow.checkpoint`，CLI 运行 `requirements review`。有遗漏、检查失败或 `unmet` 时先修正重验，无法修正则明确报告。仅提问或报告进度时按当前状态回复，交付时重新取证。

编辑 YAML 前读 [yaml-schemas.md](references/yaml-schemas.md)；写目录或文件说明前读 [content-guidance.md](references/content-guidance.md)。不得保存隐藏思维、凭证或无关聊天。

## 不确定时先问

先用现有要求、术语、设计决定、源码和测试核对用户描述。遇到含糊术语、实现与描述冲突或验收边界不清时，用一个具体场景检验可能的解释。能查证的直接查证；只有剩余分歧会改变目标、授权、安全、实现边界或验收结果时才问用户。优先问会决定其他分支的一个问题，说明已查到的事实、这个决定会改变什么，以及建议选法和理由。独立工作可继续。

以最少打扰为原则：已明确的授权、验收和范围不重复确认，不要求二次确认。同一指令同时表达成果肯定和提交等操作授权且范围清楚时，可作为对应依据一次执行，不拆成多轮，但不得从成果肯定推断额外授权。常规提交已有原始授权时零次额外确认，否则最多一次；相关决策能合并时不拆问，已有 open 问题不重复提出。后台检查与维护成功不额外打扰，任务结果和异常仍清楚说明。

提问前记录 `decision` 或 `context`、原因、必要上下文和相关会话要求 ID。MCP 用 `questions.ask`／`questions.answer`／`questions.apply`，问题默认只归当前会话，回答工具须传入该会话 ID。CLI 写入会话 `questions.yml`，已落实或取消的记录最多保留 20 条。回答用于落实的选 `decision`，作为可复用背景的选 `context`。

```bash
python3 scripts/session_questions.py init --file <会话目录/questions.yml> --session-id <ID> --project-root <项目根目录>
python3 scripts/session_questions.py ask --file <文件> --session-id <ID> --project-root <根目录> --kind <decision|context> --question <问题> --reason <为什么需要用户决定> [--context <必要上下文>] [--requirement-id <REQ-ID>]
python3 scripts/session_questions.py answer --file <文件> --session-id <ID> --project-root <根目录> --id <Q-ID> --answer <回答>
python3 scripts/session_questions.py apply --file <文件> --session-id <ID> --project-root <根目录> --id <Q-ID>
python3 scripts/session_questions.py list --file <文件> --active
```

## 初始化

模板位于 `assets/`：`requirements.yml` 和 `questions.yml` 放会话目录，`todos.yml` 和 `doc-forest.yml` 放项目根目录并加前导点，`info.yml` 放各镜像目录。

```bash
python3 scripts/state_files.py requirements init --file <会话目录/requirements.yml> --session-id <ID> --project-root <项目根目录>
python3 scripts/state_files.py todos init --file <项目根目录/.todos.yml>
```

## 维护状态

MCP 提问等待用户或外部结果时，用 `tasks.release` 保存阻塞原因并释放认领。恢复工作前清除阻塞并重新按 ID 认领。

CLI 状态修改经脚本加锁、校验和原子替换：

```bash
python3 scripts/state_files.py requirements upsert --file <文件> --session-id <ID> --project-root <根目录> --text <要求>
python3 scripts/state_files.py requirements review --file <文件> --session-id <ID> --project-root <根目录> --results <JSON数组>
python3 scripts/state_files.py todos add --file <文件> --title <任务> --acceptance-criteria <完成条件> [--dependency <TASK-ID>]
python3 scripts/state_files.py todos transition --file <文件> --id <TASK-ID> --to working --executor <执行者ID>
python3 scripts/state_files.py todos transition --file <文件> --id <TASK-ID> --to done --verification <验证结果>
python3 scripts/state_files.py todos transition --file <文件> --id <TASK-ID> --to accepted --acceptance-evidence <用户验收依据>
python3 scripts/state_files.py todos clean-accepted --file <文件>
```

默认要求为 `required + session`。禁止项、临时范围、任务 ID 和不同的原文引用按需添加。空字段和空列表省略。`requirements remove` 删除失效要求，`todos remove` 删除取消任务，`set-blocked`／`clear-blocked` 维护阻塞。修改后运行对应 `validate`。

任务开工前，所有直接依赖必须为 `done` 或 `accepted`。循环依赖会使校验失败；仍被其他任务依赖时不得普通删除。用户肯定对应成果后即可从 `done` 转为 `accepted`，并记录对应原话或事实作为验收依据；用户未肯定或未回应时保留 `done`，不得自动验收，`clean-accepted` 也不会清理它。

旧 `done` 是待确认队列，不是历史档案。会话恢复时静默核对，提交前集中复核：已有用户肯定或准许提交证据的补转 `accepted` 后清理；仍待确认或证据不足的保留；用户明确取消的按 `todos remove` 删除，仍被依赖时先处理依赖关系。不得仅凭 Git 已提交、任务年龄或数量推断验收或删除。需要用户处理多项时，一次列出 ID、标题和完成时间，支持批量回答，不逐轮逐条追问；数量和时间只用于提醒。

状态写命令与审计共用同一文件锁：写入前追加 `prepared`，成功后追加带状态 SHA-256 的 `committed`，失败追加 `failed`。超过 100 个完整操作时清理到最近 50 个，旧操作自动淘汰；纯读取和 `validate` 不写日志。项目任务日志为项目根目录的 `.agent-workflow-audit.jsonl`，会话要求日志为会话目录的 `requirements-audit.jsonl`。日志记录操作、执行者、会话、目标和状态迁移；失败事件只写错误类型和脱敏类别，不记录原始异常文本、要求正文、源码或凭证。任务执行者可由 `AGENT_WORKFLOW_SESSION_ID` 标识。若状态已替换但审计写入或压缩失败，命令会报错，重试前须核对状态与日志。

## 定位任务上下文

不要预读整棵森林。先从需求提取具体标识、文件名和领域词：

```bash
python3 scripts/forest_context.py --root <项目根目录> --task <需求> --keyword <关键词> --max-results 10
```

可重复 `--keyword` 和 `--path`。输出候选文件、核心成员、相关测试、相关模块和行号；`--format json` 提供扫描统计。检索复用现有职责、边界、入口和依赖字段，嵌套文件继承最近模块根目录的元数据。自动聚焦按模块汇总关键词特异性和不同关键词覆盖，证据接近时报告 `focus_ambiguous` 且不过滤，显式路径锚点优先。目录摘要只加权，文件必须自身命中或位于显式路径锚点。相关测试按命名对应及同模块关键词证据补充。派生 SQLite 缓存仅写 `.cache/agent-workflow/`，可删除重建，可用 `--no-cache` 禁用；不进入 Forest，不修改源码或 Git 忽略规则。按输出定向读取源码和测试，关键词匹配不等于完整覆盖。

按目录或文件路径查看局部模块架构：

```bash
python3 scripts/forest_architecture.py --root <项目根目录> --path <模块路径>
```

架构查询始终读取当前森林元数据，不复用上下文缓存。输出职责边界、成员、直接依赖和查询时推导的反向依赖，不声称覆盖完整运行时调用链。

## 维护森林

项目写入前和完成后各检查一次；只读对话不自动检查：

```bash
python3 scripts/check_doc_forest.py --root <项目根目录>
python3 scripts/check_doc_forest.py --root <项目根目录> --path <相对路径> --format json
```

退出码：`0` 通过，`1` 有结构问题，`2` 配置或运行错误。先汇报本批异常和拟修范围，再按证据修复并复查。源目录确已删除时，同时清理残留镜像和父级 `directories` 中的条目。用原先报错的检查范围复查，确保目录变更涉及的父级和镜像都在范围内。

工作流 YAML 报错时，依据报错定位、结构规范和可核实内容恢复，保留已有记录与待确认状态。优先使用原有状态写入入口，文件已损坏时仅凭可信副本或能唯一还原的证据恢复，并遵守加锁和原子写入规则。交付复核未通过时，先修正实际交付物，再提交新证据。修复结果在交付时说明，无法安全修正的部分一次说明具体缺口。

`info.yml` 的目录路径由位置推导；子目录说明只存于其自身文件，父级只写 `name`。空列表和默认值省略，仅在停止递归时写 `recurse: false`。`.doc-forest` 永远排除；默认排除 `.git`、`node_modules`、`.venv`、`venv`，其他目录须明确配置。

森林深度随维护调整：模块边界稳定且任务需要时逐步展开；职责合并或子级说明失去独立价值时折叠。折叠保留当前节点摘要并清理后代镜像，展开补齐子级说明，不按理解程度或时间自动膨胀。具体维护方式见 [content-guidance.md](references/content-guidance.md)。

## 提交前

用户准许提交时，先把本次提交覆盖的 `done` 逐项转为 `accepted`，以用户准许提交的原话或事实作为验收依据，不得验收无关旧任务。确认 `accepted` 均有用户验收依据后，运行 `todos clean-accepted`，再校验状态和森林。该命令只清理已验收任务，不清空审计；审计在每次写入后滚动压缩，保留或删除规则见 [paths.md](references/paths.md)。项目待办写入仅自动维护 `.agent-workflow-audit.jsonl` 和 `..todos.yml.lock` 两个 `.gitignore` 条目，不改动其他忽略规则，不自动暂存或提交。

## 安装

先读 [paths.md](references/paths.md)。权威 Skill 默认位于 `$HOME/.agents/skills/lucid-workflow/`，Windows 使用 `%USERPROFILE%\.agents\skills\lucid-workflow\`。

解包后运行一次：

```bash
python3 scripts/install.py --host auto
```

安装器会安装共享 Skill、检测并链接宿主、合并 `assets/AGENTS.template.md` 的指导区块，保留已有其他规则。使用 `--host all` 安装全部支持的宿主；已有共享实体需要复用时添加 `--use-existing`。Kimi／Kimi Code 使用共享实体，显式选择时报告 `shared-only`，不创建宿主链接或副本。指导内容不变时返回 `guidance-unchanged`，不改写文件或生成备份。不支持目录链接时明确报告，不复制第二份。安装后重启或开启新会话，并核验宿主实际加载。`install_links.py` 仅用于需要分开管理链接的低层操作。
