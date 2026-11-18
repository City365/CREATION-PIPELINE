# 项目冗余审阅与清理记录（2026-11-18）

范围：整个 CREATION-PIPELINE 的目录体积盘点；Creation-Studio 与视频管理器启动入口、静态资源、接口声明；一键成片 SQL/旧文件接口的实际依赖；Concat 引擎选择与测试引用。不是每个业务函数的完整正确性审计。

## 已完成

- 清理前扫描 89,471 个文件，合计 16,774,183,611 字节（约 15.62 GiB，文件逻辑大小，不等于磁盘实际分配量）。
- 删除 14 项可重建产物，共 **811,906,636 字节，约 774.3 MiB**。
  - `Concat/src/target/quick/incremental`：808,267,285 字节。仅增量编译缓存；保留 quick/debug 的 EXE、DLL、构建依赖和工具链。
  - 其余 13 项：第一方 Python 字节码及 pytest 缓存；逐份确认对应 `.py` 源码存在。
- 将上传解码独立到 `Creation-Studio/agent_backend/app/oneclick_upload.py`。SQL 路由直接 include 上传路由，不再构造全部旧文件系统路由再筛选一个接口。旧文件模式也复用相同实现，无复制两套校验。
- 增加清理工具 `tools/clean-rebuildable.py`：默认只预览，`--apply` 才删除；固定白名单、验证项目边界、拒绝符号链接和 Windows reparse point、保留 Git 跟踪内容、检测进行中的 Rust 编译、逐项写清单。不会清空通用 `.cache`、依赖环境或业务数据。

## 已尝试但保留

`Concat/src/target/debug/libconcat.rlib`：1,266,040,990 字节，识别为 Rust 静态链接归档。运行入口和测试引用的是 EXE，不是此归档；Cargo 可重新构建。但删除时 Windows 返回 WinError 32（文件正在使用），所以保留，没有强制解锁或停止占用进程。不能把它计入释放空间。

## 目录与引用结论

以下为清理前大小，均保留。

| 目录/文件 | 大小约 | 判断依据与处理 |
|---|---:|---|
| `Video-Generation-Manager/data` | 6.55 GiB | 主要是账号浏览器资料与下载视频。业务数据，不属于可重建缓存，不删除 |
| `Concat/src/target` | 4.79 GiB | quick/debug 承担运行与测试；仅删除明确的增量编译缓存 |
| `Creation-Studio/agent_backend/data/conversations.db` | 686.8 MiB | 会话数据库，不凭大小删除或执行 VACUUM；需另行核对归档策略 |
| `Creation-Studio/data-backup-20261026-133249` | 713.7 MiB | `tools/jianying-api/spec-jianyu.json` 仍引用其中的素材路径，不能因“backup”直接删 |
| `Creation-Studio/background-music` | 441.1 MiB | 音乐模块及剪映样例仍引用，属于素材 |
| `outputs/concat-validation` | 394.1 MiB | `Creation-Studio/src/concat-engine.js` 的 FFmpeg 搜索路径和 scratch 目录位于其中，不能整体删 |
| `Video-Generation-Manager/.cache` | 241.5 MiB | 大量带时间戳的浏览器/UI 测试目录，但含测试资料和观测结果；本轮未逐项验证是否唯一证据，保留 |
| `.venv-jianying` 与 `agent_backend/.venv` | 不合并 | 剪映与智能体分别有调用入口，依赖用途不同 |
| `_tmp_direct_send`、`_tmp_xilin_diff`、根 `.cache` | 保留 | 文档仍引用为请求/排查证据，目录名不能证明无用 |
| `Creation-Studio/web/prototypes`、`prototypes` | 保留 | 用户此前要求的设计样例，且尚未提交；没有生产引用不代表可以删除设计产物 |
| `Creation-Studio/vendor/drama-skills` | 保留 | SQL 分镜/提示词解析仍经 `oneclick.canonical.views` 调用，实际依赖 |

## 接口与代码审阅

- 静态汇总 82 个 Python 路由声明、196 处 Node pathname 分发表达式。它们是声明/表达式数量，**不是实际公开接口总数**；存在前缀拼接、动态代理和条件注册。
- 实际生产注册入口 `agent_backend/app/main.py` 使用 `oneclick_sql.router_for(project_id)`。旧模块 `oneclick.py` 的 `/document`、`/tree` 等接口未注册到生产应用。
- 旧 `oneclick.py` 仍提供请求模型、canonical 解析入口，也被旧文件模式回归测试调用。因此本轮没有把旧文件模式全部删除，更没有为减少文件数量删掉回归测试。
- 上传拆分后的回归明确检查：生产 SQL 构建不调用旧 router factory；正常 ZIP 导入与自然排序正常；跨项目请求被拒绝；ZIP 路径穿越被拒绝；OpenAPI 不暴露旧 `/document`、`/tree`。
- 没有仅凭“前端搜索不到调用”删除接口：后台任务、插件、外部客户端、动态 API 代理和离线脚本也可能调用。

## 后续值得整理，但当前证据不足以删除

1. **旧文件模式退役**：先将共享请求模型、canonical 解析入口进一步迁出 `oneclick.py`，再核对文件模式是否还有独立使用需求；迁移对应安全测试后，才能删除旧业务路由实现。本次只完成上传模块拆分。
2. **测试目录生命周期**：视频管理器多个 UI/浏览器测试使用时间戳 `.cache` 路径。应在测试成功后清理独立测试工作目录，失败时保留证据；不能对整个 `.cache` 或真实浏览器 profiles 设置统一删除规则。
3. **备份和旧素材关联**：先将仍被样例引用的素材迁移至明确的 fixture/素材目录，并验证剪映样例，再判断旧备份能否清理。真实历史备份需要保留策略。
4. **中心模块拆分**：`Creation-Studio/src/server.js` 2,850 行、`agent_backend/app/main.py` 1,075 行，多个业务路由集中注册。拆模块可改善维护，但不能以删功能达到“精简”。本轮没有顺便大规模改路由结构。

六类维护风险检查中，本轮实际确认的是不必要的旧路由构建（已处理）与生成物混杂（部分处理）。多环境、旧/新持久化并存存在明确兼容用途，不能直接判定为重复无用；其余架构风险需要单独深入审查，未给全库质量分数。

## 验证与产物

- Python：一键成片旧/SQL/上传路由、治理回归 **17 项通过**。
- Node：启动、项目隔离、代理和真实 Concat 联通 **9 项通过**，包含建工程、导入、时间线编辑、撤销、保存及预览出帧。
- 清理边界测试：2 项通过；符号链接创建因系统权限不足跳过 1 项，未宣称完成真实链接删除验证。
- 服务探测：17821、17778 返回 HTTP 200；17820 根路径返回 404，证明可响应但不代表全部 API 通过运行验收。没有重启服务；上传代码改动在后续进程重载后生效。
- 既有未提交工作与业务数据均保留。Git 提交仅包含本轮新建工具、测试、上传模块与本报告；原本未跟踪的一键成片源文件仍留在工作区，不将整套历史功能误纳入清理提交。

完整清单（忽略目录，不纳入 Git）：

- `outputs/cleanup-inventory-before.json`：文件体积盘点。
- `outputs/cleanup/20261118-175338-373420.json`：预览清单。
- `outputs/cleanup/20261118-175404-976903.json`：实际删除及失败保留清单。
- `outputs/cleanup/interface-inventory.json`：接口声明与分发表达式定位。

再次预览：`uv run --with psutil python tools/clean-rebuildable.py`。清单中的失败项必须逐项确认，不能把退出非零当作完全未执行（本次缓存已清，静态库保留）。测试运行后少量缓存会自动重建，属于正常行为。
