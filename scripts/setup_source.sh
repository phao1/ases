#!/usr/bin/env bash
set -euo pipefail

with_node=0
with_opencode=0
with_java=0
for option in "$@"; do
    case "$option" in
        --with-node) with_node=1 ;;
        --with-opencode) with_opencode=1 ;;
        --with-java) with_java=1 ;;
        -h|--help)
            printf '%s\n' '用法：scripts/setup_source.sh [--with-node] [--with-opencode] [--with-java]'
            exit 0 ;;
        *) printf '未知参数 %s\n' "$option" >&2; exit 1 ;;
    esac
done

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
root=$PWD
tools_dir="$root/.tools"
python_bin=${ASES_PYTHON_BIN:-python3.12}
if [[ -z ${ASES_PYTHON_BIN:-} ]] && ! command -v "$python_bin" >/dev/null; then
    python_bin=python3
fi
if ! "$python_bin" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
    printf '%s\n' '需要 Python 3.12 或更新版本。安装后重试，或用 ASES_PYTHON_BIN 指定路径。' >&2
    exit 1
fi

mkdir -p -- "$tools_dir"
staging=$(mktemp -d "$tools_dir/.setup.XXXXXX")
trap 'rm -rf -- "$staging"' EXIT
case "$(uname -m)" in
    x86_64) arch=x64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) arch=unsupported ;;
esac

if (( with_node )) && [[ ! -x "$tools_dir/node/bin/node" ]]; then
    node_version=v22.19.0
    # https://nodejs.org/en/blog/release/v22.19.0#shasums
    case "$(uname -s)-$arch" in
        Linux-x64) node_sha=c0649af18e6a24f6fe5535a3e86b341dd49a8e71117c8b68bde973ef834f16f2 ;;
        Linux-arm64) node_sha=0b2d9f564b6594222a62c82e1df2efe119dd4a4aff29644f4dd325bf360b6bcc ;;
        *) printf '%s\n' '自动下载 Node.js 支持 Linux x86_64 和 ARM64。请安装 Node.js 22.19 或更新版本。' >&2; exit 1 ;;
    esac
    mirror=${NODE_MIRROR:-https://nodejs.org/dist}
    archive="node-$node_version-linux-$arch.tar.xz"
    curl --fail --silent --show-error --location --retry 2 --output "$staging/$archive" \
        "${mirror%/}/$node_version/$archive"
    (cd "$staging" && printf '%s  %s\n' "$node_sha" "$archive" | sha256sum --check)
    mkdir -p -- "$staging/node" "$tools_dir/node"
    tar -xJf "$staging/$archive" -C "$staging/node" --strip-components=1
    mv -T -- "$staging/node" "$tools_dir/node"
fi

node_bin=${ASES_NODE_BIN:-}
if [[ -z $node_bin && -x "$tools_dir/node/bin/node" ]]; then
    node_bin="$tools_dir/node/bin/node"
fi
if ! node_bin=$(command -v "${node_bin:-node}") || \
   ! "$node_bin" -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit(major < 22 || (major === 22 && minor < 19) ? 1 : 0)'; then
    printf '%s\n' '需要 Node.js 22.19 或更新版本。请使用 --with-node，或用 ASES_NODE_BIN 指定路径。' >&2
    exit 1
fi
node_bin=$(realpath -- "$node_bin")
ln -s -- "$node_bin" "$staging/node"
export PATH="$staging:$(dirname -- "$node_bin"):$PATH"
if ! command -v npm >/dev/null; then
    printf '%s\n' '未找到 npm。请安装带 npm 的 Node.js。' >&2
    exit 1
fi

if [[ ! -x "$root/.venv/bin/python" ]]; then
    "$python_bin" -m venv "$root/.venv"
fi
if ! "$root/.venv/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
    printf '%s\n' '.venv 的 Python 版本过旧。请用 Python 3.12 或更新版本重建 .venv。' >&2
    exit 1
fi
"$root/.venv/bin/python" -m pip install -e '.[dev]'

if [[ -x "$tools_dir/node_modules/.bin/opencode" ]]; then
    with_opencode=1
fi
cp -- scripts/source-tools/package.json scripts/source-tools/package-lock.json "$tools_dir/"
npm_options=(--omit=dev)
if (( with_opencode )); then
    npm_options=(--include=dev --include=optional)
fi
npm --prefix "$tools_dir" ci --ignore-scripts --no-audit --no-fund "${npm_options[@]}"

if (( with_opencode )); then
    case "$(uname -s)-$arch" in
        Linux-x64) native=opencode-linux-x64-baseline ;;
        Linux-arm64) native=opencode-linux-arm64 ;;
        *) printf '%s\n' '脚本支持在 Linux x86_64 和 ARM64 上安装 OpenCode。' >&2; exit 1 ;;
    esac
    if ! getconf GNU_LIBC_VERSION >/dev/null 2>&1; then
        native="$native-musl"
    fi
    if [[ ! -x "$tools_dir/node_modules/$native/bin/opencode" ]]; then
        printf '缺少 OpenCode 平台包 %s，请检查 npm 镜像。\n' "$native" >&2
        exit 1
    fi
    ln -sfn -- "../$native/bin/opencode" "$tools_dir/node_modules/.bin/opencode"
fi

if (( with_java )); then
    printf '%s\n' '请通过公司软件源安装所需 JDK 和 Maven，设置 JAVA_HOME 并将 Maven 的 bin 加入 PATH。' \
        '使用 bwrap 时，请将 JDK 和 Maven 的安装目录加入 ASES_SANDBOX_RO（冒号分隔）。'
fi
ASES_NODE_BIN="$node_bin" ASES_PI_BIN="$tools_dir/node_modules/.bin/pi" \
    "$root/.venv/bin/python" -m ases doctor --kernel pi
