# ADR: architecture assessment of lucid-workflow

Status: maintained by cleararch. Sections 1-3 are regenerated from the code on every check; section 4 holds the decisions agents and people recorded with arch_record_decision.

## 1. Context

52 rules assessed: info 22, n/a 3, pass 21, review 5, warn 1.

## 2. Results

| Rule | Kind | Status | Finding |
|---|---|---|---|
| DEP-01 | auto | pass | dependencies point inward |
| DEP-02 | auto | pass | no dependency cycles |
| DEP-03 | auto | pass | no outward dependency; control flow outward goes through inner interfaces |
| DEP-04 | auto | pass | inner layers do not construct outer types |
| DEP-05 | auto | pass | inner layers use no forbidden libraries |
| DEP-06 | measure | info | inner layers depend on abstractions or entities |
| DEP-07 | auto | pass | no signature in an inner layer uses an outer-layer type |
| DEP-08 | auto | pass | public entries are respected |
| DEP-09 | auto | pass | adapters do not depend on frameworks implementations |
| DEP-10 | auto | pass | no framework base classes or annotations inside |
| DEP-11 | semantic | review | judged per change; see section 4 |
| CMP-01 | semantic | review | judged per change; see section 4 |
| CMP-02 | measure | info | 2 of 158 frequently co-changing file pairs cross component boundaries |
| CMP-03 | measure | info | no interface has 8 or more methods |
| CMP-04 | measure | warn | release metadata: package.json, pyproject.toml |
| CMP-05 | measure | info | 2 components; toward CCP (split by change) |
| CMP-06 | semantic | review | judged per change; see section 4 |
| MET-01 | auto | pass | dependencies point at more stable components |
| MET-02 | measure | info | stability and abstractness per component |
| MET-03 | auto | pass | every component has D <= 0.3 |
| MET-04 | measure | info | no component has both I and A |
| MET-05 | auto | pass | no changing component in the zone of pain |
| MET-06 | auto | pass | no component in the zone of uselessness |
| MET-07 | measure | info | compared with v1.5.2: 0 components rose by more than 0.1 |
| CLS-01 | semantic | review | judged per change; see section 4 |
| CLS-02 | auto | pass | no type switches in inner layers |
| CLS-03 | semantic | review | judged per change; see section 4 |
| CLS-04 | measure | info | no module-level or static mutable state in inner layers |
| STR-01 | measure | info | 0 of 2 component names are technical rather than business terms |
| STR-02 | auto | pass | 0 components declare a public entry; none is bypassed |
| STR-03 | measure | info | no build targets found; boundaries are not enforced by the build |
| STR-04 | auto | pass | every source file belongs to a component |
| BND-01 | measure | info | view and driver files are thin |
| BND-02 | semantic | review | judged per change; see section 4 |
| BND-03 | auto | pass | no SQL text in inner layers (ORM libraries are checked by DEP-05) |
| BND-04 | measure | info | main holds 0 types and 0 branches |
| BND-05 | measure | info | 0 partial boundaries (interface and its only implementations in one component) |
| TST-01 | auto | pass | production code does not depend on tests |
| TST-02 | measure | info | 0 test files exercise inner layers directly, 0 go through outer layers |
| TST-03 | measure | info | 0 test references to component internals, 0 tests coupled to 8 or more production files |
| TST-04 | auto | pass | no test-support code inside production components |
| TST-05 | measure | info | 0 inner components have no tests; 0 platform ties in inner layers |
| EMB-01 | auto | n/a | no hardware or platform layer detected |
| EMB-02 | auto | n/a | no hardware or platform layer detected |
| EMB-03 | auto | pass | no platform conditionals in inner layers |
| EMB-04 | auto | n/a | no hardware or platform layer detected |
| DEC-01 | measure | info | architecture debt: 0 baselined problems, 0 exceptions |
| DEC-02 | measure | info | external libraries per layer; inner layers use 0 |
| DEC-03 | measure | info | change rate per component (boundaries belong between different rates) |
| DEC-04 | measure | info | 0 interfaces are neither implemented nor used; 0 have one implementation; 0 are used but implemented structurally or not at all |
| DEC-05 | measure | info | 1 deployable units found |
| DEC-06 | measure | info | decoupling mode: source-level (one deployable) |

## 3. Metrics and features for decisions without a single answer

### DEP-03

no outward dependency; control flow outward goes through inner interfaces

```json
{
  "inner_abstractions": 0,
  "inner_abstractions_implemented_outside": 0,
  "outward_dependencies": 0
}
```

### DEP-06

inner layers depend on abstractions or entities

```json
{
  "cross_component_dependencies_from_inner_layers": 0,
  "on_concrete_only": 0
}
```

### CMP-02

2 of 158 frequently co-changing file pairs cross component boundaries

```json
{
  "co_changing_pairs": 158,
  "pairs_across_components": 2,
  "pairs_within_components": 156,
  "window_days": 90
}
```
- lucid-workflow/scripts/check_doc_forest.py + lucid-workflow/scripts/coordination/mcp_server.py: 3 commits together (75%)
- lucid-workflow/scripts/coordination/mcp_server.py + lucid-workflow/scripts/state_files.py: 3 commits together (60%)

### CMP-03

no interface has 8 or more methods

```json
{
  "interfaces": 0,
  "max_methods": 0,
  "wide_interfaces": 0
}
```

### CMP-04

release metadata: package.json, pyproject.toml

```json
{
  "change_log": false,
  "found": [
    "package.json",
    "pyproject.toml"
  ],
  "version_file": true
}
```
- To decide: If other projects reuse this code, add a version and a change log.

### CMP-05

2 components; toward CCP (split by change)

```json
{
  "co_changes": 158,
  "components": 2,
  "cross_component_co_changes": 38,
  "files_per_component": {
    "lucid-workflow-scripts": 14,
    "lucid-workflow-scripts-coordination": 6
  }
}
```

### MET-02

stability and abstractness per component

```json
{}
```

### MET-04

no component has both I and A

```json
{
  "mean": null,
  "outliers": [],
  "variance": null
}
```

### MET-07

compared with v1.5.2: 0 components rose by more than 0.1

```json
{
  "changes": [],
  "saved": [
    "v1.4.12",
    "v1.4.13",
    "v1.5.0",
    "v1.5.1",
    "v1.5.2"
  ]
}
```

### CLS-04

no module-level or static mutable state in inner layers

### STR-01

0 of 2 component names are technical rather than business terms

```json
{
  "component_names": [
    "coordination",
    "scripts"
  ],
  "technical": [],
  "technical_ratio": 0.0
}
```

### STR-02

0 components declare a public entry; none is bypassed

```json
{
  "components": 2,
  "components_with_public_entry": []
}
```

### STR-03

no build targets found; boundaries are not enforced by the build

```json
{
  "targets": 0
}
```

### BND-01

view and driver files are thin

### BND-04

main holds 0 types and 0 branches

```json
{
  "branches": 0,
  "main_files": 0,
  "types": 0
}
```

### BND-05

0 partial boundaries (interface and its only implementations in one component)

### TST-02

0 test files exercise inner layers directly, 0 go through outer layers

```json
{
  "test_files": 17,
  "test_only_inner_layers": 0,
  "tests_through_outer_layers": 0
}
```
- To decide: Do business-rule tests call use cases directly, without UI, database or framework?

### TST-03

0 test references to component internals, 0 tests coupled to 8 or more production files

```json
{
  "tests_coupled_to_many_files": 0,
  "tests_using_internals": 0
}
```

### TST-05

0 inner components have no tests; 0 platform ties in inner layers

```json
{
  "inner_components": [],
  "platform_ties_in_inner": 0,
  "without_tests": []
}
```

### DEC-01

architecture debt: 0 baselined problems, 0 exceptions

```json
{
  "baseline_debt": 0,
  "exceptions": 0,
  "expired_exceptions": 0
}
```

### DEC-02

external libraries per layer; inner layers use 0

```json
{
  "?": [
    "argparse",
    "asyncio",
    "base64",
    "check_doc_forest",
    "concurrent",
    "contextlib",
    "coordination",
    "forest_architecture",
    "forest_context",
    "forest_knowledge",
    "functools",
    "hashlib",
    "install",
    "io",
    "json",
    "logging",
    "mcp",
    "os",
    "pathlib",
    "session_questions",
    "shutil",
    "sqlite3",
    "state_audit",
    "state_files",
    "subprocess",
    "sys",
    "tarfile",
    "tempfile",
    "time",
    "types"
  ],
  "adapters": [
    "__future__",
    "argparse",
    "ast",
    "base64",
    "check_doc_forest",
    "collections",
    "context_cache",
    "contextlib",
    "copy",
    "datetime",
    "fcntl",
    "forest_knowledge",
    "functools",
    "hashlib",
    "http",
    "install_links",
    "json",
    "module_model",
    "msvcrt",
    "node:child_process",
    "node:path",
    "os",
    "pathlib",
    "re",
    "shutil",
    "sqlite3",
    "stat",
    "state_audit",
    "subprocess",
    "sys"
  ],
  "frameworks": [
    "__future__",
    "argparse",
    "asyncio",
    "check_doc_forest",
    "contextlib",
    "coordination",
    "datetime",
    "fcntl",
    "forest_context",
    "forest_knowledge",
    "functools",
    "hashlib",
    "json",
    "logging",
    "mcp",
    "mcp_types",
    "msvcrt",
    "os",
    "pathlib",
    "re",
    "signal",
    "sqlite3",
    "state_audit",
    "state_files",
    "subprocess",
    "sys",
    "tempfile",
    "threading",
    "time",
    "typing"
  ]
}
```

### DEC-03

change rate per component (boundaries belong between different rates)

```json
{
  "commits_per_component": {
    "lucid-workflow-scripts": 9,
    "lucid-workflow-scripts-coordination": 11
  },
  "window_days": 90
}
```

### DEC-04

0 interfaces are neither implemented nor used; 0 have one implementation; 0 are used but implemented structurally or not at all

```json
{
  "interfaces": 0,
  "unused": 0,
  "used_without_explicit_implementation": 0,
  "with_one_explicit_implementation": 0
}
```

### DEC-05

1 deployable units found

```json
{
  "deployable_units": [
    "."
  ]
}
```

### DEC-06

decoupling mode: source-level (one deployable)

```json
{
  "build_targets": 0,
  "components": 2,
  "decoupling_mode": "source-level (one deployable)"
}
```

## 4. Recorded decisions

- **DEP-11** (2026-12-11, agent): 来源选择集中在更新脚本，npm 启动器单独处理 Python 可执行文件选择。
- **CMP-01** (2026-12-11, agent): 更新器处理 Skill 分发，MCP 安装器继续维护服务环境。
- **CMP-04** (2026-12-11, agent): 两个发行清单与 Skill 使用 1.4.12，变更说明沿用 GitHub Release。
- **CMP-06** (2026-12-11, agent): 两个分发入口复用同一份 Skill、归档校验和安装流程。
- **CLS-01** (2026-12-11, agent): 安装与查询都复用现有共享目录和服务生命周期。
- **DEP-07** (2026-12-11, agent): 变更限于分发适配与 MCP 安装入口。
- **CLS-03** (2026-12-11, agent): 沿用 install、check、apply 命令并提供 update 同步服务。
- **BND-02** (2026-12-11, agent): 本次仅变更命令行入口，沿用结构化 JSON 输出。
- **TST-02** (2026-12-11, agent): 单元测试直接调用来源回退逻辑，两份实际分发包均在独立目录启动 MCP 服务。
- **CMP-01** (2026-12-11, agent): 本次变更集中在分发清单和架构记录。
- **CLS-01** (2026-12-11, agent): 沿用现有安装和更新类的职责。
- **CMP-06** (2026-12-11, agent): Python、npm 和独立下载继续共用一份 Skill 归档。
- **DEP-07** (2026-12-11, agent): 本次发行保持现有公开函数签名。
- **TST-02** (2026-12-11, agent): 本次使用仓库测试套件和分发包归档逐字节比对核验交付。
- **DEP-11** (2026-12-11, agent): 本次发行仅更新版本清单和项目架构记录，现有来源选择逻辑沿用。
- **CMP-04** (2026-12-11, agent): Python、npm 和内嵌 Skill 的版本统一为 1.5.0。
- **CLS-03** (2026-12-11, agent): 发布沿用现有命令接口。
- **BND-02** (2026-12-11, agent): 命令与服务边界继续使用现有数据格式。
- **CMP-01** (2026-12-11, agent): 1.5.1 的工作流分别处理两个仓库的上传。
- **CLS-01** (2026-12-11, agent): 本次变更位于发布流程和版本清单。
- **CMP-06** (2026-12-11, agent): 两种安装包继续复用 Skill，工作流下载已经审核的发行附件。
- **DEP-07** (2026-12-11, agent): 本次发布流程沿用现有工具接口。
- **TST-02** (2026-12-11, agent): 包内 Skill 对比、更新入口和源码测试覆盖本次发布核验。
- **CMP-01** (2026-12-14, agent): 保留协调核心、MCP 接口和两组对应测试的现有分工。 Reason: core.py 服务任务执行者并在事务中统一校验状态，mcp_server.py 服务 MCP 调用方并处理诊断。test_mcp_coordinator.py 与 test_mcp_wire.py 分别验证这两类行为，未引入额外职责。
- **CMP-01** (2026-12-14, agent): 协调核心与接口分工保持不变，验收事务由核心管理，复核和诊断由接口协调。 Reason: core.py 为任务执行者提供事务和租约，mcp_server.py 处理调用方的会话归属及复核，test_mcp_coordinator.py 与 test_mcp_wire.py 分别覆盖这两组行为。
- **CMP-01** (2026-12-14, agent): 继续按协调事务、服务接口和测试职责分离。 Reason: core.py 负责执行者任务及事务回执，mcp_server.py 面向调用者处理恢复结果；test_mcp_coordinator.py 和 test_mcp_wire.py 分别覆盖协调逻辑与端到端恢复。
- **CMP-01** (2026-12-15, agent): No split needed: v1.5.3 only adds docstrings to existing MCP tool functions and one catalog test; module responsibilities and actors are unchanged. Reason: Diff is 13 docstring lines in mcp_server.py and one 5-line test in test_mcp_wire.py; core.py and test_mcp_coordinator.py were not modified.
- **CMP-01** (2026-12-18, agent): 定位接口和协议测试均服务于调用定位工具的开发者。排序由森林模块负责，MCP 仅裁剪返回字段，协调状态逻辑不变。 Reason: 本轮未修改 core.py 或 test_mcp_coordinator.py。两种定位入口复用相同的响应处理和协议测试。
- **CMP-01** (2026-12-18, agent): 面向调用定位工具的开发者，MCP 层只展示操作提示，首轮测试选择与知识匹配留在各自的森林模块。 Reason: 协议测试覆盖完整条目、分页、截断和单条读取，未向协调事务层引入匹配规则。
- **CMP-01** (2026-12-18, agent): 知识目录测试面向维护项目规则的开发者，覆盖同一套读取、校验与导航契约。协调事务和协议入口职责保持独立。 Reason: 本轮仅在 test_forest_knowledge.py 增加检索和异常回归，未修改协调器和 MCP 协议模块。
- **CMP-01** (2026-12-18, agent): 规则筛选与写入保护服务于维护项目知识的开发者，集中在 forest_knowledge。协议层透传保留引用选项及跳过原因，定位层只指定自动检索。 Reason: 存量引用、弱匹配、版本冲突与显式读取由知识和协议测试覆盖，未增加协调事务职责。
- **CMP-01** (2026-12-18, agent): MCP 入口继续负责请求与响应，标识符、候选路径、知识筛选和版本计算由各自领域模块负责。保留按功能分组的知识与协议测试。 Reason: 协议调用方和状态维护者的改动边界清晰，未增加跨层依赖。190 项测试通过。
- **CMP-01** (2026-12-18, agent): 保留定位器与协议层的职责划分。前者处理单文件扫描和定义行，后者裁剪定位输出，测试分别检查读取范围和响应字段。 Reason: 本次没有增加跨层依赖，192 项测试通过。
- **CMP-01** (2026-12-19, agent): 协议层仅描述定位响应，范围识别和路径筛选由定位模块处理，维护提醒留在现有校验流程。 Reason: 没有增加工具调用或跨层依赖。独立测试覆盖缓存、行段、历史回退和失效链接。
