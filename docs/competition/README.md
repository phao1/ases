# ASES 关键竞争力实验

本分支的[设计依据、测量结果与反例](08-measurement.md)和[源码](../../src/ases/)配套。八个分支都从 [04f18ba](https://github.com/phao1/ases/commit/04f18ba3680d845300711ae7bb6a167f9ff53bed) 独立分出。一次只检验一个变化。按[核心竞争力](../09-核心竞争力与验证.md)和[技术计划](../19-关键技术下一步计划.md)，前七项改变求解或对照策略，第八项复核结果。

## 选择方向

| 分支和研究记录 | 统一入口的分组，首项为对照 | 开发题上限 | 先看什么 |
|---|---|---:|---|
| [01 地址空间](https://github.com/phao1/ases/blob/competition/01-address/docs/competition/01-address.md) | recall · auto / cited | T8 × 24 | 实际换入、重复取回、被挤掉的线索 |
| [02 结构切分](https://github.com/phao1/ases/blob/competition/02-partition/docs/competition/02-partition.md) | split · static / directory / random | T6 × 12 | 分区指纹和专家读取、找全率、误报、费用 |
| [03 全局导航](https://github.com/phao1/ases/blob/competition/03-navigation/docs/competition/03-navigation.md) | global_view · on / query | T2 × 12 | 2M 仓库中找到目标原文的步数与成本 |
| [04 通信协议](https://github.com/phao1/ases/blob/competition/04-protocol/docs/competition/04-protocol.md) | handoff · prefix / evidence | T7 × 16 | 长消息中的完整依据、反证和误报 |
| [05 状态一致性](https://github.com/phao1/ases/blob/competition/05-consistency/docs/competition/05-consistency.md) | consistency · observe / fresh | T3 × 8 | 改动后旧信息的曝光、重读与修复回归 |
| [06 可验证合并](https://github.com/phao1/ases/blob/competition/06-merge/docs/competition/06-merge.md) | merge · off / item | T7 × 16 | 实际核验、误收、漏报与未决项 |
| [07 跨区会商](https://github.com/phao1/ases/blob/competition/07-consult/docs/competition/07-consult.md) | consult_rounds · 3 / 2 / 1 | T8 × 24 | 实际压缩、传递前提、调用数与通过率 |
| [08 度量审计](https://github.com/phao1/ases/blob/competition/08-measurement/docs/competition/08-measurement.md) | 只读复算上述档案 | 不作答 | 缺题、开关漂移、费用和失败主因 |

## 准备独立工作树

已有本地工作树可直接进入。其他机器在仓库根目录执行下面的命令。以 03 和 08 为例，其他方向替换分支名和目录。若打算继续开发，可以在对应工作树上用 `git switch -c` 新建本地研发分支。保留已有 Portal 的工作树和历史账本。

```bash
git fetch origin "refs/heads/competition/*:refs/remotes/origin/competition/*"
git worktree add --detach ../ases-cycles/03-navigation origin/competition/03-navigation
git worktree add --detach ../ases-cycles/08-measurement origin/competition/08-measurement
```

用同一个安装了 pytest 的 Python 3.12。命令均从所选分支根目录执行。统一入口会选择当前工作树的 `src`。每个工作树独立解析模型配置，可将 `ASES_MODELS_FILE` 指向已有配置的绝对路径，按[本地指南](../10-公司内部运行指南.md)配置模型及隔离。只用模型档名作参数。05 需要可用的同版本执行内核，模型产生的命令与测试应在可隔离的实验环境运行。检查默认的 `auto` 隔离是否降级。

## 启动一个方向

在 08 中，plan 列出已登记分组，check 只测试审计器。以下 run 命令仅在 01–07 各自的工作树可用。前两条命令不启动模型。默认从目标题型按原始顺序取前三题，每组重复 1 次。03 在实跑前用种子 7 生成 2M 仓库，其他方向使用仓库已有开发集。

```bash
python -m scripts.competition_loop plan
python -m scripts.competition_loop check
```

有可用模型和额度时，显式启动**一轮**。以下 Bash 变量分别是已配置的模型档名和每组美元预算。PowerShell 使用 `$env:PROFILE` 和 `$env:ARM_USD` 代替两个引号中的表达式，也可直接传入档名和金额。

```bash
python -m scripts.competition_loop run --profile "${PROFILE:?}" --budget-per-arm "${ARM_USD:?}" --cycle 1 --limit 3
```

- 01、03、04、05、06 各 2 组、6 份作答。02、07 各 3 组、9 份。全跑一轮共 **16 组、48 份作答**。每组可能有多次模型和专家请求。若每组预算为 B 美元，七个方向的配置预算合计 16B 美元。组内任务串行，专家可能并发。预算按档内价格和网关计量执行，服务商实际账单需另核。缺价格的档需先配置费率，确实免费的服务可声明 `free=true`。
- 固定 C 组、200K、同提交、同题序及档名。运行前检查代码和计划是否干净。产物位于 `runs/competition/<方向>/<完整提交>/round-1/`，内含计划和各组目录。问答题另产出 `fidelity.md`。各研究记录里的手动扩大实验是可选的独立方案，无需与统一入口重复执行。
- 同参数同轮号用于恢复中断。若某组超额、无计量、丢题或发生程序异常，先停查。改动代码须重新提交并另开轮次。增加样本用新的 `--cycle` 和 `--limit`，前后轮重复题不能当成新增独立题。一次命令结束后不会自启下一轮。
- 个人 Loop 的启动词可用下段。将方括号内替换为实际值，分别在每个独立的工作树使用。

> 只负责当前分支。先读 AGENTS.md 和 docs/competition/README.md，核对当前提交与本方向的研究记录，跑 plan 和 check。用模型档 [档名]、每组 [金额] 美元，仅执行 cycle [轮号] 的前 [题数] 题。保留所有对照、回归和未触发样本。用 08 审计实际账本，查失败轨迹，写明一个主因和对应步骤，给出下一轮唯一改动及反例。到本轮预算或出现不可比条件时停止，不追加调用或更换题目。

## 在 08 中复算

进入 08 工作树，将第一条命令的目录替换为技术分支最后打印的轮次目录。所有工作树放在同一父目录时，第二条命令可一次复算整轮。只有部分方向运行时使用第一条。

```bash
python -m scripts.competition_loop audit "/path/to/round-1"
python -m scripts.competition_loop audit-all .. --cycle 1
```

检查输出中的 `exposure`、`cells`、`total_usd`、`retry_usd` 和 `review`。差值为候选减首组。无触发记 `no_signal`，试跑记 `pilot`，有足够题目和可变结果时才输出诊断区间。对照题目中的调用路径、效果和成本后再决定是否扩大。详见 [08 的复算标准](https://github.com/phao1/ases/blob/competition/08-measurement/docs/competition/08-measurement.md)。

## 与现有平台的关系

统一入口使用自有开发题。它不提交公司平台任务，也不改写 [Desktop Loop v3](../desktop-loop/V3.md) 的串行研发与历史记账规则。不能把这七个提交当成同一个候选的并行重复实验。01、03、04、05 另在满足各自前置条件的标准 200K scout 包中接入了候选，原生对照和快速检查保持原行为。平台对比 200K ASES 和 1M 原生时还改变了系统与窗口，归因仍需同窗口同模型的 ASES 对照。02、06、07 请使用本地分组验证，默认平台预设不会触发这些对照。各方向仍属开发实验，不进入正式验收或保留集。
