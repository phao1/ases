# 04 在 Mac 上运行 ASES（原生 + Docker）

适用：Apple Silicon（M1 Pro 32GB 已足够），macOS 14+。LLM 走 DeepSeek API，**本机不跑模型**，所以 1M 窗口的对照组（B0 / B）只受 API 能力限制，不受本机内存限制。本机只运行网关、索引、评分器和 Pi 容器（每个约 100–150MB）。

## 1. 一次性准备

```sh
# 1) 代码
git clone https://github.com/phao1/ases.git && cd ases
python3.12 -m venv .venv && .venv/bin/pip install -e . pytest
.venv/bin/python -m pytest            # 全部通过即可（不联网、不调用模型）

# 2) 密钥：只放在本地 .env，不要提交（.gitignore 已排除）
printf 'DEEPSEEK_API_KEY=%s\n' '<你的 key>' > .env && chmod 600 .env

# 3) Docker Desktop：Settings → Resources → Network → 勾选 "Enable host networking"（4.34 及以上版本）
#    构建 Pi 沙箱镜像（arm64 原生）
docker build -f docker/pi.Dockerfile -t ases-pi:1.5.2 .
export ASES_PI_IMAGE=ases-pi:1.5.2
```

如果不能开启 host networking，改用桥接网络，让容器通过 `host.docker.internal` 访问网关：

```sh
export ASES_DOCKER_NETWORK=bridge
export ASES_CONTAINER_GATEWAY_HOST=host.docker.internal
```

> `docker/pi.Dockerfile` 按 Linux 实验机上 `sca-sandbox-pi:latest` 的构建历史重写（Python 3.12 + git / ripgrep / pytest + Node 22 + Pi 1.5.2），尚未在 Mac 上实际构建过。Pi 是纯 JS 包，预计 arm64 可直接使用。

## 2. 复现第一轮（100K → 200K）

```sh
.venv/bin/python -m ases run --tasks bench/data/s0-180k/dev.jsonl \
  --groups A,B,B0,C,C1 --exp runs/r1-mac --budget 3 --concurrency 2
cat runs/r1-mac/report.md
```

## 3. 扩大比例：200K → 1M（目标配置）

```sh
export ASES_SMALL_WINDOW=200000 ASES_BIG_WINDOW=1000000
.venv/bin/python -m ases gen-tasks --seed 2002 --tokens 900000 \
  --out runs/s0-900k/dev.jsonl --work runs/s0-900k/gen
.venv/bin/python -m ases run --tasks runs/s0-900k/dev.jsonl \
  --groups A,B,B0,C,C1 --exp runs/r2-mac --budget 5 --concurrency 2
```

- 报告的"跨窗条件"一行必须显示 `200000 < 输入 ≤ 1000000: satisfied`，否则这批样本没有检验到窗口差。
- 费用参考（deepseek-flash，非高峰）：B0 每次整仓调用 70–90 万 token。缓存未命中约 $0.11–0.14，同一仓库的后续题目命中前缀缓存后约 $0.003。高峰时段（北京时间工作日 09:00–12:00、14:00–18:00）价格翻倍。
- 可以中断后续跑：同一个 `--exp` 目录会跳过已完成的组 × 题；如果改了代码，要加 `--allow-code-change`（每行结果都会记录自己的提交）。

## 4. 常见问题

| 现象 | 处理 |
|---|---|
| Pi 结果为空、日志里显示连接被拒绝 | 容器访问不到网关：开启 host networking，或按上面设置 `ASES_DOCKER_NETWORK` / `ASES_CONTAINER_GATEWAY_HOST` |
| `budget exhausted` | 总预算（`--budget`）或单任务熔断（C 组 $0.15 / 60 次调用，见 `config.Budget`）触发 |
| 报告显示 `EXCEEDS WINDOW` 或 unmetered | 窗口审计不通过，这一轮结果不能用于 ECC 结论，需要排查网关 |
| 工作目录里出现 root 所有的文件 | Pi 容器以宿主机 uid:gid 运行；Docker Desktop 下一般不会出现。出现时用 `ases.agents.pi.cleanup` 删除 |
