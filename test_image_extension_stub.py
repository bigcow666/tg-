"""jpg 无扩展名修复桩测（两棵树通用，AST 抽真实函数跑，不 import 主程序）。

四例：
  1. 照片无名 -> 补 .jpg；
  2. document 型 image/* 无后缀名 -> 按 mime 补 .jpg/.png/.webp/.gif；
  3. kinds 丢失（长度不符整组置 None 后）上传嗅探文件头 -> 按照片发；
  4. 老缓存无后缀命中 -> 改名 + manifest output_files/kinds 同步；
  5. .gif 上传带 DocumentAttributeAnimated 真 animation 可播放，
     非 gif 不误标（仅现行 tg-bot 树，v2 走 TDLib animation）。
运行：python3 test_image_extension_stub.py
"""
import ast
import asyncio
import json
import logging
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).parent
SRC = (HERE / "telegram_media_bot.py").read_text(encoding="utf-8")
IS_V2 = "def msg_kind(" in SRC

WANTED = {
    "_image_ext_from_mime", "sniff_image_extension",
    "ensure_image_extension", "_migrate_cached_image_extensions",
    "_manifest_path", "_read_manifest", "_write_manifest",
    "_valid_cached_files", "msg_image_extension",
    "_build_upload_content", "_gif_dimensions",
    "_build_document_attributes",
}
tree = ast.parse(SRC)
nodes = []
for node in tree.body:
    if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in
            ("_IMAGE_MIME_EXT", "CACHE_MANIFEST") for t in node.targets):
        nodes.append(node)
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
            and node.name in WANTED:
        nodes.append(node)
assert {n.name for n in nodes if hasattr(n, "name")} >= {
    "sniff_image_extension", "ensure_image_extension",
    "msg_image_extension", "_valid_cached_files"}, "抽取函数不全"

ns = {"Path": Path, "logging": logging, "json": json, "re": re}
if IS_V2:
    ns["msg_kind"] = lambda m: {
        "messagePhoto": "photo", "messageDocument": "document",
    }.get((m.get("content") or {}).get("@type"), "unknown")
    ns["make_file_content"] = lambda kind, path, caption, **kw: {
        "@type": "inputMessage" + kind.capitalize(), "path": str(path)}
    ns["_get_video_metadata"] = None
    ns["_generate_video_thumbnail"] = None
exec(compile(ast.Module(body=nodes, type_ignores=[]),
             "telegram_media_bot.py", "exec"), ns)

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
WEBP = b"RIFF\x20\x00\x00\x00WEBP" + b"\x00" * 16
GIF = b"GIF89a" + b"\x00" * 32


def photo_msg():
    if IS_V2:
        return {"content": {"@type": "messagePhoto",
                            "photo": {"sizes": []}}}
    return SimpleNamespace(photo=object(), file=None, document=None)


def doc_msg(mime):
    if IS_V2:
        return {"content": {"@type": "messageDocument", "document": {
            "file_name": "IMG_1234", "mime_type": mime}}}
    return SimpleNamespace(
        photo=None,
        file=SimpleNamespace(name="IMG_1234", mime_type=mime),
        document=SimpleNamespace(mime_type=mime, attributes=[]))


async def main():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)

        # 例1：照片无名 -> .jpg
        ext = ns["msg_image_extension"](photo_msg())
        assert ext == ".jpg", ext
        assert f"media_42_msg42{ext}" == "media_42_msg42.jpg"
        print("例1 通过：照片无名补 .jpg")

        # 例2：document image/* 无后缀 -> 按 mime 补
        for mime, want, blob in [
                ("image/jpeg", ".jpg", JPEG), ("image/png", ".png", PNG),
                ("image/webp", ".webp", WEBP), ("image/gif", ".gif", GIF)]:
            ext = ns["msg_image_extension"](doc_msg(mime))
            assert ext == want, (mime, ext)
            f = td / f"IMG_{want[1:]}_msg7"
            f.write_bytes(blob)
            out = ns["ensure_image_extension"](f, ext)
            assert out.name == f"IMG_{want[1:]}_msg7{want}", out
            assert out.is_file() and not f.exists()
        # 非图片 document 不乱补
        assert ns["msg_image_extension"](
            doc_msg("application/pdf")) is None
        print("例2 通过：document image/* 按 mime 补后缀")

        # 例3：kinds 丢失 -> 上传嗅探文件头按照片发
        noext = td / "media_42_msg42"
        noext.write_bytes(JPEG)
        if IS_V2:
            # kinds 长度不符时 upload_media_group 整组 kinds=None，
            # 逐个 _build_upload_content(kind=None) 必须靠嗅探认出照片
            kinds = ["photo"]
            files = [noext, td / "other_msg43"]
            if len(kinds) != len(files):
                kinds = None
            assert kinds is None
            content = await ns["_build_upload_content"](
                noext, "", kind=None)
            assert content["@type"] == "inputMessagePhoto", content
            assert content["path"].endswith(".jpg"), content
            assert (td / "media_42_msg42.jpg").is_file()
            # document kind 保留 document，只补名
            docf = td / "IMG_9_msg9"
            docf.write_bytes(JPEG)
            content = await ns["_build_upload_content"](
                docf, "", kind="document")
            assert content["@type"] == "inputMessageDocument", content
            assert content["path"].endswith(".jpg"), content
        else:
            out = ns["ensure_image_extension"](noext)
            assert out.suffix == ".jpg", out
            assert out.suffix in (".jpg", ".jpeg", ".png", ".webp"), \
                "补名后须落入 upload_media_group 照片分支"
        print("例3 通过：kinds 丢失靠嗅探按照片发")

        # 例4：老缓存无后缀命中 -> 改名 + manifest 同步
        task = td / "task1"
        task.mkdir()
        old = task / "media_9_msg9"
        old.write_bytes(JPEG)
        data = {"ready": True, "peer": "-1001", "message_ids": [9],
                "output_files": ["media_9_msg9"], "kinds": [None]}
        ns["_write_manifest"](task, data)
        files = ns["_valid_cached_files"](task, data)
        assert [f.name for f in files] == ["media_9_msg9.jpg"], files
        assert files[0].is_file() and not old.exists()
        on_disk = ns["_read_manifest"](task)
        assert on_disk["output_files"] == ["media_9_msg9.jpg"], on_disk
        assert on_disk["kinds"] == ["photo"], on_disk
        # document kind 的老缓存只补名、不转类型
        task2 = td / "task2"
        task2.mkdir()
        (task2 / "IMG_5_msg5").write_bytes(PNG)
        data2 = {"ready": True, "peer": "-1001", "message_ids": [5],
                 "output_files": ["IMG_5_msg5"], "kinds": ["document"]}
        ns["_write_manifest"](task2, data2)
        files2 = ns["_valid_cached_files"](task2, data2)
        assert [f.name for f in files2] == ["IMG_5_msg5.png"], files2
        assert ns["_read_manifest"](task2)["kinds"] == ["document"]
        print("例4 通过：老缓存改名并同步 manifest")

        # 例5：.gif 带 Animated 真 animation，非 gif 不误标
        if not IS_V2:
            class _Attr:
                def __init__(self, **kw):
                    self.kw = kw

            fake_types = SimpleNamespace(
                DocumentAttributeFilename=type(
                    "DocumentAttributeFilename", (_Attr,), {}),
                DocumentAttributeAnimated=type(
                    "DocumentAttributeAnimated", (_Attr,), {}),
                DocumentAttributeImageSize=type(
                    "DocumentAttributeImageSize", (_Attr,), {}))
            gif = td / "anim_msg11.gif"
            # GIF89a + 宽 320 + 高 240（小端 uint16）
            gif.write_bytes(b"GIF89a\x40\x01\xf0\x00" + b"\x00" * 32)
            assert ns["_gif_dimensions"](gif) == (320, 240)
            attrs = ns["_build_document_attributes"](gif, fake_types)
            assert [type(a).__name__ for a in attrs] == [
                "DocumentAttributeFilename",
                "DocumentAttributeAnimated",
                "DocumentAttributeImageSize"], attrs
            assert attrs[0].kw == {"file_name": "anim_msg11.gif"}
            assert attrs[2].kw == {"w": 320, "h": 240}
            # 头损坏读不出宽高：仍标 Animated，只是不带尺寸
            bad = td / "bad_msg12.gif"
            bad.write_bytes(GIF)
            assert ns["_gif_dimensions"](bad) is None
            attrs = ns["_build_document_attributes"](bad, fake_types)
            assert [type(a).__name__ for a in attrs] == [
                "DocumentAttributeFilename",
                "DocumentAttributeAnimated"], attrs
            # 非 gif 不误标动图
            for name in ("doc_msg13.pdf", "pic_msg14.jpg"):
                attrs = ns["_build_document_attributes"](
                    td / name, fake_types)
                assert [type(a).__name__ for a in attrs] == [
                    "DocumentAttributeFilename"], (name, attrs)
            # 上传分支确实接上 helper 且 gif mime/force_file 不变
            assert "_build_document_attributes(path, types)" in SRC
            assert '".gif": "image/gif"' in SRC
            print("例5 通过：gif 带 Animated 真 animation 可播放")

    print("ALL PASS", "v2" if IS_V2 else "tg-bot")


if __name__ == "__main__":
    asyncio.run(main())
