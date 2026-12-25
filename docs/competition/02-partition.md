# 02 · 哪种切法更容易把证据交给同一位专家

分支 `competition/02-partition`，基线 `04f18ba`。本分支按 [技术 2 的 E2 计划](../19-关键技术下一步计划.md) 做可证伪的对照，保留默认依赖切分。此前的 C 和 C1 对比同时改变了有无区域专家，无法区分按依赖切与随意切的贡献。

## 实测与反例

使用 200K 窗口，单区上限 120K。取 `s0-900k-edit/dev.jsonl` 全部 8 道 T3，按真实初始状态生成知识图。8 题共享同一份 259 文件的仓库，跨文件边总权重 636。每题要同步处理目标及调用点所在的 9 个文件。

| 切法 | 区数 | 跨区边权 | 跨区边权占比 | 证据跨区题数 | 证据占用区数均值 |
|---|---:|---:|---:|---:|---:|
| 依赖 static | 8 | 127 | 19.97% | 8/8 | 6.125 |
| 路径 directory | 8 | 476 | 74.84% | 8/8 | 8.000 |
| 随机 random | 8 | 548 | 86.16% | 8/8 | 5.500 |

依赖切分大幅减少了全图跨区边，但在这组跨模块改动上，随机切分让证据平均少占 0.625 个区域。全图局部性不能代替逐题取证。单一仓库与固定的一次随机排列只适合发现反例。这里没有真实模型成功率，也没有改变技术成熟度。

同档窗口再测 `s0-900k/dev.jsonl` 全部 12 道 T6，使用 code 图。每题 33 文件，跨文件边权 289。依赖、路径、随机依次得到 9、8、8 区，跨区边权占比 70.59%、91.70%、87.89%，平均占用 2.750、2.667、2.583 区，三者均有 8/12 题证据跨区。区数不同意味着通读全仓会改变专家调用数。应同时报告成本和解题效果，不可直接归因为同等费用下的收益。

## 设计和依据

- [Sanders 与 Schulz 的 KaHIP 技术论文，第 1、2 节](https://github.com/KaHIP/KaHIP/blob/master/manual/kahip.pdf) 讨论容量约束与边割。ASES 既有贪心聚合保留为 static，继续复用 first-fit 装箱和文件名排序规则，未引入外部图库。
- [Karypis 的 METIS 手册，第 3.2 节](https://github.com/KarypisLab/METIS/blob/master/manual/manual.pdf) 指出加权边割只能近似实际通信开销。因此同时记录跨区边权占比、占用区域数和问答交接结果。[DGL 分布式分图实现](https://github.com/dmlc/dgl/blob/master/python/dgl/distributed/partition.py) 并列支持 METIS 和随机对照。这里把随机分配改成固定乱序后装箱，避免文件大小相差悬殊时突破上限。
- directory 按相对路径字典序装箱，允许后续小文件回填空位。random 按固定种子 2026、零字节、UTF-8 路径拼接所得的 SHA-256 排序，路径打破平局。两者均忽略依赖和 Java 包关系。超限单文件独占一区并标记 oversized，沿用专家分片机制。跨区边权占比分母为所有正权跨文件引用，双向分别计、剔除自环。无边时输出 null。
- 对照在加载静态索引之后、配置实际区域预算之前生效。code 更换区域目录，knowledge 同步重建树、邻区提示和地图，编辑重建索引时继续使用所选切法。模型摘要可能导致各臂额外付费和旧摘要复用，对照仅支持确定性提纲。默认 auto 和原有 question 行为保留。显式 static、directory、random 在 `meta.partition` 中记录初始分区指纹、区域数、边权和种子，trace 中对应 partition 事件。无交接日志时不会用旧静态区域近似新对照的专家可见性。
- 离线诊断只接收自有 SynthShop 题，应用题目初始补丁后建图。分区完成后才按链路、变异位置、调用点和参考补丁的文件集合评估证据分布。未找到全部文件时记为未知，分母只含覆盖完整的题。不同题的边权合并计算，重复的相同仓库不构成独立样本。运行时切分只使用文件路径与大小，静态臂还使用依赖图。

## 明天的 loop

在分支根目录使用 Python 3.12，先离线核验。PowerShell 可先设 `$env:PYTHONPATH="$PWD\src"`，下列命令中的 `python` 可换成 `py -3.12`。

```bash
export PYTHONPATH=src
python -m pytest tests/test_partition_controls.py
python -m ases partition-audit --tasks bench/data/s0-900k-edit/dev.jsonl --only-types T3 --index-profile knowledge --window 200000
python -m ases partition-audit --tasks bench/data/s0-900k/dev.jsonl --only-types T6 --window 200000
```

实跑使用 ASES 自有题集入口，Portal 本地批次的「分块方式」也能选。Desktop Loop v3 的远端 paired5 预设没有该参数，不要把平台默认运行当作分区消融。以下是 Bash 模板，执行前设置 `PROFILE` 为已配置模型名，`ARM_USD` 为已授权的每次 run 费用上限，编辑题需同一个可用的执行内核。共 8 次 run、144 份作答，包括 C1。无额度时仅做上面的离线核验。

```bash
set -eu
export PYTHONPATH=src
: "${PROFILE:?set configured model profile}" "${ARM_USD:?set authorized budget per run}"
for arm in static directory random no-experts; do
  group=C
  sweep=on
  mode=$arm
  if [ "$arm" = no-experts ]; then group=C1; mode=static; sweep=off; fi
  common=(--model-profile "$PROFILE" --groups "$group" --split "$mode" --protocol v2
          --tech consult=off,recursive=off,resolve=off,verify=on,global_view=off
          --small-window 200000 --big-window 1000000 --budget "$ARM_USD" --reps 1 --concurrency 1)
  python -m ases run "${common[@]}" --tasks bench/data/s0-900k/dev.jsonl --only-types T6 --tech "sweep=$sweep" --index-profile code --exp "runs/e2/t6-$arm"
  python -m ases fidelity --exp "runs/e2/t6-$arm"
  python -m ases run "${common[@]}" --tasks bench/data/s0-900k-edit/dev.jsonl --tech sweep=off --index-profile knowledge --exp "runs/e2/edit-$arm"
done
```

1. **触发核验**。审计题使用 code，三个 C 臂均打开 sweep，避免区域数直接改变初始步数上限，另记实际 sweep 批次数。编辑题固定 knowledge 和平面目录。历史 code v1 编辑提示不展示区域工具。看 `results.jsonl` 的 `meta.partition.placement` 是否和离线对应，核查各臂的 `sweep`、`ask_region`、可见范围、专家调用数及实际预算。无专家调用的题保留在全样本，同时标记未触发。C1 用于估算整个辅助机制的贡献，编辑时它还会关闭委托，单列解释。
2. **预登记**。同题、同重复配对，T6 主看找全率与误报数，编辑题分 T1、T3、T4 报成功率。另列费用、耗时、输入 token、区数和调用上限。主比较 C-static 对 C-random，沿用 E2 的成功率差至少 +10 个百分点作为后续复测信号。C-directory 是低成本替代对照。不同题型分开报告，少于 10 对只报试跑，单次结果不支持正式 ECC 判断。
3. **停止条件**。缺臂、预算耗尽、超窗、未计量、版本或题集不符时停止解释，先核对账本。若分区相同或未触发区域工具，记为无信息。跨区边减少但找全率不升或误报升高时，先看 S1 可见性与交接损失，不调种子挑结果。没有新授权不追加轮次，不接入保留集。
