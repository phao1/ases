# 31 · 上下文可观测与本地 Trace —— 设计方案

> 状态：设计稿（P0 未落地，待评审）
> 分支：codearts/dev/xjz（docs 现有 00–30，本文件编号 31）
> 关联：`docs/24`（虚拟地址空间）、`docs/26`（上下文地址空间）、`HandoffRecorder`、`Ledger`、`Blackboard`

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
| P1 | `expert:*` 多专家 span + `context_switch` + 多专家 `tid` 泳道 + `board.*` 事件 | 否 |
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

## 14. 变更影响面（预估，仅作落地参考）

| 文件 | 变更 |
|---|---|
| `src/ases/core/trace.py` | **新增** `TraceRecorder` + `TraceEvent` + `build_span_tree` |
| `src/ases/core/orchestrator.py` | `_compose` 加 compose/evict/segment 埋点；`_observe` 加 `tool:*`；主循环加 `step`；`solve` 签名加 `trace`；透传 |
| `src/ases/core/protocol_run.py` | `delivered` 处把 `load` 汇入 trace（沿用现有 `record("load")` 点） |
| `src/ases/core/blackboard.py` | `_record` 加 `board.*` 瞬时事件 |
| `src/ases/cli_solve.py` | `_solve` 建 `TraceRecorder(state_dir/"traces"/…)`、透传、`finalize()` |
| `src/ases/result_archive/paths.py` + `__init__.py` | 白名单加 `trace.json` / `trace.jsonl` / `trace.spans.json` |
| `tests/test_trace.py` | **新增** |
