# PrimitiveForge · 原语工坊

给 AI Agent 的工具箱做一次可复验的升级。先从调用轨迹找出容易失败的组合，再修旧、合旧或造新。只有在独立副本上验证公开入口、业务状态与历史回归后，工具才有资格发布。

**当前可跑**的是阶段 0 离线转账示例，覆盖脏状态拒绝、Compose 晋升、钉住重放和回滚。**v2 是待审架构规格**，后续开发共用一套内核。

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
```

运行完 `demo-5acts` 后，用浏览器直接打开 `.primitiveforge_runtime/workbench.html` 即可查看五幕演示结果、工具依赖热力图、四级体检门控与 API V1→V2 漂移自愈证据。

开发兼容 Windows + Python 3.13。正式验收使用 WSL2 Ubuntu + Python 3.12，快照放在 Linux 文件系统。
