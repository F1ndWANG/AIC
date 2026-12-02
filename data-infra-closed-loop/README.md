# Data Infra / 可追溯数据闭环

面向 AI 数据的接入、治理、标注、数据版本、训练、评估、灰度和反馈回流。设计以 UGC 视频流畅度为参考场景，数据基础设施也可以复用于图像质量和其他有固定特征协议的业务。

## 快速验证

Python 3.9+，本地运行只需标准库。

```bash
git clone https://github.com/F1ndWANG/AIC.git
cd AIC/data-infra-closed-loop
python3 -m unittest discover -s tests -v
python3 -m closedloop --root runtime/demo demo
python3 -m closedloop --root runtime/demo status
python3 -m closedloop --root runtime/demo lineage request-0
python3 -m closedloop.integration --events 1000 --skip-video
```

demo 和 integration 使用合成特征、模拟标注与模型。demo 需要空运行目录，重复运行请换目录。integration 使用临时目录，自动验证反馈迭代、灰度、并发 Worker、租约恢复、快照恢复与对象对账。安装 FFmpeg/FFprobe 后去掉 `--skip-video` 可验证生成的真实视频文件。合成测试的指标变化不代表视频模型或生产业务效果。

## 架构与工作台

```mermaid
flowchart TD
    A["JSONL / API / Kafka / 视频"] --> B["元数据和原件存储"]
    B --> C["质量 Worker / 隔离"]
    C --> D["候选挖掘"]
    D --> E["分派、多人标注与复核"]
    E --> F["冻结数据版本"]
    F --> K["Iceberg / Parquet 发布"]
    F --> G["训练与离线门禁"]
    G --> H["灰度分流与反馈验收"]
    H --> I["模型晋升 / 回滚"]
    I --> A
    J["协调器、审计和监控"] --> D
    J --> H
```

本地启动工作台：

```bash
python3 -m closedloop.devconfig
set -a
. ./.env
set +a
python3 -m closedloop.service --root runtime/demo --require-assignments
```

浏览器访问 <http://127.0.0.1:8080/console>。使用私有 .env 中生成的 operator 凭证，或 identities JSON 中的个人凭证。不要将 .env 放入提交。日常连续处理使用相同 root，在另两个终端分别执行：

```bash
python3 -m closedloop.worker --root runtime/demo
python3 -m closedloop.workflow --root runtime/demo serve
```

工作台支持运维概览、隔离与质检定位、数据契约查询、待标注样本、标注分派、迭代提交与审批、灰度报告、标注与复核证据查看。原件预览限制 32 MiB。业务类别 0/1/2 的含义由实际项目定义。

## 容器化部署

```bash
python3 -m closedloop.devconfig
docker compose up -d --build --scale worker=4
docker compose ps
```

PostgreSQL、API（Gunicorn）、协调器、质量 Worker 和监控共享同一元数据配置与对象根。开发模式仅把 API 端口绑定本机。S3 可选配置见 [SCALE.md](SCALE.md)；未配置时使用单机容器共享卷。使用专用空数据库和独立对象前缀进行演示，生产业务必须接入经过审核的数据与模型。

使用 `docker compose --profile scale up -d --build --scale stream=2 --scale worker=2` 可启动 Kafka 开发接入。Kafka 消费者执行事务化位点登记和数据隔离，已冻结训练版本可发布成带快照回执的 Iceberg 表。 [分布式接入与湖仓手册](DISTRIBUTED.md)

## 用自己的数据建立首个版本

首先确定处理代码对应的**版本化特征契约**。示例契约描述四项基本时序统计，并非已训练的流畅度模型或通用业务阈值。

```bash
python3 -m closedloop --root runtime/business contract-register examples/fluency-features-contract.json
python3 -m closedloop --root runtime/business contract-register examples/video-pts-contract.json
# 生产接入建议在所有服务设置；旧数据兼容模式默认关闭
export CLOSEDLOOP_REQUIRE_CONTRACT=1 CLOSEDLOOP_REQUIRE_POLICY=1
```

每个版本名固定处理来源、特征语义/单位/顺序、维度与质量规则，改变规则必须使用新版本。已接入的无契约历史数据不可被直接重新解释为已认证数据。准备 JSONL（每个事件 ID 全局唯一，group_id 为原内容的同源分组）：

```json
{"event_id":"item-001","source":"device-a","group_id":"origin-001","event_time":"2026-12-01T00:00:00Z","feature_schema":"fluency_features_v1","usage":"train_eval","features":[30.0,0.02,0.01,0.0]}
```

```bash
python3 -m closedloop --root runtime/business import-jsonl batch-001 runtime/input/events.jsonl --batch-size 100
python3 -m closedloop --root runtime/business work --limit 100
python3 -m closedloop --root runtime/business ingest-video runtime/input/clip.mp4 --event-id vid-001 --source device-a --group-id origin-video-001 --event-time 2026-12-01T00:00:00Z --usage train_eval --fingerprint
python3 -m closedloop --root runtime/business work --limit 100
python3 -m closedloop --root runtime/business quality-report SAMPLE_ID
```

视频接入保存原件，以 FFprobe 提取基本时间戳特征，FFmpeg 可选抽帧指纹。相关契约还会校验原件摘要。该处理协议与自定义 features 必须保持一致，不能假定所有视频时间戳特征都能区分真实观感卡顿。同源视频分片、转码版本应统一 group_id。两种示例契约是独立版本，不能混在同一训练发布中。实际业务数据与导出物统一存放在被 Git/Docker 忽略的 `runtime/` 下，不上传客户视频、真实业务标注或服务凭证。

通过工作台完成投票复核，或由可信操作员导入经复核的真实标签：

```bash
python3 -m closedloop --root runtime/business annotate SAMPLE_ID 1 --revision 1 --author labeler --reviewer reviewer
```

准备成员 JSONL，每行指定 sample_id、split 和可选的固定 annotation_revision_id。每种类别需在训练、验证集有覆盖，独立测试集另外管理。相同内容和同源 group_id 禁止跨划分。

```bash
python3 -m closedloop --root runtime/business publish release-001 members.jsonl --jsonl --shard-size 1000
python3 -m closedloop --root runtime/business train release-001
python3 -m closedloop --root runtime/business evaluate RUN_ID --min-accuracy 0.8
python3 -m closedloop --root runtime/business deploy EVALUATION_ID
```

以上首次 deploy 建立正式基线。后续更新建议通过独立灰度。通过 `export-dataset` 向训练器提供 train/validation JSONL，`register-model` 登记可移植线性模型；详细契约见 SCALE。现有原始模型、GPU 训练及更复杂的模型推理适配需要按具体业务接入。

## 执行真正的迭代流程

```bash
python3 -m closedloop --root runtime/business predict SAMPLE_ID --request-id request-001
python3 -m closedloop --root runtime/business feedback feedback-001 request-001 1 --source reviewed_business_feedback --available-at 2026-12-01T12:00:00Z
python3 -m closedloop.workflow --root runtime/business create iteration-001 examples/workflow.json
python3 -m closedloop.workflow --root runtime/business serve
```

将上方时间替换为实际可信反馈可用时间，且不早于对应预测。examples/workflow.json 是策略示例，需按真实数据、实验预算和时效配置。协调器自动挖掘、分派、等待复核、发布、训练、离线评估和启动灰度。默认需要运维分别批准灰度与晋升，也可在配置中明确启用自动动作；自动晋升仍必须通过在线门禁。

```bash
python3 -m closedloop.workflow --root runtime/business status iteration-001
python3 -m closedloop.workflow --root runtime/business approve iteration-001 canary
python3 -m closedloop.workflow --root runtime/business approve iteration-001 promotion
python3 -m closedloop --root runtime/business rollback
```

审批只能在对应等待阶段执行。灰度按 group_id 分配实验组，成熟反馈不足或回归门禁未通过会拒绝晋升。运行时间、可信反馈源、样本量及缺失反馈处理写入实验报告。

## 数据治理与运维

```bash
python3 -m closedloop --root runtime/business policy SAMPLE_ID
python3 -m closedloop --root runtime/business restrict SAMPLE_ID revoked --reason "来源撤回"
python3 -m closedloop.maintenance --root runtime/business retention-plan
python3 -m closedloop.maintenance --root runtime/business integrity
python3 -m closedloop.monitor --root runtime/business --watch
```

本地备份与恢复：

```bash
python3 -m closedloop.maintenance --root runtime/business backup runtime/backup-001
python3 -m closedloop.maintenance restore runtime/backup-001 runtime/restored-001
```

跨后端逻辑快照（SQLite/PostgreSQL、文件/S3 可组合）：

```bash
# 在源环境执行；必须是专用数据库，目标快照目录不存在
python3 -m closedloop.snapshot --root runtime/business export runtime/snapshot-001
# 切换连接设置至隔离的新空数据库与独立对象前缀（或未配置外部连接的本地环境）
python3 -m closedloop.snapshot --root runtime/restored restore runtime/snapshot-001
python3 -m closedloop.maintenance --root runtime/restored integrity
```

逻辑快照包含元数据 JSONL、内容寻址对象、媒体原件、表结构指纹及文件摘要。恢复只允许空元数据目标，核对全部引用，保留血缘和活动部署，并使旧任务租约失效。切换正式流量前隔离旧集群、重新校验数据授权、配置服务凭证并进行试运行；不要让两套协调器对同一生产任务独立执行。快照含业务数据及历史保留样本，请放在受限、加密、有保留策略的存储中。它不替代数据库 PITR 或跨区域容灾。数据撤回阻止后续禁止用途，并能定位保留版本的依赖；真实物理删除和备份保留规则需由业务策略指定。

## 工程资料

- [RESEARCH.md](RESEARCH.md) — 初始调研与论文、技术文档。
- [IMPLEMENTATION_MAP.md](IMPLEMENTATION_MAP.md) — 按调研逐项核对已实现、验收与尚需环境接入的功能。
- [DISTRIBUTED.md](DISTRIBUTED.md) — Kafka 接入、位点恢复、字节重放与 Iceberg 快照发布。
- [SCALE.md](SCALE.md) — 接口、规模化架构和部署策略。
- [VALIDATION.md](VALIDATION.md) — 已执行测试与待外部验收项。
- [ops/prometheus-alerts.yaml](ops/prometheus-alerts.yaml) — 队列监控规则。

本项目实现了可运行的参考数据平台。生产级容量目标、真实业务效果、数据合规和跨机房容灾必须依据实际环境验收。
