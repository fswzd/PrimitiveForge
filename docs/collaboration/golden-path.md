# 双代理协作黄金路径（Golden Path）

> 吸收 `study8677/awesome-architecture` 第 37–39 章（共享上下文、AI 工作流、责任治理）与 `codex` 模板思路，为 **人类负责人 + Antigravity + GPT-6.2-Sol (`high`)** 建立低摩擦、可审计、防扯皮的协作规矩。

---

## 1. 角色权责矩阵

| 角色 | 拥有什么权限 | 不做什么 |
|---|---|---|
| **人类负责人** | 拥有规格、ADR 拍板、风险接受、代码合并、预算开关与盲测解封授权；裁决两方分歧。 | 不陷入琐碎样板代码和重复手工回归。 |
| **Antigravity（默认主实施与主编排）** | 维护任务单与集成顺序；按冻结规格和 `allowed_paths` 编写代码、运行测试、交付可复核证据；当 GPT 实施时担任独立审校方。 | 不在未更新规格/ADR 时私自放宽门禁或越界修改。 |
| **GPT-6.2-Sol (`high`)（默认独立架构审校与红队）** | 先从冻结规格独立列出失败模式，再以**只读模式**审查 diff 与测试证据；承担高难度核心模块时，经任务单显式接管写入权。 | 审校轮次不直接改实施分支；不静默降级模型或推理强度。 |

---

## 2. 日常黄金流程

```text
任务单冻结 -> 单写入方实施 -> 本地 CI（fitness + contract）
          -> 按风险分级决定是否双模型交叉审校 -> 人类负责人批准合并 -> 回写证据
```

### 风险分级（省 token，不搞形式主义）
- **常规改动**（普通文档、注释、局部无边界变动的单测补充）：单写入方实施 → 本地 CI 绿灯 → 人类合并。
- **必须双模型交叉审查的高敏改动**：
  1. `AGENTS.md`、依赖矩阵与 `tests/fitness/` 门禁规则；
  2. `sandbox/` 执行能力或隔离边界、`loop/` 里的 `TaskCompiler`；
  3. `world/` 参考实现（Oracle）与状态规范化逻辑；
  4. `ledger/` 账本结构、预算预留、发布晋升与回滚；
  5. 盲测生成、封存、评分与结果披露代码；
  6. 改变实验对比口径的 `router/`、Sleep 压缩或 `adapters/` 配置。

---

## 3. 审校意见标准格式（拒绝模糊点评）

所有阻断型审校意见必须包含 4 项，缺一不可：
1. **规则编号**：命中哪条 `AGENTS.md` 铁律或哪份 `ADR`；
2. **失败场景**：怎么触发会出事；
3. **证据**：具体文件路径、行号或复现测试；
4. **解除条件**：补什么修复或什么测试通过即解除阻断。

---

## 4. 最小 PR 交接单模板（`handoff.yaml`）

交接单由 `tests/fitness/test_change_authority.py` 校验，任何旧 `SHA` 审校、作者自审、规格漂移或越界修改都会被直接拒绝：

```yaml
task: PF-001
base_sha: "<实施起点提交 SHA>"
spec:
  digest: "<规格摘要>"
  refs: ["AGENTS.md#release", "ADR-001"]
owner: Antigravity
reviewer: GPT-6.2-Sol-high
allowed_paths: ["src/primitiveforge/ledger/", "tests/fitness/"]
acceptance:
  - "提交后丢失回执，重试返回原回执"
  - "回滚后旧晋升请求因 epoch 过期被拒绝"
evidence:
  head_sha: "<待合并提交 SHA>"
  ci_run: "pytest -q -> passed"
  replay_digest: "<回放摘要>"
review:
  reviewed_sha: "<审校方实际核对的提交 SHA，必须等于 head_sha>"
  spec_digest: "<审校方核对时的规格摘要，必须等于 spec.digest>"
  blocking_findings: []
human_decision: approved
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
