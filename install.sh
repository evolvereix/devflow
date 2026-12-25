#!/usr/bin/env bash
# devflow-cli 一键安装脚本。
#
#   bash install.sh --repo <url>
#   bash install.sh --repo /path/to/devflow --ref main
#
# 装出来的布局（DEVFLOW_HOME 可覆盖，默认 ~/.devflow）：
#   ~/.devflow/
#   ├─ source/          ← git clone 的仓库本体
#   └─ bin/devflow-cli       ← 软链 → ../source/bin/devflow-cli
# bin/devflow-cli 用 Path(__file__).resolve() 解析软链，所以 ROOT 会正确落到 source/。
# PATH 通过 shell profile 追加 ~/.devflow/bin（是真命令，不是 alias）。
# 装完默认执行 `devflow-cli plugin install`，把 skill 插件装进本机的 Claude Code / Codex / Antigravity
# （--no-plugin 或 DEVFLOW_NO_PLUGIN=1 跳过）；这一步失败只警告，不让安装失败。
#
# 兼容性：只用 bash 3.2 特性（macOS 自带那版），不用关联数组等 bash 4 语法。
# 另注意：变量后面紧跟中文时必须写成 ${VAR} —— 非 UTF-8 locale 下 bash 会把中文
# 字节当成变量名的一部分，`$VAR，` 会报 unbound variable。

set -euo pipefail

# 从 git hook 等环境里运行时，这些变量会让下面的 git 改去操作外层仓库。
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_IMPLICIT_WORK_TREE \
  GIT_GRAFT_FILE GIT_SHALLOW_FILE

REPO_URL="${DEVFLOW_REPO_URL:-}"
REF="${DEVFLOW_REF:-}"
INSTALL_ROOT="${DEVFLOW_HOME:-$HOME/.devflow}"
MODIFY_PATH=1
# DEVFLOW_NO_PLUGIN 为空或 0 表示照常安装 skill，其它值都表示跳过。
case "${DEVFLOW_NO_PLUGIN:-0}" in
  ""|0) INSTALL_PLUGIN=1 ;;
  *) INSTALL_PLUGIN=0 ;;
esac
REINSTALL=0

usage() {
  cat <<'EOF'
Usage: install.sh [options]

Options:
  --repo <url>       Git 地址或本地 Git 仓库路径。默认取脚本所在仓库的 origin
  --ref <ref>        安装的分支或 tag。默认使用仓库的默认分支
  --home <dir>       安装根目录。默认 ~/.devflow（source/ 与 bin/ 都在其下）
  --no-modify-path   不改 shell profile，不往 PATH 里加 ~/.devflow/bin
  --no-plugin        不安装 skill 插件（默认装完执行 devflow-cli plugin install）
  -h, --help         显示本帮助

Environment:
  DEVFLOW_REPO_URL    同 --repo
  DEVFLOW_REF         同 --ref
  DEVFLOW_HOME        同 --home
  DEVFLOW_NO_PLUGIN   设为 1 同 --no-plugin
  DEVFLOW_PROFILE     指定要改的 shell profile 文件。默认按 $SHELL 推断
                     （~/.zshrc / ~/.bashrc / macOS bash 用 ~/.bash_profile / ~/.profile）

安装完成后用 `devflow-cli update` 一并更新 CLI 和 skill；`devflow-cli plugin status` 查看 skill 状态。
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO_URL="${2:?--repo requires a value}"; shift 2 ;;
    --ref) REF="${2:?--ref requires a value}"; shift 2 ;;
    --home) INSTALL_ROOT="${2:?--home requires a value}"; shift 2 ;;
    --no-modify-path) MODIFY_PATH=0; shift ;;
    --no-plugin) INSTALL_PLUGIN=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done

# 相对路径按当前目录转成绝对路径：它会写进 PATH 和插件市场登记，换个目录就失效。
case "$INSTALL_ROOT" in
  /*) ;;
  *) INSTALL_ROOT="$PWD/$INSTALL_ROOT" ;;
esac

SOURCE_DIR="$INSTALL_ROOT/source"
BIN_DIR="$INSTALL_ROOT/bin"
CLI_LINK="$BIN_DIR/devflow-cli"

# ---------------------------------------------------------------------------
# 前置检查
# ---------------------------------------------------------------------------

if ! command -v git >/dev/null 2>&1; then
  echo "error: 需要 git 才能安装 devflow-cli，PATH 里没找到 git" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: devflow-cli 需要 Python 3.9+，PATH 里没找到 python3" >&2
  exit 1
fi

python3 - <<'PY'
import sys
if sys.version_info < (3, 9):
    raise SystemExit("error: devflow-cli 需要 Python 3.9+，当前是 %d.%d" % sys.version_info[:2])
PY

# 软链位置上如果是用户自己的文件或目录，在克隆之前就停下，不删也不覆盖。
if [ -e "$CLI_LINK" ] && [ ! -L "$CLI_LINK" ]; then
  echo "error: ${CLI_LINK} 已存在，而且不是软链" >&2
  echo "为避免误删数据，脚本不会动它；请自行确认后移走或删除，再重跑安装" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# 克隆 / 更新 source
# ---------------------------------------------------------------------------

# 即使已安装也先确认来源，不能直接运行未知工作副本里的 CLI。
if [ -z "$REPO_URL" ] && [ -n "${BASH_SOURCE[0]:-}" ]; then
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ -e "$script_dir/.git" ] && [ -f "$script_dir/bin/devflow-cli" ]; then
    REPO_URL="$(git -C "$script_dir" remote get-url origin 2>/dev/null || true)"
  fi
fi
if [ -z "$REPO_URL" ]; then
  echo "error: 缺少仓库来源。请用 --repo 指定 Git 地址或本地 Git 仓库路径，或设置 DEVFLOW_REPO_URL。" >&2
  exit 1
fi
if [ -d "$REPO_URL" ]; then
  REPO_URL="$(cd -P -- "$REPO_URL" && pwd)"
fi

if [ ! -e "$SOURCE_DIR" ]; then
  mkdir -p "$INSTALL_ROOT"
  if [ -n "$REF" ]; then
    git clone --branch "$REF" -- "$REPO_URL" "$SOURCE_DIR"
  else
    git clone -- "$REPO_URL" "$SOURCE_DIR"
  fi
elif [ -d "$SOURCE_DIR/.git" ] && [ -f "$SOURCE_DIR/bin/devflow-cli" ]; then
  existing_origin="$(git -C "$SOURCE_DIR" remote get-url origin 2>/dev/null || true)"
  if [ "$existing_origin" != "$REPO_URL" ]; then
    # 地址里可能带凭证，只说不一致，不打印地址。
    if [ -z "$existing_origin" ]; then
      echo "error: 已有安装没有配置 origin，与安装来源不一致" >&2
    else
      echo "error: 已有安装的 origin 与安装来源不一致" >&2
    fi
    echo "为避免更新错误的仓库，脚本不会动它；请改用相同的 --repo，或自行确认后移走旧安装" >&2
    exit 1
  fi
  echo "已存在的安装：${SOURCE_DIR}，改走 devflow-cli update"
  REINSTALL=1
  # 这里只更新 CLI：skill 放到后面的插件步骤里统一处理，那一步失败不会中断安装。
  if [ -n "$REF" ]; then
    "$SOURCE_DIR/bin/devflow-cli" update --cli-only --ref "$REF"
  else
    "$SOURCE_DIR/bin/devflow-cli" update --cli-only
  fi
else
  echo "error: $SOURCE_DIR 已存在，但不是 devflow-cli 的 git 工作副本" >&2
  echo "为避免误删数据，脚本不会动它；请自行确认后移走或删除，再重跑安装" >&2
  exit 1
fi

if [ ! -f "$SOURCE_DIR/bin/devflow-cli" ]; then
  echo "error: $SOURCE_DIR 里没有 bin/devflow-cli，克隆下来的不像 devflow-cli 仓库" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# 软链：$DEVFLOW_HOME/bin/devflow-cli → ../source/bin/devflow-cli
# ---------------------------------------------------------------------------

mkdir -p "$BIN_DIR"
link_ok=0
if [ -L "$CLI_LINK" ]; then
  current_target="$(readlink "$CLI_LINK")"
  # 相对与绝对两种写法都认，只要最终指到同一个文件。
  if [ "$current_target" = "../source/bin/devflow-cli" ] || [ "$current_target" = "$SOURCE_DIR/bin/devflow-cli" ]; then
    if [ -e "$CLI_LINK" ]; then
      link_ok=1
    fi
  fi
fi

if [ "$link_ok" -eq 1 ]; then
  echo "CLI 软链已就位：$CLI_LINK"
else
  # 指向别处或悬空，替换掉（只删软链本身，不碰目标目录）。
  if [ -L "$CLI_LINK" ]; then
    rm -f "$CLI_LINK"
  fi
  ln -s "../source/bin/devflow-cli" "$CLI_LINK"
  echo "创建 CLI 软链：$CLI_LINK → ../source/bin/devflow-cli"
fi
chmod +x "$SOURCE_DIR/bin/devflow-cli" 2>/dev/null || true

# ---------------------------------------------------------------------------
# PATH 写入 shell profile（幂等；失败只警告，不让安装失败）
# ---------------------------------------------------------------------------

# 返回参数里第一个已存在的文件；都不存在则返回第一个（后面会创建它）。
first_existing_or_default() {
  local f
  for f in "$@"; do
    [ -f "$f" ] && { echo "$f"; return; }
  done
  echo "$1"
}

# 选一个登录 shell 真会加载的 profile。
detect_profile() {
  if [ -n "${DEVFLOW_PROFILE:-}" ]; then
    echo "$DEVFLOW_PROFILE"
    return
  fi
  case "$(basename "${SHELL:-}")" in
    zsh) echo "${ZDOTDIR:-$HOME}/.zshrc" ;;
    bash)
      if [ "$(uname -s)" = "Darwin" ]; then
        # macOS 的登录 bash 读 ~/.bash_profile（再 ~/.profile），默认不读 ~/.bashrc。
        first_existing_or_default "$HOME/.bash_profile" "$HOME/.profile"
      else
        # Linux 的交互 bash 读 ~/.bashrc。
        first_existing_or_default "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.profile"
      fi
      ;;
    *) echo "$HOME/.profile" ;;
  esac
}

PROFILE_UPDATED=""

# 把任意路径编码成 POSIX shell 单引号字面量，避免路径中的空格、引号、$ 或命令替换
# 在 profile 被 source 时改变语义。路径按一行写入，换行符不接受为有效的安装目录。
shell_quote() {
  case "$1" in
    *$'\n'*) return 1 ;;
  esac
  local quote="'" replacement="'\\''"
  printf "'%s'" "${1//"$quote"/$replacement}"
}

# 自动写入和手动提示使用同一条安全的 PATH 赋值。
path_line=""
if ! quoted_bin="$(shell_quote "$BIN_DIR")"; then
  echo "warning: 安装路径含换行符，跳过 PATH 配置和手动命令提示" >&2
elif [ "$BIN_DIR" = "$HOME/.devflow/bin" ]; then
  path_line='export PATH="$HOME/.devflow/bin:$PATH"'
else
  path_line="export PATH=${quoted_bin}:\$PATH"
fi

# 尽力写入 profile：失败时只警告并打印手动添加的命令。
ensure_path_in_profile() {
  local profile bin_pattern
  profile="$(detect_profile)"

  if [ "$BIN_DIR" = "$HOME/.devflow/bin" ]; then
    # 默认位置：$HOME 展开与否都算已配置，用户可能手写过 "$HOME/.devflow/bin"。
    bin_pattern='\.devflow/bin'
  else
    # 自定义 --home：按字面量匹配，转义 ERE 元字符，避免重复追加。
    bin_pattern="$(printf '%s' "$BIN_DIR" | sed 's/[]\.[()*+?{}|^$\\]/\\&/g')"
  fi

  if [ -d "$profile" ]; then
    echo "warning: profile 路径是个目录，跳过 PATH 配置：$profile" >&2
    echo "请手动把这行加进你的 shell profile：" >&2
    printf '  %s\n' "$path_line" >&2
    return 0
  fi

  # 幂等判据：profile 里存在一条**未被注释**的、真的把 .devflow/bin（或自定义 bin 目录）
  # 赋给 PATH 的语句才算已配置。正则锚定真实的 PATH 赋值，因此忽略注释行，
  # 也不会误匹配 MYPATH= 之类的变量；覆盖 `export PATH=`、裸 `PATH=`
  # 以及 zsh 的 `path=(...)` / `path+=(...)` 数组写法。
  if [ -f "$profile" ] && {
    grep -Eq "^[[:space:]]*(export[[:space:]]+)?(PATH|path)[+]?=.*$bin_pattern" "$profile" ||
    grep -Fq "export PATH=${quoted_bin}:\$PATH" "$profile"
  }; then
    echo "PATH 已在 $profile 中配置过"
    return 0
  fi

  if ! mkdir -p "$(dirname "$profile")" 2>/dev/null; then
    echo "warning: 无法创建 $(dirname "$profile")，跳过 PATH 配置" >&2
    echo "请手动把这行加进你的 shell profile：" >&2
    printf '  %s\n' "$path_line" >&2
    return 0
  fi
  if ! printf '\n# devflow-cli CLI\n%s\n' "$path_line" >> "$profile" 2>/dev/null; then
    echo "warning: 无法写入 ${profile}，跳过 PATH 配置" >&2
    echo "请手动把这行加进你的 shell profile：" >&2
    printf '  %s\n' "$path_line" >&2
    return 0
  fi
  echo "已把 $BIN_DIR 加进 $profile 的 PATH"
  PROFILE_UPDATED="$profile"
}

if [ "$MODIFY_PATH" -eq 1 ] && [ -n "$path_line" ]; then
  ensure_path_in_profile
fi

# ---------------------------------------------------------------------------
# skill 插件：交给 devflow-cli plugin install（尽力而为，失败只警告）
# ---------------------------------------------------------------------------

# 首次安装：plugin install；重装：plugin install（补装缺的客户端）+ plugin update。
# 检测不到 claude / codex / agy 只提示；任何失败都 return 0，因为此刻 CLI 已经装好了。
install_plugin() {
  if ! command -v claude >/dev/null 2>&1 &&
     ! command -v codex >/dev/null 2>&1 &&
     ! command -v agy >/dev/null 2>&1; then
    echo "未检测到 claude、codex 或 agy，跳过 skill 安装；装好任一客户端后运行：devflow-cli plugin install"
    return 0
  fi
  echo "安装 skill：devflow-cli plugin install"
  if ! "$CLI_LINK" plugin install; then
    echo "warning: skill 没有全部装好（CLI 已装好）；按上面的错误处理后重跑：devflow-cli plugin install" >&2
    return 0
  fi
  if [ "$REINSTALL" -eq 1 ]; then
    echo "更新 skill：devflow-cli plugin update"
    if ! "$CLI_LINK" plugin update; then
      echo "warning: skill 更新失败（CLI 已更新）；按上面的错误处理后重跑：devflow-cli plugin update" >&2
    fi
  fi
  return 0
}

if [ "$INSTALL_PLUGIN" -eq 1 ]; then
  install_plugin
fi

# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------

VERSION_OUT="$(python3 "$SOURCE_DIR/bin/devflow-cli" --version 2>&1 || echo '(--version 执行失败)')"

cat <<EOF

devflow-cli 安装完成。
  源码:  $SOURCE_DIR
  命令:  $CLI_LINK
  版本:  $VERSION_OUT
EOF

if [ -n "$PROFILE_UPDATED" ] && quoted_profile="$(shell_quote "$PROFILE_UPDATED")"; then
  cat <<EOF

执行 \`source $quoted_profile\` 或开一个新终端，即可直接用 \`devflow-cli\` 命令。
EOF
elif [ "$MODIFY_PATH" -eq 0 ] && [ -n "$path_line" ]; then
  cat <<EOF

把这行加进 shell profile 才能直接用 \`devflow-cli\` 命令：
  $path_line
EOF
fi

cat <<'EOF'

之后：
  devflow-cli update            # 一并更新 CLI 和 skill
  devflow-cli update --check    # 只看有没有更新
  devflow-cli plugin status     # 查看 skill 在 Claude Code / Codex / Antigravity 的安装状态
EOF
