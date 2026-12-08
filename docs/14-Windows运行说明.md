# Windows 运行说明

在 Windows 10/11（64 位）上直接用源码跑 ASES，不需要 Docker、WSL 或管理员权限。

每次改代码，GitHub 的 Windows 环境都会自动跑一遍测试、安装、自检和门户。公司的模型和电脑要在公司里实测。

## ① 先装四样东西

| 软件 | 版本 | 为什么需要 |
|---|---|---|
| Python | 3.12 | 运行 ASES |
| Node.js（带 npm） | 22.19 以上 | 运行 Pi，Pi 是真正动手改代码的工具 |
| Git for Windows | 较新即可 | 下载代码。Pi 还要用它自带的 Git Bash |
| ripgrep 和 fd | 较新即可 | Pi 用来搜代码。不装，对照组会吃亏，比较就不公平 |

装完重新打开 PowerShell。能用 winget 的电脑，最后一样可以这样装：

```powershell
winget install BurntSushi.ripgrep.MSVC
winget install sharkdp.fd
```

## ② 安装 ASES

```powershell
git -c core.longpaths=true clone https://github.com/phao1/ases.git "$env:USERPROFILE\ases"
cd "$env:USERPROFILE\ases"
powershell -ExecutionPolicy Bypass -File .\scripts\setup_source.ps1
.\.venv\Scripts\ases.exe doctor --kernel pi --smoke --fake-model
```

最后一条是自检，用假模型走一遍问答和改代码，不联网，不花钱。没有 ✗ 就说明装好了。`!` 是提醒，可以先不管。

## ③ 填公司的模型

```powershell
Copy-Item .\models.example.json .\models.local.json
notepad .\models.local.json
```

改 `internal-auth` 里的三项：

- `base_url`：接口地址，通常以 `/v1` 结尾。
- `model`：模型名称。
- `context_window`：模型一次最多能处理多少 token。

密钥不要写进这个文件。运行前在同一个 PowerShell 窗口里输入，关掉窗口就没了：

```powershell
$env:ASES_INTERNAL_MODEL_KEY = Read-Host '粘贴密钥'
```

接口不要密钥时，改填 `internal-no-auth`，把开头的 `default` 改成 `internal-no-auth`，下面命令里的名字也一起换。

然后测一下能不能连上：

```powershell
.\.venv\Scripts\ases.exe models test internal-auth
```

## ④ 先跑 3 道题

```powershell
.\.venv\Scripts\ases.exe portal serve --kernel pi --model-profile internal-auth
```

浏览器打开 <http://127.0.0.1:8765>，点「下发任务」→「跑一套评测集」，选「看懂代码与找问题·中」和「先试 3 题」，开始运行。

不想用网页，也可以用命令。报告在 `runs\try-3\report.md`：

```powershell
.\.venv\Scripts\ases.exe run --kernel pi --model-profile internal-auth --tasks bench/data/s0-180k/dev.jsonl --groups C,B,B0 --limit 3 --exp runs/try-3 --budget 1
```

**注意**：Windows 上没有隔离，模型执行的命令和你自己敲的命令权限一样。只跑你信任的代码仓库。

## 常见问题

| 现象 | 怎么办 |
|---|---|
| 提示禁止执行脚本 | 照第 ② 步写全 `powershell -ExecutionPolicy Bypass -File` |
| 找不到 Git Bash | 装好 Git 后重新打开 PowerShell。装在别处的，设置 `$env:ASES_GIT_BASH` 为 `bash.exe` 的完整路径 |
| npm 下载失败 | 把 `$env:npm_config_registry` 设成公司的 npm 镜像，再装一次 |
| pip 下载失败 | 把 `$env:PIP_INDEX_URL` 设成公司的 Python 镜像，再装一次 |
| 证书报错 | 向管理员要公司的证书文件（PEM 格式）。模型配置里填 `ca_file`，npm 用 `$env:npm_config_cafile`。不要关掉证书检查 |
| 文件被占用 | 多半是杀毒软件在扫描，等一会儿再跑同一条命令，已做完的题不会重跑 |
| 路径太长 | 把仓库放到短一点的目录，比如 `D:\ases`。临时目录可以用 `$env:ASES_WORK_DIR` 换到别的短目录，要在仓库外 |

想用 OpenCode 代替 Pi：安装脚本后面加 `-WithOpenCode`，命令里的 `--kernel pi` 换成 `--kernel opencode`。OpenCode 还没在 Windows 上实跑过。
