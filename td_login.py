#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人号 TDLib 一次性登录工具。

tg- 的个人号高速下载走 TDLib（官方库），需要先用本脚本把个人号
在 TDLib 里登录一次，登录状态保存在同目录的 tdlib/user 下，
之后机器人启动时自动复用，不用重复登录。

用法（在服务器上、机器人程序所在目录）：
    ./venv/bin/python td_login.py
按提示输入手机号（带国家码，如 +86...）、验证码、两步验证密码即可。
API_ID / API_HASH 自动从 /etc/tg-media-bot/config.json 读取。
"""
import getpass
import json
import os
import sys
from pathlib import Path

import tdjson

BASE_DIR = Path(__file__).resolve().parent
DB_DIR = BASE_DIR / "tdlib" / "user"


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


def main():
    api_id, api_hash = load_api_config()
    DB_DIR.mkdir(parents=True, exist_ok=True)
    (DB_DIR / "files").mkdir(parents=True, exist_ok=True)

    tdjson.td_execute(json.dumps(
        {"@type": "setLogVerbosityLevel", "new_verbosity_level": 0}).encode())
    client_id = tdjson.td_create_client_id()

    def send(obj):
        tdjson.td_send(client_id, json.dumps(obj).encode())

    def recv(timeout=2.0):
        raw = tdjson.td_receive(timeout)
        return json.loads(raw) if raw else None

    send({"@type": "getAuthorizationState", "@extra": "kick"})
    print("正在连接 Telegram...", flush=True)
    while True:
        update = recv(3.0)
        if update is None:
            continue
        utype = update.get("@type")
        if utype == "updateAuthorizationState":
            state = update["authorization_state"]["@type"]
            if state == "authorizationStateWaitTdlibParameters":
                send({
                    "@type": "setTdlibParameters",
                    "database_directory": str(DB_DIR),
                    "files_directory": str(DB_DIR / "files"),
                    "use_message_database": True,
                    "use_secret_chats": False,
                    "api_id": api_id,
                    "api_hash": api_hash,
                    "system_language_code": "zh",
                    "device_model": "tg-media-bot",
                    "application_version": "1.0",
                })
            elif state == "authorizationStateWaitEncryptionKey":
                send({"@type": "setDatabaseEncryptionKey",
                      "new_encryption_key": ""})
            elif state == "authorizationStateWaitPhoneNumber":
                phone = input("请输入个人号手机号（带国家码，如 +8613...）：").strip()
                send({"@type": "setAuthenticationPhoneNumber",
                      "phone_number": phone})
            elif state == "authorizationStateWaitCode":
                code = input("请输入收到的验证码：").strip()
                send({"@type": "checkAuthenticationCode", "code": code})
            elif state == "authorizationStateWaitPassword":
                pwd = getpass.getpass("请输入两步验证密码（输入时不显示）：")
                send({"@type": "checkAuthenticationPassword", "password": pwd})
            elif state == "authorizationStateWaitRegistration":
                name = input("请输入名字（新号注册才需要）：").strip()
                send({"@type": "registerUser", "first_name": name,
                      "last_name": "", "disable_notification": False})
            elif state == "authorizationStateReady":
                print("✅ 登录成功，登录状态已保存。重启 tg-media-bot 后，"
                      "个人号下载自动走 TDLib。")
                send({"@type": "close"})
                return
            elif state in ("authorizationStateClosed",
                           "authorizationStateClosing"):
                print("连接已关闭。")
                return
        elif utype == "error":
            print(f"❌ 出错：{update.get('code')} {update.get('message')}"
                  "（如是验证码/密码错误，请重新输入上面的内容）")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(0)
