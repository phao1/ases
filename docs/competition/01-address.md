# 01 · 在同一窗口内找回仍被引用的原文

分支 `competition/01-address` 从 `04f18ba` 分出。假设是，在引用旧行号后又连续查找文件的长任务里，保留一页仍有用的旧原文能减少重复取回，同时不挤掉最近一次工具反馈。

## 为什么选择这一种换入

- [Zhang 等的 H₂O 论文及作者概述](https://github.com/FMInference/H2O#overview) 将近期内容与重要内容共同保留。其研究对象是注意力和 KV 缓存。这里能够观测的是工具交付与明确引用，无法读取注意力权重，不沿用论文的性能数字。
- [LangChain ClearToolUsesEdit](https://github.com/langchain-ai/langchain/blob/master/libs/langchain_v1/langchain/agents/middleware/context_editing.py) 用触发阈值、近期保留和工具排除清理结果。本实验把筛选限定在旧的目录、检索和展开结果，沿用 ASES 的原始观察与行段。在线查验了这两处公开项目。
- [MemGPT](https://arxiv.org/abs/2310.08560) 是项目 [文献清单](../18-关键技术引用文献.md) 中分层工作集的参照。当前仅实现 [上下文地址空间](../26-上下文地址空间.md) 的输入观察换入，模型输出与网关不变。

## 机制与保护条件

先让原有 FIFO、窗口预算和恢复策略完成组装。启用 `--tech protocol=v2,recall=cited` 后，若已换出旧观察，且当前至少保留两条，检查最早的一条是否为 grep、展开、区域或文件目录。只有找到更短的、已完整交付、仍属于当前文件代次的原文页，才替换这一条。工具模式按 JSON 转义后的长度计费，替换后重新走完整预算校验。

候选按新到旧选择。依据是草稿或当前黑板条目引用的文件行范围，整段都要落在实际交付的完整行内。跳过折叠、陈旧、虚拟摘要与未完整交付的页。已由在窗页面覆盖的引用不会再换入。当前版本不推测自然语言指代，也不把单独的符号名等同于已定位行号。紧急压缩按原策略执行。模型仍可能因为看不到旧的搜索结果而漏掉线索，这是必要的反例检查。

原始观察和工具日志不变。PromptView 传递绝对位置，交接、核验、归档和 trace 继续对应同一工具。trace 的 recall 事件记录本次任务内从 0 开始的 `ctx:obs#序号`。成功送达后才累加 `meta.recall.pressure_turns` 和 `recalled_turns`。前者表示出现过换出且仍有观察可交付的非紧急回合，后者表示实际换入的回合数。重复展示同一页也按回合计数。标准 200K scout 在 board 启用且没有快速时限时使用候选，计数位于 Eval 的 ases 字段。原生、其他窗口和 CLI 默认保留原策略。

## 离线验证与明日 loop

在仓库根运行 `python -m pytest -s tests/test_cited_recall.py`。固定短引文、大量搜索噪声及最新结果，普通模式估算输入从 244 降至 100，工具模式从 275 降至 131。FakeClient 同一四步请求下，末轮能重新看到第 1 行，基线只留下搜索和计算。错误文件、越界引用、过期、部分交付、只剩最近一条及替换更贵时保持原样。模型回复为脚本，不能推断成功率。

用本地 C 组配对时保持模型、v2、任务、窗口和预算相同。以下 Bash 命令先跑开发集全量 24 道 T8 的一次重复，共 48 份作答。模型档与每臂额度由启动者填写。先联调可在两臂均加 `--limit 3`，扩大样本前另建目录。

```bash
set -eu
export PYTHONPATH=src
for mode in auto cited; do
  out="runs/competition/01-address/round-01/$mode"
  python -m ases run --tasks bench/data/synthdocs/cross/tasks.jsonl --only-types T8 \
    --groups C --tech "index=knowledge,protocol=v2,recall=$mode" --exp "$out" \
    --small-window 200000 --big-window 1000000 --concurrency 1 --reps 1 \
    --model-profile "${PROFILE:?}" --budget "${ARM_USD:?}"
  python -m ases fidelity --exp "$out"
done
```

也可用 `ases ablate --switches recall` 单独验证，注意 ablate 会统一设定其他能力开关。先核计量、实际候选版本和触发次数。零触发时标记无信息，查看长任务 trace 里是否有换出和可匹配行号，停止扩大相同样本。至少 10 对时检查成功率、重复取回次数和输入 token。建议仅在无新增失败且重复取回或实测输入下降时继续。出现陈旧复用、超窗或未计量调用立即停查。候选未进入正式 ECC 注册。
