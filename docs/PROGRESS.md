# ASES 进度日志

> 第一轮目标：100K 窗口的 Agent 在约 180K token 的仓库上达到 200K 基线的等效能力（S1-mini），预算 ≤ $10。设计见 `docs/02-端到端设计.md`。

| 时间（UTC+8） | 里程碑 | 进展 | 花费累计 |
|---|---|---|---|
| 2026-12-01 | 需求/调研 | 需求规格 V0.3、参考文献、Agent 小窗口探测（Pi@10K 可行） | ~$0.25 |
| 2026-12-01 | 设计 | 端到端设计定稿；项目骨架与公共接口（config / client / schema） | — |
| 2026-12-01 | 窗口调整 | 用户决定：Agent 窗口 100K，第一轮等效目标 200K（先跑通），之后再扩大比例 | — |
| 2026-12-01 | 开发启动 | 本地 Codex 并行：任务 01（计量代理/账本/Pi 运行器）、任务 02（SynthShop 题集/评分）；Claude 编写 C 组核心（编排器、区域专家） | — |
| 2026-12-01 | 离线集成 | 接回任务 02 的 SynthShop 生成器、24 道 dev 题和评分器；接通任务 03 的代码图和上下文工具，以及任务 04 的 A/B/B0/C 运行器、断点续跑和 ECC 报告。 | 本轮新增 $0 |
| 2026-12-01 | 首轮规模验证 | seed 1001 生成 180K 仓库，核对 14 条调用链；用脚本回复跑通一道 K=8 题的 B0/C 评分及报告。真实模型基线与 ECC 待测。 | 本轮新增 $0 |

任务 02 指定的 `bench/data/s0/dev.jsonl` 使用 42K 仓库。100K / 200K 对比需要单独生成 180K 版本，避免两组都能直接读完整个仓库。两套题的 ID 相同，实验结果应写入各自独立的目录。

```sh
.venv/bin/python -m ases gen-tasks --seed 1001 --tokens 180000 --out runs/s0-180k/dev.jsonl --work runs/s0-180k/generation
```

正式实验需要配置好计量代理的凭证和 Pi 镜像。下面的命令会发起计费调用，并在 `runs/s0-180k/trial/report.md` 写入实测报告。

```sh
.venv/bin/python -m ases run --tasks runs/s0-180k/dev.jsonl --groups A,B,B0,C --exp runs/s0-180k/trial --budget 10
```
