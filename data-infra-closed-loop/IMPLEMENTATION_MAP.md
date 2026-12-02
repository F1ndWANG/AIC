# 调研到实现：能力与验收矩阵

按 [RESEARCH.md](RESEARCH.md) 的必需链路逐项核对。这里的“已实现”指仓库中有可运行代码及对应验证，并不等同于在真实业务上已达到生产 SLO。

## 闭环主体

| 调研目标 | 实际落地 | 验证入口 |
|---|---|---|
| 稳定事件身份、幂等、持续接入 | `core.py`、`bulk.py`、`service.py`、`stream.py` 记录原始事件摘要、JSONL 位点及 Kafka 分区回执 | `test_bulk.py`、`test_service.py`、`test_stream.py`、分布式验收 |
| 大对象与元数据分离 | `storage.py`：SQLite/PostgreSQL 元数据；本地文件/S3 条件写；`video.py` 原件流式保存 | `integration.py` 的外部验收 |
| 处理任务容错 | `core.py`、`worker.py`：租约、并发领取、过期接管、提交 fencing、隔离和重试 | `test_loop.py`、`acceptance.py` |
| 数据契约与质量控制 | `contracts.py`：不可变特征协议、结构/维度/数值/范围/元信息检查，原件字节校验，失败码与质量报告 | `test_contracts.py`、HTTP smoke |
| 同源与训练污染 | `core.py`：跨发布的同源组、精确特征及媒体摘要划分锁；`video.py`：候选近重复 | `test_video_dedup.py`、真实视频验收 |
| 数据用途治理 | `sample_policies`：用途、过期、不可放宽的限制，发布、训练、评估、推理检查 | `test_policy.py`、retention-plan |
| 样本发现与分层预算 | `selection.py`：已确认错误、低分、分歧、新来源、随机池；有界扫描及可追溯原因 | `test_loop.py`、`test_expansion.py` |
| 独立标注、复核与争议 | `core.py`、`annotation_view.py`：分派、多人投票、独立仲裁、无法判断、主观置信度及已冻结修订 | `test_assignments.py`、`test_console.py` |
| 数据版本和训练复现 | `core.py`、`models.py`：固定对象与标签修订，契约和质检摘要，磁盘暂存及分片 manifest、流式训练导出 | `test_shards_models.py`、`test_contracts.py` |
| 列式数据发布 | `lake.py` 生成按划分分区的 Parquet，固定 Iceberg 表 UUID 与快照，支持逐行验证与回执恢复 | `scale_acceptance.py`、[分布式手册](DISTRIBUTED.md) |
| 训练与模型版本 | `core.py`：最近质心基线；`models.py`：可移植线性模型登记，精确训练数据和来源绑定 | `test_shards_models.py` |
| 离线验证、线上验证 | `core.py`、`canary.py`：独立验证和保留测试集；固定分组、反馈成熟、覆盖率和置信区间门禁 | `test_canary.py`、`test_workflow.py` |
| 反馈回流及迭代归因 | `core.py`、`workflow.py`：预测-模型-数据血缘，反馈精确关联，迭代比较，恢复式编排、人工审批、晋升及回滚 | `integration.py`、`test_workflow.py` |
| 监控、对账和恢复 | `drift.py`、`monitor.py`、`maintenance.py`、`snapshot.py`：漂移、队列告警、完整性、逻辑快照恢复；业务表、对象和媒体一致性 | `test_monitor.py`、`test_maintenance.py`、`test_snapshot.py`、外部验收 |
| 面向操作的部署 | `service.py`、`console/`、`compose.yaml`：分角色 API、中文管理/标注/复核台，服务健康及 metrics | `compose_smoke.py`、[Data Infra CI](../.github/workflows/data-infra-ci.yml) |

## 不把调研建议冒充落地

| 增强方向 | 当前边界与接续条件 |
|---|---|
| 语义质量 | 已支持契约和基础 PTS 探测，不包含完整音视频同步、全视频冻结帧/运动诊断、版权或隐私识别。实际 IQA/VQA 处理链须接入经过验证的提取器及任务定义。 |
| 相似数据 | dHash 仅是小范围、对齐首段候选筛查；全库转码/编辑近重复需要可验证的向量与时序索引。 |
| 弱标签和伪标签 | 当前训练发布只读取复核标签，模型预测/业务反馈保留独立来源并用于发现候选；未实现弱监督自动训练、专家金标质量统计或大规模外部标注平台联动。 |
| 模型与任务 | 目前可执行三分类数值特征模型。真实深度模型、多标签归因、MOS 回归、Agent 轨迹等需要各自模型协议、数据契约和评估方式。不能把示例模型精度当成业务效果。 |
| 专用基础设施 | PostgreSQL、S3 兼容服务、Kafka、Iceberg/Parquet 和 Compose 提供可执行适配及验收。Flink、Spark/Ray、Feast、MLflow、FiftyOne、Label Studio 可按计算、特征服务和标注需求接入。 |
| 数据治理 | 实现阻止后续禁止用途及保留依赖定位；已训练模型的重训与真实物理删除、合规审计、跨区域加密备份保留需要明确组织策略。 |
| 性能与保障 | 有并发和故障注入验收，不宣称百万/亿级吞吐。需输入实际峰值事件率、媒体字节/时长、留存、特征计算和训练吞吐目标，压测数据库热点、对象 I/O 与线上时延。逻辑快照不替代 PostgreSQL PITR。 |

## 评估闭环的正确方法

先在专用环境连接真实数据源和一版经过独立评估的业务模型；固定训练代码、数据版本、评价口径及分组单元。定量衡量数据质量、任务处理 SLO、来源分层下的模型指标，以及成熟线上反馈。只有数据、标签、模型、预测和反馈能回查，并在不确定性和延迟得到合理处理后，才能给出业务提升结论。

各设施操作契约见 [SCALE.md](SCALE.md)，实测证据见 [VALIDATION.md](VALIDATION.md) 和 [GitHub Actions](https://github.com/F1ndWANG/AIC/actions/workflows/data-infra-ci.yml)。
