"""卡死修复红测：真实 TDLib 形状（int64 字符串字段）+ 队列不变量。

运行：python3 test_stall_fix_stub.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

TMP = Path(tempfile.mkdtemp(prefix="tg-stall-stub-"))
CONFIG_PATH = TMP / "config.json"
CONFIG_PATH.write_text(json.dumps({
    "API_ID": 12345, "API_HASH": "a" * 32, "BOT_TOKEN": "123456:ABC",
    "ALLOWED_USERS": [777], "DEFAULT_TARGET_CHAT_ID": -100222,
    "MAX_CACHE_GB": 30,
}), encoding="utf-8")
os.environ["TG_BOT_CONFIG"] = str(CONFIG_PATH)

import td_client
from td_client import TdClient, TdError


def make_client():
    c = TdClient("bot", TMP / "db", 12345, "a" * 32, bot_token="x")
    c.available = True
    c._loop = asyncio.get_running_loop()
    return c


async def test_download_string_fields_complete():
    """updateFile: id/downloaded_size/size 为字符串（int64 真实形状）也必须完成。"""
    c = make_client()
    dl = TMP / "dl.bin"
    dl.write_bytes(b"x" * 1000)

    async def fake_get_message(chat_id, message_id):
        return {"content": {"@type": "messageVideo", "video": {
            "video": {"id": "77", "size": "1000"}}}}

    async def fake_call(obj, timeout=60):
        assert obj["@type"] == "downloadFile"
        assert obj["file_id"] == 77, obj
        asyncio.get_running_loop().call_later(0.05, lambda: c._dispatch({
            "@type": "updateFile",
            "file": {"id": "77", "size": "1000", "local": {
                "is_downloading_completed": True,
                "downloaded_size": "1000", "path": str(dl)}}}))
        return {"id": "77", "size": "1000", "local": {
            "is_downloading_completed": False, "downloaded_size": "0"}}

    c.get_message = fake_get_message
    c.call = fake_call
    path = await asyncio.wait_for(c.download(-100111, 5), timeout=3)
    assert path == dl, path
    print("PASS download string fields complete")


async def test_upload_stall_detected():
    """上传零进展：按缩放口径报错，不等 7200 秒。"""
    td_client.STALL_ZERO_SECONDS = 0.3
    td_client.STALL_WINDOW_SECONDS = 0.3
    td_client.STALL_POLL_SECONDS = 0.05
    c = make_client()
    deleted = []

    async def fake_call(obj, timeout=60):
        if obj["@type"] == "sendMessage":
            return {"id": str(9000 << 20), "chat_id": "-100222",
                    "sending_state": {"@type": "messageSendingStatePending"},
                    "content": {"@type": "messageVideo", "video": {
                        "video": {"id": "88", "size": "1000000"}}}}
        if obj["@type"] == "deleteMessages":
            deleted.append(obj)
            return {"@type": "ok"}
        return {"@type": "ok"}

    c.call = fake_call
    try:
        await asyncio.wait_for(
            c.send_content(-100222, {"@type": "inputMessageVideo"},
                           progress_cb=lambda *a: None),
            timeout=3)
        raise AssertionError("upload stall not detected")
    except TdError as e:
        assert "upload stalled" in (e.message or ""), e
    assert deleted, "stalled upload message not cancelled/deleted"
    print("PASS upload stall detected + cancelled")


async def test_upload_trickle_detected():
    """上传 trickle：窗口平均低于下限也算卡死（字符串 uploaded_size）。"""
    td_client.STALL_ZERO_SECONDS = 5
    td_client.STALL_WINDOW_SECONDS = 0.4
    td_client.STALL_MIN_RATE = 50 * 1024
    td_client.STALL_POLL_SECONDS = 0.05
    c = make_client()

    async def fake_call(obj, timeout=60):
        if obj["@type"] == "sendMessage":
            loop = asyncio.get_running_loop()
            for i in range(1, 20):
                loop.call_later(i * 0.1, lambda i=i: c._dispatch({
                    "@type": "updateFile",
                    "file": {"id": "88", "size": "1000000", "remote": {
                        "is_uploading_completed": False,
                        "uploaded_size": str(i * 10)}}}))
            return {"id": str(9000 << 20), "chat_id": "-100222",
                    "sending_state": {"@type": "messageSendingStatePending"},
                    "content": {"@type": "messageVideo", "video": {
                        "video": {"id": "88", "size": "1000000"}}}}
        return {"@type": "ok"}

    c.call = fake_call
    try:
        await asyncio.wait_for(
            c.send_content(-100222, {"@type": "inputMessageVideo"},
                           progress_cb=lambda *a: None),
            timeout=3)
        raise AssertionError("upload trickle not detected")
    except TdError as e:
        assert "upload stalled" in (e.message or ""), e
    print("PASS upload trickle detected")


async def test_album_upload_stall_detected():
    """相册路径 wait_messages_sent 同样有上传卡死检测。"""
    td_client.STALL_ZERO_SECONDS = 0.3
    td_client.STALL_WINDOW_SECONDS = 0.3
    td_client.STALL_POLL_SECONDS = 0.05
    c = make_client()

    async def fake_call(obj, timeout=60):
        return {"@type": "ok"}

    c.call = fake_call
    msgs = [{"id": str(9000 << 20), "chat_id": "-100222",
             "sending_state": {"@type": "messageSendingStatePending"},
             "content": {"@type": "messageVideo", "video": {
                 "video": {"id": "88", "size": "1000000"}}}}]
    results = await asyncio.wait_for(
        c.wait_messages_sent(msgs, progress_cb=lambda *a: None), timeout=3)
    assert len(results) == 1 and isinstance(results[0], TdError), results
    assert "upload stalled" in (results[0].message or ""), results
    print("PASS album upload stall detected")


async def test_retryable_cap_and_worker_survives_cancel():
    """Retryable 超限进 failed；取消运行任务后 worker 继续跑新任务。"""
    import telegram_media_bot as bot

    bot.JOBS.clear(); bot.USER_JOBS.clear(); bot.FAILED_TASKS.clear()
    while not bot.JOB_QUEUE.empty():
        bot.JOB_QUEUE.get_nowait(); bot.JOB_QUEUE.task_done()
    bot.GLOBAL_STATUS_MESSAGE = None
    bot.save_persistent_queue = lambda: None
    bot.RETRYABLE_REQUEUE_DELAY = 0.05

    calls = {"retry": 0, "ok": 0}

    async def fake_run_transfer(event, link, status, cache_dir=None,
                                custom_name=None):
        if "retry" in link:
            calls["retry"] += 1
            raise bot.RetryableTransferError("network down")
        if "hang" in link:
            await asyncio.sleep(3600)
            return True
        calls["ok"] += 1
        return True

    orig = bot.run_transfer
    bot.run_transfer = fake_run_transfer
    worker = asyncio.create_task(bot.transfer_worker(1))
    try:
        job = bot.TransferJob(job_id="a" * 32, user_id=777,
                              link="https://t.me/x/1 retry", event=None)
        bot.JOBS[job.job_id] = job
        bot.USER_JOBS[777] = [job.job_id]
        await bot.JOB_QUEUE.put(job)
        for _ in range(100):
            await asyncio.sleep(0.1)
            if bot.FAILED_TASKS:
                break
        assert bot.FAILED_TASKS, f"retryable never failed: calls={calls}"
        assert calls["retry"] <= 4, calls

        hang = bot.TransferJob(job_id="b" * 32, user_id=777,
                               link="https://t.me/x/2 hang", event=None)
        bot.JOBS[hang.job_id] = hang
        bot.USER_JOBS[777] = [hang.job_id]
        await bot.JOB_QUEUE.put(hang)
        await asyncio.sleep(0.5)
        hang.cancelled = True
        hang.task.cancel()
        ok = bot.TransferJob(job_id="c" * 32, user_id=777,
                             link="https://t.me/x/3", event=None)
        bot.JOBS[ok.job_id] = ok
        bot.USER_JOBS[777].append(ok.job_id)
        await bot.JOB_QUEUE.put(ok)
        for _ in range(50):
            await asyncio.sleep(0.1)
            if calls["ok"]:
                break
        assert calls["ok"] == 1, f"worker dead after cancel: {calls}"
        assert not worker.done(), "worker exited after user cancel"
        print("PASS retryable cap -> failed; worker survives cancel")
    finally:
        bot.run_transfer = orig
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


async def test_threshold_caliber():
    t = td_client.StallTracker()
    start = t.at
    assert not t.stalled(now=start + 60), "zero progress must wait 120s"
    assert t.stalled(now=start + 120)
    print("PASS threshold caliber 120 zero / 60 trickle")


async def test_ensure_workers_revives():
    import telegram_media_bot as bot
    bot.QUEUE_WORKERS.clear()
    bot.WORKERS_STARTED = True
    bot.SHUTTING_DOWN = False
    bot.ensure_queue_workers()
    assert len(bot.QUEUE_WORKERS) == 1 and not bot.QUEUE_WORKERS[0].done()
    bot.QUEUE_WORKERS[0].cancel()
    try:
        await bot.QUEUE_WORKERS[0]
    except asyncio.CancelledError:
        pass
    bot.QUEUE_WORKERS.clear()
    print("PASS ensure_queue_workers revives dead worker")


async def main():
    saved = (td_client.STALL_ZERO_SECONDS, td_client.STALL_WINDOW_SECONDS,
             td_client.STALL_MIN_RATE, td_client.STALL_POLL_SECONDS)
    try:
        await test_threshold_caliber()
        await test_download_string_fields_complete()
        await test_upload_stall_detected()
        await test_upload_trickle_detected()
        await test_album_upload_stall_detected()
        await test_retryable_cap_and_worker_survives_cancel()
        await test_ensure_workers_revives()
    finally:
        (td_client.STALL_ZERO_SECONDS, td_client.STALL_WINDOW_SECONDS,
         td_client.STALL_MIN_RATE, td_client.STALL_POLL_SECONDS) = saved
    print("ALL STALL TESTS PASS")


if __name__ == "__main__":
    asyncio.run(main())
