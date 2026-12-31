---
name: lucid-workflow
description: Use before any project code edit, feature or bug fix, even a single-file change. Track the task and record changed behavior in the document forest. Also use when preparing a Git commit under Lucid Workflow, recovering task or decision state, maintaining the document forest, or installing and troubleshooting the workflow.
---

# Lucid Workflow

宿主加载的 `AGENTS.md` 定义日常流程及异常汇报规则。日常流程默认执行，后台检查与维护成功时保持静默。若宿主尚未加载常驻指导，先阅读[指导模板](assets/AGENTS.template.md)再开展工作。

| 场景 | 操作入口 |
| --- | --- |
| 提交前扫描历史、自动转换任务状态、三张表通知和清理 | [提交前核对](references/workflow.md#提交前核对) |
| 中断后恢复、核对待验收任务和用户回复 | [恢复与复核](references/workflow.md#恢复提问与复核)、[任务维护](references/workflow.md#任务维护) |
| 配置或诊断 MCP、查会话、任务、问答和交付复核的调用参数 | [MCP 接入与工具](references/mcp-service.md) |
| 核对宿主加载入口、共享安装、会话目录和状态保留 | [路径与文件生命周期](references/paths.md) |
| 维护既有 CLI 项目、查询状态命令或核对 YAML 格式 | [YAML 规范及 CLI 命令](references/yaml-schemas.md) |
| 修复森林结构或编写 `info.yml` | [森林内容维护指南](references/content-guidance.md) |

## 安装与更新

通过 PyPI 安装 `lucid-workflow` 或通过 npm 安装 `lucid-workflow-mcp` 后运行 `lucid-workflow install` 安装默认 MCP 服务。用 `lucid-workflow update` 按 PyPI、npm、GitHub Release 的顺序获取更新并同步服务。

从解包后的 Skill 目录运行 `python3 scripts/install.py --host auto`，按[宿主路径](references/paths.md)核对实际加载和工具接入。`--host all` 安装全部受支持的宿主，`--use-existing` 复用已有共享安装。Kimi／Kimi Code 直接使用共享实体。需要单独管理链接时，使用 `scripts/install_links.py`。

默认安装的 MCP 服务启动后在后台检查更新。新版通过启动和握手验证后自动安装并接管，验证失败时旧服务继续运行。新会话复用已有服务，无需运行更新命令。手动检查可运行 `python3 scripts/update_skill.py check`。详见[服务更新与异常](references/mcp-service.md#更新与异常)。

## 森林诊断

定向定位、结构检查、架构查询和异常修复见[森林与异常](references/workflow.md#森林与异常)。
