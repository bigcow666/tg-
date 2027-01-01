# -*- coding: utf-8 -*-
"""Telegram 媒体转存机器人 v2（全量 TDLib 版）。

两个号全部走 TDLib（官方库）：
  - 机器人号：BOT_TOKEN 自动登录，负责收命令、发消息、上传；
  - 个人号：装机时运行一次 td_login.py 登录，负责评论区读取、
    机器人读不到的源帖兜底、/range 原生转发。
个人号未登录时机器人降级为仅机器人号模式（状态消息里显示未登录），
不崩溃、不循环重启。

行为与 v1（Telethon 版）保持一致：命令、-c/-n/-r 参数、评论区规则、
持久化队列、缓存、/failed 存档、/range 限速参数均按 v1 原样移植。
消息对象统一使用 TDLib 的 JSON dict；消息 ID 对外用 Telegram 通用
编号（TDLib id >> 20），td_client 内部自动换算。
"""
import asyncio
import importlib.util
import fcntl
from dataclasses import dataclass, field
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

from td_client import (
    TdClient,
    TdError,
    content_caption,
    content_kind,
    extract_file,
    from_td_message_id,
    make_file_content,
)

# ============================================================
# 配置
# ============================================================
# 机器人版本号：四段数字，每次推送末位 +1（1.0.0.1 -> 1.0.0.2）。
# 启动日志、/start、/status、队列总状态都显示它，一眼分清当前版与新版。
VERSION = "1.0.0.2"

API_ID = 12345678
API_HASH = "PUT_YOUR_API_HASH_HERE"
BOT_TOKEN = "PUT_YOUR_BOT_TOKEN_HERE"

# 只允许这些 Telegram User ID 使用
ALLOWED_USERS = {
    123456789,
}

# 默认目标频道；用户也可以用 /target 修改自己的目标频道
DEFAULT_TARGET_CHAT_ID = -1001234567890

# 缓存总上限
MAX_CACHE_GB = 30

# 视频超过这个大小就按关键帧切分；不重新编码
SPLIT_SIZE_MB = 1900

# Album 发送失败后的处理：
# True = Album 发送失败后，逐个单独发送测试（诊断回退）
ALBUM_DIAGNOSTIC_MODE = True

# Telegram 媒体组最多 10 个媒体。
# 为了避免拉取历史消息，这里只用“精确消息 ID 查询”探测同组成员。
# 取链接消息前后各 30 个 ID，共 61 个精确 ID。
GROUP_PROBE_RADIUS = 30

# 同时运行的转存任务数量；超过这个数量的任务进入 FIFO 队列
MAX_CONCURRENT_TASKS = 1

# 独立配置文件（与代码分离，放在代码目录之外，更新代码不覆盖）。
# v2 配置键：API_ID / API_HASH / BOT_TOKEN / ALLOWED_USERS /
# DEFAULT_TARGET_CHAT_ID / MAX_CACHE_GB。
# v1 的 ENABLE_USER_LOGIN / USER_SESSION_STRING 已取消（个人号改走
# TDLib 登录），配置文件里即使还留着也会被忽略。
_CONFIG_CANDIDATES = (
    [Path(os.environ["TG_BOT_CONFIG"])] if os.environ.get("TG_BOT_CONFIG") else []
) + [Path("/etc/tg-media-bot/config.json")]
for _config_path in _CONFIG_CANDIDATES:
    if _config_path.exists():
        _bot_config = json.loads(_config_path.read_text(encoding="utf-8"))
        for _config_key in (
            "API_ID",
            "API_HASH",
            "BOT_TOKEN",
            "DEFAULT_TARGET_CHAT_ID",
            "MAX_CACHE_GB",
        ):
            if _config_key in _bot_config:
                globals()[_config_key] = _bot_config[_config_key]
        if "ALLOWED_USERS" in _bot_config:
            ALLOWED_USERS = set(_bot_config["ALLOWED_USERS"])
        del _bot_config
        break
del _config_path, _CONFIG_CANDIDATES

BASE_DIR = Path(__file__).parent.resolve()
CACHE_DIR = BASE_DIR / "cache"
CONFIG_FILE = BASE_DIR / "bot_users.json"
LOG_FILE = BASE_DIR / "bot.log"
LOCK_FILE = BASE_DIR / "bot.lock"
USER_LOCK_FILE = BASE_DIR / "user_session.lock"
TDLIB_ROOT = BASE_DIR / "tdlib"

# 缓存复用策略：
# 新任务建立时优先寻找同一源消息的完整缓存；未被连续 3 个新任务使用的缓存删除。
# MAX_CACHE_GB 只作为最后的容量保底，不作为日常清理条件。
CACHE_UNUSED_TASKS = 3
CACHE_MANIFEST = "cache_manifest.json"
CACHE_RESERVED = set()
CACHE_IN_USE = set()
CACHE_STATE_LOCK = asyncio.Lock()

# ============================================================
# 日志 / 单实例锁
# ============================================================
lock_handle = None

def setup_logging():
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s"
    )

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()

    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(formatter)

    sh = logging.StreamHandler()
    sh.setFormatter(formatter)

    root.addHandler(fh)
    root.addHandler(sh)


def acquire_single_instance():
    global lock_handle

    lock_handle = open(LOCK_FILE, "w", encoding="utf-8")

    try:
        fcntl.flock(
            lock_handle.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )
    except BlockingIOError:
        logging.error("已有一个 telegram_media_bot.py 正在运行。")
        raise SystemExit(1)

    lock_handle.write(str(os.getpid()))
    lock_handle.flush()

# 个人号单实例锁与重复占用标记：同一台机器只允许一个进程使用个人号
# TDLib 数据库（TDLib 数据库本身也是单进程打开），抢不到锁就降级。
user_lock_handle = None
USER_SESSION_LOCKED = False


def acquire_user_session_lock():
    """个人号专用锁：抢到返回 True；已被占用返回 False（降级运行）。"""
    global user_lock_handle

    user_lock_handle = open(USER_LOCK_FILE, "w", encoding="utf-8")

    try:
        fcntl.flock(
            user_lock_handle.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )
    except BlockingIOError:
        user_lock_handle.close()
        user_lock_handle = None
        return False

    user_lock_handle.write(str(os.getpid()))
    user_lock_handle.flush()
    return True

# ============================================================
# TDLib 双客户端
# ============================================================
bot_td: TdClient | None = None
user_td: TdClient | None = None


def user_available():
    """个人号 TDLib 是否可用（已登录且就绪）。"""
    return user_td is not None and user_td.available


def _td_user_has_login():
    """个人号 TDLib 是否已登录过：登录后数据库目录里会出现 td.binlog 等文件，
    只剩空的 files 子目录说明还没用 td_login.py 登录过。"""
    try:
        return any(p.name != "files" for p in (TDLIB_ROOT / "user").iterdir())
    except OSError:
        return False


def _tdlib_status_text():
    """TDLib 状态（总状态消息里显示用）。"""
    bot_text = "✅" if bot_td is not None and bot_td.available else "⏳未就绪"
    if USER_SESSION_LOCKED:
        user_text = "未启用"
    elif user_td is None or not _td_user_has_login():
        user_text = "⚠️未登录"
    elif user_td.available:
        user_text = "✅"
    else:
        user_text = "⏳未就绪"
    return f"机器人号{bot_text} / 个人号{user_text}"


async def td_flood_retry(coro_factory, attempts=3, what=""):
    """普通发送/下载遇到 FloodWait 时按 Telegram 要求等待后重试。

    /range 转发不走这里（它要求 FloodWait 立即停，见 safe_forward_batch）。
    """
    last = None
    for attempt in range(1, attempts + 1):
        try:
            return await coro_factory()
        except TdError as e:
            last = e
            if not e.is_flood or attempt >= attempts:
                raise
            wait = (e.flood_seconds() or 5) + 1
            logging.warning(
                "FloodWait（%s）：等待 %s 秒后重试 %s/%s",
                what, wait, attempt, attempts,
            )
            await asyncio.sleep(wait)
    raise last  # pragma: no cover

# ============================================================
# 消息包装（替代 Telethon 的 Message / Event 对象）
# ============================================================
class BotMessage:
    """机器人发出的一条消息（状态消息、回复消息）的轻量包装。"""

    def __init__(self, chat_id, message_id):
        self.chat_id = int(chat_id)
        self.id = int(message_id)

    async def edit(self, text, link_preview=False):
        return await bot_td.edit_text(
            self.chat_id, self.id, text,
            disable_preview=not link_preview,
        )

    async def reply(self, text, link_preview=False):
        sent = await bot_td.send_text(
            self.chat_id, text,
            reply_to_message_id=self.id,
            disable_preview=not link_preview,
        )
        return BotMessage(self.chat_id, from_td_message_id(sent.get("id", 0)))


class Event:
    """收到的一条用户消息（命令或链接），字段与 v1 的 Telethon event 对齐。"""

    def __init__(self, message, raw_text):
        self.message = message
        self.raw_text = raw_text
        self.chat_id = int(message.get("chat_id") or 0)
        self.id = from_td_message_id(message.get("id") or 0)
        sender = message.get("sender_id") or {}
        self.sender_id = int(sender.get("user_id") or 0)
        self.pattern_match = None

    async def reply(self, text, link_preview=False):
        sent = await bot_td.send_text(
            self.chat_id, text,
            reply_to_message_id=self.id,
            disable_preview=not link_preview,
        )
        return BotMessage(self.chat_id, from_td_message_id(sent.get("id", 0)))


def msg_id(message):
    return from_td_message_id(message.get("id") or 0)


def msg_kind(message):
    return content_kind(message)


def msg_has_media(message):
    return extract_file(message) is not None


def msg_grouped_id(message):
    """消息的媒体组 ID；没有组（单条发布）时返回 None。

    注意：TDLib 的 JSON 接口把 int64 字段返回成字符串，无组消息的
    media_album_id 是字符串 "0"——必须先转 int 再判 0，否则 "0" 是
    真值、会被当成组 ID，把周围无组媒体全扫成一组（2026-12-10
    真机定性：一链接误扫 33~61 条）。
    """
    try:
        gid = int(message.get("media_album_id") or 0)
    except (TypeError, ValueError):
        return None
    return gid or None


def msg_caption(message):
    return content_caption(message)


def msg_file_info(message):
    """返回 (文件名, 大小)；取不到文件名返回 (None, size)。"""
    content = message.get("content") or {}
    t = content.get("@type")
    name = None
    if t == "messageDocument":
        name = (content.get("document") or {}).get("file_name")
    elif t == "messageVideo":
        name = (content.get("video") or {}).get("file_name")
    elif t == "messageAudio":
        name = (content.get("audio") or {}).get("file_name")
    elif t == "messageAnimation":
        name = (content.get("animation") or {}).get("file_name")
    f = extract_file(message)
    size = int((f or {}).get("size") or 0)
    return name, size


def msg_is_video(message):
    if msg_kind(message) == "video":
        return True
    content = message.get("content") or {}
    if content.get("@type") == "messageDocument":
        mime = (content.get("document") or {}).get("mime_type") or ""
        return mime.lower().startswith("video/")
    return False


def msg_image_extension(message):
    """来源是图片时应补的扩展名；不是图片返回 None。

    照片（messagePhoto）本身无文件名，TG 照片是 JPEG，补 .jpg；
    document 型图片按 mime 补（jpeg/png/webp/gif），上传仍按
    document 发，只补后缀不转类型。
    """
    if msg_kind(message) == "photo":
        return ".jpg"
    content = message.get("content") or {}
    if content.get("@type") == "messageDocument":
        return _image_ext_from_mime(
            (content.get("document") or {}).get("mime_type"))
    return None


def msg_reply_count(message):
    info = message.get("interaction_info") or {}
    reply_info = info.get("reply_info") or {}
    return int(reply_info.get("reply_count") or 0)

# ============================================================
# 用户配置
# ============================================================
USERS = {}

class RetryableTransferError(Exception):
    """Telegram/network interruption: keep the job queued for retry instead of marking it failed."""


@dataclass
class TransferJob:
    job_id: str
    user_id: int
    link: str
    event: object
    created_at: float = field(default_factory=time.time)
    status: str = "排队中"
    task: asyncio.Task | None = None
    status_message: object = None
    cache_dir: str | None = None
    cancelled: bool = False
    retry_count: int = 0
    kind: str = "tg"
    custom_name: str | None = None

JOB_QUEUE = asyncio.Queue()
JOBS = {}
USER_JOBS = {}
QUEUE_WORKERS = []
MAX_RETRYABLE_REQUEUES = 3
RETRYABLE_REQUEUE_DELAY = 5
SHUTTING_DOWN = False
WORKERS_STARTED = False


def ensure_queue_workers(force=False):
    """保证队列 worker 活着：取消/清缓存/新任务后 worker 若已退出
    （误判 shutdown 等），在这里拉起，避免队列假运行无人执行
    （2026-12-30：取消旧任务后新任务排队不动）。进程关停中不拉起。
    """
    global WORKERS_STARTED
    if SHUTTING_DOWN:
        return
    if not WORKERS_STARTED and not force:
        return
    WORKERS_STARTED = True
    QUEUE_WORKERS[:] = [w for w in QUEUE_WORKERS if not w.done()]
    while len(QUEUE_WORKERS) < MAX_CONCURRENT_TASKS:
        worker_id = len(QUEUE_WORKERS) + 1
        QUEUE_WORKERS.append(asyncio.create_task(transfer_worker(worker_id)))
        logging.warning("Queue worker %s (re)started by supervisor.", worker_id)

# ============================================================
# 持久化任务队列 / 唯一总状态消息
# ============================================================
TASKS_DIR = BASE_DIR / "tasks"
TASKS_FILE = TASKS_DIR / "queue.json"
STATUS_STATE_FILE = TASKS_DIR / "status.json"

# 当前只有这一条总状态消息；新链接到来时旧消息删除，新的状态消息移动到最下面。
GLOBAL_STATUS_MESSAGE = None
GLOBAL_STATUS_CHAT_ID = None
GLOBAL_STATUS_MESSAGE_ID = None
GLOBAL_LAST_USER_MESSAGE_ID = None

# 当前这批任务的统计。任务完成后从 JOBS 移除，但统计仍保留。
BATCH_TOTAL = 0
BATCH_COMPLETED = 0
BATCH_FAILED = 0
BATCH_CANCELLED = 0
FAILED_TASKS = []
JOB_STATUS_TEXTS = {}
CURRENT_JOB_ID = ContextVar("current_job_id", default=None)
JOB_STAGES = {}


def set_job_stage(stage):
    """记录当前任务进行到的环节，失败时用它标注失败原因。"""
    job_id = CURRENT_JOB_ID.get()
    if job_id:
        JOB_STAGES[job_id] = stage


JOB_COMMENT_ERRORS = {}


def note_comment_error(text):
    """评论区出错时暂存原因，主贴成功后记入失败列表。"""
    job_id = CURRENT_JOB_ID.get()
    if job_id:
        JOB_COMMENT_ERRORS[job_id] = str(text)


FAILED_TASKS_LIMIT = 50


def append_failed_task(item):
    """记入失败存档：只保留最近 FAILED_TASKS_LIMIT 条，超了丢最旧的。"""
    FAILED_TASKS.append(item)
    overflow = len(FAILED_TASKS) - FAILED_TASKS_LIMIT
    if overflow > 0:
        del FAILED_TASKS[:overflow]


def _infer_failed_kind(item):
    """老失败记录没有 kind 字段时，按链接形态推断（与入队时的分类一致）。"""
    link = str(item.get("link") or "")
    if TG_LINK_RE.search(link):
        return "tg"
    if _media_url_suffix(link) in MEDIA_FILE_SUFFIXES:
        return "media"
    return "web"


def flush_comment_failure(user_id, link):
    """主贴已成功但评论区出过错时，把这笔评论区失败记入 FAILED_TASKS。"""
    job_id = CURRENT_JOB_ID.get()
    if not job_id:
        return
    text = JOB_COMMENT_ERRORS.pop(job_id, None)
    if not text:
        return
    job = JOBS.get(job_id)
    append_failed_task({
        "job_id": job_id,
        "user_id": int(user_id),
        "link": link,
        "error": f"评论区失败：{text}"[:300],
        "kind": "tg",
        "custom_name": job.custom_name if job else None,
    })
PERSISTENCE_LOCK = asyncio.Lock()


def ensure_task_dirs():
    TASKS_DIR.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def serialize_job(job):
    return {
        "job_id": job.job_id,
        "user_id": int(job.user_id),
        "link": job.link,
        "created_at": float(job.created_at),
        "status": job.status,
        "cache_dir": job.cache_dir,
        "cancelled": bool(job.cancelled),
        "retry_count": int(job.retry_count),
        "kind": job.kind,
        "custom_name": job.custom_name,
    }


def save_persistent_queue():
    jobs = []
    for job in JOBS.values():
        if job.status in ("排队中", "运行中") and not job.cancelled:
            jobs.append(serialize_job(job))

    data = {
        "version": 1,
        "jobs": jobs,
        "batch": {
            "total": BATCH_TOTAL,
            "completed": BATCH_COMPLETED,
            "failed": BATCH_FAILED,
            "cancelled": BATCH_CANCELLED,
        },
        "failed_tasks": FAILED_TASKS,
        "status": {
            "chat_id": GLOBAL_STATUS_CHAT_ID,
            "message_id": GLOBAL_STATUS_MESSAGE_ID,
            "last_user_message_id": GLOBAL_LAST_USER_MESSAGE_ID,
        },
    }
    atomic_write_json(TASKS_FILE, data)


def load_persistent_queue():
    global BATCH_TOTAL, BATCH_COMPLETED, BATCH_FAILED, BATCH_CANCELLED
    global FAILED_TASKS
    global GLOBAL_STATUS_CHAT_ID, GLOBAL_STATUS_MESSAGE_ID, GLOBAL_LAST_USER_MESSAGE_ID

    if not TASKS_FILE.exists():
        return []

    try:
        data = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    except Exception:
        logging.exception("Failed to load persistent task queue.")
        return []

    batch = data.get("batch") or {}
    BATCH_TOTAL = int(batch.get("total", 0) or 0)
    BATCH_COMPLETED = int(batch.get("completed", 0) or 0)
    BATCH_FAILED = int(batch.get("failed", 0) or 0)
    BATCH_CANCELLED = int(batch.get("cancelled", 0) or 0)
    FAILED_TASKS = list(data.get("failed_tasks") or [])

    status = data.get("status") or {}
    GLOBAL_STATUS_CHAT_ID = status.get("chat_id")
    GLOBAL_STATUS_MESSAGE_ID = status.get("message_id")
    GLOBAL_LAST_USER_MESSAGE_ID = status.get("last_user_message_id")

    restored = []
    seen_job_ids = set()
    for item in data.get("jobs", []):
        try:
            # 进程重启后，之前“运行中”的任务统一退回队列。
            # 原下载半成品不会被当成完整缓存；run_transfer 会重新检查 ready=True 缓存。
            status = item.get("status", "排队中")
            if status not in ("排队中", "运行中"):
                continue
            job_id = str(item["job_id"])
            if not job_id or job_id in seen_job_ids:
                continue
            link = str(item["link"]).strip()
            kind = str(item.get("kind") or "tg")
            if kind == "media":
                if not extract_media_urls(link):
                    logging.warning("Skipping invalid persisted media job: %s", link)
                    continue
            elif kind == "web":
                if not extract_web_urls(link):
                    logging.warning("Skipping invalid persisted web job: %s", link)
                    continue
            elif not parse_message_link(link):
                logging.warning("Skipping invalid persisted job link: %s", link)
                continue
            seen_job_ids.add(job_id)
            job = TransferJob(
                job_id=job_id,
                user_id=int(item["user_id"]),
                link=link,
                event=SimpleNamespace(sender_id=int(item["user_id"])),
                created_at=float(item.get("created_at", time.time())),
                status="排队中",
                cache_dir=item.get("cache_dir"),
                cancelled=False,
                retry_count=int(item.get("retry_count") or 0),
                kind=kind,
                custom_name=item.get("custom_name") or None,
            )
            restored.append(job)
        except Exception:
            logging.exception("Failed to restore one persistent job: %s", item)

    return restored


def rebuild_job_indexes(jobs):
    JOBS.clear()
    USER_JOBS.clear()
    JOB_STATUS_TEXTS.clear()
    for job in jobs:
        JOBS[job.job_id] = job
        USER_JOBS.setdefault(job.user_id, []).append(job.job_id)


def active_job_count():
    return sum(
        1 for job in JOBS.values()
        if job.status in ("运行中", "排队中") and not job.cancelled
    )


def queue_status_text():
    running = sum(1 for job in JOBS.values() if job.status == "运行中")
    queued = sum(1 for job in JOBS.values() if job.status == "排队中" and not job.cancelled)

    lines = [
        f"📋 转存任务（版本：{VERSION}）",
        "━━━━━━━━━━━━",
        f"⚡ TDLib 高速下载：{_tdlib_status_text()}",
        f"总任务：{BATCH_TOTAL}",
        f"完成：{BATCH_COMPLETED}",
        f"运行中：{running}",
        f"排队：{queued}",
    ]
    if BATCH_FAILED:
        lines.append(f"失败：{BATCH_FAILED}")
    if BATCH_CANCELLED:
        lines.append(f"取消：{BATCH_CANCELLED}")

    running_jobs = [job for job in JOBS.values() if job.status == "运行中"]
    for job in running_jobs[:MAX_CONCURRENT_TASKS]:
        detail = JOB_STATUS_TEXTS.get(job.job_id)
        # 注入快捷取消命令
        cancel_cmd = f"/cancel_{job.job_id[:8]}"
        if detail:
            detail = detail.strip()
            if len(detail) > 500:
                detail = detail[:497] + "..."
            lines.extend(["", f"▶️ [{job.job_id[:8]}] {cancel_cmd}", detail])
        else:
            link = job.link.strip().replace("\n", " ")
            if len(link) > 120:
                link = link[:117] + "..."
            lines.extend(["", f"▶️ [{job.job_id[:8]}] {cancel_cmd} {link}"])

    if queued:
        lines.extend(["", f"⏳ 还有 {queued} 个任务排队中"])

    return "\n".join(lines)


def ensure_dirs():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ensure_task_dirs()
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text("{}", encoding="utf-8")


def load_users():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_users(data):
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(CONFIG_FILE)


def is_allowed(user_id):
    return int(user_id) in ALLOWED_USERS


def get_user(user_id):
    if not is_allowed(user_id):
        raise PermissionError("User is not allowed")

    key = str(user_id)

    if key not in USERS:
        USERS[key] = {
            "target": DEFAULT_TARGET_CHAT_ID,
        }
        save_users(USERS)

    return USERS[key]

# ============================================================
# 缓存
# ============================================================
def dir_size(path):
    total = 0

    if not path.exists():
        return 0

    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass

    return total


def cache_size_gb():
    return dir_size(CACHE_DIR) / (1024 ** 3)


def safe_remove(path):
    try:
        path = Path(path)

        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def _manifest_path(task_dir):
    return Path(task_dir) / CACHE_MANIFEST


def _read_manifest(task_dir):
    path = _manifest_path(task_dir)
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logging.exception("Failed to read cache manifest: %s", path)
        return None


def _write_manifest(task_dir, data):
    path = _manifest_path(task_dir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ============================================================
# 图片扩展名（2026-12-28：jpg 有时上传成无扩展名文件）
# 只有视频有补扩展名逻辑、图片没有：TG 照片本身无文件名，落盘
# media_{id}_msg{id} 无后缀；document 型图片原名无后缀同样落盘
# 无后缀。上传分类一旦不靠来源类型（kinds 丢失/纯后缀分类），
# 就误判成无扩展名 document。修法三层：命名按来源补后缀、
# 上传无后缀嗅探文件头、老缓存命中时改名并同步 manifest。
# ============================================================
_IMAGE_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _image_ext_from_mime(mime):
    if not isinstance(mime, str):
        return None
    return _IMAGE_MIME_EXT.get(mime.strip().lower().split(";")[0].strip())


def sniff_image_extension(path):
    """读文件头魔数判图片类型，返回 .jpg/.png/.webp/.gif 或 None。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return None


def ensure_image_extension(path, ext=None):
    """无后缀/.bin 的图片文件补上扩展名并改名，返回新路径。

    ext 给定（来源类型/mime 已知）优先用它；没给就嗅探文件头。
    判不出图片或已有正常后缀时原样返回，绝不乱改名。
    目标名已被占用时不覆盖：同大小视为同一文件直接用它，
    不同大小另起 _1/_2 名。
    """
    path = Path(path)
    if path.suffix.lower() not in ("", ".bin"):
        return path
    ext = ext or sniff_image_extension(path)
    if not ext or not path.is_file():
        return path
    new_path = path.with_suffix(ext)
    if new_path == path:
        return path
    try:
        if new_path.exists():
            if new_path.stat().st_size == path.stat().st_size:
                return new_path
            for n in range(1, 100):
                cand = path.with_name(f"{path.stem}_{n}{ext}")
                if not cand.exists():
                    new_path = cand
                    break
            else:
                return path
        path.rename(new_path)
    except OSError:
        logging.exception("补图片扩展名改名失败: %s", path)
        return path
    return new_path


def _migrate_cached_image_extensions(task_dir, data, files):
    """老缓存无后缀图片改名，并同步 manifest 的 output_files/kinds。

    只在上传时改名会让 manifest 指向不存在的文件，重试命中旧
    缓存仍是无扩展名；这里命中校验通过后就地迁移并落盘清单。
    kinds 缺失/未知时按嗅探结果补 photo（gif 补 animation）；
    kinds 已是 document 的保留 document，只补后缀不转类型。
    """
    rel_files = data.get("output_files") or []
    kinds = data.get("kinds")
    changed = False
    result = []
    root = Path(task_dir).resolve()
    for index, path in enumerate(files):
        new_path = ensure_image_extension(path)
        if new_path != path:
            changed = True
            if index < len(rel_files):
                rel_files[index] = str(
                    new_path.resolve().relative_to(root))
            if isinstance(kinds, list) and index < len(kinds) \
                    and kinds[index] in (None, "", "unknown"):
                kinds[index] = (
                    "animation" if new_path.suffix.lower() == ".gif"
                    else "photo")
        result.append(new_path)
    if changed:
        data["output_files"] = rel_files
        if isinstance(kinds, list):
            data["kinds"] = kinds
        try:
            _write_manifest(task_dir, data)
        except Exception:
            logging.exception("老缓存图片改名后写 manifest 失败: %s",
                              task_dir)
    return result


def _manifest_matches(data, peer, message_id):
    if not data or not data.get("ready"):
        return False
    if str(data.get("peer")) != str(peer):
        return False
    ids = {int(x) for x in data.get("message_ids", [])}
    return int(message_id) in ids


def _valid_cached_files(task_dir, data):
    if not data or not data.get("ready"):
        return []

    rel_files = data.get("output_files", [])
    if not isinstance(rel_files, list) or not rel_files:
        return []

    result = []
    seen = set()
    root = Path(task_dir).resolve()

    for rel in rel_files:
        path = (root / str(rel)).resolve()

        # 缓存清单中同一个路径出现多次，说明不同消息可能被同名文件覆盖。
        # 这种缓存不能标记为完整，也不能拿来复用。
        if path in seen:
            logging.warning(
                "Rejecting cache with duplicate output path: task=%s file=%s",
                task_dir,
                path,
            )
            return []
        seen.add(path)

        if root not in path.parents or not path.is_file() or path.stat().st_size <= 0:
            return []
        result.append(path)

    return _migrate_cached_image_extensions(task_dir, data, result)


def find_cached_task(peer, message_id):
    if not CACHE_DIR.exists():
        return None
    for task_dir in sorted(CACHE_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not task_dir.is_dir():
            continue
        data = _read_manifest(task_dir)
        if not _manifest_matches(data, peer, message_id):
            continue
        files = _valid_cached_files(task_dir, data)
        if not files:
            continue
        return task_dir, data, files
    return None


def cleanup_unused_caches(exclude=None):
    """日常清理：只删除连续 CACHE_UNUSED_TASKS 次新任务都没有使用的完整缓存。"""
    exclude_set = {Path(x).resolve() for x in (exclude or [])}
    if not CACHE_DIR.exists():
        return 0
    removed = 0
    for p in list(CACHE_DIR.iterdir()):
        if not p.is_dir():
            continue
        rp = p.resolve()
        if rp in exclude_set or rp in {Path(x).resolve() for x in CACHE_RESERVED | CACHE_IN_USE}:
            continue
        data = _read_manifest(p)
        if not data or not data.get("ready"):
            continue
        if int(data.get("miss_count", 0)) >= CACHE_UNUSED_TASKS:
            safe_remove(p)
            removed += 1
    return removed


def note_new_cache_task(peer, message_id):
    """新任务建立时：命中缓存则保留并重置 miss_count；其他缓存 miss_count +1。"""
    matched = None
    if not CACHE_DIR.exists():
        return None
    for p in CACHE_DIR.iterdir():
        if not p.is_dir():
            continue
        data = _read_manifest(p)
        if _manifest_matches(data, peer, message_id) and _valid_cached_files(p, data):
            data["miss_count"] = 0
            data["use_count"] = int(data.get("use_count", 0))
            data["last_used"] = time.time()
            _write_manifest(p, data)
            matched = p
        elif data and data.get("ready"):
            data["miss_count"] = int(data.get("miss_count", 0)) + 1
            _write_manifest(p, data)
    # 清理必须发生在新的任务建立时；不等缓存达到上限。
    cleanup_unused_caches(exclude=[matched] if matched else None)
    return matched


def reserve_cache(task_dir):
    if task_dir:
        CACHE_RESERVED.add(str(Path(task_dir).resolve()))


def release_cache_reservation(task_dir):
    if task_dir:
        CACHE_RESERVED.discard(str(Path(task_dir).resolve()))


def mark_cache_in_use(task_dir):
    if task_dir:
        CACHE_IN_USE.add(str(Path(task_dir).resolve()))


def unmark_cache_in_use(task_dir):
    if task_dir:
        CACHE_IN_USE.discard(str(Path(task_dir).resolve()))


def cleanup_old_tasks(exclude=None):
    """手动 /clearcache：清理全部缓存；调用方已确保没有活动/排队任务。"""
    exclude = Path(exclude).resolve() if exclude else None
    if not CACHE_DIR.exists():
        return
    for p in list(CACHE_DIR.iterdir()):
        if not p.is_dir():
            continue
        if exclude and p.resolve() == exclude:
            continue
        safe_remove(p)


def ensure_cache_room(exclude=None):
    """容量只做最后保底：新任务建立时若仍超过 MAX_CACHE_GB，删除最旧且未占用的完整缓存。"""
    limit = MAX_CACHE_GB * (1024 ** 3)
    if dir_size(CACHE_DIR) <= limit:
        return True

    protected = {Path(x).resolve() for x in CACHE_RESERVED | CACHE_IN_USE}
    if exclude:
        protected.add(Path(exclude).resolve())

    candidates = []
    for p in CACHE_DIR.iterdir():
        if not p.is_dir() or p.resolve() in protected:
            continue
        data = _read_manifest(p)
        if data and data.get("ready"):
            candidates.append((float(data.get("last_used", 0)), p))

    for _, p in sorted(candidates):
        safe_remove(p)
        if dir_size(CACHE_DIR) <= limit:
            break

    return dir_size(CACHE_DIR) <= limit

# ============================================================
# Telegram 链接
# ============================================================
TG_LINK_RE = re.compile(
    r"(?:https?://)?t\.me/(?:c/)?([^/\s?]+)/(\d+)(?:\?[^\s]*)?",
    re.IGNORECASE,
)


def parse_message_link(text):
    """
    支持：

    https://t.me/channel/123
    https://t.me/c/1234567890/123
    https://t.me/channel/123?single
    """

    m = TG_LINK_RE.search(text.strip())

    if not m:
        return None

    raw_peer = m.group(1)
    message_id = int(m.group(2))

    if raw_peer.isdigit():
        # t.me/c/1234567890/123
        peer = int("-100" + raw_peer)
    else:
        peer = raw_peer.lstrip("@")

    return peer, message_id


def parse_comment_id(link):
    match = re.search(r"[?&]comment=(\d+)", link, re.IGNORECASE)
    return int(match.group(1)) if match else None

# ============================================================
# 会话解析与消息读取（TDLib）
#
# peer 可以是数字 chat_id 或用户名（字符串）。TDLib 只认数字
# chat_id，用户名先用 searchPublicChat 解析；数字 ID 先 ensure_chat
# 让 TDLib 把会话载入本地状态，避免 Chat not found。
# 解析结果按 (客户端, peer) 缓存，避免每条消息都重复查。
# ============================================================
_peer_cache = {}


async def resolve_chat_id(td, peer):
    """把 peer（用户名或数字 ID）解析成 TDLib 数字 chat_id。"""
    if isinstance(peer, int):
        key = (id(td), peer)
        if key not in _peer_cache:
            await td.ensure_chat(peer)
            _peer_cache[key] = peer
        return peer
    text = str(peer).strip()
    if text.lstrip("-").isdigit():
        # 数字字符串是 chat_id 不是用户名：TDLib 的消息对象里 chat_id
        # 就是字符串形状，误走用户名解析会直接失败（隐患，2026-12-10 审计）
        return await resolve_chat_id(td, int(text))
    key = (id(td), text)
    if key in _peer_cache:
        return _peer_cache[key]
    chat = await td.ensure_chat(0, username=text.lstrip("@"))
    chat_id = int(chat.get("id"))
    _peer_cache[key] = chat_id
    return chat_id


async def get_linked_message(peer, message_id, source_client=None):
    """只查询指定消息 ID（不拉历史），返回 TDLib message dict 或 None。"""
    td = source_client or bot_td
    try:
        chat_id = await resolve_chat_id(td, peer)
        return await td.get_message(chat_id, message_id)
    except Exception:
        return None


async def get_comment_message(channel_peer, post_id, comment_id):
    """通过个人号定位频道帖子的讨论群，再读取指定评论。

    返回 (discussion_chat_id, message)；找不到返回 (None, None)。
    """
    if not user_available():
        raise RuntimeError("评论链接需要先完成个人号登录（td_login.py）。")

    discussion_chat_id, _anchor_id = await resolve_discussion_peer(
        channel_peer, post_id)
    if not discussion_chat_id:
        return None, None
    message = await get_linked_message(
        discussion_chat_id, comment_id, source_client=user_td)
    return discussion_chat_id, message


async def resolve_discussion_peer(channel_peer, post_id, td=None):
    """解析频道帖子关联的讨论群。

    返回 (discussion_chat_id, anchor_id)：
    anchor 是帖子评论线程的根 ID（通用编号，位于讨论群会话内），
    评论都挂在它下面。找不到讨论群时返回 (None, None)；
    个人号无权访问时抛 TdError，由调用方报告原因。

    评论线程挂在媒体组的第一条上：链接指向组内任意一条时，先把
    帖子载入个人号会话，再逐个尝试同组成员，直到拿到线程为止
    （2026-12-10 真机：组内成员直接取线程回 "Message has no thread"）。
    """
    td = td or user_td
    channel_chat_id = await resolve_chat_id(td, channel_peer)

    message = None
    try:
        message = await td.get_message(channel_chat_id, post_id)
    except Exception:
        message = None

    candidate_ids = [post_id]
    if message is not None and msg_grouped_id(message):
        try:
            siblings = await get_album_messages(
                channel_peer, message, source_client=td)
            for m in siblings:
                mid = msg_id(m)
                if mid not in candidate_ids:
                    candidate_ids.append(mid)
        except Exception:
            logging.exception("Probe album for comment thread failed")
    candidate_ids.sort()

    last_error = None
    for candidate_id in candidate_ids:
        try:
            thread = await td.get_message_thread(
                channel_chat_id, candidate_id)
        except TdError as e:
            last_error = e
            continue
        discussion_chat_id = thread.get("chat_id")
        thread_root_td = thread.get("message_thread_id")
        if discussion_chat_id and thread_root_td:
            return int(discussion_chat_id), from_td_message_id(thread_root_td)
    if last_error is not None:
        raise last_error
    return None, None


def _comment_thread_error_text(e):
    """评论线程读取失败的用户文案：区分“没有线程”与“访问不了”，
    不再一律猜成个人号未加入讨论群。"""
    if "has no thread" in str(e):
        return ("💬 评论区未处理：这条帖子没有可读的评论线程"
                "（可能还没有评论，或评论未开启）。")
    return ("💬 评论区读取失败：个人号无法访问该频道的讨论群"
            "（可能个人号未加入讨论群）。\n"
            f"原因：{type(e).__name__}: {e}")


async def _resolve_target_thread(target, main_post_id):
    """目标侧分层定位：目标是带讨论群的频道时，找新主贴的评论锚点。

    返回 (discussion_chat_id, anchor_id)；目标是群组、频道无讨论群
    或定位失败时返回 None，调用方按平铺发到目标本身。
    """
    try:
        is_channel = await _is_broadcast_channel(target)
    except Exception:
        is_channel = None
    if is_channel is not True:
        return None
    for td in (bot_td, user_td):
        if td is None:
            continue
        try:
            discussion_peer, anchor_id = await resolve_discussion_peer(
                target, main_post_id, td=td)
        except Exception:
            continue
        if discussion_peer and anchor_id:
            return discussion_peer, anchor_id
    return None


def post_link_label(peer, post_id):
    """把来源帖子拼成可点的 t.me 链接，用于失败报告里标明是哪条帖子。"""
    if isinstance(peer, str) and peer:
        return f"https://t.me/{peer.lstrip('@')}/{post_id}"
    raw = str(peer)
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{post_id}"
    return f"{peer}/{post_id}"


async def fetch_thread_media(discussion_chat_id, anchor_id, td):
    """读取评论线程里的全部一级评论消息（含媒体与纯文本），按 ID 正序。

    线程历史里包含线程根消息本身（讨论群里的镜像帖），按 ID 排除。
    """
    messages = []
    from_id = 0
    while True:
        batch = await td.get_thread_history(
            discussion_chat_id, anchor_id, limit=100, from_message_id=from_id)
        if not batch:
            break
        new_items = []
        for m in batch:
            if m is None:
                continue
            mid = msg_id(m)
            if mid == anchor_id:
                continue
            new_items.append(m)
        if not new_items:
            break
        messages.extend(new_items)
        oldest = min(msg_id(m) for m in new_items)
        if len(batch) < 100 or oldest <= 1:
            break
        from_id = oldest
    messages.sort(key=msg_id)
    return messages


def group_albums(messages):
    """把按 ID 排序的消息按 media_album_id 分组：相册成员连续成一组，
    单条自成一组。返回 [ [msg, ...], ... ]。"""
    units = []
    current = []
    current_gid = None
    for m in messages:
        gid = msg_grouped_id(m)
        if gid and gid == current_gid and current:
            current.append(m)
            continue
        if current:
            units.append(current)
        current = [m]
        current_gid = gid
    if current:
        units.append(current)
    return units


async def transfer_channel_comments(channel_peer, post_id, target, status_message=None, main_post_id=None):
    """把频道帖子评论区（关联讨论群）里的全部媒体转存到目标。

    只统计帖子下的一级评论；评论本身是媒体组时整组转存。
    评论区不可读或部分失败时，通过回复状态消息把原因发给用户。
    返回 (sent_albums, total_albums)。
    """

    async def report(text):
        note_comment_error(text)
        if status_message is None:
            return
        try:
            await status_message.reply(f"🔗 {post_link_label(channel_peer, post_id)}\n{text}")
        except Exception:
            logging.exception("Failed to report comment transfer result")

    if USER_SESSION_LOCKED:
        await report(
            "💬 评论区未处理：个人号已在另一个进程中运行，本进程未重复开启，"
            "无法读取评论区媒体。帖子本身已按原流程转存。"
        )
        return 0, 0

    if not user_available():
        await report(
            "💬 评论区未处理：未启用个人号登录，无法读取评论区媒体。"
            "帖子本身已按原流程转存。"
        )
        return 0, 0

    try:
        discussion_peer, anchor_id = await resolve_discussion_peer(
            channel_peer,
            post_id,
        )
    except Exception as e:
        await report(_comment_thread_error_text(e))
        return 0, 0

    if discussion_peer is None or anchor_id is None:
        await report(
            "💬 评论区未处理：该帖子没有关联讨论群，或个人号无权访问。"
            "帖子本身已按原流程转存。"
        )
        return 0, 0

    # 收集评论区里带媒体的一级评论消息。
    try:
        thread_messages = await fetch_thread_media(
            discussion_peer, anchor_id, user_td)
    except Exception as e:
        await report(
            "💬 评论区读取失败：无法读取讨论群消息"
            "（可能个人号未加入讨论群）。\n"
            f"原因：{type(e).__name__}: {e}"
        )
        return 0, 0

    media_messages = [m for m in thread_messages if msg_has_media(m)]
    if not media_messages:
        return 0, 0

    # 展开媒体组并按消息 ID 去重（线程列表本身已按 ID 排序、成员连续）。
    albums = group_albums(media_messages)

    if not albums:
        return 0, 0

    # 评论落点按目标类型分层：目标是群组→平铺进群组；目标是频道且
    # 有讨论群→发到讨论群、挂在新主贴下面；频道无讨论群→平铺进频道。
    dest_peer = target
    dest_reply_to = None
    if main_post_id:
        layered = await _resolve_target_thread(target, main_post_id)
        if layered and layered[0]:
            dest_peer, dest_reply_to = layered

    sent = 0
    failures = []
    for members in albums:
        first_id = min(msg_id(m) for m in members)
        caption = clean_caption(next(
            (msg_caption(m) for m in members if msg_caption(m)),
            None,
        ))

        cached = find_cached_task(discussion_peer, first_id)
        if cached:
            cached_dir, cached_data, cached_files = cached
            mark_cache_in_use(cached_dir)
            try:
                cached_data["miss_count"] = 0
                cached_data["use_count"] = int(cached_data.get("use_count", 0)) + 1
                cached_data["last_used"] = time.time()
                _write_manifest(cached_dir, cached_data)
                await upload_media_group(
                    cached_files,
                    dest_peer,
                    caption=caption,
                    status_message=status_message,
                    kinds=cached_data.get("kinds")
                    or _derive_kinds_from_messages(cached_files, members),
                    reply_to=dest_reply_to,
                )
                sent += 1
            except Exception as e:
                failures.append(f"评论 {first_id}：{type(e).__name__}: {e}")
            finally:
                unmark_cache_in_use(cached_dir)
            continue

        safe_peer = str(discussion_peer).replace("-", "n")
        comment_dir = CACHE_DIR / f"task_{safe_peer}_{first_id}"
        comment_dir.mkdir(parents=True, exist_ok=True)
        mark_cache_in_use(comment_dir)
        try:
            await process_album(
                members,
                dest_peer,
                comment_dir,
                status_message=status_message,
                source_peer=discussion_peer,
                source_client=user_td,
                reply_to=dest_reply_to,
            )
            sent += 1
        except Exception as e:
            failures.append(f"评论 {first_id}：{type(e).__name__}: {e}")
        finally:
            unmark_cache_in_use(comment_dir)
            # 与主任务一致：未完整登记的缓存目录立即删除，防止半成品被复用。
            try:
                manifest = _read_manifest(comment_dir)
                if not manifest or not manifest.get("ready"):
                    safe_remove(comment_dir)
            except Exception:
                safe_remove(comment_dir)

    if failures:
        detail = "\n".join(failures[:5])
        await report(
            f"💬 评论区：共 {len(albums)} 组媒体，已转发 {sent} 组，"
            f"失败 {len(failures)} 组。\n失败原因：\n{detail}"
        )

    return sent, len(albums)


async def _is_broadcast_channel(peer, source_client=None):
    """判断 peer 是否广播频道。查不到类型时返回 None（调用方按“继续”处理）。"""
    for td in (source_client, user_td, bot_td):
        if td is None:
            continue
        try:
            chat_id = await resolve_chat_id(td, peer)
            chat = await td.get_chat(chat_id)
        except Exception:
            continue
        ctype = (chat.get("type") or {}).get("@type")
        if ctype == "chatTypeSupergroup":
            return bool(chat["type"].get("is_channel"))
        return False
    return None


async def precheck_comments(channel_peer, post_id, status_message=None, source_client=None):
    """主贴传输前先判断评论区能不能转。

    返回 "ok"（能转，主贴传完后照常转评论）、"blocked"（不能转，
    原因已立即通过状态消息告知用户）、"na"（来源不是广播频道帖子，
    没有评论区可言，静默跳过）。预检自身出意外时返回 "ok"，
    让主贴传完后的正式转存流程自行判断和报告，不误挡评论。
    """

    async def report(text):
        note_comment_error(text)
        if status_message is None:
            return
        try:
            await status_message.reply(f"🔗 {post_link_label(channel_peer, post_id)}\n{text}")
        except Exception:
            logging.exception("Failed to report comment precheck result")

    try:
        is_channel = await _is_broadcast_channel(channel_peer, source_client)
        if is_channel is not None and not is_channel:
            return "na"
    except Exception:
        logging.exception("Comment precheck failed")
        return "ok"

    if USER_SESSION_LOCKED:
        await report(
            "💬 评论区未处理：个人号已在另一个进程中运行，本进程未重复开启，"
            "无法读取评论区媒体。帖子本身照常转存。"
        )
        return "blocked"

    if not user_available():
        await report(
            "💬 评论区未处理：未启用个人号登录，无法读取评论区媒体。"
            "帖子本身照常转存。"
        )
        return "blocked"

    try:
        discussion_peer, anchor_id = await resolve_discussion_peer(
            channel_peer,
            post_id,
        )
    except Exception as e:
        await report(
            _comment_thread_error_text(e) + "\n帖子本身照常转存。")
        return "blocked"

    if discussion_peer is None or anchor_id is None:
        await report(
            "💬 评论区未处理：该帖子没有关联讨论群，或个人号无权访问。"
            "帖子本身照常转存。"
        )
        return "blocked"

    return "ok"


async def maybe_transfer_comments(channel_peer, post_id, target, status_message=None, source_client=None, main_post_id=None):
    """仅当来源是广播频道帖子时，自动转存其评论区媒体。

    任何异常都只记日志，不影响帖子本身的转存结果。
    返回 (sent_albums, total_albums)。
    """
    try:
        is_channel = await _is_broadcast_channel(channel_peer, source_client)
        if not is_channel:
            return 0, 0

        return await transfer_channel_comments(
            channel_peer,
            post_id,
            target,
            status_message=status_message,
            main_post_id=main_post_id,
        )
    except Exception:
        logging.exception("Auto comment transfer failed")
        return 0, 0


async def get_album_messages(peer, linked_message, source_client=None):
    """
    先精确获取链接消息。

    如果有 grouped_id（TDLib 的 media_album_id）：
      对链接消息 ID 前后的一小段“明确 ID”逐个查询，
      找出 media_album_id 相同的媒体。

    整个过程不调用历史消息接口。
    """

    if not linked_message:
        return []

    td = source_client or bot_td
    chat_id = await resolve_chat_id(td, peer)

    gid = msg_grouped_id(linked_message)
    if not gid:
        return [linked_message]

    start_id = msg_id(linked_message)
    begin = max(1, start_id - GROUP_PROBE_RADIUS)
    end = start_id + GROUP_PROBE_RADIUS

    candidate_ids = list(range(begin, end + 1))

    logging.info(
        "Probe album: peer=%s message_id=%s ids=%s..%s",
        peer,
        start_id,
        begin,
        end,
    )

    # 媒体组成员必须使用读取原消息的同一客户端
    messages = await td.get_messages(chat_id, candidate_ids)

    members = [
        m for m in messages
        if m
        and msg_grouped_id(m) == gid
        and msg_has_media(m)
    ]

    # 防止 Telegram/权限情况下探测不到其他成员时把原消息弄丢
    if msg_has_media(linked_message) and msg_id(linked_message) not in {
        msg_id(m) for m in members
    }:
        members.append(linked_message)

    members.sort(key=msg_id)

    logging.info(
        "Album probe detail: %s",
        [(msg_id(m), msg_grouped_id(m), msg_kind(m))
         for m in messages if m],
    )
    logging.info(
        "Album found: grouped_id=%s members=%s ids=%s",
        gid,
        len(members),
        [msg_id(m) for m in members],
    )

    return members

# ============================================================
# 进度显示
# ============================================================
STATUS_LOCKS = {}

# Telegram 状态消息编辑限速：同一条消息默认至少间隔 15 秒。
STATUS_EDIT_MIN_INTERVAL = 15.0
STATUS_EDIT_NEXT_ALLOWED = {}
STATUS_EDIT_FLOOD_UNTIL = {}
STATUS_EDIT_LAST_TEXT = {}
STATUS_EDIT_RETRY_TASKS = {}


def get_status_lock(message_id):
    lock = STATUS_LOCKS.get(message_id)
    if lock is None:
        lock = asyncio.Lock()
        STATUS_LOCKS[message_id] = lock
    return lock


def _flood_wait_seconds(e):
    """是 FloodWait 时返回应等秒数（含 2 秒缓冲），否则返回 None。"""
    if isinstance(e, TdError) and e.is_flood:
        return (e.flood_seconds() or 5) + 2
    return None


async def _scheduled_status_edit(message, message_id):
    """统一状态消息的调度器。

    规则：
      - 同一条状态消息从最近一次成功编辑开始，至少间隔 STATUS_EDIT_MIN_INTERVAL。
      - 间隔内产生的任意多次状态变化只保留最后状态。
      - 到点自动发送最后状态，不需要再等下一次进度回调。
      - Telegram 返回的 FloodWait 秒数不参与固定间隔计算；按官方秒数等待重试。
    """
    try:
        while True:
            next_allowed = STATUS_EDIT_NEXT_ALLOWED.get(message_id, 0.0)
            delay = max(0.0, next_allowed - time.monotonic())
            if delay > 0:
                await asyncio.sleep(delay)

            lock = get_status_lock(message_id)
            async with lock:
                next_allowed = STATUS_EDIT_NEXT_ALLOWED.get(message_id, 0.0)
                remaining = next_allowed - time.monotonic()
                if remaining > 0:
                    continue

                latest_text = STATUS_EDIT_LAST_TEXT.get(message_id)
                if not latest_text:
                    return

                try:
                    await message.edit(latest_text, link_preview=False)
                    STATUS_EDIT_NEXT_ALLOWED[message_id] = (
                        time.monotonic() + STATUS_EDIT_MIN_INTERVAL
                    )
                    STATUS_EDIT_FLOOD_UNTIL.pop(message_id, None)
                    return
                except Exception as e:
                    wait_seconds = _flood_wait_seconds(e)
                    if wait_seconds is not None:
                        # 乖乖听官方的话，要求等多久就等多久，外加 2 秒安全缓冲
                        STATUS_EDIT_NEXT_ALLOWED[message_id] = (
                            time.monotonic() + wait_seconds
                        )
                        logging.warning(
                            "Status message edit rate-limited: message_id=%s; "
                            "waiting for %ss; transfer continues.",
                            message_id, wait_seconds
                        )
                        continue

                    logging.warning(
                        "Status message edit failed: message_id=%s "
                        "error=%s: %s",
                        message_id,
                        type(e).__name__,
                        e,
                    )
                    return
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception(
            "Scheduled status edit failed: message_id=%s",
            message_id,
        )
    finally:
        current = asyncio.current_task()
        if STATUS_EDIT_RETRY_TASKS.get(message_id) is current:
            STATUS_EDIT_RETRY_TASKS.pop(message_id, None)


async def edit_status(message, text):
    """记录最新状态，并按整条状态消息统一节流。"""
    global GLOBAL_STATUS_MESSAGE

    if GLOBAL_STATUS_MESSAGE is not None:
        message = GLOBAL_STATUS_MESSAGE

    if not message:
        return

    message_id = getattr(message, "id", None)
    if message_id is None:
        return

    job_id = CURRENT_JOB_ID.get()
    if job_id:
        JOB_STATUS_TEXTS[job_id] = text

    rendered = queue_status_text() if GLOBAL_STATUS_MESSAGE is not None else text
    STATUS_EDIT_LAST_TEXT[message_id] = rendered

    lock = get_status_lock(message_id)
    async with lock:
        now = time.monotonic()
        next_allowed = STATUS_EDIT_NEXT_ALLOWED.get(message_id, 0.0)

        if now < next_allowed:
            # 已经有定时任务就不重复创建；后续所有更新只覆盖 LAST_TEXT。
            if message_id not in STATUS_EDIT_RETRY_TASKS:
                task = asyncio.create_task(
                    _scheduled_status_edit(message, message_id)
                )
                STATUS_EDIT_RETRY_TASKS[message_id] = task
            return

        try:
            await message.edit(rendered, link_preview=False)
            STATUS_EDIT_NEXT_ALLOWED[message_id] = (
                time.monotonic() + STATUS_EDIT_MIN_INTERVAL
            )
        except Exception as e:
            wait_seconds = _flood_wait_seconds(e)
            if wait_seconds is not None:
                # 乖乖听官方的话，要求等多久就等多久，外加 2 秒安全缓冲
                STATUS_EDIT_NEXT_ALLOWED[message_id] = (
                    time.monotonic() + wait_seconds
                )
                if message_id not in STATUS_EDIT_RETRY_TASKS:
                    task = asyncio.create_task(
                        _scheduled_status_edit(message, message_id)
                    )
                    STATUS_EDIT_RETRY_TASKS[message_id] = task
                logging.warning(
                    "Status message edit rate-limited: message_id=%s; "
                    "waiting for %ss; transfer continues.",
                    message_id, wait_seconds
                )
            else:
                logging.warning(
                    "Status message edit failed: message_id=%s "
                    "error=%s: %s",
                    message_id,
                    type(e).__name__,
                    e,
                )

def release_status_lock(message_id):
    STATUS_LOCKS.pop(message_id, None)


async def cleanup_status_message_state(message_id):
    if not message_id:
        return
    retry = STATUS_EDIT_RETRY_TASKS.pop(message_id, None)
    if retry and retry is not asyncio.current_task() and not retry.done():
        retry.cancel()
    STATUS_EDIT_FLOOD_UNTIL.pop(message_id, None)
    STATUS_EDIT_NEXT_ALLOWED.pop(message_id, None)
    STATUS_EDIT_LAST_TEXT.pop(message_id, None)
    STATUS_LOCKS.pop(message_id, None)


async def create_or_move_global_status(event=None, force_new=False):
    """保证全局只有一条总状态；新链接到来时把它移动到最新链接下面。"""
    global GLOBAL_STATUS_MESSAGE, GLOBAL_STATUS_CHAT_ID, GLOBAL_STATUS_MESSAGE_ID
    global GLOBAL_LAST_USER_MESSAGE_ID

    if event is not None:
        GLOBAL_LAST_USER_MESSAGE_ID = getattr(event, "id", None)
        GLOBAL_STATUS_CHAT_ID = int(event.chat_id or event.sender_id)

    if force_new:
        # 1. 强制清理旧消息：不依赖内存对象，直接用 ID 删除
        if GLOBAL_STATUS_CHAT_ID and GLOBAL_STATUS_MESSAGE_ID:
            try:
                await bot_td.delete_messages(
                    GLOBAL_STATUS_CHAT_ID,
                    [int(GLOBAL_STATUS_MESSAGE_ID)],
                )
            except Exception as e:
                logging.info("Old global status delete skipped: %s", e)

            await cleanup_status_message_state(GLOBAL_STATUS_MESSAGE_ID)

        # 2. 彻底清空，确保下方一定会触发新建逻辑
        GLOBAL_STATUS_MESSAGE = None
        GLOBAL_STATUS_MESSAGE_ID = None
    else:
        # 正常恢复流程：内存为空但有 ID 时，直接按 ID 继续用
        if GLOBAL_STATUS_MESSAGE is None and GLOBAL_STATUS_CHAT_ID and GLOBAL_STATUS_MESSAGE_ID:
            GLOBAL_STATUS_MESSAGE = BotMessage(
                GLOBAL_STATUS_CHAT_ID, GLOBAL_STATUS_MESSAGE_ID)

    # 3. 如果依然为空（被强杀或获取失败），在最底部发送干干净净的新消息
    if GLOBAL_STATUS_MESSAGE is None and GLOBAL_STATUS_CHAT_ID:
        reply_to = GLOBAL_LAST_USER_MESSAGE_ID if GLOBAL_LAST_USER_MESSAGE_ID else None
        sent = await bot_td.send_text(
            GLOBAL_STATUS_CHAT_ID,
            queue_status_text(),
            reply_to_message_id=reply_to,
            disable_preview=True,
        )
        GLOBAL_STATUS_MESSAGE = BotMessage(
            GLOBAL_STATUS_CHAT_ID, from_td_message_id(sent.get("id", 0)))
        GLOBAL_STATUS_MESSAGE_ID = GLOBAL_STATUS_MESSAGE.id

        # 给新消息挂上 1 秒的首发缓冲锁，保证秒回后的迅速刷新
        STATUS_EDIT_NEXT_ALLOWED[GLOBAL_STATUS_MESSAGE.id] = (
            time.monotonic() + 1.0
        )

    save_persistent_queue()
    return GLOBAL_STATUS_MESSAGE


async def refresh_global_status():
    if GLOBAL_STATUS_MESSAGE is None:
        return
    await edit_status(GLOBAL_STATUS_MESSAGE, queue_status_text())
    save_persistent_queue()


def format_bytes(value):
    value = float(value or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def progress_bar(percent, width=12):
    percent = max(0.0, min(100.0, float(percent)))
    filled = int(width * percent / 100)
    return "█" * filled + "░" * (width - filled)


def progress_text(prefix, current, total):
    if not total:
        return f"{prefix}：{format_bytes(current)}"

    percent = max(0.0, min(100.0, current * 100 / total))
    return (
        f"{prefix}：{progress_bar(percent)} "
        f"{percent:5.1f}% "
        f"({format_bytes(current)}/{format_bytes(total)})"
    )


# ============================================================
# 文件处理
# ============================================================
def file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def is_video(path):
    return Path(path).suffix.lower() in {
        ".mp4",
        ".m4v",
        ".mov",
        ".mkv",
        ".webm",
        ".avi",
        ".ts",
    }


def ensure_video_extension(message, path):
    """Telegram 判定为视频但下载结果没有扩展名时，只补 .mp4。"""
    path = Path(path)
    if not msg_is_video(message):
        return path
    if path.suffix.lower() not in ("", ".bin"):
        return path

    new_path = path.with_suffix(".mp4")
    if new_path.exists():
        new_path.unlink()
    path.rename(new_path)
    return new_path


async def ensure_video_extension_ffprobe(message, path):
    """最后一道兜底：Telegram 明确是视频时，用 FFprobe 确认无扩展名/.bin 文件是否为视频。"""
    path = Path(path)
    if not path.is_file() or not msg_is_video(message):
        return path

    if path.suffix.lower() not in ("", ".bin"):
        return path

    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()

    if proc.returncode != 0 or stdout.decode("utf-8", errors="ignore").strip() != "video":
        return path

    new_path = path.with_suffix(".mp4")
    if new_path.exists():
        new_path.unlink()
    path.rename(new_path)
    return new_path


async def split_video_ffmpeg(path, output_dir, status_message=None, file_index=1, file_total=1):
    """使用 FFmpeg stream copy 切片，并实时报告切片进度。"""
    path = Path(path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if file_size(path) <= SPLIT_SIZE_MB * 1024 * 1024:
        return [path]

    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration,bit_rate",
            "-of", "default=noprint_wrappers=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    duration = None
    bitrate = None
    for line in probe.stdout.splitlines():
        if line.startswith("duration="):
            try:
                duration = float(line.split("=", 1)[1])
            except ValueError:
                pass
        elif line.startswith("bit_rate="):
            try:
                bitrate = float(line.split("=", 1)[1])
            except ValueError:
                pass

    if not duration or not bitrate or bitrate <= 0:
        raise RuntimeError(f"无法获取 {path.name} 的 duration/bit_rate。")

    target_bytes = SPLIT_SIZE_MB * 1024 * 1024 * 0.97
    segment_seconds = max(10.0, target_bytes * 8 / bitrate)
    pattern = output_dir / f"{path.stem}.part%03d.mp4"

    if status_message:
        await edit_status(
            status_message,
            f"✂️ 正在切片 {file_index}/{file_total}\n\n"
            f"🎬 {path.name}\n"
            f"{progress_bar(0)} 0.0%\n"
            "模式：无重新编码（stream copy）"
        )

    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-progress", "pipe:1",
        "-nostats",
        "-i", str(path),
        "-map", "0",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", f"{segment_seconds:.3f}",
        "-reset_timestamps", "1",
        "-segment_format", "mp4",
        "-movflags", "+faststart",
        str(pattern),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    last_update = 0.0
    stderr_task = asyncio.create_task(proc.stderr.read())

    try:
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("out_time_ms="):
                continue

            try:
                out_time = int(line.split("=", 1)[1]) / 1_000_000.0
            except ValueError:
                continue

            percent = max(0.0, min(100.0, out_time * 100.0 / duration))
            now = time.monotonic()
            if status_message and (now - last_update >= 1.0 or percent >= 100.0):
                last_update = now
                try:
                    await edit_status(
                        status_message,
                        f"✂️ 正在切片 {file_index}/{file_total}\n\n"
                        f"🎬 {path.name}\n"
                        f"{progress_bar(percent)} {percent:5.1f}%\n"
                        "模式：无重新编码（stream copy）"
                    )
                except Exception:
                    pass

        return_code = await proc.wait()
        stderr_bytes = await stderr_task
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        if return_code != 0:
            detail = stderr_text[-1500:] if stderr_text else "无 FFmpeg 错误输出"
            raise RuntimeError(f"FFmpeg 切片失败（退出码 {return_code}）：\n{detail}")

    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if not stderr_task.done():
            stderr_task.cancel()
        raise

    parts = sorted(output_dir.glob(f"{path.stem}.part*.mp4"))
    if not parts:
        raise RuntimeError(f"FFmpeg 没有生成 {path.name} 的分片。")

    # 输出存在且非空后才删除原视频。
    for part in parts:
        if not part.is_file() or part.stat().st_size <= 0:
            raise RuntimeError(f"FFmpeg 生成了无效分片：{part.name}")

    path.unlink(missing_ok=True)

    if status_message:
        try:
            await edit_status(
                status_message,
                f"✂️ 切片完成 {file_index}/{file_total}\n"
                f"生成：{len(parts)} 个分片"
            )
        except Exception:
            pass

    return parts


def get_display_name(message, fallback=None):
    """状态显示：优先实际文件名，其次 Caption，最后兜底。"""
    name, _size = msg_file_info(message)
    if name:
        return Path(str(name)).name

    caption = msg_caption(message)
    if caption:
        caption = " ".join(str(caption).split())
        if len(caption) > 80:
            caption = caption[:77] + "..."
        return caption

    return fallback or f"媒体_{msg_id(message) if message else 'unknown'}"


# ============================================================
# 下载（TDLib）
# ============================================================
async def download_message(
    message,
    task_dir,
    status_message=None,
    index=1,
    total_files=1,
    source_client=None,
    source_peer=None,
):
    """用来源号的 TDLib 下载 message 的媒体到 task_dir。

    文件命名与 v1 一致：{原名}_msg{消息ID}{后缀}，同一消息重试可命中
    已下载完整文件直接跳过。普通 FloodWait 按 td_flood_retry 等待重试。
    """
    if not msg_has_media(message):
        return None

    td = source_client or bot_td
    chat_id = await resolve_chat_id(td, source_peer if source_peer is not None
                                    else message.get("chat_id"))
    mid = msg_id(message)
    _name, total_size = msg_file_info(message)
    identity = "👤个人号" if td is user_td else "🤖Bot"

    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)

    raw_name = _name
    raw_name = Path(str(raw_name)).name if raw_name else f"media_{mid}"
    name_path = Path(raw_name)
    if msg_is_video(message) and name_path.suffix.lower() in ("", ".bin"):
        name_path = name_path.with_suffix(".mp4")
    else:
        image_ext = msg_image_extension(message)
        if image_ext and name_path.suffix.lower() in ("", ".bin"):
            name_path = name_path.with_suffix(image_ext)

    output_name = f"{name_path.stem}_msg{mid}{name_path.suffix}"
    output_path = task_dir / output_name

    # 老版本落盘的无后缀图片：同任务重试时改名命中，不重复下载。
    if msg_image_extension(message) and not output_path.is_file():
        for legacy in (task_dir / f"{name_path.stem}_msg{mid}",
                       task_dir / f"{name_path.stem}_msg{mid}.bin"):
            if legacy.is_file():
                try:
                    legacy.rename(output_path)
                except OSError:
                    pass
                break

    if total_size and output_path.is_file() and output_path.stat().st_size == total_size:
        if status_message:
            try:
                await edit_status(
                    status_message,
                    f"⚡ 命中已下载完整文件，跳过 {index}/{total_files}\n🎬 {output_name}"
                )
            except Exception:
                pass
        await asyncio.sleep(0.5)
        return await ensure_video_extension_ffprobe(
            message,
            ensure_image_extension(
                output_path, msg_image_extension(message)))

    state = {"downloaded": 0, "total": total_size or 0}
    samples = []

    def _progress(downloaded, total):
        state["downloaded"] = downloaded
        if total:
            state["total"] = total
        now = time.monotonic()
        samples.append((now, downloaded))
        while samples and now - samples[0][0] > 5:
            samples.pop(0)

    started = time.monotonic()
    stop_watcher = asyncio.Event()

    async def _watch():
        while not stop_watcher.is_set():
            await asyncio.sleep(1.0)
            if not status_message:
                continue
            downloaded = state["downloaded"]
            total = state["total"]
            if not total:
                continue
            if len(samples) >= 2 and samples[-1][0] > samples[0][0]:
                speed = ((samples[-1][1] - samples[0][1])
                         / (samples[-1][0] - samples[0][0]))
            else:
                speed = downloaded / max(time.monotonic() - started, 0.001)
            percent = max(0.0, min(100.0, downloaded * 100 / total))
            remaining = max(total - downloaded, 0)
            eta = remaining / speed if speed > 0 else 0
            eta_text = (
                f"{int(eta // 60)}分{int(eta % 60)}秒"
                if eta >= 60 else f"{int(eta)}秒"
            )
            icon = "🎬" if msg_is_video(message) else "🖼"
            try:
                await edit_status(
                    status_message,
                    f"📥 下载 {index}/{total_files} | {identity}\n\n"
                    f"{icon} {output_name}\n"
                    f"{progress_bar(percent)} {percent:5.1f}%\n"
                    f"{format_bytes(downloaded)} / {format_bytes(total)}\n"
                    f"速度：{format_bytes(speed)}/s\n"
                    f"预计剩余：{eta_text}"
                )
            except Exception:
                pass

    watcher = asyncio.ensure_future(_watch())
    try:
        local_path = await td_flood_retry(
            lambda: td.download(chat_id, mid, _progress),
            attempts=3,
            what="下载",
        )
    finally:
        stop_watcher.set()
        watcher.cancel()

    shutil.move(str(local_path), str(output_path))
    elapsed = max(time.monotonic() - started, 0.001)
    logging.info(
        "TDLib download complete: file=%s size=%s speed=%s/s via=%s",
        output_path.name,
        format_bytes(output_path.stat().st_size),
        format_bytes(output_path.stat().st_size / elapsed),
        "user" if td is user_td else "bot",
    )
    return await ensure_video_extension_ffprobe(
        message,
        ensure_video_extension(
            message,
            ensure_image_extension(
                output_path, msg_image_extension(message))),
    )


async def _is_playable_video(path):
    """ffprobe 能否解析该视频（缺 moov 等源文件损坏时返回 False）。

    探测工具本身出问题（缺 ffprobe 等）时返回 True 不拦截，避免误杀；
    环境自检会另外报告工具缺失。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "json", str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate()
        return proc.returncode == 0
    except Exception:
        return True


async def _get_video_metadata(file_path):
    """读取视频时长、宽、高；失败时返回安全的默认值。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height:format=duration",
            "-of", "json", str(file_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            logging.warning("ffprobe failed: %s", file_path)
            return 0, 1, 1
        data = json.loads(stdout.decode("utf-8", errors="ignore"))
        stream = (data.get("streams") or [{}])[0]
        fmt = data.get("format") or {}
        return (
            float(fmt.get("duration") or 0),
            int(stream.get("width") or 1),
            int(stream.get("height") or 1),
        )
    except Exception:
        logging.exception("Failed to read video metadata: %s", file_path)
        return 0, 1, 1


async def _generate_video_thumbnail(file_path):
    """从视频首帧生成视频缩略图。"""
    file_path = Path(file_path)
    thumb_path = file_path.with_name(f"{file_path.stem}.thumb.jpg")
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(file_path),
            "-frames:v", "1",
            "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
            "-q:v", "3",
            str(thumb_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not thumb_path.exists() or thumb_path.stat().st_size == 0:
            logging.warning(
                "Failed to generate video thumbnail: %s",
                stderr.decode("utf-8", errors="ignore").strip(),
            )
            return None
        return thumb_path
    except Exception:
        logging.exception("Failed to generate video thumbnail: %s", file_path)
        return None


def _gif_dimensions(path):
    """读 GIF 头逻辑屏幕宽高（小端 uint16），判不出返回 None。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(10)
    except OSError:
        return None
    if len(head) < 10 or not head.startswith((b"GIF87a", b"GIF89a")):
        return None
    width = int.from_bytes(head[6:8], "little")
    height = int.from_bytes(head[8:10], "little")
    if width <= 0 or height <= 0:
        return None
    return width, height


async def _probe_document_mp4(path):
    """document 型 mp4/m4v 能否改按 video 发（内嵌可播）。

    合规才返回 (duration, width, height)：视频流 h264、音频
    aac/mp3/无、时长宽高 >0。不合规返回 (None, 原因)，调用方
    保留 document 并记日志；不自动转码（单 worker 队列，转码
    大文件堵队列，画质/体积也变，2026-12-31 li 定版口径）。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-show_entries",
            "stream=codec_type,codec_name,pix_fmt,width,height,duration:"
            "stream_disposition=attached_pic:format=duration",
            "-of", "json", str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
    except Exception as exc:
        return None, f"ffprobe 异常: {exc}"
    if proc.returncode != 0:
        return None, f"ffprobe 失败 rc={proc.returncode}"
    try:
        data = json.loads(stdout.decode("utf-8", errors="ignore"))
    except Exception:
        return None, "ffprobe 输出不是 JSON"
    streams = data.get("streams") or []
    videos = [
        s for s in streams
        if s.get("codec_type") == "video"
        and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if not videos:
        return None, "无视频流"
    video = videos[0]
    vcodec = str(video.get("codec_name") or "").lower()
    if vcodec != "h264":
        return None, f"视频编码 {vcodec or '未知'} 不是 h264"
    pix_fmt = str(video.get("pix_fmt") or "").lower()
    if pix_fmt not in ("yuv420p", "yuvj420p"):
        # h264 10bit/4:4:4 等客户端不保证可播，同样保留 document
        return None, f"视频像素格式 {pix_fmt or '未知'} 不是 8bit 4:2:0（10bit 等不保证可播）"
    for stream in streams:
        if stream.get("codec_type") != "audio":
            continue
        acodec = str(stream.get("codec_name") or "").lower()
        if acodec not in ("aac", "mp3"):
            return None, f"音频编码 {acodec or '未知'} 不是 aac/mp3"
    try:
        duration = float(
            (data.get("format") or {}).get("duration")
            or video.get("duration") or 0)
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
    except (TypeError, ValueError):
        return None, "时长/宽高不是数字"
    if duration <= 0 or width <= 0 or height <= 0:
        return None, f"时长/宽高无效 duration={duration} {width}x{height}"
    return (duration, width, height), ""


async def _make_video_content(path, caption, duration, width, height):
    """video 内容（supports_streaming 由 make_file_content 带）。"""
    thumb_path = await _generate_video_thumbnail(path)
    content = make_file_content(
        "video", path, caption,
        duration=max(1, int(duration)) if duration else 0,
        width=width, height=height,
        thumbnail_path=str(thumb_path) if thumb_path else None,
    )
    if thumb_path:
        content["_thumb_path"] = str(thumb_path)
    return content


async def _build_upload_content(file_path, caption, kind=None):
    """构造 TDLib inputMessage* 内容。

    类型优先按来源消息的原始类型（kind，与 v1 口径一致：照片按照片
    发、视频按视频发）；没有来源信息时才按文件后缀推断。只看后缀会
    把无后缀的照片误判成文档，进而让整组相册被 TDLib 以
    "Document can't be mixed" 拒绝（2026-12-09 真机定性）。
    """
    path = Path(file_path)
    # 无后缀/.bin 先嗅探文件头补扩展名：kinds 丢失时靠它认出图片，
    # 不再误判成无扩展名 document；kind 已知时只补名不转类型
    # （document 型 jpg 仍按 document 发，文件名带 .jpg）。
    if path.suffix.lower() in ("", ".bin"):
        sniffed = sniff_image_extension(path)
        if sniffed:
            path = ensure_image_extension(path, sniffed)
            if kind is None:
                kind = "animation" if sniffed == ".gif" else "photo"
        elif kind == "photo":
            path = ensure_image_extension(path, ".jpg")
    suffix = path.suffix.lower()

    if kind is None:
        if suffix in (".jpg", ".jpeg", ".png", ".webp"):
            kind = "photo"
        elif suffix in (".mp4", ".m4v", ".mov", ".webm"):
            kind = "video"

    if kind == "photo":
        return make_file_content("photo", path, caption)

    if kind == "video":
        duration, width, height = await _get_video_metadata(path)
        return await _make_video_content(
            path, caption, duration, width, height)

    # gif 一律按 animation 发（真动图可自动播放）；只带 image/gif
    # mime 的 document 客户端不自动播（2026-12-27 真机定版）。
    if suffix == ".gif" or sniff_image_extension(path) == ".gif":
        dims = _gif_dimensions(path)
        return make_file_content(
            "animation", path, caption,
            width=dims[0] if dims else 0,
            height=dims[1] if dims else 0)

    # document 型 mp4/m4v：文件本身是 mp4、只是来源消息类型是
    # document，编码合规（h264 + aac/mp3/无音频）就改按 video 发，
    # 客户端内嵌可播，不用下载（2026-12-31 li「一会改一下」）。
    # HEVC 等不合规保留 document 并记原因，不自动转码；/range 是
    # 服务器内部复制不走这里，类型原样保留。媒体组混排防线在
    # upload_media_group 分批层（同批有 document 整批不转）。
    if kind == "document" and suffix in (".mp4", ".m4v"):
        meta, reason = await _probe_document_mp4(path)
        if meta is not None:
            duration, width, height = meta
            logging.info(
                "document mp4 转可播放 video: file=%s %sx%s duration=%s",
                path.name, width, height, int(duration))
            return await _make_video_content(
                path, caption, duration, width, height)
        logging.warning(
            "document mp4 保留 document 不转可播放: file=%s 原因=%s"
            "（不自动转码）", path.name, reason)

    if kind in ("audio", "animation", "voice", "video_note", "sticker"):
        return make_file_content(kind, path, caption)

    return make_file_content("document", path, caption)


_MSG_ID_IN_NAME = re.compile(r"_msg(\d+)")


def _derive_kinds_from_messages(files, messages):
    """老缓存清单没存 kinds 时，按文件名里的来源消息 ID 回原消息取类型。

    下载文件名统一带 _msg{消息ID}（切片分段也保留），据此逐个对回
    来源消息的类型；对不上的文件给 None，发送时走后缀兜底。
    """
    by_id = {}
    for m in messages or []:
        try:
            by_id[int(msg_id(m))] = msg_kind(m)
        except Exception:
            continue
    kinds = []
    for f in files:
        found = _MSG_ID_IN_NAME.findall(Path(f).name)
        kind = by_id.get(int(found[-1])) if found else None
        kinds.append(kind if kind and kind != "unknown" else None)
    return kinds


async def upload_media_group(
    files,
    target,
    caption=None,
    status_message=None,
    kinds=None,
    reply_to=None,
):
    """把本地文件发到目标（机器人号 TDLib 上传，官方库内部分块并行）。

    每批最多 10 个媒体拼成相册发送，caption 只挂在每批第一个媒体上
    （与 v1 一致）。相册发送失败时按 ALBUM_DIAGNOSTIC_MODE 逐个单独
    发送；普通 FloodWait 按 td_flood_retry 等待重试。
    """
    total = len(files)
    if kinds is not None and len(kinds) != total:
        kinds = None
    first_sent_id = None
    target_chat_id = await resolve_chat_id(bot_td, target)

    if status_message:
        try:
            await edit_status(
                status_message,
                f"📤 正在上传 {total} 个媒体到目标...")
        except Exception:
            pass

    for chunk_start in range(0, total, 10):
        chunk_files = files[chunk_start:chunk_start + 10]
        contents = []
        thumb_paths = []
        try:
            item_captions = []
            converted_indexes = []
            thumb_by_index = {}
            for index, file_path in enumerate(chunk_files):
                item_caption = caption if index == 0 else ""
                kind = kinds[chunk_start + index] if kinds else None
                content = await _build_upload_content(
                    file_path, item_caption or "", kind=kind)
                thumb = content.pop("_thumb_path", None)
                if thumb:
                    thumb_paths.append(thumb)
                    thumb_by_index[index] = thumb
                item_captions.append(item_caption or "")
                if kind == "document" \
                        and Path(file_path).suffix.lower() in (".mp4", ".m4v") \
                        and content.get("@type") == "inputMessageVideo":
                    converted_indexes.append(index)
                contents.append(content)

            # 媒体组混排防线：同批只要还有 document（pdf、document
            # 型 jpg、转不了的 HEVC mp4 等），document 型 mp4 整批
            # 不转、保持 document——video 与 document 混册会被
            # TDLib 以 "Document can't be mixed" 拒绝，降级单发又
            # 破媒体组形态。纯 mp4 组、mp4+照片组无 document，照转。
            if converted_indexes and any(
                    c.get("@type") == "inputMessageDocument"
                    for c in contents):
                logging.warning(
                    "媒体组混排整批不转可播放（保组形态）: "
                    "document 项=%s, 本可转的 mp4=%s",
                    [Path(chunk_files[i]).name for i, c in enumerate(contents)
                     if c.get("@type") == "inputMessageDocument"],
                    [Path(chunk_files[i]).name for i in converted_indexes])
                for index in converted_indexes:
                    contents[index] = make_file_content(
                        "document", chunk_files[index],
                        item_captions[index])
                    thumb = thumb_by_index.pop(index, None)
                    if thumb:
                        if thumb in thumb_paths:
                            thumb_paths.remove(thumb)
                        try:
                            Path(thumb).unlink(missing_ok=True)
                        except Exception:
                            pass

            # 上传进度可视化：与下载同一套展示（文件名/进度条/速度/
            # 预计剩余），刷新节奏照旧（1 秒采样、状态编辑节流不变）。
            up_state = {"uploaded": 0, "total": 0, "index": 0}

            def _on_progress(uploaded, total_bytes, active):
                up_state["uploaded"] = uploaded
                up_state["total"] = total_bytes
                up_state["index"] = active

            async def _upload_watch():
                started = time.monotonic()
                while True:
                    await asyncio.sleep(1.0)
                    if not status_message:
                        continue
                    uploaded = up_state["uploaded"]
                    total_bytes = up_state["total"]
                    if not total_bytes:
                        continue
                    elapsed = max(time.monotonic() - started, 0.001)
                    speed = uploaded / elapsed
                    percent = max(0.0, min(100.0, uploaded * 100 / total_bytes))
                    remaining = max(total_bytes - uploaded, 0)
                    eta = remaining / speed if speed > 0 else 0
                    eta_text = (
                        f"{int(eta // 60)}分{int(eta % 60)}秒"
                        if eta >= 60 else f"{int(eta)}秒"
                    )
                    idx = min(up_state["index"], len(chunk_files) - 1)
                    name = Path(chunk_files[idx]).name
                    icon = "🎬" if is_video(chunk_files[idx]) else "📤"
                    try:
                        await edit_status(
                            status_message,
                            f"📤 上传 {chunk_start + idx + 1}/{total} | 🤖Bot\n\n"
                            f"{icon} {name}\n"
                            f"{progress_bar(percent)} {percent:5.1f}%\n"
                            f"{format_bytes(uploaded)} / {format_bytes(total_bytes)}\n"
                            f"速度：{format_bytes(speed)}/s\n"
                            f"预计剩余：{eta_text}")
                    except Exception:
                        pass

            async def _send_chunk():
                if len(contents) == 1:
                    return [await bot_td.send_content(
                        target_chat_id, contents[0],
                        reply_to_message_id=reply_to,
                        progress_cb=_on_progress)]
                res = await bot_td.send_album(
                    target_chat_id, contents,
                    reply_to_message_id=reply_to)
                sent_messages = res.get("messages") or []
                # 逐个收集结果：整组可能部分成功、部分失败
                # （Group send failed），成功的不能重发，
                # 只把失败的单独补发，避免残缺组+重复组。
                # wait_messages_sent 带上传卡死检测（与下载同口径）。
                results = await bot_td.wait_messages_sent(
                    sent_messages, progress_cb=_on_progress)
                waited = []
                failed_indexes = []
                for i, r in enumerate(results):
                    if isinstance(r, Exception):
                        failed_indexes.append(i)
                        logging.warning(
                            "Album item FAILED: file=%s error=%s",
                            chunk_files[i] if i < len(chunk_files) else i,
                            r)
                    else:
                        waited.append(r)
                # 整组失败里只要有 FloodWait，优先抛它：
                # td_flood_retry 会等够秒数后整组重发，而不是降级单发。
                flood_errors = [
                    results[i] for i in failed_indexes
                    if isinstance(results[i], TdError)
                    and results[i].is_flood
                ]
                if flood_errors and not waited:
                    raise flood_errors[0]
                if failed_indexes and len(failed_indexes) < len(results):
                    # 部分成功：单独补发拼不回媒体组。先删掉已进
                    # 频道的残缺组，再整组重发，保持媒体组形态。
                    # 删除前校验：只删本批成功消息、且属于目标频道，
                    # 数量必须小于本批总数，任一不符就不删、改补发。
                    delete_ids = [
                        msg_id(m) for m in waited
                        if int(m.get("chat_id") or 0) == int(target_chat_id)
                        and msg_id(m) > 0
                    ]
                    try:
                        if not delete_ids or len(delete_ids) != len(waited) \
                                or len(delete_ids) >= len(contents):
                            raise RuntimeError(
                                f"删除校验不通过: ids={delete_ids}")
                        await bot_td.delete_messages(
                            target_chat_id, delete_ids)
                        logging.warning(
                            "Album partial: 已删残缺组 ids=%s，整组重发",
                            delete_ids)
                    except Exception:
                        logging.exception(
                            "Album partial: 删除残缺组失败，改为补发")
                        for i in failed_indexes:
                            sent_one = await td_flood_retry(
                                lambda c=contents[i]: bot_td.send_content(
                                    target_chat_id, c,
                                    reply_to_message_id=reply_to,
                                    progress_cb=_on_progress),
                                attempts=3,
                                what="上传",
                            )
                            waited.append(sent_one)
                        return waited
                    if flood_errors:
                        raise flood_errors[0]
                    raise results[failed_indexes[0]]
                if failed_indexes:
                    raise results[failed_indexes[0]]
                return waited

            watcher = (asyncio.ensure_future(_upload_watch())
                       if status_message else None)
            try:
                chunk_sent = None
                for attempt in range(1, 4):
                    try:
                        chunk_sent = await _send_chunk()
                        break
                    except TdError as e:
                        if attempt >= 3:
                            raise
                        wait = ((e.flood_seconds() or 5) + 1
                                if e.is_flood else 5)
                        logging.warning(
                            "Album send retry %s/3: 等待 %s 秒 (%s)",
                            attempt, wait, e)
                        await asyncio.sleep(wait)
                if chunk_sent and first_sent_id is None:
                    first_sent_id = msg_id(chunk_sent[0])
            except Exception as album_error:
                logging.exception("Album send FAILED: %s", album_error)
                if isinstance(album_error, TdError) and \
                        "upload stalled" in (album_error.message or ""):
                    raise
                if not ALBUM_DIAGNOSTIC_MODE:
                    raise
                # 诊断回退：逐个单独发送，定位坏文件；全部成功则视为成功。
                single_errors = []
                for index, content in enumerate(contents):
                    try:
                        sent_one = await td_flood_retry(
                            lambda c=content: bot_td.send_content(
                                target_chat_id, c,
                                reply_to_message_id=reply_to,
                                progress_cb=_on_progress),
                            attempts=3,
                            what="上传",
                        )
                        if sent_one is not None and first_sent_id is None:
                            first_sent_id = msg_id(sent_one)
                    except Exception as single_error:
                        single_errors.append(
                            (Path(chunk_files[index]).name, single_error))
                        logging.exception(
                            "Single send FAILED: file=%s error=%s",
                            chunk_files[index], single_error)
                if single_errors:
                    raise album_error
            finally:
                if watcher is not None:
                    watcher.cancel()
        finally:
            for thumb in thumb_paths:
                try:
                    Path(thumb).unlink(missing_ok=True)
                except Exception:
                    pass

    if status_message:
        asyncio.create_task(edit_status(
            status_message, f"📦 媒体组发送完成\n{total} 个媒体"))

    return first_sent_id

# ============================================================
# 媒体组处理
# ============================================================
def _caption_with_name(caption, custom_name):
    """把 -n 指定的名字写进文字说明（caption）。

    照片没有文件名可改，说明是唯一所有媒体都有的位置：单张、单个
    视频/文件、媒体组都适用。原说明为空时直接用该名；不为空时在
    末尾另起一行附加。总长截到 1024 字（Telegram 说明上限）。
    """
    if not custom_name:
        return caption
    if caption:
        return f"{caption}\n{custom_name}"[:1024]
    return custom_name[:1024]


# @ 前面不能是字母/数字/下划线，避免误伤邮箱（abc@gmail.com）这类写法。
_MENTION_RE = re.compile(r"(?<![0-9A-Za-z_])@[A-Za-z0-9_]{3,}")


def clean_caption(text):
    """清洗转存说明：只删 @ 提及，网址和文字描述都留着。

    2026-12-09 用户要求删说明里 @ 之类的链接；2026-12-10 明确
    “只删 @、文字描述留着”——网址不删。只有真删掉过 @、且删完
    只剩标点/符号的行才整行去掉（纯符号/表情行不含 @，不动）；
    多余空行合并。-n 自定义名在清洗后才附加，不受影响。
    """
    if not text:
        return text
    out_lines = []
    for line in text.split("\n"):
        cleaned, n = _MENTION_RE.subn("", line)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
        if n and not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", cleaned):
            continue  # 这一行原本只有 @ 提及，删完只剩残渣，整行去掉
        out_lines.append(cleaned)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()


async def process_album(messages, target, task_dir, status_message=None, source_peer=None, custom_name=None, source_client=None, reply_to=None):
    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)

    downloaded = []

    # 只处理媒体消息，并按 Telegram message ID 保持原始媒体组顺序。
    messages = sorted(
        (m for m in messages if msg_has_media(m)),
        key=msg_id,
    )
    if not messages:
        return 0

    set_job_stage("下载")
    for message in messages:
        path = await download_message(
            message,
            task_dir,
            status_message=status_message,
            index=len(downloaded) + 1,
            total_files=len(messages),
            source_client=source_client,
            source_peer=source_peer,
        )

        if not path or not Path(path).is_file() or Path(path).stat().st_size <= 0:
            raise RuntimeError(
                f"媒体组下载不完整：message_id={msg_id(message)}，未生成有效文件；"
                "不会将该媒体组登记为 ready 缓存。"
            )

        downloaded.append((message, path))

    if not downloaded:
        return 0

    # 取媒体组中第一条有 caption 的消息
    caption = None

    for message, _ in downloaded:
        text = msg_caption(message)

        if text:
            caption = text
            break

    caption = _caption_with_name(clean_caption(caption), custom_name)

    output_files = []
    output_kinds = []
    set_job_stage("切片")

    for index, (message, path) in enumerate(downloaded):
        kind = msg_kind(message)
        if file_size(path) <= SPLIT_SIZE_MB * 1024 * 1024:
            output_files.append(path)
            output_kinds.append(kind)
            continue

        if not is_video(path):
            raise RuntimeError(
                f"{path.name} 超过 {SPLIT_SIZE_MB} MB，"
                "但不是视频。当前版本不对普通文件做二进制切片。"
            )

        parts = await split_video_ffmpeg(
            path,
            task_dir / f"parts_{index}",
            status_message=status_message,
            file_index=index + 1,
            file_total=len(messages),
        )

        output_files.extend(parts)
        output_kinds.extend([kind] * len(parts))

    # 下载/切片全部完成后立即登记为“可复用缓存”。
    # 即使后面的上传被取消，这些完整文件也会保留，下一次任务可直接复用。
    rel_files = [str(Path(x).resolve().relative_to(task_dir.resolve())) for x in output_files]
    manifest_data = {
        "version": 1,
        "ready": True,
        "peer": str(source_peer),
        "message_ids": [int(msg_id(m)) for m in messages],
        "output_files": rel_files,
        "kinds": output_kinds,
        "created_at": time.time(),
        "last_used": time.time(),
        "use_count": 0,
        "miss_count": 0,
    }
    _write_manifest(task_dir, manifest_data)

    set_job_stage("上传")
    manifest_data["sending_job_id"] = CURRENT_JOB_ID.get()
    manifest_data["sending_target"] = str(target)
    _write_manifest(task_dir, manifest_data)

    # Telegram album 每批最多 10 个媒体。
    # 大视频被切成多个 part 后，可能自然变成多个 album。
    first_sent_id = await upload_media_group(
        output_files,
        target,
        caption=caption,
        status_message=status_message,
        kinds=output_kinds,
        reply_to=reply_to,
    )

    manifest_data["sent_job_id"] = CURRENT_JOB_ID.get()
    if first_sent_id:
        # 记住主贴在目标里的消息 ID：命中缓存重跑时，
        # 评论仍能按这个锚点分层发进目标讨论群。
        manifest_data["sent_post"] = {
            "target": str(target), "id": first_sent_id}
    _write_manifest(task_dir, manifest_data)

    return len(downloaded), first_sent_id


# ============================================================
# 区间批量转发（个人号原生转发：不下载、不上传，服务器内部复制）
#
# 仅适用于未限制转发的频道。主贴按 10 条一批打包转发，相册不拆；
# 带评论的主贴单独转发，再把评论区媒体转发到目标频道该帖的评论区。
# 进度存 range_state.json，/pauserange 后可用 /resume 断点续转。
#
#
# 批 10 条、批间 30 秒、每 200 条冷却 180 秒、FloodWait 立即停任务
# 保进度（2026-11-30 批量转发致个人号受限、频道下架的教训）。
# ============================================================
RANGE_STATE_FILE = BASE_DIR / "range_state.json"
RANGE_BATCH_SIZE = 10
RANGE_BATCH_INTERVAL = 30
RANGE_COOLDOWN_EVERY = 200
RANGE_COOLDOWN_SECONDS = 180

range_running = False
range_cancel_event = asyncio.Event()
range_discard_state = False


class RangeFloodError(Exception):
    """区间转发撞 FloodWait：立即停任务保进度，不等待重试。"""

    def __init__(self, seconds):
        super().__init__(f"FloodWait {seconds}s")
        self.seconds = seconds


def save_range_state(state):
    atomic_write_json(RANGE_STATE_FILE, state)


def load_range_state():
    try:
        if RANGE_STATE_FILE.exists():
            return json.loads(
                RANGE_STATE_FILE.read_text(encoding="utf-8")
            )
    except Exception:
        logging.exception("Failed to load range state")
    return None


def clear_range_state():
    try:
        RANGE_STATE_FILE.unlink(missing_ok=True)
    except Exception:
        logging.exception("Failed to remove range state")


async def safe_forward_batch(src_peer, msg_ids, dst_peer, top_msg_id=None):
    """个人号批量复制转发一批消息，不带原发送者引用。

    FloodWait 时直接抛 RangeFloodError，由主流程停任务、保存进度并
    报告，不自动等待重试，避免限流升级；其他异常整批放弃并返回 None。
    成功返回 TDLib 发出的 message 列表。
    """
    if not msg_ids:
        return None
    try:
        return await user_td.forward_messages(
            dst_peer,
            src_peer,
            list(msg_ids),
            send_copy=True,
            message_thread_id=top_msg_id,
        )
    except TdError as e:
        if e.is_flood:
            logging.warning(
                "Range forward FloodWait: stopping instead of waiting"
            )
            raise RangeFloodError(e.flood_seconds() or 0) from e
        logging.exception(
            "Range forward batch failed: %s-%s",
            msg_ids[0],
            msg_ids[-1],
        )
        return None


def extract_forwarded_id(sent_messages):
    """从转发返回里取新消息 ID（目标频道里的帖子 ID，通用编号）。"""
    for msg in sent_messages or []:
        if msg and msg.get("id"):
            return msg_id(msg)
    return None


async def fetch_comment_media_messages(src_peer, root_msg_id):
    """读取某条帖子评论区里的全部媒体消息（只取一级评论，按 ID 正序）。

    返回 (discussion_peer, [messages])；没有讨论群时 discussion_peer 为 None。
    """
    discussion_peer, anchor_id = await resolve_discussion_peer(
        src_peer,
        root_msg_id,
    )
    if discussion_peer is None or anchor_id is None:
        return None, []

    thread_messages = await fetch_thread_media(
        discussion_peer, anchor_id, user_td)
    messages = [m for m in thread_messages if msg_has_media(m)]
    return discussion_peer, messages


def pack_comment_chunks(messages):
    """把评论媒体打包成转发批次：媒体组单独成批，单条媒体才合并打包。

    媒体组只要和别的消息混在同一次转发里，到目标那边就会散成单条，
    所以每个媒体组必须独占一次转发请求。
    """
    units = group_albums(messages)

    chunks = []
    chunk = []
    for unit in units:
        unit_ids = [msg_id(m) for m in unit]
        if len(unit_ids) > 1:
            # 媒体组单独成批，不和任何其他消息混转。
            if chunk:
                chunks.append(chunk)
                chunk = []
            chunks.append(unit_ids)
            continue
        if chunk and len(chunk) + len(unit_ids) > RANGE_BATCH_SIZE:
            chunks.append(chunk)
            chunk = []
        chunk.extend(unit_ids)
    if chunk:
        chunks.append(chunk)
    return chunks


_RANGE_SERVICE_TYPES = {
    "messageChatAddMembers", "messageChatDeleteMember",
    "messageChatChangeTitle", "messageChatChangePhoto",
    "messageChatDeletePhoto", "messageChatUpgradeTo",
    "messageChatUpgradeFrom", "messagePinMessage",
    "messageBasicGroupChatCreate", "messageSupergroupChatCreate",
    "messageChatSetTheme", "messageChatSetMessageAutoDeleteTime",
    "messageContactRegistered", "messageProximityAlertTriggered",
}


def _range_message_skippable(message):
    """与 v1 一致：服务消息、以及既无文字又无媒体的消息跳过。"""
    content = message.get("content") or {}
    ctype = content.get("@type")
    if ctype in _RANGE_SERVICE_TYPES:
        return True
    if msg_has_media(message):
        return False
    if ctype == "messageText":
        return not ((content.get("text") or {}).get("text") or "").strip()
    return True


async def run_range_forward(src_peer, dst_peer, start_id, end_id, skip_comments, status_message):
    """区间批量转发主流程。进度持续写入 RANGE_STATE_FILE，支持 /resume。"""
    global range_running, range_discard_state

    range_cancel_event.clear()
    range_discard_state = False
    range_running = True

    src_chat = await resolve_chat_id(user_td, src_peer)
    dst_chat = await resolve_chat_id(user_td, dst_peer)

    state = {
        "src": src_peer,
        "dst": dst_peer,
        "start_id": start_id,
        "end_id": end_id,
        "skip_comments": skip_comments,
        "last_id": start_id - 1,
        "done_count": 0,
    }
    saved = load_range_state()
    if (
        saved
        and saved.get("src") == src_peer
        and saved.get("dst") == dst_peer
        and saved.get("start_id") == start_id
        and saved.get("end_id") == end_id
        and int(saved.get("last_id", start_id - 1)) >= start_id - 1
    ):
        state = saved

    last_report = int(state.get("done_count", 0))
    processed_since_cool = 0
    pending_ids = []

    async def flush_pending():
        nonlocal pending_ids, processed_since_cool
        if not pending_ids:
            return
        sent = await safe_forward_batch(src_chat, pending_ids, dst_chat)
        if sent is None:
            logging.error(
                "Range forward batch lost: %s-%s",
                pending_ids[0],
                pending_ids[-1],
            )
        state["last_id"] = pending_ids[-1]
        state["done_count"] = int(state.get("done_count", 0)) + len(pending_ids)
        processed_since_cool += len(pending_ids)
        save_range_state(state)
        pending_ids = []
        await asyncio.sleep(RANGE_BATCH_INTERVAL)
        if processed_since_cool >= RANGE_COOLDOWN_EVERY:
            processed_since_cool = 0
            logging.info(
                "Range forward cooldown after %s messages",
                RANGE_COOLDOWN_EVERY,
            )
            await asyncio.sleep(RANGE_COOLDOWN_SECONDS)

    async def forward_comments(unit_ids, sent_messages):
        """把带评论主贴的评论区媒体转发到目标频道对应帖子的评论区。"""
        new_post_id = extract_forwarded_id(sent_messages)
        if new_post_id is None:
            return
        try:
            disc_peer, comment_messages = await fetch_comment_media_messages(
                src_chat,
                unit_ids[0],
            )
        except Exception:
            logging.exception("Range forward: failed to read comments")
            return
        if disc_peer is None or not comment_messages:
            return

        # 目标频道有讨论群时转发进评论区；没有时直接发到目标频道。
        dest_peer = dst_chat
        dest_top = None
        try:
            target_disc_peer, mirror_id = await resolve_discussion_peer(
                dst_chat,
                new_post_id,
            )
        except Exception:
            target_disc_peer, mirror_id = None, None
        if target_disc_peer is not None and mirror_id is not None:
            dest_peer = target_disc_peer
            dest_top = mirror_id

        for chunk in pack_comment_chunks(comment_messages):
            await safe_forward_batch(
                disc_peer,
                chunk,
                dest_peer,
                top_msg_id=dest_top,
            )
            await asyncio.sleep(RANGE_BATCH_INTERVAL)

    async def handle_unit(unit):
        nonlocal processed_since_cool
        if not unit:
            return
        unit_ids = [msg_id(m) for m in unit]
        has_replies = (
            not skip_comments
            and any(msg_reply_count(m) > 0 for m in unit)
        )
        is_album = len(unit_ids) > 1
        if not has_replies and not is_album:
            if len(pending_ids) + len(unit_ids) > RANGE_BATCH_SIZE:
                await flush_pending()
            pending_ids.extend(unit_ids)
            return

        # 带评论的主贴、以及媒体组：单独转发。
        # 媒体组和别的帖子混在同一次转发里会被拆成单条，必须独占一次转发。
        await flush_pending()
        sent = await safe_forward_batch(src_chat, unit_ids, dst_chat)
        state["last_id"] = unit_ids[-1]
        state["done_count"] = int(state.get("done_count", 0)) + len(unit_ids)
        processed_since_cool += len(unit_ids)
        save_range_state(state)
        if sent is not None and has_replies:
            await forward_comments(unit_ids, sent)
        await asyncio.sleep(RANGE_BATCH_INTERVAL)

    try:
        # 终点为 end 时先取源会话最新一条消息的 ID 作为实际上限。
        latest_id = end_id
        if latest_id is None:
            history = await user_td.get_chat_history(src_chat, 0, 1)
            if not history:
                await edit_status(status_message, "❌ 源会话没有可转发的消息。")
                return
            latest_id = max(msg_id(m) for m in history if m)

        cur_album = []
        cur_gid = None

        # 用精确 ID 分段读取（每段 100 个 ID），与 v1“不拉历史”的口径一致；
        # 段内按 ID 正序处理，媒体组跨段时用 cur_album 暂存拼接。
        cur = int(state["last_id"]) + 1
        try:
            while cur <= latest_id:
                if range_cancel_event.is_set():
                    await flush_pending()
                    if range_discard_state:
                        clear_range_state()
                        await edit_status(
                            status_message,
                            "🛑 区间转发已取消，进度已清空。",
                        )
                    else:
                        await edit_status(
                            status_message,
                            "⏸ 区间转发已暂停，发送 /resume 继续。",
                        )
                    return

                batch_end = min(cur + 99, latest_id)
                batch = await user_td.get_messages(
                    src_chat, list(range(cur, batch_end + 1)))
                cur = batch_end + 1

                for msg in batch:
                    if range_cancel_event.is_set():
                        if cur_album:
                            await handle_unit(cur_album)
                            cur_album = []
                            cur_gid = None
                        await flush_pending()
                        if range_discard_state:
                            clear_range_state()
                            await edit_status(
                                status_message,
                                "🛑 区间转发已取消，进度已清空。",
                            )
                        else:
                            await edit_status(
                                status_message,
                                "⏸ 区间转发已暂停，发送 /resume 继续。",
                            )
                        return

                    if not msg or _range_message_skippable(msg):
                        continue

                    gid = msg_grouped_id(msg)
                    if gid:
                        if gid == cur_gid:
                            cur_album.append(msg)
                        else:
                            if cur_album:
                                await handle_unit(cur_album)
                            cur_album = [msg]
                            cur_gid = gid
                    else:
                        if cur_album:
                            await handle_unit(cur_album)
                            cur_album = []
                            cur_gid = None
                        await handle_unit([msg])

                    if int(state.get("done_count", 0)) - last_report >= 200:
                        last_report = int(state["done_count"])
                        await edit_status(
                            status_message,
                            "🚀 区间批量转发中...\n"
                            f"• 已转发：{state['done_count']} 条",
                        )
        except RangeFloodError as e:
            if range_discard_state:
                clear_range_state()
                await edit_status(
                    status_message,
                    "🛑 区间转发已取消，进度已清空。",
                )
                return
            save_range_state(state)
            await edit_status(
                status_message,
                f"⏳ 区间转发被限流（等待 {e.seconds} 秒），进度已保存，"
                "稍后发送 /resume 继续。",
            )
            return

        if cur_album:
            await handle_unit(cur_album)
        await flush_pending()

        clear_range_state()
        await edit_status(
            status_message,
            "✅ 区间转发全部完成！\n"
            f"• 总计转发：{state['done_count']} 条",
        )
    finally:
        range_running = False



# ============================================================
# 媒体直链下载转发（m3u8 / mpd / 视频直链 / 图片直链）
#
# 收到媒体直链后：m3u8/mpd/视频文件直链用 yt-dlp 下载并合并为
# mp4，图片直链直接下载，最后走 upload_media_group 发到目标频道
# （视频自动带封面图，超过 SPLIT_SIZE_MB 的视频自动切片）。
# 链接后加 -n 名字可手动命名。本节与客户端无关。
# ============================================================
MEDIA_URL_RE = re.compile(
    r"https?://[^\s<>\"']+?\.(?:m3u8|mpd|mp4|webm|mkv|flv|mov|m4v|jpg|jpeg|png|webp)(?:\?[^\s<>\"']*)?",
    re.IGNORECASE,
)
MEDIA_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
MEDIA_FILE_SUFFIXES = (
    ".m3u8", ".mpd", ".mp4", ".webm", ".mkv", ".flv", ".mov", ".m4v",
) + MEDIA_IMAGE_SUFFIXES
YTDLP_FORMATS = ("bv*+ba/best", "best")
from urllib.parse import unquote


def extract_media_urls(text):
    urls = []
    seen = set()
    for match in MEDIA_URL_RE.finditer(text or ""):
        url = match.group(0)
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _media_url_suffix(url):
    return Path(url.split("?", 1)[0]).suffix.lower()


# 直链网址自带的文件名太通用时不当名字用（没有信息量）
_URL_NAME_STOPLIST = {
    "media", "video", "index", "playlist", "stream", "file", "download",
}


def _name_from_url(url):
    """直链自带文件名时取它当名字（URL 解码、去掉扩展名）。

    网址最后一段是文件名时用它的主干；没有文件名、或主干是
    media/index 这类通用词时返回 None（说明留空）。
    """
    raw = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    name = unquote(raw.rsplit("/", 1)[-1]).strip()
    if not name:
        return None
    stem = Path(name).stem.strip()
    if not stem or stem.lower() in _URL_NAME_STOPLIST:
        return None
    return stem[:200]


# 网页链接（yt-dlp 站点提取）
WEB_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def extract_web_urls(text):
    """网页链接：http(s) 链接中既不是 TG 帖子链接、也不是媒体直链的那些。

    这类链接交给 yt-dlp 的站点提取器解析（如视频网页），提取不了的
    会在下载时如实报错并记入失败列表，不静默吞掉。
    """
    text = text or ""
    media_urls = extract_media_urls(text)
    urls = []
    seen = set()
    for match in WEB_URL_RE.finditer(text):
        url = match.group(0).rstrip(").,，。、;；:：!！?？]}>\"'")
        if not url or url in seen:
            continue
        if any(url == m or url.startswith(m) for m in media_urls):
            continue
        if "t.me/" in url or parse_message_link(url):
            continue
        seen.add(url)
        urls.append(url)
    return urls


async def download_image_url(url, dest_dir):
    """图片直链：直接 HTTP 下载，返回文件路径。"""
    suffix = _media_url_suffix(url) or ".jpg"
    dest = Path(dest_dir) / f"image{suffix}"
    proc = await asyncio.create_subprocess_exec(
        "curl", "-fsSL",
        "-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "-o", str(dest),
        url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError(
            "图片下载失败："
            + stderr.decode("utf-8", errors="ignore").strip()[-200:]
        )
    return dest


_YTDLP_PROGRESS_RE = re.compile(
    r"\[download\]\s+(?:([\d.]+)% of ~?\s*([\d.]+\s*[KMGT]?i?B)"
    r"|([\d.]+\s*[KMGT]?i?B))"
    r"(?: at\s+([\d.]+\s*[KMGT]?i?B/s))?"
    r"(?: ETA (\d+:\d+(?::\d+)?))?"
)


def _ytdlp_progress_text(line):
    """把 yt-dlp 的一行下载进度转成状态文本，解析不了返回 None。"""
    match = _YTDLP_PROGRESS_RE.search(line)
    if not match:
        return None
    percent, total, downloaded, speed, eta = match.groups()
    speed = speed.replace("iB", "B") if speed else None
    if percent is not None:
        text = f"{progress_bar(float(percent))} {float(percent):.1f}%"
        if total:
            text += f"（共 {total.replace('iB', 'B')}）"
    elif downloaded:
        text = f"已下 {downloaded.replace('iB', 'B')}"
    else:
        return None
    if speed:
        text += f"\n速度 {speed}"
    if eta:
        text += f" · 剩余 {eta}"
    return text


_HLS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# 兜底分片池并发数：与 yt-dlp 正常路同档 3 路；撞源站限速（429）
# 时自动降到 1 路保成功（照 FetchV 的自适应打法）
_HLS_POOL_CONCURRENCY = 3


class _UseYtdlp(Exception):
    """播放列表形状正常，不走兜底，交回 yt-dlp。"""


def _hls_attr(line, name):
    match = re.search(rf'{name}=("[^"]*"|[^,]*)', line)
    if not match:
        return None
    return match.group(1).strip().strip('"')


def _parse_hls_media(text, base_url):
    """解析媒体播放列表：分片、加密密钥、初始化段、是否缺 TARGETDURATION。"""
    from urllib.parse import urljoin

    segments = []
    key = None
    map_uri = None
    media_sequence = 0
    pending_duration = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_sequence = int(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("#EXT-X-KEY:"):
            method = _hls_attr(line, "METHOD") or "NONE"
            key_uri = _hls_attr(line, "URI")
            iv_text = _hls_attr(line, "IV")
            if method.upper() == "AES-128" and key_uri:
                iv = None
                if iv_text:
                    iv = bytes.fromhex(iv_text.removeprefix("0x").rjust(32, "0"))
                key = {"uri": urljoin(base_url, key_uri), "iv": iv}
            elif method.upper() != "NONE":
                raise RuntimeError(f"不支持的 HLS 加密方式：{method}")
            else:
                key = None
        elif line.startswith("#EXT-X-MAP:"):
            map_value = _hls_attr(line, "URI")
            if map_value:
                map_uri = urljoin(base_url, map_value)
        elif line.startswith("#EXTINF:"):
            try:
                pending_duration = float(line[8:].split(",", 1)[0])
            except ValueError:
                pending_duration = None
        elif not line.startswith("#"):
            segments.append({
                "uri": urljoin(base_url, line),
                "duration": pending_duration or 0.0,
                "key": key,
                "sequence": media_sequence + len(segments),
            })
            pending_duration = None
    return {
        "segments": segments,
        "map_uri": map_uri,
        "has_endlist": "#EXT-X-ENDLIST" in text,
        "missing_td": "#EXT-X-TARGETDURATION" not in text,
        "duration": sum(s["duration"] for s in segments),
    }


def _pick_hls_variant(text, base_url):
    """主列表里挑码率最高的变体 URL，没有返回 None。"""
    from urllib.parse import urljoin

    best_url = None
    best_bandwidth = -1
    pending_bandwidth = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            try:
                pending_bandwidth = int(_hls_attr(line, "BANDWIDTH") or 0)
            except ValueError:
                pending_bandwidth = 0
        elif line and not line.startswith("#") and pending_bandwidth is not None:
            if pending_bandwidth > best_bandwidth:
                best_bandwidth = pending_bandwidth
                best_url = urljoin(base_url, line)
            pending_bandwidth = None
    return best_url


async def _download_m3u8_pool(url, dest_dir, status_message=None):
    """并行分片池下载缺 TARGETDURATION 的 m3u8，返回文件路径。

    这类不规范列表 yt-dlp 会认错结构（分片被当格式、只下一片或
    卡住，2026-12-02 实测）。这里自己解析播放列表，8 路并发拉
    分片（连接复用）、AES-128 解密、拼接后 ffmpeg 转封装 mp4。
    列表形状正常时抛 _UseYtdlp，交回 yt-dlp 走正常路。
    """
    import aiohttp

    dest_dir = Path(dest_dir)
    timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=60)
    headers = {"User-Agent": _HLS_UA}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async def fetch_text(target):
            async with session.get(target) as resp:
                resp.raise_for_status()
                return await resp.text(errors="ignore"), str(resp.url)

        text, final_url = await fetch_text(url)
        if "#EXT-X-STREAM-INF" in text:
            variant_url = _pick_hls_variant(text, final_url)
            if not variant_url:
                raise _UseYtdlp
            text, final_url = await fetch_text(variant_url)
        info = _parse_hls_media(text, final_url)
        if not info["missing_td"] or not info["segments"] or not info["has_endlist"]:
            raise _UseYtdlp

        segments = info["segments"]
        total = len(segments)
        seg_dir = dest_dir / "segments"
        seg_dir.mkdir(parents=True, exist_ok=True)
        key_cache = {}
        done = 0
        downloaded = 0
        last_update = 0.0
        last_bytes = 0
        last_time = time.monotonic()
        # 可调并发闸门：撞 429 限速时把上限降到 1 路
        gate = {"limit": _HLS_POOL_CONCURRENCY, "active": 0}
        gate_cond = asyncio.Condition()

        async def gate_acquire():
            async with gate_cond:
                while gate["active"] >= gate["limit"]:
                    await gate_cond.wait()
                gate["active"] += 1

        async def gate_release():
            async with gate_cond:
                gate["active"] -= 1
                gate_cond.notify_all()

        async def gate_downgrade():
            async with gate_cond:
                if gate["limit"] > 1:
                    gate["limit"] = 1
                    logging.warning("分片池撞源站限速，降到 1 路继续：%s", url)
                    gate_cond.notify_all()

        async def fetch_bytes(target):
            last_error = None
            for attempt in range(3):
                try:
                    async with session.get(target) as resp:
                        if resp.status == 429:
                            await gate_downgrade()
                            raise RuntimeError("HTTP 429")
                        resp.raise_for_status()
                        return await resp.read()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    last_error = e
                    if attempt < 2:
                        await asyncio.sleep(2 ** attempt)
            raise RuntimeError(f"分片下载失败：{target}（{last_error}）")

        async def get_key(key_info):
            if key_info["uri"] not in key_cache:
                key_cache[key_info["uri"]] = await fetch_bytes(key_info["uri"])
            return key_cache[key_info["uri"]]

        async def download_segment(index, segment):
            nonlocal done, downloaded, last_update, last_bytes, last_time
            await gate_acquire()
            try:
                data = await fetch_bytes(segment["uri"])
                if segment["key"]:
                    from Cryptodome.Cipher import AES
                    from Cryptodome.Util.Padding import unpad

                    key_bytes = await get_key(segment["key"])
                    iv = segment["key"]["iv"] or segment["sequence"].to_bytes(16, "big")
                    data = unpad(
                        AES.new(key_bytes, AES.MODE_CBC, iv).decrypt(data),
                        AES.block_size,
                    )
                suffix = Path(segment["uri"].split("?", 1)[0]).suffix.lower()
                if suffix not in (".ts", ".mp4", ".m4s", ".m4v"):
                    suffix = ".ts"
                path = seg_dir / f"seg_{index:06d}{suffix}"
                path.write_bytes(data)
                done += 1
                downloaded += len(data)
                if status_message:
                    now = time.monotonic()
                    if now - last_update >= 1.0:
                        speed = (downloaded - last_bytes) / max(now - last_time, 0.001)
                        last_bytes, last_time, last_update = downloaded, now, now
                        percent = done / total * 100
                        text_out = (
                            f"{progress_bar(percent)} {percent:.1f}%"
                            f"（分片 {done}/{total}，已下 "
                            f"{downloaded / 1024 / 1024:.1f} MB）"
                        )
                        if speed > 0:
                            text_out += f"\n速度 {speed / 1024:.0f} KB/s"
                            remain = (total - done) / max(done, 1) * (now - start_time)
                            text_out += f" · 剩余 {int(remain // 60)}:{int(remain % 60):02d}"
                        try:
                            await edit_status(
                                status_message,
                                f"⬇️ 正在下载（兜底）：\n{url}\n{text_out}",
                            )
                        except Exception:
                            pass
                return path
            finally:
                await gate_release()

        start_time = time.monotonic()
        paths = await asyncio.gather(*(
            download_segment(i, segment) for i, segment in enumerate(segments)
        ))

        dest = dest_dir / "media.mp4"
        first_suffix = paths[0].suffix.lower()
        if info["map_uri"]:
            init_data = await fetch_bytes(info["map_uri"])
            merged = dest_dir / "media_merged.mp4"
            with open(merged, "wb") as out:
                out.write(init_data)
                for path in paths:
                    out.write(path.read_bytes())
            await _ffmpeg_remux(merged, dest)
            merged.unlink(missing_ok=True)
        elif first_suffix in (".mp4", ".m4v"):
            list_file = seg_dir / "concat.txt"
            list_file.write_text(
                "".join(f"file '{path.name}'\n" for path in paths),
                encoding="utf-8",
            )
            await _ffmpeg_remux(list_file, dest, concat_list=True)
        else:
            merged = dest_dir / "media_merged.ts"
            with open(merged, "wb") as out:
                for path in paths:
                    out.write(path.read_bytes())
            await _ffmpeg_remux(merged, dest)
            merged.unlink(missing_ok=True)
        shutil.rmtree(seg_dir, ignore_errors=True)
        if dest.is_file() and dest.stat().st_size > 0:
            return dest
        raise RuntimeError("兜底合并后文件为空")


async def _ffmpeg_remux(source, dest, concat_list=False):
    """ffmpeg 无损转封装为 mp4（分片拼接后统一走这里）。"""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if concat_list:
        cmd += ["-f", "concat", "-safe", "0"]
    cmd += ["-i", str(source), "-c", "copy", "-y", str(dest)]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await proc.communicate()
    except asyncio.CancelledError:
        try:
            proc.kill()
        except Exception:
            pass
        raise
    if proc.returncode != 0:
        raise RuntimeError(
            "ffmpeg 转封装失败："
            + stderr.decode("utf-8", errors="ignore").strip()[-300:]
        )


async def download_stream_url(url, dest_dir, status_message=None):
    """流媒体/视频直链下载，返回文件路径。

    m3u8/mpd/单文件直链统一走 yt-dlp。分片流（m3u8/mpd）先开
    3 路并发下载，失败自动降 1 路重试一次（照 FetchV 的自适应
    打法：被源站限速时降速保成功）；单文件直链不受并发参数影响。
    下载进度解析 yt-dlp 输出刷新状态消息。
    """
    dest_dir = Path(dest_dir)
    if _media_url_suffix(url) == ".m3u8":
        # 缺 TARGETDURATION 的列表 yt-dlp 下不了，并行分片池兜底；
        # 列表正常交回 yt-dlp，兜底失败也落回 yt-dlp 试最后一次
        try:
            return await _download_m3u8_pool(
                url, dest_dir, status_message=status_message
            )
        except _UseYtdlp:
            pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.warning("分片池兜底失败，回退 yt-dlp：%s（%s）", url, e)
            for leftover in dest_dir.glob("media*"):
                try:
                    if leftover.is_dir():
                        shutil.rmtree(leftover, ignore_errors=True)
                    else:
                        leftover.unlink()
                except Exception:
                    pass
    base_cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--newline",
        "--merge-output-format", "mp4",
        "--remux-video", "mp4",
        "--retries", "10",
        "--fragment-retries", "10",
        "-o", str(dest_dir / "media.%(ext)s"),
    ]
    last_error = ""
    for fragments in (3, 1):
        if fragments == 1:
            logging.warning("yt-dlp 3 路并发下载失败，降 1 路重试：%s", url)
        for fmt in YTDLP_FORMATS:
            proc = await asyncio.create_subprocess_exec(
                *base_cmd, "--concurrent-fragments", str(fragments),
                "-f", fmt, url,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=1024 * 1024,
            )
            stderr_task = asyncio.create_task(proc.stderr.read())
            last_update = 0.0
            try:
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    if not status_message:
                        continue
                    now = time.monotonic()
                    if now - last_update < 1.0:
                        continue
                    progress = _ytdlp_progress_text(
                        raw.decode("utf-8", errors="replace")
                    )
                    if not progress:
                        continue
                    last_update = now
                    label = "⬇️ 正在下载" if fragments == 3 else "⬇️ 正在下载（降速重试）"
                    try:
                        await edit_status(
                            status_message, f"{label}：\n{url}\n{progress}"
                        )
                    except Exception:
                        pass
                await proc.wait()
            except asyncio.CancelledError:
                # /cancel 时把下载进程一起杀掉，别留孤儿在后台继续下
                try:
                    proc.kill()
                except Exception:
                    pass
                stderr_task.cancel()
                raise
            stderr = await stderr_task
            if proc.returncode == 0:
                files = [
                    p for p in dest_dir.glob("media.*")
                    if p.is_file()
                    and p.stat().st_size > 0
                    and p.suffix.lower()
                    not in MEDIA_IMAGE_SUFFIXES + (".part", ".ytdl")
                ]
                if files:
                    return max(files, key=lambda p: p.stat().st_size)
            last_error = stderr.decode("utf-8", errors="ignore").strip()
    raise RuntimeError("yt-dlp 下载失败：" + last_error[-300:])


# 网页提取防广告：候选有多个时取最大的；只抓到小短视频时判定广告。
WEB_AD_MIN_DURATION = 30
WEB_AD_MIN_SIZE = 5 * 1024 * 1024


def _entry_download_size(entry):
    size = entry.get("filesize") or 0
    for fmt in entry.get("formats") or []:
        size = max(size, fmt.get("filesize") or fmt.get("filesize_approx") or 0)
    return size


def _pick_largest_entry_url(info, original_url):
    """yt-dlp 提取结果有多个条目时，挑体积最大（次选时长最长）的条目 URL。

    广告条目通常又小又短、正片最大。单条目、或条目都没有大小信息时
    返回 None，调用方按原链接走老流程。
    """
    if not info or info.get("_type") != "playlist":
        return None
    best_url = None
    best_score = (0, 0)
    for entry in info.get("entries") or []:
        if not entry:
            continue
        score = (_entry_download_size(entry), entry.get("duration") or 0)
        if score > best_score:
            entry_url = entry.get("url") or entry.get("webpage_url")
            if entry_url and entry_url != original_url:
                best_score = score
                best_url = entry_url
    return best_url


async def fetch_webpage_largest_url(url):
    """网页预检：提取器给出多个条目时返回最大条目的 URL，否则 None。"""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "yt_dlp",
            "-J", "--no-warnings",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except Exception:
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        return None
    if proc.returncode != 0:
        return None
    try:
        info = json.loads(stdout.decode("utf-8", "ignore"))
    except Exception:
        return None
    return _pick_largest_entry_url(info, url)


async def fetch_webpage_title(url):
    """取视频网页的原标题，用作上传时的文字说明；取不到返回 None，不影响下载。"""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "yt_dlp",
            "--no-playlist",
            "--print", "%(title)s",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    except Exception:
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        return None
    if proc.returncode != 0:
        return None
    lines = stdout.decode("utf-8", "ignore").strip().splitlines()
    title = lines[0].strip() if lines else ""
    return title[:200] or None


async def run_media_url_job(url, target, status_message, custom_name=None):
    """下载一条媒体直链并转发到目标频道，结束后清理临时文件。"""
    job_dir = CACHE_DIR / f"url_{uuid.uuid4().hex[:12]}"
    job_dir.mkdir(parents=True, exist_ok=True)
    stage = "下载"
    try:
        await edit_status(status_message, f"⬇️ 正在下载：\n{url}")
        if _media_url_suffix(url) in MEDIA_IMAGE_SUFFIXES:
            media_file = await download_image_url(url, job_dir)
        else:
            download_url = url
            if _media_url_suffix(url) not in MEDIA_FILE_SUFFIXES:
                # 网页链接：提取器给出多个条目时先挑最大的（广告又小又短）
                largest_url = await fetch_webpage_largest_url(url)
                if largest_url:
                    download_url = largest_url
            media_file = await download_stream_url(
                download_url, job_dir, status_message=status_message
            )
            if (
                _media_url_suffix(url) not in MEDIA_FILE_SUFFIXES
                and is_video(media_file)
            ):
                # 网页只抓到小短视频时多半是广告：不上传，按失败处理
                duration, _w, _h = await _get_video_metadata(media_file)
                size = file_size(media_file)
                if (
                    0 < duration < WEB_AD_MIN_DURATION
                    or size < WEB_AD_MIN_SIZE
                ):
                    raise RuntimeError(
                        "只抓到疑似广告的小视频"
                        f"（时长 {duration:.0f} 秒、大小 "
                        f"{size / 1024 / 1024:.1f} MB），已跳过不上传；"
                        "请改发正片直链"
                    )

        if is_video(media_file) and not await _is_playable_video(media_file):
            # 源文件本身损坏（如缺 moov）：上传了也播不了，直接判失败
            raise RuntimeError(
                "源文件损坏，播放不了（ffprobe 无法解析），已跳过不上传"
            )

        output_files = [media_file]
        stage = "切片"
        if (
            is_video(media_file)
            and file_size(media_file) > SPLIT_SIZE_MB * 1024 * 1024
        ):
            output_files = await split_video_ffmpeg(
                media_file,
                job_dir / "parts",
                status_message=status_message,
            )

        stage = "上传"
        caption = _caption_with_name(None, custom_name)
        if not caption:
            if _media_url_suffix(url) not in MEDIA_FILE_SUFFIXES:
                # 网页链接没有现成说明：取视频原标题当说明（取不到就留空）。
                caption = await fetch_webpage_title(url)
            else:
                # 直链：网址自带文件名时拿它当说明（-n 指定仍然优先）。
                caption = _name_from_url(url)
        await upload_media_group(
            output_files,
            target,
            caption=caption,
            status_message=status_message,
        )
        await edit_status(status_message, "✅ 转发完成")
        return True
    except Exception as e:
        logging.exception("Media URL job failed: %s", url)
        try:
            await edit_status(status_message, f"❌ {stage}失败：{e}")
        except Exception:
            pass
        return False
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


# ============================================================
# 链接转存
# ============================================================
async def run_transfer(event, link, status_message=None, cache_dir=None, custom_name=None):
    if not is_allowed(event.sender_id):
        return False

    user = get_user(event.sender_id)

    parsed = parse_message_link(link)

    if not parsed:
        return False

    peer, message_id = parsed
    target = user["target"]

    # 解析强制用户号标记和评论区参数
    force_user = " -r" in link
    with_comments = " -c" in link
    clean_link = link.replace(" -r", "").replace(" -c", "").strip()
    comment_id = parse_comment_id(clean_link)

    # 新任务优先复用已经存在的完整缓存；没有才创建新缓存目录。
    if cache_dir:
        task_dir = Path(cache_dir)
        mark_cache_in_use(task_dir)
    else:
        safe_peer = str(peer).replace("-", "n")
        task_dir = CACHE_DIR / f"task_{safe_peer}_{message_id}"
        task_dir.mkdir(parents=True, exist_ok=True)
        mark_cache_in_use(task_dir)

    try:
        if status_message is not None:
            await edit_status(
                status_message,
                "🔎 正在读取链接消息..."
            )

        set_job_stage("定位消息")
        # 智能三级回退 + 强制指定逻辑
        source_client = None
        source_peer = None
        source_message_id = None
        linked_message = None

        if comment_id is not None:
            # 分支 1：评论区专属（必须用个人号）
            if not user_available():
                await edit_status(
                    status_message,
                    "❌ 这是评论区链接，请先完成个人号登录（td_login.py）。"
                )
                return False

            source_peer, linked_message = await get_comment_message(peer, message_id, comment_id)
            source_message_id = comment_id
            source_client = user_td

            if source_peer is None or linked_message is None:
                await edit_status(
                    status_message,
                    "❌ 找不到评论消息。请确认普通账号能访问关联讨论群，且评论 ID 正确。"
                )
                return False
        else:
            # 普通频道/群组消息处理
            source_peer = peer
            source_message_id = message_id

            if force_user and user_available():
                # 分支 2：链接带了 -r，强制直接用个人号
                source_client = user_td
                linked_message = await get_linked_message(peer, message_id, source_client=source_client)
            else:
                # 分支 3：默认优先让 Bot 干活
                source_client = bot_td
                linked_message = await get_linked_message(peer, message_id, source_client=source_client)

                # 分支 4：智能回退（Bot 无权限且个人号可用，自动切个人号兜底重试）
                if not linked_message and user_available():
                    source_client = user_td
                    linked_message = await get_linked_message(peer, message_id, source_client=source_client)

            if not linked_message:
                await edit_status(
                    status_message,
                    "❌ 找不到这个消息。请确认 Bot 或普通账号有权限访问该群组/频道。"
                )
                return False

        if not msg_has_media(linked_message):
            logging.warning(
                "消息无媒体判定：peer=%s msg=%s content=%s via=%s",
                peer, message_id,
                (linked_message.get("content") or {}).get("@type"),
                "user" if source_client is user_td else "bot",
            )
            # 帖子本身无媒体时，带 -c 的频道帖子仍尝试转存评论区媒体
            if comment_id is None and with_comments:
                set_job_stage("评论区")
                sent_comments, _total_comments = await maybe_transfer_comments(
                    peer,
                    message_id,
                    target,
                    status_message=status_message,
                    source_client=source_client,
                )
                if sent_comments > 0:
                    await edit_status(
                        status_message,
                        f"帖子本身没有媒体；评论区已转发 {sent_comments} 组媒体。"
                    )
                    flush_comment_failure(event.sender_id, link)
                    return True
            await edit_status(
                status_message,
                "❌ 这个链接指向的消息没有媒体。"
            )
            return False

        # 带 -c 才在主贴传输前判断评论区能不能转，不行立即提示
        comments_state = "ok" if with_comments else "skip"
        if comment_id is None and with_comments:
            comments_state = await precheck_comments(
                peer,
                message_id,
                status_message=status_message,
                source_client=source_client,
            )

        set_job_stage("读取媒体组")
        # 第二步：如果是媒体组，精确探测同 media_album_id 的成员
        messages = await get_album_messages(
            source_peer,
            linked_message,
            source_client=source_client,
        )

        if not messages:
            await edit_status(
                status_message,
                "❌ 没有找到可转存的媒体。"
            )
            return False

        # 评论媒体按实际讨论群 Peer 和评论消息 ID 匹配缓存
        cached = find_cached_task(source_peer, source_message_id)
        if cached:
            cached_dir, cached_data, cached_files = cached
            # 刚创建的临时目录没有用处，直接释放；真正缓存进入占用状态。
            if task_dir.resolve() != cached_dir.resolve():
                safe_remove(task_dir)
                unmark_cache_in_use(task_dir)
            task_dir = cached_dir
            mark_cache_in_use(task_dir)
            cached_data["miss_count"] = 0
            cached_data["use_count"] = int(cached_data.get("use_count", 0)) + 1
            cached_data["last_used"] = time.time()
            _write_manifest(task_dir, cached_data)
            current_job = CURRENT_JOB_ID.get()
            already_sent = (
                current_job
                and str(cached_data.get("sending_target")) == str(target)
                and current_job in (
                    cached_data.get("sent_job_id"),
                    cached_data.get("sending_job_id"),
                )
            )
            await edit_status(
                status_message,
                f"♻️ 命中缓存：{len(cached_files)} 个文件\n"
                + ("本任务已发送，跳过重复上传。" if already_sent
                   else "开始上传...")
            )
            set_job_stage("上传")
            if not already_sent:
                cached_data["sending_job_id"] = current_job
                cached_data["sending_target"] = str(target)
                _write_manifest(task_dir, cached_data)
                await upload_media_group(
                    cached_files,
                    target,
                    caption=_caption_with_name(
                        clean_caption(
                            next((msg_caption(m) for m in messages
                                  if msg_caption(m)), None)),
                        custom_name,
                    ),
                    status_message=status_message,
                    kinds=cached_data.get("kinds")
                    or _derive_kinds_from_messages(cached_files, messages),
                )
                cached_data["sent_job_id"] = current_job
                _write_manifest(task_dir, cached_data)
            # 帖子转存完成后自动转存评论区媒体
            if comment_id is None and comments_state == "ok":
                sent_post = cached_data.get("sent_post") or {}
                cached_main_id = (
                    sent_post.get("id")
                    if str(sent_post.get("target")) == str(target)
                    else None)
                await maybe_transfer_comments(
                    peer,
                    message_id,
                    target,
                    status_message=status_message,
                    source_client=source_client,
                    main_post_id=cached_main_id,
                )
            if comment_id is None and with_comments:
                flush_comment_failure(event.sender_id, link)
            return len(messages) > 0

        if not ensure_cache_room(
            exclude=task_dir
        ):
            await edit_status(
                status_message,
                f"❌ 缓存已达到 {MAX_CACHE_GB} GB，无法开始任务。"
            )
            return False

        logging.info(
            "Transfer: user=%s peer=%s message=%s "
            "album=%s count=%s target=%s",
            event.sender_id,
            source_peer,
            source_message_id,
            msg_grouped_id(linked_message),
            len(messages),
            target,
        )

        # 不再单独发送“找到媒体”消息。
        # 直接更新任务状态消息，后续下载/上传进度继续编辑同一条消息。
        await edit_status(
            status_message,
            f"找到媒体：{len(messages)} 个\n"
            "开始下载..."
        )

        set_job_stage("下载")
        _count, main_post_id = await process_album(
            messages,
            target,
            task_dir,
            status_message=status_message,
            source_peer=source_peer,
            custom_name=custom_name,
            source_client=source_client,
        )

        # 帖子转存完成后自动转存评论区媒体
        if comment_id is None and comments_state == "ok":
            await maybe_transfer_comments(
                peer,
                message_id,
                target,
                status_message=status_message,
                source_client=source_client,
                main_post_id=main_post_id,
            )
        if comment_id is None and with_comments:
            flush_comment_failure(event.sender_id, link)
        return True

    except asyncio.CancelledError:
        # 不把任务取消转换成 False。
        # worker 会区分用户 /cancel 与机器人关闭/重启。
        raise

    except (ConnectionError, asyncio.TimeoutError) as e:
        # 连接断开/请求超时：不计入最终失败，交给 worker 重新排队。
        logging.warning(
            "Telegram/network interruption; keeping job for retry: %s: %s",
            type(e).__name__,
            e,
        )
        raise RetryableTransferError(str(e)) from e

    except TdError as e:
        if e.is_flood:
            wait = e.flood_seconds() or 0
            await edit_status(
                status_message,
                f"⏳ Telegram 限流：等待 {wait} 秒。"
            )
            return False
        if e.code == 0 and "timeout" in (e.message or ""):
            logging.warning(
                "Telegram/network interruption; keeping job for retry: %s",
                e,
            )
            raise RetryableTransferError(str(e)) from e
        logging.exception("Transfer failed")
        stage = JOB_STAGES.get(CURRENT_JOB_ID.get()) or "处理"
        await edit_status(
            status_message,
            f"❌ {stage}失败：{e}\n\n详细日志：bot.log"
        )
        return False

    except Exception as e:
        logging.exception(
            "Transfer failed"
        )

        stage = JOB_STAGES.get(CURRENT_JOB_ID.get()) or "处理"
        await edit_status(
            status_message,
            f"❌ {stage}失败：{e}\n\n详细日志：bot.log"
        )

        return False

    finally:
        # 缓存不再在任务结束时删除；只有 /clearcache、连续多次未使用淘汰、
        # 或容量保底机制才会删除。
        unmark_cache_in_use(task_dir)
        release_cache_reservation(task_dir)

        # 只有完整且已登记 ready=True 的缓存允许保留。
        # 下载中断、下载失败、取消、异常等产生的未完成目录必须立即删除，
        # 防止半成品被后续任务误认为可复用缓存。
        try:
            manifest = _read_manifest(task_dir)
            if not manifest or not manifest.get("ready"):
                safe_remove(task_dir)
                logging.info("Removed incomplete cache: %s", task_dir)
        except Exception:
            logging.exception("Failed to clean incomplete cache: %s", task_dir)
            safe_remove(task_dir)

        # 不清理全局总状态消息的状态锁；后台任务结束后仍可能有其他任务继续更新同一条消息。


# ============================================================
# 命令
# ============================================================
async def restart_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return
    # 手动重启：先持久化队列再退出进程，systemd Restart=always 拉回，
    # 未完成任务启动后自动恢复排队。假运行时也能用它脱困。
    save_persistent_queue()
    await event.reply("🔄 正在重启机器人，未完成任务会自动恢复排队。")
    logging.warning(
        "Manual /restart by user=%s; exiting for systemd restart.",
        event.sender_id)
    threading.Timer(1, lambda: os._exit(0)).start()


async def start_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    get_user(event.sender_id)

    await event.reply(
        f"媒体转存 Bot（版本：{VERSION}）\n\n"
        "直接发送 Telegram 消息链接即可转存。\n\n"
        "【控制命令】\n"
        "/target - 设置你的目标频道\n"
        "/status - 查看设置\n"
        "/queue - 查看队列\n"
        "/cancel - 取消当前任务\n"
        "/cancelall - 取消你的全部任务\n"
        "/clearqueue - 清空任务队列（不删缓存）\n"
        "/clearcache - 手动清理缓存\n"
        "/failed - 查看失败任务\n"
        "/retry - 重试失败任务（/retry 编号 或 /retry all）\n"
        "/clearfailed - 清空失败记录（带编号只删一条）\n"
        "/range - 区间批量转发\n"
        "/pauserange - 暂停区间转发\n"
        "/cancelallrange - 取消区间转发并清空进度\n"
        "/resume - 继续区间转发\n"
        "/restart - 重启机器人（任务自动恢复）\n\n"
        "【链接格式与高级玩法】\n"
        "🔗 默认转存（自动智能分配身份）：\n"
        "https://t.me/channel/123\n"
        "https://t.me/c/1234567890/123\n\n"
        "👤 强制提权（强制使用个人号下载）：\n"
        "在链接最后加上空格和 -r\n"
        "https://t.me/channel/123 -r\n\n"
        "💬 带评论区（默认不转评论区，需要时加参数）：\n"
        "在链接最后加上空格和 -c，连评论区媒体一起转\n"
        "https://t.me/channel/123 -c\n\n"
        "🏷 手动命名（TG 链接与媒体直链通用，/range 不用）：\n"
        "在链接最后加上空格和 -n 名字，名字写进文字说明\n"
        "https://t.me/channel/123 -n 我的视频\n"
        "原帖没说明就用该名当说明，有说明在末尾另起一行附加\n\n"
        "🚀 区间批量转发（未限制转发的频道，个人号原生转发，不下载不上传）：\n"
        "/range 起始链接 结束链接\n"
        "/range 起始链接 end\n"
        "/range 起始链接 结束链接 -c（连评论区一并转发，不加只搬主贴）\n\n"
        "🎬 媒体直链：直接发送 m3u8 / mpd / mp4 等视频直链或图片直链，"
        "自动下载并转发（视频取最高画质、自动带封面图）\n"
        "链接后加 -n 名字 可手动命名：名字写进转发内容的文字说明\n\n"
        "🌐 网页链接：直接发送视频网页链接（YouTube、PornHub 等站点），"
        "自动提取下载并转发；默认用视频原标题当说明，"
        "加 -n 名字 则以该名为准"
    )


# /target 设置时校验目标类型（频道/超级群/普通群）
async def describe_target_chat(peer_id):
    """查目标 ID 是频道、超级群还是普通群。

    返回 (类型名, 标题)；查不到返回 (None, 原因)。
    先用个人号查（转发/下载都走它，目标一般它在里面），
    再用机器人号查；两个号都查不到时不存、不改，只报原因。
    """
    last_error = None
    for candidate in (user_td, bot_td):
        if candidate is None:
            continue
        try:
            chat_id = await resolve_chat_id(candidate, peer_id)
            chat = await candidate.get_chat(chat_id)
        except Exception as exc:  # noqa: BLE001 - 只记原因，换下一个号查
            last_error = exc
            continue
        title = chat.get("title") or ""
        ctype = (chat.get("type") or {}).get("@type")
        if ctype == "chatTypeSupergroup":
            if chat["type"].get("is_channel"):
                return "频道", title
            return "超级群", title
        if ctype == "chatTypeBasicGroup":
            return "普通群", title
        return "未知类型", title
    return None, f"两个号都查不到（{last_error}），可能还没被拉进去"


async def target_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    user = get_user(event.sender_id)
    target = event.pattern_match.group(1)

    if not target:
        current = user.get("target", DEFAULT_TARGET_CHAT_ID)
        await event.reply(
            f"你当前的目标频道/群组：{current}\n"
            f"默认目标频道/群组：{DEFAULT_TARGET_CHAT_ID}\n"
            "用法：\n"
            "/target -1001234567890（设置新目标）\n"
            "/target default（恢复默认目标）"
        )
        return

    # /target default 恢复默认目标
    if target == "default":
        label, extra = await describe_target_chat(DEFAULT_TARGET_CHAT_ID)
        user["target"] = DEFAULT_TARGET_CHAT_ID
        save_users(USERS)

        if label is None:
            await event.reply(
                f"⚠️ 已恢复默认目标：{DEFAULT_TARGET_CHAT_ID}，"
                f"但类型查不到（{extra}），发不进去时先确认号已在里面"
            )
        else:
            suffix = f"（{extra}）" if extra else ""
            await event.reply(
                f"✅ 已恢复默认目标{label}：{DEFAULT_TARGET_CHAT_ID}{suffix}"
            )
        return

    label, extra = await describe_target_chat(int(target))
    if label is None:
        await event.reply(
            f"⚠️ 没设置：目标 {target} 类型查不到（{extra}），"
            "先把号拉进去再设，当前目标没变"
        )
        return

    user["target"] = int(target)
    save_users(USERS)

    suffix = f"（{extra}）" if extra else ""
    await event.reply(
        f"✅ 已设置目标{label}：{target}{suffix}"
    )


# 区间批量转发命令 /range /pauserange /resume /cancelallrange
async def range_handler(event):
    if not is_allowed(event.sender_id):
        return

    if not user_available():
        await event.reply(
            "❌ 区间转发需要先完成个人号登录（原生转发由个人号执行）。"
        )
        return

    if USER_SESSION_LOCKED:
        await event.reply(
            "❌ 个人号已在另一个进程中运行，本进程未重复开启，无法执行区间转发。"
        )
        return

    if range_running:
        await event.reply("⚠️ 当前已有区间转发在运行，发送 /pauserange 可暂停、/cancelallrange 可取消。")
        return

    raw = (event.pattern_match.group(1) or "").strip()
    # 评论区改为显式开启：带 -c 才一并转发，不带只搬主贴。
    # （旧参数 -m 已移除；习惯性写上会被当无效词忽略，结果一样是跳过。）
    flag_c = bool(re.search(r"(?<!\S)-c(?!\S)", raw))
    skip_comments = not flag_c
    tokens = [t for t in raw.split() if t not in ("-m", "-c")]

    if not tokens:
        await event.reply(
            "用法：\n"
            "/range <起始链接> <结束链接|结束ID|end> [-c]\n"
            "/range <单个链接> [-c]：只转这一条，是媒体组时自动整组转\n"
            "-c 表示连评论区一并转发；不加只搬主贴。"
        )
        return

    parsed_start = parse_message_link(tokens[0])
    if not parsed_start:
        await event.reply("❌ 第一个参数不是有效的消息链接。")
        return
    src_peer, start_id = parsed_start

    if len(tokens) == 1:
        # 单个链接也转：是媒体组时自动展开整组——把结束点扩到
        # 组内最大 ID、起始点改成最小 ID；普通单条则终点就是它自己。
        # 下面按区间流程照常转发。
        single_msg = await get_linked_message(
            src_peer, start_id, source_client=user_td)
        if single_msg is not None and msg_grouped_id(single_msg):
            members = await get_album_messages(
                src_peer, single_msg, source_client=user_td)
            member_ids = [msg_id(m) for m in members if m]
            if member_ids:
                tokens = [tokens[0], str(max(member_ids))]
                start_id = min(member_ids)
        if len(tokens) == 1:
            tokens.append(str(start_id))

    end_token = tokens[1].strip().lower()
    if end_token in ("end", "all", "latest"):
        end_id = None
    elif end_token.isdigit():
        end_id = int(end_token)
    else:
        parsed_end = parse_message_link(tokens[1])
        if not parsed_end:
            await event.reply("❌ 第二个参数不是有效的消息链接、数字 ID 或 end。")
            return
        end_id = parsed_end[1]

    if end_id is not None and end_id < start_id:
        await event.reply("❌ 结束 ID 不能小于起始 ID。")
        return

    user = get_user(event.sender_id)
    dst_peer = user["target"]

    status_message = await event.reply(
        "🚀 开始区间批量转发\n"
        f"• 起点：{start_id}\n"
        f"• 终点：{end_id if end_id is not None else '最新'}\n"
        f"• 目标：{dst_peer}\n"
        f"• 评论区：{'跳过' if skip_comments else '一并转发'}"
    )

    asyncio.create_task(
        run_range_forward(
            src_peer,
            dst_peer,
            start_id,
            end_id,
            skip_comments,
            status_message,
        )
    )


async def range_pause_handler(event):
    if not is_allowed(event.sender_id):
        return

    if range_running:
        range_cancel_event.set()
        await event.reply(
            "⏳ 正在完成当前批次后暂停，进度会保存，之后可 /resume 继续。"
        )
    else:
        await event.reply("当前没有正在运行的区间转发。")


async def range_cancelall_handler(event):
    if not is_allowed(event.sender_id):
        return

    global range_discard_state
    if range_running:
        range_discard_state = True
        range_cancel_event.set()
        await event.reply(
            "⏳ 正在取消区间转发：当前批次处理完后停止，并清空进度。"
        )
        return
    if load_range_state():
        clear_range_state()
        await event.reply("🧹 已清空保存的区间转发进度。")
    else:
        await event.reply("当前没有可清空的区间转发。")


async def range_resume_handler(event):
    if not is_allowed(event.sender_id):
        return

    if range_running:
        await event.reply("⚠️ 当前已有区间转发在运行。")
        return

    if not user_available():
        await event.reply("❌ 区间转发需要先完成个人号登录。")
        return

    if USER_SESSION_LOCKED:
        await event.reply(
            "❌ 个人号已在另一个进程中运行，本进程未重复开启，无法执行区间转发。"
        )
        return

    state = load_range_state()
    if not state:
        await event.reply("没有找到未完成的区间转发任务。")
        return

    status_message = await event.reply(
        f"▶️ 从 {int(state.get('last_id', 0)) + 1} 继续区间转发..."
    )

    asyncio.create_task(
        run_range_forward(
            state["src"],
            state["dst"],
            int(state["start_id"]),
            state.get("end_id"),
            bool(state.get("skip_comments", False)),
            status_message,
        )
    )


async def status_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    user = get_user(event.sender_id)
    jobs = USER_JOBS.get(event.sender_id, [])
    running = 0
    queued = 0

    for jid in jobs:
        job = JOBS.get(jid)
        if not job:
            continue
        if job.status == "运行中":
            running += 1
        elif job.status == "排队中":
            queued += 1

    await event.reply(
        f"版本：{VERSION}\n"
        f"目标频道：{user['target']}\n"
        f"缓存：{cache_size_gb():.2f}/{MAX_CACHE_GB} GB\n"
        f"视频分片阈值：{SPLIT_SIZE_MB} MB\n"
        f"媒体组探测范围：前后各 {GROUP_PROBE_RADIUS} 个消息 ID\n"
        f"并发上限：{MAX_CONCURRENT_TASKS}\n"
        f"你的任务：运行中 {running} 个，排队中 {queued} 个\n"
        f"全局队列等待：{JOB_QUEUE.qsize()} 个"
    )


async def queue_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    # /queue 是查看命令：每次查看时都重新建立总状态盒子。
    # 先删除旧盒子，再把新的状态消息发到当前 /queue 消息下面，确保总在最下面。
    try:
        await create_or_move_global_status(event=event, force_new=True)
    except Exception:
        logging.exception("Failed to rebuild global status message for /queue.")

    jobs = USER_JOBS.get(event.sender_id, [])
    lines = []

    for index, jid in enumerate(jobs, 1):
        job = JOBS.get(jid)
        if not job:
            continue
        if job.status not in ("运行中", "排队中"):
            continue

        short_id = job.job_id[:8]
        link = job.link.strip()
        if len(link) > 55:
            link = link[:52] + "..."

        if job.status == "运行中":
            state = "▶️ 运行中"
        else:
            state = "⏳ 排队中"

        lines.append(f"{index}. {state} [{short_id}]\n{link}")

    if not lines:
        await event.reply("你当前没有运行中或排队中的任务。")
        return

    await event.reply(
        f"📋 你的任务队列\n"
        f"并发上限：{MAX_CONCURRENT_TASKS}\n\n" +
        "\n\n".join(lines)
    )


async def cancel_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return
    await event.reply("请在状态列表直接点击 /cancel_xxxxxxxx 的快捷命令以精准取消对应任务。")


async def cancel_specific_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return
    short_id = event.pattern_match.group(1)
    jobs = USER_JOBS.get(event.sender_id, [])

    for jid in jobs:
        if jid.startswith(short_id):
            job = JOBS.get(jid)
            if not job:
                continue
            if job.status in ("运行中", "排队中") and not job.cancelled:
                job.cancelled = True
                if job.status == "运行中":
                    if job.task and not job.task.done():
                        job.task.cancel()
                    await event.reply(f"🛑 已取消运行中的任务 [{short_id}]\n已完成的缓存将保留以便后续复用。")
                else:
                    job.status = "已取消"
                    release_cache_reservation(job.cache_dir)
                    JOBS.pop(job.job_id, None)
                    if jid in jobs:
                        jobs.remove(jid)
                    if not jobs:
                        USER_JOBS.pop(event.sender_id, None)
                    global BATCH_CANCELLED
                    BATCH_CANCELLED += 1
                    await event.reply(f"🛑 已取消排队任务 [{short_id}]")
                ensure_queue_workers()
                save_persistent_queue()
                await refresh_global_status()
                return

    await event.reply(f"⚠️ 找不到可以取消的任务 [{short_id}]。它可能已经完成或被清除。")


async def cancelall_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    jobs = USER_JOBS.get(event.sender_id, [])
    cancelled_running = 0
    cancelled_queued = 0

    for jid in jobs:
        job = JOBS.get(jid)
        if not job:
            continue

        if job.status == "运行中":
            job.cancelled = True
            cancelled_running += 1
            if job.task and not job.task.done():
                job.task.cancel()

        elif job.status == "排队中":
            job.cancelled = True
            job.status = "已取消"
            release_cache_reservation(job.cache_dir)
            cancelled_queued += 1

    total = cancelled_running + cancelled_queued

    ensure_queue_workers()
    save_persistent_queue()
    await refresh_global_status()

    if total:
        await event.reply(
            f"🛑 已取消全部任务：{total} 个\n"
            f"运行中：{cancelled_running} 个\n"
            f"排队中：{cancelled_queued} 个\n"
            "运行中任务取消后，已完成的缓存会保留以便后续复用。"
        )
    else:
        await event.reply("你当前没有运行中或排队中的任务。")


async def clearqueue_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    running_tasks = []
    for job in list(JOBS.values()):
        job.cancelled = True
        if job.task and not job.task.done():
            job.task.cancel()
            running_tasks.append(job.task)
        release_cache_reservation(job.cache_dir)

    # 先等待正在运行的传输任务真正退出，再清空内存和持久化队列，
    # 避免 worker 在清空之后又把“取消”状态写回 queue.json。
    if running_tasks:
        await asyncio.gather(*running_tasks, return_exceptions=True)

    JOBS.clear()
    USER_JOBS.clear()
    JOB_STATUS_TEXTS.clear()

    while not JOB_QUEUE.empty():
        try:
            JOB_QUEUE.get_nowait()
            JOB_QUEUE.task_done()
        except asyncio.QueueEmpty:
            break

    global BATCH_TOTAL, BATCH_COMPLETED, BATCH_FAILED, BATCH_CANCELLED, FAILED_TASKS
    BATCH_TOTAL = BATCH_COMPLETED = BATCH_FAILED = BATCH_CANCELLED = 0
    ensure_queue_workers()
    save_persistent_queue()
    await refresh_global_status()
    await event.reply("🧹 任务队列已全部清空。\n缓存不会删除。")


async def failed_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    user_id = int(event.sender_id)
    items = [
        item
        for item in FAILED_TASKS
        if int(item.get("user_id", 0) or 0) == user_id and item.get("link")
    ]

    if not items:
        await event.reply("当前没有失败任务链接。")
        return

    lines = [f"❌ 失败任务：{len(items)} 个", ""]
    for index, item in enumerate(items, 1):
        lines.append(f"{index}. {item.get('link', '')}")
        error = str(item.get("error") or "").strip()
        if error:
            lines.append(f"   原因：{error}")
    lines.append("")
    lines.append("回复 /retry 编号 重试单条，或 /retry all 全部重试。")

    text = "\n".join(lines)
    for start in range(0, len(text), 3800):
        await event.reply(text[start:start + 3800], link_preview=False)


async def retry_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    global BATCH_TOTAL, BATCH_COMPLETED, BATCH_FAILED, BATCH_CANCELLED
    global GLOBAL_LAST_USER_MESSAGE_ID, GLOBAL_STATUS_CHAT_ID

    user_id = int(event.sender_id)
    mine = [
        item
        for item in FAILED_TASKS
        if int(item.get("user_id", 0) or 0) == user_id and item.get("link")
    ]
    if not mine:
        await event.reply("当前没有失败任务可重试。")
        return

    arg = (event.pattern_match.group(1) or "").strip().lower()
    if arg == "all":
        chosen = list(mine)
    elif arg.isdigit():
        index = int(arg)
        if not 1 <= index <= len(mine):
            await event.reply(f"编号超出范围：你共有 {len(mine)} 条失败记录。")
            return
        chosen = [mine[index - 1]]
    else:
        await event.reply("用法：/retry 编号（编号见 /failed），或 /retry all 全部重试。")
        return

    # 先从存档里摘掉要重试的：重试成功就自动销账，再失败会重新记一条。
    chosen_ids = {id(item) for item in chosen}
    FAILED_TASKS[:] = [item for item in FAILED_TASKS if id(item) not in chosen_ids]

    # 与发新链接相同的开批与状态消息处理。
    if active_job_count() == 0:
        BATCH_TOTAL = BATCH_COMPLETED = BATCH_FAILED = BATCH_CANCELLED = 0
        JOB_STATUS_TEXTS.clear()

    GLOBAL_LAST_USER_MESSAGE_ID = event.id
    GLOBAL_STATUS_CHAT_ID = int(event.chat_id or event.sender_id)
    await create_or_move_global_status(event, force_new=True)

    for item in chosen:
        job_id = uuid.uuid4().hex
        job = TransferJob(
            job_id=job_id,
            user_id=user_id,
            link=item["link"],
            event=event,
            kind=item.get("kind") or _infer_failed_kind(item),
            custom_name=item.get("custom_name"),
        )
        JOBS[job_id] = job
        USER_JOBS.setdefault(user_id, []).append(job_id)
        BATCH_TOTAL += 1
        ensure_queue_workers()
        await JOB_QUEUE.put(job)

    save_persistent_queue()
    await event.reply(f"🔁 已重新入队 {len(chosen)} 条失败任务。")


async def clearfailed_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    user_id = int(event.sender_id)
    arg = (event.pattern_match.group(1) or "").strip()

    if arg:
        # 带编号只删一条，编号与 /failed、/retry 共用同一套。
        if not arg.isdigit():
            await event.reply(
                "用法：/clearfailed 编号（编号见 /failed）只删一条；"
                "不带编号清空全部。")
            return
        mine = [
            item
            for item in FAILED_TASKS
            if int(item.get("user_id", 0) or 0) == user_id and item.get("link")
        ]
        index = int(arg)
        if not 1 <= index <= len(mine):
            await event.reply(f"编号超出范围：你共有 {len(mine)} 条失败记录。")
            return
        target_item = mine[index - 1]
        FAILED_TASKS.remove(target_item)
        save_persistent_queue()
        await event.reply(
            f"🧹 已删除第 {index} 条失败记录：\n{target_item.get('link')}")
        return

    before = len(FAILED_TASKS)
    FAILED_TASKS[:] = [
        item
        for item in FAILED_TASKS
        if int(item.get("user_id", 0) or 0) != user_id
    ]
    removed = before - len(FAILED_TASKS)
    save_persistent_queue()
    if removed:
        await event.reply(f"🧹 已清空你的失败记录：{removed} 条。")
    else:
        await event.reply("当前没有你的失败记录。")


async def clearcache_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    # 只要还有运行中/排队任务，就禁止清空整个 cache，避免误删正在使用的文件。
    active = [
        job for job in JOBS.values()
        if job.status in ("运行中", "排队中") and not job.cancelled
    ]

    if active:
        await event.reply(
            f"⚠️ 当前还有 {len(active)} 个任务正在运行/排队。\n"
            "请先使用 /cancelall，再执行 /clearcache。"
        )
        return

    ensure_queue_workers()
    before = cache_size_gb()
    cleanup_old_tasks()
    after = cache_size_gb()

    await event.reply(
        f"🧹 缓存清理完成。\n"
        f"清理前：{before:.2f} GB\n"
        f"清理后：{after:.2f} GB"
    )



def parse_link_tasks(text):
    """把一条消息切成逐个任务：按链接出现顺序，每条链接只取它后面
    到下一条链接之间的 -n 名字，复制一堆任务一次发也能分开下载。"""
    text = text or ""
    found = []  # (start, end, kind, link)
    for match in MEDIA_URL_RE.finditer(text):
        found.append((match.start(), match.end(), "media", match.group(0)))
    for match in TG_LINK_RE.finditer(text):
        if parse_message_link(match.group(0)):
            found.append(
                (match.start(), match.end(), "tg", match.group(0).strip()))
    spans = [(start, end) for start, end, _, _ in found]
    for match in WEB_URL_RE.finditer(text):
        url = match.group(0).rstrip(").,，。、;；:：!！?？]}>\"'")
        if not url or "t.me/" in url or parse_message_link(url):
            continue
        if any(match.start() < end and start < match.end()
               for start, end in spans):
            continue
        found.append((match.start(), match.start() + len(url), "web", url))
    found.sort(key=lambda item: item[0])

    tasks = []
    seen = set()
    for index, (start, end, kind, link) in enumerate(found):
        if link in seen:
            continue
        seen.add(link)
        tail_end = found[index + 1][0] if index + 1 < len(found) else len(text)
        tail = text[end:tail_end]
        custom_name = None
        name_match = re.search(r"(?:^|[\s。，、；：])\s*-n\s+(.+)", tail, re.DOTALL)
        if name_match:
            # 名字只取一行，避免把下一条任务前的用户名等文字串进来
            custom_name = name_match.group(1).split("\n")[0].strip() or None
        flag_zone = re.split(r"(?:^|[\s。，、；：])\s*-n\s+", tail, maxsplit=1)[0]
        tasks.append({
            "kind": kind,
            "link": link,
            "custom_name": custom_name,
            "tail": tail,
            "with_comments": bool(re.search(r"(?:^|[\s。，、；：])-c(?:\s|$)", flag_zone)),
            "force_user": bool(re.search(r"(?:^|[\s。，、；：])-r(?:\s|$)", flag_zone)),
        })
    return tasks


async def link_handler(event):
    global BATCH_TOTAL, BATCH_COMPLETED, BATCH_FAILED, BATCH_CANCELLED
    global GLOBAL_STATUS_MESSAGE, GLOBAL_STATUS_CHAT_ID, GLOBAL_STATUS_MESSAGE_ID, GLOBAL_LAST_USER_MESSAGE_ID

    if not is_allowed(event.sender_id):
        return
    if event.raw_text.startswith("/"):
        return

    # 一条消息可复制一堆任务：逐个链接切分，各带自己的 -n 名字，
    # 按贴的顺序入队分开下载（媒体直链/网页链接/TG 链接同一队列）。
    tasks = parse_link_tasks(event.raw_text)
    if not tasks:
        return

    # 如果上一批已经全部结束，新来的链接开启新的一批统计。
    # 失败存档不随批次清空，只由 /clearfailed 手动清或超上限自动滚动。
    if active_job_count() == 0:
        BATCH_TOTAL = BATCH_COMPLETED = BATCH_FAILED = BATCH_CANCELLED = 0
        JOB_STATUS_TEXTS.clear()

    GLOBAL_LAST_USER_MESSAGE_ID = event.id
    GLOBAL_STATUS_CHAT_ID = int(event.chat_id or event.sender_id)

    # 状态消息永远移动到“最新链接”下面。
    await create_or_move_global_status(event, force_new=True)

    for task in tasks:
        kind = task["kind"]
        link = task["link"]
        cached_dir = None
        if kind == "tg":
            parsed = parse_message_link(link)
            if not parsed:
                continue
            peer, message_id = parsed
            if task["force_user"] and not link.endswith(" -r"):
                link += " -r"
            if task["with_comments"] and not link.endswith(" -c"):
                link += " -c"
            # 评论链接尚未解析讨论群，不能用频道帖子 ID 预登记缓存
            cached_dir = (
                None
                if parse_comment_id(link) is not None
                else note_new_cache_task(peer, message_id)
            )
        job_id = uuid.uuid4().hex
        job = TransferJob(
            job_id=job_id,
            user_id=event.sender_id,
            link=link,
            event=event,
            kind=kind,
            cache_dir=str(cached_dir) if cached_dir else None,
            custom_name=task["custom_name"],
        )
        if cached_dir:
            reserve_cache(cached_dir)
        JOBS[job_id] = job
        USER_JOBS.setdefault(event.sender_id, []).append(job_id)
        BATCH_TOTAL += 1
        ensure_queue_workers()
        await JOB_QUEUE.put(job)


    save_persistent_queue()
    await refresh_global_status()


async def transfer_worker(worker_id):
    logging.info("Queue worker %s started.", worker_id)

    while True:
        job = await JOB_QUEUE.get()
        interrupted = False
        try:
            if job.cancelled or job.status == "已取消":
                release_cache_reservation(job.cache_dir)
                JOBS.pop(job.job_id, None)
                save_persistent_queue()
                continue

            job.status = "运行中"
            save_persistent_queue()
            await refresh_global_status()

            logging.info(
                "Queue worker %s starting job=%s user=%s running=%s/%s",
                worker_id, job.job_id, job.user_id,
                sum(1 for item in JOBS.values() if item.status == "运行中"),
                MAX_CONCURRENT_TASKS,
            )

            # 永远取当前唯一总状态消息，而不是任务创建时的旧消息。
            job.status_message = GLOBAL_STATUS_MESSAGE
            token = CURRENT_JOB_ID.set(job.job_id)
            try:
                if job.kind in ("media", "web"):
                    job.task = asyncio.create_task(
                        run_media_url_job(
                            job.link,
                            get_user(job.user_id)["target"],
                            GLOBAL_STATUS_MESSAGE,
                            custom_name=job.custom_name,
                        )
                    )
                else:
                    job.task = asyncio.create_task(
                        run_transfer(
                            job.event, job.link, GLOBAL_STATUS_MESSAGE,
                            job.cache_dir, custom_name=job.custom_name,
                        )
                    )
            finally:
                CURRENT_JOB_ID.reset(token)

            result = False
            retryable = False
            try:
                result = await job.task
            except RetryableTransferError as e:
                # 网络/Telegram 连接问题：保留任务重试，但有上限；
                # 超限进失败存档，不无限回队占满单 worker
                # （2026-12-30：超时任务循环 8 小时）。
                job.retry_count += 1
                if job.retry_count > MAX_RETRYABLE_REQUEUES:
                    retryable = False
                    result = False
                    JOB_STATUS_TEXTS[job.job_id] = (
                        f"重试 {MAX_RETRYABLE_REQUEUES} 次仍中断：{e}")
                    logging.error(
                        "Job retry exhausted (%s/%s), marking failed: %s (%s)",
                        job.retry_count, MAX_RETRYABLE_REQUEUES,
                        job.job_id, e)
                else:
                    retryable = True
                    job.status = "排队中"
                    logging.warning(
                        "Job kept for retry %s/%s after Telegram/network "
                        "interruption: %s (%s)",
                        job.retry_count, MAX_RETRYABLE_REQUEUES,
                        job.job_id, e)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    interrupted = True
                    job.status = "运行中"
                    save_persistent_queue()
                    logging.warning(
                        "Job interrupted by bot shutdown/restart; "
                        "preserving: %s", job.job_id)
                    raise
                if job.cancelled:
                    # 用户 /cancelall 取消运行任务：只取消任务，
                    # worker 必须继续跑下一个，不能误判 shutdown 退出。
                    interrupted = False
                    logging.info(
                        "Job cancelled by user: %s", job.job_id)
                else:
                    # systemd restart、机器人关闭或进程退出时：
                    # 不把当前任务转换成“失败”。保持运行中并持久化，
                    # 下一次启动会自动恢复为排队中。
                    interrupted = True
                    logging.warning(
                        "Job interrupted by bot shutdown/restart; "
                        "preserving: %s", job.job_id)
                    # worker 自己被取消时必须把取消传下去：吞掉会让
                    # worker 回到队列等待、main 的 gather 永远等不到，
                    # 进程假运行、队列再也不动（2026-12-25 卡死根因）。
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        job.status = "运行中"
                        save_persistent_queue()
                        raise
            except Exception:
                logging.exception("Unhandled job exception: %s", job.job_id)

            global BATCH_COMPLETED, BATCH_FAILED, BATCH_CANCELLED
            if job.cancelled:
                job.status = "已取消"
                BATCH_CANCELLED += 1
            elif interrupted:
                job.status = "运行中"
            elif retryable:
                job.status = "排队中"
            elif result is True:
                job.status = "已完成"
                BATCH_COMPLETED += 1
                # 同一链接的历史失败记录自动销账（本任务刚记下的评论区失败除外）。
                FAILED_TASKS[:] = [
                    item for item in FAILED_TASKS
                    if not (
                        int(item.get("user_id", 0) or 0) == int(job.user_id)
                        and item.get("link") == job.link
                        and item.get("job_id") != job.job_id
                    )
                ]
            else:
                job.status = "失败"
                BATCH_FAILED += 1
                append_failed_task({
                    "job_id": job.job_id,
                    "user_id": int(job.user_id),
                    "link": job.link,
                    "error": (JOB_STATUS_TEXTS.get(job.job_id) or "").strip()[:300],
                    "kind": job.kind,
                    "custom_name": job.custom_name,
                })
                logging.error("Job failed: %s", job.job_id)

        finally:
            job.task = None
            JOB_QUEUE.task_done()
            release_cache_reservation(job.cache_dir)

            # 只有真正完成/失败/主动取消的任务才从活动队列删除。
            # 运行中/排队中必须保留在 queue.json。
            if job.status in ("已完成", "已取消", "失败"):
                JOB_STATUS_TEXTS.pop(job.job_id, None)
                JOB_STAGES.pop(job.job_id, None)
                JOB_COMMENT_ERRORS.pop(job.job_id, None)
                JOBS.pop(job.job_id, None)
                user_list = USER_JOBS.get(job.user_id, [])
                if job.job_id in user_list:
                    user_list.remove(job.job_id)
                if not user_list:
                    USER_JOBS.pop(job.user_id, None)

            save_persistent_queue()
            await refresh_global_status()

            logging.info(
                "Queue worker %s finished job=%s status=%s",
                worker_id, job.job_id, job.status,
            )

            # 网络/Telegram 临时中断时，worker 仍在运行则重新放回 FIFO。
            # 如果整个进程正在退出，不会执行到这里的下一轮；queue.json 已保留任务，
            # 下一次启动会自动恢复。
            if interrupted:
                # 进程正在退出：停 worker，不启动下一个任务。
                # 当前任务已保留在 queue.json，下次启动自动恢复。
                logging.info("Queue worker %s stopping (shutdown).", worker_id)
                return
            if job.status == "排队中" and not job.cancelled:
                await asyncio.sleep(RETRYABLE_REQUEUE_DELAY)
                ensure_queue_workers()
                await JOB_QUEUE.put(job)


# ============================================================
# 消息分发（机器人号 TDLib updateNewMessage -> 命令/链接处理）
# ============================================================
COMMAND_ROUTES = [
    (re.compile(r"^/start$"), start_handler),
    (re.compile(r"^/target(?:\s+(-100\d+|default))?$"), target_handler),
    (re.compile(r"^/range(?:\s+(.+))?$"), range_handler),
    (re.compile(r"^/pauserange$"), range_pause_handler),
    (re.compile(r"^/cancelallrange$"), range_cancelall_handler),
    (re.compile(r"^/resume$"), range_resume_handler),
    (re.compile(r"^/status$"), status_handler),
    (re.compile(r"^/queue$"), queue_handler),
    (re.compile(r"^/cancel$"), cancel_handler),
    (re.compile(r"^/cancel_([a-f0-9]{8})$"), cancel_specific_handler),
    (re.compile(r"^/cancelall$"), cancelall_handler),
    (re.compile(r"^/clearqueue$"), clearqueue_handler),
    (re.compile(r"^/failed$"), failed_handler),
    (re.compile(r"^/retry(?:\s+(\S+))?$"), retry_handler),
    (re.compile(r"^/clearfailed(?:\s+(\S+))?$"), clearfailed_handler),
    (re.compile(r"^/clearcache$"), clearcache_handler),
    (re.compile(r"^/restart$"), restart_handler),
]


async def dispatch_event(event):
    text = event.raw_text or ""
    if text.startswith("/"):
        for pattern, handler in COMMAND_ROUTES:
            m = pattern.match(text)
            if m:
                event.pattern_match = m
                await handler(event)
                return
        return
    await link_handler(event)


def _message_text(message):
    content = message.get("content") or {}
    ctype = content.get("@type")
    if ctype == "messageText":
        return (content.get("text") or {}).get("text") or ""
    caption = content.get("caption") or {}
    return caption.get("text") or ""


_main_loop = None


def _on_bot_update(update):
    """机器人号 TDLib 更新入口（在 TDLib 接收线程里调用，转回主循环）。"""
    if update.get("@type") != "updateNewMessage":
        return
    message = update.get("message") or {}
    if message.get("is_outgoing"):
        return
    text = _message_text(message)
    if not text:
        return
    event = Event(message, text)
    if bot_td is not None and bot_td.me and event.sender_id == int(bot_td.me.get("id") or 0):
        return
    if _main_loop is not None:
        asyncio.run_coroutine_threadsafe(dispatch_event(event), _main_loop)


async def register_bot_commands():
    """注册 Telegram 原生命令菜单，输入 / 时自动显示命令。"""
    commands = [
        ("start", "开始使用"),
        ("target", "设置转存目标"),
        ("range", "区间批量转发"),
        ("pauserange", "暂停区间转发"),
        ("cancelallrange", "取消区间转发并清空进度"),
        ("resume", "继续区间转发"),
        ("status", "查看状态"),
        ("queue", "查看任务队列"),
        ("cancel", "取消一个任务"),
        ("cancelall", "取消全部任务"),
        ("clearqueue", "清空任务队列"),
        ("failed", "查看失败任务链接"),
        ("clearfailed", "清空失败记录"),
        ("clearcache", "清理残留缓存"),
        ("restart", "重启机器人（任务自动恢复）"),
    ]

    try:
        await bot_td.call({
            "@type": "setCommands",
            "scope": {"@type": "botCommandScopeDefault"},
            "language_code": "",
            "commands": [
                {"@type": "botCommand", "command": name, "description": desc}
                for name, desc in commands
            ],
        })
        logging.info("Telegram bot command menu registered.")
    except Exception:
        logging.exception("Failed to register Telegram bot command menu.")


def check_external_tools():
    """启动自检：媒体下载依赖的外部命令缺失时在日志里写明影响。

    ffmpeg/ffprobe/curl/yt-dlp 缺失会影响直链与网页下载。
    缺失不阻止机器人启动，只打警告。
    """
    tools = {
        "ffmpeg": "视频切片与 yt-dlp 拉流",
        "ffprobe": "读取视频时长/尺寸",
        "curl": "图片直链下载",
    }
    for name, usage in tools.items():
        if shutil.which(name) is None:
            logging.warning("外部命令缺失：%s（影响：%s）", name, usage)
    # yt-dlp 是以当前 Python 的模块方式调用的（-m yt_dlp），查模块而非命令
    if importlib.util.find_spec("yt_dlp") is None:
        logging.warning("外部命令缺失：yt-dlp 模块（影响：m3u8/mpd/单文件直链与网页下载）")


# ============================================================
# 启动
# ============================================================
async def init_clients():
    """启动两个 TDLib 客户端。

    机器人号登录失败直接抛错（机器人本体不可用）；个人号未登录或
    被占用时降级为仅机器人号模式，只打日志不抛错。
    注意：个人号没登录过时不要创建它的 TDLib 客户端——客户端会占住
    数据库，反而让 td_login.py 打不开；登录完成后重启机器人即可启用。
    """
    global bot_td, user_td, USER_SESSION_LOCKED, _main_loop

    _main_loop = asyncio.get_running_loop()

    bot_td = TdClient("bot", TDLIB_ROOT / "bot", API_ID, API_HASH,
                      bot_token=BOT_TOKEN)
    if not await bot_td.start():
        raise RuntimeError("机器人号 TDLib 登录失败，请检查 BOT_TOKEN。")
    bot_td.on_update(_on_bot_update)

    if not _td_user_has_login():
        user_td = None
        logging.warning(
            "个人号 TDLib 未登录：请先在服务器上运行 td_login.py 登录一次，"
            "然后重启机器人；在此之前评论区、-r 强制、/range 不可用。")
        return

    if not acquire_user_session_lock():
        # 个人号已被另一个进程占用：本进程不再重复开启，机器人本体继续运行。
        USER_SESSION_LOCKED = True
        user_td = None
        logging.error(
            "个人号会话已被另一个进程占用，本进程不再重复开启个人号；"
            "需要个人号的功能（评论区等）在本进程不可用。"
        )
        return

    user_td = TdClient("user", TDLIB_ROOT / "user", API_ID, API_HASH)
    if not await user_td.start():
        logging.warning(
            "个人号 TDLib 启动未就绪（needs_login=%s），降级为仅机器人号模式。",
            user_td.needs_login,
        )


async def main():
    setup_logging()
    check_external_tools()
    acquire_single_instance()
    ensure_dirs()

    USERS.update(
        load_users()
    )

    logging.info("Starting Telegram media transfer bot (TDLib) v%s...", VERSION)
    logging.info("Cache limit: %s GB", MAX_CACHE_GB)
    logging.info("Video split size: %s MB", SPLIT_SIZE_MB)
    logging.info("Album probe radius: %s", GROUP_PROBE_RADIUS)
    logging.info("Max concurrent tasks: %s", MAX_CONCURRENT_TASKS)

    await init_clients()

    await register_bot_commands()

    # 从磁盘恢复任务：上次“运行中”统一回到排队，完整 ready=True 缓存可直接复用，
    # 未完成缓存会在 run_transfer 中被清理并重新下载。
    restored_jobs = load_persistent_queue()
    rebuild_job_indexes(restored_jobs)

    if restored_jobs:
        for job in restored_jobs:
            await JOB_QUEUE.put(job)
        try:
            await create_or_move_global_status(force_new=True)
            await refresh_global_status()
        except Exception:
            logging.exception("Failed to restore global status message.")

    me = bot_td.me or {}
    username = me.get("username")
    if not username:
        usernames = me.get("usernames") or {}
        active = usernames.get("active_usernames") or []
        username = active[0] if active else me.get("id")

    logging.info("Bot started: @%s (v%s)", username, VERSION)
    logging.info("Restored persistent jobs: %s", len(restored_jobs))
    logging.info("Starting FIFO queue workers: %s", MAX_CONCURRENT_TASKS)

    ensure_queue_workers(force=True)

    logging.info("Waiting for Telegram message links...")

    try:
        await asyncio.Event().wait()
    finally:
        global SHUTTING_DOWN
        SHUTTING_DOWN = True
        logging.info("Stopping queue workers...")

        # 退出清理超 10 秒硬退出兜底：队列已存盘、重启自动恢复，
        # 不让进程假运行堵住 systemd 拉起（2026-12-25 卡死修复）。
        def _force_exit():
            logging.error("Shutdown cleanup timed out; forcing exit.")
            os._exit(0)
        threading.Timer(10, _force_exit).start()

        for worker in QUEUE_WORKERS:
            worker.cancel()

        await asyncio.gather(
            *QUEUE_WORKERS,
            return_exceptions=True,
        )

        QUEUE_WORKERS.clear()

        # 退出时优雅关闭 TDLib 客户端，避免原生线程在进程退出时崩溃。
        for td in (user_td, bot_td):
            if td is not None:
                td.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Bot stopped.")
