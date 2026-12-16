#!/usr/bin/env bash
# DigitalPlat 自动续期 Linux 一键部署脚本（优先适配 Debian/Ubuntu）。
set -Eeuo pipefail

SCRIPT_SOURCE="${BASH_SOURCE[0]:-}"
if [[ -n "$SCRIPT_SOURCE" && -f "$SCRIPT_SOURCE" ]]; then
    APP_DIR="$(cd "$(dirname "$SCRIPT_SOURCE")" && pwd)"
else
    APP_DIR="${DIGITALPLAT_HOME:-$HOME/DigitalPlat自动续期}"
fi
REPO_TARBALL="${DIGITALPLAT_REPO_TARBALL:-https://github.com/187325/DigitalPlat/archive/refs/heads/main.tar.gz}"
CONFIG_FILE="$APP_DIR/config.json"
EXAMPLE_CONFIG="$APP_DIR/config.example.json"
SCRIPT_FILE="$APP_DIR/digitalplat_renew.py"
REQUIREMENTS="$APP_DIR/requirements.txt"
VENV_DIR="$APP_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"
SKIP_TEST=0
NO_SCHEDULE=0
TIMES="${DEPLOY_TIMES:-09:10,21:10}"
CRON_TAG="# digitalplat-auto-renew"

info() { printf '\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m[警告] %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m[错误] %s\033[0m\n' "$*" >&2; exit 1; }
usage() {
    cat <<'EOF'
用法：./Linux一键部署.sh [选项]

选项：
  --skip-test       跳过浏览器 --force-login --dry-run 登录验证
  --no-schedule     不安装 cron 定时任务
  --times HH:MM,HH:MM
                    每日运行时间（服务器本地时区），默认 09:10,21:10
  -h, --help        显示本帮助

账号信息：
  优先复用 config.json 中已有的账号密码；缺失时交互提示输入，
  也支持通过环境变量 DIGITALPLAT_EMAIL / DIGITALPLAT_PASSWORD 提供。

远程一键执行：
  curl -fsSL <仓库>/Linux一键部署.sh | bash
  默认安装目录为 ~/DigitalPlat自动续期，可用 DIGITALPLAT_HOME 覆盖。
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-test) SKIP_TEST=1; shift ;;
        --no-schedule) NO_SCHEDULE=1; shift ;;
        --times)
            [[ $# -ge 2 ]] || die "--times 需要一个时间参数，例如 09:10,21:10"
            TIMES="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) die "未知参数：$1（可用 --help 查看帮助）" ;;
    esac
done

bootstrap_repo() {
    [[ -f "$SCRIPT_FILE" && -f "$REQUIREMENTS" ]] && return 0
    command -v curl >/dev/null 2>&1 || die "缺少项目文件，且未找到 curl，无法从 GitHub 下载。"
    command -v tar >/dev/null 2>&1 || die "缺少项目文件，且未找到 tar，无法解压仓库。"
    info "正在从 GitHub 下载项目文件到 $APP_DIR ..."
    mkdir -p "$APP_DIR"
    local tmp
    tmp="$(mktemp -d)"
    if ! curl -fsSL "$REPO_TARBALL" -o "$tmp/repo.tar.gz"; then
        rm -rf "$tmp"
        die "下载仓库失败，请检查网络或代理：$REPO_TARBALL"
    fi
    if ! tar -xzf "$tmp/repo.tar.gz" --strip-components=1 -C "$APP_DIR"; then
        rm -rf "$tmp"
        die "解压仓库失败：$REPO_TARBALL"
    fi
    rm -rf "$tmp"
    [[ -f "$SCRIPT_FILE" ]] || die "下载完成，但仍未找到 $SCRIPT_FILE，请检查仓库内容。"
    [[ -f "$REQUIREMENTS" ]] || die "下载完成，但仍未找到 $REQUIREMENTS，请检查仓库内容。"
    info "项目文件下载完成。"
}

bootstrap_repo
[[ -f "$SCRIPT_FILE" ]] || die "未在 Linux一键部署.sh 同目录找到 digitalplat_renew.py（$APP_DIR）"
[[ -f "$REQUIREMENTS" ]] || die "未找到 requirements.txt（$REQUIREMENTS）"

if [[ "$(id -u)" -ne 0 ]] && ! command -v sudo >/dev/null 2>&1; then
    die "安装系统软件包需要 root 或 sudo 权限，请使用 root 运行，或先安装 sudo。"
fi

run_root() {
    if [[ "$(id -u)" -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

shell_quote() {
    local s="$1"
    printf "'%s'" "${s//\'/\'\\\'\'}"
}

info "1/7 安装系统依赖"
if command -v apt-get >/dev/null 2>&1; then
    run_root apt-get update -y
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y \
        python3 python3-venv python3-pip xvfb cron ca-certificates curl wget fonts-liberation
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y fonts-noto-cjk || warn "fonts-noto-cjk 不可用，继续。"
elif command -v dnf >/dev/null 2>&1; then
    run_root dnf install -y python3 python3-pip xorg-x11-server-Xvfb cronie ca-certificates curl wget liberation-fonts || true
elif command -v yum >/dev/null 2>&1; then
    run_root yum install -y python3 python3-pip xorg-x11-server-Xvfb cronie ca-certificates curl wget liberation-fonts || true
elif command -v pacman >/dev/null 2>&1; then
    run_root pacman -Sy --noconfirm python python-pip xvfb cronie ca-certificates curl wget ttf-liberation || true
else
    warn "未识别的包管理器，请手动确保已安装 python3(>=3.10)、python3-venv、xvfb、chrome/chromium 和 cron。"
fi

info "2/7 检查 Python 3.10+"
PYTHON_BIN="${PYTHON_BIN:-python3}"
command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "未找到 python3，请先安装 Python 3.10 或更高版本。"
"$PYTHON_BIN" - <<'PY' || die "需要 Python 3.10 或更高版本。"
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY
"$PYTHON_BIN" --version

info "3/7 检查/安装 Chrome 或 Chromium"
find_browser() {
    if [[ -n "${CHROME_PATH:-}" && -x "$CHROME_PATH" ]]; then
        printf '%s\n' "$CHROME_PATH"
        return 0
    fi
    command -v google-chrome 2>/dev/null || \
    command -v google-chrome-stable 2>/dev/null || \
    command -v chromium 2>/dev/null || \
    command -v chromium-browser 2>/dev/null || true
}
BROWSER_BIN="$(find_browser)"
if [[ -z "$BROWSER_BIN" ]]; then
    if [[ "$(uname -m)" == "x86_64" ]] && command -v apt-get >/dev/null 2>&1; then
        tmp_deb="$(mktemp /tmp/google-chrome.XXXXXX.deb)"
        info "正在下载 Google Chrome 稳定版 .deb..."
        if curl -fsSL -o "$tmp_deb" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb; then
            run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "$tmp_deb" || warn "Chrome .deb 安装失败。"
        else
            warn "Chrome 下载失败。"
        fi
        rm -f "$tmp_deb"
    fi
fi
BROWSER_BIN="$(find_browser)"
if [[ -z "$BROWSER_BIN" ]] && command -v apt-get >/dev/null 2>&1; then
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y chromium-browser || \
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y chromium || true
elif [[ -z "$BROWSER_BIN" ]] && command -v dnf >/dev/null 2>&1; then
    run_root dnf install -y chromium || true
fi
BROWSER_BIN="$(find_browser)"
[[ -n "$BROWSER_BIN" ]] || die "未找到 Chrome/Chromium，请安装 Google Chrome 或设置 CHROME_PATH。"
export CHROME_PATH="$BROWSER_BIN"
command -v xvfb-run >/dev/null 2>&1 || die "未找到 xvfb-run，请安装 xvfb 软件包。"
echo "浏览器：$BROWSER_BIN"
echo "xvfb-run：$(command -v xvfb-run)"

info "4/7 创建虚拟环境并安装 Python 依赖"
if [[ ! -x "$VENV_PYTHON" ]]; then
    "$PYTHON_BIN" -m venv "$VENV_DIR" || die "创建虚拟环境失败。"
fi
"$VENV_PYTHON" -m pip install --upgrade pip || warn "pip 升级失败，继续使用现有 pip。"
if ! "$VENV_PYTHON" -m pip install -r "$REQUIREMENTS"; then
    warn "默认 pip 源安装失败，改用 https://pypi.org/simple 重试..."
    if ! "$VENV_PYTHON" -m pip install --index-url https://pypi.org/simple -r "$REQUIREMENTS"; then
        warn "pypi.org 源安装失败，改用 https://mirrors.aliyun.com/pypi/simple/ 重试..."
        "$VENV_PYTHON" -m pip install --index-url https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com -r "$REQUIREMENTS" || \
            die "pip install -r requirements.txt 失败，请检查网络或代理，也可手动执行 pip 安装。"
    fi
fi
mkdir -p "$APP_DIR/data" "$APP_DIR/logs"
chmod 700 "$APP_DIR/data" 2>/dev/null || true

info "5/7 配置账号信息"
if [[ ! -f "$CONFIG_FILE" ]]; then
    if [[ -f "$EXAMPLE_CONFIG" ]]; then
        cp "$EXAMPLE_CONFIG" "$CONFIG_FILE"
    else
        cat > "$CONFIG_FILE" <<'JSON'
{
  "email": "",
  "password": "",
  "base_url": "https://dashboard.digitalplat.org",
  "schedule_time": "09:10",
  "task_name": "DigitalPlatAutoRenew",
  "data_dir": "data",
  "log_dir": "logs"
}
JSON
    fi
    chmod 600 "$CONFIG_FILE" 2>/dev/null || true
fi

missing="$(DP_CONFIG_PATH="$CONFIG_FILE" "$VENV_PYTHON" - <<'PY'
import json, os, pathlib
p = pathlib.Path(os.environ["DP_CONFIG_PATH"])
raw = {}
if p.exists():
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
e = str(raw.get("email") or "").strip()
pw = str(raw.get("password") or "")
flags = ""
if not e or "example.com" in e.lower():
    flags += "M"
if not pw or pw == "***":
    flags += "P"
print(flags)
PY
)"

if [[ "$missing" == *M* ]]; then
    if [[ -z "${DIGITALPLAT_EMAIL:-}" ]]; then
        if [[ -r /dev/tty ]]; then
            read -r -p "请输入 DigitalPlat 邮箱：" DIGITALPLAT_EMAIL < /dev/tty
        elif [[ -t 0 ]]; then
            read -r -p "请输入 DigitalPlat 邮箱：" DIGITALPLAT_EMAIL
        else
            die "缺少 DIGITALPLAT_EMAIL，且当前不是交互终端。"
        fi
    fi
    [[ -n "$DIGITALPLAT_EMAIL" ]] || die "邮箱不能为空。"
    export DIGITALPLAT_EMAIL
fi
if [[ "$missing" == *P* ]]; then
    if [[ -z "${DIGITALPLAT_PASSWORD:-}" ]]; then
        if [[ -r /dev/tty ]]; then
            read -r -s -p "请输入 DigitalPlat 密码：" DIGITALPLAT_PASSWORD < /dev/tty
            echo
        elif [[ -t 0 ]]; then
            read -r -s -p "请输入 DigitalPlat 密码：" DIGITALPLAT_PASSWORD
            echo
        else
            die "缺少 DIGITALPLAT_PASSWORD，且当前不是交互终端。"
        fi
    fi
    [[ -n "$DIGITALPLAT_PASSWORD" ]] || die "密码不能为空。"
    export DIGITALPLAT_PASSWORD
fi

DP_CONFIG_PATH="$CONFIG_FILE" "$VENV_PYTHON" - <<'PY'
import json, os, pathlib
p = pathlib.Path(os.environ["DP_CONFIG_PATH"])
try:
    raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
except Exception:
    raw = {}
raw.setdefault("base_url", "https://dashboard.digitalplat.org")
raw.setdefault("schedule_time", "09:10")
raw.setdefault("task_name", "DigitalPlatAutoRenew")
raw.setdefault("data_dir", "data")
raw.setdefault("log_dir", "logs")
if os.environ.get("DIGITALPLAT_EMAIL"):
    raw["email"] = os.environ["DIGITALPLAT_EMAIL"].strip()
if os.environ.get("DIGITALPLAT_PASSWORD"):
    raw["password"] = os.environ["DIGITALPLAT_PASSWORD"]
p.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("配置已保存：", p)
PY
chmod 600 "$CONFIG_FILE" 2>/dev/null || true
unset DIGITALPLAT_PASSWORD || true

info "6/7 安装定时任务（cron）"
if [[ "$NO_SCHEDULE" -eq 1 ]]; then
    warn "已跳过 cron 安装（--no-schedule）。"
else
    command -v crontab >/dev/null 2>&1 || die "未找到 crontab，请安装 cron，或使用 --no-schedule 重跑。"
    XVFB_BIN="$(command -v xvfb-run)"
    tmp_cron="$(mktemp)"
    if crontab -l >/dev/null 2>&1; then
        crontab -l | grep -vF "$CRON_TAG" > "$tmp_cron" || true
    else
        : > "$tmp_cron"
    fi
    IFS=',' read -r -a time_list <<< "$TIMES"
    added=0
    for t in "${time_list[@]}"; do
        t="$(printf '%s' "$t" | tr -d '[:space:]')"
        [[ "$t" =~ ^([01]?[0-9]|2[0-3]):([0-5][0-9])$ ]] || die "时间格式无效：'$t'。应为 HH:MM，例如 09:10,21:10"
        hour="${BASH_REMATCH[1]}"
        minute="${BASH_REMATCH[2]}"
        hour=$((10#$hour))
        minute=$((10#$minute))
        printf '%d %d * * * cd %s && env LANG=C.UTF-8 PYTHONIOENCODING=utf-8 CHROME_PATH=%s %s -a -s %s %s -u %s --force-login --once >> %s 2>&1 %s\n' \
            "$minute" "$hour" \
            "$(shell_quote "$APP_DIR")" \
            "$(shell_quote "$BROWSER_BIN")" \
            "$(shell_quote "$XVFB_BIN")" \
            "$(shell_quote "-screen 0 1366x950x24")" \
            "$(shell_quote "$VENV_PYTHON")" \
            "$(shell_quote "$SCRIPT_FILE")" \
            "$(shell_quote "$APP_DIR/logs/cron.log")" \
            "$CRON_TAG" >> "$tmp_cron"
        added=$((added + 1))
    done
    [[ "$added" -gt 0 ]] || die "未提供任何定时时间。"
    crontab "$tmp_cron"
    rm -f "$tmp_cron"
    echo "cron 已安装，按服务器本地时间运行：$TIMES（标记：$CRON_TAG）"
    echo "cron 日志：$APP_DIR/logs/cron.log"

    # Best-effort: make sure cron daemon is running.
    if command -v systemctl >/dev/null 2>&1; then
        run_root systemctl enable --now cron >/dev/null 2>&1 || \
        run_root systemctl enable --now crond >/dev/null 2>&1 || \
        warn "无法通过 systemctl 启动 cron（容器或虚拟机中可能需要手动启动）。"
    elif command -v service >/dev/null 2>&1; then
        run_root service cron start >/dev/null 2>&1 || run_root service crond start >/dev/null 2>&1 || \
        warn "无法启动 cron 服务。"
    fi
fi

info "7/7 验证"
if [[ "$SKIP_TEST" -eq 1 ]]; then
    warn "已跳过浏览器登录验证（--skip-test）。"
else
    echo "正在 xvfb 虚拟显示中执行浏览器登录验证（dry-run），可能需要 1–2 分钟..."
    set +e
    if command -v timeout >/dev/null 2>&1; then
        CHROME_PATH="$BROWSER_BIN" PYTHONIOENCODING=utf-8 timeout 300 xvfb-run -a -s "-screen 0 1366x950x24" \
            "$VENV_PYTHON" -u "$SCRIPT_FILE" --force-login --dry-run
    else
        CHROME_PATH="$BROWSER_BIN" PYTHONIOENCODING=utf-8 xvfb-run -a -s "-screen 0 1366x950x24" \
            "$VENV_PYTHON" -u "$SCRIPT_FILE" --force-login --dry-run
    fi
    rc=$?
    set -e
    if [[ "$rc" -ne 0 ]]; then
        warn "浏览器登录验证失败（退出码 $rc）。"
        print_retry="CHROME_PATH=$(shell_quote "$BROWSER_BIN") xvfb-run -a -s \"-screen 0 1366x950x24\" $(shell_quote "$VENV_PYTHON") -u $(shell_quote "$SCRIPT_FILE") --force-login --dry-run -v"
        warn "环境已安装，请查看 $APP_DIR/logs/renewal.log 后重试："
        echo "  $print_retry"
        exit 3
    fi
    echo "浏览器登录验证成功。"
fi

echo
echo "部署完成。"
echo "  项目目录：$APP_DIR"
echo "  Python  ：$VENV_PYTHON"
echo "  浏览器  ：$BROWSER_BIN"
echo "  配置文件：$CONFIG_FILE"
echo "  日志文件：$APP_DIR/logs/renewal.log"
echo
echo "手动检查：CHROME_PATH=\"$BROWSER_BIN\" xvfb-run -a -s \"-screen 0 1366x950x24\" \"$VENV_PYTHON\" -u \"$SCRIPT_FILE\" --force-login --dry-run"
echo "手动续期：CHROME_PATH=\"$BROWSER_BIN\" xvfb-run -a -s \"-screen 0 1366x950x24\" \"$VENV_PYTHON\" -u \"$SCRIPT_FILE\" --force-login --once"
echo "查看 cron ：crontab -l | grep digitalplat-auto-renew"
