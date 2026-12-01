# 实验 00：Agent 小窗口可行性探测（2026-12-01）

目的：在 deepseek-flash 上，确认可插拔的执行 Agent 能否在被限定的小窗口（20K / 10K）内正确工作，并测量内存占用和自身固定开销。

## 工具

| 文件 | 作用 |
|---|---|
| `meter_proxy.py` | 本地计量代理：转发到 DeepSeek，逐个请求记录 usage；`WINDOW=N` 时，输入超过 N token 的请求返回标准的 `context_length_exceeded` 错误（硬限制）；`NO_THINK=1` 关闭思考模式；真实 key 只存在于代理中 |
| `window-guard.ts` | Pi 扩展：每轮最多执行 `PI_GUARD_MAX_CALLS` 个工具调用（默认 1），单个工具结果截断到 `PI_GUARD_RESULT_CHARS` 个字符，并提示模型用 offset/limit 分段读取 |
| `run_probe.sh` | 在容器内运行 OpenCode / Pi（使用 SCA 已有的镜像和 OpenCode 定制版本），采样内存峰值，并汇总代理日志 |
| `gen_repo_big.py` / `repo_small/` | 压力仓库（7 个文件，约 32K token，答案 SUM=4060）/ 小 bug 仓库 |

## 结果

| # | Agent | 窗口 | 配置 | 小 bug | 压力测试（约 32K token） | 最大请求 | 内存峰值 |
|---|---|---|---|---|---|---|---|
| 1 | OpenCode 2.3.0-sca.10 | 20K | 默认 | ✅ 10s | ✅ 46s / 17 次请求 | 20,893（超出 4.5%） | 311–528MB |
| 2 | Pi 1.5.2 | 20K | 默认 | ✅ 4s | ❌ 并行读取 7 个文件 | 40,611（2 倍） | 87MB |
| 3 | Pi | 10K | 压缩参数 3000/3000 + 硬限制 | ✅ 5s | ❌ 并行读取导致溢出，压缩重试后失败 | 40,507（被拒） | 86MB |
| 4 | Pi | 10K | + `parallel_tool_calls=false` | — | ❌ DeepSeek 忽略该参数 | 40,529（被拒） | 87MB |
| 5 | Pi | 10K | + window-guard（6000 字符）+ 关闭思考 + 压缩参数 2500/2000 | — | ✅ **SUM=4060**，132s / 91 次请求 / 压缩 14 次 / $0.034 | 7,550 | ~100MB |

固定开销（系统提示词 + 工具定义）：OpenCode 约 5.5K token（11 个工具），Pi 约 1.5K token（4 个工具）。

## 结论

1. 两种 Agent 的窗口配置都只是**软限制**，必须由计量代理提供硬限制。
2. Pi 在 10K 窗口下可以工作，但必须同时满足以下条件：
   - 使用窗口守卫扩展，限制单轮工具调用数和单个结果的大小；
   - 把压缩参数调小，默认的 `reserveTokens=16384` 和 `keepRecentTokens=20000` 都比窗口还大；
   - 关闭思考模式，否则思考 token 会挤占输出预算。
3. 10K 窗口的代价是频繁压缩：请求数是 20K 时的约 5 倍，耗时约 3 倍。C 组的调度者应当把子任务切得足够小，尽量让 Worker 不需要压缩。
4. Pi 估算的 token 数与 DeepSeek 实际计数存在偏差，有时会把 `max_tokens` 压到 1，需要在 S0 阶段进一步调参。
