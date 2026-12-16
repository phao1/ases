# Codex task 41 — 诊断集与保留集：把 pro-21 变成主诊断集，给保留集上闸门

分支 `codex/41`，从 `origin/eval` 切出。先读 `docs/19-关键技术下一步计划.md` §3（公开题单怎么用）——它是这个任务的需求来源；再读 `src/ases/eval_experiments.py`、`src/ases/eval_catalog.py`、`src/ases/eval_tasks.py`、`src/ases/eval_mock.py`、`src/ases/portal.py`、`docs/17-公司平台配对实验.md`。

## 为什么

平台上有 9 套题单。我们要在其中一套上反复跑、反复改，其余几套必须保持干净——**平台判分一旦看过，那套题就不能再当保留集**。现在 `eval_experiments.py` 里 `PILOT_SUITE = "perf-acceptance"`、`ACCEPTANCE = ("swe-bench-verified", "multi-swe-bench-java")`，既没有把 `swe-bench-pro-21` 作为主诊断集，也没有任何机制阻止误把保留集当开发集反复跑。

## 1. 题单分级

新增 `src/ases/eval_holdout.py`，给每个已知 slug 一个用途分级，未知 slug 默认按最严的一档处理：

| 分级 | slug | 含义 |
|---|---|---|
| `diagnostic` | `swe-bench-pro-21` | 主诊断集，可反复下发 |
| `diagnostic` | `perf-acceptance` | 组织验收演示，可反复下发，但报告里不得作为主结论 |
| `split` | `swe-bench-pro-v2-python` | 对半切，诊断半份可反复下发，保留半份受闸门管 |
| `holdout` | `swe-bench-verified`、`multi-swe-bench-java`、`deepswe`、`swe-bench-pro-v2-go-js` | 只跑最终版本 |
| `excluded` | `vibench-v1`、`zero2repo` | 从空项目起步，ASES 机制用不上；默认不可下发，门户要说明原因 |

分级是纯数据 + 纯函数，不要在里面发网络请求。

## 2. Pro V2 对半切

- 切分规则：`sha256(salt + short_id)` 的首字节奇偶分组，salt 固定为仓库里写死的常量字符串，算法和 salt 都要有单元测试钉住。
- **切分结果（题目编号清单）不得提交进仓库**，只写到 `runs/eval-holdout/pro-v2-split.json`（`runs/` 已被 gitignore）。仓库里只保留规则和 salt。理由：ASES 仓库是公开的，不往里放平台的题目清单。
- 命令 `ases eval split --suite swe-bench-pro-v2-python`：从平台拉题目清单，算出两半，写文件；再次运行必须给出字节一致的结果；若平台返回的题目集合和已有文件不一致（题单更新了），**不要覆盖**，报错并说明差异，由人决定。
- 诊断半份记为 `swe-bench-pro-v2-python#diag`，保留半份 `#holdout`，门户里用「诊断半份」「保留半份」这类人话显示。

## 3. 闸门

- 下发前检查：目标题单分级为 `holdout` 或 `#holdout` 时，拒绝下发，除非同时给了显式解锁（命令行 `--unlock-holdout <slug>`，门户里是一个要勾选并键入题单名的确认框）。
- 解锁后下发要在 `runs/eval-holdout/dispatched.json` 记一笔：时间、题单、解锁人填写的理由、本次用的 ASES 代码提交号。
- **同一个保留集第二次下发时，即使解锁也要先显示上一次的记录和提交号**，并要求再次确认。
- `excluded` 分级默认拒绝，错误信息要说明为什么（用 `docs/19` §3 的那句理由），可以用 `--allow-excluded` 强行越过。
- 闸门只拦下发，不拦查看历史结果。

## 4. 预设方案改造

`RECIPES` 里面向迭代的方案（`pilot`、`ablation`、`focus`、`repeat`）默认指向主诊断集 `swe-bench-pro-21`；`formal` 指向保留集并走闸门。门户的方案选择里要显示每个方案打算用哪套题、属于哪个分级、会产生多少次作答。

另外：现在 `_design` 的消融是**累加式**（`empty → +map → +knowledge → …`），每一档的效果都依赖前面几档。为归因服务时需要**单关式**（全开，每次只关一项）。增加一个 `ablation-knockout` 方案：第一臂八项全开，其后每臂只关掉一项，共 9 臂；累加式保留，两者在门户里要讲清区别（一句话：累加看"加上这项有没有用"，单关看"少了这项坏不坏"）。

## 5. 约束

- Python 3.12，运行时只用标准库；测试必须是封闭的（用 `eval_mock.py` 的模拟平台和临时目录，不连网、不调真实模型）。
- 不要把平台地址、题目正文、内部版本标签写进仓库、日志或测试夹具。
- 门户文案用人话，和 `docs/17` 的措辞保持一致；术语进 `docs/portal/glossary.json`（如果那里已有同义词，沿用已有写法）。
- **不要运行需要本机回环端口的脚本**（`scripts/e2e/*.mjs`、`eval_agent_contract.py`）——沙箱会拦；我会自己跑。你只跑 `/home/ubuntu/projects/ases/.venv/bin/python -m pytest`。
- 不提交。做完在 `.codex/out/41.last.md` 里写清楚改了什么、有什么偏离。

## 测试

覆盖：分级表、未知 slug 的默认分级、切分的确定性与 salt、题单变动时拒绝覆盖、闸门拦截与解锁、二次下发的提醒、`excluded` 的拒绝与越过、预设方案指向的题单与作答次数、单关式消融的臂数和每臂的能力集合。
