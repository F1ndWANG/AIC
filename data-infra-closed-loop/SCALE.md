# Data Infra 架构、操作契约与规模化边界

## 1. 逻辑分层

| 层次 | 当前代码 | 数据和职责 |
|---|---|---|
| 接入 | core, bulk, video, service | 业务事件、稳定事件 ID、JSONL 持久化位点、媒体摘要 |
| 数据平面 | storage, core | SQLite/PostgreSQL 元数据、文件/S3 内容寻址对象、原始视频 |
| 质检与标注 | worker, core, annotation_view | 租约、隔离、个人权限、同轮投票、仲裁、无法判断 |
| 数据版本 | core, models | 固定标签与特征协议、磁盘暂存、分片清单、成员索引 |
| 模型 | core, models | 可复现基线、训练导出、可移植模型登记、评估和部署 |
| 流程控制 | workflow, canary | 持久化阶段、恢复、审批、灰度随机化与验收 |
| 观测与恢复 | drift, monitor, maintenance, snapshot | 数据漂移、阈值告警、完整性对账、跨后端逻辑快照恢复 |
| 工作台 | service, console | 运维、标注、独立复核三个界面，审计员 API 独立 |

各生产业务应先确定 feature_schema（处理代码、配置、维度、语义）、任务标签规范和可信反馈源。当前系统支持同维数值特征的三分类模型。现成视频处理仅提供 PTS 时序统计和首段抽帧指纹，用于基础设施实例。

## 2. 状态、幂等与时间

- 接入事件 ID 对应不可变载荷；同 ID 不同摘要会拒绝。批量接入先写对象，再在一次元数据事务登记每个成员和任务。对象留存可能先于元数据登记，但读消费者只认发布索引。
- `import-jsonl IMPORT_ID file --batch-size 100` 对完整文件 SHA-256 定位，逐批持久化字节位点、行数及事件数；位点和入库同事务。重复命令恢复未提交批次。文件内容改变必须使用新导入 ID，已存在事件仍按原 ID 幂等。
- 质检任务 PENDING → RUNNING → SUCCEEDED / QUARANTINED。租约到期可重领，旧 token 无法完成。PostgreSQL 的领取使用 FOR UPDATE SKIP LOCKED，参考 [PostgreSQL 16 SELECT](https://www.postgresql.org/docs/16/sql-select.html)。SQLite 使用短写事务。
- 业务 event_time、数据库 created 与 feedback.available_at 分开保留。选数排除截止时间后入库的事件、预测或标签。当前状态、数据许可和已发布划分也会影响当时可选范围；这不是任意历史时间的完全快照重放。
- 业务反馈只作候选证据，标注需独立复核。标注修订不可覆盖，迟到的较小修订不会覆盖较大修订。无法判断以独立结果保存，不映射到负类。
- 普通元数据写事务仍以 PostgreSQL advisory lock 串行，保护发布、权限、模型路由和协调器状态。耗时的内容写入、训练及模型读取已移到写锁之外。这仍是参考部署，热点发布事务和全局元数据锁需压测后进一步拆分。

## 3. 数据版本和用途治理

`usage` 支持 train_eval、eval_only、analysis_only、revoked，过期时间为带时区 ISO 8601。缺失字段在兼容模式中默认为 train_eval（仅用于旧数据和示例），设置 CLOSEDLOOP_REQUIRE_POLICY=1 后新事件必须明确用途。`restrict` 只允许缩小用途或提前过期时间。已发布版本保留历史；训练、数据导出、验证、模型部署和新推理会检查用途限制。禁止使用训练依赖的数据时，受影响模型的新推理也会被阻止。保留计划定位撤回数据和版本引用，不自动做不可逆的物理删除。

新数据集冻结对象哈希、标注修订、类别、来源、同源组、原件摘要和特征协议。发布通过磁盘暂存对成员排序，单次元数据事务登记版本、成员索引和划分锁。超过 shard-size 的版本以不可变根清单引用小分片，训练逐页读取。默认阈值 1,000，可配置 1–10,000。历史 v1/v2 清单仍可读取。对于 v3，lineage 返回根清单（含分片哈希）；可以用 iter_members 分页读取成员。大生产表可进一步迁移至 Iceberg/Parquet 快照；当前根索引和最终元数据事务仍随成员规模增长。

同一 group_id、相同特征字节摘要和媒体原件摘要不得跨训练/验证/测试划分。近重复筛查使用首段灰度 dHash 和分带候选检索，已发现候选由人工确认同源组。它尚不覆盖任意剪辑、镜头重排和全库近重复索引；不能当作零泄漏证明。历史旧版本的媒体划分锁未自动补写。

## 4. 批量挖掘、标注和工作台接口

候选池包括已复核错误（含高分错误）、反馈分歧、不确定分数、新来源覆盖、随机抽样。使用键集分页、有限扫描和有界抽样候选池，记录种子、截止时间、原因、参考版本、扫描规模和截断标记。置信分数未做业务校准，随机配额的入选概率没有估计，不能直接用候选集错误率推断总体风险。

API 请求均使用 Authorization Bearer 凭证。POST 请求 body 为 JSON 对象，最多 1 MiB；批量事件最多 1,000。服务权限按角色分开，标注与复核使用个人身份，API 严格分派模式下只能查看和处理已分派轮次。

| 接口 | 角色 | 参数 |
|---|---|---|
| POST /v1/events | writer | 事件对象 |
| POST /v1/events/batch | writer | events 数组 |
| POST /v1/predictions | inference | sample_id/request_id |
| POST /v1/feedback | feedback | feedback_id/prediction_id/label/source/available_at |
| POST /v1/samples | operator | after（可选） |
| POST /v1/annotations/assign | operator | sample_id/revision/voters/reviewer |
| GET /v1/annotations/tasks | annotator | 无 |
| GET /v1/annotations/review-tasks | reviewer | 无 |
| POST /v1/annotations/detail 或 review-detail | 对应人员 | sample_id/revision |
| POST /v1/annotations/media 或 review-media | 对应人员 | sample_id/revision |
| POST /v1/annotations/vote | annotator | sample_id/revision/label/reason/confidence |
| POST /v1/annotations/review | reviewer | sample_id/revision/arbitration/reason/unresolved |
| POST /v1/reports/holdout | auditor | run_id |
| GET /v1/status、/v1/queue、/metrics | operator | 无 |
| POST /v1/data/policy、/v1/data/restrict | operator | sample_id，限制时附 usage/reason/expires_at |

label 为 0/1/2 或 null（弃权并记录原因）。confidence 为可选主观置信度，独立复核员可看各投票及原因；普通标注员不显示其他人的投票。复核先检查所有分派任务完成，冲突需仲裁理由；unresolved=true 保存无法验证的结果。只能访问本人分派证据；32 MiB 视频预览通过授权 API 和摘要校验。该方式适合短视频工作台，大对象浏览需接入实际 CDN/授权流媒体服务。直接数据库和可信 CLI 的权限需另行隔离。

本机 /console 提供运维、标注和复核界面。访问令牌只在当前网页内存，不放入 URL 和持久化浏览器存储。OIDC、组织级身份治理和外部标注系统可按已有环境集成；目前不依赖这些系统。

## 5. 协调器与在线灰度

```mermaid
flowchart TD
 M["MINE"] --> A["ASSIGN / WAIT_LABELS"]
 A --> P["PUBLISH"] --> T["TRAIN"] --> E["EVALUATE / COMPARE"]
 E -->|通过| H["APPROVE_CANARY"] --> C["START / WAIT_CANARY"]
 E -->|未通过| R["REJECTED"]
 C -->|成熟且通过| Q["APPROVE_PROMOTION"] --> S["PROMOTE / SUCCEEDED"]
 C -->|不足或回归| R
```

workflow 的配置绑定当前基线、参考发布、候选截止时间、各阶段业务 ID。创建相同 workflow ID 要求相同配置。多协调器共享数据库，领取、心跳续租、失效接管和阶段检查点持久化。训练、挖掘、离线评估、灰度和部署操作使用固定业务 ID；在副作用登记后检查点提交前中断时，恢复复用已有产物。运行失败有界退避，业务门禁拒绝与系统异常分开。过期 Worker 无法推进状态或晋升模型。停在人工标注或审批时不应占用执行资源。

运维可用 CLI workflow create/status/approve/cancel/serve/tick，或以下 API：

| 接口 | 参数 |
|---|---|
| GET /v1/workflows | 最近 100 个工作流 |
| POST /v1/workflows/create | workflow_id/configuration |
| POST /v1/workflows/status | workflow_id |
| POST /v1/workflows/approve | workflow_id/gate（canary 或 promotion）/note |
| POST /v1/workflows/cancel | workflow_id |
| GET /v1/experiments | 最近 100 个灰度 |
| POST /v1/experiments/report | experiment_id |
| POST /v1/experiments/promote 或 cancel | experiment_id |

灰度只对离线门禁通过、基线未变的候选开放，固定同源 group_id 的分流。已发布划分中的样本不计入在线实验。每个独立组只统计首次有效预测，预先约定可信反馈源及成熟截止时间，冲突和缺失反馈计入覆盖率分母。按组记录两臂准确率、置信区间、差值、保守缺失标签界和内部预测 p95 时间；覆盖率、样本量和差值门禁不通过时停止实验、保留正式基线。

置信区间采用 Wilson 区间及两独立比例差的 Newcombe 形式；假设随机化分组独立，实际业务仍需检查组间干扰、反馈缺失机制和统计功效。观察窗口内可取消实验；晋升前重新验证用途与活动基线。晋升后回滚可恢复上一正式部署。请求 ID 的重复推理返回原记录，不会因版本切换重新归因。

## 6. 模型接入与评估

默认内置最近质心模型流式估计训练均值，验证集在门禁独立计算，训练过程不读取测试成员特征。只有 auditor API 或可信运行环境的 test-report 命令执行正式测试报告。

外部训练器使用以下接口：

```bash
python3 -m closedloop export-dataset RELEASE train train.jsonl
python3 -m closedloop export-dataset RELEASE validation validation.jsonl
python3 -m closedloop register-model RUN_ID RELEASE model.json
```

model.json 当前支持安全可移植三分类线性模型格式：

```json
{
  "algorithm": "linear_softmax_v1",
  "manifest_hash": "<导入结果中的实际摘要>",
  "feature_schema": "<训练协议>",
  "weights": [[0.1,0.2],[0.3,0.4],[0.5,0.6]],
  "bias": [0.1,0.2,0.3],
  "provenance": {"code_ref":"git-commit","environment":"container-digest","configuration":{"epochs":10}}
}
```

登记计算独立验证指标，校验维度、有限数值、数据清单摘要；来源字段由可信外部训练器提供，不能自行证明训练真实性。导入后走相同 evaluate、deploy / canary-start 流程。复杂深度模型需实现明确的安全推理协议和训练平台适配；当前不加载任意可执行序列化模型。修复错误训练标签时可用指定修订发布新版本，比较时需声明是标签修订实验；自动增量工作流要求基线训练成员和验证标签不变。

## 7. 部署、扩展与监控

本地依赖 Python 3.9+。Dockerfile 提供 Python 3.12、FFmpeg、PostgreSQL/S3 SDK 和 Gunicorn。
生成开发配置（已有文件会拒绝覆盖），然后运行 Compose：

```bash
python3 -m closedloop.devconfig
docker compose up -d --build --scale worker=4
docker compose logs coordinator
docker compose exec -T worker python -m closedloop --root /runtime status
```

开发 Compose 共享一个 PostgreSQL 数据库和对象卷，提供 API、协调器、持续 Worker、monitor。多主机使用同一对象存储而非各自主机盘，所有节点配置一致。生产密码与身份凭证从已有密钥管理系统注入；开发 .env 仅用于本机。配置项：

| 环境变量 | 内容 |
|---|---|
| CLOSEDLOOP_POSTGRES_DSN | 专用数据库 DSN；缺省使用 SQLite |
| CLOSEDLOOP_S3_BUCKET | 预创建桶；缺省使用本地对象目录 |
| CLOSEDLOOP_S3_ENDPOINT / PREFIX | 自定义 S3 兼容端点与项目隔离前缀 |
| AWS_DEFAULT_REGION / SDK 凭证链 | S3 凭证配置 |
| CLOSEDLOOP_TOKEN_* | writer、inference、feedback、operator、auditor 独立凭证 |
| CLOSEDLOOP_IDENTITIES_FILE 或 IDENTITIES_JSON | 标注个人 ID → role/token |
| CLOSEDLOOP_REQUIRE_ASSIGNMENTS | 服务工厂默认 1 |
| CLOSEDLOOP_REQUIRE_POLICY | 严格数据用途要求，开发示例默认 0 |

S3 对象使用条件 PUT 防止覆盖，读取校验摘要。视频以流式单次 PUT 保存原件，受对象服务单次写入大小限制；超大对象需使用经过验证的 multipart 方案。/healthz 是进程存活，/readyz 检查数据库与 S3 桶访问。API 端口开发模式绑定本机，跨主机服务需内部 TLS 网关、限流、网络隔离和密钥轮换。数据库连接与全局写锁需要按负载调优。

monitor --watch 周期记录队列阈值及告警 JSON，/metrics 提供 Prometheus 格式。ops/prometheus-alerts.yaml 可交给实际 Prometheus，设置 operator 凭证抓取 /metrics，集成现有告警路由。容器日志不等于业务通知交付。

扩展容量时应以实测决定：
- 原件总存储 = 累积日新增对象字节量 × 保留天数 × 副本或纠删码开销。
- 峰值处理资源由峰值事件率、每任务计算时长、失败重试和目标延迟确定。
- 热路径避免把媒体字节放入数据库，对高频元数据使用联合索引，以不可变分片供训练顺序读取。
- 已达到单库锁、表规模、历史扫描或对象请求瓶颈时，再按需求引入分区/独立事件流、大数据处理引擎、湖仓和特征存储。Kafka / Flink / Iceberg / Feast / MLflow / Label Studio 在调研中是可选技术路径，本项目未声称已经部署它们。

## 8. 验收、完整性与恢复

```bash
python3 -m unittest discover -s tests -v
python3 -m closedloop.integration --events 10000 --skip-video
python3 -m closedloop.maintenance integrity
```

配置好专用空 PostgreSQL 数据库以及 S3 桶后，显式 `python3 -m closedloop.integration --external --events 200`，验证实际后端与 FFmpeg。要测试双向迁移，另设 `CLOSEDLOOP_RESTORE_DSN`（新空数据库）及 `CLOSEDLOOP_RESTORE_S3_PREFIX`（同桶内独立空前缀）；验收将先从 PostgreSQL/S3 导出，恢复到 SQLite/文件，再将该本地快照恢复到外部目标。该命令会在测试数据库保留合成数据，不清除已存在资源。[CI 定义](../.github/workflows/data-infra-ci.yml) 的 Compose smoke 通过真实 HTTP 调用，外部后端任务使用隔离的 PostgreSQL 16、SeaweedFS S3 兼容服务及 FFmpeg。

integrity 核查事件与样本、样本与质检任务、对象摘要、原件摘要、标签修订和清单索引。生产写入期间结果不是单时点视图，大型全量核查建议在一致快照上运行。maintenance backup/restore 提供 SQLite + 本地对象的一致快照与校验恢复；snapshot export/restore 则提供后端无关的逻辑快照。

### 8.1 逻辑快照及迁移保障

| 阶段 | 保障 |
|---|---|
| 获取一致视图 | SQLite 读事务；PostgreSQL REPEATABLE READ READ ONLY；显式确认 27 张业务表，无静默漏表。 |
| 导出 | 逐表 JSONL、列名及行数；元数据引用的不可变 JSON 对象与原件逐块校验 SHA-256；完成前保留 `.incomplete`。 |
| 恢复 | 校验路径、格式版本、schema 指纹、文件摘要；只允许隔离的空元数据库，先内容寻址写对象，再按依赖顺序同事务登记数据。 |
| 恢复后 | 全量引用对账；失败回滚元数据（可能保留待调查的无引用对象）；活动部署、标签、版本和血缘保留；运行中租约过期重领，旧提交被拒绝。 |

逻辑导出不会复制凭证、PostgreSQL WAL 或存储服务内部配置。快照应来自可信位置，SHA-256 防误损而非对抗有权限重写文件及清单的攻击者。正式迁移前先停止旧服务的生产输入和协调器，确保唯一写入方，重新设置业务密钥和数据授权。源对象在备份期间需要保持不可变、不得物理清理。大型全量导出会持有数据库快照并逐个读取对象，需预留元数据版本保留空间、备份磁盘与对象 I/O 预算；不是增量快照服务。PostgreSQL/S3 的实际备份策略（PITR、版本、保留与跨区域恢复）要与用户拥有的基础设施配合完成故障演练。实际 RPO/RTO 和生产容量不从本地测试推算。
