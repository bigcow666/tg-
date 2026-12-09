#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人号 TDLib 账号工具（v2）。

机器人 v2 的两个号全部走 TDLib：机器人号用 BOT_TOKEN 自动登录；
个人号的登录状态保存在同目录的 tdlib/user 下，机器人启动时自动
复用。本脚本是个人号的账号工具，运行后出菜单：

    1. 登录        没登录时登录；已登录时显示当前账号
    2. 退出登录    走 TDLib 正规注销（服务器端也移除该设备），并清掉
                   本地登录状态
    3. 换号        先退出当前号，再登录新号
    4. 查看状态    服务是否在跑、个人号是否已登录
    0. 退出

用法（在服务器上、机器人程序所在目录）：
    ./venv/bin/python td_login.py
API_ID / API_HASH 自动从 /etc/tg-media-bot/config.json 读取
（或环境变量 TG_BOT_CONFIG 指定的配置文件）。

服务的停/启由脚本自己处理（TDLib 数据库同一时间只能被一个进程
打开）：需要打开个人号数据库时脚本会先停服务，操作完成后自动把
服务启动回来，不用手动敲 systemctl。
"""
import asyncio
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_DIR = BASE_DIR / "tdlib" / "user"
SERVICE = "tg-media-bot"

sys.path.insert(0, str(BASE_DIR))

from td_client import TdClient, TdError  # noqa: E402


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


# ------------------------------------------------------------ 服务管理

def service_exists():
    try:
        probe = subprocess.run(
            ["systemctl", "cat", f"{SERVICE}.service"],
            capture_output=True, timeout=10)
        return probe.returncode == 0
    except Exception:
        return False


def service_active():
    try:
        out = subprocess.run(
            ["systemctl", "is-active", SERVICE],
            capture_output=True, text=True, timeout=10).stdout.strip()
        return out == "active"
    except Exception:
        return False


def stop_service():
    """停掉机器人服务（打开个人号数据库前必须停）。返回之前是否在跑。"""
    was_active = service_active()
    if was_active:
        print("正在停止机器人服务...", flush=True)
        try:
            subprocess.run(["systemctl", "stop", SERVICE], timeout=60)
        except Exception as e:
            print(f"停止服务失败（{e}），请手动执行：systemctl stop {SERVICE}")
            raise
        time.sleep(1)
    return was_active


def start_service():
    try:
        subprocess.run(["systemctl", "start", SERVICE], timeout=60)
        return True
    except Exception as e:
        print(f"自动启动服务失败（{e}），请手动执行：systemctl start {SERVICE}")
        return False


def restart_and_report(expect_user_ready=True):
    """启动服务并报告就绪状态（登录/换号后用）。"""
    if not service_exists():
        print("未检测到 tg-media-bot 服务，请手动启动机器人。")
        return
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    if not start_service():
        return
    print("已自动启动 tg-media-bot 服务，正在确认运行状态...", flush=True)

    user_ready = user_gone = False
    for _ in range(15):
        time.sleep(2)
        try:
            out = subprocess.run(
                ["journalctl", "-u", SERVICE, "--since", since,
                 "--no-pager", "-o", "cat"],
                capture_output=True, text=True, timeout=10).stdout
        except Exception:
            out = ""
        if "TDLib(user) 已就绪" in out:
            user_ready = True
            break
        if "TDLib(user) 未登录" in out:
            user_gone = True
            break

    active = "active" if service_active() else "未运行"
    if expect_user_ready:
        if user_ready:
            print(f"服务状态：{active}，个人号已就绪 ✅")
        else:
            print(f"服务状态：{active}（个人号就绪状态请看机器人状态消息的 ⚡ 行）")
    else:
        if user_gone:
            print(f"服务状态：{active}，个人号未登录（机器人以降级模式运行）")
        else:
            print(f"服务状态：{active}（个人号状态请看机器人状态消息的 ⚡ 行）")


# ------------------------------------------------------------ 账号状态

def has_login():
    """本地是否有个人号登录状态（与机器人本体的判断口径一致：
    tdlib/user 下除 files 子目录外还有文件才算登录过）。"""
    try:
        return any(p.name != "files" for p in DB_DIR.iterdir())
    except OSError:
        return False


def wipe_local_login():
    shutil.rmtree(DB_DIR, ignore_errors=True)


def show_status():
    print(f"机器人服务：{'运行中' if service_active() else '未运行'}"
          f"（{'已安装' if service_exists() else '未检测到'}）")
    print(f"个人号本地状态：{'已登录' if has_login() else '未登录'}")


# ------------------------------------------------------------ 登录/退出

def _make_client(api_id, api_hash):
    return TdClient("user", DB_DIR, api_id, api_hash)


def _fill_login_callbacks(client):
    client._auth_code_cb = lambda: input("请输入收到的验证码：").strip()
    client._auth_password_cb = lambda: getpass.getpass(
        "请输入两步验证密码（输入时不显示）：")
    client._auth_name_cb = lambda: (
        input("请输入名字（新号注册才需要）：").strip(), "")


async def do_login(api_id, api_hash):
    """登录流程（无状态时调用）。成功返回 True。"""
    phone = input("请输入个人号手机号（带国家码，如 +8613...）：").strip()
    if not phone:
        print("手机号不能为空。")
        return False
    client = _make_client(api_id, api_hash)
    client._auth_phone = phone
    _fill_login_callbacks(client)
    print("正在连接 Telegram 并登录...", flush=True)
    try:
        ok = await client.start(timeout=300)
    finally:
        client.close()
    if ok:
        me = client.me or {}
        name = me.get("first_name") or ""
        print(f"✅ 登录成功（{name}，ID：{me.get('id')}）。登录状态已保存。")
        return True
    print("❌ 登录未完成：请确认手机号/验证码/密码后重试。")
    return False


async def fetch_current_account(api_id, api_hash):
    """打开现有会话读当前账号信息；没登录/读不到返回 None。"""
    client = _make_client(api_id, api_hash)
    try:
        ok = await client.start(timeout=60)
        if ok:
            return client.me or {}
        return None
    finally:
        client.close()


async def do_logout(api_id, api_hash):
    """正规退出：TDLib logOut（服务器端注销该设备）+ 清本地状态。"""
    client = _make_client(api_id, api_hash)
    try:
        ok = await client.start(timeout=60)
        if not ok:
            print("当前没有有效的登录会话，直接清理本地状态。")
            return True
        me = client.me or {}
        print(f"正在退出账号（{me.get('first_name') or ''}，"
              f"ID：{me.get('id')}）...", flush=True)
        try:
            await client.call({"@type": "logOut"}, timeout=30)
        except TdError as e:
            print(f"注销请求被拒：{e}")
            return False
        # 等 TDLib 走完注销（authorizationStateClosed 时 _closed_event 置位）
        if client._closed_event is not None:
            await asyncio.to_thread(client._closed_event.wait, 20)
        return True
    finally:
        client.close()
        wipe_local_login()


# ------------------------------------------------------------ 菜单动作

async def action_login(api_id, api_hash):
    if has_login():
        stop_service()
        try:
            me = await fetch_current_account(api_id, api_hash)
        finally:
            start_service()
        if me:
            print(f"当前已登录：{me.get('first_name') or ''}，"
                  f"ID：{me.get('id')}。要换号请用菜单 3。")
        else:
            print("本地有登录状态但会话无效，可用菜单 2 清理后重新登录。")
        return
    stop_service()
    ok = await do_login(api_id, api_hash)
    if ok:
        restart_and_report(expect_user_ready=True)
    else:
        start_service()


async def action_logout(api_id, api_hash):
    if not has_login():
        print("当前未登录，没有可退出的账号。")
        return
    confirm = input("确认退出当前个人号？退出后评论区/-r//range 将不可用，"
                    "需要重新登录。（y/N）：").strip().lower()
    if confirm != "y":
        print("已取消。")
        return
    stop_service()
    try:
        ok = await do_logout(api_id, api_hash)
    finally:
        start_service()
    if ok:
        print("✅ 已退出登录（服务器端已注销，本地状态已清除）。")
        restart_hint = service_active()
        print(f"机器人服务：{'运行中（个人号未登录，降级模式）' if restart_hint else '未运行'}")
    else:
        print("❌ 退出未完成，请重试或看服务日志。")


async def action_switch(api_id, api_hash):
    stop_service()
    if has_login():
        ok = await do_logout(api_id, api_hash)
        if not ok:
            print("旧账号退出失败，已中止换号。")
            start_service()
            return
        print("旧账号已退出，开始登录新号。")
    ok = await do_login(api_id, api_hash)
    if ok:
        restart_and_report(expect_user_ready=True)
    else:
        start_service()


async def amain():
    api_id, api_hash = load_api_config()
    print("== 个人号账号工具 ==")
    show_status()
    print()
    print("1. 登录")
    print("2. 退出登录（正规注销 + 清本地状态）")
    print("3. 换号（退出当前号并登录新号）")
    print("4. 查看状态")
    print("0. 退出")
    choice = input("请选择：").strip()
    if choice == "1":
        await action_login(api_id, api_hash)
    elif choice == "2":
        await action_logout(api_id, api_hash)
    elif choice == "3":
        await action_switch(api_id, api_hash)
    elif choice == "4":
        show_status()
    elif choice == "0":
        print("已退出。")
    else:
        print("没有这个选项。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(amain()))
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(0)
    except EOFError:
        print("\n已取消。")
        sys.exit(0)
