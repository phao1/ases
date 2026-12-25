# 31 · 上下文可观测与本地 Trace —— 设计方案

> 状态：设计稿（P0 已落地；本文件后续描述为原始 P0/P1 设计，实现现状见「0. 实现更新」）
> 分支：codearts/dev/xjz（docs 现有 00–30，本文件编号 31）
> 关联：`docs/24`（虚拟地址空间）、`docs/26`（上下文地址空间）、`HandoffRecorder`、`Ledger`、`Blackboard`

---

## 0. 实现更新（v1.1 + v1.2，main）

本节的落地实现与下文的原始设计存在如下差异，**以本节为准**：

1. **产物精简为两件**：不再生成 Chrome Trace Event Format 的 `<run>.json`（Perfetto/chrome://tracing 视图已移除）；仅保留 `<run>.jsonl`（原始事件流）与 `<run>.spans.json`（结构化 span 树）。`TraceEvent.chrome()` 已删除，序列化为通用 `to_dict()`。
2. **事件携带协同信息**：所有事件带 `agent`（`orchestrator` / `expert:<region>` / `expert:consult` / 黑板 `actor` 等）；动作与 LLM 事件带 `trigger`（动作=`llm_step_N`，LLM=`上一步动作名`/`task_start`）。
3. **输入输出内联**：`llm_call`/`expert_llm_call` 记录完整 `input`（system+user messages）与 `output`（completion 文本）；`tool:<action>`/`expert:<action>`（含 `answer`/`done` 终止动作）记录 `input`（动作参数）与 `output`（观测文本）。
4. **evict 去重**：`_compose` 只对「本步新离开工作集」的观测发 `evict`（`LoopState.evicted` 记录已报索引），修复每步重复全量发射（~8.5× 膨胀）；`evict` 数量等于被丢弃观测数。新增 `map_shrink`（地图截断）与 `obs_truncated`（观测减半截断）审计事件，`board_budget` 保留。
5. **专家泳道与耗时**：`expert_compose`/`expert_llm_call`/`coverage`/`board.entry` 挂到对应专家 lane（`tid>1`），不再堆在编排器泳道；`expert_compose`/`expert_llm_call` 记录真实耗时（不再硬编码 `dur_us=0`）。
6. **成本/缓存归因接 ledger**：`finalize()` 用 `run_id` + `prompt_tokens` 把每个 LLM span 与网关 ledger entry 对齐，回填 `model`/`cache_hit`/`cache_miss`/`cost_usd`/`secs`/`rejected`（design §7「每条 ledger entry 对应一个 llm_call span」）。
7. **消除幻影 step**：`build_span_tree` 跳过 `M`/`thread_name` 元数据事件，按 step 聚合不再多出空 section。
8. **评测/compare 主路径接入**：`bench/runners.run_agent` 的 C/C1 分支创建并透传 `TraceRecorder`（`ctx.exp_dir/traces/<run_id>.json`，`ledger=ctx.ledger`），`finally` 中 `finalize()`；`compare` 经由 `run_agent` 同样产出 trace。`ases solve`（`cli_solve`）亦接入 ledger。
9. **sweep 与编址细节**：`sweep()` 新增 `trace` 参数并下传给并行区域专家，补齐其内部盲区；`compose.segments[].items[]` 增加 `action` 字段（观测来源动作），便于与 `load` 事件交叉对齐。
10. **run 元数据**：`spans.json` 的 `run` 增加 `started_at`/`finished_at`/`git_commit`。
11. **模型身份信息**：`TraceRecorder` 新增 `model_info`（由 `models.model_identity(profile)` 构造），在 `run.model` 以及每个 `llm_call`/`expert_llm_call` 事件写入 `model_id`（模型 ID）、`model_name`（显示名 `label`，缺省回退 profile 名）、`model_profile`（profile 名）、`model_api`（`base_url` API 端点）、`context_window`；API key 等密钥不写入（统一脱敏）。`cli_solve` 与 `bench/runners.run_agent` 均已传入。
12. **新增埋点（v1.2）**：
    - `context_message`：`ContextMessage.render` 压缩快照——`claims_before/after`、`cut` 名单、`chars_before/after`、`tokens_before/after`、保留的 `unseen/requests`、`budget`。
    - `budgets`：run 起始发射 `obs_keep/obs_max/scratch_max/map_max/region_cap` 及 `window/index_profile/max_calls/regions/mode`。
    - `index`：索引决策事件（`event`=index_build/index_rebuild/index_cache_hit、`trigger`、`files`/`symbols`、`regions` 明细、knowledge `tree_nodes`/`tree_depth`），由 `build_index` 与 `index_cache.load_or_build` 发射。
    - `lead_triage`：sweep 领队 LLM 调用的 `input`/`output`/`dur` 与 `kept`/`dropped`/`invented`/`error`。
    - `decision_parse`：`_llm_action` 解析失败回退（`reason`/`output_head`）。
13. **专家 LLM 失败可见 + 预算预检（v1.3）**：
    - 三处专家 LLM 调用（`experts.ask_region`、`expert_messages.invoke`、`consult._ask`）改为在 `try/except` 内记录 `expert_llm_call`：**失败也发事件**，带 `error`（`context_overflow`/`budget_exhausted`/异常类型）、`input`、`output=""`、`dur` 与预算字段；经 ledger 归因时优先挂 `rejected`/`status>=400` 条目（`finalize` 的 enrich 现已回填 `status`）。
    - **调用前预算预检**：`trace.prompt_budget(prompt_tokens, window, max_tokens)` 校验 `prompt + max_tokens + ASES_REASONING_RESERVE <= window`；超限则**不发网关**、直接返回失败并记 `expert_llm_call`（`error="preflight_overflow"`，含 `prompt_tokens/window/max_tokens/reasoning_reserve/prompt_limit`），避免长时间/大 token 撞上下文墙。
    - 根因说明：网关 `max_tokens` 仅约束可见输出，**reasoning/thinking token 游离在预算之外**，可能把调用推到上下文墙（曾现 30 分钟/110K token、400 rejected）。`ASES_REASONING_RESERVE` 提供运维预留余量；彻底修复仍需网关/模型侧对 reasoning token 计量与限流。
14. **决策层与导航指标（v1.4）**：
    - `decision`：每步 LLM 决策事件——`step`、`action`、`args`（截断）、`scratchpad`（推理笔记）、`trigger`；与 `tool:*`（后果）、`llm_call.output`（原文）互补，直接给出"选了哪个动作、依据是什么"。
    - `techniques`：run 结束发射最终解析后的 techniques（`_toggle` 结果）+ `regions`/`multi_agent`/`qa`/`sweep_min_regions`/`index_profile`，把原先只存在于 `result.meta` 的开关决策写入 trace。
    - `navigation`：run 结束时聚合导航效率——`steps`、`action_counts`（含 `expand`/`ask_region`/`sweep`）、`read_tokens`（read/read_symbol/grep/callers/impact/expand 读入 token），落地 docs/28 E2 的"展开次数/读入 token"采集（A/B 对照实验仍待补）。
15. 仍属计划内、未在本次实现：`ases trace view`（P2 单文件 HTML）。

---

## 1. 背景与目标

现状（据代码核对）的可观测是"事后审计 + 请求级计量"：`HandoffRecorder` 记录地址级的 `load / claim / query / answer` 事件（`src/ases/core/handoff.py:15,93`），`Ledger` 记录每次网关调用的 token/cache/成本（`src/ases/ledger.py:56,92`），`Blackboard` 有版本化条目与依赖失效（`src/ases/core/blackboard.py:33,124`），`LoopState.trace` 只记动作级 `{step, action, args}`（`src/ases/core/orchestrator.py:346,477`）。

**缺口**（docs/26 §6、docs/27 §5 已列为待办）：

| 能力 | 现状 |
|---|---|
| 上下文窗口（工作集）编址 | 无，`observations` 仍是 `list[str]` |
| 段级 token 账 / 成本归因 | 无，仅请求级 |
| 换出（eviction）审计 | **无**，`observations[-obs_keep:]` 静默丢弃（`orchestrator.py:353`） |
| 动态切换（多专家/上下文跳转）事件 | 无 |
| 组装过程（段构成/裁剪/耗时） | 仅"载入了哪些地址"，无组装快照 |
| 导航效率指标（expand 次数/读入 token） | 无 |

**目标**：在**不改变现有行为**的前提下，新增一条旁路 `TraceRecorder`，产出**本地 JSON trace（双产物）**：

1. `trace.json` —— **Chrome Trace Event Format**，面向**时序可视化**（Perfetto / chrome://tracing / speedscope 开箱即用）；
2. `spans.json` —— **结构化 span 树**，面向**分析**（按 run→step→segment 组织，脚本/自研看板直接消费）。

二者由同一事件流在 `finalize()` 时分别落盘，覆盖"组装 / 换入 / 换出 / 动态切换 / LLM 调用 / 黑板变更"，把每条事件记成**带时间与结构化 args 的 span**。

**非目标**（本期不做）：分布式追踪（无跨进程/跨机器 span 传播）、把 trace 上传远端、精确到段的 token 分摊（见 §6、P2）。

---

## 2. 设计原则与约束

沿用项目既有约定（`AGENTS.md`）：

1. **Python 3.12 标准库 only**，运行时零第三方依赖。
2. **旁路、零行为影响**：trace 写失败自动禁用，绝不抛给主流程（复用 `HandoffRecorder._disable` 模式，`handoff.py:104`）。
3. **线程安全**：多专家并发写，内部 `threading.Lock` 串行追加。
4. **脱敏**：所有地址/文本经 `redact_credentials`（`handoff.py:24`）后再入 trace。
5. **hermetic**：不使用网络、不依赖真实 LLM；测试用 `FakeClient` + 临时目录。
6. **确定性**：事件序列与 args 只由运行输入决定；`ts/dur` 为实测时间戳，属可豁免项（在文档与代码注释中显式声明；不影响"种子生成物字节一致"要求）。
7. **schema 版本化**：两份产物均带 `schema: "ases.trace/v1"`，字段只增不改，便于后续演进与向后兼容。

---

## 3. 总体架构

```
                     ┌───────────────────────── run(solve) ─────────────────────────┐
  现状主审计源          │                                                               │
  HandoffRecorder ────┼──► 汇入(load/claim 地址) ──┐                                  │
  Ledger ─────────────┼──► 汇入(llm 调用计量)   ──┤                                  │
  Blackboard ─────────┼──► 汇入(board 变更)     ──┤                                  │
                     │                              ▼                                  │
                     │                      ┌───────────────┐                          │
  新埋点(直接调用)     │  orchestrator._compose ─► compose/evict/context_switch span     │
                     │  _common_tool/consult  ─► expert:<role> span                     │
                     │  _observe              ─► tool:<action> span                     │
                     │                      └──────┬────────┘                          │
                     │                             ▼                                   │
                     │                    ┌──────────────────┐                         │
                     │                    │  TraceRecorder   │  旁路/容错/线程安全       │
                     │                    └────────┬─────────┘                         │
                     └─────────────────────────────┼───────────────────────────────────┘
                                                   ▼
                              state_dir/traces/<run_id>.jsonl  (流式, 崩溃可恢复)
                              state_dir/traces/<run_id>.json   (finalize: Chrome Trace 视图)
                              state_dir/traces/<run_id>.spans.json (finalize: span 树视图)
```

**关键取舍**：`TraceRecorder` **不替代** handoff/ledger，而是作为"时序可视化 + 结构化分析"的双视图，把三者汇入同一事件流。这样既避免重复存储，又让"地址级审计（handoff）"与"调用计量（ledger）"出现在同一时间轴上，便于交叉分析。

---

## 4. 数据模型

### 4.1 双产物文件结构

同一事件流在 `finalize()` 时写成两个文件：

**(a) `traces/<run_id>.json` —— Chrome Trace Event Format（可视化视图）**

```json
{
  "schema": "ases.trace/v1",
  "run": {
    "run_id": "C-solve-<hex>-r0",
    "window": 100000,
    "protocol": "v2",
    "started_at": 1735000000.0,
    "finished_at": 1735000123.4,
    "git_commit": "<sha>",
    "outcome": "ok"
  },
  "displayTimeUnit": "ms",
  "traceEvents": [ /* Chrome Trace Event Format 兼容数组 */ ]
}
```

`traceEvents` 直接兼容 Chrome Trace Event Format（Object 形式），可被 Perfetto / chrome://tracing / speedscope 打开。

**(b) `traces/<run_id>.spans.json` —— 结构化 span 树（分析视图）**

```json
{
  "schema": "ases.trace/v1",
  "run": { "run_id": "...", "window": 100000, "protocol": "v2", "outcome": "ok" },
  "steps": [
    {
      "step": 1,
      "dur_us": 1832000,
      "prompt": {
        "window": 100000, "budget": 97800, "total_tokens": 21540,
        "segments": [
          {"kind": "map", "tokens": 2870, "kept": true},
          {"kind": "task", "tokens": 640, "kept": true},
          {"kind": "observations", "tokens": 15120, "kept": true, "items": [
            {"index": 0, "action": "read", "tokens": 1200, "kept": true},
            {"index": 1, "action": "grep", "tokens": 900, "kept": false, "drop_reason": "fifo_obs_keep"}
          ]},
          {"kind": "board", "tokens": 1810, "kept": true},
          {"kind": "scratchpad", "tokens": 1100, "kept": true}
        ]
      },
      "evicts": [ {"index": 1, "tokens": 900, "reason": "fifo_obs_keep"} ],
      "loads":  [ {"addresses": ["src/a.py:10-40"], "src": "tool:read"} ],
      "llm":    {"model": "gpt-x", "prompt_tokens": 21540, "completion_tokens": 320,
                 "cache_hit": 18000, "cache_miss": 3540, "cost_usd": 0.021, "dur_us": 1520000},
      "tools":  [ {"action": "read", "addresses_count": 3, "obs_tokens": 1200} ],
      "experts":[ {"role": "consult", "rounds": 2, "delivered_addresses": 7, "dur_us": 820000} ],
      "children":[]                     // 预留：嵌套 span（未来 ctx 段地址化后挂载）
    }
  ]
}
```

运行期间写 `traces/<run_id>.jsonl`（每行一个原始事件，崩溃可恢复）；`finalize()` 由该 jsonl **同时生成** `.json`（Chrome 视图）与 `.spans.json`（树视图），保证两者严格同源。

### 4.2 Span / Event 模型

原始事件采用 Chrome Trace 的事件范式，最小封装（这是 jsonl 与 trace.json 的原子单位；spans.json 由它二次聚合）：

| 字段 | 说明 |
|---|---|
| `name` | 事件名，如 `step`、`compose`、`llm_call`、`expert:consult`、`evict` |
| `cat` | 分类：`context` / `llm` / `tool` / `expert` / `board` / `run` |
| `ph` | `X`=完成事件（带 `dur`）；`i`=瞬时点事件；`M`=元数据（线程名/进程名） |
| `ts` | 相对 run 起点的微秒 |
| `dur` | 持续微秒（仅 `X`） |
| `pid` | 固定 `1`（单 run 单进程） |
| `tid` | 泳道：`orchestrator=1`；每个专家按其 `call_run_id` 映射到 `2,3,…`（并写 `M/thread_name` 元数据） |
| `args` | 结构化载荷（见各埋点） |

建议的 dataclass 草案（`src/ases/core/trace.py`）：

```python
@dataclass
class TraceEvent:
    name: str
    cat: str
    ph: Literal["X", "i", "M"]
    ts: int                      # 相对 run 起点 µs
    tid: int = 1
    dur: int | None = None       # ph=="X"
    args: dict = field(default_factory=dict)

class TraceRecorder:
    def __init__(self, path: Path, run_id: str, *, window: int, protocol: str,
                 redact: Callable[[str], str] | None = None) -> None: ...
    def span(self, name: str, cat: str, *, tid: int = 1, args: dict | None = None) -> "SpanGuard": ...
    # SpanGuard.__enter__ 记 ts；__exit__ 记 dur 并 append(X)
    def instant(self, name: str, cat: str, *, tid: int = 1, args: dict | None = None) -> None: ...
    def thread_name(self, tid: int, name: str) -> None: ...   # M 事件
    def finalize(self) -> None: ...   # jsonl → .json(Chrome) + .spans.json(树)；幂等；失败禁用
    def disable(self) -> None: ...
```

> `spans.json` 的树聚合逻辑放在 `finalize()` 里（纯函数 `build_span_tree(events)`），可用单测直接喂事件数组断言，无需跑真实 solve。

### 4.3 段快照 `Segment`

`compose` span 的核心载荷，用于"段构成 + token 账"（同时出现在 trace.json 的 `compose.args` 与 spans.json 的 `step.prompt`）：

```json
{
  "kind": "observations",           // map|task|observations|board|scratchpad|step_prompt
  "tokens": 4231,
  "kept": true,
  "items": [                         // 仅 observations/board 展开逐条
    {"index": 3, "action": "read", "tokens": 1200, "kept": true, "truncated": false},
    {"index": 2, "action": "grep", "tokens": 900,  "kept": false, "drop_reason": "fifo_obs_keep"}
  ]
}
```

`drop_reason` 枚举预留：`fifo_obs_keep`（现 FIFO）、`token_budget`（预算裁剪）、`map_shrink`（地图截断）、`pin_keep`/`lru`（未来 §P3）。

---

## 5. 埋点清单

> 原则：新增调用点一律"旁路 try/except → 失败即 `disable()`"，不改返回值、不改控制流。

| # | 能力 | 埋点位置 | 事件 | ph | args 关键字段 |
|---|---|---|---|---|---|
| 1 | run 边界 | `cli_solve._solve`（`cli_solve.py:122`）创建/透传 `TraceRecorder`；`solve` 收尾 `finalize()` | `run` | X | window/protocol/outcome |
| 2 | 步边界 | `orchestrator` 主循环每轮（`_take_turn` 前后，`orchestrator.py:437`） | `step` | X | step、remaining_tokens |
| 3 | **组装** | `orchestrator._compose`（`orchestrator.py:349`） | `compose` | X | segments[]（每段 kind/tokens/kept）、total_tokens、budget、window |
| 4 | **换入** | `protocol_run.delivered`（`protocol_run.py:218`，已 `record("load")`，`:238`） | `load` | i | addresses[]、src(工具) |
| 5 | **换出** | `_compose` 计算 `st.observations[-b.obs_keep:]` 丢弃集时（`orchestrator.py:353`） | `evict` | i | index、tokens、reason、address? |
| 6 | **动态切换/专家** | `_common_tool`（`ask_region/sweep/consult`）、`consult`、`sweep`、`recursive_expert` 外层包 span | `expert:<role>` | X | role、question/scope、tokens、delivered_addresses、rounds |
| 7 | 上下文跳转标记 | 进入/离开专家时 | `context_switch` | i | from(`orchestrator`)、to(`expert:<call_run_id>`)、reason |
| 8 | **LLM 调用** | `gateway/proxy._meter` 已产 ledger entry（`proxy.py:549`）；在 orchestrator 侧按 step 关联 | `llm_call` | X | model、prompt_tokens、completion_tokens、cache_hit、cache_miss、cost_usd、rejected、secs |
| 9 | 工具动作 | `_observe`（`orchestrator.py:460`），与现有 `st.trace` 同点 | `tool:<action>` | X | action、args、obs_tokens、addresses_count |
| 10 | 黑板变更 | `Blackboard._record`（`blackboard.py:124`） | `board.<op>` | i | id、status、version、addresses[]、reason |
| 11 | 窗口水位 | `compose` 结束时 | `window` | i | used、budget、window、pct（做甘特/折线） |

**换出（#5）是本期最关键的新增**：做法是在 `_compose` 内先算出 `kept_set = set(st.observations[-b.obs_keep:])` 的索引范围之外、以及被 `truncate_to` 截断的部分，对每条被丢弃/被截断的观测写一条 `evict`，`reason` 区分 `fifo_obs_keep` / `token_budget` / `map_shrink`。这样"有 load 无 evict"的盲区被补齐，trace 中出现"进入/离开工作集"的完整生命线。

**动态切换（#6/#7）**：多专家已有 `call_run_id`（`handoff.HandoffEvent.call_run_id`）可区分；trace 把每个专家映射到独立 `tid` 泳道，并写 `M/thread_name`，于是在 Perfetto 里"编排器 + 各专家"是并行泳道，`context_switch` 是跨泳道的瞬时连线标记。

---

## 6. 段级 token 账与成本归因

- **静态账（P0）**：每个 `compose` 事件在 `args.segments[]`（→ 同时进 `spans.json` 的 `step.prompt.segments`）记录每段 `tokens`（用 `tokens.estimate`，`tokens.py:22`），与 `budget/window` 一同落账，可直接回答"这次 prompt 由哪些段构成、各占多少、被裁了什么"。
- **请求对齐（P0）**：同一 `step` 下 `compose` 之后的 `llm_call.prompt_tokens` 即该 prompt 的真实请求 token；二者差值反映估算误差。
- **成本分摊（P2）**：结合 `llm_call.cache_hit/cache_miss` 与段 token，按"段 token 占比"或"前缀命中对齐"把成本下钻到段。P0 仅标注为按占比的近似分摊，精确分摊留待 P2（需要 provider 前缀指纹）。

---

## 7. 与现有机制整合（不重复造轮子）

| 现有 | 保留角色 | TraceRecorder 如何利用 |
|---|---|---|
| `HandoffRecorder`（`handoff.py`） | 地址级审计总线（load/claim/query/answer） | 把 `load` 事件汇入时间线（#4）；`claim/answer` 可作为 step 结束的 args 摘要 |
| `Ledger`（`ledger.py`） | 请求计量账本 | 每条 entry 对应一个 `llm_call` span（#8），耗时为 `secs` |
| `Blackboard`（`blackboard.py`） | 共享状态版本化 | `_record` 处写 `board.*` 瞬时事件（#10） |
| `LoopState.trace`（`orchestrator.py:346`） | 结果报告用动作序列 | 与 trace 的 `tool:*` 同点生成，二者字段可互校 |

实现方式：在 `_solve` 创建 `TraceRecorder` 后，作为参数与 `recorder` 并列透传给 `orchestrator.solve(..., trace=trace)`；`protocol_run` 通过 `state_dir` 拿到同一 run 的 trace（或显式传入）。**所有写点 try/except 包裹**，禁用后为空操作。

---

## 8. 存储、生命周期与归档

- 目录：`state_dir/traces/<run_id>.jsonl`（流式）+ `<run_id>.json`（Chrome 视图）+ `<run_id>.spans.json`（树视图）。
- 生命周期：`_solve` 建 recorder → 运行中 append jsonl → `solve` 返回后 `finalize()`（try/finally 保证），由 jsonl **一次性**生成两份视图（同源、不可分叉）→ 失败 `disable()` 只留 jsonl 或什么都不留。
- **归档白名单**：在 `result_archive/paths.py:13` 的 `RESULT_FILES` 增加 `"trace.json"`、`"trace.jsonl"`、`"trace.spans.json"`（并同步 `result_archive/__init__.py:33` 的映射），使 `export_results` 能带走两份 trace 供离线可视化与分析。
- 脱敏：写前统一 `redact(text)`；地址文本与 claim 文本均经脱敏。

---

## 9. 可视化与消费

1. **时序可视化（trace.json）**：拖入 [Perfetto UI] / `chrome://tracing` / `speedscope`：
   - 顶部为 run 总时间轴；每 `step` 是一段；其下含 `compose / llm_call / tool:* / expert:*` 子段；
   - 多专家为并行泳道；`load / evict / context_switch / window` 为瞬时标记，点开 args 看地址与被丢弃项。
2. **结构化分析（spans.json）**：`json.load` 后按 `step / segment.kind / evict.reason / expert.role` 直接聚合，算"每 step 段 token 分布、被换出条目数、专家往返耗时、cache 命中率随时间"等指标；树形结构天然适合表格化与前端看板。
3. **自带轻量视图（P2，可选）**：`ases trace view <trace.spans.json> -o trace.html` —— 标准库内联生成单文件 HTML（堆叠段构成图 + 时间线 + evict 明细），零外部依赖，符合项目"零依赖产物"风格；`trace.json` 则留给 Perfetto 做通用时间线。

---

## 10. 确定性、脱敏与容错

- 确定性：`ts/dur` 实测，其余字段（事件序列、args）由输入唯一决定；`spans.json` 的树按 `(step, 起始 ts)` 稳定排序，测试断言时忽略 `ts/dur`。
- 脱敏：复用 `redact_credentials`；不写 `.env`/API key。
- 容错：`TraceRecorder` 首次写失败即 `disable()` 并 `logging.warning`，后续调用为空操作；主流程无感知。

---

## 11. 分期计划

| 阶段 | 内容 | 是否改行为 |
|---|---|---|
| **P0** | `TraceRecorder` 骨架 + `run/step/compose/tool/llm_call` 事件 + **段 token 账** + **evict** + `load` 汇入 + `finalize()` 生成 `trace.json`（Chrome）+ `trace.spans.json`（树）+ 归档白名单 + `tests/test_trace.py` | 否（纯旁路） |
| **P1** | 见 §15：多 agent / 多窗口 / 上下文$编址可观测增强（专家内部埋点、区域级 lane、global_index、board 裁剪、coverage、premises） | 否 |
| P2 | 成本按段分摊（cache 前缀对齐）、`ases trace view` HTML（消费 spans.json）、导航效率指标（expand 次数/读入 token，服务 docs/28 E2） | 否 |
| P3 | 段地址化（`ctx:`，对接 docs/26），trace 的 segment 携带 `ContextAddress`，实现 pin/LRU 换出并在 `evict.reason` 体现 | 否（编址本身另立任务） |

---

## 12. 验收标准与测试

- `tests/test_trace.py`（hermetic，`FakeClient` + tmp）：
  1. 跑一个多步 solve，断言 `trace.json` 含 `run/step/compose/llm_call` 事件；断言 `spans.json` 的 `steps[]` 与 `traceEvents` **同源一致**（step 数、每 step 的 segment token 之和一致）。
  2. **`evict` 事件数量 == 被 `obs_keep` 丢弃的观测条数**（构造观测数 > obs_keep 的用例）；`spans.json.steps[].evicts` 条数相同。
  3. 每个 `compose.args.segments` 的 `tokens` 之和与 `total_tokens` 一致（容差内）；`total_tokens ≈ prompt 估算`。
  4. `finalize()` 幂等（重复调用不重复写两份文件、不报错），jsonl→两份视图合并正确。
  5. 写盘失败（只读目录）时 recorder `disable()`，solve 正常返回。
  6. 脱敏：构造含 `sk-xxx` 的文本，两份 trace 内均不出现明文。
  7. `build_span_tree(events)` 纯函数单测：喂入固定事件数组，断言树结构与排序稳定（不依赖 ts）。
  8. 不引入网络/真实 LLM。
- 手动验收：把 `trace.json` 拖入 Perfetto，能看到 step→compose→llm_call 层级与 evict 标记；`trace.spans.json` 可被脚本按 step 聚合出段 token 报表。

---

## 13. 示例片段（节选）

**trace.json 的 traceEvents 片段：**

```json
{"name":"step","cat":"context","ph":"X","ts":0,"dur":1832000,"pid":1,"tid":1,"args":{"step":1,"remaining_tokens":96000}}
{"name":"compose","cat":"context","ph":"X","ts":1200,"dur":800,"pid":1,"tid":1,"args":{
  "window":100000,"budget":97800,"total_tokens":21540,
  "segments":[
    {"kind":"map","tokens":2870,"kept":true},
    {"kind":"task","tokens":640,"kept":true},
    {"kind":"observations","tokens":15120,"kept":true,"items":[
      {"index":0,"action":"read","tokens":1200,"kept":true},
      {"index":1,"action":"grep","tokens":900,"kept":false,"drop_reason":"fifo_obs_keep"}]},
    {"kind":"board","tokens":1810,"kept":true},
    {"kind":"scratchpad","tokens":1100,"kept":true}
  ]}}
{"name":"evict","cat":"context","ph":"i","ts":1900,"pid":1,"tid":1,"args":{"index":1,"tokens":900,"reason":"fifo_obs_keep"}}
{"name":"llm_call","cat":"llm","ph":"X","ts":2500,"dur":1520000,"pid":1,"tid":1,"args":{
  "model":"gpt-x","prompt_tokens":21540,"completion_tokens":320,"cache_hit":18000,"cache_miss":3540,"cost_usd":0.021,"rejected":false}}
{"name":"expert:consult","cat":"expert","ph":"X","ts":300000,"dur":820000,"pid":1,"tid":2,"args":{"role":"consult","rounds":2,"delivered_addresses":7}}
{"name":"context_switch","cat":"context","ph":"i","ts":300000,"pid":1,"tid":2,"args":{"from":"orchestrator","to":"expert:consult","reason":"ask_region"}}
```

**spans.json 对应的 step 片段：**

```json
{"step":1,"dur_us":1832000,
 "prompt":{"window":100000,"budget":97800,"total_tokens":21540,
   "segments":[{"kind":"map","tokens":2870,"kept":true},{"kind":"task","tokens":640,"kept":true},
     {"kind":"observations","tokens":15120,"kept":true,"items":[
       {"index":0,"action":"read","tokens":1200,"kept":true},
       {"index":1,"action":"grep","tokens":900,"kept":false,"drop_reason":"fifo_obs_keep"}]},
     {"kind":"board","tokens":1810,"kept":true},{"kind":"scratchpad","tokens":1100,"kept":true}]},
 "evicts":[{"index":1,"tokens":900,"reason":"fifo_obs_keep"}],
 "llm":{"model":"gpt-x","prompt_tokens":21540,"completion_tokens":320,"cache_hit":18000,"cache_miss":3540,"cost_usd":0.021,"dur_us":1520000},
 "experts":[{"role":"consult","rounds":2,"delivered_addresses":7,"dur_us":820000}]}
```

---

## 15. P1 增强：多 Agent / 多窗口 / 上下文编址可观测

P0 已覆盖 orchestrator 主循环的组装/换出/换入/LLM调用/工具/黑板/窗口水位。P1 聚焦三个盲区：**专家内部上下文**、**并行专家区分**、**上下文编址与组装细节**。

### 15.1 多窗口与多 Agent 的上下文模型

ASES 不存在多个并行 solve 实例各自独立 window 的场景——`window` 是全局参数，驱动预算计算。但同一 window 下存在多个**独立 LLM 上下文**：

| 场景 | 独立上下文 | 当前 trace 覆盖 |
|---|---|---|
| orchestrator 主循环 | 单一 LLM 上下文 | ✅ `compose` + `window` + `llm_call` |
| `sweep` 并行区域专家 | N 个专家各自独立 LLM 调用，不同区域源码 | ❌ 只有 orchestrator 层 `expert:sweep` span |
| `consult` 多轮协商 | 每轮独立 LLM 调用，前轮 claims 作下轮 premises | ❌ premises 传递和裁剪不可见 |
| `delegate` Pi worker | 独立进程，独立 window（`scaled(window)`） | ❌ Pi 内部黑盒 |
| `ask_region` 单区域专家 | 独立 LLM 调用，区域源码 + 问题 | ❌ 专家内部 prompt 组装和 LLM token 不可见 |

### 15.2 增强埋点清单

| # | 能力 | 埋点位置 | 事件 | ph | args 关键字段 |
|---|---|---|---|---|---|
| 12 | **专家内部组装** | `expert_messages.ask()`（v2）/ `experts.ask_region()`（v1） | `expert_compose` | X | region、loaded_addresses[]、unseen[]、total_tokens、segments |
| 13 | **专家内部 LLM 调用** | 同上 | `expert_llm_call` | X | region、prompt_tokens、completion_tokens、round（1st/2nd） |
| 14 | **区域级 lane 分配** | orchestrator `_solve_qa` / `_solve_edit` | `context_switch` + `expert:<action>` | i+X | lane 名含 region_id（如 `expert:ask_region:r0`） |
| 15 | **compose 全局编址** | `orchestrator._compose_segments` | `compose` args 增强 | X | segments[].items[].global_index、offset |
| 16 | **黑板裁剪** | `orchestrator._compose` board_budget 缩减处 | `evict` | i | reason=`board_budget`、budget |
| 17 | **专家 coverage** | `protocol_run.receive()` | `coverage` | i | region、seen[]、unseen[] |
| 18 | **consult premises** | `consult.ask_round()` | `premises` | i | round、claims_count、tokens、truncated |

### 15.3 上下文编址与组装细节

**全局 observation 编址**：当前 `compose` 的 `segments[].items[].index` 是局部索引（在 `obs` 列表中的位置），无法对应回 `st.observations` 全局序列。P1 在 `compose` args 中增加 `offset` 字段（= 被淘汰的旧 observation 数量），并在 items 中增加 `global_index`（= `offset + local_index`），使 trace 能追踪每条 observation 的全局生命周期（从 `load` → 多步 `compose` → `evict`）。

**黑板裁剪审计**：`_compose` 在 token 预算紧张时会缩减 board budget（`board_budget //= 2`），当前无 trace。P1 在此处加 `evict(reason="board_budget")` instant，记录裁剪后的 budget 值，使"黑板可见条目随预算变化"可追踪。

**专家 coverage 盲区**：专家返回的 `ContextMessage` 包含 `Coverage(seen, unseen)`，表示专家看到了哪些源码、没看到哪些。P1 在 `protocol_run.receive()` 中加 `coverage` instant，记录每个专家的 seen/unseen 地址列表，使"专家源码覆盖盲区"在 trace 时间轴上可见。

**consult premises 传递**：每轮 consult 将前轮 claims 渲染为 `ContextMessage.render(room // 2)` 文本，嵌入下轮 prompt。P1 在 `ask_round()` 中加 `premises` instant，记录传递的 claims 数、渲染后 token 数、是否被裁剪，使多轮协商的信息流可追踪。

### 15.4 区域级 lane 分配

当前 `trace.lane(action.action)` 按动作类型分配泳道，所有 `ask_region` 共享 tid=2。但 `sweep` 内部并行查询了多个区域专家（r0, r1, r2...），在 trace 中无法区分。

P1 改为按区域 ID 分配 lane：
- `ask_region` → `trace.lane(f"expert:ask_region:{region_id}")`
- `sweep` → `trace.lane("expert:sweep")`（sweep 本身是编排器动作，内部并行专家各自有独立 lane）
- `consult` → `trace.lane("expert:consult")`
- `delegate` → `trace.lane(f"expert:delegate:{file}")`

这样在 Perfetto 中，每个区域专家是独立泳道，`context_switch` 标记跨泳道跳转，并行专家的时序关系一目了然。

### 15.5 专家内部埋点设计

专家内部（`expert_messages.ask()` / `experts.ask_region()` v1 路径）需要记录两个关键事件：

**(a) `expert_compose`** — 专家 prompt 组装快照：
```json
{"name":"expert_compose","cat":"expert","ph":"X","ts":...,"dur":...,"pid":1,"tid":<lane>,
 "args":{"region":"r0","loaded_addresses":["shop/audit.py:1-14"],"unseen":["shop/big.py"],
         "total_tokens":3200,"segments":[{"kind":"source","tokens":2800},{"kind":"question","tokens":400}]}}
```

**(b) `expert_llm_call`** — 专家 LLM 调用计量：
```json
{"name":"expert_llm_call","cat":"llm","ph":"X","ts":...,"dur":...,"pid":1,"tid":<lane>,
 "args":{"region":"r0","prompt_tokens":3200,"completion_tokens":180,"round":1}}
```

`round` 字段区分第一轮（初始源码 + 问题）和第二轮（追加请求源码后重新提问）。

### 15.6 build_span_tree 增强

`build_span_tree` 需要识别新增事件类型：

| 事件 | 归入 step 字段 | 说明 |
|---|---|---|
| `expert_compose` | `experts[].compose` | 专家 prompt 组装快照 |
| `expert_llm_call` | `experts[].llm` | 专家 LLM 调用计量 |
| `coverage` | `experts[].coverage` | 专家源码覆盖盲区 |
| `premises` | `experts[].premises` | consult premises 传递 |
| `evict(reason="board_budget")` | `evicts[]` | 黑板裁剪 |

### 15.7 P1 示例片段

**多区域 sweep 的 trace（3 个并行区域专家）：**

```json
{"name":"context_switch","cat":"context","ph":"i","ts":300000,"pid":1,"tid":2,
 "args":{"from":"orchestrator","to":"expert:ask_region:r0","reason":"sweep"}}
{"name":"expert_compose","cat":"expert","ph":"X","ts":301000,"dur":800,"pid":1,"tid":2,
 "args":{"region":"r0","loaded_addresses":["shop/audit.py:1-14"],"unseen":[],"total_tokens":3200}}
{"name":"expert_llm_call","cat":"llm","ph":"X","ts":302000,"dur":1200000,"pid":1,"tid":2,
 "args":{"region":"r0","prompt_tokens":3200,"completion_tokens":180,"round":1}}
{"name":"context_switch","cat":"context","ph":"i","ts":300000,"pid":1,"tid":3,
 "args":{"from":"orchestrator","to":"expert:ask_region:r1","reason":"sweep"}}
{"name":"expert_compose","cat":"expert","ph":"X","ts":301200,"dur":600,"pid":1,"tid":3,
 "args":{"region":"r1","loaded_addresses":["shop/other1.py:1-5"],"unseen":[],"total_tokens":800}}
{"name":"expert_llm_call","cat":"llm","ph":"X","ts":302200,"dur":900000,"pid":1,"tid":3,
 "args":{"region":"r1","prompt_tokens":800,"completion_tokens":120,"round":1}}
```

**compose 全局编址（offset=8，保留最后 2 条 observation）：**

```json
{"name":"compose","cat":"context","ph":"X","ts":...,"args":{
  "offset":8,
  "segments":[{"kind":"observations","items":[
    {"index":8,"global_index":8,"tokens":1200,"kept":true},
    {"index":9,"global_index":9,"tokens":900,"kept":true}]}]}}
{"name":"evict","cat":"context","ph":"i","ts":...,"args":{"index":7,"global_index":7,"reason":"fifo_obs_keep","tokens":300}}
```

**黑板裁剪 evict：**

```json
{"name":"evict","cat":"context","ph":"i","ts":...,"args":{"reason":"board_budget","budget":500}}
```

---

## 14. 变更影响面（预估，仅作落地参考）

| 文件 | 变更 |
|---|---|
| `src/ases/core/trace.py` | **新增** `TraceRecorder` + `TraceEvent` + `build_span_tree` |
| `src/ases/core/orchestrator.py` | `_compose` 加 compose/evict/segment 埋点 + global_index/offset + board_budget evict；`_observe` 加 `tool:*`；主循环加 `step`；`solve` 签名加 `trace`；透传；区域级 lane 分配 |
| `src/ases/core/protocol_run.py` | `delivered` 处把 `load` 汇入 trace；`receive` 加 `coverage` instant |
| `src/ases/core/blackboard.py` | `_record` 加 `board.*` 瞬时事件 |
| `src/ases/core/expert_messages.py` | `ask()` 加 `trace` 参数，记录 `expert_compose` / `expert_llm_call` |
| `src/ases/core/experts.py` | `ask_region()` v1 路径加 `trace` 参数，记录 `expert_compose` / `expert_llm_call` |
| `src/ases/core/consult.py` | `ask_round()` 加 `trace` 参数，记录 `premises` instant |
| `src/ases/core/trace.py` | `build_span_tree` 识别 `expert_compose`/`expert_llm_call`/`coverage`/`premises` 事件 |
| `src/ases/cli_solve.py` | `_solve` 建 `TraceRecorder(state_dir/"traces"/…)`、透传、`finalize()` |
| `src/ases/result_archive/paths.py` + `__init__.py` | 白名单加 `trace.json` / `trace.jsonl` / `trace.spans.json` |
| `tests/test_trace.py` | **新增** + P1 增强 |
