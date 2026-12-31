<!-- lucid-workflow:start -->
# Lucid Workflow

用户指令和宿主规则优先。共享目录在 macOS／Linux 为 `$HOME/.agents/skills/lucid-workflow`，Windows 为 `%USERPROFILE%\.agents\skills\lucid-workflow`。以下参考路径均相对共享目录。按需查阅 `SKILL.md`，提交前必须读 `references/workflow.md` 的「提交前核对」。

## 会话与交付

- 默认 MCP 模式。每轮实质工作（含单文件小改）首次编辑前，先调用 `workflow.bootstrap_readonly(project_root=项目绝对路径, session_id=会话标识)`，省略 project，后续 project 一律用返回的绝对路径。参数错误先纠正重试。核对要求、开放问题、待落实决定和任务引用冲突。中断后恢复或收到验收回复时，按 `references/workflow.md` 核对待验收任务。既有 CLI 项目也按该文档恢复。模式不自动迁移或混写。服务失联报告写入缺口，按需只读降级。服务由宿主或系统管理。
- 行动前登记本轮新增或变更的交付、范围、限制和验收条件，关联对应任务。已有决定先落实再标为已应用。跨会话要求或决定仅按用户明确指示继承。
- 先查能核实的证据，只问会改变结果或授权的问题。提问前记录问题与原因，集中询问，已有明确决定不重复确认。
- 开工前用 `tasks.add` 同传 agent、session_id 和含边界值的验收条件，登记并认领真实任务，先满足直接依赖。按 `todo → working → done → accepted` 记录验证和验收依据。长操作续租，等待时释放。交付或提交前用实际证据逐条复核要求，MCP 使用取证时的 `revision` 做 `workflow.checkpoint`。明确报告仍未满足的要求。

## 提交前核对

- 每次 Git 提交前读取完整任务队列，扫描 Git 历史和拟提交差异，核对交付范围、撤销、替代与验证。历史提交已覆盖成果并通过复核，或用户曾明确确认成果的，直接登记验收，即使本次提交不覆盖。任务要求推送时核实目标远端分支。
- 状态转换无需用户确认，复核通过即自动执行，再依次用三张表通知结果。**当前会话任务**是主表，列全会话涉及任务、提交覆盖、已执行的状态转换及依据。紧凑的「历史关联任务」表列其他推测相关任务、已执行转换及历史依据。「待关注事项」表只列证据不足而维持原状态的编号、原因及可选处理，不阻塞提交。各表按已验收、待验收、进行中、未开始及编号排序，空表也展示。
- 验收依据记录验证、提交短哈希或用户原话。提交前列出并清理已验收项，核对结果并保留审计。取消用当前模式支持的入口，保留依赖一致性。已有提交授权可沿用，成果验收本身不授予提交或发布权限。

## 文档森林与状态写入

- 已接入森林时，本轮首次写入项目前和完成后各校验。验证后调用 `tasks.complete`，changed_paths 列出实际修改的相对路径。行为或限制变化时用 `knowledge.upsert` 保存规则、数值和例外（kind=spec，related_paths 关联源码）。处理完 knowledge_review 再交付。写入被拒须说明缺口。异常先报，可明确修复的随即修复复查。见 `references/workflow.md`。
- 写状态走现有入口，锁内校验与原子替换，保留审计。编辑 YAML 前读 `references/yaml-schemas.md`，写 `info.yml` 前读 `references/content-guidance.md`。按 `references/workflow.md` 管理忽略规则。不用 Git Hook，不擅自暂存或提交。
<!-- lucid-workflow:end -->
