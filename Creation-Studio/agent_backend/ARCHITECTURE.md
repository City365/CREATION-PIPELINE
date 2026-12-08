# Creation-Studio `agent_backend` 后端架构与目录说明文档

> **定位**：Creation-Studio 智能体与短剧一键成片后端服务（FastAPI + LangChain / LangGraph + SQLite）  
> **端口与启动**：默认监听 `127.0.0.1:17820`，入口为 `uvicorn app.main:app`（创作台主服务通过 `/api/agent/*` 反向代理透传）  
> **架构范式**：**单包双区** —— 外层采用标准 FastAPI 五层分层（`core / api / schemas / services / persistence`），内核区采用 Agent 能力子系统划分（`agent/*`），兼顾日常业务维护直观性与 Agent 内核独立演进能力。

---

## 一、核心架构与请求链路

```mermaid
flowchart TD
    Client["前端 / 创作台主服务 (src/server.js)<br/>反向代理 /api/agent/* -> 127.0.0.1:17820"]
    Main["app/main.py (75行)<br/>创建 FastAPI 实例 + lifespan 建表/清理 + 挂载 api_router"]

    subgraph WEB["外层：标准 FastAPI 分层（Web / 业务 / 数据）"]
        API["app/api/ (薄路由层，共 75 条接口)"]
        DEP["app/core/deps.py (project_id 鉴权与项目隔离)"]
        SCH["app/schemas/ (Pydantic v2 请求入参校验)"]
        SVC["app/services/ (业务用例编排: chat / sessions / runs / workspace / oneclick)"]
        DB["app/persistence/ (唯一数据库表维护与 SQLite 操作出口)"]
    end

    subgraph CORE["内核区：Agent 运行时子系统（禁止反向依赖 app/api）"]
        RT["app/agent/runtime/ (租约 / 预算 / 换轮 / 恢复 / 上下文 / 网关)"]
        LLM["app/agent/llm/ (多模型渠道工厂与协议补丁)"]
        PRM["app/agent/prompts/ + app/agent/app_packs/ (系统提示组装与框架/应用解耦)"]
        CAP["app/agent/tools/ + skills/ + mcp/ + subagents/ + permissions/"]
    end

    SQLITE[("SQLite 数据库群<br/>全局 conversations.db / 项目 production.sqlite / catalog.sqlite")]

    Client --> Main --> API
    API --> DEP
    API --> SCH
    API --> SVC
    SVC --> DB
    SVC --> CORE
    RT --> DB
    DB --> SQLITE
```

### 一条对话请求（`POST /agent/chat`）怎么跑完？
1. **入口与鉴权**：请求进入 [app/api/chat.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/chat.py)，经 `app/core/deps.py` 校验 `X-Project-Id` 项目归属并校验 `ChatRequest` Schema。
2. **技能归一与运行接管**：调用 `app/services/chat/orchestrator.py`，解析 `@技能` 后交由 `app/agent/runtime/runtime.py` 申请 SQLite 租约（防同会话并发冲突、支持超时/额度换轮续跑）。
3. **上下文与工具装配**：`orchestrator.py` 组装历史上下文（超预算自动折叠/压缩）、加载三档权限、拼装本地/创作/联网/MCP/子智能体/目标工具集、组合系统提示词并构造 LangGraph Agent。
4. **流式执行与断连续跑**：交由 `app/services/chat/streamer.py` 启动后台生产协程（前端刷新/断连不中止任务），持续将增量文本、工具调用进度、决策卡和媒体结果推送为 SSE；遇上游 400 上下文超限时自动压缩历史重试 1 次。
5. **落库与事件投影**：结束时写入 `conversations`、`executions`、`trajectory_events` 和 `run_events` 表（全部收口在 `app/persistence/conversations.py`）。

---

## 二、完整目录结构树（带逐文件职责说明）

```text
agent_backend/
├── pyproject.toml                         # 统一工程配置：依赖、pytest (pythonpath/asyncio)、ruff 规范
├── ARCHITECTURE.md                        # 本架构说明文档
├── README.md                              # 启动方式、能力清单与环境说明
├── requirements.txt                       # pip / uv 依赖清单
├── agent_settings.example.json            # 本地模型配置文件示例
├── start.sh                               # Linux / Git Bash 启动脚本
├── scripts/                               # 运维与导入工具脚本
│   ├── checkpoint.py                      # 检查点辅助脚本
│   └── import_skills.js                   # 批量导入外部 SKILL.md 到技能库
├── skills/                                # 本地磁盘技能目录（每个子目录含 SKILL.md）
├── data/                                  # [运行期数据，不入 Git] conversations.db / agent_settings.json / spills/
├── tests/                                 # 420+ 条 pytest 自动化测试（含 test_architecture.py 13 条架构守护）
│
└── app/                                   # 后端核心源码（根目录只留入口 + 6 大标准子包）
    ├── __init__.py
    ├── main.py                            # 极简启动入口（75行）：FastAPI 实例 + lifespan + 挂载 api_router
    │
    ├── core/                              # 【公共基础设施层（零向上依赖）】
    │   ├── __init__.py
    │   ├── config.py                      # BACKEND_ROOT / STUDIO_ROOT 路径常量、CONFIGURED_MODELS、agent_settings.json 读取
    │   ├── deps.py                        # FastAPI 公共依赖（project_id 项目 ID 校验与鉴权注入）
    │   ├── identity.py                    # controller / development 两种项目鉴权模式实现
    │   ├── logging.py                     # 基于 contextvars 的结构化日志（自动注入 project_id / session_id / run_id）
    │   ├── storage.py                     # 依赖倒置存储原语（atomic_write / BOUND_ROOTS / project_root 注册解析器）
    │   ├── exceptions.py                  # 上游模型/预算/递归异常统一映射为可读中文错误提示
    │   └── state.py                       # 进程内活跃运行态（locks / LIVE_RUNS / RUN_EVENTS / BG_TASKS，单 Worker 约束）
    │
    ├── api/                               # 【HTTP 路由层（薄路由，核心 29 条 JSON 接口含 Pydantic response_model）】
    │   ├── __init__.py
    │   ├── router.py                      # 统一路由聚合器，挂载下方全部 7 个子路由模块
    │   ├── health.py                      # 系统探测：/health /models /commands /catalog /app-pack* /mcp/servers /spill/stats
    │   ├── permissions.py                 # 权限配置：GET/PUT /agent/permissions
    │   ├── chat.py                        # 智能体对话入口：POST /agent/chat (SSE 流式)
    │   ├── sessions.py                    # 会话管理：/sessions CRUD、/compact 压缩、/trajectory 轨迹、/run 状态
    │   ├── runs.py                        # 运行控制：/runs/* (active/cancel/events/recovery/resume/decision/supplements) 与 /executions/*
    │   ├── workspace.py                   # 工作空间：/workspace/* 文件与树、/knowledge 知识库、/plugins、/skills、/catalog/files/* 回滚
    │   └── oneclick.py                    # 短剧一键成片：/oneclick/*（任务、分集、工作流、批量任务、流式转换、上传）
    │
    ├── schemas/                           # 【数据契约层（Pydantic v2 请求体与核心响应体校验）】
    │   ├── __init__.py
    │   ├── health.py                      # HealthResponse / ModelsResponse / AppPackResponse / CatalogResponse 等系统响应模型
    │   ├── chat.py                        # ChatRequest / CompactRequest / SupplementRequest
    │   ├── session.py                     # Conversation / SessionResponse / TrajectoryResponse / CompactResponse / SessionRunStatusResponse
    │   ├── run.py                         # ResumeRequest / DecisionRequest / ExecutionResponse / RunStatusResponse / RunEventsResponse / RunDecisionResponse
    │   ├── permissions.py                 # PermissionRoots / PermissionInfoResponse / PermissionUpdateResponse
    │   ├── workspace.py                   # KnowledgeInput / PluginInput / SkillInstallInput / OpenWorkspaceFile / RegisterFileInput / CatalogRollbackRequest
    │   └── oneclick.py                    # InputFile / TaskInfo / Begin / Edit / NewEpisode / WorkflowEdit / Convert / WorkflowConvert
    │
    ├── persistence/                       # 【持久化层（全库唯一允许 import sqlite3 与写 DDL 的目录）】
    │   ├── __init__.py
    │   ├── engine.py                      # SQLite 连接工厂（conversations.db）、启动初始化、在线备份、只读查询
    │   ├── schema.py                      # 所有数据表 DDL 唯一真源（全局库 16 张表 + production.sqlite + 项目镜像库）
    │   ├── conversations.py               # 会话、执行回执、轨迹事件、上下文压缩摘要、run_events、跨轮目标 CRUD
    │   ├── harness_runs.py                # Harness 运行租约、并发上限仲裁、事件流、检查点、写工具状态记录
    │   ├── workspace.py                   # 工作空间文件、FTS5 全文索引、知识库、插件 CRUD
    │   ├── workspace_catalog.py           # 创作台项目索引 .workspace/catalog.sqlite 读写、版本归档与安全回滚
    │   ├── project_files.py               # workspace_locations / links / versions 与便携镜像 workspace.sqlite 读写
    │   └── oneclick.py                    # 项目级 project/production.sqlite 连接与任务/分集/文档/步骤 CRUD
    │
    ├── services/                          # 【业务用例编排层】
    │   ├── __init__.py
    │   ├── chat/                          # 对话编排子域
    │   │   ├── orchestrator.py            # 核心编排：技能归一、上下文准备、工具装配、Agent 构建与启动
    │   │   ├── streamer.py                # SSE 流式消费、断连后台续跑、400 溢出自动压缩重试、落库收尾
    │   │   ├── compaction.py              # 手动/自动上下文压缩与时间线压缩卡片构造
    │   │   ├── choice_rescue.py           # 模型将决策卡误写成正文时的正则抢救
    │   │   ├── context_report.py          # 上下文 Token/字节分项占比统计（供摘要面板展示）
    │   │   ├── cycle_trace.py             # 模型调用轮次、LLM/工具耗时与推理过程追踪中间件
    │   │   ├── execution.py               # 消息正文提取（content_text）与毫秒时间戳（tick）工具
    │   │   └── supplements.py             # 运行中用户“直发补充说明”队列与边界注入中间件
    │   ├── sessions/                      # 会话子域
    │   │   ├── service.py                 # 会话规范化（用权威 execution 覆盖客户端回传快照）
    │   │   └── goal.py                    # 跨轮持续目标状态管理与 set_goal / add_goal_progress / complete_goal 工具
    │   ├── runs/                          # 运行追踪子域
    │   │   └── run_events.py              # 回执变更事件流追踪、重放投影与逐字段一致性自证
    │   ├── workspace/                     # 工作空间子域
    │   │   ├── files.py                   # 多格式文档解析（PDF/XLSX/DOCX/HTML/CSV/MD）、检索、预览、产物生成、插件/技能管理
    │   │   ├── project_files.py           # 项目物理目录映射、安全路径防逃逸、版本归档、会话导出与目录树扫描
    │   │   └── migrate.py                 # 历史工作空间文件可恢复复制迁移与回滚 CLI
    │   └── oneclick/                      # 短剧一键成片子域
    │       ├── workflow.py                # 任务创建、小说/剧本切集、分镜 JSON 校验、批量任务构建、流式/非流式 AI 转换
    │       ├── upload.py                  # 有界内存 TXT/MD/ZIP 上传解析与编码识别
    │       ├── canonical.py               # vendor/drama-skills/short-drama 解析器懒加载封装（无 import 副作用）
    │       ├── asset_links.py             # 从分镜/提示词/批量任务投影角色、场景、道具出镜关联
    │       ├── series_preview.py          # 历史剧集工作区只读盘点与候选迁移清单生成
    │       └── series_workspace.py        # 标准化子项目路径与分集审阅 Excel 工作簿生成
    │
    └── agent/                             # 【Agent 内核区（借鉴 deer-flow 子系统边界，严禁反向依赖 app/api）】
        ├── __init__.py
        ├── runtime/                       # 智能体运行引擎（原 harness）
        │   ├── runtime.py                 # 请求生命周期总控（Runtime 核心类、enabled 开关与 lifespan）
        │   ├── exceptions.py              # 运行控制异常（RunStopped / BudgetPaused / PermissionPaused / Rollover）与停止原因文案
        │   ├── decision.py                # 交互式预算/命令审批决策卡构造、授权折算与挂起等待循环
        │   ├── executor.py                # 多轮执行驱动（_open_round / execute / operation）与换轮交接提示
        │   ├── budget.py                  # 模型调用次数、工具次数、时长、Token 预算账本
        │   ├── context.py                 # 上下文窗口预算、历史折叠、统一压缩格式（context-summary/1）
        │   ├── model_gateway.py           # 模型调用前预算/权限门控与用量结算中间件
        │   ├── tool_gateway.py            # 工具执行前白名单/权限/去重/循环检测/只读并发+写盘串行中间件
        │   ├── policy.py                  # 不同任务类型（闲聊/技能交付）的执行档位策略
        │   ├── registry.py                # 能力白名单、工具超时表、技能版本冻结与运行期校验
        │   ├── recovery.py                # 工具边界检查点保存、未确定写操作拦截与断点恢复校验
        │   ├── completion.py              # 交付物摘要校验与终态判定
        │   └── windows.py                 # 各模型渠道上下文窗口容量表
        ├── llm/                           # 模型适配层（原 models）
        │   ├── factory.py                 # 模型选项汇总、协议路由、渠道工具能力后台探测缓存
        │   ├── observable_openai.py       # OpenAI 协议可观测封装
        │   ├── retry_chat_openai.py       # 带指数退避重试的 OpenAI 客户端
        │   ├── patched_anthropic.py       # Anthropic 协议适配补丁
        │   ├── patched_deepseek.py        # DeepSeek 推理/工具调用兼容补丁
        │   └── patched_minimax.py         # MiniMax 协议兼容补丁
        ├── prompts/                       # 系统提示词框架
        │   └── chat_policy.py             # 框架层提示词分段组装器（不含具体业务领域词）
        ├── app_packs/                     # 应用包扩展层（框架与产品业务解耦）
        │   ├── __init__.py                # WMD_APP_PACK 环境变量加载与注册表
        │   ├── base.py                    # AppPack / PolicySegment 抽象定义
        │   ├── framework.py               # 跨应用通用的框架级提示段
        │   ├── creation_studio.py         # 创作台专属应用包（GenUI / 图片路径 / ask_choice 策略与技能映射）
        │   └── generic.py                 # 极简通用应用包（用于验证框架纯净度与换应用切换）
        ├── tools/                         # 智能体工具集与防护中间件
        │   ├── fs_tools.py                # 本地文件与命令工具组装入口（build_local_tools）
        │   ├── fs_common.py               # LocalToolContext 上下文、路径/写入辅助与安全常量
        │   ├── fs_read_tools.py           # 只读检索工具（read_permission / list_dir / find_files / grep_files / read_file）
        │   ├── fs_write_tools.py          # 变更与发布工具（edit/write/make_dir/move/copy/delete_file / publish_artifact）
        │   ├── shell_tools.py             # 受权限与高危规则守卫的命令执行工具（run_command）
        │   ├── create_tools.py            # 创作能力工具（生图、提交/轮询视频任务、抽帧、视觉识图）与控制器内部 HTTP 客户端
        │   ├── studio_tools.py            # 创作台业务查询与绑定工具（studio_query / bind_asset_subject / update_shot_slot / assign_media_episode）
        │   ├── task_tools.py              # 计划与工作空间工具（create_task_plan / record_step_result / read_analysis_guidance / 搜索读写工作空间）
        │   ├── interaction_tools.py       # 智能推荐决策卡工具（ask_choice）
        │   ├── web_tools.py               # 联网检索与网页正文抓取工具（Serper / Tavily / DDGS）
        │   ├── tool_guard.py              # legacy 路径工具防护中间件（缓存复用、防循环、输出裁剪）
        │   ├── tool_policy.py             # 工具可缓存性、循环检测与历史保留策略
        │   ├── spill.py                   # 超大工具输出自动落盘与按段回读工具（read_tool_output）
        │   └── validators.py              # 确定性软校验器（提示词标签语法检查、媒体路径校验、视频摘要）
        ├── skills/                        # 技能解析与技能库
        │   ├── skills.py                  # 内置技能 + 自定义插件技能统一清单与 @技能 / 正文识别
        │   ├── skill_library.py           # 本地 skills/ 目录扫描、SKILL.md 读写与 ZIP 安装
        │   └── creation_guidance.py       # 内置创作指导文档加载
        ├── mcp/                           # 外部 MCP 扩展
        │   └── client.py                  # MCP Server 探测、工具发现与懒加载调用（describe_mcp_tool / call_mcp_tool）
        ├── subagents/                     # 子智能体编排
        │   └── runner.py                  # 单层子智能体执行与并行分片（spawn_subagent / run_parallel_subagents）
        └── permissions/                   # 安全权限层
            └── policy.py                  # 三档权限（仅查看 / 工作区 / 完全）、目录白名单与高危命令硬阻断
```

---

## 三、数据库与表结构清单（全部收口于 `app/persistence/`）

所有 SQLite 连接和表维护集中在 `app/persistence/`，共管理 **3 类数据库**：

| 数据库位置 | 维护文件 | 包含数据表 | 用途 |
| --- | --- | --- | --- |
| **全局智能体库**<br>`data/conversations.db`<br>（`WMD_AGENT_DB` 可覆盖） | `persistence/schema.py`<br>`persistence/engine.py`<br>`persistence/conversations.py`<br>`persistence/harness_runs.py`<br>`persistence/workspace.py`<br>`persistence/project_files.py` | `conversations`、`executions`、`trajectory_events`、`compactions`、`run_events`、`goals`、`harness_runs`、`harness_events`、`harness_checkpoints`、`harness_tool_calls`、`workspace_files`、`file_index`(FTS5)、`knowledge`、`plugins`、`workspace_locations`、`workspace_links`、`workspace_versions` | 存储对话历史、执行回执、事件投影、Harness 运行租约/检查点、工作空间文件索引与插件配置 |
| **项目级短剧生产库**<br>`<项目根>/project/production.sqlite` | `persistence/schema.py`<br>`persistence/oneclick.py` | `production_tasks`、`production_episodes`、`production_documents`、`production_steps`、`production_document_files` | 短剧一键成片的任务、分集、剧本/分镜/提示词/任务参数与工作流状态 |
| **项目级目录索引 & 镜像库**<br>`<项目根>/.workspace/catalog.sqlite`<br>`<项目根>/智能体工作区/.索引/workspace.sqlite` | `persistence/workspace_catalog.py`<br>`persistence/project_files.py` | `meta`、`files`、`file_operations`、`file_versions`（catalog）；`meta`、`files`、`links`、`versions`（镜像库） | 创作台托管的正式文档版本控制、回滚与可迁移相对路径清单 |

> **关键改进**：全局库建表已集中在 `persistence/schema.py`，在服务启动 `lifespan` 及首次连接新 DB 文件时**只执行一次**，彻底消除了原来散落在 6 个文件中、每次查询都重复执行 `CREATE TABLE IF NOT EXISTS` 的问题。

---

## 四、75 条 HTTP 接口分组速查表

所有路由统一由 `app/api/router.py` 聚合注册，接口路径与前端契约 100% 保持兼容：

| 分组 | 路由文件 | 数量 | 主要端点 |
| --- | --- | --- | --- |
| **对话** | [app/api/chat.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/chat.py) | 1 | `POST /agent/chat`（SSE） |
| **会话** | [app/api/sessions.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/sessions.py) | 8 | `GET /agent/sessions`、`PUT/DELETE /agent/sessions/{sid}`、`POST .../compact`、`GET .../trajectory`、`GET .../run`、`POST .../supplements`、`POST .../requests/{id}/cancel` |
| **运行与回执** | [app/api/runs.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/runs.py) | 12 | `/agent/runs/{active, {id}, {id}/cancel, {id}/events, {id}/supplements, {id}/recovery, {id}/resume, {id}/decision}`、`/agent/executions/{id}[/events\|/projection]` |
| **工作空间/技能** | [app/api/workspace.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/workspace.py) | 28 | `/agent/workspace/{tree, open, register, session-files, files/*}`、`/agent/knowledge*`、`/agent/plugins*`、`/agent/skills*`、`/agent/catalog/files/{id}/{versions, rollback}` |
| **一键成片** | [app/api/oneclick.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/oneclick.py) | 16 | `/agent/oneclick`、`/projects*`、`/episodes*`、`/workspace`、`/catalog-document`、`/workflow/{eid}[/batch\|/convert]`、`/upload` |
| **权限** | [app/api/permissions.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/permissions.py) | 2 | `GET/PUT /agent/permissions` |
| **系统与能力目录** | [app/api/health.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/app/api/health.py) | 8 | `/agent/health`、`/models`、`/commands`、`/catalog`、`/app-pack[/prompt]`、`/mcp/servers`、`/spill/stats` |

---

## 五、日常开发与维护定位指南

| 你想做什么？ | 直接打开哪些文件 |
| --- | --- |
| **新增/修改 HTTP 接口或入参字段** | `app/schemas/<域>.py` → `app/api/<域>.py`（若新增路由文件，在 `app/api/router.py` 注册） |
| **新增数据库表、加字段或调优 SQL** | `app/persistence/schema.py` + 对应的 `app/persistence/<域>.py` |
| **改对话流程、工具装配或系统提示词拼接** | `app/services/chat/orchestrator.py` / `app/agent/prompts/chat_policy.py` / `app/agent/app_packs/creation_studio.py` |
| **改 SSE 流式事件、报错中文提示或溢出重试** | `app/services/chat/streamer.py` + `app/core/exceptions.py` |
| **改模型渠道适配、超时或思考强度映射** | `app/agent/llm/factory.py` 及对应厂商 `patched_*.py` |
| **新增 Agent 工具或修改权限拦截规则** | `app/agent/tools/*` + 在 `app/agent/runtime/registry.py` 登记能力与超时 + `app/agent/permissions/policy.py` |
| **改预算上限、自动换轮或并发租约规则** | `app/agent/runtime/{budget,policy,runtime}.py` + `app/persistence/harness_runs.py` |
| **改短剧一键成片切集、分镜校验或批量任务** | `app/services/oneclick/workflow.py` + `app/persistence/oneclick.py` |
| **改文件解析、预览、知识库或技能上传** | `app/services/workspace/files.py` + `app/agent/skills/skill_library.py` |

---

## 六、架构红线、运行约束与自动化检验命令

> **运行边界约束**：`app/core/state.py` 中的 `locks / LIVE_RUNS / RUN_EVENTS / BG_TASKS` 与 `app/agent/runtime/runtime.py` 中的 `ACTIVE` 属于进程内内存态，适配 Creation-Studio 本地单机桌面服务模型。部署与启动必须保持**单 Worker**（禁止 `uvicorn --workers > 1`）。

为防止代码随迭代再次腐化，以下 **13 条架构红线**已写入 [tests/test_architecture.py](file:///D:/notebook/AIGC/CREATION-PIPELINE/Creation-Studio/agent_backend/tests/test_architecture.py) 自动守护：

1. `app/` 根目录只允许 `__init__.py`、`main.py` 与 6 个标准子包目录（`agent / api / core / persistence / schemas / services`）。
2. `app/main.py` 行数严格控制在 **< 100 行**。
3. `app/persistence/` 之外禁止出现 `import sqlite3`；全库 `CREATE TABLE` / `CREATE VIRTUAL TABLE` 仅允许出现在 `app/persistence/schema.py`。
4. `app/persistence/engine.py` 每次新连接均强制开启连接级 `PRAGMA foreign_keys=ON`（含命中初始化缓存后的复用连接）。
5. `app/core/` 严禁向上依赖 `agent / api / services / persistence / main`。
6. `app/persistence/` 严禁向上依赖 `services / api / main`。
7. `app/services/` 严禁反向导入 `api / main`。
8. `app/agent/` 严禁反向导入 `app.api`、`app.main`、`app.services.chat.{orchestrator,streamer}`、`app.services.oneclick`。
9. 已拆解的核心模块行数护栏：`runtime.py ≤ 450`、`fs_tools.py ≤ 150`，拆分出的子模块均 `≤ 450` 行。
10. OpenAPI 契约护栏：核心 JSON 接口须暴露显式 Pydantic `response_model` schema（当前已覆盖 29 条核心路由）。
11. 全库禁止出现 `def router_for(...)` 依赖闭包反模式，统一使用 `Depends(project_id)`。
12. 废弃模块 `oneclick.py` / `oneclick_sql.py` / `oneclick_upload.py` 不允许回归。
13. `app/` 下所有 Python 源码统一采用 LF 换行符与 Ruff 规范格式。

### 常用检验命令（在 `agent_backend/` 目录下运行）
```bash
# 运行全量回归与架构守护测试
.venv/Scripts/python.exe -m pytest -q

# 单独运行架构边界守护测试（13 条）
.venv/Scripts/python.exe -m pytest tests/test_architecture.py -v

# 检查代码风格与格式（已内置于本项目 .venv）
.venv/Scripts/ruff.exe check app tests
.venv/Scripts/ruff.exe format --check app tests
```
