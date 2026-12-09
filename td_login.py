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
TDLib 数据库同一时间只能被一个进程打开；登录完再启动服务。
"""
import asyncio
import getpass
import json
import os
import sys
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
              "登录状态已保存，启动 tg-media-bot 后个人号自动生效。")
        return 0

    print("❌ 登录未完成：请确认手机号/验证码/密码后重试。")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(amain()))
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(0)
