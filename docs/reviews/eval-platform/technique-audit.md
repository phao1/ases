# 公司评测中的八项关键技术

本次审查以 `eval` 分支 [d554c44](https://github.com/phao1/ases/tree/d554c447dc5ec86f6f88e81e8904317fe8102112) 为基线。下文记录改造前的行为。技术名称来自 [content.json 的 techniques](https://github.com/phao1/ases/blob/d554c44/docs/portal/content.json#L1566-L2241)，验收目标来自[关键指标](https://github.com/phao1/ases/blob/d554c44/docs/portal/content.json#L2287)。公司平台的真实分数要由配对实验给出。

## 哪个程序在做题

平台通过 `opencode` 通道运行上传件。基线的 ASES 上传件把每道题作为 `U1` 编辑任务，使用自己的编排器和工具。仓库另有调用 OpenCode CLI 的本地执行器。基线的打包路径只包含 Python 运行时与 ASES 源码。若要证明“由 OpenCode 执行的 ASES”有增益，需要额外记录实际执行的 OpenCode 版本、调用和窗口。仅凭引擎字段可以确认的是平台调用方式。[上传件入口](https://github.com/phao1/ases/blob/d554c44/src/ases/eval_agent.py#L224-L260) · [打包内容](https://github.com/phao1/ases/blob/d554c44/src/ases/agent_package.py#L38-L69) · [本机 OpenCode 执行器](https://github.com/phao1/ases/blob/d554c44/src/ases/agents/opencode.py#L74-L99)

## 开关能验证什么

八项技术与八个开关存在交叉。每一项实验应同时报告启用范围、实际触发题数和所有预选题的配对增益。零次触发意味着这批题缺少该机制的实测证据。关掉一个前置能力时要把连带关闭的项写进比较名称。[开关依赖及映射](https://github.com/phao1/ases/blob/d554c44/src/ases/abilities.py#L7-L45) · [工具注册](https://github.com/phao1/ases/blob/d554c44/src/ases/eval_tools.py#L70-L96)

| 关键技术 | 编辑路径的实际实现 | 这轮应核对的证据 |
| --- | --- | --- |
| 虚拟上下文地址空间 | `map` 提供符号、调用方和影响面。`knowledge` 加入混合索引与按地址取原文的 `read`。[源码寻址](https://github.com/phao1/ases/blob/d554c44/src/ases/knowledge/resolve.py#L140-L171) | 分别比较基础文件工具、加地图、再加混合索引。检查跨代码与配置题的取回失败、翻页和改错文件。 |
| 按结构切分与放置上下文 | 索引按容量和依赖划分区域，`experts` 允许 `ask_region`。`recursive` 自动模式要求超过 12 个区域，且被问到的区域超出可用空间才拆分。[切分](https://github.com/phao1/ases/blob/d554c44/src/ases/index/partition.py#L25-L122) · [自动条件](https://github.com/phao1/ases/blob/d554c44/src/ases/core/techniques.py#L102-L103) · [超预算判断](https://github.com/phao1/ases/blob/d554c44/src/ases/core/experts.py#L104-L131) | 看 `regions`、专家真实请求数和 `splits`。分别估计启用专家与启用递归的影响。比较切分算法本身还需另一种分区策略。 |
| 分层全局视图 | `overview` 允许展开树。关闭后使用平铺目录，且会商不能再按树节点指定范围。[目录展开](https://github.com/phao1/ases/blob/d554c44/src/ases/knowledge/tree.py#L120-L170) · [会商范围](https://github.com/phao1/ases/blob/d554c44/src/ases/core/orchestrator.py#L573-L580) | 固定混合索引，先在关闭会商时比较树与平铺目录。记录 `expand`、`list_regions` 和首次有效定位前的工具轮数。 |
| 上下文间通信协议 | `board` 同时切到 v2 消息。专家附证据、已读和未读范围，并可补读一次。[消息与补读](https://github.com/phao1/ases/blob/d554c44/src/ases/core/expert_messages.py#L130-L182) | 看专家已读、提出、主控收到和最终采用的事实。当前开关可测协议与黑板的联合效果。 |
| 共享状态与一致性 | 结论绑定来源指纹，源文件变化可使结论失效，复核需要已读范围覆盖。修改后先失效，再按需重建索引。[复核与失效](https://github.com/phao1/ases/blob/d554c44/src/ases/core/blackboard.py#L200-L239) · [编辑处理](https://github.com/phao1/ases/blob/d554c44/src/ases/core/orchestrator.py#L1101-L1115) | 看原文已送达却拒绝复核、依赖变更后仍采纳旧结论、冲突未解决等事件。 |
| 可验证的合并 | `verify` 开启黑板的核实与驳回。默认审计会商会合并并筛选候选。完整 `sweep` 和答题终检属于问答路径。[会商归并](https://github.com/phao1/ases/blob/d554c44/src/ases/core/consult.py#L195-L220) · [问答终检](https://github.com/phao1/ases/blob/d554c44/src/ases/core/orchestrator.py#L825-L865) | 编辑题只报告黑板复核的增益。完整合并要另用带逐项真值的审计题，核对每项的来源、保留与删除原因。 |
| 跨上下文协同推理 | `consult` 在专家轮次之间传递证据前提，受到调用预算约束。[前提传递](https://github.com/phao1/ases/blob/d554c44/src/ases/core/consult.py#L156-L194) | 在专家和黑板都开启时切换会商。重点查看上一轮的关键前提是否在下一轮可见，预算耗尽时哪些区域尚未覆盖。 |
| 窗口硬约束与等效能力度量 | 代理按单次输入加输出检查窗口，缺失用量时可能估算。基线注入端点走 `SMALL_WINDOW`，默认 100K。[默认值](https://github.com/phao1/ases/blob/d554c44/src/ases/config.py#L16-L19) · [入口](https://github.com/phao1/ases/blob/d554c44/src/ases/eval_agent.py#L87-L105) · [网关检查](https://github.com/phao1/ases/blob/d554c44/src/ases/gateway/proxy.py#L494-L524) | 所有组保留窗口约束。核对 ASES 每个角色的上限、单次峰值及估算标记。原生 OpenCode 需单独确认模型、版本和有效窗口，累计 token 不能证明窗口大小。 |

## 已复现的证据交接问题

用 `FakeClient` 在临时工作树中写入一行 `value = 1`，依次执行 `board.note`（地址 `value.py:L1-1`）、读取第一行、`board.verify`。三组脚本只改变读取方式或能力配置。

| 基线配置 | 已送到下一轮的内容 | 黑板反馈 |
| --- | --- | --- |
| 全开，普通 `Read` | `1: value = 1` | 提示还需读取证据 |
| 全开，地址工具 `read` | `1\| value = 1` | `verified` |
| 只开 `board` 和 `verify`，普通 `Read` | `1\| value = 1` | `verified` |

基线只在工具集中缺少小写 `read` 时跟踪普通 `Read`。全开时，普通 `Read` 返回了可见的字符串，却没有携带已送达的源码范围。修复应让两种入口都能登记完整送达的行，并继续拒绝截断行、未读行和已被修改的旧证据。[跟踪条件](https://github.com/phao1/ases/blob/d554c44/src/ases/core/orchestrator.py#L1262-L1267) · [读取分支](https://github.com/phao1/ases/blob/d554c44/src/ases/core/orchestrator.py#L614-L632) · [实际送达记录](https://github.com/phao1/ases/blob/d554c44/src/ases/core/protocol_run.py#L207-L240)

## 判题前先区分改动丢失和解题错误

在一个干净的临时 Git 仓库，用同一测试替身只执行 `create_file(helper.py) → done`。基线编排器正常结束，`git status --porcelain` 显示 `?? helper.py`，裸 `git diff` 输出 0 字节。若执行器只使用指南所写的 `git diff`，新文件可能在提取时遗漏。遇到“工具成功写入、平台零改动”时，先核对平台实际收录的 patch，再分析推理和通信问题。[新建文件逻辑](https://github.com/phao1/ases/blob/d554c44/src/ases/core/orchestrator.py#L1208-L1235) · [平台提取约定](api-guide.md#7-被测二进制契约)

## 上游修复与本轮进展

- [412d8b4](https://github.com/phao1/ases/commit/412d8b4) 将 ASES 新建文件纳入补丁，[b32a9e0](https://github.com/phao1/ases/commit/b32a9e0) 再过滤 shell 生成的常见构建产物。普通 ASES 和只读 OpenCode 侦察组都由 ASES 执行编辑，沿用 [Write 和 Bash 的变更登记](../../../src/ases/core/orchestrator.py)。显式 Write 仍可在构建目录新建源码。
- [原生 OpenCode](../../../src/ases/eval_agent.py) 独立编辑，成功退出后才[补扫新增源码](../../../src/ases/eval_patch.py)。两条路径共用 [Git 初始快照与 intent-to-add](../../../src/ases/core/git_patch.py)，跳过原有和忽略文件，不暂存文件内容。仅原生组的 `new_files` 表示补扫登记数。补扫跳过符号链接、构建目录、未识别类型、非 UTF-8 和超过 200,000 字节的文件。两组过滤范围不同，涉及这些文件的题应逐项核对平台补丁。
- [回归测试](../../../tests/test_eval_agent.py) 已覆盖两组新建文件、普通 Read 对黑板证据的登记和截断行拒绝复核。新版本记录窗口、专家交接与复核计数。OpenCode 侦察组只提供只读调查结果，最终改动由 ASES 完成。实验需把该组合写清楚，实际正确率及提升仍待内网配对评测。

## 结果如何用于下一轮

1. 在开发题上定位问题。用同模型、同题、同轮的成对结果估计每个开关在其余设置固定时的边际收益。先查看只有对照组成功的题，再检查反方向的样本。将失败测试、相关工具轮次和证据地址放在同一条诊断里，模型推断单列为待验证假设。
2. 在独立的验收题上比较 200K ASES 与 1M 原生 OpenCode。按题汇总重复轮次，报告配对成功率差和 95% 区间。下限 ≥ −3 个百分点且费用中位倍数 ≤ 3 才达到北极星合格线，下限 > 0 才有统计上的提升证据。耗时中位倍数另看 ≤ 5 的目标。按题列出缺失、执行异常和零改动。正式验收题的判分只用于出报告。
3. 缺少账单或同口径计价时，token 倍数只能作资源代理。测放大倍数需要仓库知识量和不同规模的质量曲线。找全率、误报率与证据核实率需要逐项真值或答案证据。交接保真率需要把专家读到的关键事实与主控实际收到的事实配对。基线只在临时目录记录内部交接，门户后台缓存的是轨迹摘要。缺分母时显示“缺数据”，避免用工具调用次数代替质量。[交接记录](https://github.com/phao1/ases/blob/d554c44/src/ases/cli_solve.py#L132) · [轨迹摘要](https://github.com/phao1/ases/blob/d554c44/src/ases/eval_tasks.py#L348-L362) · [指标与适用范围](../../08-ASES总体设计与路线.md#关键指标)
