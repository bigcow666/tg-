"""版本号桩测：单一 VERSION 常量，启动日志//start/状态/队列都显示同一版本。

运行：python3 test_version_stub.py
"""
import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

TMP = Path(tempfile.mkdtemp(prefix="tg-version-stub-"))
CONFIG_PATH = TMP / "config.json"
CONFIG_PATH.write_text(json.dumps({
    "API_ID": 12345, "API_HASH": "a" * 32, "BOT_TOKEN": "123456:ABC",
    "ALLOWED_USERS": [777], "DEFAULT_TARGET_CHAT_ID": -100222,
    "MAX_CACHE_GB": 30,
}), encoding="utf-8")
os.environ["TG_BOT_CONFIG"] = str(CONFIG_PATH)

import telegram_media_bot as bot


class FakeEvent:
    sender_id = 777

    def __init__(self):
        self.replies = []

    async def reply(self, text, link_preview=False):
        self.replies.append(text)
        return text


async def main():
    # 单一常量，四段数字（末位每次推送 +1，如 1.0.0.1 -> 1.0.0.2）
    assert re.fullmatch(r"\d+\.\d+\.\d+\.\d+", bot.VERSION), bot.VERSION
    src = (HERE / "telegram_media_bot.py").read_text(encoding="utf-8")
    assert len(re.findall(r"^VERSION\s*=", src, re.M)) == 1, "VERSION 只能定义一次"

    # 队列总状态显示版本
    q = bot.queue_status_text()
    assert f"版本：{bot.VERSION}" in q, q

    # /start 显示版本
    ev = FakeEvent()
    await bot.start_handler(ev)
    assert ev.replies and f"版本：{bot.VERSION}" in ev.replies[0], ev.replies

    # /status 显示版本
    ev = FakeEvent()
    await bot.status_handler(ev)
    assert ev.replies and f"版本：{bot.VERSION}" in ev.replies[0], ev.replies

    # 启动日志两处都带版本（源码断言，避免真启动 TDLib）
    assert 'Starting Telegram media transfer bot (TDLib) v%s' in src
    assert 'Bot started: @%s (v%s)' in src

    # SSH 菜单 tg.py：读已安装 VERSION 显示，旧版无版本号回退未知
    import tg
    assert tg.installed_version(HERE) == bot.VERSION
    assert tg.version_label(HERE) == bot.VERSION
    old = TMP / "oldbot"
    old.mkdir()
    (old / "telegram_media_bot.py").write_text("# old, no VERSION\n", encoding="utf-8")
    assert tg.installed_version(old) is None
    assert "未知" in tg.version_label(old) and "旧版无版本号" in tg.version_label(old)
    assert tg.installed_version(TMP / "missing") is None
    tg_src = (HERE / "tg.py").read_text(encoding="utf-8")
    assert "version_status_lines()" in tg_src, "菜单头显示当前/最新版本"
    assert "更新完成：{old_version} → {version_label(app)}" in tg_src, "快速更新后显示新版本"

    # 远程新版本检查：mock fetch，有新版/已最新/离线失败不阻塞
    def fetch_new(url, timeout):
        assert timeout == 3 and "telegram_media_bot.py" in url
        return b'VERSION = "9.0.0.9"\n'
    lines = tg.version_status_lines(HERE, fetch=fetch_new)
    assert any(bot.VERSION in l for l in lines), lines
    assert any("9.0.0.9" in l for l in lines), lines
    assert any("有新版本可更新" in l for l in lines), lines

    def fetch_same(url, timeout):
        return f'VERSION = "{bot.VERSION}"\n'.encode()
    lines = tg.version_status_lines(HERE, fetch=fetch_same)
    assert any("已是最新版本" in l for l in lines), lines

    def fetch_offline(url, timeout):
        raise OSError("offline")
    lines = tg.version_status_lines(HERE, fetch=fetch_offline)
    assert any("检查失败" in l for l in lines), lines

    # 旧版无版本号 + 远程有版 = 有新版本
    lines = tg.version_status_lines(old, fetch=fetch_same)
    assert any("未知" in l for l in lines), lines
    assert any("有新版本可更新" in l for l in lines), lines


    # 自更新 (s.sh 同口径): 远端更高替换+重执行, 等于只同步, 更低/离线继续旧版
    script = TMP / "tg"
    local_src = '#!/usr/bin/env python3\nSCRIPT_VERSION = "1.0.0.1"\n# tg-media-bot\ndef main(): pass\n'
    script.write_text(local_src, encoding="utf-8")
    shortcut = TMP / "shortcut-tg"
    env = {"TG_SHORTCUT_PATH": str(shortcut)}
    new_src = local_src.replace("1.0.0.1", "1.0.0.2")
    calls = []
    ok = tg.self_update(fetch=lambda url, timeout: new_src.encode(),
                        self_path=script, argv=["x"], environ=dict(env),
                        exec_fn=lambda *a: calls.append(a), app=TMP)
    assert ok and script.read_text() == new_src, "远端更高应原子替换自身"
    assert shortcut.read_text() == new_src, "快捷命令同步新版"
    assert calls and calls[0][1][-1] == "x", calls
    assert calls[0][2].get("TG_SELF_UPDATED") == "1", "防循环 guard"
    # guard 已设: 不再拉取
    ok = tg.self_update(fetch=lambda u, t: (_ for _ in ()).throw(AssertionError),
                        self_path=script, environ={"TG_SELF_UPDATED": "1"})
    assert ok is False
    # 离线: 继续旧版
    ok = tg.self_update(fetch=lambda u, t: (_ for _ in ()).throw(OSError("off")),
                        self_path=script, environ=dict(env))
    assert ok is False and script.read_text() == new_src
    # 远端更旧 (缓存): 不降级
    ok = tg.self_update(fetch=lambda u, t: local_src.encode(),
                        self_path=script, environ=dict(env),
                        exec_fn=lambda *a: calls.append(a), app=TMP)
    assert ok is False and script.read_text() == new_src
    # 版本相等: 不 exec, 只同步快捷命令
    shortcut.write_text("stale", encoding="utf-8")
    before = len(calls)
    ok = tg.self_update(fetch=lambda u, t: new_src.encode(),
                        self_path=script, environ=dict(env),
                        exec_fn=lambda *a: calls.append(a), app=TMP)
    assert ok is False and len(calls) == before
    assert shortcut.read_text() == new_src
    assert "self_update()" in tg_src and "管理菜单 v{SCRIPT_VERSION}" in tg_src
    print(f"PASS version {bot.VERSION} shown in queue/start/status/startup-log/ssh-menu")


if __name__ == "__main__":
    asyncio.run(main())
