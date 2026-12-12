# PrimitiveForge · AGENTS.md（人机共享规格与硬红线）

> 本文件是 **人类负责人、Antigravity、gpt-6.3-astra (`medium`)** 在本仓库内的**唯一常驻硬规则源**。
> 聊天里的口头决定只有回写到本文件、ADR 或任务单后才算生效。

---

## 1. 最高优先级工程铁律（违背即阻断合并）

1. **Git 提交备注必须用直白中文人话**
   - 每次提交必须清楚写出**“改了什么、为什么要改”**（例如：`搭好阶段0离线工具进化框架：补齐双进程沙箱、SQLite原子账本与架构守护测试`）。
   - 禁止空洞英文模板（如 `chore: update`、`fix stuff`）或堆砌晦涩缩写。
2. **调用 Codex CLI 固定模型与中等推理强度**
   - 所有通过 Codex CLI 调用 GPT 审校或协作的命令，必须显式指定 `-m gpt-6.3-astra -c 'model_reasoning_effort="medium"'`。
   - 遇到账号或配额错误必须立刻停止并回报人类负责人，**严禁静默降级**到其他模型或低推理强度；严禁修改宿主机 `~/.codex/config.toml`。
3. **严格星型单向依赖（由 `tests/fitness/test_dependency_dag.py` 强制机检）**
   - `domain` 禁止导入项目内任何其他模块，且禁止导入外部 I/O、文件系统、数据库、网络、随机或当前系统时钟库（时间与随机种子必须由调用方显式传入）。
   - `ledger`、`world`、`sandbox`、`router`、`gate`、`loop`、`adapters`、`seeds` 彼此**严禁互相导入**，只能导入 `domain`。
   - 只有 `cli` 作为唯一组合根装配各模块，并通过极小 `Protocol` 只向 `loop` 注入最小必需能力。
   - 禁止通过动态导入（`importlib`、`__import__`、`eval`、`exec`、`compile`）绕过静态依赖检查。
4. **双进程信任边界不可击穿（由 `tests/fitness/test_execution_boundary.py` 强制机检）**
   - 候选工具执行（`sandbox`）与参考真值实现（`world.reference`）必须在**各自独立的子进程**和**各自独立的冷快照副本目录**中运行。
   - 候选执行进程严禁接触：参考真值源码、版本账本、盲测目录、宿主机凭据/环境变量、任意 Python/Shell/原始 SQL 执行权。
   - 任何未经过实测验证隔离能力的执行后端（如未验通的 rootless Docker）默认拒绝启用（Fail-Closed）。
5. **发布原子性、预算硬封顶与盲测防泄漏**
   - **发布（`#release`）**：版本清单、判定证据、审计事件和活动指针（带单调递增 `epoch`）必须在同一笔 SQLite 事务内原子落盘；发布请求以 `request_id + intent_digest` 幂等，回滚后递增 `epoch` 令旧请求失效。
   - **预算（`#budget`）**：所有付费模型调用共用同一实验账本，出站前按最坏费用预留（`已结算 + 未决预留 + 新预留 <= 上限`）；阶段 0 即使环境变量存在 API Key 也强制禁止装配真实模型传输。
   - **盲测（`#eval`）**：封存盲测题、逐题结果、trace 严禁回流进开发 prompt、索引或 Replay 资产；先冻结版本，再一次性按协议披露。

---

## v2 依赖矩阵与合并验收

跨包导入白名单与 [全景矩阵](docs/architecture/00-overview.md) 一致。包内允许，表外全禁。

| 导入方 | 允许导入的其他项目包 |
|---|---|
| domain | 无 |
| ledger、world、sandbox、router、gate、loop、adapters、seeds 各自 | 仅 domain |
| cli | domain 及上述八包 |

图与醒睡归 loop，公开菜单归 router，独立性质归 gate，生态指纹归 domain 值契约，环境夹具归 world。cli 是唯一组合根。新增包或跨包边必须同步 ADR、矩阵和 AST 守护，禁止动态绕行。

以下为 v2 施工硬约束，现有阶段 0 测试未覆盖全部规则。详见[契约、审计反例与冲刺](docs/architecture/01-frontier-fusion-design.md)。

<a id="release"></a>
- **发布与回滚** 先冻结完整目标并验证真实公开入口。深冻结值，核验双副本初态和独立业务性质，必选回归、幂等或留出证据缺失即拒。判定与账本强绑定目标、任务、生态及回归证据。仅可回滚到同事务校验类型、摘要、解码与兼容性的已验证历史清单。

<a id="budget"></a>
- **预算** 预留不授予发送权。出站仅一次，未知不重发，超预留全额入账并同事务冻结。

<a id="eval"></a>
- **实验** 强 L0 同权同价。路由禁用组别、动作身份与 task_family。盲端预注册精确 McNemar、翻转与分层披露，开发侧禁收逐题资产。

## 2. 架构与协作工作流

- **架构全景与红队防线**：见 [`docs/architecture/00-overview.md`](docs/architecture/00-overview.md)
- **架构决策记录（ADR-001..011）**：见 [`docs/adr/`](docs/adr/)
- **人类 + Antigravity + gpt-6.3-astra 协作协议与交接单**：见 [`docs/collaboration/golden-path.md`](docs/collaboration/golden-path.md)
- **演进触发信号（没触发绝不提前加复杂度）**：见 [`docs/signals.md`](docs/signals.md)

### 必须触发双模型交叉审查的高敏改动范围
修改以下任一路径时，实施方交付代码与测试证据后，必须由另一模型在**只读模式**下基于当前 `head_sha` 独立审查，并经人类负责人批准后方可合并：
- `AGENTS.md`、`docs/adr/`、`tests/fitness/`
- `src/primitiveforge/sandbox/`、`src/primitiveforge/world/`
- `src/primitiveforge/gate/`、`src/primitiveforge/ledger/`
- `src/primitiveforge/router/`、`src/primitiveforge/adapters/`

---

依赖矩阵、TaskCompiler、盲测流程及改变实验口径的醒睡规则同样按高敏审查。现有路径样例未自动覆盖这些语义变更。

## 3. 验收与运行环境约定

- **标准正式验收环境**：WSL2 Ubuntu + Python 3.12（文件与 SQLite 快照置于 Linux 文件系统）。
- **宿主机开发兼容**：Windows + Python 3.13 支持运行全部阶段 0 离线验收与 `pytest` 守护测试。
- **合并前必跑命令**：
  ```bash
  python -m pytest -q
  python -m primitiveforge.cli verify-stage0
  ```
