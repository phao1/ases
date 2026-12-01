# ASES — Autonomous Software Engineering System

目标：把有限窗口的模型（第一轮实验中 Agent 窗口为 100K，对照大窗口为 200K；生产中为 200K）组合起来，使系统在超大规模工程（1M → 10M → 100M → 10000M token）上完成工程任务的效果，不低于原生大窗口模型。

| 文档 | 内容 |
|---|---|
| [docs/00-需求规格-V0.3.md](docs/00-需求规格-V0.3.md) | 需求规格（ECC 定义、需求追溯、补齐需求 G1–G10、评测协议、分阶段验收） |
| [docs/01-参考文献与借鉴.md](docs/01-参考文献与借鉴.md) | 参考文献与借鉴清单 |
| [docs/02-端到端设计.md](docs/02-端到端设计.md) | 端到端设计（实验参数表、比较组、判定规则、ASES 核心） |
| [docs/03-评审决议.md](docs/03-评审决议.md) | 对抗评审 17 条意见的逐条决议 |
| [docs/04-Mac运行说明.md](docs/04-Mac运行说明.md) | 在 Mac 上运行（原生 + Docker），含 200K → 1M |
| [docs/05-实验结果与结论.md](docs/05-实验结果与结论.md) | **R1（100K → 200K）/ R2（200K → 1M）结果与结论** |
| [docs/PROGRESS.md](docs/PROGRESS.md) | 进度日志 |
| `ASES_架构设计方案_V0.2.docx` / `ASES_V0.2_实现设计文档.docx` | V0.2 架构与实现设计（目标架构） |

状态：R1（100K → 200K）与 R2（200K → 1M）缩比实验已跑通，本样本下 ECC 成立（见 docs/05）；held-out 待充值后续跑。
