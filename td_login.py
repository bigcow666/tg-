#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人号 TDLib 一次性登录工具（v2）。

机器人 v2 的两个号全部走 TDLib：机器人号用 BOT_TOKEN 自动登录；
个人号需要先用本脚本登录一次，登录状态保存在同目录的 tdlib/user
下，之后机器人启动时自动复用，不用重复登录，也不再需要 v1 的
StringSession。

用法（在服务器上、机器人程序所在目录）：
    ./venv/bin/python td_login.py
按提示输入手机号（带国家码，如 +86...）、验证码、两步验证密码即可。
API_ID / API_HASH 自动从 /etc/tg-media-bot/config.json 读取
（或环境变量 TG_BOT_CONFIG 指定的配置文件）。

注意：运行本脚本前请先停掉机器人服务（systemctl stop tg-media-bot），
TDLib 数据库同一时间只能被一个进程打开；登录成功后脚本会自动把
服务启动回来，并报告服务与个人号的就绪状态。
"""
import asyncio
import getpass
import json
import os
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_DIR = BASE_DIR / "tdlib" / "user"

sys.path.insert(0, str(BASE_DIR))

from td_client import TdClient  # noqa: E402


def load_api_config():
    candidates = []
    if os.environ.get("TG_BOT_CONFIG"):
        candidates.append(Path(os.environ["TG_BOT_CONFIG"]))
    candidates.append(Path("/etc/tg-media-bot/config.json"))
    for path in candidates:
        if path.exists():
            cfg = json.loads(path.read_text(encoding="utf-8"))
            return int(cfg["API_ID"]), str(cfg["API_HASH"])
    raise SystemExit(
        "找不到配置文件 /etc/tg-media-bot/config.json，无法读取 API_ID/API_HASH")


def restart_and_report():
    """登录成功后自动启动机器人服务，并报告服务与个人号就绪状态。"""
    try:
        probe = subprocess.run(
            ["systemctl", "cat", "tg-media-bot.service"],
            capture_output=True, timeout=10)
    except Exception:
        probe = None
    if probe is None or probe.returncode != 0:
        print("未检测到 tg-media-bot 服务，请手动启动机器人。")
        return

    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    try:
        subprocess.run(["systemctl", "start", "tg-media-bot"], timeout=60)
    except Exception as e:
        print(f"自动启动服务失败（{e}），请手动执行："
              "systemctl start tg-media-bot")
        return
    print("已自动启动 tg-media-bot 服务，正在确认运行状态...", flush=True)

    ready = False
    for _ in range(15):
        time.sleep(2)
        try:
            out = subprocess.run(
                ["journalctl", "-u", "tg-media-bot", "--since", since,
                 "--no-pager", "-o", "cat"],
                capture_output=True, text=True, timeout=10).stdout
        except Exception:
            out = ""
        if "TDLib(user) 已就绪" in out:
            ready = True
            break
        if "TDLib(user) 未登录" in out:
            break

    try:
        active = subprocess.run(
            ["systemctl", "is-active", "tg-media-bot"],
            capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        active = "未知"
    if ready:
        print(f"服务状态：{active}，个人号已就绪 ✅")
    else:
        print(f"服务状态：{active}（个人号就绪状态请看机器人状态消息的 ⚡ 行）")


async def amain():
    api_id, api_hash = load_api_config()

    phone = input("请输入个人号手机号（带国家码，如 +8613...）：").strip()
    if not phone:
        print("手机号不能为空。")
        return 1

    client = TdClient("user", DB_DIR, api_id, api_hash)
    client._auth_phone = phone
    client._auth_code_cb = lambda: input("请输入收到的验证码：").strip()
    client._auth_password_cb = lambda: getpass.getpass(
        "请输入两步验证密码（输入时不显示）：")
    client._auth_name_cb = lambda: (
        input("请输入名字（新号注册才需要）：").strip(), "")

    print("正在连接 Telegram 并登录...", flush=True)
    try:
        ok = await client.start(timeout=300)
    finally:
        client.close()

    if ok:
        me = client.me or {}
        name = me.get("first_name") or ""
        print(f"✅ 登录成功（{name}，ID：{me.get('id')}）。"
              "登录状态已保存。")
        restart_and_report()
        return 0

    print("❌ 登录未完成：请确认手机号/验证码/密码后重试。")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(amain()))
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(0)
