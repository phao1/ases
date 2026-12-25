# 04 让长结论带着完整出处交给主控

分支 `competition/04-protocol`，基线 `04f18ba`。本轮只改变协议 v2 的 BOARD 提示行如何让出空间。固定专家选择、会商轮次、消息 JSON、入板条件、冲突和失效规则、评分、模型及预算。可证伪的假设是，在原先会截断出处的任务中，先为出处留空间能提高完整引用可见率，且不会增加误报或减少找全率。

## 为什么改这一跳

标准 200K scout 的开局专家通过 `edit_opening.opening_review` 提交发现。开局观察只列每区的条数，主控通过 `_compose` 的 BOARD 行接收内容。QA、手动询问和会商也会使用这个入口。旧版对每条记录最多取前 130 个估算 token，长段文字排在置信度、依据、规则、反证对象、地址之前。即使整窗还有空间，主控也可能看不到最后的出处。单改 `ContextMessage.render` 不能覆盖这条开局路径。

在线核对了下列官方论文摘要和项目资料，未移植模型或引入依赖。

- [Jiang 等，LLMLingua，EMNLP 2023](https://aclanthology.org/2023.emnlp-main.825/) 用预算控制和分层压缩保持语义。[LongLLMLingua，ACL 2024](https://aclanthology.org/2024.acl-long.91/) 关注关键信息的位置与密度。这里结构字段已知，使用确定性预算，避免让模型改写地址。
- [Gao 等，ALCE，EMNLP 2023](https://aclanthology.org/2023.emnlp-main.398/) 分开评价正确性和引用质量。因此下表只衡量出处能否看见，结论是否成立仍需核验原文。
- [OpenAI Agents SDK 的输入过滤](https://github.com/openai/openai-agents-python/blob/main/docs/handoffs.md#input-filters) 区分会话记录与实际前递的输入。沿用这一边界，完整快照和分页查询保持原状，仅调整本轮输入。论文摘要可从 [ACL 官方数据](https://github.com/acl-org/acl-anthology/tree/master/data/xml) 的 `2023.emnlp.xml` 和 `2024.acl.xml` 核对。

## 机制和边界

- `handoff=auto` 是 CLI 默认，沿用旧行为和旧结果字段。`handoff=prefix` 固定为原渲染并记录对照计数。`handoff=evidence` 打开候选。显式实验要求 v2，不能写入已有的正式 ECC 协议。
- 可直接装下的行保持原样。仅对超出行预算且有地址的记录，先保留黑板 ID、状态、极性、条目、置信度、依据、规则、反证对象和全部地址，再用余额裁剪说明。不提高模型自报置信度，不把推断变成核实。
- 若结构字段本身装不下，给出整条 ID 及查询提示。极小预算只显示 ID 和省略号，连 ID 都放不下时沿用页尾提示。可用 `board {"op":"query","filter":"c000002","page":1}` 按 ID 翻页。只有指针或只有半句文字时，不把整条结论记作已传递。
- 缺点是解释中的条件和否定词仍可能被截掉。大量地址或很长的条目会增加回查需求。若所有行都短，或没有专家提交带地址的声明，此机制没有改善空间。

## 已做的离线对照

在分支根目录使用 Python 3.12 和 pytest。命令输出包含预算扫描的 JSON 汇总。

```sh
python -m pytest -s tests/test_handoff_evidence.py tests/test_eval_agent.py -k 'handoff_evidence or opening or standard_scout_handoff'
```

固定两条相反声明、两个源地址、一项未覆盖来源和一次补读请求，遍历 0 到 500 共 501 档 BOARD 预算。两组均有 1,002 次有效带地址记录可供展示。每档重用同一黑板，**不是 501 道独立题**。

| 机制观测 | 原截前缀 | 保留证据 |
|---|---:|---:|
| 渲染出 ID 的次数 | 883 | 902 |
| 完整保留全部出处的次数 | 427 | 818 |
| 第二条反证的末尾地址可见档数 | 0 | 391 |
| 只给出 ID 指针 | 0 | 84 |
| 超过预算的档数 | 0 | 0 |
| 预算 500 时的估算用量 | 187 | 185 |

另做真实调用路径的离线回放。QA 两组均调用三次，落盘黑板逐字节相同。标准 scout 模拟两个区域分别提交中文长声明，三个主控回合共有六次带地址记录进入提示，六次均保留了地址。还覆盖过期失效、超长元数据和关闭专家或白板。以上没有调用真实模型或启动平台任务。

## 明天的 loop

**平台验证。** 使用本分支构建的标准 scout 包，配置 200K、无快速时限，保留 experts 和 board。此路径自动启用候选。原生对照、其他窗口、快速检查及关闭上述能力时不启用。按已有任务清单冻结同一份 paired5，单独记录本分支提交号和基线提交号。先比较两次运行中的 ASES 同题结果，原生组用于观察环境波动。旧基线没有新计数，不要将缺失填成 0。原有 v3 账本按既定规则管理，勿把新分支覆盖到在途候选上。

**机制对照。** 若要在同一版本下收集两臂计数，在已经配好本地默认模型的工作树中执行以下 Bash 命令。须先有本轮运行额度。示例每臂限额 1 美元，免费模型仍需核对总调用额度。首次只跑相同的前 3 题用于联调，后续另开目录去掉 `--limit 3` 跑 cross 诊断集。重复同一命令只续跑原目录。

```sh
export PYTHONPATH=src
for mode in prefix evidence; do
  out="runs/competition/04-$(git rev-parse --short HEAD)-pilot-$mode"
  python -m ases run --groups C --tasks bench/data/synthdocs/cross/tasks.jsonl \
    --exp "$out" --small-window 200000 --big-window 1000000 --concurrency 1 \
    --limit 3 --reps 1 --budget 1 --models-file models.local.json \
    --tech "index=knowledge,protocol=v2,handoff=$mode" || break
  python -m ases fidelity --exp "$out" || break
done
```

**判读。** 读取每条 `results.jsonl` 的 `meta.handoff_metrics`，或 Eval 记录的 `ases` 同名字段。只统计成功送达主控的 BOARD 行，重复看到同一条会重复计数，重组草稿或拒绝的请求不计。

| 计数 | 含义 |
|---|---|
| `handoff_active` | 本轮所有有效带地址声明，包括预算后未展示的记录 |
| `handoff_rows` | 实际展示出 ID 的带地址声明 |
| `handoff_limited` | 上述记录中原行需要截断的次数 |
| `handoff_packed` | 截短说明后仍完整保留结构字段和全部出处的次数 |
| `handoff_query_only` | 结构字段放不下而仅给回查指针的次数 |

完整出处可见率 = `(handoff_rows - handoff_limited + handoff_packed) / handoff_active`。分母为零记缺测。每题分别计算，配对看变化，避免长轨迹主导结果。联调三题若均无截断则停止扩量，换有长声明的诊断样本或用上述固定回放。正式判断至少每类十对且有机制触发，要求可见率提升、找全率及成功率不降、误报不增加，同时看 `fidelity.md`、回查次数和输入 token。任一超窗、未计量、版本或题单不一致先停查。出现回归时先核对被裁掉的条件、被后移的条目和回查成本，保留反例，回退至基线。未达到样本量只报告观察。
