# 06 让复核引文指向正在判断的函数或配置键

分支 `competition/06-merge`，基线 `04f18ba`。本轮假设是，逐项复核时给出候选自身的定义，并要求判定附上来自该定义的原文行，能减少误收和误删。先验证引文归属，再在相同模型、题目和预算下测答案精度及召回。

## 选择最终合并环节的原因

协议 v2 下 `sweep` 直接把声明送入黑板。`consult` 的审计筛选会合并同名项，跳过显式冲突。两条路径都可能把需要复核的清单交给 `AnswerReview.check_items`。在这里，旧机制优先使用高置信度声明的地址，`excerpt` 只要求引文是所给任一片段中的子串。假如专家把 A 的结论写到了 B 的地址上，核验 B 的原文就有可能确认或否决 A。即使地址正确，`return 1` 也可以匹配 `return 11`。

本轮在线核对了以下资料。

- [Gao 等，ALCE，EMNLP 2023](https://aclanthology.org/2023.emnlp-main.398/) 的[官方摘要](https://github.com/acl-org/acl-anthology/blob/master/data/xml/2023.emnlp.xml)及[作者评测代码](https://github.com/princeton-nlp/ALCE/blob/main/eval.py)分别检查答案正确性和引用质量，使用推断模型判断引用支持并区分精度和召回。这里先用确定性程序检查归属，语义判定继续使用原有的一次复核调用。
- [Microsoft GraphRAG 的全局检索](https://github.com/microsoft/graphrag/blob/main/docs/query/global_search.md)先生成局部回答，再排序、筛选和汇总。ASES 已有这些阶段，本轮固定其行为，以隔离末端复核变量。
- [OpenAI Python SDK 的引用标注结构](https://github.com/openai/openai-python/blob/main/src/openai/types/responses/response_output_text.py)保留文件标识和输出位置。这里把位置约束落实到来源一侧，用规范地址、实际展示范围和行号核实引文。

## 单变量设计与局限

- 使用 `--tech protocol=v2,index=knowledge,verify=on,resolve=off,merge=off` 保留原复核，将末项改为 `merge=item` 启用候选。默认 `auto` 保留旧行为与序列化。未改评分、正式协议字段、会商、冲突仲裁或区域门槛。
- `item_proof.item_blocks` 先解析候选本身。接受精确符号、无歧义的点分后缀及规范配置键。仅在完整定义装得下时，才在同一预算内附上第一份能完整装入的关联证据。若只有定义能放下，模型仍可返回证据不足。
- 每个待查项最多请求一次原有的 `<run>.verify`，要求返回 `verdict`、整数 `line` 与整行 `quote`。程序只对照第一块声明范围与指定物理行的交集，忽略两端空白。即使两个 JSON 键共享一行，它们的原文跨度也不同。
- 有效判定生成一条独立的带地址结论，避免把未核实的旧声明一并升级。只有具有合格引文的 `refuted` 才能**通过本次复核**移除待查项。无效引文、无法定位、超出预算或模型无法判断时保留待查项并记录未核验。已有核验、冲突和反证沿用原处理。
- 局限包括整行要求可能拒绝合理节选，跨文件规则仍需模型解读，TOML 内联表可能共享声明，且引用了函数内的真实行也可能推理错误。候选不会找回此前未上报或被筛掉的条目，保留未核验项也可能让误报留在答案中。已有黑板核验不会自动重做。
- **适用范围为 T6、T7 和 R6 的待复核项。** 标准 scout 编辑题不走该路径。强制 `verify=on,resolve=off` 可让小仓库的 v2 清单也进入逐项复核，避开自动启用所需的区域数条件。未接入混合题型的正式验收，使用 `ases run` 独立对照。

## 已完成的离线验证

在仓库根目录、Python 3.12 下运行。

```sh
export PYTHONPATH=src
python -m pytest tests/test_item_merge.py
python -m scripts.merge_probe
```

新增 23 个用例通过。配对回放中，两个相邻函数的证据被刻意调换，脚本复核员对收到的第一段实现执行同一条规则。两组各用两次复核，原机制误收 1 项、漏掉 1 项，候选两者均为 0。另用 9 类错误引文分别触发肯定和否定判定，18 次全部被拦下，未自动删除候选。测试还覆盖同一行的相邻 JSON 键、重名、预算耗尽、窗口约束和开关校验。

第二条命令只在离线诊断中读取 cross 开发集已知标注。按原种子重建政策、配置及实现，应用各题变异，跳过填充文件，在 195,000 估算 token 的来源预算内做地址和行号往返。标注不传给求解器。

| T7 开发集检查 | 结果 |
|---|---:|
| 审计题数 | 16 |
| 函数与配置键成功定位 | 40 + 32，共 72/72 |
| 关联证据随定义完整装入 | 72/72 |
| 含字母或数字的展示行可核对 | 192/192 |
| 每行末尾追加一个数字后仍被接受 | 0/192 |

这是已知地址上的可定位率和错误引文检测结果。真实模型是否能找全条目并正确判断，仍需以下实验。

## 明天的 loop

模型配置和额度获准后运行。以下 Bash 示例使用本地默认模型配置，每臂限额 1 美元，按实际批准额度调整。先在两条命令共同参数中加 `--limit 3` 并用独立的 `pilot` 目录联调。全量使用下方目录，同样的命令用于断点续跑。固定相同提交及同一模型，两个实验目录不得混用。

```sh
export PYTHONPATH=src
for mode in off item; do
  out="runs/competition/06-$(git rev-parse --short HEAD)-t7-$mode"
  python -m ases run --tasks bench/data/synthdocs/cross/tasks.jsonl --only-types T7 \
    --exp "$out" --groups C --reps 1 --concurrency 1 --budget 1 \
    --small-window 200000 --big-window 1000000 --models-file models.local.json \
    --tech "index=knowledge,protocol=v2,verify=on,resolve=off,merge=$mode" || break
  python -m ases fidelity --exp "$out" || break
done
```

1. 检查两臂 `results.jsonl` 的 `meta.techniques` 仅 `merge` 不同。按题号和重复编号配对，核对原始题集摘要、版本、计量、上限及失败原因。发现超窗、未计量、模型或配置漂移、配对缺失，先停止并排查。
2. 候选 `meta.item_proof.pending` 为需要引用复核的项数，等于 `no_target`、`invalid_proof`、`accepted`、`refuted`、`undecided`、`not_called` 之和。这六项依次表示目标缺失或过大、引文不合规、有效肯定、有效否定、结果无决定、调用额度不足。有效判定占比以 `(accepted + refuted) / pending` 计算。若分母为零，记为未触发。检查 `meta.verification` 和 `meta.unverified_items`，结合 `board/<run_id>.json` 核对新增证据及误删样本。
3. 主判据为同题误报项数下降且找全率和整题通过率不下降，同时观察未核验项数、总 token 和额外费用。按原 T7 集合判分口径用标准答案集合与实际答案集合的差集分别统计漏报和误报，找全率为交集大小除以标准答案数。同时报告全量与有触发样本，避免只选成功案例。若没有触发、每类有效配对不足 10 题或出现召回下降，不据此推广。若三题联调无待查项，可用 `bench/data/s0-900k/dev.jsonl` 的 T6 另开目录复测，单独报告。
