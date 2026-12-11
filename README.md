# PrimitiveForge（原语工坊）

> **给 AI 原有工具箱装上带安全阀的闭环自进化引擎**——不改模型权重，只靠“工具图缺口主动出题 → 修旧/合旧/造新 → 契约一致性门控 → 醒睡压缩”，让 AI 在未见任务上实打实变强。

本仓库严格遵循 [study8677/awesome-architecture](https://github.com/study8677/awesome-architecture) 的工程哲学：**架构是从约束里逼出来的；规格（`AGENTS.md` + `ADR` + 适应度测试）即架构；没触发量化信号绝不过度设计。**

---

## 核心理念（3 条铁律）

1. **先问“为什么”和“代价是什么”**：每个关键取舍都落在 [`docs/adr/`](docs/adr/) 里，包含放弃了什么、以及什么时候才该升级。
2. **凡模型指令能影响的层，都不算硬约束**：执行隔离、参考真值、契约门控、预算预留和版本发布全部在可信控制面与独立进程里强执行。
3. **先花 \$0 把工程契约跑穿，再花小预算验真伪**：阶段 0 彻底断网零付费，用真实 SQLite 事务闭环和 5 类架构适应度测试把评分走样、重复晋升、沙箱越权全部提前拦截。

---

## 仓库地图

```text
primitive-forge/
├── AGENTS.md                       # 人与双 AI（Antigravity + GPT-6.2-Sol）共同事实源与硬红线
├── docs/
│   ├── architecture/00-overview.md # 系统上下文图、双进程运行时图、依赖矩阵、存储与红队反挑战
│   ├── adr/ADR-001..008            # 8 份核心架构决策记录
│   ├── collaboration/golden-path.md# 人类 + Antigravity + GPT-6.2-Sol 协作流程与交接单模板
│   └── signals.md                  # 量化演进触发信号（没触发就保持简单）
├── src/primitiveforge/             # 严格星型单向依赖的模块化单体
│   ├── domain/                     # 纯值对象与规范化摘要（零外部 I/O）
│   ├── ledger/                     # SQLite 原子版本账本、BLOB 对象存贮、epoch 指针、预算预留
│   ├── world/                      # 冷快照克隆、状态采集与独立进程参考实现（Oracle）
│   ├── sandbox/                    # 正交轴 1：独立进程受限组合执行器（零任意代码/宿主机权限）
│   ├── router/                     # 固定槽位（k=8）确定性工具路由器（L0 与进化版共用）
│   ├── gate/                       # 正交轴 2：契约一致性与回归门控（拦截脏状态与 pass->fail）
│   ├── loop/                       # Challenger / TaskCompiler / Solver / Sleep 闭环编排
│   ├── adapters/                   # 离线 Replay / Fake 适配器（阶段 0 强制禁用真实 API 传输）
│   ├── seeds/                      # 冻结 L0 种子工具与参数化事务任务族
│   └── cli.py                      # 唯一组合根与 CLI 入口
└── tests/
    ├── fitness/                    # 架构适应度函数（AST 依赖图、原子发布、预算、边界、防泄漏、变更授权）
    └── contract/                   # 阶段 0 垂直切片与 10 次冷快照一致性验收测试
```

---

## 阶段 0 快速离线验收（\$0 API 成本）

```bash
# 1. 检查本地运行环境与架构前提
python -m primitiveforge.cli preflight

# 2. 跑通完整阶段 0 闭环（L0 冻结 -> 拒绝脏候选 -> 晋升 Compose -> 钉住重放 -> 回滚到 L0）
python -m primitiveforge.cli verify-stage0

# 3. 运行全部架构适应度函数与契约测试
python -m pytest -q
```

> 正式论文与点火复验统一以 **WSL2 Ubuntu + Python 3.12** 为标准验收环境；Windows Python 3.13 可直接用于日常宿主开发与阶段 0 离线验收。
