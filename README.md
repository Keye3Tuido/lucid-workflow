# Lucid Workflow

> **让 AI 少被打断，安心做开发。**

[![Latest Release](https://img.shields.io/github/v/release/Keye3Tuido/lucid-workflow?display_name=tag)](https://github.com/Keye3Tuido/lucid-workflow/releases/latest)
[![License: MIT](https://img.shields.io/github/license/Keye3Tuido/lucid-workflow)](LICENSE)

## 它解决什么问题？

AI 写代码时，经常不是不会写，而是现场太容易乱：

- 对话一长，前面的要求被截断；
- 工作中断后，做到哪一步说不清；
- 多个 Agent 各做各的，进度对不上；
- 只是改一个小问题，却读进一大堆无关文件。

Lucid Workflow 把要求、进度和相关代码的位置整理好。模型不用靠记忆硬撑，也不用每次都从头开始。

这里说的“纯净”，不是把 AI 与外界隔绝，而是减少那些本可以避免的干扰：找不到信息、忘记要求、进度被覆盖、做完又从头再来。

## 它怎么帮到你？

### 找代码，不用翻遍仓库

Forest 会根据当前任务找出相关模块、源码、测试和具体行号。它会利用已有的模块说明和缓存，但不会把缓存当成事实来源。

已接入 Forest 的项目可把项目背景、功能规格、关键场景、架构说明、决策记录、领域词典和操作手册保存在 `.doc-forest/.doc-forest/`。MCP 按任务返回相关片段，启动时不加载知识正文。详见[项目知识](lucid-workflow/references/content-guidance.md#项目知识)。

找到位置后，仍然要读源码和测试确认。关键词命中只是线索，不是结论。模块结构和维护需求变化时，Forest 会按需深化或折叠，不为追求目录完整而增加无效层级。

写入任务遇到文档森林或工作流 YAML 报错时，Agent 会先汇报，再直接修复有明确依据的问题并复查。例如，确认源目录已删除后，会同时清理残留的森林镜像和父级目录条目。需要判断数据含义或恢复来源时，会说明缺什么信息。

### 写说明，不堆套话

做了什么、结果怎样、哪里还没确定，直接说清楚。重复的话删掉，必要的条件和限制保留下来。

无论是项目文档还是一次工作回复，都以读者能不能看懂、能不能继续操作为准。

### 要求记下来，不靠模型记性

用户提出的要求、禁止项、适用范围和失效条件都会写入当前会话。要求变了就更新，取消或到期就删除。每次答复前再检查一遍，做到什么程度、证据是什么，都有明确记录，而不是依赖模型“应该还记得”。

### 不确定就问你，不替你猜

能通过源码、文档或工具确认的事情，先自己查证。真正影响目标、权限、安全或结果正确性的缺口，再向你提问。

每次只问一个关键问题，并给出建议或明确选项。问题、必要上下文和你的回答都会保留下来，即使对话截断或换了 Agent，也能找到这个决定。

以最少打扰为原则：已明确的授权、验收和范围不重复确认，一句话同时说明验收和提交时直接按范围执行，不拆成多轮；但不会从“做得好”推断提交或发布权限。常规提交沿用原始授权，没有授权时最多问一次。相关决策集中处理，后台检查和维护成功时不额外打扰。

### 工作停了，也能接着做

任务记录会保存谁在做什么、任务之间的依赖、验证结果和用户是否验收。多个 Agent 可以共享进度，不同会话的临时要求仍保持独立。

遇到上下文截断或工作中断，可以从已有记录继续。每次 Git 提交前，Agent 会核对历史提交及验证记录，对已有交付证据的任务直接登记验收，包括本次改动未覆盖的旧任务，无需你逐项确认。随后先列当前会话任务，再用两张短表列历史关联任务和证据不足而维持原状态的事项。已验收项在提交前清理，状态不可回退。发现验收有误时指出即可，Agent 会登记新任务跟进。操作细节见[提交前核对](lucid-workflow/references/workflow.md#提交前核对)。

## 默认推荐 MCP 方式

新项目默认推荐使用 MCP：由持续可用的协调服务统一保存进度、协调多个 Agent，并提供结构化工具。Agent 不需要逐项调用脚本，常规后台维护保持静默。

既有 CLI 项目不会被自动迁移，也不会在服务异常时静默切换到另一套写入状态。CLI 继续用于既有项目、离线管理和显式迁移。

## 快速开始

### 安装

需要 Python 3.10 或更高版本。优先从 PyPI 安装，可在 Python 虚拟环境中运行：

```sh
python -m pip install --upgrade lucid-workflow
lucid-workflow install
```

也可以通过 npm 安装，npm 命令会调用本机 Python：

```sh
npm install --global lucid-workflow-mcp
lucid-workflow install
```

以上两种入口使用包内的 Skill。如果只有源码更新脚本，可以用一条命令自动按 PyPI → npm → GitHub Release 获取并安装：

```sh
python3 lucid-workflow/scripts/update_skill.py install
```

手动使用 [GitHub Release](https://github.com/Keye3Tuido/lucid-workflow/releases/latest) 时，下载并解压 `lucid-workflow.skill`，运行：

```sh
python3 lucid-workflow/scripts/coordination/install_mcp.py
```

这条命令会准备默认 MCP 服务、安装共享 Skill，并复用或启动唯一的后台实例。检测到 Codex 或 Claude Code 时自动注册本机连接，保留已有审批规则。其他宿主按返回地址手动接入。已有不同连接时查看安装结果中的 `connections` 并人工核对。

需要无人值守记录开发规格时，先核对[授权范围和撤销步骤](lucid-workflow/references/mcp-service.md#开发授权)，再运行 `lucid-workflow install --enable-development`。这会修改检测到的两个宿主的用户级配置。Codex 还需在 `/hooks` 中核对并信任交付提醒。

支持 Codex、Claude Code、Kiro、DeepSeek、Kimi 和 Kimi Code 的 Skill 接入。MCP 的实际使用以宿主对 Streamable HTTP 的支持和真实加载结果为准。

### 更新

默认安装的 MCP 服务就绪后会在后台检查版本。发现新版时，旧服务继续处理请求，新版在本机独立启动。核实版本、MCP 握手和工具列表后，服务等待在途请求完成，备份并更新共享目录，然后由已验证的新进程接管。访问地址保持不变。新版无法启动或验证失败时，旧服务继续运行。

新会话连接已有服务不会触发检查，服务运行期间也不定时轮询。10 分钟内重复启动会跳过已完成的检查。可在服务环境中设置 `LUCID_WORKFLOW_NO_UPDATE=1` 关闭自动更新。源码开发、使用自定义状态目录的服务和纯 CLI 模式不自动更新。

`lucid-workflow check` 查询版本，`lucid-workflow update` 更新共享 Skill 并同步默认 MCP 服务。查询按 PyPI、npm、GitHub Release 的顺序采用首个可用来源；该来源的版本等于或低于本地版本时保留本地版本。下载或包校验失败时继续尝试下一来源。通过 Release 安装的用户可直接调用共享目录中的 `scripts/update_skill.py` 执行相同操作。

### 开始第一个任务

在已接入的 Agent 会话中输入：

```text
记录本次要求和禁止项，拆分任务，并定位“购买恢复”相关实现与测试。
```

Agent 会在需要时恢复状态、协调任务、定位代码并进行提交前检查。已有 CLI 项目可以继续使用原命令，不需要因为这次默认推荐而迁移。

## 它不会保证什么？

Lucid Workflow 不能保证模型永远正确，也不能阻止所有网络故障。它做的是把重要信息留好，让问题发生后能查、能恢复。

更新查询直接使用公开 API。无更新或更新成功时不发送常规聊天提示；网络更新失败时，会继续使用当前已安装版本并说明情况，不会把查询失败当成更新成功。

## 文档

- [变更日志](CHANGELOG.md)
- [Skill 操作说明](lucid-workflow/SKILL.md)
- [MCP 使用与生命周期](lucid-workflow/references/mcp-service.md)
- [路径与文件生命周期](lucid-workflow/references/paths.md)
- [YAML 规范与命令](lucid-workflow/references/yaml-schemas.md)
- [Forest 内容摘写指南](lucid-workflow/references/content-guidance.md)
- [验证记录](lucid-workflow/references/mcp-validation.md)
- [CLI 与 MCP 性能对比](benchmarks/mcp-cli-performance.md)

## 构建发行包

将 `lucid-workflow/VERSION`、`pyproject.toml` 和 `package.json` 的版本保持一致，在[变更日志](CHANGELOG.md)中把本次发布的条目归入对应版本。从包含本次 Skill 变更的 Git 提交生成发行资产，再构建两个携带相同资产的包：

```sh
git archive --format=zip --output=dist/lucid-workflow.skill HEAD lucid-workflow
python -m build --outdir build/packages
npm pack --pack-destination build/packages
```

发布时，PyPI 使用 wheel 和源码包，npm 使用生成的 tgz，GitHub Release 附上 `dist/lucid-workflow.skill`。

## 开发验证

```bash
python3 -B -m unittest discover -s tests -v
```

测试覆盖森林检查、上下文检索、状态并发、依赖与审计、多 Agent 协同、安装链接、更新安全、真实 MCP 调用和单实例生命周期。真实 MCP 测试的依赖安装与复现命令见验证记录；缺少对应依赖时会明确跳过，不计为通过。

[Python 架构测试](tests/test_python_architecture.py) 按服务实际使用的 `lucid-workflow/scripts` 搜索路径检查静态导入。协调服务可以使用通用脚本，通用脚本不能反向导入 `coordination`。测试同时检查循环导入和 MCP 与森林检查器的职责边界。子进程调用由安装和服务集成测试覆盖。

## License

[MIT](LICENSE)
