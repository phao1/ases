# 07 · 多轮会商值得付出几轮成本

分支 `competition/07-consult`，基线 `04f18ba`。针对 [E7 协同推理](../19-关键技术下一步计划.md)，先比较同一小窗口下可传递前提的次数。假设是配置和实现经常落在同一区域时，把二者放进同一轮可降低调用数，同时保留文档到配置的推理链。跨区时，少一次交接可能丢掉关键前提。

## 设计与证据

- [Zhou 等的 LLM×MapReduce，ACL 2025](https://aclanthology.org/2025.acl-long.1341/) 将跨块信息损失区分为依赖与冲突。已核对 [ACL 官方摘要，第 1341 篇](https://github.com/acl-org/acl-anthology/blob/master/data/xml/2025.acl.xml) 和 [作者项目](https://github.com/thunlp/LLMxMapReduce)。这里保留 v2 规则 ID、引文、反证与黑板，只操纵前提传递的轮次。
- [LLMCompiler 的作者说明](https://github.com/SqueezeAILab/LLMCompiler) 区分独立调用和有前提依赖的调用。[LangGraph Pregel 实现](https://github.com/langchain-ai/langgraph/blob/main/libs/langgraph/langgraph/pregel/main.py) 规定同一轮并行参与者在下一轮才看到本轮更新。相应地，我们优先保留计划开头的依赖，合并尾部步骤，并明确提示专家标出缺失条件。这是待检验的策略，未做自动依赖推断。
- `--tech consult_rounds=1|2|3` 是**每次 consult 的专家轮次上限**。默认 `auto` 按原计划运行，兼容历史记录。必须启用 C 组、协议 v2 和 consult。可用 `run` 或 `solve`，正式验收协议、门户菜单和标准 paired5 包仍保持基线。
- `core/consult.py` 先校验每个原始范围，避免合并掩盖缺失来源。超过上限时把尾部范围取并集，按原顺序列出各自的问题，再按同一分区和窗口预算分片。相同来源只分配一次，专家同轮并发，跨轮按固定顺序传递上轮声明。合并导致分片和提示词内容变化，也可能使问题过长，失败会计入 `failures`。不保证每个专家都看见全部资料。
- 默认审计仍执行 lead 筛选，lead 计入调用上限，独立统计。显式的三步“文档 → 配置 → 代码”在上限 2 下成为“文档 → 配置与代码”，上限 1 下三类资料同轮。模型可多次会商或完全不用此工具。任何上限都不会凭空增加轮次。

## 离线对照与反例

在分支根运行 `PYTHONPATH=src python -m pytest -s tests/test_consult_rounds.py`，Python 3.12。11 项用例通过，含真实 SynthDocs 运行器接入、分页、空范围、缺省审计、拒绝调用和未触发路径。下表为同一组三份微型资料、固定三步计划、10K 窗口和 FakeClient 的实测。每次成功专家回复按其实际看见的黑板 ID 累计前提数，重复接收重复计数。输入是专家请求的本地估算，不含编排器、输出和 lead。

| 文件放置 | 上限 | 专家调用 | 专家输入 token | 前提送达数 |
|---|---:|---:|---:|---:|
| 同一区域 | 3 | 3 | 1577 | 2 |
| 同一区域 | 2 | 2 | 1099 | 1 |
| 同一区域 | 1 | 1 | 589 | 0 |
| 三个区域 | 3 | 3 | 1577 | 2 |
| 三个区域 | 2 | 3 | 1669 | 2 |
| 三个区域 | 1 | 3 | 1653 | 0 |

同区时从 3 轮减到 2 轮少一次调用。异区时调用数不变，还多发了 92 个估算 token。此时配置专家与代码专家都收到文档前提，代码专家收不到配置结果。只数送达总量也可能漏掉依赖断点。真实正确率、时延和成本需实跑。

## 次日 loop

本分支统一入口是 `python -m scripts.competition_loop plan`。默认只预览 T8 前 3 题 × 3 臂，合计 9 份作答。用 `python -m scripts.competition_loop check` 做离线检查。统一入口的 `run` 只跑 T8，使用提交号和周期号隔离目录。在 08 分支使用 `--suite cross --variable consult_rounds` 分别比较 3 对 2、3 对 1。下面的扩展实验涵盖 T7，按额度选择一套入口，避免在两个目录重复启动同一批题。

主对照用 cross 开发集 T8 的 24 题，先跑上限 3 和 2，再按额度加 1。默认 T7 审计只有两轮，在 16 题上比较 2 和 1。以下 Bash 示例要求先在本机设置已配置的模型档名 `PROFILE` 及每臂获准的预算 `ARM_USD`，共 5 组、104 份作答。首次联调可在每次 run 加 `--limit 2`，正式扩大时使用新目录。使用同一提交与干净工作树，同组续跑沿用原目录。不同组不得共用目录。

```bash
set -eu
export PYTHONPATH=src ASES_SWEEP_CONCURRENCY=2
: "${PROFILE:?set configured profile}" "${ARM_USD:?set authorized per-arm budget}"
run="runs/competition/07-$(git rev-parse --short HEAD)/round-01"
for test in T8-3 T8-2 T8-1 T7-2 T7-1; do
  python -m ases run --groups C --tasks bench/data/synthdocs/cross/tasks.jsonl \
    --only-types "${test%-*}" --exp "$run/$test" --reps 1 --concurrency 1 \
    --small-window 200000 --big-window 1000000 --model-profile "$PROFILE" --budget "$ARM_USD" \
    --tech "index=knowledge,protocol=v2,consult=on,consult_rounds=${test#*-}"
  python -m ases fidelity --exp "$run/$test"
done
```

1. 在 `results.jsonl` 核对 `meta.techniques.consult_rounds`，每题的 `meta.consult_plans` 按会商顺序列出记录。空数组为未调用，`invalid` 为参数或范围错误，`blocked` 表示无剩余额度。普通记录中 `requested > planned` 表示触发合并。要复核 `completed == planned`、`expert_calls == expert_replies` 和 `failures == 0`，单看轮数无法判断完整性。另记 `lead_calls`，使用 `premises_sent / premises_available` 核对每次成功交付中上轮 ID 的保留比例，分母为零记缺测。
2. 按题号和重复序号配对，两类题分别报告全样本成功率、单边成功数、总 token、耗时和交接损失。对照 `traces/*.jsonl` 的 `consult_plan`、`premises` 与 `expert_compose`，抽查同区和异区下配置前提是否传至代码专家。两臂原始计划不同、未用会商或未合并均要标出，保留全样本。超过三步的原始计划在上限 3 时也可能合并，须单列。
3. 建议试验门槛为每类至少 10 个有效配对、至少 3 题触发合并，无由对变错且每题总 token 中位数至少下降 10%。未触发、样本不足或代价上升时不扩量，遇超窗、漏计量、预算耗尽或版本不符先停查。若丢失跨轮前提，保留反例并退回 `auto`。这些门槛仅用于决定是否追加实验。关闭会商、大窗口及 RLM 仍需另开对照，不得由这组数字推算。
