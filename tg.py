#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
机器人管理菜单（类似 xr 脚本的交互方式）。

配置保存在 /etc/tg-media-bot/config.json（或环境变量 TG_BOT_CONFIG
指定的文件）。本脚本运行后出菜单，改完自动校验格式、写回文件，
并询问是否立即重启服务生效，不用手动编辑 JSON：

    1. 安装 / 更新（拉取并运行安装脚本；已有配置时沿用、不清空）
    2. 查看配置与服务状态
    3. 改目标频道（DEFAULT_TARGET_CHAT_ID）
    4. 改授权名单（ALLOWED_USERS）
    5. 改缓存上限（MAX_CACHE_GB）
    6. 改 BOT_TOKEN
    7. 改 API_ID / API_HASH
    8. 个人号登录 / 换号（调用 td_login.py）
    9. 重启服务
    10. 查看最近日志
    11. 卸载
    0. 退出

用法：安装后在终端输入 tg 呼出本菜单（或在程序目录运行
    ./venv/bin/python tg.py）。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SERVICE = "tg-media-bot"
# 管理脚本自身版本：四段数字，每次推送末位 +1，与机器人 VERSION 同步递增。
SCRIPT_VERSION = "1.0.0.2"
REMOTE_SCRIPT_URL = (
    "https://raw.githubusercontent.com/bigcow666/tg-/main/tg.py"
)
# 自更新走 GitHub API (缓存60秒), 不走 raw CDN (缓存300秒), 与 s.sh 同口径
REMOTE_SCRIPT_API_URL = (
    "https://api.github.com/repos/bigcow666/tg-/contents/tg.py?ref=main"
)
SELF_UPDATE_GUARD = "TG_SELF_UPDATED"


def app_dir():
    here = Path(__file__).resolve().parent
    if (here / "telegram_media_bot.py").exists():
        return here
    return Path("/root/tg_media_bot")


def installed_version(app=None):
    """读已安装 telegram_media_bot.py 的 VERSION 常量（不 import，避免副作用）。

    旧版无 VERSION 或文件不存在时返回 None，菜单显示未知/旧版无版本号。
    """
    bot_file = (app or app_dir()) / "telegram_media_bot.py"
    try:
        text = bot_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = re.search(r'^VERSION\s*=\s*["\']([\d.]+)["\']', text, re.M)
    return match.group(1) if match else None


def version_label(app=None):
    version = installed_version(app)
    return version if version else "未知（旧版无版本号）"


REMOTE_VERSION_URL = (
    "https://raw.githubusercontent.com/bigcow666/tg-/main/"
    "telegram_media_bot.py"
)
_remote_version_cache = {"checked": False, "version": None}


def parse_version(text):
    """从源码文本解析 VERSION，返回 (四段元组, 字符串) 或 None。"""
    match = re.search(r'^VERSION\s*=\s*["\']([\d.]+)["\']', text or "", re.M)
    if not match:
        return None
    parts = match.group(1).split(".")
    if not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts), match.group(1)


def remote_version(fetch=None):
    """拉 GitHub 最新 VERSION，短超时、失败静默返回 None，不阻塞菜单。

    fetch 可注入便于桩测：fetch(url, timeout) -> bytes/str。
    结果按进程缓存，菜单重绘不重复拉；快速更新后清缓存。
    """
    if fetch is None and _remote_version_cache["checked"]:
        return _remote_version_cache["version"]
    version = None
    try:
        if fetch is None:
            import urllib.request
            data = urllib.request.urlopen(
                REMOTE_VERSION_URL, timeout=3).read()
        else:
            data = fetch(REMOTE_VERSION_URL, 3)
        text = data.decode("utf-8", "ignore") if isinstance(data, bytes) else str(data)
        parsed = parse_version(text)
        version = parsed[1] if parsed else None
    except Exception:
        version = None
    if fetch is None:
        _remote_version_cache["checked"] = True
        _remote_version_cache["version"] = version
    return version


def version_status_lines(app=None, fetch=None):
    """菜单头版本行：当前/最新/有新版本或已是最新；离线检查失败不阻塞。"""
    current = installed_version(app)
    latest = remote_version(fetch=fetch)
    lines = [f"  当前版本: {current or '未知（旧版无版本号）'}"]
    if latest is None:
        lines.append("  最新版本: 检查失败（离线或网络异常，不影响使用）")
        return lines
    lines.append(f"  最新版本: {latest}")
    cur = parse_version(f'VERSION = "{current}"') if current else None
    new = parse_version(f'VERSION = "{latest}"')
    if cur is None or (new and new[0] > cur[0]):
        lines.append("  ⚠️ 有新版本可更新，选 [1] 更新")
    else:
        lines.append("  ✅ 已是最新版本")
    return lines


def config_path():
    if os.environ.get("TG_BOT_CONFIG"):
        return Path(os.environ["TG_BOT_CONFIG"])
    return Path("/etc/tg-media-bot/config.json")


def load_config(path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except PermissionError:
        raise SystemExit(f"没有权限读取 {path}，请用 root 运行本脚本。")
    except json.JSONDecodeError as e:
        raise SystemExit(f"配置文件 {path} 不是合法 JSON：{e}")


def save_config(path, cfg):
    backup = path.with_suffix(".json.bak")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    path.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def mask(value, keep=6):
    text = str(value or "")
    if len(text) <= keep:
        return text
    return text[:keep] + "…"


def show_config(cfg):
    users = cfg.get("ALLOWED_USERS") or []
    print()
    print(f"  API_ID                : {cfg.get('API_ID')}")
    print(f"  API_HASH              : {mask(cfg.get('API_HASH'))}")
    print(f"  BOT_TOKEN             : {mask(cfg.get('BOT_TOKEN'), 10)}")
    print(f"  授权名单 ALLOWED_USERS : {', '.join(str(u) for u in users)}")
    print(f"  目标频道 TARGET_CHAT   : {cfg.get('DEFAULT_TARGET_CHAT_ID')}")
    print(f"  缓存上限 MAX_CACHE_GB  : {cfg.get('MAX_CACHE_GB')}")


_tty = None


def prompt(text):
    """管道运行（curl | python3）时 stdin 是脚本本身，改从 /dev/tty 读键盘。"""
    global _tty
    try:
        if sys.stdin.isatty():
            return input(text).strip()
        if _tty is None:
            _tty = open("/dev/tty", "r", encoding="utf-8")
        print(text, end="", flush=True)
        line = _tty.readline()
        if not line:
            raise EOFError
        return line.strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise SystemExit(0)


def restart_service():
    if not shutil.which("systemctl"):
        print("未找到 systemctl，请手动重启机器人使配置生效。")
        return
    answer = prompt("立即重启服务使配置生效？[Y/n] ").lower()
    if answer in ("n", "no"):
        print("未重启，配置将在下次重启服务后生效。")
        return
    result = subprocess.run(
        ["systemctl", "restart", SERVICE],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"重启失败：{result.stderr.strip()}")
        return
    state = subprocess.run(
        ["systemctl", "is-active", SERVICE],
        capture_output=True, text=True,
    ).stdout.strip()
    print(f"服务已重启，状态：{state}")


def edit_target(cfg):
    current = cfg.get("DEFAULT_TARGET_CHAT_ID")
    value = prompt(f"目标频道 ID（当前 {current}，回车取消）: ")
    if not value:
        return False
    if not re.fullmatch(r"-?\d+", value):
        print("❌ 目标频道 ID 必须是数字（频道一般是 -100 开头）。")
        return False
    cfg["DEFAULT_TARGET_CHAT_ID"] = int(value)
    return True


def edit_users(cfg):
    current = ", ".join(str(u) for u in cfg.get("ALLOWED_USERS") or [])
    print(f"当前授权名单：{current}")
    value = prompt("新的授权名单（多个 ID 用逗号分隔，回车取消）: ")
    if not value:
        return False
    parts = [p.strip() for p in value.replace("，", ",").split(",") if p.strip()]
    if not parts or not all(p.isdigit() for p in parts):
        print("❌ 授权名单必须是数字 ID，多个用逗号分隔。")
        return False
    cfg["ALLOWED_USERS"] = list(dict.fromkeys(int(p) for p in parts))
    return True


def edit_cache(cfg):
    current = cfg.get("MAX_CACHE_GB")
    value = prompt(f"缓存上限 GB（当前 {current}，回车取消）: ")
    if not value:
        return False
    if not value.isdigit() or int(value) <= 0:
        print("❌ 缓存上限必须是正整数（GB）。")
        return False
    cfg["MAX_CACHE_GB"] = int(value)
    return True


def edit_token(cfg):
    print(f"当前 BOT_TOKEN：{mask(cfg.get('BOT_TOKEN'), 10)}")
    value = prompt("新的 BOT_TOKEN（@BotFather 获取，回车取消）: ")
    if not value:
        return False
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", value):
        print("❌ BOT_TOKEN 格式错误，应为 数字:字母数字_-。")
        return False
    cfg["BOT_TOKEN"] = value
    return True


def edit_api(cfg):
    print(f"当前 API_ID：{cfg.get('API_ID')}，API_HASH：{mask(cfg.get('API_HASH'))}")
    api_id = prompt("新的 API_ID（回车保持不变）: ")
    api_hash = prompt("新的 API_HASH（回车保持不变）: ")
    if not api_id and not api_hash:
        return False
    if api_id:
        if not api_id.isdigit():
            print("❌ API_ID 必须是数字。")
            return False
        cfg["API_ID"] = int(api_id)
    if api_hash:
        if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            print("❌ API_HASH 必须是 32 个十六进制字符。")
            return False
        cfg["API_HASH"] = api_hash
    return True


EDITORS = {
    "3": edit_target,
    "4": edit_users,
    "5": edit_cache,
    "6": edit_token,
    "7": edit_api,
}

INSTALL_URL = (
    "https://raw.githubusercontent.com/bigcow666/tg-/main/"
    "install_telegram_media_bot.sh"
)


def service_state():
    if not shutil.which("systemctl"):
        return "未知（无 systemctl）"
    state = subprocess.run(
        ["systemctl", "is-active", SERVICE],
        capture_output=True, text=True,
    ).stdout.strip()
    return state or "未知"


def pause_return():
    prompt("\n按回车返回主菜单...")


def view_status(cfg):
    print(f"  机器人版本            : {version_label()}")
    print(f"  服务状态              : {service_state()}")
    show_config(cfg)


def run_td_login():
    script = app_dir() / "td_login.py"
    if not script.exists():
        print(f"❌ 找不到 {script}，请先运行安装脚本。")
        return
    venv_python = app_dir() / "venv" / "bin" / "python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    tty = open("/dev/tty", "r") if not sys.stdin.isatty() else None
    subprocess.run([python, str(script)], stdin=tty)


def restart_now():
    if not shutil.which("systemctl"):
        print("未找到 systemctl，请手动重启机器人。")
        return
    result = subprocess.run(
        ["systemctl", "restart", SERVICE],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"重启失败：{result.stderr.strip()}")
        return
    print(f"服务已重启，状态：{service_state()}")


def view_logs():
    if not shutil.which("journalctl"):
        print("未找到 journalctl。")
        return
    subprocess.run(
        ["journalctl", "-u", SERVICE, "-n", "50", "--no-pager"])


PROGRAM_FILES = (
    "telegram_media_bot.py", "td_client.py", "td_login.py", "tg.py",
    "config.example.json",
)


# 依赖自检：模块名 -> pip 包名。快速更新时逐个 import 检查，
# 缺哪个装哪个，不用跑完整安装。
DEPENDENCY_CHECKS = (
    ("PIL", "pillow"),
    ("hachoir", "hachoir"),
    ("aiohttp", "aiohttp"),
    ("tdjson", "tdjson==1.8.72"),
    ("yt_dlp", "yt-dlp[default,curl-cffi]"),
    ("curl_cffi", "curl-cffi"),
    ("Cryptodome", "pycryptodomex"),
)


def ensure_dependencies(python):
    missing = []
    for module, package in DEPENDENCY_CHECKS:
        result = subprocess.run(
            [python, "-c", f"import {module}"],
            capture_output=True)
        if result.returncode != 0:
            missing.append(package)
    if not missing:
        return
    print(f">>> 检测到缺失依赖，正在安装：{', '.join(missing)}")
    pip = str(Path(python).with_name("pip"))
    result = subprocess.run(
        [pip, "install", "--quiet", *missing],
        capture_output=True, text=True)
    if result.returncode != 0:
        print(f"⚠️ 依赖安装失败，请跑一次完整安装：{result.stderr.strip()[-300:]}")


def fast_update():
    """已安装时快速更新：只拉程序文件 + 重启，不走 apt/pip 全程。
    配置、登录、缓存不动；依赖有新增时再跑完整安装。"""
    import urllib.request
    app = app_dir()
    old_version = version_label(app)
    print(f">>> 当前版本：{old_version}，正在拉取最新程序文件...")
    for name in PROGRAM_FILES:
        url = f"https://raw.githubusercontent.com/bigcow666/tg-/main/{name}"
        try:
            data = urllib.request.urlopen(url, timeout=30).read()
        except Exception as e:
            print(f"❌ 下载 {name} 失败：{e}，已中止更新。")
            return
        (app / name).write_bytes(data)
        print(f"  ✓ {name}")
    venv_python = app / "venv" / "bin" / "python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    ensure_dependencies(python)
    check = subprocess.run(
        [python, "-m", "py_compile",
         str(app / "telegram_media_bot.py"),
         str(app / "td_client.py"),
         str(app / "td_login.py"),
         str(app / "tg.py")],
        capture_output=True, text=True)
    if check.returncode != 0:
        print(f"❌ 新程序语法检查失败，未重启：{check.stderr.strip()}")
        return
    shortcut = Path("/usr/local/bin/tg")
    try:
        shutil.copy2(app / "tg.py", shortcut)
        shortcut.chmod(0o755)
    except OSError:
        pass
    restart_now()
    _remote_version_cache["checked"] = False
    _remote_version_cache["version"] = None
    print(f"✅ 更新完成：{old_version} → {version_label(app)}（配置沿用，未清空）。")


def install_bot(installed):
    if installed:
        print("--------------------------------------------------")
        print(f"  当前版本：{version_label()}")
        print("  [1] 快速更新（只拉程序文件、补缺失依赖，几秒）")
        print("  [2] 完整安装（apt/pip 全升级，几分钟，配置沿用）")
        print("  [0] 取消，返回主菜单")
        print("--------------------------------------------------")
        choice = prompt("请输入序号 [0-2] (直接回车默认 [1]): ") or "1"
        if choice == "0":
            print("已取消操作。")
            return
        if choice == "1":
            fast_update()
            return
        if choice != "2":
            print("❌ 无效输入，已取消操作。")
            return
    print(">>> 正在拉取并运行安装脚本...")
    subprocess.run(
        f"curl -fsSL {INSTALL_URL} | bash", shell=True)


def uninstall_bot(path):
    print("--------------------------------------------------")
    print("  [1] 卸载程序，保留配置与登录状态（重装可直接沿用）")
    print("  [2] 彻底卸载，程序、配置、缓存、登录状态全部删除")
    print("  [0] 取消卸载，返回主菜单")
    print("--------------------------------------------------")
    choice = prompt("请输入序号 [0-2] (直接回车默认 [1]): ") or "1"
    if choice == "0":
        print("已取消卸载。")
        return
    if choice not in ("1", "2"):
        print("❌ 无效输入，已取消卸载。")
        return
    app = app_dir()
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "stop", SERVICE],
                       capture_output=True)
        subprocess.run(["systemctl", "disable", SERVICE],
                       capture_output=True)
        unit = Path(f"/etc/systemd/system/{SERVICE}.service")
        unit.unlink(missing_ok=True)
        subprocess.run(["systemctl", "daemon-reload"],
                       capture_output=True)
    # 只删安装脚本装进来的东西（程序文件 + venv），不碰系统包；
    # 彻底卸载再加机器人自己的数据（配置/登录/缓存/队列），
    # 程序目录里其他无关文件一律保留，目录空了才删目录本身。
    for name in ("telegram_media_bot.py", "td_client.py",
                 "td_login.py", "tg.py", "tg_config.py", "README.md",
                 "config.example.json", "install_telegram_media_bot.sh"):
        (app / name).unlink(missing_ok=True)
    shutil.rmtree(app / "venv", ignore_errors=True)
    shutil.rmtree(app / "__pycache__", ignore_errors=True)
    if choice == "2":
        shutil.rmtree(path.parent, ignore_errors=True)
        for name in ("tdlib", "cache", "tasks"):
            shutil.rmtree(app / name, ignore_errors=True)
        for name in ("bot.lock", "bot.log", "bot_users.json"):
            (app / name).unlink(missing_ok=True)
        try:
            app.rmdir()
        except OSError:
            pass
        print("✅ 已彻底卸载，程序及保存的配置与登录状态已全部删除。")
    else:
        print("✅ 程序已卸载，配置与登录状态已保留，下次重装可直接沿用。")
    print("💡 快捷命令 tg 仍保留，输入 tg 打开菜单选 [1] 即可重装；")
    print("   如需一并删除请执行: rm -f /usr/local/bin/tg")
    raise SystemExit(0)


def _atomic_write(path, data):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o755)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def self_update(fetch=None, self_path=None, argv=None, environ=None,
                exec_fn=None, app=None):
    """每次输入 tg 先自查最新管理脚本，与 s.sh 同口径。

    GitHub API 优先、raw 兜底；只认版本号：远端更高才原子替换自身+
    同步快捷命令并重执行，等于只同步快捷命令，低于是缓存旧版不替换。
    离线/超时/远程不合法静默用旧版。重执行带 TG_SELF_UPDATED=1 防循环。
    app 可注入便于桩测（程序目录副本同步目标）。
    """
    environ = os.environ if environ is None else environ
    if environ.get(SELF_UPDATE_GUARD) == "1":
        return False
    self_path = Path(self_path) if self_path else Path(__file__).resolve()
    if not self_path.is_file():
        return False
    try:
        local = self_path.read_bytes()
    except OSError:
        return False
    try:
        if fetch is None:
            import time
            import urllib.request
            req = urllib.request.Request(
                REMOTE_SCRIPT_API_URL,
                headers={"Accept": "application/vnd.github.raw+json",
                         "Cache-Control": "no-cache",
                         "User-Agent": "tg-self-update"})
            try:
                data = urllib.request.urlopen(req, timeout=8).read()
            except Exception:
                url = f"{REMOTE_SCRIPT_URL}?x={int(time.time())}"
                data = urllib.request.urlopen(url, timeout=8).read()
        else:
            data = fetch(REMOTE_SCRIPT_API_URL, 8)
    except Exception:
        return False
    if isinstance(data, str):
        data = data.encode("utf-8")
    if not data:
        return False
    text = data.decode("utf-8", "ignore")
    if "def main(" not in text or "tg-media-bot" not in text:
        return False
    try:
        compile(text, "tg.py", "exec")
    except SyntaxError:
        return False
    remote = re.search(r'^SCRIPT_VERSION\s*=\s*["\']([\d.]+)["\']',
                       text, re.M)
    local_v = re.search(rb'^SCRIPT_VERSION\s*=\s*["\']([\d.]+)["\']',
                        local, re.M)
    def tup(v):
        return tuple(int(p) for p in v.split(".")) if v else None
    remote_v = tup(remote.group(1)) if remote else None
    cur_v = tup(local_v.group(1).decode()) if local_v else None
    if (remote_v or (0,)) < (cur_v or (0,)):
        print(f"远端拉到旧版 v{remote.group(1) if remote else '?'} "
              f"(缓存未刷新), 当前 v{SCRIPT_VERSION} 继续")
        return False
    shortcut = Path(environ.get("TG_SHORTCUT_PATH", "/usr/local/bin/tg"))
    if (remote_v or (0,)) == (cur_v or (0,)):
        try:
            if shortcut.resolve() != self_path.resolve() and (
                    not shortcut.exists()
                    or shortcut.read_bytes() != local):
                _atomic_write(shortcut, local)
        except OSError:
            pass
        return False
    print(f"脚本已自更新到 v{remote.group(1) if remote else '?'}")
    try:
        _atomic_write(self_path, data)
        for other in (shortcut, (app or app_dir()) / "tg.py"):
            try:
                if other.resolve() != self_path.resolve() and (
                        not other.exists() or other.read_bytes() != data):
                    _atomic_write(other, data)
            except OSError:
                pass
    except OSError:
        return False
    env = dict(environ)
    env[SELF_UPDATE_GUARD] = "1"
    args = [sys.executable, str(self_path)] + list(
        sys.argv[1:] if argv is None else argv)
    if exec_fn is not None:
        exec_fn(sys.executable, args, env)
        return True
    os.execve(sys.executable, args, env)
    return True


def ensure_shortcut():
    """菜单打开时同步 tg 快捷命令：缺了补上，旧了刷新到当前版本，
    保证输入 tg 打开的和刚拉取的 tg.py 是同一版。"""
    shortcut = Path(os.environ.get("TG_SHORTCUT_PATH", "/usr/local/bin/tg"))
    try:
        source = Path(__file__).resolve()
        if source.is_file() and source != shortcut:
            data = source.read_bytes()
        elif source == shortcut:
            return
        else:
            import time
            import urllib.request
            url = ("https://raw.githubusercontent.com/bigcow666/tg-"
                   f"/main/tg.py?x={int(time.time())}")
            data = urllib.request.urlopen(url, timeout=15).read()
        if shortcut.exists() and shortcut.read_bytes() == data:
            return
        shortcut.write_bytes(data)
        shortcut.chmod(0o755)
    except Exception:
        pass


def main():
    self_update()
    ensure_shortcut()
    path = config_path()
    cfg = load_config(path)
    while True:
        cfg = load_config(path)
        installed = cfg is not None
        subprocess.run(["clear"], check=False)
        print("==================================================")
        print(f"          tg媒体转发机器人 管理菜单 v{SCRIPT_VERSION}")
        print("  GitHub  : https://github.com/bigcow666/tg-")
        for line in version_status_lines():
            print(line)
        print("  快捷命令: 随时在终端输入 tg 呼出本菜单")
        if installed:
            print(f"  服务状态: {service_state()}    目标频道: {cfg.get('DEFAULT_TARGET_CHAT_ID')}")
        else:
            print("  服务状态: 未安装（请选择 [1] 安装）")
        print("==================================================")
        if installed:
            print("  1.  更新（沿用已有配置，不清空）")
        else:
            print("  1.  安装")
        print("  2.  查看配置与服务状态")
        print("  3.  改目标频道")
        print("  4.  改授权名单")
        print("  5.  改缓存上限")
        print("  6.  改 BOT_TOKEN")
        print("  7.  改 API_ID / API_HASH")
        print("  8.  个人号登录 / 换号")
        print("  9.  重启服务")
        print("  10. 查看最近日志")
        print("  11. 卸载")
        print("  0.  退出")
        print("==================================================")
        choice = prompt("请输入序号 [0-11]: ")
        if choice == "0":
            return
        if choice == "1":
            install_bot(installed)
        elif choice == "11":
            uninstall_bot(path)
        elif not installed:
            print("❌ 未检测到已安装的配置，请先执行 [1] 安装。")
            continue
        elif choice == "2":
            view_status(cfg)
        elif choice in EDITORS:
            if EDITORS[choice](cfg):
                save_config(path, cfg)
                print("✓ 配置已保存（原文件备份为 config.json.bak）。")
                show_config(cfg)
                restart_service()
            else:
                continue
        elif choice == "8":
            run_td_login()
        elif choice == "9":
            restart_now()
        elif choice == "10":
            view_logs()
        else:
            print("❌ 无效输入，请输入 0-11。")
            continue
        pause_return()


if __name__ == "__main__":
    main()
