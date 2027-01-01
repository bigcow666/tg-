"""文档型 mp4 转可播放桩测（li 2026-12-31「一会改一下」）。

口径：上传层 kind=document 且 .mp4/.m4v，ffprobe 视频 h264、
音频 aac/mp3/无、时长宽高>0 才转 video（supports_streaming）；
HEVC 等保留 document 并日志原因，不自动转码；/range 排除；
媒体组同批有转不了的 document 则整批不转，保组形态。

真文件：ffmpeg 本地生成 h264/hevc 等真 mp4，过真实
_build_upload_content / upload_media_group。TDLib 消息照真实形状：
int64 字段（id/chat_id/media_album_id/size）为字符串。
运行：python3 test_doc_mp4_playable_stub.py
"""
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

TMP = Path(tempfile.mkdtemp(prefix="tg-doc-mp4-"))
CONFIG_PATH = TMP / "config.json"
CONFIG_PATH.write_text(json.dumps({
    "API_ID": 12345, "API_HASH": "a" * 32, "BOT_TOKEN": "123456:ABC",
    "ALLOWED_USERS": [777], "DEFAULT_TARGET_CHAT_ID": -100222,
    "MAX_CACHE_GB": 30,
}), encoding="utf-8")
os.environ["TG_BOT_CONFIG"] = str(CONFIG_PATH)

import telegram_media_bot as bot  # noqa: E402

DST = -100222
LOGS = []


class _Capture(logging.Handler):
    def emit(self, record):
        LOGS.append(record.getMessage())


logging.getLogger().addHandler(_Capture())
logging.getLogger().setLevel(logging.INFO)


def gen(name, vcodec, acodec=None):
    """ffmpeg 生成 1 秒真 mp4（64x64 testsrc + 可选 sine 音频）。"""
    path = TMP / name
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10"]
    if acodec:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-shortest", "-c:a", acodec]
    cmd += ["-c:v", vcodec, "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True)
    assert path.stat().st_size > 0, path
    return path


def doc_message(generic_id, file_name, mime="application/octet-stream",
                album_id="0"):
    """真实 TDLib messageDocument 形状：int64 字段为字符串。"""
    return {
        "@type": "message",
        "id": str(generic_id << 20),
        "chat_id": "-100111",
        "media_album_id": album_id,
        "content": {
            "@type": "messageDocument",
            "document": {
                "file_name": file_name,
                "mime_type": mime,
                "document": {"@type": "file", "id": 77,
                             "size": "123456",
                             "local": {"path": "", "downloaded_size": "0"}},
            },
            "caption": {"@type": "formattedText", "text": "",
                        "entities": []},
        },
    }


class FakeTd:
    """只替发送层；内容构造走真实 _build_upload_content。"""

    def __init__(self):
        self.singles = []
        self.albums = []
        self._next = 9000

    async def ensure_chat(self, chat_id):
        return {"@type": "chat", "id": str(chat_id)}

    def _msg(self):
        self._next += 1
        return {"@type": "message", "id": str(self._next << 20),
                "chat_id": str(DST)}

    async def send_content(self, chat_id, content,
                           reply_to_message_id=None, progress_cb=None):
        self.singles.append(content)
        return self._msg()

    async def send_album(self, chat_id, contents, reply_to_message_id=None):
        self.albums.append(list(contents))
        return {"@type": "messages",
                "messages": [self._msg() for _ in contents]}

    async def wait_messages_sent(self, messages, progress_cb=None):
        return list(messages)


def types_of(contents):
    return [c.get("@type") for c in contents]


async def main():
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "需 ffmpeg/ffprobe"

    h264_aac = gen("h264_aac.mp4", "libx264", "aac")
    h264_none = gen("h264_none.mp4", "libx264")
    h264_mp3 = gen("h264_mp3.mp4", "libx264", "libmp3lame")
    h264_ac3 = gen("h264_ac3.mp4", "libx264", "ac3")
    hevc_aac = gen("hevc_aac.mp4", "libx265", "aac")
    h264_10bit = TMP / "h264_10bit.mp4"
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p10le",
                    str(h264_10bit)], check=True)
    h264_m4v = TMP / "h264.m4v"
    shutil.copyfile(h264_aac, h264_m4v)
    h264_upper = TMP / "H264.MP4"
    shutil.copyfile(h264_aac, h264_upper)
    fake_mp4 = TMP / "fake.mp4"
    fake_mp4.write_bytes(b"not a real mp4 at all" * 10)
    pdf = TMP / "note.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub\n")
    jpg = TMP / "pic.jpg"
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=red:size=64x64",
                    "-frames:v", "1", str(jpg)], check=True)

    # --- 来源 kind 照真实 TDLib 形状推导（int64 字符串）---
    m = doc_message(101, "movie.mp4")
    assert bot.msg_kind(m) == "document", bot.msg_kind(m)
    assert bot.msg_grouped_id(m) is None, bot.msg_grouped_id(m)
    m2 = doc_message(102, "movie.mp4", album_id="888123456789")
    assert bot.msg_grouped_id(m2) == 888123456789
    assert bot.msg_file_info(m)[1] == 123456

    # --- 单条：document 型 h264 mp4 转 video，可流式、时长宽高齐 ---
    for path, label in [(h264_aac, "h264+aac"), (h264_none, "h264+无音频"),
                        (h264_mp3, "h264+mp3"), (h264_m4v, ".m4v"),
                        (h264_upper, ".MP4 大写")]:
        LOGS.clear()
        c = await bot._build_upload_content(path, "cap", kind="document")
        assert c["@type"] == "inputMessageVideo", (label, c)
        v = c["video"]
        assert v["supports_streaming"] is True, (label, v)
        assert v["duration"] > 0 and v["width"] == 64 and v["height"] == 64, \
            (label, v)
        thumb = c.pop("_thumb_path", None)
        if thumb:
            Path(thumb).unlink(missing_ok=True)

    # --- 单条：不合规保留 document 并日志原因，不转码 ---
    for path, label, needle in [
            (hevc_aac, "hevc", "hevc"),
            (h264_10bit, "h264 10bit", "10bit"),
            (h264_ac3, "h264+ac3", "ac3"),
            (fake_mp4, "假 mp4", "")]:
        LOGS.clear()
        c = await bot._build_upload_content(path, "", kind="document")
        assert c["@type"] == "inputMessageDocument", (label, c)
        joined = "\n".join(LOGS)
        assert "document" in joined and path.name in joined, (label, joined)
        if needle:
            assert needle in joined, (label, joined)

    # --- 非 document kind / 非 mp4 后缀不被新逻辑改动 ---
    c = await bot._build_upload_content(pdf, "", kind="document")
    assert c["@type"] == "inputMessageDocument", c
    c = await bot._build_upload_content(h264_aac, "", kind="video")
    assert c["@type"] == "inputMessageVideo", c
    Path(c.pop("_thumb_path", "/nonexistent")).unlink(missing_ok=True)
    # kind=None 直链口径不变（后缀推断 video）
    c = await bot._build_upload_content(h264_aac, "")
    assert c["@type"] == "inputMessageVideo", c
    Path(c.pop("_thumb_path", "/nonexistent")).unlink(missing_ok=True)

    # --- 媒体组：纯 document-mp4 组整批转 video，仍成组 ---
    fake = FakeTd()
    bot.bot_td = fake
    await bot.upload_media_group(
        [h264_aac, h264_none], DST, caption="g",
        kinds=["document", "document"])
    assert len(fake.albums) == 1 and not fake.singles, (fake.albums, fake.singles)
    assert types_of(fake.albums[0]) == ["inputMessageVideo"] * 2, fake.albums

    # --- 媒体组：mp4 + 照片整批转，仍成组 ---
    fake = FakeTd()
    bot.bot_td = fake
    await bot.upload_media_group(
        [h264_aac, jpg], DST, kinds=["document", "photo"])
    assert len(fake.albums) == 1 and not fake.singles
    assert types_of(fake.albums[0]) == [
        "inputMessageVideo", "inputMessagePhoto"], fake.albums

    # --- 媒体组混排：有转不了的 document（pdf）整批不转，保组 ---
    fake = FakeTd()
    bot.bot_td = fake
    LOGS.clear()
    await bot.upload_media_group(
        [h264_aac, pdf], DST, caption="mixcap",
        kinds=["document", "document"])
    assert len(fake.albums) == 1 and not fake.singles, (fake.albums, fake.singles)
    assert types_of(fake.albums[0]) == ["inputMessageDocument"] * 2, fake.albums
    assert any("整批" in line for line in LOGS), LOGS
    # 整批不转时 caption 原样保留、转换时生成的缩略图不残留
    assert fake.albums[0][0]["caption"]["text"] == "mixcap", fake.albums
    assert not list(TMP.glob("*.thumb.jpg")), list(TMP.glob("*.thumb.jpg"))

    # --- 媒体组混排：hevc mp4 转不了，同批 h264 也不转，保组 ---
    fake = FakeTd()
    bot.bot_td = fake
    await bot.upload_media_group(
        [h264_aac, hevc_aac], DST, kinds=["document", "document"])
    assert len(fake.albums) == 1 and not fake.singles
    assert types_of(fake.albums[0]) == ["inputMessageDocument"] * 2, fake.albums

    # --- 媒体组混排：document 型 jpg 转不了，整批不转 ---
    fake = FakeTd()
    bot.bot_td = fake
    await bot.upload_media_group(
        [h264_aac, jpg], DST, kinds=["document", "document"])
    assert len(fake.albums) == 1 and not fake.singles
    assert types_of(fake.albums[0]) == ["inputMessageDocument"] * 2, fake.albums

    # --- 单条经 upload_media_group 也转（不被混排防线误伤）---
    fake = FakeTd()
    bot.bot_td = fake
    await bot.upload_media_group([h264_aac], DST, kinds=["document"])
    assert len(fake.singles) == 1 and not fake.albums
    assert fake.singles[0]["@type"] == "inputMessageVideo", fake.singles

    # --- 分批边界：11 个，第一批(9 mp4+pdf)整批不转，第二批单条照转 ---
    copies = []
    for i in range(10):
        p = TMP / f"batch{i}.mp4"
        shutil.copyfile(h264_aac, p)
        copies.append(p)
    fake = FakeTd()
    bot.bot_td = fake
    await bot.upload_media_group(
        copies[:9] + [pdf, copies[9]], DST, kinds=["document"] * 11)
    assert len(fake.albums) == 1 and len(fake.singles) == 1, \
        (fake.albums, fake.singles)
    assert types_of(fake.albums[0]) == ["inputMessageDocument"] * 10
    assert fake.singles[0]["@type"] == "inputMessageVideo", fake.singles

    # --- /range 排除：仍是 forwardMessages send_copy，不走上传转换 ---
    src = (HERE / "telegram_media_bot.py").read_text(encoding="utf-8")
    assert "send_copy=True" in src
    assert bot.VERSION == "1.0.0.2", bot.VERSION

    print("PASS doc-mp4: h264(aac/mp3/无/.m4v)转video+streaming, "
          "hevc/10bit/ac3/假mp4留document+日志, 纯组/mp4+照片整批转, "
          "混pdf/hevc/doc-jpg整批不转保组, 单条转, range排除, v1.0.0.2")


if __name__ == "__main__":
    asyncio.run(main())
