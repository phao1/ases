# 07 ASES 与 SCA 集成设计

> 背景：用户选了方案 A，即先把 ASES 做成独立包，之后再接入 SCA（`~/projects/SuperCLoudAgent`）。本文是接入设计。ASES 侧的入口由 Codex 任务 10 实现；SCA 侧只需要加一个很薄的后端文件，等你确认后再动 SCA 仓库。

## 1. SCA 的接入点（只读调研结论）

- SCA 的 Agent 后端是可插拔接口 `sca.core.interfaces.AgentBackend`（ADR-03）：
  - `sandbox_additions(ctx)` 声明需要的挂载和环境变量；
  - `run_turn(sandbox, sandbox_id, ctx, prompt, *, session_id, timeout_s)` 在沙箱里跑一轮，产出事件流：`session_started`、`command`（活动）、`usage`、`message`、`turn_completed`。
- 现有后端：`codex`、`opencode`、`pi`、`dsh`、`fake`（`sca/agents/*.py`）。其中 `pi` 后端直接在沙箱里运行 Pi 可执行文件，模型地址和短期密钥来自 SCA 的模型网关（`ctx.model_base_url` / `ctx.model_api_key`，ADR-06 / ADR-14：真实密钥不进沙箱）。
- ADR-09："一个任务一个 Agent"。ASES 内部是多 Agent，但对 SCA 只表现为一个后端、一个会话、一个工作区，并且内部只有一个写者（编排器委派的 Pi worker 依次修改）。**两者不冲突**：分工发生在 ASES 内部，SCA 看到的仍然是单 Agent。

## 2. 方案：ASES 作为 SCA 的一个后端 `ases`

```
SCA worker ──run_turn──▶ 沙箱: python -m ases solve --events - ...
                              │
                              ├─ 本地计量代理（127.0.0.1，ASES 原有 gateway）
                              │     上游 = SCA 模型网关（ctx.model_base_url + 短期密钥）
                              │     每次调用强制 prompt + completion ≤ 窗口，记账、熔断
                              ├─ 编排器 / 区域专家 / sweep（ProxyClient）
                              └─ Pi worker：沙箱内子进程（不需要 Docker）
        ◀── JSONL 事件（映射为 SCA AgentEvent）
```

关键决定：

1. **复用 ASES 的计量代理，只把上游改成可配置。** 上游从写死的 DeepSeek 改为任意 OpenAI 兼容地址（SCA 模型网关）。窗口不变量、账本、单任务熔断、infra 判定全部原样保留。也就是说，在 SCA 里同样可以证明"每次调用都不超过小窗口"。
2. **Pi worker 改为沙箱内子进程。** SCA 沙箱里没有 Docker，而 SCA 的 `pi` 后端已经在沙箱里直接运行 Pi。ASES 新增本地 Pi 运行器：配置文件和 window-guard 与 Docker 版完全相同，只是启动方式不同。
3. **事件协议是 JSONL，一行一个事件。** 字段与 SCA 的 `AgentEvent` 一一对应，SCA 侧的后端只需逐行转发：`session_started{session_id}`、`activity{kind, detail}`（read_symbol、ask_region、sweep、delegate、Pi 的命令）、`usage{input_tokens, cached_input_tokens, output_tokens}`、`message{text}`、`turn_completed{final_message, answer?}`。
4. **会话续接。** ASES 每轮是无状态的。多轮对话时，把上一轮的草稿本和结论写进 `ctx.agent_home`，下一轮读入作为背景，`session_id` 就是这个文件的标识。索引按"仓库树哈希"缓存在 agent_home 里，同一个仓库第二轮不用重建。
5. **密钥。** `ases solve` 从环境变量读取短期密钥，日志里不打印，与 SCA 的 `pi` 后端相同。真实的 DeepSeek 密钥永远不进沙箱。

## 3. 分期

| 期 | 内容 | 位置 | 费用 |
|---|---|---|---|
| P1（已实现） | `ases solve` 命令行：可配置上游的计量代理、本地 Pi 运行器、JSONL 事件、会话文件、索引缓存；封闭测试 | ASES（Codex 任务 10） | 免费 |
| P2 | `sca/agents/ases.py`（约 100 行：拼命令、转发事件）+ 沙箱镜像里装 ASES + 注册到 `SOURCE_BACKENDS` | SCA 仓库，**需要你确认后再改** | 免费 |
| P3 | 用 SCA 的评测（ADR-18，判分用 Agent 看不到的验收）对比 `ases` 与 `pi` / `codex` 后端 | SCA | 需充值 |

### 如何在 SCA 沙箱里调用

沙箱注入 `SCA_MODEL_BASE_URL` 和短期凭证 `SCA_MODEL_KEY`，并把本轮任务写入 `SCA_PROMPT`。用持久化的 agent home 保存账本、会话和索引。

```sh
python -m ases solve --workdir /workspace --state-dir /agent_home/ases \
  --mode qa --prompt-env SCA_PROMPT --window 200000 \
  --upstream-base-url "$SCA_MODEL_BASE_URL" --api-key-env SCA_MODEL_KEY --events -
```

stdout 逐行输出 JSONL。下一轮传入 `--session-id ases-23a4e8f08d91` 续接，修改任务用 `--mode edit`。

```jsonl
{"type":"session_started","session_id":"ases-23a4e8f08d91"}
{"type":"activity","kind":"answer","detail":"answer {\"value\": 42, \"derivation\": \"读取模块常量得到 42。\"}"}
{"type":"usage","input_tokens":720,"cached_input_tokens":120,"output_tokens":24}
{"type":"message","text":"读取模块常量得到 42。\nANSWER=42"}
{"type":"turn_completed","final_message":"读取模块常量得到 42。\nANSWER=42","answer":42,"calls":1,"cost_usd":0.00010476,"max_delivered_tokens":744,"window":200000}
```

失败时最后一行是 `error` 事件。预算耗尽退出 `3`，窗口超限退出 `4`，其他运行错误退出 `1`。

## 4. 风险

- SCA 模型网关的 usage 字段格式可能与 DeepSeek 不同。计量代理已经把"无 usage"的响应标记为 unmetered；P2 联调时要确认 usage 字段齐全。
- 沙箱里的 Python 版本：ASES 需要 3.12。SCA 的沙箱镜像（`sca-sandbox-pi`）已有 Python 3.12。
- 跑真实任务时窗口怎么取：SCA 任务的仓库大小差异很大。建议默认 200K，按任务覆盖。

## 5. P2 状态（2026-12-02）

SCA 侧的后端已经在 SCA 仓库的**本地分支 `ases-backend`** 上实现（提交 `d86f751`，工作目录 `~/projects/sca-wt-ases-backend`），由 Codex 任务 11 完成，我做了评审：

- 新增 `src/sca/agents/ases.py`：在 Docker 沙箱里运行 `python3.12 -m ases solve`，ASES 源码以只读方式挂载，复用 Pi，把 JSONL 事件映射为 `AgentEvent`，密钥打码；预算或窗口失败会抛 `AgentTurnError`。
- 在 `config.py` 新增 `ases_src_dir` / `ases_mode` / `ases_window`，在 `worker.py` 中注册。SCA 的默认行为不变；不配置 `ases_src_dir` 时，选用这个后端会给出明确的错误。
- `tests/unit/test_ases_backend.py` 加上原有的 `test_pi.py` 共 32 个测试全部通过，ruff 检查通过。
- **没有合并到 `evolve`，也没有推送。** 你看过后可以执行 `git -C ~/projects/SuperCLoudAgent merge ases-backend`；不要的话，删除分支和工作目录即可。

**更新（2026-12-02）：按你的指示，已把 `ases-backend` 快进合并到 SCA 的 `evolve` 分支，并推送到 GitHub（`d86f751`）。** 本地的 `ases-backend` 分支和工作目录已删除。
SCA 单元测试结果：1500 个通过，3 个失败。重跑后只剩 1 个失败，是 Portal 浏览器布局测试 `test_portal_browser_task_chat_layout`（输入框高 107px，上限 100px）。这个测试在合并前的提交 `cf39c9b` 上同样失败，是原有问题，与本次合并无关。另外 2 个失败当时正好遇到磁盘写满，重跑后通过。
