# 工业设备报修系统

面向工业设备运维的手册检索和工单系统。选中机台后可查报警、核对手册页码、生成报修草稿，再由人工确认并完成派单、维修和验收。基于 FastAPI、PostgreSQL、Redis 和 Docker Compose，可选用本地 Ollama 模型。

[Docker 启动](#docker-compose) · [首次试用](#首次试用) · [评测与复跑](eval/README.md) · [技术设计](technical_design.md)

## 从机台开始报修

登录后在「报修助手」选择机台，用自然语言提问或发起报修。例如「OCF，一启动就停机，帮我报修」或「这台机有没有活动工单？」。助手绑定机台和该型号最近发布的手册，先读设备台账和活动工单，再按本轮请求决定直接回答状态、按手册取证或生成草稿。手册引用继续保留条目和 PDF 页码。没有同型号已发布手册时，会给出提示，员工仍可通过报修表单提交现场情况。

| 请求 | 助手行为 |
| --- | --- |
| 查询故障或处理方法 | 按绑定手册检索并核对引用。描述不够明确时可继续补充报警码。 |
| 查看当前处理进度 | 返回机台状态和有权查看的活动工单。对其他人的工单只提示已有报修在处理。 |
| 拟一张报修工单 | 发现活动单时先提示。没有活动单且查到明确的手册条目时，生成绑定该机台的草稿。 |

报修意图由后端的有界规则识别，含糊或否定的报修请求走只读路径。机台和活动工单查询各留一个工具步骤，手册检索与回答或草稿另有两步上限。问答可以使用本机模型。查状态与精确报警码拟单可以离线完成。词法、向量、混合和重排对比仍可在独立面板查看。

正式建单须人工确认。写入时在同一个 PostgreSQL 事务内核对草稿、锁定机台、复查活动工单、写入工单和创建日志，并联动机台状态。确认同一请求时复用原幂等键。两个会话同时确认同一机台的草稿时，仅一个能建单。活动工单的编号和状态只在当轮核对权限后返回，对话历史保留处理提示。

已有数据库先运行 `alembic upgrade head` 升级到 `20261127_07`。新会话可以用 `POST /api/v1/agent/threads` 传 `device_id`，后续在会话流式接口使用默认 `auto` 意图。已有按手册创建会话的请求继续可用。回归测试覆盖断网回执丢失、两人同时确认、机台绑定和工单权限，见 [设备 Agent 流程测试](tests/test_repair_agent_flow.py)。

模块一保留了原 Demo 的手册检索、报警引用和工单草稿。员工可以从设备台账发起报修，维修员处理当前指派的工单，主管负责台账、手册、指派和验收。FastAPI 使用 PostgreSQL 保存业务数据，Alembic 管理数据库结构。

模块二接入了 PDF 导入和本机 AI 问答。主管上传故障章节并审核发布，三个角色都能按型号和手册版本检索报警、查看原文页码和提问。查询结果可以继续用于报修工单。

模块三增加了并排检索对比、固定题集评测、可控 Agent、运行追踪和 Docker Compose 部署。网页中的「检索与助手」可直接体验。

## 首次试用

按下方 [Docker Compose](#docker-compose) 启动并导入自带的示例数据。打开 `http://127.0.0.1:18010/`，接口文档在 `http://127.0.0.1:18010/docs`。运行环境中的账号由你在本地创建。登录状态保存在当前页面，刷新页面后需重新登录。

1. 以主管身份登录，在「设备台账」建一台 `ATV320` 机台，例如编号 `DEMO-ATV320`。切换到员工账号，选择 ATV320 示例手册查 `OCF`，核对引用页码 413。
2. 在「报修助手」选择这台机台，输入「现场显示 OCF，一启动就停机，帮我报修」。核对草稿的报警码、引用和机台，点击确认后创建工单。
3. 切换主管账号，打开工单，把它指派给值班维修员。
4. 以维修员身份开工并提交处理结论。设备保持维修中，直到主管验收。
5. 切回主管验收关闭工单，检查设备状态恢复为可用，工单详情可查看各次操作日志。

### 试用 PDF 导入和问答

1. 主管在「手册管理」展开「导入 PDF 手册」，选取带文字层的施耐德 ATV 故障章节，填写型号、版本和 PDF 页码。单次处理最多 40 页，文件最多 25 MiB。
2. 核对草稿的提取条数和 PDF 原件，然后发布。同一 PDF 的 SHA-256 只登记一次。完整评测使用的型号、版本和页码区间见 [评测文档](eval/README.md)。
3. 导入并发布评测指定的 ATV320 完整手册后，选择 `atv320-full-v06`。用报警码模式查 `SCF5`，点击「查看 PDF 原文」，跳到 PDF 第 417 页。启用本机模型后，可输入「供电电压偏低时，手册里对应什么故障？」体验带引用问答。

页码从 PDF 第一页算起，引用链接指向报警条目的起始页。问答只读取所选已发布手册的候选条目，后端核对模型选择的编号并从存档的提取文本附上引文。型号冲突、资料不足和模型不可用时，页面会给出对应提示。

### 试用检索对比与助手

1. 在「检索与助手」选择 `atv320-full-v06`，输入「供电电压偏低」，点「对比检索」。页面并排展示词法、向量和混合三组候选及实际策略。
2. 选择助手任务「生成工单草稿」，输入 `SCF5` 加现场现象。把预算设为 1 步可看到停止原因。改为 2 步后可以将草稿送入报修编辑器，正式工单仍通过确认按钮提交。
3. 在运行结果中核对运行编号、请求编号、工具和耗时。运行记录只存这些诊断元数据，由发起人和主管查看。

词法检索沿用型号和报警码约束。向量检索使用本机 `qwen3-embedding:0.6b` 的余弦相似度，混合检索用倒数排名融合。向量按手册、嵌入模型及内容摘要持久化到 PostgreSQL，各 worker 共享。当前目录每份手册至多 500 条，按授权范围做精确排序。模型不可用时返回实际执行的词法策略和降级原因。[Ollama 向量接口](https://docs.ollama.com/api/embed)

## 从源码启动

需要 Python 3.11 或更新版本，以及 PostgreSQL 17 或更新版本。在项目根目录运行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

先创建数据库及迁移、应用运行账号。连接 URL 由环境注入，可用 PostgreSQL 的密码文件或部署密钥管理保存密码。用有建表权限的账号运行迁移，`REPAIR_DATABASE_RUNTIME_ROLE` 设为已经创建的运行角色。单人开发也可用数据库所有者兼作运行账号，并省略运行角色变量。

```powershell
$env:REPAIR_MIGRATION_DATABASE_URL = 'postgresql://repair_owner@127.0.0.1:5432/device_repair'
$env:REPAIR_DATABASE_RUNTIME_ROLE = 'repair_app'
$env:REPAIR_ADMIN_DATABASE_URL = $env:REPAIR_MIGRATION_DATABASE_URL
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m admin user-create --username supervisor --display-name '维修主管' --role supervisor
.\.venv\Scripts\python.exe -m admin import-manuals --actor supervisor
```

用同一个账号命令创建 `employee`、`technician` 角色的试用账号。交互式命令会隐藏密码输入，自动化可用 `--password-env` 指定存放初始密码的环境变量。停用或调整角色使用 `python -m admin user-update`。在单独的运行终端设置连接和签名密钥，再启动应用。

```powershell
$env:REPAIR_DATABASE_URL = 'postgresql://repair_app@127.0.0.1:5432/device_repair'
$env:REPAIR_JWT_SECRET = .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8010 --no-proxy-headers
```

主管登录后即可登记机台。原 `data/manuals.json` 的手册 ID、报警条目和出处保留。当前预览已将旧工单库备份到只读的 `.runtime/archive/work_orders.sqlite3`。既有 SQLite 工单缺少机台和报修人信息，需要核实这些信息后才能单独导入。

现有模块一数据库使用同一个 `alembic upgrade head` 命令就地升级，运行权限仍通过 `REPAIR_DATABASE_RUNTIME_ROLE` 授予。导入的 PDF、SHA-256、页码区间和报警索引随同手册在 PostgreSQL 内提交。普通账号可读取已发布原件，归档手册的原件可继续从有权查看的历史工单打开。

问答使用本机 Ollama，默认模型为 `qwen3.5:9b`，地址为 `http://127.0.0.1:11434`。可用 `REPAIR_OLLAMA_MODEL` 和 `REPAIR_OLLAMA_URL` 指定已下载的本地模型及回环地址。模型离线时仍能精确查码、检索和提交工单。 [Ollama 结构化输出文档](https://docs.ollama.com/capabilities/structured-outputs)

### 流式问答和报修确认

「手册查询 → AI 问答」先显示检索进度，再逐段显示本机模型发送的正文预览。服务端核对手册原文和引文来源后提交最终结果。可以停止生成，断开连接会关闭正在读取的上游流并释放额度。报警码直查完成后直接显示来源。 [SSE 规范](https://html.spec.whatwg.org/multipage/server-sent-events.html) · [Ollama 流式响应](https://docs.ollama.com/api/streaming)

「检索与助手」在所选手册版本下保存私有对话。界面可以恢复最近会话或新开对话。精确查到一个报警后，「那怎么处理？」一类追问会沿用最近一条能够核对的报警，并用该条目的原文回答新问题。缺少足够证据时会返回资料不足。明确指定新报警的消息按新报警处理。返回最近 8 轮，读写按会话所有者限制。

生成报修草稿会把会话停在待确认状态。选择匹配机台并确认后，草稿审批、工单写入和机台状态联动在同一事务内完成。相同请求使用原幂等键可安全重试。放弃草稿后可以继续追问。Alembic `20261127_06` 新增会话、轮次和草稿表。

流式入口包含 `POST /api/v1/ask/stream`、`POST /api/v1/agent/runs/stream`、`POST /api/v1/agent/threads/{thread_id}/turns/stream`。成功事件依次为 `progress`、`retrieval`、可选的 `text_delta`、适用时的 `citations`、`final` 和 `done`。流内失败使用 `error` 和 `done`。原有 JSON 接口继续提供兼容入口。

### Cross-Encoder 重排

混合检索可选本地多语 MiniLM。模型对固定 RRF 候选中的查询和条目配对打分。报警码直查、范围校验和不足两条候选的请求跳过重排。模型不可用时保留 RRF 顺序，响应 `rerank` 记录状态和耗时。

| 46 题热运行 | RRF | RRF + Cross-Encoder |
| --- | ---: | ---: |
| Recall@3 | 94.44% | 88.89% |
| MRR@3 | 0.9306 | 0.8843 |
| 检索 P95 | 100.78 ms | 346.54 ms |

候选池逐题相同，共 19 题实际重排，27 题跳过。根据本轮对照，`REPAIR_RERANK_DEFAULT` 保持 `0`。「混合检索重排」可以单次手动启用。原生预览用 `REPAIR_RERANK_MODEL_DIR` 指定本机经校验的模型目录。模型出处、完整报告与复跑命令见 [评测说明](eval/README.md)。

向量模型由 `REPAIR_EMBED_MODEL` 配置，默认 `qwen3-embedding:0.6b`。将变量设为空可显式禁用向量后端。运行状态在 `/health/live` 和 `/health/ready`。`/metrics` 提供 Prometheus 格式的 HTTP、检索与助手指标，要求主管 Bearer 令牌或应用运行环境配置的独立 `REPAIR_METRICS_TOKEN`。HTTP 响应返回 `X-Request-ID`，与助手记录和结构化日志关联。

部署时由可信接入层终止 HTTPS，并给 `/api/v1/auth/login` 配置跨进程的登录限流。应用还提供单进程的登录限流。运行环境只提供应用连接和固定 JWT 签名密钥，迁移和运维连接留在发布或运维终端。

## Docker Compose

在项目根目录运行以下 PowerShell 命令。需要 Python 3 和可用的 Docker Compose。启动会初始化 PostgreSQL、Redis、一次性 Alembic 迁移服务和应用。示例用 18010 端口。

```powershell
python docker/generate_secrets.py
$env:REPAIR_HTTP_PORT = '18010'
docker compose up --build -d --wait
Invoke-RestMethod http://127.0.0.1:18010/health/ready
docker compose run --rm migrate python -m admin user-create --username supervisor --display-name '维修主管' --role supervisor
docker compose run --rm migrate python -m admin user-create --username technician --display-name '维修员' --role technician
docker compose run --rm migrate python -m admin user-create --username employee --display-name '员工' --role employee
docker compose run --rm migrate python -m admin import-manuals --actor supervisor
```

创建账号时按提示设置密码。示例手册用于快速演示，完整 PDF 及模型配置见 [评测说明](eval/README.md)。

数据库和模型端口留在容器网络，应用默认只绑定本机。公网部署需要将应用放在有 TLS 和登录限流的接入层之后。Compose 先等待数据库就绪，再运行迁移，最后启动非 root 应用进程。应用角色与迁移角色使用独立凭据。[Compose 启动顺序](https://docs.docker.com/compose/how-tos/startup-order/)

需要在 Compose 内运行模型时，显式启动模型服务和模型初始化任务。生成与向量模型可通过同名环境变量调整。模型权重在独立持久卷中。

```powershell
docker compose --profile models up -d ollama
docker compose run --rm ollama-models
```

Docker Desktop 也可复用主机已运行的 Ollama。设置 `REPAIR_DOCKER_OLLAMA_URL=http://host.docker.internal:11434` 后重新执行 `docker compose up -d --wait`。本机 18010 端口的预览使用了这个方式，与源码版共享本地模型，数据库保持各自独立。

使用 `docker compose ps` 查看当前项目的容器状态。

## 3.1 扩展补强

| 组件 | 当前行为 |
| --- | --- |
| PostgreSQL 连接池 | 每个进程默认 1–8 条连接，等待上限 2 秒、队列上限 32。池不可用时返回 `503`。Compose 默认 2 个 worker，应用池的理论上限为 16，另为运维连接留余量。 |
| 持久化向量 | `20261127_05` 迁移增加 `manual_vector_indexes` 和 `manual_vectors`。并发冷建索引共用数据库租约。模型调用期间释放数据库连接，构建结果在一个事务中发布。默认用 SQL 做精确排序，数据库已有 pgvector 时可使用精确运算符。 |
| Redis 限流和容量 | 配置 Redis 后，登录按客户端地址共享窗口，问答和向量调用共享默认 2 个模型槽位。槽位使用可续期租约，调用结束释放，worker 异常退出后由 Redis 回收。Compose Redis 有密码和内部网络。 |

`REPAIR_DB_MODE=direct` 可切换到逐次建连用于对照。池参数由 `REPAIR_DB_POOL_MIN_SIZE`、`REPAIR_DB_POOL_MAX_SIZE`、`REPAIR_DB_POOL_WAIT_SECONDS` 和 `REPAIR_DB_POOL_MAX_WAITING` 配置。`/metrics` 的池大小及等待量按进程统计。

部署时通过 `REPAIR_EMBED_MODEL_REVISION` 标识嵌入权重的修订号。同名模型换权重时一并更新此值，服务用新键建索引。普通 PostgreSQL 与已安装 pgvector 的 PostgreSQL 都通过了精确排序对照。本次的每手册候选量使用精确排序。

Docker 预览启用 Redis。源码版可用 `REPAIR_REDIS_URL` 和 `REPAIR_REDIS_NAMESPACE` 加入共享预算，未配置时使用单进程控制。配置 Redis 后遇到故障，新登录和需要模型的操作返回 `503`，就绪探针也返回 `503`。已有有效令牌的精确查码与普通数据库查询仍可继续。所有共享同一模型容量的 worker 使用相同 Redis 命名空间和 `REPAIR_MODEL_CONCURRENCY`。

### 连接池压测

`bench.pool_compare` 用同一 PostgreSQL 数据和同一台账 GET 请求做 A/B，交替运行直连和连接池。当前报告每轮 24 并发、192 请求，运行各两轮。P95 为直连 1,160.51–1,167.26 ms、池化 163.91–189.75 ms。两种方式在本轮均无错误。连接数是定期采样的峰值，直连为 1、连接池为 3。原始数据记录了吞吐和 P50/P99，适用范围为本机的这项查询。

```powershell
# 通过本地环境提供 REPAIR_BENCH_DATABASE_URL 和 REPAIR_BENCH_PASSWORD
.\.venv\Scripts\python.exe -m bench.pool_compare --concurrency 24 --requests 192 --rounds 2 --report .runtime/pool-hardening.json
```

3.1 在 Docker 双 worker 上复跑原 46 题。138 个「题目 × 策略」组合的结果类型和引用顺序与内存版一致，预热后无策略降级。数据库检查确认 3 份索引和 180 条向量已落库。另用两个独立进程验证了登录窗口共享和模型槽位拒绝、释放后再次获准。

## 验收

在专用演示实例中按首次试用步骤建好 `DEMO-ATV320`。将三类账号的密码通过环境变量 `REPAIR_SMOKE_EMPLOYEE_PASSWORD`、`REPAIR_SMOKE_TECHNICIAN_PASSWORD` 和 `REPAIR_SMOKE_SUPERVISOR_PASSWORD` 提供给脚本。脚本会用这台机台创建并关闭一张测试工单。

```powershell
python tests/public_demo_smoke.py --base-url http://127.0.0.1:18010 --asset-code DEMO-ATV320
```

[空环境验收记录](eval/evidence/clean-start-smoke.md)

测试需要单独的 PostgreSQL 测试实例。测试账号需有创建临时数据库的权限。为每个用例自动创建、迁移和清理一个独立数据库。运行下面的命令前，在 `REPAIR_TEST_DATABASE_URL` 中填写该测试实例的连接 URL。

为 Redis 集成测试提供独立 Redis 的 `REPAIR_TEST_REDIS_URL`。可选的 pgvector 路径测试使用装有扩展的 PostgreSQL 测试实例。

如需运行两条完整手册解析测试，请从 [评测说明](eval/README.md#复跑准备) 获取对应 PDF，分别以 `ATV320_NVE41295_06.pdf` 和 `ATV340_NVE61643_11.pdf` 命名，放在 `.runtime/vendor-test-pdfs/`。默认缺少这两份文件时，测试会跳过这两个用例。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q --basetemp .runtime/pytest
```

| 步骤 | 验收内容 |
| --- | --- |
| 1. PostgreSQL 与迁移 | Alembic、表约束、旧手册导入及重复导入 |
| 2. 认证与 RBAC | 登录、凭据失效、停用和改角色、接口权限 |
| 3. 台账与手册 | 登记和修改设备、手册发布和归档、检索、引用页码及草稿 |
| 4. 工单流程 | 角色动作、状态机、机台联动、日志和引用快照 |
| 5. 并发与原子幂等 | 重复提交、建单与退役冲突、改派与开工冲突、事务回滚 |
| 模块二 | 增量迁移、原件权限、PDF 导入与幂等、型号约束、问答引用校验及离线降级 |
| 模块三 | 策略对比与降级标记、Agent 预算和运行记录权限、指标访问权限、健康检查、固定题集评测 |
| 扩展补强 | 连接复用与超时、独立 worker 复用共享向量、Redis 登录与模型配额、依赖故障响应 |

字段、状态码和并发约束见 [模块一技术设计](stage1_spec.md)。

46 道固定题按同一个手册和问题分别运行三种检索策略，报告区分实际策略、报警码快捷路径和降级结果。可用 `--require-effective` 和 `--min-paired-hybrid-recall` 做回归门槛。 [评测命令与指标口径](eval/README.md)

### 本机实测

使用 `qwen3-embedding:0.6b` Q8_0 和 `qwen3.5:9b`，先预热三个手册，再运行 46 道固定题。三种排序器共同实际处理 24 道题，其中 19 道为有答案题。总体 Recall@3 涵盖 36 道有答案题和共享的报警码快捷路径。无答案判断按 10 道负例统计。

| 策略 | 总体 Recall@3 | 共同实际运行 Recall@3 | 无答案判断正确率 |
| --- | ---: | ---: | ---: |
| 词法 | 84.7% | 71.1% | 90% |
| 向量 | 97.2% | 94.7% | 80% |
| 混合 | 94.4% | 89.5% | 70% |

本轮无降级、无跨手册引用。受控助手的 14 道问答题中，13 道满足预期状态和引用检查。另有一题返回了回答，但没有命中标注的证据。前次冷跑发生一次向量降级，作为独立运行记录保留。

公开的逐题数值和模型信息见 [重排对照报告](eval/evidence/rerank-ab-summary.json)。
