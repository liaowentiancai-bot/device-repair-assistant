# 设备手册与报修工单系统技术设计

系统版本为 `3.1.0`，覆盖设备台账与工单、PDF 手册与本地问答，以及检索对比、可控 Agent、评测和 Docker 部署。应用使用有界数据库连接池、共享向量索引和 Redis 跨进程配额。接口字段、状态转换和测试可分别通过各节末尾的源码入口核对。

## 1 总体架构

浏览器提供登录、手册查询、台账、工单和检索对比页面。FastAPI 校验输入和身份，调用业务服务操作 PostgreSQL，并按需向本地 Ollama 请求问答或向量。手册索引、PDF 原件与工单记录在数据库内关联。

```mermaid
flowchart LR
    UI["浏览器工作台"] --> API["FastAPI"]
    Eval["固定题集评测"] --> API
    API --> TX["权限与工单事务"]
    API --> RAG["手册检索、问答与 Agent"]
    TX --> PG[("PostgreSQL")]
    RAG --> PG
    RAG --> Ollama["本地 Ollama"]
    API --> Redis["Redis 共享配额"]
    API --> Obs["请求日志与 Prometheus 指标"]
```

| 层 | 责任 | 源码 |
| --- | --- | --- |
| 页面 | 页面内保存访问令牌，发起查询或写入请求，展示状态、引用和草稿 | [static/index.html](static/index.html)、[static/app.js](static/app.js) |
| HTTP 接口 | 路由、输入模型、认证依赖、事务边界和响应 | [app.py](app.py)、[schemas.py](schemas.py)、[security.py](security.py) |
| 业务服务 | 台账、手册、工单状态转换和幂等 | [inventory.py](inventory.py)、[orders.py](orders.py)、[idempotency.py](idempotency.py) |
| PDF 与问答 | 上传、提取、引用、检索与问答 | [pdf_upload.py](pdf_upload.py)、[pdf_library.py](pdf_library.py)、[retrieval.py](retrieval.py)、[answering.py](answering.py) |
| 检索与 Agent | 向量和混合排序，受限工具执行，运行记录 | [hybrid.py](hybrid.py)、[agent_runtime.py](agent_runtime.py) |
| 数据与运行 | PostgreSQL 连接、版本迁移、指标、部署 | [database.py](database.py)、[migrations/](migrations/)、[observability.py](observability.py)、[compose.yaml](compose.yaml) |

业务 JSON 接口使用 `/api/v1`。认证只从 Bearer 令牌取得账号 ID，账号是否启用和当前角色由数据库确认。列表统一返回 `items`、`page`、`page_size` 和 `total`。`total` 是当前账号可见且符合查询条件的记录数，与分页内容使用同一只读事务快照。

## 2 数据模型与迁移

| 表 | 主要字段与约束 |
| --- | --- |
| `users` | 登录名、密码哈希、显示名、角色、启用状态 |
| `devices` | 唯一资产编号、名称、型号、位置、状态、版本 |
| `manuals` | 字符串手册 ID、型号、版本、来源 URL、发布状态、报警索引 JSONB |
| `work_orders` | 机台、报修人、指派人、可选的手册与报警码、引用快照、状态、版本 |
| `work_order_logs` | 工单、操作者、动作、状态与指派变化、备注。工单 ID 与工单版本组成唯一键 |
| `idempotency_records` | 操作者与幂等键组成主键。记录请求指纹、成功响应和关联资源 |
| `manual_pdfs` | 手册 ID 为主键及外键，保存 PDF 原件、唯一 SHA-256、提取页区间和可选原始 URL |
| `agent_runs` | UUID 主键，保存请求 ID、发起人、手册、任务、策略、状态、工具步骤和耗时 |
| `manual_vector_indexes` | 手册 ID、模型名与内容指纹组成主键，记录正确的向量维数和带令牌的构建租约 |
| `manual_vectors` | 每条报警的规范化向量，按已发布构建索引关联，在事务中整体生效 |

PostgreSQL 要求 17 或更新版本。Alembic 迁移依次创建模块一数据结构、增加 PDF 原件表、允许手册的规范站内 PDF URL、增加 Agent 运行记录和持久化向量。当前数据库版本为 `20261127_05`，应用启动和就绪检查均校验版本。

应用按 worker 管理连接池。每次事务借用一个连接，提交或回滚后归还。默认每个池有 1–8 条连接，借用等待上限为 2 秒，排队上限为 32。池耗尽返回 `503`。只读列表仍使用同一只读快照，工单写入的事务边界沿用模块一。等待模型时会归还数据库连接。 [database.py](database.py) [连接池回归测试](tests/test_db_pool.py)

业务角色的数据可见范围由服务层的查询条件实现。数据库另设迁移账号与受限的应用运行账号。带有运行账号配置的迁移会授予表所需权限，应用账号对工单日志、PDF 原件和 Agent 运行记录只有读取和新增权限。原 Demo 的 SQLite 工单保留在只读快照中。现有系统在 PostgreSQL 新建工单时关联机台和报修人。

完整字段类型、外键和模块一索引见原模块设计。 [stage1_spec.md](stage1_spec.md) [Alembic 迁移文件](migrations/versions/)

## 3 模块一 设备台账和工单

### 角色与数据范围

| 角色 | 设备与手册 | 工单范围与动作 |
| --- | --- | --- |
| 员工 | 读取未退役设备和已发布手册 | 自己报修和查看自己的工单，撤销自己尚未指派的工单 |
| 维修员 | 读取未退役设备和已发布手册 | 查看当前指派给自己的工单，开工与提交维修结论 |
| 主管 | 管理设备和手册，查询启用的维修员 | 查看全部工单，可报修、指派、改派、驳回验收、关闭或在允许状态下撤销 |

密码使用 Argon2 哈希。登录后签发有效期 15 分钟的 JWT。禁用账号或改派工单会改变后续请求的权限。无有效身份返回 `401`，缺少动作权限返回 `403`，记录不存在或超出可见范围返回 `404`。

### 工单状态与设备联动

正常流转为 `submitted → assigned → in_progress → resolved → closed`。主管可将 `resolved` 驳回至 `in_progress`，可在 `assigned` 或 `in_progress` 改派。开工前允许依权限撤销。`closed` 与 `cancelled` 为终态。

| 工单状态 | 设备状态 |
| --- | --- |
| 待指派或待开工 | `fault_reported`，已报故障 |
| 维修中或待验收 | `under_maintenance`，维修中 |
| 验收关闭 | `operational`，可用 |
| 撤销 | `out_of_service`，停用待核查 |

一台机台最多有一张活动工单。数据库用部分唯一索引兜底，工单写入在加锁后再次核对角色、归属、状态与版本。工单、设备状态联动、工单日志与成功幂等记录在同一个数据库事务提交。主管单独停用、恢复或退役设备时，同样在设备行锁内检查活动工单。

### 写请求重试

台账、手册和工单的写入命令接收 `Idempotency-Key`。服务以操作者和键占位，对请求方法、路径和规范化输入计算指纹。相同键和指纹的有效重试会在复核当前权限后重放已提交的成功响应。相同键对应不同输入时返回 `409`。写入失败时，业务改动与幂等占位随事务一起回滚。

### 主要接口

| 业务 | 方法与路径 |
| --- | --- |
| 认证与人员 | `POST /auth/login`、`GET /me`、`GET /users/technicians` |
| 设备台账 | `GET /devices`、`GET /devices/{id}`、`POST /devices`、`PATCH /devices/{id}`、`POST /devices/{id}/transitions` |
| 手册目录 | `GET /manuals`、`GET /manuals/{id}`、`POST /manuals`、`POST /manuals/{id}/transitions` |
| 查手册和生成草稿 | `POST /search`、`POST /drafts` |
| 工单 | `GET /work-orders`、`POST /work-orders`、`GET /work-orders/{id}`、`GET /work-orders/{id}/logs`、`POST /work-orders/{id}/transitions` |

页面可直接报修，也可从查询结果填充草稿。正式建单时提交机台及故障描述，以服务端选中的手册条目生成引用快照。详情、列表和日志复用工单的行级可见范围。 [orders.py](orders.py) [idempotency.py](idempotency.py) [模块一完整接口契约](stage1_spec.md#4-rest-api-契约)

## 4 模块二 PDF 手册和本地问答

### 导入与引用

1. 主管登录，向 `POST /api/v1/manuals/import` 提交 multipart 表单和幂等键。必填字段为 `file`、`manual_id`、`title`、`model`、`version`、`start_page` 和 `end_page`。`original_url` 可选，格式为厂商 HTTPS 地址。
2. 服务校验单份 PDF 上限 25 MiB，单次处理 1–40 页。页码从 PDF 第一页开始计数。提取器面向带文字层的施耐德 ATV 故障章节，解析诊断标题、报警码和可能原因。超限返回 `413`，非 multipart 请求返回 `415`，无法提取或输入校验失败时返回 `422`。
3. 解析后的报警索引与带 SHA-256 的 PDF 原件在同一事务保存，手册初态为 `draft`。成功响应为 `201`，包含手册元数据、条数和校验值。主管通过目录状态接口核对后发布。SHA-256 对完整原件计算，换一段页码重复导入同一个原件也会发生冲突。
4. 引用里包含手册型号、版本、页码和来源。导入手册的引用使用同源的 `/api/v1/manuals/{id}/pdf#page=N`，页码指向报警条目起始页。浏览器带认证获取原件后打开带页码片段的 Blob URL。

主管可以读全部导入原件。普通角色可以读已发布原件。手册归档后，只要有一张该账号当前可见的工单引用该手册，同一个 PDF 接口就允许读取原件。普通角色的手册目录和详情只展示已发布内容。工单上的引用快照随工单存档。 [pdf_upload.py](pdf_upload.py) [ingest.py](ingest.py) [pdf_library.py](pdf_library.py)

### 本地问答

`POST /api/v1/ask` 接收 `manual_id` 与 `question`，从已发布的所选手册做词法检索。精确报警码走直查，型号冲突或多报警码问题可以要求用户澄清。需要生成时，默认用本机 `qwen3.5:9b` 对候选证据生成结构化回答。模块三的 Agent 可指定检索策略后使用同一套问答校验。

模型在响应里选择后端提供的候选编号和片段编号。后端验证编号，并附上存档文本、来源文件与页码。证据不足时提示不足。模型不可用时保留相应提示和检索候选，精确查码仍可用。 [retrieval.py](retrieval.py) [answering.py](answering.py) [问答与 PDF 用例](tests/test_module2_api.py)

## 5 模块三 检索、Agent 和评测

### 三种检索策略

`POST /api/v1/retrieve` 接收 `manual_id`、`query`、`strategy` 与可选的 `top_k`。`top_k` 默认为 3，支持 1–10。三种策略共享已发布手册、型号与报警码约束。

| 策略 | 排序方式 |
| --- | --- |
| `lexical` | 匹配中英文术语、短语与词项，按词项权重排序 |
| `vector` | 用本机 `qwen3-embedding:0.6b` 对查询和条目生成向量，以余弦相似度排序 |
| `hybrid` | 用倒数排名融合合并词法与向量候选 |

向量索引持久化到 PostgreSQL，按手册、模型和内容摘要覆盖唯一版本。`REPAIR_EMBED_MODEL_REVISION` 把同名模型权重的修订号带入缓存指纹。首次构建使用共享租约，向量全部写入且租约令牌仍有效时才在事务中发布。多个 worker 可直接复用已发布向量。

当前每份手册最多 500 条，先按所选手册和索引版本限定候选，再在数据库做精确排序。普通 PostgreSQL 使用数组点积，已有 pgvector 时可使用其精确运算符。返回值同时包含请求的 `strategy`、实际的 `effective_strategy`、候选、结果类型和 `fallback_reason`。报警码直查或数据范围保护分别标记为 `exact` 或 `guard`。向量不可用时可回退至词法并标明原因。 [hybrid.py](hybrid.py) [vector_store.py](vector_store.py) [持久化向量测试](tests/test_vector_store.py)

### 可控 Agent

`POST /api/v1/agent/runs` 接收手册、问题、任务、检索策略和步骤上限。最大步骤由调用方在 1–2 之间选择，默认 2。Agent 始终先检索，再按任务和候选状态判断是否执行第二步。

| 任务 | 步骤与输出 |
| --- | --- |
| `lookup` | 一步，返回选定手册的检索结果 |
| `answer` | 在预算和证据满足时，用检索结果生成带引用的回答 |
| `draft` | 在预算允许且精确匹配报警码时生成草稿。有多个或只有描述候选时要求用户选择 |

Agent 工具只包含检索、依据证据回答和生成草稿。正式工单通过原有工单接口由用户确认提交。Agent 运行会写入诊断记录。`GET /api/v1/agent/runs/{run_id}` 按发起人或主管授权返回运行 ID、请求 ID、策略、状态和耗时。存储内容限于这类运行元数据。 [agent_runtime.py](agent_runtime.py) [运行记录与权限测试](tests/test_agent_runtime.py)

### 日志、指标与评测

HTTP 响应的 `X-Request-ID` 可以与结构化日志和运行记录对应。`/metrics` 提供 Prometheus 格式的请求数、耗时、检索策略、Agent 工具和连接池指标，要求主管令牌或单独配置的指标令牌。指标按进程统计，可用 worker PID 区分采样。`/health/live` 检查进程，`/health/ready` 检查数据库连接、迁移版本和已配置的 Redis。 [observability.py](observability.py) [app.py](app.py)

评测在相同手册、题目和返回数量下调用三种策略。报告记录实际策略、快捷路径、降级、Recall@k、排序、无答案判断、引用及耗时，也可走受控 Agent 路径检查状态与引用。命令行支持预热和回归门槛。

已记录的本机预热运行包含 46 题。三种排序器共同实际处理 24 题，这一子集的 Recall@3 如下。

| 词法 | 向量 | 混合 |
| ---: | ---: | ---: |
| 71.1% | 94.7% | 89.5% |

同一次运行的 Agent 问答严格检查为 13/14。未通过的一题引用了 `FCF2` 第 409 页，标注证据是 `FCF1` 第 408 页。预热轮次的策略降级和跨手册引用均为零。冷跑记录包含一次向量降级。 [评测说明](eval/README.md) [固定题集](eval/dataset.json) [重排对照报告](eval/evidence/rerank-ab-summary.json)

## 6 部署与验收

Compose 先等待 PostgreSQL 就绪，再运行一次性 Alembic 迁移。迁移完成且 Redis 健康后启动非 root 的 Web 容器，默认启动两个 worker。数据库和 Redis 使用各自的持久卷与内部网络。数据库、迁移和应用使用独立权限。Web 端口默认绑定本机，预览使用 `18010`，源码版预览使用 `8010`，两套数据库彼此独立。

Redis 让不同 worker 共享登录窗口和实际模型调用的并发预算。登录桶根据客户端地址的 HMAC 归组。生成和嵌入占用同一个模型槽位集合，默认容量为 2。同一个持有者可续期租约，调用退出后释放，异常退出由 Redis 到期回收。Redis 配置后如不可用，新登录和模型调用返回 `503`。持有效令牌的精确查码与普通数据库查询可以继续。 [distributed_limits.py](distributed_limits.py) [Redis 集成测试](tests/test_distributed_limits.py)

模型可通过 Compose 的可选服务运行，也可在 Docker Desktop 上复用主机 Ollama。复用时显式配置 `http://host.docker.internal:11434`。本机预览的 Docker 版实测了从空 PostgreSQL 17 库迁移、三角色登录、PDF 导入、真实向量检索与带引用的 Agent 问答。 [compose.yaml](compose.yaml) [启动与模型配置](README.md#docker-compose)

自动化验收覆盖基础权限、工单事务、PDF、检索、评测、Agent、连接池和 Redis 配额。数据库集成使用独立的临时 PostgreSQL 库，共享配额验证使用独立 Redis。 [README 验收说明](README.md#验收) [测试入口](tests/)

## 7 源码阅读顺序

| 想读懂的路径 | 建议顺序 |
| --- | --- |
| 台账列表 | `device_list` → `DeviceQuery` → `list_devices` → 设备列表测试 |
| 提交工单 | `order_create` → `mutate` → `idempotency.execute` → `create_order` |
| 导入手册 | `manual_import` → `read_upload` → `import_pdf` → `extract_manual` |
| 问答与草稿 | `agent_run` → `agent_runtime.execute` → 检索 → 引用回答或草稿 → 运行记录 |
| 容器启动 | Compose 中的 `db` → `migrate` → `web` → `/health/ready` |

做台账练习时先从现有设备列表请求入手，沿途标出输入校验、读取权限和数据库查询分别发生在哪一层。 [app.py](app.py) [schemas.py](schemas.py) [inventory.py](inventory.py) [tests/test_app.py](tests/test_app.py)
