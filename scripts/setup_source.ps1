[CmdletBinding()]
param(
    [switch]$WithOpenCode,
    [switch]$WithJava
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$tools = Join-Path $root '.tools'
$venv = Join-Path $root '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$pythonCheck = 'import sys; sys.exit(sys.version_info < (3, 12))'

Push-Location -LiteralPath $root
try {
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        $pythonArgs = @()
        if ($env:ASES_PYTHON_BIN) {
            $python = $env:ASES_PYTHON_BIN
        } elseif ($launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1) {
            $python = $launcher.Source
            $pythonArgs = @('-3.12')
        } elseif ($installed = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1) {
            $python = $installed.Source
        } else {
            throw '需要 Python 3.12 x64。安装后重试，或用 ASES_PYTHON_BIN 指定 python.exe。'
        }
        & $python @pythonArgs -c $pythonCheck
        if ($LASTEXITCODE -ne 0) { throw '需要 Python 3.12 或更新版本。请检查 ASES_PYTHON_BIN。' }
        & $python @pythonArgs -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw '创建 .venv 失败。' }
    }
    & $venvPython -c $pythonCheck
    if ($LASTEXITCODE -ne 0) { throw '请用 Python 3.12 或更新版本重建 .venv。' }

    $nodeName = if ($env:ASES_NODE_BIN) { $env:ASES_NODE_BIN } else { 'node.exe' }
    $node = Get-Command $nodeName -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $nodeDownload = 'https://nodejs.org/dist/v22.19.0/node-v22.19.0-win-x64.zip'
    if (-not $node -or [IO.Path]::GetExtension($node.Source) -ne '.exe') {
        throw "需要带 npm 的 Node.js 22.19 或更新版本。x64 下载地址 $nodeDownload"
    }
    $nodeVersion = & $node.Source --version
    if ($LASTEXITCODE -ne 0 -or $nodeVersion -notmatch '^v(\d+\.\d+\.\d+)') {
        throw "无法检测 Node.js 版本。x64 下载地址 $nodeDownload"
    }
    if ([version]$Matches[1] -lt [version]'22.19.0') {
        throw "需要 Node.js 22.19 或更新版本。x64 下载地址 $nodeDownload"
    }
    $nodeDir = Split-Path -Parent $node.Source
    $env:Path = "$nodeDir;$env:Path"
    $env:ASES_NODE_BIN = $node.Source
    $npmCli = Join-Path $nodeDir 'node_modules\npm\bin\npm-cli.js'
    if (-not (Test-Path -LiteralPath $npmCli -PathType Leaf)) { throw '未找到 npm。请安装带 npm 的 Node.js。' }

    & $venvPython -m pip install -e '.[dev]'
    if ($LASTEXITCODE -ne 0) { throw '安装 ASES 失败。' }

    New-Item -ItemType Directory -Path $tools -Force | Out-Null
    $openCodeExe = Join-Path $tools 'node_modules\opencode-windows-x64-baseline\bin\opencode.exe'
    $installOpenCode = $WithOpenCode -or (Test-Path -LiteralPath $openCodeExe -PathType Leaf)
    Copy-Item -LiteralPath 'scripts\source-tools\package.json', 'scripts\source-tools\package-lock.json' -Destination $tools -Force
    [string[]]$npmArgs = if ($installOpenCode) { '--include=dev', '--include=optional' } else { '--omit=dev' }
    & $node.Source $npmCli --prefix $tools ci --ignore-scripts --no-audit --no-fund @npmArgs
    if ($LASTEXITCODE -ne 0) { throw '安装固定版本的内核失败。请检查 npm 源。' }
    if ($installOpenCode -and -not (Test-Path -LiteralPath $openCodeExe -PathType Leaf)) {
        throw '缺少 OpenCode Windows x64 平台包 opencode-windows-x64-baseline。请检查 npm 镜像。'
    }
    if ($WithJava) {
        Write-Host '请通过公司软件源安装 JDK 和 Maven，设置 JAVA_HOME 并将 Maven 的 bin 加入 PATH。'
    }
    & $venvPython -m ases doctor --kernel pi
    if ($LASTEXITCODE -ne 0) { throw 'ASES 自检失败。请按上方提示修复。' }
} finally {
    Pop-Location
}
