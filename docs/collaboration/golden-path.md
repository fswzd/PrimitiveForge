# 双代理协作黄金路径（Golden Path）

> 吸收 `study8677/awesome-architecture` 第 37–39 章（共享上下文、AI 工作流、责任治理）与 `codex` 模板思路，为 **人类负责人 + Antigravity + gpt-6.3-astra (`medium`)** 建立低摩擦、可审计、防扯皮的协作规矩。

---

## 1. 角色权责矩阵

| 角色 | 拥有什么权限 | 不做什么 |
|---|---|---|
| **人类负责人** | 拥有规格、ADR 拍板、风险接受、代码合并、预算开关与盲测解封授权；裁决两方分歧。 | 不陷入琐碎样板代码和重复手工回归。 |
| **Antigravity（默认主实施与主编排）** | 维护任务单与集成顺序；按冻结规格和 `allowed_paths` 编写代码、运行测试、交付可复核证据；当 GPT 实施时担任独立审校方。 | 不在未更新规格/ADR 时私自放宽门禁或越界修改。 |
| **gpt-6.3-astra (`medium`)（默认独立架构审校与红队）** | 先从冻结规格独立列出失败模式，再以**只读模式**审查 diff 与测试证据；承担高难度核心模块时，经任务单显式接管写入权。 | 审校轮次不直接改实施分支；不静默降级模型或推理强度。 |

---

## 2. 日常黄金流程

```text
任务单冻结 -> 单写入方实施 -> 本地 CI（fitness + contract）
          -> 按风险分级决定是否双模型交叉审校 -> 人类负责人批准合并 -> 回写证据
```

### 风险分级（省 token，不搞形式主义）
- **常规改动**（普通文档、注释、局部无边界变动的单测补充）：单写入方实施 → 本地 CI 绿灯 → 人类合并。
- **高敏改动** 按 [AGENTS.md](../../AGENTS.md) 全部路径和语义范围执行，包括 ADR 与 gate。实施方交付测试证据后，另一模型只读审查同一 head_sha，再由人类批准。未提交草案只能预审，任何新提交或规格变更都须重新绑定。

Codex CLI 协作固定参数 `-m gpt-6.3-astra -c 'model_reasoning_effort="medium"'`，审校追加 `--sandbox read-only`。账号、配额或模型不可用时立即停止并报告，禁止降级或改宿主配置。该设置只用于协作，实验模型另行冻结。

### 依赖检查

跨包导入白名单与 [全景矩阵](../architecture/00-overview.md) 一致。包内允许，表外全禁。

| 导入方 | 允许导入的其他项目包 |
|---|---|
| domain | 无 |
| ledger、world、sandbox、router、gate、loop、adapters、seeds 各自 | 仅 domain |
| cli | domain 及上述八包 |

图与醒睡归 loop，公开菜单归 router，独立性质归 gate，生态指纹归 domain 值契约，环境夹具归 world。cli 是唯一组合根。新增包或跨包边必须同步 ADR、矩阵和 AST 守护，禁止动态绕行。

---

## 3. 审校意见标准格式（拒绝模糊点评）

所有阻断型审校意见必须包含 4 项，缺一不可：
1. **规则编号**：命中哪条 `AGENTS.md` 铁律或哪份 `ADR`；
2. **失败场景**：怎么触发会出事；
3. **证据**：具体文件路径、行号或复现测试；
4. **解除条件**：补什么修复或什么测试通过即解除阻断。

---

## 4. 最小 PR 交接单模板（`handoff.yaml`）

以下为待填模板。`tests/fitness/test_change_authority.py` 目前只校验样例，实际交接须核对完整 diff、路径、身份、规格摘要、两条验收命令输出和批准记录。

```yaml
task: PF-001
base_sha: "<实施起点提交 SHA>"
spec:
  digest: "<规格摘要>"
  refs: ["AGENTS.md#release", "ADR-001"]
owner: Antigravity
reviewer: gpt-6.3-astra-medium
allowed_paths: ["src/primitiveforge/ledger/", "tests/fitness/"]
acceptance:
  - "提交后丢失回执，重试返回原回执"
  - "回滚后旧晋升请求因 epoch 过期被拒绝"
evidence:
  head_sha: "<待合并提交 SHA>"
  ci_run: "<pytest 与 verify-stage0 的实际环境及结果>"
  replay_digest: "<回放摘要>"
review:
  reviewed_sha: "<审校方实际核对的提交 SHA，必须等于 head_sha>"
  spec_digest: "<审校方核对时的规格摘要，必须等于 spec.digest>"
  blocking_findings: []
human_decision: pending
```

---

## 5. Git 提交备注硬规范（人话铁律）

- 一律用**直白易懂的中文人话**写提交备注，一眼就能看明白**做了什么、解决了什么问题**。
- **好例子**：
  - `搭好阶段0离线框架：落地双进程沙箱、SQLite原子账本与5类架构守护测试`
  - `修复预算预留并发超扣：改用SQLite独占事务先锁额度再结算`
- **禁止例子**：
  - `chore: init repo`
  - `fix bug`
  - `refactor: update loop and ledger`
