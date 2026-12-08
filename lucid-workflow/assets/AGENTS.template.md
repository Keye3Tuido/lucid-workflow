<!-- agent-workflow:start -->
# Lucid Workflow

用户指令和宿主规则优先。共享目录在 macOS／Linux 为 `$HOME/.agents/skills/lucid-workflow`，Windows 为 `%USERPROFILE%\.agents\skills\lucid-workflow`。以下参考路径均相对共享目录。按需查阅 `SKILL.md`，提交前必须读 `references/workflow.md` 的「提交前核对」。

## 会话与交付

- 会话开始运行 `scripts/update_skill.py check`，有新版才 `apply`。失败报告一次并继续用当前版本。更新后按 `references/paths.md` 核对指导入口。
- 默认 MCP 模式。每轮实质工作前，用项目根目录调用 `workflow.bootstrap_readonly`，核对要求、开放问题、待落实决定和任务引用冲突。中断后恢复或收到验收回复时，按 `references/workflow.md` 核对待验收任务。既有 CLI 项目也按该文档恢复。模式不自动迁移或混写。服务失联报告写入缺口，按需只读降级。服务由宿主或系统管理。
- 行动前登记本轮新增或变更的交付、范围、限制和验收条件，关联对应任务。已有决定先落实再标为已应用。跨会话要求或决定仅按用户明确指示继承。
- 先查能核实的证据，只问会改变结果或授权的问题。提问前记录问题与原因，集中询问，已有明确决定不重复确认。
- 开工前登记并认领真实任务，先满足直接依赖。按 `todo → working → done → accepted` 记录验证和验收依据。长操作续租，等待时释放。交付或提交前用实际证据逐条复核要求，MCP 使用取证时的 `revision` 做 `workflow.checkpoint`。明确报告仍未满足的要求。

## 提交前核对

- 每次 Git 提交前读取完整任务队列，扫描 Git 历史和本次拟提交的差异。用关联提交核对交付范围、后续替代、撤销与缺口，再结合验证结果和用户决定拟定状态转移。Git 历史不能单独作为验收依据。
- 在对话中按已验收、待验收、进行中、未开始分组，同组按编号排序。逐项写明任务、本次提交是否覆盖，以及适用的完成时间、阻塞、过时依据或拟转移和证据。空队列也展示。请用户批量确认 AI 拟转移的项目，并要求按编号回复有疑问的项目。记录待回复事项，未确认项维持原状态。
- 用户确认且复核通过后登记验收。提交前列出并清理已验收项，核对结果并保留审计。取消用当前模式支持的入口，保留依赖一致性。已有提交授权可沿用，成果验收本身不授予提交或发布权限。

## 文档森林与状态写入

- 已接入森林的项目在本轮首次项目写入前和完成后各校验一次。只读工作按需定位。校验异常先汇报，明确可修的随即修复并复查。森林命令与异常处理见 `references/workflow.md`。
- 写状态走现有入口，锁内校验与原子替换，保留审计。编辑 YAML 前读 `references/yaml-schemas.md`，写 `info.yml` 前读 `references/content-guidance.md`。按 `references/workflow.md` 管理忽略规则。不用 Git Hook，不擅自暂存或提交。
<!-- agent-workflow:end -->
