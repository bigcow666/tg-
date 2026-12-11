#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="/root/tg_media_bot"
APP="$APP_DIR/telegram_media_bot.py"
VENV="$APP_DIR/venv"
SERVICE="/etc/systemd/system/tg-media-bot.service"
CONFIG="/etc/tg-media-bot/config.json"

echo "=========================================="
echo " Telegram Media Bot - 一键部署脚本（v2 全 TDLib）"
echo "=========================================="

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: 请使用 root 执行"
    exit 1
fi

echo "[1/10] 下载最新代码..."
mkdir -p "$APP_DIR"
cd "$APP_DIR"
    # >>> 修改开始：旧版写在代码里的配置自动迁移到 /etc 下的 config.json
    if [ -f "$APP" ] && [ ! -f "$CONFIG" ]; then
        echo "检测旧版配置，尝试迁移到 $CONFIG ..."
        mkdir -p "$(dirname "$CONFIG")"
        python3 - "$APP" "$CONFIG" <<'MIGRATE_PY' || true
import re, sys
app_path, config_path = sys.argv[1], sys.argv[2]
content = open(app_path, encoding='utf-8').read()

def grab(pattern, default=None):
    m = re.search(pattern, content, re.MULTILINE)
    return m.group(1) if m else default

api_id = grab(r'^API_ID = (\d+)')
api_hash = grab(r'^API_HASH = "([^"]*)"')
bot_token = grab(r'^BOT_TOKEN = "([^"]*)"')
target = grab(r'^DEFAULT_TARGET_CHAT_ID = (-?\d+)')
cache_gb = grab(r'^MAX_CACHE_GB = (\d+)', '10')
users_block = grab(r'ALLOWED_USERS = \{([^}]*)\}', '')
users = re.findall(r'\d+', users_block)

if (not api_id or api_id == '12345678' or not api_hash
        or api_hash == 'PUT_YOUR_API_HASH_HERE' or not bot_token
        or ':' not in bot_token or not target or not users):
    print('未检测到完整的旧配置，跳过迁移（安装时会重新询问）。')
    sys.exit(0)

import json
config = {
    'API_ID': int(api_id),
    'API_HASH': api_hash,
    'BOT_TOKEN': bot_token,
    'ALLOWED_USERS': [int(u) for u in users],
    'DEFAULT_TARGET_CHAT_ID': int(target),
    'MAX_CACHE_GB': int(cache_gb),
}
with open(config_path, 'w', encoding='utf-8') as f:
    json.dump(config, f, ensure_ascii=False, indent=2)
    f.write('\n')
print('✓ 旧配置已迁移到 ' + config_path)
print('注意：v2 已取消 StringSession，个人号改为安装后运行 td_login.py 登录一次（见部署结尾提示）。')
MIGRATE_PY
        if [ -f "$CONFIG" ]; then
            chmod 600 "$CONFIG"
        fi
    fi
# <<< 修改结束
# 直接下载仓库文件（不用 git）：机器人本体、TDLib 客户端、登录工具、安装脚本、README、配置模板
for f in telegram_media_bot.py td_client.py td_login.py install_telegram_media_bot.sh README.md config.example.json; do
    curl -fsSL -o "$APP_DIR/$f" "https://raw.githubusercontent.com/bigcow666/tg-/main/$f"
done

echo "[2/10] 更新系统软件源..."
apt-get update

echo "[3/10] 安装系统依赖..."
apt-get install -y \
    python3 \
    python3-venv \
    python3-pip \
    python3-dev \
    build-essential \
    pkg-config \
    ffmpeg \
    ca-certificates \
    curl \
    wget

echo "[4/10] 创建 Python 虚拟环境..."
if [ ! -d "$VENV" ]; then
    python3 -m venv "$VENV"
fi

"$VENV/bin/python" -m pip install --upgrade pip setuptools wheel

echo "[5/10] 安装 Python 依赖..."
"$VENV/bin/pip" install --upgrade \
    pillow \
    hachoir \
    aiohttp \
    "tdjson==1.8.72" \
    "yt-dlp[default,curl-cffi]"

# m3u8 下载器 N_m3u8DL-RE：自己解析播放列表，缺 TARGETDURATION 的
# 不规范列表 yt-dlp 下不了、它能下。装到程序目录，重跑脚本即升级；
# 下载失败不中断安装（机器人会自动回退 yt-dlp）。
echo "安装 N_m3u8DL-RE（m3u8 下载）..."
NRE_VERSION="v0.6.0-beta"
NRE_DATE="20260629"
case "$(uname -m)" in
    x86_64)        NRE_ARCH="linux-x64" ;;
    aarch64|arm64) NRE_ARCH="linux-arm64" ;;
    *)             NRE_ARCH="" ;;
esac
if [ -n "$NRE_ARCH" ]; then
    if curl -fsSL "https://github.com/nilaoda/N_m3u8DL-RE/releases/download/${NRE_VERSION}/N_m3u8DL-RE_${NRE_VERSION}_${NRE_ARCH}_${NRE_DATE}.tar.gz" \
        | tar -xz -C "$APP_DIR" N_m3u8DL-RE; then
        chmod +x "$APP_DIR/N_m3u8DL-RE"
        echo "✓ N_m3u8DL-RE ${NRE_VERSION}（${NRE_ARCH}）已安装"
    else
        echo "⚠️  N_m3u8DL-RE 下载失败，m3u8 将回退 yt-dlp 下载（重跑本脚本可重试）"
    fi
else
    echo "⚠️  未知架构 $(uname -m)，跳过 N_m3u8DL-RE，m3u8 将回退 yt-dlp 下载"
fi

echo "[6/10] 检查环境..."
"$VENV/bin/python" - <<'PY'
import sys
import PIL
import hachoir
import aiohttp
import yt_dlp
import curl_cffi
import importlib.metadata

print("Python   :", sys.version.split()[0])
print("tdjson   :", importlib.metadata.version("tdjson"))
print("Pillow   :", PIL.__version__)
print("hachoir  : OK")
print("aiohttp  :", aiohttp.__version__)
print("yt-dlp   :", yt_dlp.version.__version__)
print("curl-cffi:", curl_cffi.__version__)
PY

ffmpeg -version | head -n 1
ffprobe -version | head -n 1
curl --version | head -n 1
if [ -x "$APP_DIR/N_m3u8DL-RE" ]; then
    echo "N_m3u8DL-RE: $("$APP_DIR/N_m3u8DL-RE" --version 2>/dev/null | head -n 1)"
else
    echo "N_m3u8DL-RE: 未安装（m3u8 回退 yt-dlp）"
fi

echo "[7/10] 交互式配置机器人参数..."
# 管道运行（curl | bash）时 stdin 是脚本本身，下面每个 read 都单独
# 从 /dev/tty 读键盘；不能给整个 shell 做 exec 重定向——shell 还要
# 继续从管道读脚本后半段，重定向会让它等着用户输入脚本内容。
SKIP_CONFIG=0
if [ -f "$CONFIG" ]; then
    echo "检测到已有配置文件 $CONFIG，沿用现有配置，跳过参数输入。"
    SKIP_CONFIG=1
else
echo ""
echo "=========================================="
echo "请输入必填参数（所有项都必须填写）"
echo "=========================================="
echo ""

# API_ID 验证
while true; do
    read -p "API_ID (Telegram 开发者平台, 数字): " API_ID < /dev/tty
    if [[ -z "$API_ID" ]]; then
        echo "❌ API_ID 不能为空，请重新输入"
        continue
    fi
    if ! [[ "$API_ID" =~ ^[0-9]+$ ]]; then
        echo "❌ API_ID 必须是数字，请重新输入"
        continue
    fi
    break
done

# API_HASH 验证
while true; do
    read -p "API_HASH (32个字符的十六进制): " API_HASH < /dev/tty
    if [[ -z "$API_HASH" ]]; then
        echo "❌ API_HASH 不能为空，请重新输入"
        continue
    fi
    if ! [[ "$API_HASH" =~ ^[0-9a-fA-F]{32}$ ]]; then
        echo "❌ API_HASH 格式错误，必须是32个十六进制字符，请重新输入"
        continue
    fi
    break
done

# BOT_TOKEN 验证
while true; do
    read -p "BOT_TOKEN (@BotFather 获取): " BOT_TOKEN < /dev/tty
    if [[ -z "$BOT_TOKEN" ]]; then
        echo "❌ BOT_TOKEN 不能为空，请重新输入"
        continue
    fi
    if ! [[ "$BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]]; then
        echo "❌ BOT_TOKEN 格式错误，应为: 数字:字母数字_-"
        continue
    fi
    break
done

# 所有者 Telegram ID 验证（防止滥用）
while true; do
    read -p "所有者 Telegram ID (必须是数字，会自动加入授权名单): " OWNER_ID < /dev/tty
    if [[ -z "$OWNER_ID" ]]; then
        echo "❌ 所有者 ID 不能为空，请重新输入"
        continue
    fi
    if ! [[ "$OWNER_ID" =~ ^[0-9]+$ ]]; then
        echo "❌ 所有者 ID 必须是数字，请重新输入"
        continue
    fi
    break
done

# ALLOWED_USERS 验证
while true; do
    read -p "其他授权账号 User ID (没有其他人就再填一遍自己的，多个用逗号分隔): " ALLOWED_USERS_INPUT < /dev/tty
    if [[ -z "$ALLOWED_USERS_INPUT" ]]; then
        echo "❌ 授权账号不能为空，请至少输入一个，请重新输入"
        continue
    fi
    # 验证格式：只能是数字和逗号
    if ! [[ "$ALLOWED_USERS_INPUT" =~ ^[0-9,]+$ ]]; then
        echo "❌ 授权账号格式错误，只能包含数字和逗号，请重新输入"
        continue
    fi
    break
done

# 目标频道 ID 验证
while true; do
    read -p "目标频道 ID (例如: -1001234567890): " TARGET_CHAT_ID < /dev/tty
    if [[ -z "$TARGET_CHAT_ID" ]]; then
        echo "❌ 目标频道 ID 不能为空，请重新输入"
        continue
    fi
    if ! [[ "$TARGET_CHAT_ID" =~ ^-?[0-9]+$ ]]; then
        echo "❌ 目标频道 ID 必须是数字，请重新输入"
        continue
    fi
    break
done

# MAX_CACHE_GB 验证（允许空值，使用默认值）
read -p "缓存大小限制 (GB, 默认10): " MAX_CACHE_GB < /dev/tty
MAX_CACHE_GB=${MAX_CACHE_GB:-10}
if ! [[ "$MAX_CACHE_GB" =~ ^[0-9]+$ ]]; then
    echo "⚠️  缓存大小格式错误，使用默认值 10GB"
    MAX_CACHE_GB=10
fi
fi

echo ""
echo "[8/10] 写入配置文件..."

if [ "$SKIP_CONFIG" = "1" ]; then
    echo "✓ 沿用已有配置文件 $CONFIG，未修改"
    # v2 已取消 StringSession：旧配置里若残留相关键，清掉并明确提示
    "$VENV/bin/python" - "$CONFIG" <<'CLEAN_PY' || true
import json, sys
path = sys.argv[1]
with open(path, encoding='utf-8') as f:
    cfg = json.load(f)
removed = [k for k in ('ENABLE_USER_LOGIN', 'USER_SESSION_STRING') if k in cfg]
for k in removed:
    del cfg[k]
if removed:
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write('\n')
    print('注意：v2 已取消 StringSession，已从旧配置移除 ' + ', '.join(removed) +
          '；个人号改为运行 td_login.py 登录一次（见部署结尾提示）。')
CLEAN_PY
else
    # >>> 修改开始：配置写入 /etc 下独立的 config.json，不再修改机器人代码
    mkdir -p "$(dirname "$CONFIG")"
    "$VENV/bin/python" << PYSCRIPT
import json

users_str = "$ALLOWED_USERS_INPUT"
users = [int(u.strip()) for u in users_str.split(',') if u.strip()]
# 所有者自动加入授权名单并去重（授权里重复填了也不会出现两遍）
users = list(dict.fromkeys([$OWNER_ID] + users))
print('授权名单（含所有者）:', users)

config = {
    'API_ID': $API_ID,
    'API_HASH': "$API_HASH",
    'BOT_TOKEN': "$BOT_TOKEN",
    'ALLOWED_USERS': users,
    'DEFAULT_TARGET_CHAT_ID': $TARGET_CHAT_ID,
    'MAX_CACHE_GB': $MAX_CACHE_GB,
}

with open('$CONFIG', 'w', encoding='utf-8') as f:
    json.dump(config, f, ensure_ascii=False, indent=2)
    f.write('\n')

print('✓ 配置已写入 $CONFIG')
PYSCRIPT
    chmod 600 "$CONFIG"
    # <<< 修改结束
fi

echo "[9/10] 检查机器人代码..."
"$VENV/bin/python" -m py_compile "$APP"
"$VENV/bin/python" -m py_compile "$APP_DIR/td_client.py"
"$VENV/bin/python" -m py_compile "$APP_DIR/td_login.py"
if [ -f "$CONFIG" ]; then
    "$VENV/bin/python" -m json.tool "$CONFIG" > /dev/null
fi
echo "✓ Python 语法检查：OK"

echo "[10/10] 创建 systemd 服务..."
cat > "$SERVICE" <<EOF
[Unit]
Description=Telegram Media Transfer Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
ExecStart=$VENV/bin/python -u $APP
Restart=always
RestartSec=5
KillSignal=SIGINT
TimeoutStopSec=30
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable tg-media-bot
systemctl restart tg-media-bot
sleep 3

echo ""
echo "=========================================="
echo " ✅ 部署完成！"
echo "=========================================="
echo ""
echo "📋 配置信息："
echo "  安装目录: $APP_DIR"
if [ "$SKIP_CONFIG" = "1" ]; then
echo "  配置文件: $CONFIG（沿用已有，未修改）"
else
echo "  所有者ID: $OWNER_ID"
echo "  API_ID: $API_ID"
echo "  API_HASH: ${API_HASH:0:16}..."
echo "  BOT_TOKEN: ${BOT_TOKEN:0:20}..."
echo "  授权账号: 见配置文件（已自动合并所有者并去重）"
echo "  目标频道ID: $TARGET_CHAT_ID"
echo "  缓存限制: ${MAX_CACHE_GB} GB"
fi
echo ""
echo "🚀 常用命令："
echo "  查看状态: systemctl status tg-media-bot"
echo "  实时日志: journalctl -u tg-media-bot -f"
echo "  重启服务: systemctl restart tg-media-bot"
echo ""

systemctl --no-pager --full status tg-media-bot

echo ""
echo "⏳ 检查 TDLib 状态..."
MAIN_PID=$(systemctl show -p MainPID --value tg-media-bot)
TD_BOT_OK=0; TD_USER_OK=0; TD_USER_NOLOGIN=0
for i in $(seq 1 10); do
    TD_LOGS=$(journalctl _PID="$MAIN_PID" --no-pager 2>/dev/null | grep "TDLib" || true)
    echo "$TD_LOGS" | grep -q "TDLib(bot) 已就绪" && TD_BOT_OK=1
    echo "$TD_LOGS" | grep -q "TDLib(user) 已就绪" && TD_USER_OK=1
    echo "$TD_LOGS" | grep -q "个人号 TDLib 未登录" && TD_USER_NOLOGIN=1
    if [ "$TD_BOT_OK" = "1" ] && { [ "$TD_USER_OK" = "1" ] || [ "$TD_USER_NOLOGIN" = "1" ]; }; then
        break
    fi
    sleep 2
done

echo ""
echo "🚀 TDLib 状态："
if [ "$TD_BOT_OK" = "1" ]; then
    echo "  机器人号：✅ 已就绪"
else
    echo "  机器人号：⚠️ 未就绪（详情查日志：journalctl -u tg-media-bot | grep TDLib）"
fi
if [ "$TD_USER_OK" = "1" ]; then
    echo "  个人号：✅ 已就绪"
elif [ "$TD_USER_NOLOGIN" = "1" ]; then
    echo "  个人号：⚠️ 未登录。个人号用于评论区、-r 强制下载与 /range 区间转发，"
    echo "  首次使用前先停服务、运行一次下面这条命令登录（手机号+验证码），再启动服务："
    echo "    systemctl stop tg-media-bot"
    echo "    /root/tg_media_bot/venv/bin/python /root/tg_media_bot/td_login.py"
    echo "    systemctl start tg-media-bot"
else
    echo "  个人号：未启用（被其他进程占用或启动未就绪，详情查日志）"
fi
