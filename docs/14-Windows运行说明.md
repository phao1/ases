# Windows 运行说明

使用 Windows 10/11 x64 和 PowerShell 5.1。以当前用户安装 Python 3.12、Git for Windows（含 Git Bash）和带 npm 的 Node.js 22.19 或更新版本。重新打开 PowerShell，让它读到更新后的 PATH。

## 安装和配置模型

```powershell
git -c core.longpaths=true clone 'ASES仓库地址' "$env:USERPROFILE\ases"
Set-Location "$env:USERPROFILE\ases"
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_source.ps1
Copy-Item .\models.example.json .\models.local.json
```

将第一条中的地址换成自己的仓库地址。安装脚本在 `.venv` 中安装 ASES，在 `.tools` 中按锁文件安装 Pi 1.5.2。可给脚本加 `-WithOpenCode` 安装 OpenCode 的 Windows x64 包，并使用 `--kernel opencode`。

用 UTF-8 编辑 `models.local.json`。填写 `internal-auth` 的 `base_url`、`model`、`context_window` 和实际价格。`api_key_env` 填密钥所在的环境变量名，由公司的凭据工具注入密钥。无需认证时改填 `internal-no-auth`。免费模型填 `free: true`。

## 自检和试跑

```powershell
.\.venv\Scripts\ases.exe doctor --kernel pi --smoke --fake-model
.\.venv\Scripts\ases.exe models test internal-auth
.\.venv\Scripts\ases.exe portal serve --kernel pi --model-profile internal-auth
```

第一条通过本机模拟接口验证读代码和改代码。第二条会调用已配置的模型。打开 [本机门户](http://127.0.0.1:8765)，点「下发任务」→「跑一套评测集」，选「看懂代码与找问题·中」和「先试 3 题」，选择模型后开始运行。也可在另一个 PowerShell 窗口运行下面这条命令，报告在 `runs/try-3/report.md`。

```powershell
.\.venv\Scripts\ases.exe run --kernel pi --model-profile internal-auth --tasks bench/data/s0-180k/dev.jsonl --groups C,B,B0 --limit 3 --exp runs/try-3 --budget 1
```

Windows 本机使用 `isolation=none`，模型运行的命令拥有当前用户的权限。只运行你信任的仓库和任务。Pi 的 `grep` 和 `find` 工具需要 PATH 中有 `rg.exe` 和 `fd.exe`，可通过公司的软件源安装。

## 常见问题

- **禁止执行脚本。** 使用上面的 `powershell -ExecutionPolicy Bypass -File`，设置仅作用于该 PowerShell 进程。可以直接用 `.\.venv\Scripts\ases.exe` 运行 ASES。
- **找不到 Git Bash。** 安装 Git for Windows 后重新打开 PowerShell。如果 Git 安装在自定义目录，设置 `$env:ASES_GIT_BASH` 为该目录下 `bin\bash.exe` 的完整路径。
- **npm 下载失败。** 将 `$env:npm_config_registry` 设为公司镜像后重试。镜像需要提供锁文件中的 Windows 平台包。
- **文件被占用。** 关闭正在读取结果的程序，等待杀毒软件扫描结束后重试。可用原命令继续未完成的评测。
- **路径太长。** 将仓库和实验目录放在较短的路径下。临时工作区默认在 `%TEMP%\ases`，可用 `$env:ASES_WORK_DIR` 指定另一个仓库外的短目录。
- **公司 CA。** 向管理员获取 PEM 证书。模型配置用 `ca_file`，npm 用 `$env:npm_config_cafile`。保持证书验证开启。
