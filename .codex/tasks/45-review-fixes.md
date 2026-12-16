# Codex task 45 — 修复 41/42 合并后的评审问题

分支 `codex/45`，从 `origin/eval`（已含 41、42 的合并结果）切出。先读 `docs/17-公司平台配对实验.md` 和 `docs/19-关键技术下一步计划.md` §3；再读 `src/ases/eval_dispatch.py`、`eval_holdout.py`、`eval_platform.py`、`eval_tasks.py`、`eval_program.py`、`eval_batch.py`、`eval_observability.py`、`abilities.py`、`core/orchestrator.py`。

## 背景

41（题单分级与保留集闸门）和 42（批量可靠性）已经合并进 `eval`。一次独立的对抗评审在合并前的两个分支上找出了下面这些问题。合并已经修掉了其中一条（批量下发现在走带闸门的持久化队列，`eval_tasks.py` 的 `_advance` 用 `post_authorized` 并先核对 `authorized_suite`）。**其余逐条处理，不要重构无关代码。**

两条压倒一切的性质，任何改动都不能破坏：

1. **保留集绝不能被误下发。** 平台一旦判过分，那套题就永远不能再用于最终结论。
2. **续跑绝不能重复提交同一次作答。** 每次提交都消耗平台算力。

## 必须修（按顺序）

### A. `post_authorized` 是一个无闸门的公开入口
`eval_platform.py:522–528`。它接受任意字典直接 POST。评审复现了两种后果：直接提交 Verified；以及用 `#diag` 但不带 `tasks`，经 `platform_suite()` 映射成整套 Pro V2 下发，**把保留半份一起跑了**，而且不留审计记录。

仓库内现有调用点都已授权，所以这是纵深防御：在 `post_authorized` 里加一条不可绕过的不变量——**题单属于 `DIAG`/`HOLDOUT` 时，`tasks` 必须非空**，否则抛错。再补一条：`authorize()` 已经负责冻结 `tasks`，`post_authorized` 只校验、不补全。方法名和文档串要讲清它只用于"已授权的轮次重发"。

### B. 批量路径的闸门要有测试钉住
合并已经让 `ases eval batch` 走 `EvalTasks.submit` → `authorize()`。补测试，证明：`--recipe paired --suite deepswe`（保留集，无解锁）被拒；未切分的整套 `swe-bench-pro-v2-python` 被拒并提示先切分；`--recipe formal --suite swe-bench-verified` 无解锁被拒、带解锁通过并留记录。**没有测试钉住的闸门等于没有闸门。**

### C. 429 之后可能重复提交
`eval_tasks.py:625–630`。收到 429 时，即使这次声明已经发出（`unsent=False`）也会被重置回 `queued`，重启后产生第二次相同的 POST。改成：已发出的声明遇到 429 不回到 `queued`，而是进入对账（`confirm`）路径。

### D. 四个单关臂违反能力依赖
`abilities.py:7–15,33–37`、`core/orchestrator.py:991–993`。关掉 `map`、`knowledge`、`experts`、`board` 中任何一个，都会留下未满足依赖的下游能力，而单关臂用的特殊校验把依赖检查绕过去了。后果不只是报错：**关掉 `board` 会连带关掉自动递归，关掉 `experts` 会去掉递归的调用路径，而这两个臂仍然对外宣称递归是开启的**。

这是消融实验的正确性问题，不是工程问题：一个臂同时改变两件事，就无法归因。修成：单关臂必须产出依赖合法的能力集合——关掉一项时，**连带关掉所有依赖它的能力，并在臂的描述里如实列出这次实际关掉了哪几项**；报告和门户显示的也必须是实际生效的集合，不能再显示"递归已开启"。`tests/test_eval_agent.py:712–734` 没有真正触发递归拆分，补一个会触发的用例。

### E. 解锁理由会原样留存并回显
`eval_dispatch.py:106–110,145–147,165–167`、`scripts/portal_ui/eval.js:39–42`。`token=...`、`password=...`、裸 bearer 串都能通过校验，内容进入 `dispatched.json`、后续命令行报错和门户确认页。扩大现有的脱敏校验，覆盖常见凭据式样；校验不过就拒绝并说明原因，不要静默改写用户输入。

### F. 内部版本标签外泄
`eval_program.py:211,219,269`、`scripts/portal_ui/eval_job.js:166–168` 及 42 新增的 `:363–374`。命令行上传进度会打印程序包标签，展开单个臂也会显示。`tests/test_eval_program.py:817–819` 只检查每行首词，所以漏掉了。改成不显示完整标签（必要时显示短哈希前 8 位），测试要检查整行。

## 应该修

| # | 位置 | 问题 |
|---|---|---|
| G | `eval_tasks.py:811–820` | 对账时同标签命中多条（如 evaluation 55 和 56）直接取第一条。要跨页检查唯一性，不唯一就停下报错，不要猜 |
| H | `eval_tasks.py:799–819,842,887–890` | 运行清单里只有 `id` 没有 `evaluation_id` 时，把 `id` 当成 evaluation 用；以及 attempts 接口持续 404 的运行永远停在 `active`。两处都要有终止状态 |
| I | `eval_tasks.py:443–460,824–831` | 15 分钟内没匹配到标签就变成 `unconfirmed` 且 `due=NULL`，平台稍后才发布时 `--resume` 不会再找。要允许续跑时重查一次 |
| J | `eval_program.py:18–22` | 判定缺包的正则在整段错误文本里匹配 `missing_cli_package`，`invalid model missing_cli_package` 这种无关 422 也会触发重新打包。改成只认结构化字段或精确错误码 |
| K | `eval_platform.py:373–383`、`eval_tasks.py:635–642,655–662` | 下载程序包时的 503 被转成本地 422，导致该臂剩余作答全部判为 rejected 且无法恢复。瞬时网络错误要可重试 |
| L | `eval_platform.py:547–548`、`eval_tasks.py:859–877` | 只取最近 50 条事件，回退证据可能已被挤出，于是出现 `verified=True` 的假阳性。要分页取全或在取不全时拒绝判定为已核实 |
| M | `eval_tasks.py:238–244,1154–1164`、`cli_eval_batch.py:38–40,73–78` | 中断后 `running` 的分析只有门户启动时会重置，命令行续跑会跳过，分析永远停在进行中 |
| N | `eval_observability.py:102–113` | 只有换行符、但元数据声明大小为 1 的补丁被当成非空。空补丁判定不能只看元数据 |

**L 和 C 的共同原则**：证据取不全时，宁可标为"未核实"，不要标为"已核实"。

## 约束

- Python 3.12，运行时只用标准库；测试封闭，用 `eval_mock.py` 的模拟平台和临时目录，不连网、不调真实模型。
- 不改判分语义，不动 `bench/data/**/heldout*`。
- 不要把平台地址、题目正文、内部版本标签写进仓库、日志或测试夹具。
- **不要运行需要本机回环端口的脚本**（`scripts/e2e/*.mjs`、`eval_agent_contract.py`）；我会自己跑。你只跑 `/home/ubuntu/projects/ases/.venv/bin/python -m pytest`。
- 门户文案用人话，术语沿用 `docs/portal/glossary.json`。
- 不提交。改完在工作树根目录写 `45.last.md`（`.codex` 是只读的），逐条说明每个编号怎么修的、有没有不修的和理由。

## 测试

每一条都要有能复现原问题的回归测试：A 的两种复现、B 的三条闸门路径、C 的"接受后 429"、D 的四个臂各自的实际能力集合与递归真实触发、E 的凭据式样、F 的整行检查、G–N 各自的失败场景。**测试必须断言修好后的具体行为，不能只断言"没抛异常"。**
