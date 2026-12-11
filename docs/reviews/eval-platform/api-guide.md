# 用 API 完成一次完整评测

本文归档自评测平台 Redoc 的《使用指南》，归档日期为 2026-12-11。内网域名使用 `platform.example.invalid` 占位，内部模型和版本标识使用示例值。流程图按原文节点重绘。下文的版本、run、attempt 和产物编号均为示例，实际调用时使用平台回执中的编号。

从上传被测版本、选择评测集与模型，到发起评测、轮询终态和获取产物，全程可用 HTTP API 完成。页面使用同一套 API。

## 0. 前置说明

`BASE` 是评测平台地址。内网入口带 `/eval` 前缀，本机直连示例为 `http://127.0.0.1:18100`。平台指南说明内网的 `/api/*` 端点与 Redoc 中的定义一致，无额外鉴权。

```sh
BASE=https://platform.example.invalid/eval    # 在内网替换域名
# BASE=http://127.0.0.1:18100                 # 平台本机直连
```

```mermaid
flowchart TD
    version["登记版本 · POST /api/versions"] --> upload["上传二进制 · POST /api/versions/{id}/artifacts"]
    upload --> select["选评测集与模型 · GET /api/eval-sets 和 /llm/v1/models"]
    select --> submit["发起评测 · POST /api/runs"]
    submit --> claim["执行器认领，逐题创建 attempt"]
    claim --> agent["容器运行被测 CLI，透明代理记录模型请求"]
    agent --> trace["单题完成后合成 turns，可在轨迹页查看"]
    agent --> patch{"有 patch？"}
    patch -->|是| grade["判题并保存判题产物"]
    patch -->|否| failed["该题记为 failed，跳过判题"]
    submit -.-> poll["轮询 GET /api/runs/{id}"]
    poll --> terminal{"整次 run 已到终态？"}
    terminal -->|否| poll
    terminal -->|是| artifacts["取 attempts、artifacts、rounds 和 model-io"]
```

## 1. 创建被测版本

版本是平台实体。先登记元数据，再将二进制上传到该版本。`engine` 决定执行链。`opencode` 按版本运行上传的 CLI，`claude-code` 使用平台的 Claude Code 引擎。

```sh
# ① 登记版本
curl -X POST "$BASE/api/versions" -H 'Content-Type: application/json' -d '{
  "label": "my-cli-v1.0.1",
  "engine": "opencode",
  "notes": "首个受测版本"
}'
# → {"id": 417, "label": "my-cli-v1.0.1", ...}

# ② 上传被测二进制
curl -X POST "$BASE/api/versions/417/artifacts" -F "file=@./my-cli-binary"
# → {"sha256": "…", "md5": "…", "bytes": 17599336}
```

上传接口接收 multipart，流式落盘，平台指南记录了 150 MB 级文件的上传实测。提交评测时会统一检查版本是否已有二进制。已有文件的版本可直接复用，向同一版本重复上传会覆盖原文件。

## 2. 选评测集与模型

```sh
# 评测集清单，提交时使用 slug
curl "$BASE/api/eval-sets"
# → [{"slug": "perf-acceptance", "name": "性能纵队验收", ...}, ...]

# 集内题目清单，可选子集提交
curl "$BASE/api/eval-sets/perf-acceptance/tasks" | head

# 模型名单来自模型网关，对外前缀为 /llm
curl "https://platform.example.invalid/llm/v1/models"
```

`opencode` 使用 `myai/<model-id>` 进行 provider 路由。`claude-code` 使用裸模型 ID，Anthropic 通道网关不接受 `myai/` 前缀。以下两个提交示例中的 `example-model` 都应替换为网关清单中的模型 ID。

## 3. 发起评测

`tasks` 是可选字段。下面只提交一题，省略该字段会提交整个评测集。

```sh
curl -X POST "$BASE/api/runs" -H 'Content-Type: application/json' -d '{
  "eval_set": "perf-acceptance",
  "version": "my-cli-v1.0.1",
  "model": "myai/example-model",
  "agent_engine": "opencode",
  "kind": "tuning",
  "variant": "new",
  "label": "my-first-eval",
  "remark": "首次全流程",
  "tasks": ["expr-try-catch-errors"]
}'
# → {"id": 781, "label": "my-first-eval", ...}
```

提交即入队。按平台指南，执行器在 5 秒内认领，逐题创建 attempt。模型请求经过支持 Anthropic 和 OpenAI 协议的透明代理，由代理负责实录。

## 4. 轮询到终态

```sh
while true; do
  STATUS=$(curl -s "$BASE/api/runs/781" | python3 -c 'import json,sys;print(json.load(sys.stdin)["status"])')
  echo "$(date +%T) status=$STATUS"
  [ "$STATUS" = done -o "$STATUS" = failed -o "$STATUS" = partial ] && break
  sleep 60
done
curl "$BASE/api/runs/781"           # resolved_count、tokens 等聚合结果
curl "$BASE/api/runs/781/events"    # 执行事件
curl "$BASE/api/runs/781/log?tail=100"
```

上例列出自然结束时的三个状态。允许人工中止的调用方也应在 `aborted` 时结束轮询，见文末的中止接口。

## 5. 获取全部产物

```sh
# ① 每题过程数据，包括 agent 轨迹、patch、判题日志和判题结果
curl "$BASE/api/runs/781/attempts"
# → [{"id": 12064, "task": {...}, "status": "done", "resolved": true, ...}, ...]

curl "$BASE/api/runs/781/attempts/12064/artifacts"
# → [{"kind": "agent_log", ...}, {"kind": "patch"}, {"kind": "test_stdout"}, {"kind": "grade"}]

# 按产物编号查看或流式下载单条内容
curl "$BASE/api/runs/781/attempts/12064/artifacts/2225"

# ② 模型请求实录
curl "$BASE/api/runs/781/attempts/12064/model-io"
# → turns.json（完整形态）、turns-incremental.json（增量形态）
curl "$BASE/api/runs/781/attempts/12064/model-io/turns-incremental.json"

# 逐轮原始请求和响应，含 system prompt 全文
curl "$BASE/api/runs/781/attempts/12064/rounds"

# ③ 逐用例判定明细
curl "$BASE/api/runs/781/attempts/12064/tests"
```

## 6. 一段 Python 走完全程

**归档注**　原指南的 Python 片段在登记新版本后直接提交。首次使用时，需在打印 `v["id"]` 之后、调用 `/api/runs` 之前，使用第 1 节的 multipart 请求将二进制上传到 `/api/versions/{id}/artifacts`。已带二进制的版本可直接从提交步骤开始。

```python
import json, time, urllib.request

BASE = "http://127.0.0.1:18100"        # 或 https://platform.example.invalid/eval
def api(path, body=None, method=None):
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(body).encode() if body else None,
        method=method or ("POST" if body else "GET"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)

# 1) 版本两步
v = api("/api/versions", {"label": "py-cli-v1", "engine": "opencode"})
print("version:", v["id"])
# 2) 发起
run = api("/api/runs", {"eval_set": "perf-acceptance", "version": "py-cli-v1",
                        "model": "myai/example-model",
                        "agent_engine": "opencode", "kind": "tuning", "variant": "new",
                        "label": "py-full-flow"})
eid = run["id"]; print("run:", eid)
# 3) 轮询
while True:
    st = api(f"/api/runs/{eid}")["status"]
    if st in ("done", "failed", "partial"): break
    time.sleep(60)
print("final:", st)
# 4) 产物
for a in api(f"/api/runs/{eid}/attempts"):
    arts = api(f"/api/runs/{eid}/attempts/{a['id']}/artifacts")
    print(a["id"], a["status"], "resolved" if a.get("resolved") else "-",
          "artifacts:", sorted(x["kind"] for x in arts if not x.get("historical")))
```

## 7. 被测二进制契约

| 提交的 `engine` | 被测件形态 | 执行器如何调用 |
| --- | --- | --- |
| `opencode` | OpenCode 风格 CLI | 在题目容器内执行上传的二进制，使用 `run --model` 入口 |
| `claude-code` | Claude Code CLI | 调用平台自带 CLI，版本二进制作为形态标记 |
| `opencode` | dsh 的 cc 兼容 shim（DeepSeekHarness 打包） | 走 OpenCode 通道，二进制接收 cc 风格的 `-p` 参数 |

一个被测件支持其中一种启动形态即可。题面是**单个长文本参数**，模型 ID 原样透传，包括 OpenCode 路由中的 `myai/` 前缀。

```sh
# opencode 引擎
{binary} run --model {model_id} "$(cat /tmp/prompt.txt)"

# claude-code 引擎
claude -p "$(cat /tmp/prompt.txt)" --model {model} --dangerously-skip-permissions

# dsh 的 cc 兼容 shim
dsh_cc -p "$(cat /tmp/prompt.txt)" --model {model} --dangerously-skip-permissions
```

**输出协议**　stdout 输出逐行的 `cc stream-json`。平台从 `system`、`assistant`、`user`、`result` 四类 JSON 行解析 agent 轨迹、轮次、工具统计和 token 用量。末行 `{"type":"result"}` 携带 `num_turns` 与整次执行的 `usage`。

**运行环境**　三种形态使用同一组注入变量。

| 变量 | 用途 |
| --- | --- |
| `ANTHROPIC_BASE_URL` / `OPENAI_BASE_URL` | 指向本次 attempt 的透明实录代理，地址包含双层密钥路径 |
| `ANTHROPIC_AUTH_TOKEN` / `OPENAI_API_KEY` | 模型网关的鉴权 token |
| `ANTHROPIC_MODEL` | 缺省模型 ID |
| `HTTP_PROXY`、`HTTPS_PROXY` / `NO_PROXY` | 出网代理和直连名单。模型地址在 `NO_PROXY` 中，直连实录代理端口 |
| `SSL_CERT_FILE` / `NODE_EXTRA_CA_CERTS` | 容器预置的网关企业证书链 |

平台同时注入 OpenCode 的 provider 配置和环境变量。原生 OpenCode 使用 provider 段，dsh/cc 读环境变量。两处均有值时**以环境变量为准**，它们指向实录代理。

| 项目 | 平台契约 |
| --- | --- |
| 工具 | 被测件自行实现最小工具集，例如 Bash、Read、Write、Edit、LS、Grep。平台从模型请求的 `tools` 字段实录工具定义，执行器不注入工具。 |
| 退出与超时 | 正常完成返回 `0`。非零退出码记入 attempt 的 `agent_exit`。`AGENT_TIMEOUT` 上限为 50 分钟，到时在容器内发送 `SIGTERM`。 |
| 工作目录与 patch | 任务仓库位于 `/app` 或任务指定的工作目录。被测件在当前工作树内修改文件，评测侧通过 `git diff` 提取 patch。 |
| 可执行文件 | 静态链接的 Linux ELF。平台指南记录了 300 MB 级文件的实测。运行在旧 glibc 镜像时，被测件需自备兼容的运行时。 |

## 口径备注

- **产物齐备时机。** 单题 agent 完成后即可合成 turns 并查看轨迹。整次 run 到终态后，轨迹与镜像可能再用约 1–2 分钟异步补齐，页面和 API 随后可见。判题产物在判题结束时落盘。
- **零改动。** 没有 patch 的题目以 `failed` 收口，跳过判题，这类题不会生成判题产物。
- **两种引擎。** `opencode` 按版本运行上传件，`claude-code` 使用平台 CLI。两种引擎都要求提交的版本已有二进制。
- **中止与删除。** 使用 `PATCH /api/runs/{id}` 并提交 `{"status":"aborted"}` 中止运行。`DELETE /api/runs/{id}` 清理过程数据，底层记录保留。
