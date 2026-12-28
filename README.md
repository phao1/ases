# ASES — Autonomous Software Engineering System

仓库太大，模型一次读不完时，ASES 让多个编程助手分头阅读，再核对线索、回答问题或修改代码。我们用同一批题检查这种分工能否达到大窗口助手的通过率，同时比较费用和耗时。

第一轮实验把每次请求和回复的总长度分别限制在 10 万和 20 万 token。生产中，ASES 的每个助手最多用 20 万 token。长期目标是在 100 万到 100 亿 token 的工程中保持相同的解题能力。

**第一次使用公司平台**　同步 `eval` 分支，双击 `start-portal.bat`。在「评测任务 → 平台预设实验」核对题号和共用模型，确认预览为 **1 题 × 2 组 × 1 轮** 后点「启动任务」。默认让 ASES 200K 和原生 OpenCode 1M 各做一次，比较判题结果、Token 消耗与耗时。[查看联调与配对实验说明](docs/17-公司平台配对实验.md)

**查看结果**　刚提交的任务在「评测任务 → 任务历史」里查看。直接打开 `docs/portal/index.html` 可以浏览生成页面时保存的「离线报告」。

| 文档 | 内容 |
|---|---|
| [docs/00-需求规格-V0.3.md](docs/00-需求规格-V0.3.md) | 需求规格（ECC 定义、需求追溯、补齐需求 G1–G10、评测协议、分阶段验收） |
| [docs/01-参考文献与借鉴.md](docs/01-参考文献与借鉴.md) | 参考文献与借鉴清单 |
| [docs/02-端到端设计.md](docs/02-端到端设计.md) | 端到端设计（实验参数表、比较组、判定规则、ASES 核心） |
| [docs/03-评审决议.md](docs/03-评审决议.md) | 对抗评审 17 条意见的逐条决议 |
| [docs/04-Mac运行说明.md](docs/04-Mac运行说明.md) | 在 Mac 上运行（原生 + Docker），含 200K → 1M |
| [docs/05-实验结果与结论.md](docs/05-实验结果与结论.md) | **R1（100K → 200K）/ R2（200K → 1M）结果与结论** |
| [docs/09-核心竞争力与验证.md](docs/09-核心竞争力与验证.md) | **核心竞争力、实现程度、关键指标（含论文和友商参考）与验证方法** |
| [docs/10-公司内部运行指南.md](docs/10-公司内部运行指南.md) | **换成自己的模型、不用 Docker 怎么跑** |
| [公司平台配对实验](docs/17-公司平台配对实验.md) | 同模型比较 ASES 200K 和 OpenCode 1M、逐项消融、查看证据和下载反馈 |
| [Desktop 单轮优化](docs/20-Desktop单轮优化.md) | DSH 用 Browser Use 下载原始记录、本机分析、回传脱敏结论，核对 eval 分支改动并复测 |
| [Desktop Loop v4 · 启动与续跑](docs/desktop-loop/V4.md) · [提示词](docs/desktop-loop/V4-PROMPTS.md) | 从 T3 跨模块规划到 T7 多 Agent 协同，再到 T1 上下文复用。双槽独立验证，按证据推进 |
| [Desktop Loop v3 · 历史周期](docs/desktop-loop/V3.md) | 同一候选并行评测多个独立任务，EXP-007 按原账本收尾 |
| [Desktop Loop v2](docs/desktop-loop/README.md) · [DeepSeek / DSH 启动提示词](docs/desktop-loop/DSH-START.md) | 五题配对、断点恢复、回归自动诊断和单项纠正。先接续首周期，后续周期单独授权 |
| [评测平台单文件与 Docker 运行指南](docs/15-评测平台二进制.md) | 构建可上传的 ASES，验证容器内改题，提交一题并查看产物 |
| [docs/14-Windows运行说明.md](docs/14-Windows运行说明.md) | **在 Windows 电脑上怎么装、怎么跑** |
| [docs/11-结果导出与导入.md](docs/11-结果导出与导入.md) | 把一台机器上的结果带到另一台 |
| [docs/13-正式验收v2.md](docs/13-正式验收v2.md) | 正式验收怎么跑、怎么看结果 |
| [docs/PROGRESS.md](docs/PROGRESS.md) | 进度日志 |
| `ASES_架构设计方案_V0.2.docx` / `ASES_V0.2_实现设计文档.docx` | V0.2 架构与实现设计（目标架构） |

状态：100K → 200K 和 200K → 1M 两组缩比实验以及换新仓库的复测都已完成，样本内多个小窗口合作不低于单个大窗口（见 docs/05）。正式验收、真实项目和 10M 规模将在新模型上重跑。
