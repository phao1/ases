# 05 共享状态与一致性 · 让历史工具结果跟上编辑

分支 `competition/05-consistency`，基线 `04f18ba`。假设是编辑后屏蔽主控提示中已经失效的工具快照，可以减少模型按旧状态继续改代码的情况。检验时固定 v2 消息、黑板冲突规则、原文核验门槛及预算。

## 缺口与设计依据

[规格 §4.9](../02-端到端设计.md) 和[一致性规格 §5](../30-共享状态与一致性-模块规格.md) 已要求源码变化使依赖声明失效。现有 `ProtocolRun.invalidate` 清除旧读取覆盖，黑板按原文指纹判失效。但 `_compose` 仍从历史数组复制旧工具答复。例如源文件已由 1 改为 2，下一轮既能看到黑板的过期统计，也能看到「已核验，值为 1」的旧查询页。仅检查黑板状态会漏掉这种重放。

| 公开依据 | 对这里的选择 |
|---|---|
| [Adapton 论文及作者项目](https://github.com/Adapton/adapton.rust#theory-and-foundations)，PLDI 2014 *Adapton: Composable, Demand-Driven Incremental Computation*，OOPSLA 2015 [*Incremental Computation with Names*](https://arxiv.org/abs/1503.07792)。核对了[引擎的依赖失效逻辑](https://github.com/Adapton/adapton.rust/blob/master/src/engine.rs) | 把显示给模型的工具快照也视为依赖项。只在下次组装提示时判断是否还能用，不引入全仓扫描。 |
| [Salsa 版本与依赖算法](https://github.com/salsa-rs/salsa/blob/master/book/src/reference/algorithm.md) | 关联文件代次和条目版本。回滚到相同文本也要重新读取。保守处理行号移动的风险。 |
| [TanStack Query 定向失效](https://github.com/TanStack/query/blob/main/docs/framework/react/guides/query-invalidation.md) | 保留按需重读的入口。后台自动重读会改变调用次数和预算，实验中不做。 |

以上核对了论文作者的开源实现和工程文档，论文链接用于追溯。这里的失效粒度与效果由 ASES 自己的对照检验。

## 单变量

`--tech protocol=v2,consistency=observe` 只记录旧快照曝光数，提示与默认 `auto` 一致。`consistency=fresh` 对同样的快照用短提示引导重新读取。未选择实验时不写新计数。CLI 的 run、solve、compare 可显式选择，正式验收协议保持原开关集合。此分支打包的标准 200K scout 在启用 board 且未设短时限时默认选择 fresh，原生组、其他窗口和无黑板组维持原路径。

1. `ProtocolRun.observe` 记录结构化原文、grep 命中文件及黑板版本。分页查询的片段单独跟踪版本，只有满足原规则的完整内容可计交接。显式查询当前的 stale 条目仍能查到。
2. `orchestrator._compose` 先执行已有预算裁剪、短恢复及历史归档。再按绝对下标检查余下观察。文件代次变更、查询或操作回执的版本变更、专家前提被驳回或发生冲突等均使相关快照失效。专家发现由 proposed 晋升 verified 时保留原文。
3. 整页替换，不混拼不同版本。占位符不带原工具头，不给核验授信。保留最新编辑 diff、测试结果、黑板、任务和事件日志，重算完整提示预算，不用腾出的空间补回更早历史。
4. 只在请求成功交付后计数。每次交付中的每个旧快照算一次，重复暴露重复计数。读 `results.jsonl` 中最新有效尝试的 `meta.consistency`，或平台执行摘要的 `ases` 字段。对一个任务令 `E = obsolete_source_views + obsolete_grep_views + obsolete_board_views`，剩余曝光为 `E - obsolete_masked_views`。E 是检测到的机会数，无法证明模型采信了旧状态。字段缺失标为未知。

## 离线复现

在项目根目录，用 Python 3.12 和 pytest 执行。测试使用临时工作区、FakeClient 和进程内模拟网关。

```sh
python -m pytest -s tests/test_fresh_observations.py tests/test_eval_agent.py::test_scout_suppresses_superseded_reads_in_prompts_only
```

9 项通过。三组同走读取、grep、记笔记、查黑板、编辑、重读、完成共 7 次主控调用。编辑前提示完全一致，自动与观察模式全程相同。

| 编辑后两轮 | 观察模式 | fresh |
|---|---:|---:|
| 可检测的旧快照 | 8 | 8 |
| 未屏蔽的旧快照 | 8 | 0 |
| 用户段估算 token 合计，JSON 动作 | 722 | 585 |
| 用户段估算 token 合计，工具模式 | 722 | 584 |

标准 scout 模拟另检出 3 次旧读，3 次均被屏蔽，事件仍保留原始工具返回。编辑 diff 的删除行继续显示旧值，这是需要留下的历史证据。测试还覆盖编辑后回滚、非关联改动、混合命中、窄窗口、分页残片、交付前重组与重复取回。以上是脚本场景，尚无真实模型提分或节省成本的结论。

## 次日验证

先按[本地运行指南](../10-公司内部运行指南.md)配置同一个 Pi 和模型。使用[分支计划](loop.json)固定 C 组、v2、knowledge、200K 窗口，唯一变量是 consistency。用 `plan` 预览三题、六份作答，`check` 仅跑离线测试。最后的 `run` 才启动真实调用，指定模型档和每组获准预算。两组使用同一干净提交，分开存档。扩大到 8 道开发题时另用 `--cycle 2 --limit 8`，避免将两轮重复任务当成独立样本。

```bash
python scripts/competition_loop.py plan --limit 3
python scripts/competition_loop.py check
python scripts/competition_loop.py run --cycle 1 --limit 3 --profile "${PROFILE:?}" --budget-per-arm "${ARM_USD:?}"
```

手动诊断可用 `ases run` 的 `--tech protocol=v2,index=knowledge,consistency=observe` 与 `--tech protocol=v2,index=knowledge,consistency=fresh`，其他参数保持相同。

- 先按任务和重复逐一配对，核对提交、模型、窗口、题集哈希和账本。只有 8 道 T3，报告逐题差异和曝光，不能判定正式成功率。若没有触发，改用可重复的长编辑轨迹独立诊断，保留原轮结果。
- fresh 的已检测旧快照剩余曝光必须为 0。人工抽查工具原文和后续提示，确认是否遗漏、误屏蔽、错误授信。记录通过率、重复读取、总输入 token、耗时及编辑后首次成功测试。曝光归零若伴随修复回归，保留旧策略并定位原因。
- 发现过期证据获核验、计量缺失、超窗、成对配置漂移时立即停止并查原因。不能用平台原生 1M 和分支 200K 的组间差直接估算此机制的贡献。
- **反例与范围** 同一文件仅在无关位置插入注释时会保守屏蔽旧页。混合 grep 中某个文件变动会遮住同页其他命中。未纳入变动通知的外部编辑、无结构化位置的输出、grep 计数和空结果、自由草稿与编辑 diff 中的旧字面值不在本次保证内。保护以既有失效通知为前提。
