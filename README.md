# PrimitiveForge · 原语工坊

给 AI Agent 的工具箱做一次可复验的升级。先从调用轨迹找出容易失败的组合，再修旧、合旧或造新。只有在独立副本上验证公开入口、业务状态与历史回归后，工具才有资格发布。

离线内核提供 **16 个事务型 SQLite L0 工具，覆盖 6 个业务族**。转账退款对账、跨币种结算、库存履约、优惠券结账、延迟赔偿和订阅取消共用一个冷快照。快照观测全部 16 张表，其中汇率表只读，写权限按任务族单独授予。阶段 0 验收仍使用转账示例，五幕演示聚焦转账和跨币种结算。

[基准套件](src/primitiveforge/seeds/benchmark_suite.py)按族均分开发集 36 题、留出集 18 题和封存集 60 题。每题从独立冷副本开始。先冻结对照和候选清单，再在评测端构造封存集。只披露配对汇总和分层计数，开发轨迹不读取封存题。`eco-v2` 引入结构化转账金额，`eco-v3` 保留金额格式并升级库存数量与取消原因。核销记录保存原始金额和商户，取消记录保存发起人，防止同一业务 ID 换参重放。

- **路线 A · 70%** 比赛和开源工作台，展示真实工具失败、热图定位、主动出题、四级门控与 API 改版恢复。
- **路线 B · 30%** 在强 L0 下比较图策略与非图基线，检验未知组合预测和跨版本迁移。

## 从哪里开始

| 想了解 | 入口 |
|---|---|
| 五幕演示、信任边界与模块职责 | [架构全景](docs/architecture/00-overview.md) |
| 论文来源、数据契约、审计负测与三个冲刺 | [前沿融合设计](docs/architecture/01-frontier-fusion-design.md) |
| 为什么这样选、何时再升级 | [ADR 001–011](docs/adr/) · [量化信号](docs/signals.md) |
| 修改权限和独立审查 | [工程规则](AGENTS.md) · [协作流程](docs/collaboration/golden-path.md) |
| 对照当前实现 | [源码](src/primitiveforge/) · [测试](tests/) |

## 阶段 0 离线验收与五幕 MVP 演示（$0 API 成本）

使用已安装本项目和 pytest 的环境。源码运行时可将仓库的 `src` 加入当前进程的 `PYTHONPATH`。

```bash
python -m primitiveforge.cli preflight
python -m pytest -q
python -m primitiveforge.cli verify-stage0
python -m primitiveforge.cli demo-5acts --output-html .primitiveforge_runtime/workbench.html
python -m primitiveforge.cli run-pilot --runtime-dir .primitiveforge_runtime/pilot-01 --mode offline_replay --rounds 1 --seed 42 --output-json .primitiveforge_runtime/pilot-01/pilot_report.json
```

运行完 `demo-5acts` 后，用浏览器直接打开 `.primitiveforge_runtime/workbench.html` 即可查看五幕演示结果、工具依赖热力图、四级体检门控与 API V1→V2 漂移自愈证据。

开发兼容 Windows + Python 3.13。正式验收使用 WSL2 Ubuntu + Python 3.12，快照放在 Linux 文件系统。

## 五臂先导实验

`run-pilot` 默认离线运行。每次实验使用新目录，已有启动标记或实验数据库时拒绝重跑。五臂从相同的 L0、epoch 1 和冷快照开始，分别保存发布账本。强 L0 保持不变，另外四臂按失败聚类、批量抽样、真图和保度打乱图选择缺口。开发轨迹包含一次把延迟货件数量误作赔偿金额的实测探测。默认每轮最多提议两个工具，每个工具最多修复一次，可通过 `--proposals-per-round` 和 `--max-repair-attempts` 调整。

离线脚本先省略最后一步写入，收到门禁反馈后补全。四层门禁验证公开入口、独立业务性质、幂等、同族三道留出题和父版本回归。脚本用于检验修复流程，不能据此推断模型的自主编程能力。

五份清单全部冻结后，评测端才构造封存集。每臂每题只评一次，统一按公开目标选前 8 个工具。入选的组合工具须匹配输入字段，否则回退到同一强 I-PTC L0 策略。报告中 `arms` 下的 `evolution` 仅含开发统计，`blind_summary` 仅含通过 v2 校验的配对与分层汇总。强 L0 的结果复用于所有配对。按[信号规则](docs/signals.md)读取 `decision`，先导结果仅用于决定是否申请独立确认实验。

### 显式启用付费合成

仅 `run-pilot` 支持同时指定 `--mode live_api --unlock-live --budget-cap-microusd N --pricing-json PATH`。上限 N 必须为正整数，单位为微美元。密钥从 `PF_API_KEY` 或 `OPENAI_API_KEY` 读取。定价 JSON 必须提供 `model`、`input_microusd_per_1k`、`output_microusd_per_1k` 和 `max_output_tokens`，可指定 HTTPS `base_url` 和 `timeout_sec`。运行前核对提供商费率和端点。

所有合成请求共用 `budget.sqlite3`。每次发送先预留，再原子获取一次发送权。响应不明时保留预留款并中止，超额时全额入账并冻结。请保留原账本核对费用。阶段 0 始终锁定实时传输。
