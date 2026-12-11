# 公司评测平台接入 · Claude 验收材料

请检验一条完整的用户路径：在 ASES 的现有任务表单里选公司评测集，下发到远端，再凭同一个 ASES 任务号查看结果和执行过程。

## 用户发来的需求

最初的开发请求，内网文档地址已替换为占位符：

> 我公司内部有一套 接口文档，是内部的 eval平台 <EVAL_DOCS_URL> 我要接上这个平台，目前只有这些评测集。接口文档如下，帮我开发，拉一个新分支 eval 来开发吧

看到第一版后，用户进一步说明：

> 我不是要启动这个门户啊，我是要集成在我的平台里，我在启动任务的时候，可以选择这个平台的这些评测集，然后调过去，任务派发下去，然后任务结果可以收回来。如果能可观测就更好了

用户还提供了平台的「发起评测」表单、评测集列表和执行机池页面。表单中可选 `opencode` 或 `claude-code`，被测版本随引擎联动，Variant 可选 `new` 或 `baseline`。轮次可填 `1,2,3`，运行标签可留空，题目子集按 `short_id` 逗号分隔，留空跑整套。执行机池页面用于说明远端执行环境。这里保留验收所需的表单字段和题集数据，省略内网主机、IP、机器备注和内部版本标签。

用户提供的目录快照共 9 套、1,499 题。验收时可用下表核对展示，运行时应从平台获取最新目录。第二套的展示名含「18」，实际题数是 20。

| 展示名称 | 提交用的 slug | 题数 |
| --- | --- | ---: |
| SWE-Bench Pro V2 | `swe-bench-pro-v2-python` | 237 |
| SWE-Bench Pro 18 | `swe-bench-pro-21` | 20 |
| SWE-bench Verified | `swe-bench-verified` | 500 |
| Multi-SWE-bench Java | `multi-swe-bench-java` | 128 |
| SWE-Bench Pro V2 · Go/JS | `swe-bench-pro-v2-go-js` | 405 |
| DeepSWE（Datacurve） | `deepswe` | 113 |
| ViBench v1（Replit） | `vibench-v1` | 24 |
| Zero2Repo（OpenEdgeHQ） | `zero2repo` | 43 |
| 性能纵队验收 | `perf-acceptance` | 29 |

## 评审用接口依据

评审 `eval` 分支的单文件 ASES 时，可先读平台指南第 7 节的执行器契约，再对照 ASES 的构建和单题验收说明。[平台 API 使用指南](api-guide.md) · [ASES 单文件与 Docker 运行指南](../../15-评测平台二进制.md)

机器可读的 [OpenAPI 摘录](openapi.review.json) 从用户提供的 OpenAPI 3.1.0、平台版本 0.1.0 文档中提取。保留本次使用的 8 个路径、10 个操作、参数、请求体、响应码和 7 个引用 schema，服务地址使用原文的相对路径 `/eval`。叙述性说明、示例和其他管理接口已省略。原文中影响联调的约定如下。

| 需要核对的点 | 平台文档或表单给出的约定 |
| --- | --- |
| 模型与版本 | `RunSubmitIn.required` 列出 `eval_set`、`version`。派发说明另要求引擎和模型用于路由。OpenCode 运行前须有已登记的二进制，Claude Code 使用平台侧执行环境。 |
| 创建回执 | `POST /api/runs` 的说明列出 `id`、`label`、`status`。可能出现的 `started` 是启动文本。运行列表把登记行 `id` 和详情查询用的 `evaluation_id` 列为两个字段。 |
| 结果与事件 | `GET /api/runs/{evaluation_id}` 取概览，`/attempts` 取逐题记录，`/events` 取执行与判题事件。逐题记录和事件的 schema 只规定数组元素为开放对象，实际字段名与缺省值需要内网样本确认。 |
| 多轮 | 上游接受 `repeats` 数组。当前 ASES 为每轮独立建远端运行，并把多轮归在一个本地任务下；这是实现选择。 |

## 从哪里查代码

评审基线是 `82d4745`。第一版接入在 `3cae6cf`，用户澄清后的任务生命周期实现在 `2bf16fe`。可以用 `git diff 82d4745..2bf16fe` 看两次改动的总和。

| 跟踪路径 | 对应入口 |
| --- | --- |
| 选集、版本联动、选题和下发 | [表单](../../../scripts/portal_views.py)、[评测表单逻辑](../../../scripts/portal_ui/eval.js)、[任务历史和详情刷新](../../../scripts/portal_ui/launch.js) |
| 从现有 ASES 接口创建任务并读回报告 | [任务路由](../../../src/ases/portal.py)中的 `POST /api/batches`、`GET /api/jobs/{id}` 和 `GET /api/jobs/{id}/report` |
| 在自己的 Python 服务中集成 | [EvalTasks](../../../src/ases/eval_tasks.py) 的 `submit`、`start`、`sync_once`、`get` 和 [嵌入示例](../../10-公司内部运行指南.md#接入自己的任务后端) |
| 核对发给远端的实际请求 | [EvalPlatform 客户端](../../../src/ases/eval_platform.py) 和 [回归测试及模拟平台](../../../tests/test_eval_platform.py) |

## 交给 Claude 的提示词

> 请独立评审 `phao1/ases` 的 `eval` 分支，以上面的用户原话和 OpenAPI 摘录为依据。用自己新建的模拟任务走完下列流程，记录实际请求、任务号和结果。用代码位置或可复现的失败说明每项结论。
>
> 1. 在现有「下发任务 → 跑一套评测集」里选择「公司评测平台」。改变模拟平台的题集目录，检查可选项随之变化。切换引擎，核对被测版本、模型 ID、题目子集和轮次如何进入派发请求。
> 2. 用一题、两轮提交。核对 ASES 任务历史里有几条记录、远端收到了几次 POST；令登记号和评测号不同，检查逐轮查询与逐题结果归属。另用 Python 嵌入入口跑同一场景，验证宿主能直接读取结果。
> 3. 提交后关闭浏览器。让远端从排队进入判题并产生一条未通过记录和一条事件，检查后端是否自动回收。重启任务服务后重新打开详情，核对逐题结果、轮次、可用的 token 和工具调用指标、事件及下载的 JSON。
> 4. 模拟远端受理后丢失回执、已有结果时短暂断网、远端已结束但逐题数据晚到，以及模型字段被平台明确拒绝。检查是否重复派发、把旧结果清空、过早宣告完成或隐藏可操作的错误。再跑本机评测入口的回归。
>
> 输出一张「用户要求｜通过、失败或待内网验证｜证据」表。列出影响联调的问题、复现步骤和对应文件。对开放对象的字段和真实内网鉴权等模拟测试无法确认的事项，写明还需怎样的脱敏样本。

### 复现命令与已有验证

在仓库根目录、Python 3.12 且已安装项目开发依赖的环境中运行：

```bash
python -m pytest -o addopts= -q tests/test_eval_platform.py
python -m pytest -o addopts= -q tests/test_portal_live.py tests/test_portal_batches.py
python -m pytest -q
```

开发阶段共验证 763 项测试，另用 Chromium 和模拟平台走过 9 套可选评测集、选题、两轮派发、关闭页面后继续收集、重新打开查看事件和结果。真实公司内网的鉴权、引擎版本和逐题响应样本仍待联调。
