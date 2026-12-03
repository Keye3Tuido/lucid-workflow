---
name: lucid-workflow
description: Use when installing, upgrading, or troubleshooting Lucid Workflow, operating an existing CLI setup, or looking up MCP tools, state formats, and document forest maintenance.
---

# Lucid Workflow

宿主加载的 `AGENTS.md` 定义日常流程及异常汇报规则。日常流程默认执行，后台检查与维护成功时保持静默。若宿主尚未加载常驻指导，先阅读[指导模板](assets/AGENTS.template.md)再开展工作。

| 场景 | 操作入口 |
| --- | --- |
| 配置或诊断 MCP、查会话、任务、问答和交付复核的调用参数 | [MCP 接入与工具](references/mcp-service.md) |
| 核对宿主加载入口、共享安装、会话目录和状态保留 | [路径与文件生命周期](references/paths.md) |
| 维护既有 CLI 项目、查询状态命令或核对 YAML 格式 | [YAML 规范及 CLI 命令](references/yaml-schemas.md) |
| 修复森林结构或编写 `info.yml` | [森林内容维护指南](references/content-guidance.md) |

## 安装与更新

从解包后的 Skill 目录运行 `python3 scripts/install.py --host auto`，按[宿主路径](references/paths.md)核对实际加载和工具接入。`--host all` 安装全部受支持的宿主，`--use-existing` 复用已有共享安装。Kimi／Kimi Code 直接使用共享实体。需要单独管理链接时，使用 `scripts/install_links.py`。

按常驻规则运行 `python3 scripts/update_skill.py check`。更新后按[路径与文件生命周期](references/paths.md)复核宿主指导。

## 森林诊断

定向定位、结构检查和架构查询的命令见[指导模板](assets/AGENTS.template.md)。结构检查退出码 `0` 表示通过，`1` 表示发现结构问题，`2` 表示配置或运行错误。架构查询展示当前森林记录的直接依赖和推导出的反向依赖，核实运行时调用时继续阅读源码。
