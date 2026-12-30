# Lucid Workflow 变更日志

## [1.8.0](https://github.com/Keye3Tuido/lucid-workflow/releases/tag/v1.8.0) · 2026-12-30

- 默认安装的 MCP 服务启动后在后台检查更新。候选进程通过实际启动、版本、握手及工具列表验证后，等待在途请求完成，再安装并直接接管原地址。候选启动失败时旧服务继续运行。10 分钟内重复启动会跳过已完成的检查。
- 移除宿主指导模板中的会话更新要求。新会话复用已有服务。保留手动检查和更新命令，可用 `LUCID_WORKFLOW_NO_UPDATE=1` 关闭自动更新。
- 将森林配置检查、镜像保护和离线复核的文件读取集中到独立模块，保持现有 MCP 工具名称、参数及返回格式。
- 开发测试增加 Python 跨层导入和循环依赖检查，按实际的 `lucid-workflow/scripts` 目录解析模块。

## [1.7.0](https://github.com/Keye3Tuido/lucid-workflow/releases/tag/v1.7.0) · 2026-12-29

- 认领任务时记录项目知识版本，完成和交付时核对相关条目。森林暂时不可用时保留复核依据，恢复后继续检查。
- 提交前按历史提交、验证记录和用户明确确认自动登记验收，并列出任务状态及待关注事项。

## [1.6.1](https://github.com/Keye3Tuido/lucid-workflow/releases/tag/v1.6.1) · 2026-12-19

- 补齐 npm 和 PyPI 的作者信息。

## [1.6.0](https://github.com/Keye3Tuido/lucid-workflow/releases/tag/v1.6.0) · 2026-12-19

- 支持维护和按任务检索项目知识。优化源码定位与首轮测试推荐，完整检查时提示已失效的知识关联路径。

更早版本见 [GitHub Releases](https://github.com/Keye3Tuido/lucid-workflow/releases)。
