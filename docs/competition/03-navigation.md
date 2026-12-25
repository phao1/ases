# 03 · 让有用的原文地址更早出现在知识树中

分支 `competition/03-navigation`，基线 `04f18ba`。对照 [端到端设计 §5.7](../02-端到端设计.md)、[全局视图 E2](../28-分层全局视图-模块规格.md) 和 [验证计划技术 3](../19-关键技术下一步计划.md)。

## 问题和假设

固定地图优先展示公开定义、被引用多的符号和重要文件。同一棵树遇到特定故障时，冷门函数往往在深层。假设在相同 `map_max` 下按题面调整可见地址与分支顺序，能让编排器少走无关分支、更早取回正确原文。对结果的判断仍看成功率、读入成本和误导个案。

* [Aider 仓库地图源码](https://github.com/Aider-AI/aider/blob/main/aider/repomap.py) 的 `get_ranked_tags` 用提及的文件和标识符影响图排名。这里保留已有静态排序，只调整本次提纲。
* [RAPTOR](https://arxiv.org/abs/2401.18059) 的[作者实现](https://github.com/parthsarthi03/raptor/blob/master/raptor/tree_retriever.py) 提供整树检索和逐层选节点两条路径。这里把优先地址向上带，并保留完整分页，避免父节点误排后丢失子树。
* [RepoCoder](https://arxiv.org/abs/2303.12570) 的[作者说明](https://github.com/microsoft/CodeT/tree/main/RepoCoder) 使用检索与生成交替更新上下文。这里固定每次任务的查询文本，方便复现页序和开关对照，无需额外模型或向量服务。

## 实现和边界

1. `--tech index=knowledge,global_view=query` 启用。默认知识树仍为 `on`，`off` 为一层目录，code 索引拒绝 query。标准 Eval 包仅在 200K scout、无短时限制且启用 overview 时自动使用 query。原生组、限时 smoke、其他窗口和关闭 overview 的组保持原路径。
2. 输入只含任务文本和树上已有的地址、标题。标准 scout 的任务还包含只读交接，模型建议可能误导排序。复用按问题切分的分词器，保留原标识符、下划线或驼峰分词和中日韩双字片段。忽略单字符、纯数字与重复词。每个匹配词按 `ln((叶子总数+1)/(含该词叶子数+1))` 计一次分。没有区分性匹配时返回原图。
3. 每组子节点按其最佳后代得分稳定排序。最多将两个得分高的地址提到现有预览前部，按原排名补满，地址并列按字典序。保留节点 ID、父子集合、链接、原文、分区及窗口预算。继续用原有 `render` 和 `expand` 降级分页。仅地图和展开使用临时视图，持久树和增量缓存保持静态。编辑触发索引刷新时重算排序。额外工作包括一次叶子词项扫描和一次有界扇出树遍历。
4. `meta.query_navigation` 记录首次地图的 `matched_units`、`changed_nodes` 和 `map_changed`。平台原始结果、Trace 摘要和执行证据的 `ases` 保留同一组受限数值及 `global_view=query`。启用开关、实际改变地图、模型真正读取原文是三个独立事件。地图下发仍可能因上下文压力被裁剪。

反例包括只描述症状而没有可检索词、相似名称分布在多个目录、侦察建议包含过时符号，以及长地址导致地图降级。此时高分可能挤走静态线索。保留静态预览和完整分页便于回退。无匹配、地图未变、从未展开等情况分别记录，不能按收益归因。

## 离线复现

在分支根目录使用安装了 pytest 的 Python 3.12。PowerShell 先执行 `$env:PYTHONPATH="src"`，Bash 如下。

```bash
export PYTHONPATH=src
python -m pytest tests/test_query_navigation.py tests/test_eval_agent.py -k query_navigation
python -m scripts.navigation_probe
```

新增 11 个专项用例覆盖冷门符号可见性、CJK、无匹配、树缓存隔离、分页、编辑即刻和延迟刷新、真实 Eval 调用链的三种配置与脱敏字段。离线 FakeClient 回放中，28 个函数共享一个文件，静态首图看不到被询问的退款函数，候选首图能看到地址。实际展开、取回并引用原文，记录 1 次展开、1 次命中。正文在调用 read 前未出现在提示中。

探针固定 s0-900k 开发集 T2 的 12 道题，用 seed 7 扩到约 200 万 token。只给排序器题面，独立用 `meta.chain` 对照首图中完整的符号地址。题面本身包含入口名，应更关注未直接给出的链内步骤。统计的是首图可见性，不代表模型通过率、真实运行 token 或 ECC。

本次索引得到 18 个区域、2,000,139 个估算 token，单张地图上限 20,000。首图按完整地址匹配，重复出现只记一次。

| 模式 | 入口可见 | 链内步骤可见 | 12 张首图估算 token 合计 |
|---|---:|---:|---:|
| on 静态 | 0/12 | 0/60 | 3,912 |
| query 任务相关 | 12/12 | 12/60 | 4,984 |

候选多展示 12 条链内线索，仍有 48 步未在首图出现，平均每题首图多约 89 个估算 token。每轮再次携带地图都会付出额外成本，实际能否少读原文、少走步骤需后续配对验证。

## 明日 loop

**平台路径**　按分支独立工作树与账本的流程选择标准 paired5。核验实际提交、模型、题序和预算，查结果里的 `ases.global_view` 与 `ases.query_navigation`。同一批原生 1M 是外部参照，检验排序本身需要另有相同条件的基线 ASES 200K 成绩。没有可靠基线、版本混用或计量异常时暂停判断。不要在同一个 Portal 的在途任务间切分支。

**合成集配对路径**　以下示例沿用 [公司配置](../10-公司内部运行指南.md) 中的 `internal-auth` 模型档。仅在实际启用对应模型与费用额度后执行。每个 arm 单独目录，示例每组预算 1 美元，续跑复用同一目录。保持同一分支、同一模型、200K 窗口和固定分区，先比 on 与 query。可再用 off 另跑一层地图参照，须单列报告。

```bash
export PYTHONPATH=src
set -e
run=runs/competition/03-navigation/round-01
python -m ases gen-embed --tasks bench/data/s0-900k/dev.jsonl --tokens 2000000 --seed 7 --out "$run/tasks.jsonl" --work "$run/work"
for arm in on query; do
  python -m ases run --tasks "$run/tasks.jsonl" --only-types T2 --groups C --reps 1 --concurrency 1 \
    --kernel pi --model-profile internal-auth --small-window 200000 --budget 1 \
    --tech "index=knowledge,protocol=v2,global_view=$arm,split=static" --exp "$run/$arm"
  python -m ases fidelity --exp "$run/$arm"
done
```

逐题匹配两份 `results.jsonl`，对照 `report.md`、`fidelity.md`。主要看成功率与每题输入 token，同时记录 `expansions`、`unused_expansions`、`retrieval_tokens` 和 `location_cost` 的有效样本数。直接 read 无需展开时 location_cost 可能缺失，不能填零。建议初筛条件为有效配对至少 10、没有由对变错且每题输入 token 中位数下降至少 10%。五题仅供排查。出现回归先检查被挤出的旧地址和误导匹配，预算耗尽、超窗、漏计量或数据不足时停止扩大实验。该阈值只用于后续实验取舍，未变更正式验收标准。
