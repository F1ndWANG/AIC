# Kafka 接入与 Iceberg 数据发布

Kafka 消费者复用数据契约、质检 Worker、标注和发布流程。已冻结的数据集可发布成按 `split` 分区的 Iceberg 表，供外部训练系统按快照读取。

```mermaid
flowchart TD
    K["Kafka 分区"] --> C["消费批次"]
    C --> O["对象归档"]
    C --> D["接入与位点事务"]
    O --> D
    D --> A["Kafka offset 确认"]
    D --> Q["质检与标注"]
    Q --> R["冻结版本"]
    R --> L["Iceberg 快照"]
```

## 启动开发环境

在项目目录下生成开发环境文件后启动 `scale` 配置。已有 `.env` 可直接使用。

```bash
python3 -m closedloop.devconfig
docker compose --profile scale up -d --build --scale worker=2 --scale stream=2
docker compose --profile scale exec -T --index 1 stream \
  python -m closedloop.stream publish-jsonl --topic closedloop.events - < examples/events.jsonl
docker compose --profile scale exec -T --index 1 stream \
  python -m closedloop.stream --root /runtime status --stream-id dev_events
```

开发 broker 使用 Apache Kafka 4.0.2、4 个输入分区和持久化卷，监听 Compose 内网。消费者并发上限受分区数量限制。容器外可通过 `INCLUDE_SCALE=1` 构建独立镜像，或在 Python 3.12 环境安装 `requirements-infra.txt` 与 `requirements-scale.txt`。 [Apache Kafka Docker](https://kafka.apache.org/40/getting-started/docker/)

## 接入与恢复

| 环节 | 处理规则 |
|---|---|
| 来源绑定 | `stream_id` 绑定 Kafka cluster ID、topic UUID 与启动策略。消费者组为 `closedloop.<stream_id>`，同组实例共享元数据库与对象命名空间。 |
| Topic 契约 | 专用追加 topic 使用 `cleanup.policy=delete`。消费者使用 `read_committed`，具备读取、组协调及集群、topic、配置查询权限。 |
| 原始记录 | 保存 Kafka key 和 value 的原始字节及摘要。回执记录分区、offset、处理结果和样本 ID。 |
| 数据拒绝 | JSON 无效、冲突事件 ID、tombstone 和严格模式下未知契约保留在拒绝账本。状态接口只显示失败码与摘要。 |
| 消费位点 | 接入、回执和下一 offset 同事务提交。Kafka 确认在数据库提交之后执行。分配变更会更新所有权令牌。 |
| 恢复 | 使用元数据库位点和 broker 水位恢复。历史已过期、日志截断或 topic 身份变化时停止提交。新流可显式使用 `--allow-retained-start` 建立新起点。 |

`gap_offsets` 记录 Kafka offset 间隔。`read_committed` 能跳过事务控制记录及已中止事务的消息。按分区检查 `next_offset`、broker 水位和拒绝账本以定位欠账。对象或数据库写入故障保留原有位点。单条 key/value 总上限为 2 MiB，批次事务按 16 MiB 分组。 [Kafka Python 消费者文档](https://docs.confluent.io/kafka-clients/python/current/index.html) · [Kafka topic 配置](https://kafka.apache.org/40/generated/topic_config.html)

S3 接入默认在每个消费者内用 8 个线程校验并写入一批消息的内容寻址对象。本地文件默认串行。`consume --staging-workers N` 可在 1–16 间调整。批内对象全部写入后，消费者按原顺序登记事件、拒绝记录和位点。单个对象写入失败会阻断该批提交，已成功写入的不可变对象在重试时按摘要复用。CI 使用不可达的本机端口让 S3 SDK 产生连接错误，并在切回真实对象服务后从原位点消费。 [Boto3 低层客户端并发说明](https://docs.aws.amazon.com/boto3/latest/guide/clients.html)

PostgreSQL 在同一事务内批量锁定分区、查找既有回执、查询事件摘要与契约，再按依赖顺序批量写入事件、样本、用途、任务、审计和回执。分区位点随本批回执提交。批内按消息顺序处理冲突和重放。SQLite 继续逐行写入，PostgreSQL 可用 `consume --row-sql` 启用逐行参考路径。 [PostgreSQL 16 `INSERT`](https://www.postgresql.org/docs/16/sql-insert.html)

为真实集群配置 `CLOSEDLOOP_POSTGRES_DSN`、共享对象存储以及 `CLOSEDLOOP_KAFKA_BOOTSTRAP`。TLS 和 SASL 可通过 `CLOSEDLOOP_KAFKA_SECURITY_JSON` 传入 `security.protocol`、`sasl.mechanisms`、`sasl.username`、`sasl.password` 及 TLS 文件路径。使用稳定 ID 启动和检查消费进度。

```bash
python -m closedloop.stream --root runtime/business consume \
  --stream-id business_events --topic business.events --batch-size 100
python -m closedloop.stream --root runtime/business rejections business_events --partition 0 --start 0
python -m closedloop.stream --root runtime/business replay business_events \
  --partition 0 --start 0 --end 100 --to-topic business.events.replay
```

重放区间左闭右开，目标 topic 需预建。重放逐条核对原始摘要和当前数据用途，限定为策略未收紧且允许训练的已接受记录。新 topic 保留原 key/value，数据库继续以 `event_id` 幂等。重放失败后可重复执行相同区间，目标 topic 可能收到重复投递，样本实体保持幂等。

## 发布训练数据

本地开发可以用 SQLite catalog 和本地 warehouse 查看真实 Iceberg 元数据与 Parquet 文件。

```bash
python3.12 -m pip install -r requirements-scale.txt
python3.12 -m closedloop --root runtime/lake-demo demo
python3.12 -m closedloop.lake --root runtime/lake-demo publish dataset_initial
python3.12 -m closedloop.lake --root runtime/lake-demo verify dataset_initial
```

使用已配置的 PyIceberg catalog 时指定 `--catalog NAME`。发布关联原始 release manifest、特征契约、标注修订、质量证据和 Iceberg 表 UUID。提交过程中批量生成 Parquet，从单次 catalog 提交公开表。回执记录最后一个快照 ID，后续校验逐成员比较源数据和该快照。`verify` 检查训练、验证成员的完整性、重复、篡改与跨划分泄漏。test 集始终保留在闭环系统内。 [PyIceberg API](https://py.iceberg.apache.org/api/) · [PyIceberg catalog 配置](https://py.iceberg.apache.org/configuration/)

数据库回执写入故障可通过重新执行 `publish` 恢复。它验证既有 Iceberg 快照并登记回执。逻辑快照包含 Kafka 原始记录、位点及 Iceberg 发布回执，外部 warehouse 与 catalog 由部署方维护。直接访问 warehouse 的客户端需遵循相同数据授权和留存策略。业务撤回后，闭环的发布验证与重放入口会拒绝对应数据，外部副本需按 warehouse 治理流程同步处理。

恢复环境重新分配消费者所有权。迁移同一个消费组时，应先停旧环境的消费者，再让新环境使用恢复出的元数据库和共享对象存储。

## 验收范围

GitHub Actions 使用临时 Kafka、PostgreSQL、S3 兼容存储及独立的 PostgreSQL Iceberg catalog。镜像中的 `closedloop.scale_acceptance` 验证并发批接入、真实退出后的 Kafka 恢复、原始字节重放、Iceberg 入仓与回读、丢失回执的恢复、撤回控制和逻辑快照恢复。容量验收需针对业务消息大小、分区数、对象存储写入和 broker 副本配置重新测量。 [Data Infra CI](https://github.com/F1ndWANG/AIC/actions/workflows/data-infra-ci.yml)

## 分区诊断

配置元数据库与 `CLOSEDLOOP_KAFKA_BOOTSTRAP`，然后查询已注册的流。

```bash
python -m closedloop.stream_health --root runtime/business business_events --max-lag 1000
```

| 读数 | 定义 |
|---|---|
| `next_offset` | 数据库已持久化的下一位点，用于接续消费 |
| `visible_end_offset` | Kafka `read_committed` 消费者可见的末尾位点 |
| `offset_lag` | 可见末尾与可读起点之间的 offset 距离，事务记录可产生 offset 间隔 |
| `retention_gap_offsets` | 检查点落在 broker 当前最早位点之前的距离 |
| `group_offset_behind` | Kafka 已确认的位点落后数据库的距离，由提交顺序和进程恢复共同影响 |
| `replicas` / `isr` | 计划副本与当前同步副本，少于计划副本时报告 `under_replicated` |

诊断检查 topic 身份、位点方向与阈值。`--max-lag` 超限或检测到异常时返回非零状态。应用的 operator 接口 `/v1/streams` 和 `/metrics` 只查询数据库，返回位点及接入、拒绝、间隔计数。Kafka 可见末尾、组位点和副本拓扑由独立诊断命令读取。 [Kafka 客户端 API](https://docs.confluent.io/platform/8.1/clients/api-docs/confluent-kafka-python.html)

## 吞吐压测与三节点演练

准备专用的空 PostgreSQL 数据库和测试 S3 前缀，配置 `CLOSEDLOOP_POSTGRES_DSN`、`CLOSEDLOOP_S3_BUCKET`、`CLOSEDLOOP_S3_PREFIX` 及对象存储连接参数。已有测试 broker 可用 `benchmark --external` 执行单阶段压测。

```bash
python -m closedloop.benchmark --external --records 1000 --partitions 6 \
  --consumers 2 --workers 4 --payload-bytes 1024
```

Linux Docker 环境可运行完整故障演练。脚本创建三节点 KRaft 测试集群，结束时清理由脚本创建的容器和卷，报告与测试数据库数据保留。

```bash
docker build --build-arg INCLUDE_SCALE=1 -t closedloop-acceptance .
bash ops/ha-drill.sh closedloop-acceptance runtime/ha-benchmark.json
```

演练在同一个 topic 和同一套服务上依次运行逐行 SQL、批量 SQL、单 broker 离线及副本恢复四个阶段。每阶段默认 600 条 1 KiB 合成消息，使用 `acks=all`、3 副本和最少 2 个同步副本。前两阶段保持分区数、消费者数、每个消费者的对象写入线程数、质检 Worker 数量和批大小一致。脚本停止分区 0 的实际 leader，在 broker 离线时继续接入，并在重启后核对 ISR 恢复为 3 个副本。对账逐条比较 Kafka 回执与数据库的分区、offset、摘要及质检状态。可通过 `CLOSEDLOOP_HA_RECORDS`、`CLOSEDLOOP_HA_PAYLOAD_BYTES` 和 `CLOSEDLOOP_HA_STAGING_WORKERS` 调整测试规模与对象并发。 [Kafka topic 配置](https://kafka.apache.org/40/generated/topic_config.html)

JSON 报告给出生产者回执、数据库可见和质检 READY 的 p50、p95、p99 及最大延迟，并报告拉取等待、对象准备、数据库事务和 Kafka offset 确认的每批 P95。SQL 语句计数只覆盖消费者的元数据入账事务，包含开关事务、锁、查询和写入。各消费者累计阶段耗时可重叠，端到端吞吐使用首条投递准备至最后一条 READY 的实际经过时间。数据库与质检读数以轮询首次观测为准，包含默认 100 ms 的采样粒度。逐行与批量 SQL 对比为同一主机上的顺序合成突发测试。CI Summary 提供主要结果，`kafka-ha-benchmark` 保留完整 JSON。 [Data Infra CI](https://github.com/F1ndWANG/AIC/actions/workflows/data-infra-ci.yml)
