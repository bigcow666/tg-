import asyncio
import importlib.util
import fcntl
from dataclasses import dataclass, field
import json
import logging
import os
import re
import shutil
import secrets
import subprocess
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

from telethon import TelegramClient, events, functions, types, utils
from telethon.sessions import MemorySession
# >>> 修改开始：支持 NEO 风格的 StringSession 用户授权
from telethon.sessions import StringSession
# <<< 修改结束
from telethon.errors import FloodWaitError
from telethon.errors import AuthKeyDuplicatedError
from telethon.errors.rpcerrorlist import FileReferenceExpiredError
from telethon.errors.rpcerrorlist import MsgIdInvalidError

# ============================================================
# 配置
# ============================================================
API_ID = 12345678
API_HASH = "PUT_YOUR_API_HASH_HERE"
BOT_TOKEN = "PUT_YOUR_BOT_TOKEN_HERE"

# >>> 修改开始：普通用户登录为可选项，默认关闭
ENABLE_USER_LOGIN = False
USER_SESSION_STRING = ""
# <<< 修改结束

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

# Album 诊断模式：
# False = 正常运行
# True = Album 发送失败后，逐个单独发送测试
ALBUM_DIAGNOSTIC_MODE = True

# Telegram 媒体组最多 10 个媒体。
# 为了避免 GetHistoryRequest，这里只用“精确消息 ID 查询”探测同组成员。
# 取链接消息前后各 30 个 ID，共 61 个精确 ID。
GROUP_PROBE_RADIUS = 30

# 同时运行的转存任务数量；超过这个数量的任务进入 FIFO 队列
MAX_CONCURRENT_TASKS = 1

# 单个大文件的 Telegram 分块下载设置
# 单文件 Telegram 分块下载：动态并发
DOWNLOAD_CONNECTIONS_MIN = 1
DOWNLOAD_CONNECTIONS_MAX = 4
DOWNLOAD_CONNECTIONS_STEP = 1
DOWNLOAD_CHUNK_SIZE = 512 * 1024  # 512 KiB
# 每个并发连接在一个探测批次里负责约 32 MiB。
# 批次完成后根据实际速度决定下一批使用多少连接。
DOWNLOAD_RANGE_PER_CONNECTION = 32 * 1024 * 1024
DOWNLOAD_PARALLEL_THRESHOLD_MB = 100
DOWNLOAD_SPEED_UP_RATIO = 1.05
DOWNLOAD_SPEED_DOWN_RATIO = 0.85

# 单个大文件 Telegram 上传：并行分块上传
# 大文件使用 Telegram upload.saveBigFilePart，默认 4 路并发。
UPLOAD_CONNECTIONS = 4
UPLOAD_PART_SIZE = 512 * 1024  # 512 KiB
UPLOAD_PARALLEL_THRESHOLD_MB = 10
UPLOAD_PART_RETRIES = 3
# 上传动态并发：每一批完成后测速，决定下一批路数
UPLOAD_CONNECTIONS_MIN = 4
UPLOAD_CONNECTIONS_MAX = 16
UPLOAD_CONNECTIONS_STEP = 4
UPLOAD_RANGE_PER_CONNECTION = 32 * 1024 * 1024  # 每路每批约 32 MiB
UPLOAD_SPEED_UP_RATIO = 1.05
UPLOAD_SPEED_DOWN_RATIO = 0.85

# >>> 修改开始：独立配置文件（与代码分离，放在代码目录之外，更新代码不覆盖）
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
            "ENABLE_USER_LOGIN",
            "USER_SESSION_STRING",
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
# <<< 修改结束

BASE_DIR = Path(__file__).parent.resolve()
CACHE_DIR = BASE_DIR / "cache"
CONFIG_FILE = BASE_DIR / "bot_users.json"
LOG_FILE = BASE_DIR / "bot.log"
LOCK_FILE = BASE_DIR / "bot.lock"
USER_LOCK_FILE = BASE_DIR / "user_session.lock"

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

    lock_handle.write(str(__import__("os").getpid()))
    lock_handle.flush()

# >>> 修改开始：个人号单实例锁与重复占用标记
user_lock_handle = None
USER_SESSION_LOCKED = False


def acquire_user_session_lock():
    """个人号会话专用锁：同一台机器只允许一个进程连接个人号。

    抢到锁返回 True；已被其他进程占用时返回 False，调用方不得再连接
    个人号（同一会话被两处同时使用会被 Telegram 作废）。
    """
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
# <<< 修改结束

# ============================================================
# Telegram
# ============================================================
client = TelegramClient(
    MemorySession(),
    API_ID,
    API_HASH,
)

# >>> 修改开始：仅启用时创建普通用户客户端；机器人 client 保持不变
user_client = None
if ENABLE_USER_LOGIN and USER_SESSION_STRING.strip():
    user_client = TelegramClient(
        StringSession(USER_SESSION_STRING.strip()),
        API_ID,
        API_HASH,
    )


def get_source_client():
    """默认永远使用机器人 client 作为基础读取端。"""
    return client

# <<< 修改结束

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
    kind: str = "tg"
    custom_name: str | None = None

JOB_QUEUE = asyncio.Queue()
JOBS = {}
USER_JOBS = {}
QUEUE_WORKERS = []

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
        "📋 转存任务",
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


def _build_document_attributes(path, types_module):
    """document 上传属性：.gif 带 Animated 成为真 animation 可播放。

    只带 image/gif mime 发出去是普通 document，客户端不自动播放；
    必须加 DocumentAttributeAnimated。宽高能读到时一并带
    DocumentAttributeImageSize，客户端不用等下载完才定尺寸。
    非 gif 保持原样只有文件名属性，不误标动图。
    """
    path = Path(path)
    attributes = [
        types_module.DocumentAttributeFilename(file_name=path.name)]
    if path.suffix.lower() == ".gif":
        attributes.append(types_module.DocumentAttributeAnimated())
        dimensions = _gif_dimensions(path)
        if dimensions:
            attributes.append(types_module.DocumentAttributeImageSize(
                w=dimensions[0], h=dimensions[1]))
    return attributes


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
# >>> 修改开始：匹配时保留 ?comment=... 查询参数
TG_LINK_RE = re.compile(
    r"(?:https?://)?t\.me/(?:c/)?([^/\s?]+)/(\d+)(?:\?[^\s]*)?",
    re.IGNORECASE,
)
# <<< 修改结束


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


# >>> 修改开始：提取评论消息 ID

def parse_comment_id(link):
    match = re.search(r"[?&]comment=(\d+)", link, re.IGNORECASE)
    return int(match.group(1)) if match else None

# <<< 修改结束

# ============================================================
# 关键：只查询指定消息 ID
#
# 不使用：
#   get_messages(... limit=...)
#   iter_messages(...)
#   min_id/max_id history scan
#
# 因此不会再触发之前的 GetHistoryRequest。
# ============================================================
# >>> 修改开始：来源消息可选择机器人客户端或普通用户客户端
async def get_linked_message(peer, message_id, source_client=None):
    source_client = source_client or get_source_client()
    message = await source_client.get_messages(
        peer,
        ids=message_id,
    )

    if isinstance(message, list):
        return message[0] if message else None

    return message


async def get_comment_message(channel_peer, post_id, comment_id):
    """通过普通用户账号查找频道帖子关联的讨论群，再读取指定评论。"""
    if not ENABLE_USER_LOGIN or user_client is None:
        raise RuntimeError("评论链接需要先启用普通用户登录。")

    discussion = await user_client(
        functions.messages.GetDiscussionMessageRequest(
            peer=channel_peer,
            msg_id=post_id,
        )
    )

    source_entity = await user_client.get_entity(channel_peer)
    source_peer_id = utils.get_peer_id(source_entity)

    candidates = []
    for chat in getattr(discussion, "chats", []) or []:
        if not isinstance(chat, (types.Channel, types.Chat)):
            continue
        try:
            chat_peer_id = utils.get_peer_id(chat)
        except Exception:
            continue
        if chat_peer_id != source_peer_id:
            candidates.append(chat)

    # 优先选择关联的超级群组；没有 megagroup 标记时使用第一个非来源群组。
    discussion_chat = next(
        (
            chat for chat in candidates
            if isinstance(chat, types.Channel)
            and getattr(chat, "megagroup", False)
        ),
        candidates[0] if candidates else None,
    )

    if discussion_chat is None:
        return None, None

    discussion_peer = utils.get_peer_id(discussion_chat)
    comment_message = await get_linked_message(
        discussion_peer,
        comment_id,
        source_client=user_client,
    )
    return discussion_peer, comment_message


# >>> 修改开始：频道帖子自动转存评论区全部媒体

async def _discussion_via_album(channel_peer, post_id):
    """链接指向媒体组里的单张时，逐个成员 ID 慢慢重试查讨论群。

    评论线程只挂在媒体组的某一张上，用组里其他单张的 ID 查
    GetDiscussionMessage 会报 MsgIdInvalidError（带 ?single 的
    链接就是这种）。展开整组后逐个 ID 试，每次重试前停 2 秒，
    命中即返回讨论结果；原帖不是媒体组或全部成员都失败时返回 None。
    """
    try:
        message = await user_client.get_messages(channel_peer, ids=post_id)
    except Exception:
        return None
    if not message or not getattr(message, "grouped_id", None):
        return None
    try:
        members = await get_album_messages(
            channel_peer,
            message,
            source_client=user_client,
        )
    except Exception:
        return None
    for member in sorted(members, key=lambda m: m.id):
        if member.id == post_id:
            continue
        # 逐个成员试，但每次重试前停 2 秒，把请求摊开，不连着打。
        await asyncio.sleep(2)
        try:
            return await user_client(
                functions.messages.GetDiscussionMessageRequest(
                    peer=channel_peer,
                    msg_id=member.id,
                )
            )
        except MsgIdInvalidError:
            continue
        except Exception:
            return None
    return None


async def resolve_discussion_peer(channel_peer, post_id):
    """用个人号解析频道帖子关联的讨论群。

    返回 (discussion_peer, anchor_message_id)：
    anchor 是帖子在讨论群里的镜像消息 ID，评论都是对它的回复。
    找不到讨论群时返回 (None, None)；个人号无权访问时 Telethon 会抛错，
    由调用方把失败原因告知用户。
    """
    try:
        discussion = await user_client(
            functions.messages.GetDiscussionMessageRequest(
                peer=channel_peer,
                msg_id=post_id,
            )
        )
    except MsgIdInvalidError:
        discussion = await _discussion_via_album(channel_peer, post_id)
        if discussion is None:
            raise

    source_entity = await user_client.get_entity(channel_peer)
    source_peer_id = utils.get_peer_id(source_entity)

    candidates = []
    for chat in getattr(discussion, "chats", []) or []:
        if not isinstance(chat, (types.Channel, types.Chat)):
            continue
        try:
            chat_peer_id = utils.get_peer_id(chat)
        except Exception:
            continue
        if chat_peer_id != source_peer_id:
            candidates.append(chat)

    # 优先选择关联的超级群组；没有 megagroup 标记时使用第一个非来源群组。
    discussion_chat = next(
        (
            chat for chat in candidates
            if isinstance(chat, types.Channel)
            and getattr(chat, "megagroup", False)
        ),
        candidates[0] if candidates else None,
    )

    if discussion_chat is None:
        return None, None

    discussion_peer = utils.get_peer_id(discussion_chat)

    # 评论挂在镜像的第一条上：帖子是媒体组时 discussion.messages
    # 里是整组镜像，必须取最小 ID，用别的 ID 读评论会报
    # MsgIdInvalidError（GetRepliesRequest）。
    anchor_msg = None
    for msg in getattr(discussion, "messages", []) or []:
        try:
            if utils.get_peer_id(msg) == discussion_peer:
                if anchor_msg is None or msg.id < anchor_msg.id:
                    anchor_msg = msg
        except Exception:
            continue
    if anchor_msg is None:
        messages = getattr(discussion, "messages", []) or []
        if messages:
            anchor_msg = min(messages, key=lambda m: m.id)

    anchor_id = None
    if anchor_msg is not None:
        anchor_id = anchor_msg.id
        if getattr(anchor_msg, "grouped_id", None):
            # 返回的镜像可能只是组里的一部分，展开整组再归一到最小 ID。
            try:
                members = await get_album_messages(
                    discussion_peer,
                    anchor_msg,
                    source_client=user_client,
                )
                if members:
                    anchor_id = min(m.id for m in members)
            except Exception:
                pass

    return discussion_peer, anchor_id


def post_link_label(peer, post_id):
    """把来源帖子拼成可点的 t.me 链接，用于失败报告里标明是哪条帖子。"""
    if isinstance(peer, str) and peer:
        return f"https://t.me/{peer.lstrip('@')}/{post_id}"
    raw = str(peer)
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{post_id}"
    return f"{peer}/{post_id}"


async def transfer_channel_comments(channel_peer, post_id, target, status_message=None):
    """把频道帖子评论区（关联讨论群）里的全部媒体转存到目标频道。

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

    if not ENABLE_USER_LOGIN or user_client is None:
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
        await report(
            "💬 评论区读取失败：个人号无法访问该频道的讨论群"
            "（可能个人号未加入讨论群）。\n"
            f"原因：{type(e).__name__}: {e}"
        )
        return 0, 0

    if discussion_peer is None or anchor_id is None:
        await report(
            "💬 评论区未处理：该帖子没有关联讨论群，或个人号无权访问。"
            "帖子本身已按原流程转存。"
        )
        return 0, 0

    # 收集评论区里带媒体的一级评论消息。
    media_messages = []
    try:
        async for msg in user_client.iter_messages(
            discussion_peer,
            reply_to=anchor_id,
        ):
            if msg and msg.media:
                media_messages.append(msg)
    except Exception as e:
        await report(
            "💬 评论区读取失败：无法读取讨论群消息"
            "（可能个人号未加入讨论群）。\n"
            f"原因：{type(e).__name__}: {e}"
        )
        return 0, 0

    if not media_messages:
        return 0, 0

    media_messages.sort(key=lambda m: m.id)

    # 展开媒体组并按消息 ID 去重。
    albums = []
    seen_ids = set()
    for msg in media_messages:
        if msg.id in seen_ids:
            continue
        members = await get_album_messages(
            discussion_peer,
            msg,
            source_client=user_client,
        )
        member_ids = {m.id for m in members if m}
        if not member_ids:
            continue
        seen_ids |= member_ids
        albums.append(members)

    if not albums:
        return 0, 0

    sent = 0
    failures = []
    for members in albums:
        first_id = min(m.id for m in members)
        caption = next(
            (
                getattr(m, "message", None)
                for m in members
                if getattr(m, "message", None)
            ),
            None,
        )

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
                    target,
                    caption=caption,
                    status_message=status_message,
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
                target,
                comment_dir,
                status_message=status_message,
                source_peer=discussion_peer,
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
        entity = None
        for candidate_client in (source_client, user_client, client):
            if candidate_client is None:
                continue
            try:
                entity = await candidate_client.get_entity(channel_peer)
                break
            except Exception:
                continue

        if entity is not None:
            if not isinstance(entity, types.Channel):
                return "na"
            if not getattr(entity, "broadcast", False):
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

    if not ENABLE_USER_LOGIN or user_client is None:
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
            "💬 评论区读取失败：个人号无法访问该频道的讨论群"
            "（可能个人号未加入讨论群）。\n"
            f"原因：{type(e).__name__}: {e}\n"
            "帖子本身照常转存。"
        )
        return "blocked"

    if discussion_peer is None or anchor_id is None:
        await report(
            "💬 评论区未处理：该帖子没有关联讨论群，或个人号无权访问。"
            "帖子本身照常转存。"
        )
        return "blocked"

    return "ok"


async def maybe_transfer_comments(channel_peer, post_id, target, status_message=None, source_client=None):
    """仅当来源是广播频道帖子时，自动转存其评论区媒体。

    任何异常都只记日志，不影响帖子本身的转存结果。
    返回 (sent_albums, total_albums)。
    """
    try:
        entity = None
        for candidate_client in (source_client, user_client, client):
            if candidate_client is None:
                continue
            try:
                entity = await candidate_client.get_entity(channel_peer)
                break
            except Exception:
                continue

        if not isinstance(entity, types.Channel):
            return 0, 0
        if not getattr(entity, "broadcast", False):
            return 0, 0

        return await transfer_channel_comments(
            channel_peer,
            post_id,
            target,
            status_message=status_message,
        )
    except Exception:
        logging.exception("Auto comment transfer failed")
        return 0, 0

# <<< 修改结束


async def get_album_messages(peer, linked_message, source_client=None):
    """
    先精确获取链接消息。

    如果有 grouped_id：
      对链接消息 ID 前后的一小段“明确 ID”逐个查询，
      找出 grouped_id 相同的媒体。

    整个过程不调用历史消息接口。
    """

    if not linked_message:
        return []

    source_client = source_client or getattr(linked_message, "_client", None) or get_source_client()

    if not linked_message.grouped_id:
        return [linked_message]

    start_id = linked_message.id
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

    # >>> 修改开始：媒体组成员必须使用读取原消息的同一客户端
    messages = await source_client.get_messages(
        peer,
        ids=candidate_ids,
    )
    # <<< 修改结束

    if not isinstance(messages, list):
        messages = [messages] if messages else []

    grouped_id = linked_message.grouped_id

    members = [
        m for m in messages
        if m
        and m.grouped_id == grouped_id
        and m.media
    ]

    # 防止 Telegram/权限情况下探测不到其他成员时把原消息弄丢
    if linked_message.media and linked_message.id not in {
        m.id for m in members
    }:
        members.append(linked_message)

    members.sort(key=lambda m: m.id)

    logging.info(
        "Album found: grouped_id=%s members=%s ids=%s",
        grouped_id,
        len(members),
        [m.id for m in members],
    )

    return members

# ============================================================
# 进度显示
# ============================================================
STATUS_LOCKS = {}

# Telegram 状态消息编辑限速：同一条消息默认至少间隔 3 秒。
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


async def _scheduled_status_edit(message, message_id):
    """统一状态消息的 5 秒调度器。

    规则：
      - 同一条状态消息从最近一次成功编辑开始，至少间隔 5 秒。
      - 5 秒内产生的任意多次状态变化只保留最后状态。
      - 到第 5 秒自动发送最后状态，不需要再等下一次进度回调。
      - force 参数不再绕过 5 秒限制。
      - Telegram 返回的 FloodWait 秒数不参与计算；仍按固定 5 秒重试。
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
                    if type(e).__name__ == "FloodWaitError":
                        # 乖乖听官方的话，要求等多久就等多久，外加 2 秒安全缓冲
                        wait_seconds = getattr(e, 'seconds', 5) + 2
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
    """记录最新状态，并按整条状态消息统一 5 秒节流。"""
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
            if type(e).__name__ == "FloodWaitError":
                # 乖乖听官方的话，要求等多久就等多久，外加 2 秒安全缓冲
                wait_seconds = getattr(e, 'seconds', 5) + 2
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
        # 1. 强制清理旧消息：不依赖内存对象，直接用 ID 暴力强杀
        if GLOBAL_STATUS_CHAT_ID and GLOBAL_STATUS_MESSAGE_ID:
            try:
                await client.delete_messages(
                    GLOBAL_STATUS_CHAT_ID, 
                    [int(GLOBAL_STATUS_MESSAGE_ID)]
                )
            except Exception as e:
                logging.info("Old global status delete skipped: %s", e)
            
            await cleanup_status_message_state(GLOBAL_STATUS_MESSAGE_ID)
        
        # 2. 彻底清空，确保下方一定会触发新建逻辑
        GLOBAL_STATUS_MESSAGE = None
        GLOBAL_STATUS_MESSAGE_ID = None
    else:
        # 正常恢复流程：内存为空但有 ID 时，尝试获取旧消息继续用
        if GLOBAL_STATUS_MESSAGE is None and GLOBAL_STATUS_CHAT_ID and GLOBAL_STATUS_MESSAGE_ID:
            try:
                fetched = await client.get_messages(
                    GLOBAL_STATUS_CHAT_ID, ids=int(GLOBAL_STATUS_MESSAGE_ID)
                )
                if isinstance(fetched, list):
                    fetched = fetched[0] if fetched else None
                GLOBAL_STATUS_MESSAGE = fetched
            except Exception:
                GLOBAL_STATUS_MESSAGE = None

    # 3. 如果依然为空（被强杀或获取失败），在最底部发送干干净净的新消息
    if GLOBAL_STATUS_MESSAGE is None and GLOBAL_STATUS_CHAT_ID:
        reply_to = GLOBAL_LAST_USER_MESSAGE_ID if GLOBAL_LAST_USER_MESSAGE_ID else None
        GLOBAL_STATUS_MESSAGE = await client.send_message(
            GLOBAL_STATUS_CHAT_ID,
            queue_status_text(),
            reply_to=reply_to,
            link_preview=False,
        )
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


def is_telegram_video(message):
    """根据 Telegram 消息本身判断是否为视频，不依赖下载后的文件后缀。"""
    if getattr(message, "video", False):
        return True

    media_file = getattr(message, "file", None)
    mime_type = getattr(media_file, "mime_type", None)
    if isinstance(mime_type, str) and mime_type.lower().startswith("video/"):
        return True

    document = getattr(message, "document", None)
    for attribute in getattr(document, "attributes", None) or []:
        if isinstance(attribute, types.DocumentAttributeVideo):
            return True

    return False


def msg_image_extension(message):
    """来源是图片时应补的扩展名；不是图片返回 None。

    照片（message.photo）本身无文件名，TG 照片是 JPEG，补 .jpg；
    document 型图片按 mime 补（jpeg/png/webp/gif），上传仍按
    document 发，只补后缀不转类型。
    """
    if getattr(message, "photo", None):
        return ".jpg"
    media_file = getattr(message, "file", None)
    ext = _image_ext_from_mime(getattr(media_file, "mime_type", None))
    if ext:
        return ext
    document = getattr(message, "document", None)
    return _image_ext_from_mime(getattr(document, "mime_type", None))


def ensure_video_extension(message, path):
    """Telegram 判定为视频但下载结果没有扩展名时，只补 .mp4。"""
    path = Path(path)
    if not is_telegram_video(message):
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
    if not path.is_file() or not is_telegram_video(message):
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
    """状态显示：优先实际文件名，其次 Telegram 媒体文件名/标题/Caption，最后兜底。"""
    media_file = getattr(message, "file", None)
    name = getattr(media_file, "name", None) if media_file else None
    if name:
        return Path(str(name)).name

    document = getattr(message, "document", None)
    if document:
        for attr in getattr(document, "attributes", None) or []:
            name = getattr(attr, "file_name", None)
            if name:
                return Path(str(name)).name

    caption = getattr(message, "message", None) or getattr(message, "text", None)
    if caption:
        caption = " ".join(str(caption).split())
        if len(caption) > 80:
            caption = caption[:77] + "..."
        return caption

    return fallback or f"媒体_{getattr(message, 'id', 'unknown')}"


# ============================================================
# TDLib 高速下载引擎（Telegram 官方库）
#
# 机器人号、个人号各一个 TDLib 实例，只负责下载 TG 文件：
# Telethon 侧决定用哪个号下，这里就用对应号的 TDLib 去下。
# TDLib 不可用（未装 tdjson、个人号未登录等）或下载失败时，
# download_message_parallel 自动回退原 Telethon 下载路径。
# 个人号 TDLib 需先运行一次 td_login.py 完成登录。
# ============================================================
TDLIB_ROOT = BASE_DIR / "tdlib"

try:
    import tdjson as _tdjson
except Exception:
    _tdjson = None

_td_log_configured = False
_td_import_warned = False


def _td_extract_file(td_message):
    """从 TDLib 的 message 对象里取出可下载文件，返回 (file_id, size) 或 None。"""
    content = td_message.get("content") or {}
    ctype = content.get("@type")
    file_obj = None
    try:
        if ctype == "messageDocument":
            file_obj = content["document"]["document"]
        elif ctype == "messageVideo":
            file_obj = content["video"]["video"]
        elif ctype == "messageAudio":
            file_obj = content["audio"]["audio"]
        elif ctype == "messageAnimation":
            file_obj = content["animation"]["animation"]
        elif ctype == "messageVoiceNote":
            file_obj = content["voice_note"]["voice"]
        elif ctype == "messageVideoNote":
            file_obj = content["video_note"]["video"]
        elif ctype == "messageSticker":
            file_obj = content["sticker"]["sticker"]
        elif ctype == "messagePhoto":
            sizes = content["photo"]["sizes"]
            if sizes:
                file_obj = sizes[-1]["photo"]
    except Exception:
        return None
    if not file_obj:
        return None
    return file_obj["id"], file_obj.get("size", 0)


def _td_user_has_login():
    """个人号 TDLib 是否已登录过：登录后数据库目录里会出现 td.binlog 等文件，
    只剩空的 files 子目录说明还没用 td_login.py 登录过。"""
    try:
        return any(p.name != "files" for p in (TDLIB_ROOT / "user").iterdir())
    except OSError:
        return False


def _tdlib_status_text():
    """TDLib 高速下载的当前状态（总状态消息里显示用）。"""
    if _tdjson is None:
        return "未安装（走原下载）"
    bot = _td_engines.get("bot")
    bot_text = "✅" if bot is not None and bot._available else "⏳未就绪"
    if user_client is None:
        user_text = "未启用"
    elif not _td_user_has_login():
        user_text = "⚠️未登录"
    else:
        user_engine = _td_engines.get("user")
        user_text = "✅" if user_engine is not None and user_engine._available else "⏳未就绪"
    return f"机器人号{bot_text} / 个人号{user_text}"


# TDLib 下载卡死检测：零进展 2 分钟、或 60 秒窗口平均低于 50 KB/s
# （字节还在 trickle 涨也算卡死，2026-12-28 真机 1.1 KB/s 堵队列），
# 就取消并重连该文件，最多重启 3 次；仍不行抛错回退 Telethon 下载。
# 300 KB/s 这类慢但正常的速度不触发。旧 v2 的卡死检测在 td_client.py，
# 现行主程序不 import 它，等于没生效，这次直接接进现行下载路径。
TD_STALL_ZERO_SECONDS = 120
TD_STALL_SLOW_WINDOW = 60
TD_STALL_SLOW_BPS = 50 * 1024
TD_STALL_MAX_RESTARTS = 3
TD_DOWNLOAD_DEADLINE = 3600


def _td_stall_reason(samples, now, last_progress_at):
    """samples=[(时刻, 已下载字节)]。返回 'stalled'/'slow'/None。"""
    if now - last_progress_at >= TD_STALL_ZERO_SECONDS:
        return "stalled"
    old = None
    for t, size in samples:
        if t <= now - TD_STALL_SLOW_WINDOW:
            old = (t, size)
        else:
            break
    if old is None or not samples:
        return None
    window = now - old[0]
    if window < TD_STALL_SLOW_WINDOW:
        return None
    gained = samples[-1][1] - old[1]
    if 0 < gained < TD_STALL_SLOW_BPS * window:
        return "slow"
    return None


class TdLibEngine:
    """一个账号的 TDLib 下载实例：后台线程收更新，asyncio 侧发请求。"""

    def __init__(self, kind):
        # kind: "bot"（机器人 token 登录）/ "user"（个人号，靠 td_login.py 预先登录）
        self.kind = kind
        self.db_dir = TDLIB_ROOT / kind
        self._client_id = None
        self._thread = None
        self._loop = None
        self._ready = None
        self._pending = {}        # @extra -> asyncio.Future
        self._extra_seq = 0
        self._file_done = {}      # file_id -> asyncio.Future（完成时置为 file 对象）
        self._file_progress = {}  # file_id -> callable(downloaded, total)
        self._available = False
        self._warned_no_login = False
        self._download_lock = asyncio.Lock()

    # ---------- 后台线程 ----------
    def _send_raw(self, obj):
        _tdjson.td_send(self._client_id, json.dumps(obj).encode())

    def _thread_main(self):
        self.db_dir.mkdir(parents=True, exist_ok=True)
        (self.db_dir / "files").mkdir(parents=True, exist_ok=True)
        self._client_id = _tdjson.td_create_client_id()
        self._send_raw({"@type": "getAuthorizationState", "@extra": "kick"})
        while True:
            raw = _tdjson.td_receive(2.0)
            if not raw:
                continue
            try:
                update = json.loads(raw)
            except Exception:
                continue
            try:
                self._handle(update)
            except Exception:
                logging.exception("TDLib(%s) 处理更新出错", self.kind)

    def _handle(self, update):
        extra = update.get("@extra")
        if extra is not None:
            fut = self._pending.pop(str(extra), None)
            if fut is not None:
                if self._loop is not None:
                    self._loop.call_soon_threadsafe(
                        lambda f=fut, u=update:
                        None if f.done() else f.set_result(u))
                return
        utype = update.get("@type")
        if utype == "updateAuthorizationState":
            self._handle_auth(update["authorization_state"]["@type"])
        elif utype == "updateFile":
            f = update["file"]
            fid = f["id"]
            cb = self._file_progress.get(fid)
            if cb is not None:
                cb(f["local"].get("downloaded_size", 0), f.get("size", 0))
            if f["local"].get("is_downloading_completed"):
                fut = self._file_done.pop(fid, None)
                if fut is not None and self._loop is not None:
                    self._loop.call_soon_threadsafe(
                        lambda fu=fut, u=f:
                        None if fu.done() else fu.set_result(u))

    def _handle_auth(self, state):
        if state == "authorizationStateWaitTdlibParameters":
            self._send_raw({
                "@type": "setTdlibParameters",
                "database_directory": str(self.db_dir),
                "files_directory": str(self.db_dir / "files"),
                "use_message_database": True,
                "use_secret_chats": False,
                "api_id": int(API_ID),
                "api_hash": str(API_HASH),
                "system_language_code": "zh",
                "device_model": "tg-media-bot",
                "application_version": "1.0",
            })
        elif state == "authorizationStateWaitEncryptionKey":
            self._send_raw({"@type": "setDatabaseEncryptionKey",
                            "new_encryption_key": ""})
        elif state == "authorizationStateWaitPhoneNumber":
            if self.kind == "bot":
                self._send_raw({"@type": "checkAuthenticationBotToken",
                                "token": str(BOT_TOKEN)})
            else:
                self._finish_start(
                    False,
                    "个人号 TDLib 未登录：请先在服务器上运行 td_login.py 登录一次")
        elif state == "authorizationStateReady":
            self._finish_start(True, None)
        elif state in ("authorizationStateClosed",
                       "authorizationStateClosing"):
            self._finish_start(False, "TDLib 连接已关闭")

    def _finish_start(self, ok, error):
        self._available = ok
        if self._loop is not None and self._ready is not None:
            self._loop.call_soon_threadsafe(self._ready.set)
        if ok:
            logging.info("TDLib(%s) 已就绪", self.kind)
        elif error:
            logging.warning("TDLib(%s) 不可用：%s", self.kind, error)

    # ---------- asyncio 侧 ----------
    async def ensure_started(self):
        global _td_log_configured
        if _tdjson is None:
            return False
        if self._thread is not None:
            if self._available:
                return True
            if self._ready is not None and not self._ready.is_set():
                try:
                    await asyncio.wait_for(self._ready.wait(), timeout=30)
                except asyncio.TimeoutError:
                    return False
            return self._available
        if self.kind == "user" and not _td_user_has_login():
            # 个人号没登录过就不要创建 TDLib 客户端：它会占住数据库，
            # 反而让 td_login.py 打不开。只提醒一次。
            if not self._warned_no_login:
                self._warned_no_login = True
                logging.warning(
                    "TDLib(user) 不可用：个人号 TDLib 未登录，"
                    "请先在服务器上运行 td_login.py 登录一次")
            return False
        if not _td_log_configured:
            _td_log_configured = True
            try:
                _tdjson.td_execute(json.dumps(
                    {"@type": "setLogVerbosityLevel",
                     "new_verbosity_level": 1}).encode())
            except Exception:
                pass
        self._loop = asyncio.get_running_loop()
        self._ready = asyncio.Event()
        self._thread = threading.Thread(
            target=self._thread_main, name=f"tdlib-{self.kind}", daemon=True)
        self._thread.start()
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=60)
        except asyncio.TimeoutError:
            logging.warning("TDLib(%s) 启动超时", self.kind)
            return False
        return self._available

    def close(self):
        """退出时优雅关闭 TDLib 客户端，避免原生线程在进程退出时崩溃。"""
        if self._client_id is None or _tdjson is None:
            return
        try:
            _tdjson.td_send(self._client_id, json.dumps({"@type": "close"}).encode())
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=10)

    async def call(self, obj, timeout=60):
        if not self._available:
            raise RuntimeError(f"TDLib({self.kind}) 不可用")
        self._extra_seq += 1
        extra = f"req-{self._extra_seq}"
        fut = self._loop.create_future()
        self._pending[extra] = fut
        payload = dict(obj)
        payload["@extra"] = extra
        self._send_raw(payload)
        try:
            result = await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(extra, None)
        if result.get("@type") == "error":
            raise RuntimeError(
                f"TDLib 错误 {result.get('code')}: {result.get('message')}")
        return result

    async def ensure_chat(self, chat_id, username=None):
        """让 TDLib 先认识这个会话：刚启动的 TDLib 没见过的会话直接取消息
        会报 Chat not found。先直接查；不行就按用户名搜（公开会话）；
        再不行就拉一次会话列表，把会话载入本地状态。"""
        try:
            await self.call({"@type": "getChat", "chat_id": chat_id}, timeout=30)
            return
        except Exception:
            pass
        if username:
            try:
                await self.call(
                    {"@type": "searchPublicChat", "username": username},
                    timeout=30)
                return
            except Exception:
                pass
        try:
            await self.call(
                {"@type": "getChats",
                 "chat_list": {"@type": "chatListMain"},
                 "limit": 500},
                timeout=30)
        except Exception:
            pass

    async def download_file(self, chat_id, td_message_id, progress_cb=None):
        """取消息并用 TDLib 下载其中的媒体文件，成功返回本地文件 Path。"""
        async with self._download_lock:
            msg = await self.call(
                {"@type": "getMessage", "chat_id": chat_id,
                 "message_id": td_message_id},
                timeout=30)
            found = _td_extract_file(msg)
            if not found:
                raise RuntimeError("TDLib 消息里没有可下载的文件")
            file_id, _size = found
            done_fut = self._loop.create_future()
            self._file_done[file_id] = done_fut
            progress = {"size": None, "at": time.monotonic(),
                        "samples": []}

            def _cb(downloaded, total):
                now = time.monotonic()
                if progress["size"] is None:
                    # 首个回调可能是续传的已有字节，只作基线不算速度
                    progress["size"] = downloaded
                    progress["at"] = now
                    progress["samples"] = [(now, downloaded)]
                elif downloaded > progress["size"]:
                    progress["size"] = downloaded
                    progress["at"] = now
                    progress["samples"].append((now, downloaded))
                    while (len(progress["samples"]) > 2
                           and progress["samples"][1][0]
                           <= now - TD_STALL_SLOW_WINDOW):
                        progress["samples"].pop(0)
                if progress_cb is not None:
                    progress_cb(downloaded, total)

            self._file_progress[file_id] = _cb
            try:
                deadline = time.monotonic() + TD_DOWNLOAD_DEADLINE
                restarts = 0
                while True:
                    await self.call(
                        {"@type": "downloadFile", "file_id": file_id,
                         "priority": 32, "offset": 0, "limit": 0,
                         "synchronous": False},
                        timeout=30)
                    progress["at"] = time.monotonic()
                    if progress["samples"]:
                        progress["samples"] = [
                            (time.monotonic(), progress["size"] or 0)]
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise asyncio.TimeoutError(
                                f"TDLib download timed out: "
                                f"file_id={file_id}")
                        try:
                            file_obj = await asyncio.wait_for(
                                asyncio.shield(done_fut),
                                timeout=min(5, remaining))
                            break
                        except asyncio.TimeoutError:
                            if done_fut.done():
                                file_obj = done_fut.result()
                                break
                            reason = _td_stall_reason(
                                progress["samples"], time.monotonic(),
                                progress["at"])
                            if reason is None:
                                continue
                            if restarts >= TD_STALL_MAX_RESTARTS:
                                raise asyncio.TimeoutError(
                                    f"TDLib download {reason} at "
                                    f"{progress['size']} bytes: "
                                    f"file_id={file_id}")
                            restarts += 1
                            logging.warning(
                                "TDLib download %s at %s bytes, "
                                "restarting (%s/%s): file_id=%s",
                                reason, progress["size"], restarts,
                                TD_STALL_MAX_RESTARTS, file_id)
                            try:
                                await self.call(
                                    {"@type": "cancelDownloadFile",
                                     "file_id": file_id,
                                     "only_if_pending": False},
                                    timeout=30)
                            except Exception:
                                pass
                            break
                    else:
                        continue
                    if done_fut.done():
                        break
                    # 卡死重启：已下部分留在 TDLib 文件目录，重新
                    # downloadFile 续传，不从零下。
                    continue
            finally:
                self._file_done.pop(file_id, None)
                self._file_progress.pop(file_id, None)
            local_path = file_obj["local"]["path"]
            if not local_path or not Path(local_path).is_file():
                raise RuntimeError("TDLib 下载完成但本地文件不存在")
            return Path(local_path)


_td_engines = {}


def _td_engine_for(source_client):
    kind = "user" if (user_client is not None
                      and source_client is user_client) else "bot"
    engine = _td_engines.get(kind)
    if engine is None:
        engine = TdLibEngine(kind)
        _td_engines[kind] = engine
    return engine


async def download_via_tdlib(message, source_client, output_path,
                             status_message=None, index=1, total_files=1):
    """用 TDLib 下载 message 的媒体到 output_path。

    成功返回 output_path；TDLib 不可用或失败返回 None，
    调用方随即回退原 Telethon 下载路径。
    """
    global _td_import_warned
    if _tdjson is None:
        if not _td_import_warned:
            _td_import_warned = True
            logging.warning("未安装 tdjson，TDLib 下载不可用，走 Telethon 下载")
        return None
    engine = _td_engine_for(source_client)
    if engine.kind == "user" and user_client is None:
        return None
    try:
        if not await engine.ensure_started():
            return None
        chat_id = int(message.chat_id)
        td_message_id = int(message.id) << 20
    except Exception:
        return None

    total_size = getattr(getattr(message, "file", None), "size", None) or 0
    state = {"downloaded": 0, "total": total_size}
    samples = []

    def _progress(downloaded, total):
        state["downloaded"] = downloaded
        if total:
            state["total"] = total
        now = time.monotonic()
        samples.append((now, downloaded))
        while len(samples) > 2 and samples[1][0] <= now - 5:
            samples.pop(0)

    identity = "👤个人号" if source_client is user_client else "🤖Bot"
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
                speed = 0
            percent = max(0.0, min(100.0, downloaded * 100 / total))
            remaining = max(total - downloaded, 0)
            eta = remaining / speed if speed > 0 else 0
            eta_text = (
                f"{int(eta // 60)}分{int(eta % 60)}秒"
                if eta >= 60 else f"{int(eta)}秒"
            )
            try:
                await edit_status(
                    status_message,
                    f"📥 下载 {index}/{total_files} | {identity}\n\n"
                    f"🎬 {output_path.name}\n"
                    f"{progress_bar(percent)} {percent:5.1f}%\n"
                    f"{format_bytes(downloaded)} / {format_bytes(total)}\n"
                    f"速度：{format_bytes(speed)}/s\n"
                    f"预计剩余：{eta_text}"
                )
            except Exception:
                pass

    watcher = asyncio.ensure_future(_watch())
    try:
        username = getattr(getattr(message, "chat", None), "username", None)
        await engine.ensure_chat(chat_id, username)
        local_path = await engine.download_file(
            chat_id, td_message_id, _progress)
    except Exception as e:
        logging.warning(
            "TDLib 下载失败（chat=%s msg=%s），回退 Telethon 下载：%s",
            chat_id, getattr(message, "id", "?"), e)
        return None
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
        engine.kind,
    )
    return output_path


async def _init_tdlib_engines():
    """启动时后台预热 TDLib 引擎，把两个号的可用状态打到日志里。"""
    if _tdjson is None:
        logging.warning("未安装 tdjson，TDLib 高速下载不可用（走 Telethon 下载）")
        return
    await _td_engine_for(client).ensure_started()
    if user_client is not None:
        await _td_engine_for(user_client).ensure_started()
    try:
        await refresh_global_status()
    except Exception:
        pass


async def download_message_parallel(
    message,
    task_dir,
    status_message=None,
    index=1,
    total_files=1,
):
    """Telegram 动态并行分块下载器。

    一个大文件不会固定使用 4 路。
    每完成一个下载批次，就用实际吞吐量判断下一批：
      4 -> 8 -> 12 -> 16
    如果并发增加后明显掉速，则回退一档。
    已下载的数据不会重复下载，下一批从新的 offset 继续。
    """
    if not message.media:
        return None

    source_client = getattr(message, "_client", None) or get_source_client()
    current_media = message.media

    media_file = getattr(message, "file", None)
    total_size = getattr(media_file, "size", None)
    
    # --- 新增：精准打印使用的身份，清理之前的错误修改 ---
    current_identity = "👤 个人号" if source_client is user_client else "🤖 Bot"
    logging.info("🚀 开始下载鉴定: file=%s identity=[%s]", getattr(media_file, "name", "未知"), current_identity)
    # ------------------------------    

    # 每条 Telegram 消息使用独立文件名，避免同一媒体组内同名文件互相覆盖。
    # 同一条消息重试时 message.id 不变，因此仍可命中自己的完整文件。
    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)

    raw_name = getattr(media_file, "name", None) if media_file else None
    raw_name = Path(str(raw_name)).name if raw_name else f"media_{getattr(message, 'id', index)}"
    name_path = Path(raw_name)
    if is_telegram_video(message) and name_path.suffix.lower() in ("", ".bin"):
        name_path = name_path.with_suffix(".mp4")
    else:
        image_ext = msg_image_extension(message)
        if image_ext and name_path.suffix.lower() in ("", ".bin"):
            name_path = name_path.with_suffix(image_ext)

    message_id = getattr(message, "id", index)
    output_name = f"{name_path.stem}_msg{message_id}{name_path.suffix}"
    output_path = task_dir / output_name

    # 老版本落盘的无后缀图片：同任务重试时改名命中，不重复下载。
    if msg_image_extension(message) and not output_path.is_file():
        for legacy in (task_dir / f"{name_path.stem}_msg{message_id}",
                       task_dir / f"{name_path.stem}_msg{message_id}.bin"):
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
    # ========================================================

    # 优先用 TDLib（官方库）下载；不可用/失败时回退下面的 Telethon 路径。
    td_path = await download_via_tdlib(
        message, source_client, output_path,
        status_message=status_message, index=index,
        total_files=total_files,
    )
    if td_path is not None:
        return await ensure_video_extension_ffprobe(
            message,
            ensure_video_extension(
                message,
                ensure_image_extension(
                    td_path, msg_image_extension(message)))
        )

    if not total_size or total_size < DOWNLOAD_PARALLEL_THRESHOLD_MB * 1024 * 1024:
        started = time.monotonic()
        last_update = [0.0]

        async def progress(current, total):
            if not status_message or not total:
                return
            now = time.monotonic()
            if current < total and now - last_update[0] < 1.0:
                return
            elapsed = max(now - started, 0.001)
            speed = current / elapsed
            percent = max(0.0, min(100.0, current * 100 / total))
            remaining = max(total - current, 0)
            eta = remaining / speed if speed > 0 else 0
            eta_text = (
                f"{int(eta // 60)}分{int(eta % 60)}秒"
                if eta >= 60 else f"{int(eta)}秒"
            )
            icon = "🎬" if getattr(message, "video", False) else "🖼"
            last_update[0] = now
            try:
                current_id_label = "👤个人号" if source_client is user_client else "🤖Bot"
                await edit_status(
                    status_message,
                    f"📥 下载 {index}/{total_files} | {current_id_label}\n\n"
                    f"{icon} {get_display_name(message)}\n"                    
                    f"{progress_bar(percent)} {percent:5.1f}%\n"
                    f"{format_bytes(current)} / {format_bytes(total)}\n"
                    f"速度：{format_bytes(speed)}/s\n"
                    f"预计剩余：{eta_text}"
                )
            except Exception:
                pass

        # 必须传入完整目标文件路径，不能只传目录；否则 Telethon 会按原始
        # 文件名落盘，同名媒体会覆盖前一条消息。
        path = await message.download_media(
            file=str(output_path),
            progress_callback=progress,
        )
        return await ensure_video_extension_ffprobe(
            message,
            ensure_video_extension(
                message,
                ensure_image_extension(
                    path, msg_image_extension(message)))
        ) if path else None

    chunk_size = DOWNLOAD_CHUNK_SIZE
    parts_dir = Path(task_dir) / f".parts_{getattr(message, 'id', index)}"    
    parts_dir.mkdir(parents=True, exist_ok=True)

    connections = DOWNLOAD_CONNECTIONS_MIN
    best_speed = 0.0
    last_adjust_speed = 0.0
    downloaded = 0
    last_update = 0.0
    started = time.monotonic()
    part_no = 0
    offset = 0
    progress_lock = asyncio.Lock()

    async def update_status(force=False):
        nonlocal last_update
        if not status_message:
            return
        now = time.monotonic()
        if not force and downloaded < total_size and now - last_update < 1.0:
            return

        elapsed = max(now - started, 0.001)
        speed = downloaded / elapsed
        percent = downloaded * 100 / total_size
        remaining = max(total_size - downloaded, 0)
        eta = remaining / speed if speed > 0 else 0
        eta_text = (
            f"{int(eta // 60)}分{int(eta % 60)}秒"
            if eta >= 60 else f"{int(eta)}秒"
        )
        last_update = now

        try:
            current_id_label = "👤个人号" if source_client is user_client else "🤖Bot"
            await edit_status(
                status_message,
                f"📥 下载 {index}/{total_files} | {current_id_label}\n\n"
                f"🎬 {Path(output_name).name}\n"
                f"{progress_bar(percent)} {percent:5.1f}%\n"
                f"{format_bytes(downloaded)} / {format_bytes(total_size)}\n"
                f"速度：{format_bytes(speed)}/s\n"
                f"预计剩余：{eta_text}"
            )
        except Exception:
            pass

    await update_status(force=True)

    async def download_range(part_no, start_offset, end_offset, batch_received):
        nonlocal downloaded

        part_path = parts_dir / f"part_{part_no:06d}"
        expected = end_offset - start_offset
        received = 0

        try:
            with open(part_path, "wb") as fp:
                async for data in source_client.iter_download(
                    current_media,
                    offset=start_offset,
                    limit=expected,
                    request_size=chunk_size,
                    chunk_size=chunk_size,
                ):
                    if not data:
                        continue

                    # Telethon 某些情况下可能返回超过剩余区间的数据。
                    # 绝不允许写入当前 worker 的区间之外。
                    remaining = expected - received
                    if remaining <= 0:
                        break
                    if len(data) > remaining:
                        data = data[:remaining]

                    fp.write(data)
                    n = len(data)
                    received += n

                    async with progress_lock:
                        downloaded += n
                        batch_received[0] += n
                        await update_status()

                    # 增加 0.05 秒软刹车，防止底层请求过快触发 FloodWait
                    await asyncio.sleep(0.05)

                    if received >= expected:
                        break

            if received != expected:
                raise IOError(
                    f"分块长度错误: part={part_no} "
                    f"expected={expected} received={received}"
                )

            return part_path

        except asyncio.CancelledError:
            raise
        except Exception:
            part_path.unlink(missing_ok=True)
            raise

    all_parts = []

    try:
        logging.info(
            "Dynamic Telegram download: file=%s size=%s "
            "connections=%s-%s step=%s",
            output_name,
            total_size,
            DOWNLOAD_CONNECTIONS_MIN,
            DOWNLOAD_CONNECTIONS_MAX,
            DOWNLOAD_CONNECTIONS_STEP,
        )

        while offset < total_size:
            batch_start = time.monotonic()
            batch_received = [0]
            batch_parts = []

            per_connection = max(chunk_size, DOWNLOAD_RANGE_PER_CONNECTION)
            per_connection = ((per_connection + chunk_size - 1) // chunk_size) * chunk_size

            # 只在这里计算本批范围；只有整个 batch 成功后才推进 offset/part_no。
            ranges = []
            batch_offset = offset
            batch_part_no = part_no

            for _ in range(connections):
                if batch_offset >= total_size:
                    break

                end_offset = min(batch_offset + per_connection, total_size)
                ranges.append((batch_part_no, batch_offset, end_offset))
                batch_part_no += 1
                batch_offset = end_offset

            if not ranges:
                break

            logging.info(
                "Download batch: file=%s connections=%s ranges=%s "
                "range_start=%s range_end=%s total=%s",
                output_name,
                connections,
                len(ranges),
                ranges[0][1],
                ranges[-1][2],
                total_size,
            )

            batch_success = False
            batch_attempt = 0
            reference_refreshes = 0

            class _ReferenceRefreshFailed(RuntimeError):
                pass

            while not batch_success:
                batch_attempt += 1
                try:
                    batch_results = await asyncio.gather(
                        *(download_range(part, start, end, batch_received)
                          for part, start, end in ranges),
                        return_exceptions=True,
                    )

                    errors = [
                        item for item in batch_results
                        if isinstance(item, BaseException)
                    ]

                    if errors:
                        expired_error = next(
                            (
                                item for item in errors
                                if isinstance(item, FileReferenceExpiredError)
                            ),
                            None,
                        )

                        if expired_error is not None:
                            async with progress_lock:
                                downloaded = max(
                                    0, downloaded - batch_received[0]
                                )
                            batch_received[0] = 0

                            for part, _, _ in ranges:
                                (parts_dir / f"part_{part:06d}").unlink(
                                    missing_ok=True
                                )

                            reference_refreshes += 1

                            if reference_refreshes > 2:
                                raise _ReferenceRefreshFailed(
                                    f"刷新文件引用 2 次仍然失效：{output_name}"
                                ) from expired_error

                            logging.warning(
                                "文件引用失效，刷新源消息："
                                "file=%s message_id=%s refresh=%s/2",
                                output_name,
                                message.id,
                                reference_refreshes,
                            )

                            peer = (
                                getattr(message, "input_chat", None)
                                or getattr(message, "chat_id", None)
                            )

                            try:
                                fresh_message = await source_client.get_messages(
                                    peer,
                                    ids=message.id,
                                )
                            except Exception as refresh_error:
                                raise _ReferenceRefreshFailed(
                                    f"重新获取源消息失败：{output_name}"
                                ) from refresh_error

                            if (
                                not fresh_message
                                or not fresh_message.media
                            ):
                                raise _ReferenceRefreshFailed(
                                    f"无法重新获取源消息或媒体：{output_name}"
                                ) from expired_error

                            current_media = fresh_message.media
                            message.media = current_media

                            logging.info(
                                "文件引用已刷新：file=%s message_id=%s",
                                output_name,
                                message.id,
                            )

                            await asyncio.sleep(1)
                            continue

                        raise errors[0]

                    batch_parts = batch_results
                    batch_success = True

                except asyncio.CancelledError:
                    raise

                except _ReferenceRefreshFailed:
                    raise

                except Exception:
                    async with progress_lock:
                        downloaded = max(
                            0, downloaded - batch_received[0]
                        )
                    batch_received[0] = 0

                    for part, _, _ in ranges:
                        (parts_dir / f"part_{part:06d}").unlink(
                            missing_ok=True
                        )

                    connections = max(
                        DOWNLOAD_CONNECTIONS_MIN,
                        connections - DOWNLOAD_CONNECTIONS_STEP,
                    )

                    logging.exception(
                        "Download batch failed: file=%s attempt=%s; "
                        "retrying same ranges with connections=%s",
                        output_name,
                        batch_attempt,
                        connections,
                    )

                    await asyncio.sleep(min(batch_attempt, 3))

                    if batch_attempt >= 5:
                        raise RuntimeError(
                            f"分块下载连续失败 {batch_attempt} 次，"
                            f"当前批次范围 "
                            f"{ranges[0][1]}-{ranges[-1][2]}"
                        )

            all_parts.extend(batch_parts)
            offset = batch_offset
            part_no = batch_part_no

            batch_elapsed = max(time.monotonic() - batch_start, 0.001)
            batch_bytes = batch_received[0]
            batch_speed = batch_bytes / batch_elapsed

            logging.info(
                "Download batch complete: file=%s connections=%s "
                "bytes=%s speed=%s/s next_offset=%s/%s",
                output_name,
                connections,
                batch_bytes,
                format_bytes(batch_speed),
                offset,
                total_size,
            )

            connections_changed = False

            if batch_speed > 0:
                if best_speed <= 0:
                    best_speed = batch_speed
                    last_adjust_speed = batch_speed
                else:
                    # 只在一个完整 32MiB/连接批次结束后调速。
                    # 不使用 5 秒定时器，避免“检测时间到了但批次还没结束”的冲突。
                    reference_speed = last_adjust_speed or best_speed or batch_speed

                    if batch_speed >= reference_speed * DOWNLOAD_SPEED_UP_RATIO:
                        if connections < DOWNLOAD_CONNECTIONS_MAX:
                            connections = min(
                                DOWNLOAD_CONNECTIONS_MAX,
                                connections + DOWNLOAD_CONNECTIONS_STEP,
                            )
                            connections_changed = True
                            logging.info(
                                "Batch speed check: %.2f MB/s; increasing connections to %s",
                                batch_speed / 1024 / 1024,
                                connections,
                            )
                    elif batch_speed <= reference_speed * DOWNLOAD_SPEED_DOWN_RATIO:
                        if connections > DOWNLOAD_CONNECTIONS_MIN:
                            connections = max(
                                DOWNLOAD_CONNECTIONS_MIN,
                                connections - DOWNLOAD_CONNECTIONS_STEP,
                            )
                            connections_changed = True
                            logging.info(
                                "Batch speed check: %.2f MB/s; reducing connections to %s",
                                batch_speed / 1024 / 1024,
                                connections,
                            )

                    last_adjust_speed = batch_speed
                    best_speed = max(best_speed, batch_speed)

            await update_status(force=connections_changed)

        # 严格按照 part_no / offset 顺序合并。
        all_parts.sort(key=lambda x: int(x.stem.split("_")[-1]))

        with open(output_path, "wb") as out:
            for part_path in all_parts:
                with open(part_path, "rb") as fp:
                    while True:
                        data = fp.read(1024 * 1024)
                        if not data:
                            break
                        out.write(data)

        if output_path.stat().st_size != total_size:
            raise IOError(
                f"合并后文件大小错误: expected={total_size} "
                f"actual={output_path.stat().st_size}"
            )

        for part_path in all_parts:
            part_path.unlink(missing_ok=True)

        try:
            parts_dir.rmdir()
        except OSError:
            pass

        elapsed = max(time.monotonic() - started, 0.001)
        final_speed = total_size / elapsed

        logging.info(
            "Dynamic Telegram download complete: file=%s "
            "speed=%s/s final_connections=%s best_speed=%s/s",
            output_name,
            format_bytes(final_speed),
            connections,
            format_bytes(best_speed),
        )

        output_path = await ensure_video_extension_ffprobe(
            message,
            ensure_video_extension(
                message,
                ensure_image_extension(
                    output_path, msg_image_extension(message)))
        )
        return output_path

    except asyncio.CancelledError:
        raise
    finally:
        if parts_dir.exists():
            for part_path in parts_dir.glob("part_*"):
                part_path.unlink(missing_ok=True)
            try:
                parts_dir.rmdir()
            except OSError:
                pass


async def download_message(
    message,
    task_dir,
    status_message=None,
    index=1,
    total_files=1,
):
    return await download_message_parallel(
        message,
        task_dir,
        status_message=status_message,
        index=index,
        total_files=total_files,
    )

async def _parallel_big_upload(
    file_path,
    status_message=None,
    file_index=1,
    file_total=1,
):
    """
    单个大文件动态多路 Telegram 上传。

    规则与下载器保持一致：
      4 路开始
      每批完成后计算实际速度
      >= 参考速度 * 1.05 -> 下一批 +4 路
      <= 参考速度 * 0.85 -> 下一批 -4 路
      路数限制 4~16
      不在批次中途切换，避免 part/进度边界混乱。

    每路每批约 UPLOAD_RANGE_PER_CONNECTION（32 MiB）。
    """
    file_path = Path(file_path)
    total_size = file_size(file_path)

    if total_size <= 0:
        raise RuntimeError(f"文件大小无效: {file_path}")

    part_size = UPLOAD_PART_SIZE
    total_parts = (total_size + part_size - 1) // part_size
    
    # ====== 新增：在发往服务器前强制拦截超限文件，避免报底层 RPC 错 ======
    if total_parts > 3999:
        raise RuntimeError(
            f"VBR 码率波动导致单个切片过大 (实际体积 {total_size/1024/1024:.1f}MB, "
            f"分片数 {total_parts} > 3999)。已物理拦截，请调小 SPLIT_SIZE_MB。"
        )
    # =========================================================

    file_id = secrets.randbits(63)

    connections = UPLOAD_CONNECTIONS_MIN
    reference_speed = None
    offset_part = 0
    uploaded_bytes = 0
    started = time.monotonic()
    last_progress = [0.0]

    progress_lock = asyncio.Lock()

    async def update_progress(force=False):
        if not status_message:
            return

        now = time.monotonic()
        if not force and now - last_progress[0] < 1.0:
            return

        async with progress_lock:
            now = time.monotonic()
            if not force and now - last_progress[0] < 1.0:
                return

            current = min(uploaded_bytes, total_size)
            elapsed = max(now - started, 0.001)
            speed = current / elapsed
            percent = max(
                0.0,
                min(100.0, current * 100 / total_size),
            )
            remaining = max(total_size - current, 0)
            eta = remaining / speed if speed > 0 else 0

            eta_text = (
                f"{int(eta // 60)}分{int(eta % 60)}秒"
                if eta >= 60
                else f"{int(eta)}秒"
            )

            icon = "🎬" if is_video(file_path) else "🖼"

            await edit_status(
                status_message,
                f"📤 上传媒体：{file_index}/{file_total}\n\n"
                f"{icon} {file_path.name}\n"
                f"{progress_bar(percent)} {percent:5.1f}%\n"
                f"{format_bytes(current)} / {format_bytes(total_size)}\n"
                f"速度：{format_bytes(speed)}/s\n"
                f"预计剩余：{eta_text}\n"
                f"并行：{connections} 路（自动调速）"
            )
            last_progress[0] = now

    await update_progress(force=True)

    async def upload_part(part_no):
        nonlocal uploaded_bytes

        offset = part_no * part_size
        expected = min(part_size, total_size - offset)

        def read_chunk():
            with open(file_path, "rb") as fh:
                fh.seek(offset)
                return fh.read(expected)
        data = await asyncio.to_thread(read_chunk)

        if len(data) != expected:
            raise IOError(
                f"上传分块读取长度错误: part={part_no} "
                f"expected={expected} received={len(data)}"
            )

        for attempt in range(1, UPLOAD_PART_RETRIES + 1):
            try:
                result = await client(
                    functions.upload.SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_no,
                        file_total_parts=total_parts,
                        bytes=data,
                    )
                )

                if not result:
                    raise RuntimeError(
                        f"Telegram 拒绝上传分块: part={part_no}"
                    )

                return len(data)

            except FloodWaitError as e:
                logging.warning(
                    "Parallel upload FloodWait: file=%s part=%s "
                    "wait=%ss attempt=%s/%s",
                    file_path.name,
                    part_no,
                    e.seconds,
                    attempt,
                    UPLOAD_PART_RETRIES,
                )

                if attempt >= UPLOAD_PART_RETRIES:
                    raise

                await asyncio.sleep(e.seconds + 1)

            except asyncio.CancelledError:
                raise

            except Exception:
                logging.exception(
                    "Parallel upload part failed: file=%s part=%s "
                    "attempt=%s/%s",
                    file_path.name,
                    part_no,
                    attempt,
                    UPLOAD_PART_RETRIES,
                )

                if attempt >= UPLOAD_PART_RETRIES:
                    raise

                await asyncio.sleep(min(2 ** (attempt - 1), 10))

        raise RuntimeError(f"上传分块最终失败: part={part_no}")

    logging.info(
        "Dynamic parallel Telegram upload: file=%s size=%s "
        "connections=%s part_size=%s parts=%s",
        file_path.name,
        total_size,
        connections,
        part_size,
        total_parts,
    )

    while offset_part < total_parts:
        batch_start_part = offset_part
        batch_count = min(
            connections,
            total_parts - offset_part,
        )

        # 为了让每一批的大小与“每路约 32 MiB”一致，
        # 根据 UPLOAD_RANGE_PER_CONNECTION 计算每路应包含的 part 数。
        parts_per_connection = max(
            1,
            UPLOAD_RANGE_PER_CONNECTION // part_size,
        )
        batch_count = min(
            connections * parts_per_connection,
            total_parts - offset_part,
        )

        batch_parts = list(
            range(offset_part, offset_part + batch_count)
        )

        batch_started = time.monotonic()

        # 这一批最多 connections 个 worker。
        queue = asyncio.Queue()
        for part_no in batch_parts:
            queue.put_nowait(part_no)

        async def worker():
            nonlocal uploaded_bytes

            while True:
                try:
                    part_no = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return

                try:
                    part_bytes = await upload_part(part_no)
                    async with progress_lock:
                        uploaded_bytes += part_bytes
                finally:
                    queue.task_done()

                await update_progress()

        workers = [
            asyncio.create_task(worker())
            for _ in range(min(connections, batch_count))
        ]

        try:
            await asyncio.gather(*workers)
        except asyncio.CancelledError:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise
        except Exception:
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise

        batch_elapsed = max(time.monotonic() - batch_started, 0.001)
        batch_bytes = sum(
            min(part_size, total_size - p * part_size)
            for p in batch_parts
        )
        batch_speed = batch_bytes / batch_elapsed

        offset_part += batch_count

        logging.info(
            "Upload batch complete: file=%s connections=%s "
            "parts=%s bytes=%s speed=%.2f MB/s "
            "next_part=%s/%s",
            file_path.name,
            connections,
            batch_count,
            batch_bytes,
            batch_speed / 1024 / 1024,
            offset_part,
            total_parts,
        )

        # 第一批建立参考速度。
        if reference_speed is None:
            reference_speed = batch_speed
        else:
            if batch_speed >= reference_speed * UPLOAD_SPEED_UP_RATIO:
                new_connections = min(
                    UPLOAD_CONNECTIONS_MAX,
                    connections + UPLOAD_CONNECTIONS_STEP,
                )
                if new_connections != connections:
                    logging.info(
                        "Upload batch speed check: %.2f MB/s; "
                        "increasing connections to %s",
                        batch_speed / 1024 / 1024,
                        new_connections,
                    )
                    connections = new_connections
                reference_speed = batch_speed

            elif batch_speed <= reference_speed * UPLOAD_SPEED_DOWN_RATIO:
                new_connections = max(
                    UPLOAD_CONNECTIONS_MIN,
                    connections - UPLOAD_CONNECTIONS_STEP,
                )
                if new_connections != connections:
                    logging.info(
                        "Upload batch speed check: %.2f MB/s; "
                        "decreasing connections to %s",
                        batch_speed / 1024 / 1024,
                        new_connections,
                    )
                    connections = new_connections
                reference_speed = batch_speed

            else:
                logging.info(
                    "Upload batch speed check: %.2f MB/s; "
                    "keeping connections at %s",
                    batch_speed / 1024 / 1024,
                    connections,
                )

        await update_progress(force=True)

    # 严格确认所有字节都已成功提交。
    if uploaded_bytes != total_size:
        raise RuntimeError(
            f"上传总长度错误: expected={total_size} "
            f"uploaded={uploaded_bytes}"
        )

    # 所有分块成功后强制刷新到 100%，避免停在 97.x% 的旧进度。
    uploaded_bytes = total_size
    await update_progress(force=True)

    handle = types.InputFileBig(
        id=file_id,
        parts=total_parts,
        name=file_path.name,
    )

    logging.info(
        "Dynamic parallel Telegram upload complete: file=%s size=%s "
        "final_connections=%s parts=%s",
        file_path.name,
        total_size,
        connections,
        total_parts,
    )

    return handle



async def upload_file_with_retry(
    file_path,
    status_message=None,
    file_index=1,
    file_total=1,
    max_retries=3,
):
    """
    大文件使用真正的 Telegram SaveBigFilePart 多路分块上传。
    小文件保持原来的 client.upload_file()。
    """
    file_path = Path(file_path)
    total_size = file_size(file_path)

    if total_size >= UPLOAD_PARALLEL_THRESHOLD_MB * 1024 * 1024:
        for attempt in range(1, max_retries + 1):
            try:
                return await _parallel_big_upload(
                    file_path,
                    status_message=status_message,
                    file_index=file_index,
                    file_total=file_total,
                )

            except asyncio.CancelledError:
                raise

            except FloodWaitError as e:
                logging.warning(
                    "Upload FloodWait: file=%s wait=%ss attempt=%s/%s",
                    file_path.name,
                    e.seconds,
                    attempt,
                    max_retries,
                )

                if attempt >= max_retries:
                    break

                await asyncio.sleep(e.seconds + 1)

            except Exception:
                logging.exception(
                    "Parallel file upload failed: file=%s attempt=%s/%s",
                    file_path.name,
                    attempt,
                    max_retries,
                )

                if attempt >= max_retries:
                    break

                await asyncio.sleep(min(2 ** (attempt - 1), 30))

        try:
            await edit_status(
                status_message,
                f"❌ 文件上传失败\n\n"
                f"{file_path.name}\n"
                f"连续失败 {max_retries} 次\n"
                f"任务结束，不再继续发送媒体组"
            )
        except Exception:
            pass

        return None

    # 小文件：保留原上传方式。
    for attempt in range(1, max_retries + 1):
        started = time.monotonic()
        last_update = [0.0]

        async def progress(current, total):
            if not status_message or not total:
                return

            now = time.monotonic()
            if current < total and now - last_update[0] < 1.0:
                return

            elapsed = max(now - started, 0.001)
            speed = current / elapsed
            percent = max(0.0, min(100.0, current * 100 / total))
            remaining = max(total - current, 0)
            eta = remaining / speed if speed > 0 else 0

            eta_text = (
                f"{int(eta // 60)}分{int(eta % 60)}秒"
                if eta >= 60
                else f"{int(eta)}秒"
            )

            icon = "🎬" if is_video(file_path) else "🖼"
            retry_text = (
                f"\n重试：第 {attempt}/{max_retries} 次"
                if attempt > 1 else ""
            )

            status_text = (
                f"📤 准备媒体组：{file_index}/{file_total}\n\n"
                f"{icon} {file_path.name}\n"
                f"{progress_bar(percent)} {percent:5.1f}%\n"
                f"{format_bytes(current)} / {format_bytes(total)}\n"
                f"速度：{format_bytes(speed)}/s\n"
                f"预计剩余：{eta_text}\n"
                f"并行：单路（小文件）"
                f"{retry_text}"
            )

            # 进度回调绝不能等待 Telegram 的消息编辑 RPC。
            # 否则文件已经 100% 时，状态消息编辑卡住会把 upload_file 一起卡住。
            asyncio.create_task(edit_status(status_message, status_text))
            last_update[0] = now

        try:
            return await client.upload_file(
                str(file_path),
                file_size=total_size,
                progress_callback=progress,
            )

        except FloodWaitError as e:
            logging.warning(
                "Upload FloodWait: %s seconds",
                e.seconds,
            )

            if attempt >= max_retries:
                break

            try:
                await edit_status(
                    status_message,
                    f"⏳ Telegram 限流\n"
                    f"{file_path.name}\n"
                    f"等待 {e.seconds} 秒后重试 "
                    f"({attempt + 1}/{max_retries})"
                )
            except Exception:
                pass

            await asyncio.sleep(e.seconds + 2)

        except asyncio.CancelledError:
            raise

        except Exception as e:
            logging.exception(
                "File upload failed: %s attempt=%s/%s",
                file_path.name,
                attempt,
                max_retries,
            )

            if attempt >= max_retries:
                try:
                    await edit_status(
                        status_message,
                        f"❌ 文件上传失败\n\n"
                        f"{file_path.name}\n"
                        f"连续失败 {max_retries} 次\n"
                        f"任务结束，不再继续发送媒体组"
                    )
                except Exception:
                    pass

                return None

            wait_seconds = min(2 ** (attempt - 1), 30)

            try:
                await edit_status(
                    status_message,
                    f"⚠️ 上传连接中断\n\n"
                    f"{file_path.name}\n"
                    f"{type(e).__name__}\n"
                    f"{wait_seconds} 秒后重试 "
                    f"({attempt + 1}/{max_retries})"
                )
            except Exception:
                pass

            await asyncio.sleep(wait_seconds)

    return None



async def _get_video_metadata(file_path):
    """读取视频时长、宽、高；失败时返回安全的 Telegram 默认值。"""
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
        data=json.loads(stdout.decode("utf-8", errors="ignore"))
        stream=(data.get("streams") or [{}])[0]
        fmt=data.get("format") or {}
        return (
            float(fmt.get("duration") or 0),
            int(stream.get("width") or 1),
            int(stream.get("height") or 1),
        )
    except Exception:
        logging.exception("Failed to read video metadata: %s", file_path)
        return 0, 1, 1


async def _generate_video_thumbnail(file_path):
    """从视频首帧生成 Telegram 视频缩略图。"""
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


async def upload_media_group(
    files,
    target,
    caption=None,
    status_message=None,
):
    """
    阶段 1：逐个上传文件，并【立即】将其固化为 Telegram 媒体对象，防止服务器静默回收。
    阶段 2：所有媒体固化完毕后，一次性拼装发送媒体组。
    """
    total = len(files)
    entity = await client.get_input_entity(target)
    ready_media = []

    for index, file_path in enumerate(files, 1):
        # 无后缀/.bin 先嗅探文件头补扩展名再上传：纯后缀分类认不出
        # 图片时不再发成无扩展名 document（gif 补名后走下方 else，
        # 带 image/gif + DocumentAttributeAnimated 真 animation）。
        file_path = ensure_image_extension(file_path)
        files[index - 1] = file_path
        # 1. 物理分块上传，获取临时句柄
        handle = await upload_file_with_retry(
            file_path,
            status_message=status_message,
            file_index=index,
            file_total=total,
            max_retries=3,
        )

        if handle is None:
            raise RuntimeError(f"上传失败：{Path(file_path).name}")

        # 2. 拿到句柄后，立刻调用 UploadMediaRequest 固化
        path = Path(file_path)
        suffix = path.suffix.lower()

        if status_message:
            try:
                await edit_status(status_message, f"✅ {path.name} 上传完毕\n正在向 Telegram 固化媒体数据...")
            except Exception:
                pass

        try:
            if suffix in (".jpg", ".jpeg", ".png", ".webp"):
                uploaded = types.InputMediaUploadedPhoto(file=handle)
                uploaded_result = await client(functions.messages.UploadMediaRequest(peer=entity, media=uploaded))
                fm = utils.get_input_media(uploaded_result.photo)
                logging.info("Album media debug: file=%s handle=%s result=%s photo=%s fm=%s", path.name, type(handle).__name__, type(uploaded_result).__name__, type(getattr(uploaded_result, "photo", None)).__name__, type(fm).__name__)

            elif suffix in (".mp4", ".m4v", ".mov", ".webm"):
                duration, width, height = await _get_video_metadata(path)
                attributes = [
                    types.DocumentAttributeFilename(file_name=path.name),
                    types.DocumentAttributeVideo(
                        duration=duration,
                        w=width,
                        h=height,
                        supports_streaming=True,
                    ),
                ]
                thumb_path = await _generate_video_thumbnail(path)
                thumb_handle = None
                try:
                    if thumb_path:
                        thumb_handle = await client.upload_file(str(thumb_path))
                    uploaded = types.InputMediaUploadedDocument(
                        file=handle,
                        thumb=thumb_handle,
                        mime_type="video/mp4",
                        attributes=attributes,
                        force_file=False,
                        nosound_video=True,
                    )
                    uploaded_result = await client(functions.messages.UploadMediaRequest(peer=entity, media=uploaded))
                finally:
                    if thumb_path:
                        try:
                            thumb_path.unlink(missing_ok=True)
                        except Exception:
                            pass
                fm = utils.get_input_media(uploaded_result.document, supports_streaming=True)
                logging.info("Album media debug: file=%s handle=%s result=%s document=%s fm=%s", path.name, type(handle).__name__, type(uploaded_result).__name__, type(getattr(uploaded_result, "document", None)).__name__, type(fm).__name__)

            else:
                _img_mime = {
                    ".gif": "image/gif",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".png": "image/png",
                    ".webp": "image/webp",
                }.get(suffix, "application/octet-stream")
                uploaded = types.InputMediaUploadedDocument(
                    file=handle,
                    mime_type=_img_mime,
                    # .gif 在此带 DocumentAttributeAnimated，成为
                    # 可自动播放的真 animation，不是普通文件。
                    attributes=_build_document_attributes(path, types),
                    force_file=(_img_mime == "application/octet-stream"),
                )
                uploaded_result = await client(functions.messages.UploadMediaRequest(peer=entity, media=uploaded))
                fm = utils.get_input_media(uploaded_result.document)
                logging.info("Album media debug: file=%s handle=%s result=%s document=%s fm=%s", path.name, type(handle).__name__, type(uploaded_result).__name__, type(getattr(uploaded_result, "document", None)).__name__, type(fm).__name__)

            ready_media.append(fm)

        except FloodWaitError as e:
            logging.warning("固化媒体时触发 FloodWait，等待 %s 秒", e.seconds)
            await asyncio.sleep(e.seconds + 1)
            raise RuntimeError(f"媒体数据固化被限流中断，请重试 ({e})") from e
        except Exception as e:
            raise RuntimeError(f"媒体数据固化失败：{path.name} ({e})") from e

    # 3. 所有媒体固化完毕，开始执行严谨的 Album 拼装
    if status_message:
        try:
            await edit_status(status_message, f"📦 {total} 个媒体已安全固化\n正在发送媒体组...")
        except Exception:
            pass

    for chunk_start in range(0, len(ready_media), 10):
        chunk_media = ready_media[chunk_start:chunk_start + 10]
        multi_media = []

        for index, media_item in enumerate(chunk_media):
            msg = caption if caption and index == 0 else ""
            multi_media.append(
                types.InputSingleMedia(
                    media=media_item,
                    random_id=secrets.randbits(63),
                    message=msg,
                )
            )

        logging.info("Native SendMultiMedia START: target=%s count=%s files=%s", target, len(chunk_media), [Path(f).name for f in files[chunk_start:chunk_start + 10]])

        try:
            result = await client(functions.messages.SendMultiMediaRequest(peer=entity, multi_media=multi_media))
            logging.info("Native SendMultiMedia RETURNED: target=%s count=%s result=%s", target, len(chunk_media), type(result).__name__)

        except Exception as album_error:
            logging.exception("Album SendMultiMedia FAILED: %s", album_error)

            if ALBUM_DIAGNOSTIC_MODE:
                logging.error("Album diagnostic fallback START: count=%s", len(chunk_media))
                single_errors = []

                for index, media_item in enumerate(chunk_media):
                    file_name = Path(files[chunk_start + index]).name
                    logging.info("Single Send START: index=%s file=%s type=%s", index + 1, file_name, type(media_item).__name__)

                    try:
                        single_result = await client(functions.messages.SendMediaRequest(
                            peer=entity,
                            media=media_item,
                            message=caption if caption and index == 0 else ""
                        ))
                        logging.info("Single Send OK: index=%s file=%s result=%s", index + 1, file_name, type(single_result).__name__)
                    except Exception as single_error:
                        single_errors.append((file_name, single_error))
                        logging.exception("Single Send FAILED: index=%s file=%s error=%s", index + 1, file_name, single_error)

                logging.error("Album diagnostic fallback END: success=%s failed=%s", len(chunk_media) - len(single_errors), len(single_errors))

                if single_errors:
                    raise album_error
                continue

            raise

    if status_message:
        asyncio.create_task(edit_status(status_message, f"📦 媒体组发送完成\n{len(files)} 个媒体"))

    return True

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


async def process_album(messages, target, task_dir, status_message=None, source_peer=None, custom_name=None):
    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)

    downloaded = []

    # 只处理媒体消息，并按 Telegram message ID 保持原始媒体组顺序。
    messages = sorted(
        (m for m in messages if getattr(m, "media", None)),
        key=lambda m: m.id,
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
        )

        if not path or not Path(path).is_file() or Path(path).stat().st_size <= 0:
            raise RuntimeError(
                f"媒体组下载不完整：message_id={message.id}，未生成有效文件；"
                "不会将该媒体组登记为 ready 缓存。"
            )

        downloaded.append((message, path))

        # 不在下载过程中因为缓存瞬时超过上限而中止任务。
        # MAX_CACHE_GB 仅作为新任务建立时的最后容量保底，由 ensure_cache_room() 处理。

    if not downloaded:
        return 0

    # 取媒体组中第一条有 caption 的消息
    caption = None

    for message, _ in downloaded:
        text = getattr(message, "message", None)

        if text:
            caption = text
            break

    caption = _caption_with_name(caption, custom_name)

    output_files = []
    set_job_stage("切片")

    for index, (_, path) in enumerate(downloaded):
        if file_size(path) <= SPLIT_SIZE_MB * 1024 * 1024:
            output_files.append(path)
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

    # 下载/切片全部完成后立即登记为“可复用缓存”。
    # 即使后面的上传被取消，这些完整文件也会保留，下一次任务可直接复用。
    rel_files = [str(Path(x).resolve().relative_to(task_dir.resolve())) for x in output_files]
    _write_manifest(task_dir, {
        "version": 1,
        "ready": True,
        "peer": str(source_peer),
        "message_ids": [int(m.id) for m in messages],
        "output_files": rel_files,
        "created_at": time.time(),
        "last_used": time.time(),
        "use_count": 0,
        "miss_count": 0,
    })

    set_job_stage("上传")

    # Telegram album 每批最多 10 个媒体。
    # 大视频被切成多个 part 后，可能自然变成多个 album。
    await upload_media_group(
        output_files,
        target,
        caption=caption,
        status_message=status_message,
    )

    return len(downloaded)

# ============================================================
# 区间批量转发（个人号原生转发：不下载、不上传，服务器内部复制）
#
# 仅适用于未限制转发的频道。主贴按 50 条一批打包转发，相册不拆；
# 带评论的主贴单独转发，再把评论区媒体转发到目标频道该帖的评论区。
# 进度存 range_state.json，/stop 后可用 /resume 断点续转。
# ============================================================
# >>> 修改开始：区间批量转发
RANGE_STATE_FILE = BASE_DIR / "range_state.json"
RANGE_BATCH_SIZE = 10
RANGE_BATCH_INTERVAL = 30
RANGE_COOLDOWN_EVERY = 200
RANGE_COOLDOWN_SECONDS = 180

range_running = False
range_cancel_event = asyncio.Event()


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
    """个人号原生批量转发一批消息。

    FloodWait 时直接抛出，由主流程停任务、保存进度并报告，不再自动
    等待重试，避免限流升级；其他异常整批放弃并返回 None。
    成功返回 Telegram 的 Updates 结果。
    """
    if not msg_ids:
        return None
    while True:
        try:
            return await user_client(
                functions.messages.ForwardMessagesRequest(
                    from_peer=src_peer,
                    id=list(msg_ids),
                    to_peer=dst_peer,
                    drop_author=True,
                    top_msg_id=top_msg_id,
                )
            )
        except FloodWaitError:
            logging.warning(
                "Range forward FloodWait: stopping instead of waiting"
            )
            raise
        except Exception:
            logging.exception(
                "Range forward batch failed: %s-%s",
                msg_ids[0],
                msg_ids[-1],
            )
            return None


def extract_forwarded_id(updates):
    """从 ForwardMessagesRequest 的返回里取新消息 ID（目标频道里的帖子 ID）。"""
    for upd in getattr(updates, "updates", []) or []:
        msg = getattr(upd, "message", None)
        if msg is not None and getattr(msg, "id", None):
            return msg.id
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

    messages = []
    async for msg in user_client.iter_messages(
        discussion_peer,
        reply_to=anchor_id,
    ):
        if msg and msg.media:
            messages.append(msg)

    messages.sort(key=lambda m: m.id)
    return discussion_peer, messages


def pack_comment_chunks(messages):
    """把评论媒体打包成转发批次：媒体组单独成批，单条媒体才合并打包。

    媒体组只要和别的消息混在同一次转发里，到目标那边就会散成单条，
    所以每个媒体组必须独占一次转发请求。
    """
    units = []
    current = []
    current_gid = None
    for msg in messages:
        gid = getattr(msg, "grouped_id", None)
        if gid and gid == current_gid:
            current.append(msg)
            continue
        if current:
            units.append(current)
        current = [msg]
        current_gid = gid
    if current:
        units.append(current)

    chunks = []
    chunk = []
    for unit in units:
        unit_ids = [m.id for m in unit]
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


async def run_range_forward(src_peer, dst_peer, start_id, end_id, skip_comments, status_message):
    """区间批量转发主流程。进度持续写入 RANGE_STATE_FILE，支持 /resume。"""
    global range_running

    range_cancel_event.clear()
    range_running = True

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
        sent = await safe_forward_batch(src_peer, pending_ids, dst_peer)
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

    async def forward_comments(unit_ids, sent_updates):
        """把带评论主贴的评论区媒体转发到目标频道对应帖子的评论区。"""
        new_post_id = extract_forwarded_id(sent_updates)
        if new_post_id is None:
            return
        try:
            disc_peer, comment_messages = await fetch_comment_media_messages(
                src_peer,
                unit_ids[0],
            )
        except Exception:
            logging.exception("Range forward: failed to read comments")
            return
        if disc_peer is None or not comment_messages:
            return

        # 目标频道有讨论群时转发进评论区；没有时直接发到目标频道。
        dest_peer = dst_peer
        dest_top = None
        try:
            target_disc_peer, mirror_id = await resolve_discussion_peer(
                dst_peer,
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
        unit_ids = [m.id for m in unit]
        has_replies = (
            not skip_comments
            and any(
                getattr(m, "replies", None)
                and getattr(m.replies, "replies", 0) > 0
                for m in unit
            )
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
        sent = await safe_forward_batch(src_peer, unit_ids, dst_peer)
        state["last_id"] = unit_ids[-1]
        state["done_count"] = int(state.get("done_count", 0)) + len(unit_ids)
        processed_since_cool += len(unit_ids)
        save_range_state(state)
        if sent is not None and has_replies:
            await forward_comments(unit_ids, sent)
        await asyncio.sleep(RANGE_BATCH_INTERVAL)

    try:
        iter_kwargs = {
            "min_id": int(state["last_id"]),
            "reverse": True,
        }
        if end_id is not None:
            iter_kwargs["max_id"] = end_id + 1

        cur_album = []
        cur_gid = None

        try:
            async for msg in user_client.iter_messages(src_peer, **iter_kwargs):
                if range_cancel_event.is_set():
                    await flush_pending()
                    await edit_status(
                        status_message,
                        "⏸ 区间转发已暂停，发送 /resume 继续。",
                    )
                    return

                if not msg or isinstance(msg, types.MessageService):
                    continue
                if not msg.message and not msg.media:
                    continue

                if msg.grouped_id:
                    if msg.grouped_id == cur_gid:
                        cur_album.append(msg)
                    else:
                        if cur_album:
                            await handle_unit(cur_album)
                        cur_album = [msg]
                        cur_gid = msg.grouped_id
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
        except FloodWaitError as e:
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

# <<< 修改结束


# ============================================================
# 媒体直链下载转发（m3u8 / mpd / 视频直链 / 图片直链）
#
# 收到媒体直链后：m3u8 用 ffmpeg 整体拉流（失败时逐分片拼接），mpd
# 与视频文件直链用 yt-dlp 下载最高画质并合并为 mp4，图片直链直接
# 下载，最后走 upload_media_group 发到目标频道（视频自动带封面图，
# 超过 SPLIT_SIZE_MB 的视频自动切片）。链接后加 -n 名字可手动命名。
# ============================================================
# >>> 修改开始：媒体直链下载转发
MEDIA_URL_RE = re.compile(
    r"https?://[^\s<>\"']+?\.(?:m3u8|mpd|mp4|webm|mkv|flv|mov|m4v|jpg|jpeg|png|webp)(?:\?[^\s<>\"']*)?",
    re.IGNORECASE,
)
MEDIA_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
MEDIA_FILE_SUFFIXES = (
    ".m3u8", ".mpd", ".mp4", ".webm", ".mkv", ".flv", ".mov", ".m4v",
) + MEDIA_IMAGE_SUFFIXES
YTDLP_FORMATS = ("bv*+ba/best", "best")
from urllib.parse import urljoin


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


# >>> 修改开始：网页链接（yt-dlp 站点提取）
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
# <<< 修改结束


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


HLS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


async def _run_media_cmd(cmd):
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return 127, f"命令不存在：{cmd[0]}"
    _, stderr = await proc.communicate()
    return proc.returncode, stderr.decode("utf-8", errors="ignore").strip()


async def _fetch_playlist_text(url):
    proc = await asyncio.create_subprocess_exec(
        "curl", "-fsSL", "-A", HLS_UA, url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(
            "播放列表获取失败："
            + stderr.decode("utf-8", errors="ignore").strip()[-200:]
        )
    return stdout.decode("utf-8", errors="ignore")


def _parse_hls_playlist(text, base_url):
    """解析 m3u8 文本，返回 (variants, segments, map_uri, total_seconds)。

    variants 是 [(bandwidth, url)]（主播放列表才有）；segments 是媒体
    播放列表的分片 URL（已按 base_url 补全）；map_uri 是 fMP4 的
    EXT-X-MAP 初始化分片；total_seconds 是 EXTINF 标注的总时长。
    """
    variants = []
    segments = []
    map_uri = None
    total = 0.0
    pending_bandwidth = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            match = re.search(r"BANDWIDTH=(\d+)", line)
            pending_bandwidth = int(match.group(1)) if match else 0
            continue
        if line.startswith("#EXT-X-MAP:"):
            match = re.search(r'URI="([^"]+)"', line)
            if match:
                map_uri = urljoin(base_url, match.group(1))
            continue
        if line.startswith("#EXTINF:"):
            try:
                total += float(line.split(":", 1)[1].split(",", 1)[0])
            except (ValueError, IndexError):
                pass
            continue
        if line.startswith("#"):
            continue
        full_url = urljoin(base_url, line)
        if pending_bandwidth is not None:
            variants.append((pending_bandwidth, full_url))
            pending_bandwidth = None
        else:
            segments.append(full_url)
    return variants, segments, map_uri, total


async def _ffmpeg_copy_to_mp4(source, dest, user_agent=False):
    """ffmpeg -c copy 转封装为 mp4：先带 aac_adtstoasc 试，失败去掉再试。"""
    dest = Path(dest)
    for use_bsf in (True, False):
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if user_agent:
            cmd += [
                "-user_agent", HLS_UA,
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
            ]
        cmd += ["-i", str(source), "-c", "copy"]
        if use_bsf:
            cmd += ["-bsf:a", "aac_adtstoasc"]
        cmd += [str(dest)]
        code, _err = await _run_media_cmd(cmd)
        if code == 0 and dest.exists() and dest.stat().st_size > 0:
            return True
        dest.unlink(missing_ok=True)
    return False


def _hls_segment_keys(text, base_url, segment_count):
    """逐分片扫描 EXT-X-KEY，返回与分片等长的密钥表。

    每项为 None（不加密）或 (密钥 URL, IV 十六进制字符串)。
    EXT-X-KEY 没写 IV 时，按 HLS 规范用媒体序列号+分片序号作 IV。
    扫描结果与分片数对不上时整体返回全 None，宁可不解密也不错位。
    """
    keys = []
    current = None
    media_sequence = 0
    seg_index = 0
    pending_variant = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending_variant = True
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_sequence = int(line.split(":", 1)[1].split(",", 1)[0])
            except (ValueError, IndexError):
                pass
            continue
        if line.startswith("#EXT-X-KEY:"):
            if "METHOD=NONE" in line:
                current = None
                continue
            uri_match = re.search(r'URI="([^"]+)"', line)
            if "METHOD=AES-128" not in line or not uri_match:
                # SAMPLE-AES 等其它加密方式处理不了，标记为不可解密
                current = ("unsupported", "")
                continue
            iv_match = re.search(r"IV=0x([0-9A-Fa-f]+)", line)
            iv_hex = iv_match.group(1).lower().zfill(32) if iv_match else None
            current = (urljoin(base_url, uri_match.group(1)), iv_hex)
            continue
        if line.startswith("#"):
            continue
        if pending_variant:
            pending_variant = False
            continue
        if current is None:
            keys.append(None)
        elif current[0] == "unsupported":
            keys.append(current)
        else:
            key_url, iv_hex = current
            if iv_hex is None:
                iv_hex = format(media_sequence + seg_index, "032x")
            keys.append((key_url, iv_hex))
        seg_index += 1
    if len(keys) != segment_count:
        return [None] * segment_count
    return keys


async def _download_hls_segments(media_url, text, dest_dir):
    """逐分片下载 m3u8 并拼接为 media.mp4（ffmpeg 直拉失败时的回退）。"""
    dest_dir = Path(dest_dir)
    variants, segments, map_uri, _total = _parse_hls_playlist(text, media_url)
    if variants:
        media_url = max(variants, key=lambda item: item[0])[1]
        text = await _fetch_playlist_text(media_url)
        _v, segments, map_uri, _total = _parse_hls_playlist(text, media_url)
    if not segments:
        raise RuntimeError("播放列表里没有可下载的分片")

    seg_dir = dest_dir / "segs"
    seg_dir.mkdir(parents=True, exist_ok=True)
    seg_keys = _hls_segment_keys(text, media_url, len(segments))
    part_urls = ([map_uri] if map_uri else []) + segments
    part_keys = ([None] if map_uri else []) + seg_keys
    key_hex_cache = {}

    async def fetch_key_hex(key_url):
        if key_url in key_hex_cache:
            return key_hex_cache[key_url]
        key_path = seg_dir / f"key_{len(key_hex_cache)}.bin"
        code, err = await _run_media_cmd([
            "curl", "-fsSL", "--retry", "3", "--retry-all-errors",
            "--retry-delay", "2", "-A", HLS_UA,
            "-o", str(key_path), key_url,
        ])
        if code != 0 or not key_path.exists() or key_path.stat().st_size != 16:
            raise RuntimeError(f"解密密钥下载失败：{err[-150:]}")
        key_hex = key_path.read_bytes().hex()
        key_hex_cache[key_url] = key_hex
        return key_hex

    part_files = []
    for index, part_url in enumerate(part_urls):
        part_path = seg_dir / f"part{index:05d}"
        code, err = 1, ""
        for attempt in range(4):
            code, err = await _run_media_cmd([
                "curl", "-fsSL", "--retry", "3", "--retry-all-errors",
                "--retry-delay", "2", "-A", HLS_UA,
                "-o", str(part_path), part_url,
            ])
            if code == 0 and part_path.exists() and part_path.stat().st_size > 0:
                break
            if attempt < 3:
                await asyncio.sleep((2, 5, 10)[attempt])
        if code != 0 or not part_path.exists() or part_path.stat().st_size == 0:
            raise RuntimeError(
                f"分片下载失败（第 {index + 1}/{len(part_urls)} 个）：{err[-150:]}"
            )
        key_info = part_keys[index]
        if key_info is not None:
            if key_info[0] == "unsupported":
                raise RuntimeError("该视频用了不支持的加密方式（非 AES-128）")
            key_hex = await fetch_key_hex(key_info[0])
            dec_path = seg_dir / f"part{index:05d}.dec"
            code, err = await _run_media_cmd([
                "openssl", "enc", "-d", "-aes-128-cbc",
                "-K", key_hex, "-iv", key_info[1],
                "-in", str(part_path), "-out", str(dec_path),
            ])
            if code != 0 or not dec_path.exists() or dec_path.stat().st_size == 0:
                if "命令不存在" in err:
                    raise RuntimeError(
                        "服务器缺少 openssl 命令，无法解密加密分片"
                        "（请先 apt install -y openssl）"
                    )
                raise RuntimeError(
                    f"分片解密失败（第 {index + 1}/{len(part_urls)} 个）：{err[-150:]}"
                )
            dec_path.replace(part_path)
        part_files.append(part_path)

    dest = dest_dir / "media.mp4"
    with open(part_files[0], "rb") as fh:
        head = fh.read(16)
    if map_uri is None and head[4:8] == b"ftyp":
        # 分片本身是完整 mp4 文件：用 concat 分离器无损拼接
        list_path = seg_dir / "concat.txt"
        list_path.write_text(
            "".join(f"file '{path.resolve()}'\n" for path in part_files),
            encoding="utf-8",
        )
        code, err = await _run_media_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-c", "copy", str(dest),
        ])
        if code != 0 or not dest.exists() or dest.stat().st_size == 0:
            raise RuntimeError("mp4 分片拼接失败：" + err[-200:])
        return dest

    # TS / fMP4 分片流：二进制顺序拼接后转封装
    joined = seg_dir / "joined.bin"
    with open(joined, "wb") as out:
        for part_path in part_files:
            with open(part_path, "rb") as fh:
                shutil.copyfileobj(fh, out, 1024 * 1024)
    if not await _ffmpeg_copy_to_mp4(joined, dest):
        raise RuntimeError("分片拼接后转封装 mp4 失败")
    return dest


async def _download_m3u8(url, dest_dir):
    """m3u8 下载：ffmpeg 按播放器方式整体拉流；失败或时长明显不足时
    回退为逐分片下载拼接。"""
    dest_dir = Path(dest_dir)
    dest = dest_dir / "media.mp4"

    text = ""
    total = 0.0
    try:
        text = await _fetch_playlist_text(url)
        variants, _s, _m, total = _parse_hls_playlist(text, url)
        if variants:
            variant_url = max(variants, key=lambda item: item[0])[1]
            variant_text = await _fetch_playlist_text(variant_url)
            _v, _s, _m, total = _parse_hls_playlist(variant_text, variant_url)
    except Exception:
        logging.warning("读取 m3u8 播放列表失败，直接尝试 ffmpeg 拉流：%s", url)

    pulled = await _ffmpeg_copy_to_mp4(url, dest, user_agent=True)
    if not pulled:
        await asyncio.sleep(5)
        pulled = await _ffmpeg_copy_to_mp4(url, dest, user_agent=True)
    if pulled:
        if total <= 0:
            return dest
        duration, _w, _h = await _get_video_metadata(dest)
        if duration == 0 or duration >= total * 0.9:
            return dest
        logging.warning(
            "ffmpeg 直拉时长不足（%.1f < %.1f），回退逐分片下载", duration, total
        )
        dest.unlink(missing_ok=True)

    if not text:
        text = await _fetch_playlist_text(url)
    return await _download_hls_segments(url, text, dest_dir)


async def download_stream_url(url, dest_dir):
    """流媒体/视频直链下载，返回文件路径。

    m3u8 不走 yt-dlp：yt-dlp 对缺少 #EXT-X-TARGETDURATION 的播放列表
    会把每个分片当作独立 format，-f best 只下其中一个（几百 MB 的视频
    只下到几秒）。m3u8 改走 _download_m3u8；mpd 与单文件直链仍走 yt-dlp。
    """
    dest_dir = Path(dest_dir)
    if _media_url_suffix(url) == ".m3u8":
        return await _download_m3u8(url, dest_dir)
    base_cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--merge-output-format", "mp4",
        "--remux-video", "mp4",
        "--retries", "10",
        "--fragment-retries", "10",
        "-o", str(dest_dir / "media.%(ext)s"),
    ]
    last_error = ""
    for fmt in YTDLP_FORMATS:
        proc = await asyncio.create_subprocess_exec(
            *base_cmd, "-f", fmt, url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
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
            media_file = await download_stream_url(url, job_dir)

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
        if not caption and _media_url_suffix(url) not in MEDIA_FILE_SUFFIXES:
            # 网页链接没有现成说明：取视频原标题当说明（取不到就留空）。
            caption = await fetch_webpage_title(url)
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

# <<< 修改结束


# ============================================================
# 命令
# ============================================================
@client.on(events.NewMessage(pattern=r"^/start$"))
async def start_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    get_user(event.sender_id)

    await event.reply(
        "媒体转存 Bot\n\n"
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
        "/clearfailed - 清空失败记录\n"
        "/range - 区间批量转发\n"
        "/stop - 停止区间转发\n"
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


# >>> 修改开始：/target 设置时校验目标类型（频道/超级群/普通群）
async def describe_target_chat(peer_id):
    """查目标 ID 是频道、超级群还是普通群。

    返回 (类型名, 标题)；查不到返回 (None, 原因)。
    先用个人号查（转发/下载都走它，目标一般它在里面），
    再用机器人号查；两个号都查不到时不存、不改，只报原因。
    """
    last_error = None
    for candidate in (user_client, client):
        if candidate is None:
            continue
        try:
            entity = await candidate.get_entity(peer_id)
        except Exception as exc:  # noqa: BLE001 - 只记原因，换下一个号查
            last_error = exc
            continue
        title = getattr(entity, "title", None) or ""
        if isinstance(entity, types.Channel):
            if getattr(entity, "megagroup", False):
                return "超级群", title
            return "频道", title
        if isinstance(entity, types.Chat):
            return "普通群", title
        return "未知类型", title
    return None, f"两个号都查不到（{last_error}），可能还没被拉进去"


@client.on(events.NewMessage(pattern=r"^/restart$"))
async def restart_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return
    # 手动重启：先持久化队列再退出进程，systemd Restart=always 拉回，
    # 未完成任务启动后自动恢复排队。假运行时也能用它脱困。
    save_persistent_queue()
    await event.reply("🔄 正在重启机器人，未完成任务会自动恢复排队。")
    logging.warning("Manual /restart by user=%s; exiting for systemd restart.", event.sender_id)
    threading.Timer(1, lambda: os._exit(0)).start()


@client.on(events.NewMessage(pattern=r"^/target(?:\s+(-100\d+|default))?$"))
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

    # >>> 修改开始：/target default 恢复默认目标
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
    # <<< 修改结束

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
# <<< 修改结束


# >>> 修改开始：区间批量转发命令 /range /stop /resume
@client.on(events.NewMessage(pattern=r"^/range(?:\s+(.+))?$"))
async def range_handler(event):
    if not is_allowed(event.sender_id):
        return

    if not ENABLE_USER_LOGIN or user_client is None:
        await event.reply(
            "❌ 区间转发需要先启用个人号登录（原生转发由个人号执行）。"
        )
        return

    if USER_SESSION_LOCKED:
        await event.reply(
            "❌ 个人号已在另一个进程中运行，本进程未重复开启，无法执行区间转发。"
        )
        return

    if range_running:
        await event.reply("⚠️ 当前已有区间转发在运行，发送 /stop 可停止。")
        return

    raw = (event.pattern_match.group(1) or "").strip()
    # 评论区改为显式开启：带 -c 才一并转发，不带只搬主贴。
    # （旧参数 -m 已移除；习惯性写上会被当无效词忽略，结果一样是跳过。）
    flag_c = bool(re.search(r"(?<!\S)-c(?!\S)", raw))
    skip_comments = not flag_c
    tokens = [t for t in raw.split() if t not in ("-m", "-c")]

    if len(tokens) < 2:
        await event.reply(
            "用法：\n"
            "/range <起始链接> <结束链接|结束ID|end> [-c]\n"
            "-c 表示连评论区一并转发；不加只搬主贴。"
        )
        return

    parsed_start = parse_message_link(tokens[0])
    if not parsed_start:
        await event.reply("❌ 第一个参数不是有效的消息链接。")
        return
    src_peer, start_id = parsed_start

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


@client.on(events.NewMessage(pattern=r"^/stop$"))
async def range_stop_handler(event):
    if not is_allowed(event.sender_id):
        return

    if range_running:
        range_cancel_event.set()
        await event.reply(
            "⏳ 正在完成当前批次后停止，进度会保存，之后可 /resume 继续。"
        )
    else:
        await event.reply("当前没有正在运行的区间转发。")


@client.on(events.NewMessage(pattern=r"^/resume$"))
async def range_resume_handler(event):
    if not is_allowed(event.sender_id):
        return

    if range_running:
        await event.reply("⚠️ 当前已有区间转发在运行。")
        return

    if not ENABLE_USER_LOGIN or user_client is None:
        await event.reply("❌ 区间转发需要先启用个人号登录。")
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

# <<< 修改结束


@client.on(events.NewMessage(pattern=r"^/status$"))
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
        f"目标频道：{user['target']}\n"
        f"缓存：{cache_size_gb():.2f}/{MAX_CACHE_GB} GB\n"
        f"视频分片阈值：{SPLIT_SIZE_MB} MB\n"
        f"媒体组探测范围：前后各 {GROUP_PROBE_RADIUS} 个消息 ID\n"
        f"并发上限：{MAX_CONCURRENT_TASKS}\n"
        f"你的任务：运行中 {running} 个，排队中 {queued} 个\n"
        f"全局队列等待：{JOB_QUEUE.qsize()} 个"
    )


@client.on(events.NewMessage(pattern=r"^/queue$"))
async def queue_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    # /queue 是查看命令：每次查看时都重新建立总状态盒子。
    # 先删除旧盒子，再把新的状态消息发到当前 /queue 消息下面，确保总在最下面。
    # 新消息从创建这一刻开始计算 5 秒编辑周期。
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


@client.on(events.NewMessage(pattern=r"^/cancel$"))
async def cancel_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return
    await event.reply("请在状态列表直接点击 /cancel_xxxxxxxx 的快捷命令以精准取消对应任务。")

@client.on(events.NewMessage(pattern=r"^/cancel_([a-f0-9]{8})$"))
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
                save_persistent_queue()
                await refresh_global_status()
                return
                
    await event.reply(f"⚠️ 找不到可以取消的任务 [{short_id}]。它可能已经完成或被清除。")

@client.on(events.NewMessage(pattern=r"^/cancelall$"))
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


@client.on(events.NewMessage(pattern=r"^/clearqueue$"))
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
    save_persistent_queue()
    await refresh_global_status()
    await event.reply("🧹 任务队列已全部清空。\n缓存不会删除。")


@client.on(events.NewMessage(pattern=r"^/failed$"))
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

    text = "\n".join(lines)
    for start in range(0, len(text), 3800):
        await event.reply(text[start:start + 3800], link_preview=False)


@client.on(events.NewMessage(pattern=r"^/retry(?:\s+(\S+))?$"))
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
        await JOB_QUEUE.put(job)

    save_persistent_queue()
    await event.reply(f"🔁 已重新入队 {len(chosen)} 条失败任务。")


@client.on(events.NewMessage(pattern=r"^/clearfailed$"))
async def clearfailed_handler(event):
    if not is_allowed(event.sender_id):
        await event.reply("你没有权限使用此 Bot。")
        return

    user_id = int(event.sender_id)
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


@client.on(events.NewMessage(pattern=r"^/clearcache$"))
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

    before = cache_size_gb()
    cleanup_old_tasks()
    after = cache_size_gb()

    await event.reply(
        f"🧹 缓存清理完成。\n"
        f"清理前：{before:.2f} GB\n"
        f"清理后：{after:.2f} GB"
    )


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

    # >>> 修改开始：解析强制用户号标记和评论区参数
    force_user = " -r" in link
    with_comments = " -c" in link
    clean_link = link.replace(" -r", "").replace(" -c", "").strip()
    comment_id = parse_comment_id(clean_link)
    # <<< 修改结束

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
        # >>> 修改开始：智能三级回退 + 强制指定逻辑
        source_client = None
        source_peer = None
        source_message_id = None
        linked_message = None

        if comment_id is not None:
            # 分支 1：评论区专属（必须用个人号）
            if not ENABLE_USER_LOGIN or user_client is None:
                await edit_status(
                    status_message,
                    "❌ 这是评论区链接，请先启用普通用户登录并配置 USER_SESSION_STRING。"
                )
                return False
            
            source_peer, linked_message = await get_comment_message(peer, message_id, comment_id)
            source_message_id = comment_id
            source_client = user_client
            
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
            
            if force_user and ENABLE_USER_LOGIN and user_client:
                # 分支 2：链接带了 -r，强制直接用个人号
                source_client = user_client
                try:
                    linked_message = await get_linked_message(peer, message_id, source_client=source_client)
                except Exception:
                    linked_message = None
            else:
                # 分支 3：默认优先让 Bot 干活
                source_client = client
                try:
                    linked_message = await get_linked_message(peer, message_id, source_client=source_client)
                except Exception:
                    linked_message = None
                
                # 分支 4：智能回退（Bot 无权限且配了个人号，自动切个人号兜底重试）
                if not linked_message and ENABLE_USER_LOGIN and user_client:
                    source_client = user_client
                    try:
                        linked_message = await get_linked_message(peer, message_id, source_client=source_client)
                    except Exception:
                        linked_message = None

            if not linked_message:
                await edit_status(
                    status_message,
                    "❌ 找不到这个消息。请确认 Bot 或普通账号有权限访问该群组/频道。"
                )
                return False
        # <<< 修改结束

        if not linked_message.media:
            # >>> 修改开始：帖子本身无媒体时，带 -c 的频道帖子仍尝试转存评论区媒体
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
            # <<< 修改结束
            await edit_status(
                status_message,
                "❌ 这个链接指向的消息没有媒体。"
            )
            return False

        # >>> 修改开始：带 -c 才在主贴传输前判断评论区能不能转，不行立即提示
        comments_state = "ok" if with_comments else "skip"
        if comment_id is None and with_comments:
            comments_state = await precheck_comments(
                peer,
                message_id,
                status_message=status_message,
                source_client=source_client,
            )
        # <<< 修改结束

        set_job_stage("读取媒体组")
        # 第二步：如果是媒体组，精确探测同 grouped_id 的成员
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

        # >>> 修改开始：评论媒体按实际讨论群 Peer 和评论消息 ID 匹配缓存
        cached = find_cached_task(source_peer, source_message_id)
        # <<< 修改结束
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
            await edit_status(
                status_message,
                f"♻️ 命中缓存：{len(cached_files)} 个文件\n开始上传..."
            )
            set_job_stage("上传")
            count = await upload_media_group(
                cached_files,
                target,
                caption=_caption_with_name(
                    next((getattr(m, "message", None) for m in messages if getattr(m, "message", None)), None),
                    custom_name,
                ),
                status_message=status_message,
            )
            # send_album_from_handles 已经安排最终状态更新。
            # 这里不再同步编辑，避免覆盖“📦 媒体组发送完成”并阻塞下一任务。
            # >>> 修改开始：帖子转存完成后自动转存评论区媒体
            if comment_id is None and comments_state == "ok":
                await maybe_transfer_comments(
                    peer,
                    message_id,
                    target,
                    status_message=status_message,
                    source_client=source_client,
                )
            # <<< 修改结束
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
            linked_message.grouped_id,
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
        count = await process_album(
            messages,
            target,
            task_dir,
            status_message=status_message,
            source_peer=source_peer,
            custom_name=custom_name,
        )

        # send_album_from_handles 已经安排最终状态更新。
        # 不再等待额外的状态编辑，队列可以立即处理下一个任务。
        # >>> 修改开始：帖子转存完成后自动转存评论区媒体
        if comment_id is None and comments_state == "ok":
            await maybe_transfer_comments(
                peer,
                message_id,
                target,
                status_message=status_message,
                source_client=source_client,
            )
        # <<< 修改结束
        if comment_id is None and with_comments:
            flush_comment_failure(event.sender_id, link)
        return True

    except asyncio.CancelledError:
        # 不把任务取消转换成 False。
        # worker 会区分用户 /cancel 与机器人关闭/重启。
        raise

    except (ConnectionError, asyncio.TimeoutError) as e:
        # Telegram 连接断开/请求超时：不计入最终失败，交给 worker 重新排队。
        logging.warning(
            "Telegram/network interruption; keeping job for retry: %s: %s",
            type(e).__name__,
            e,
        )
        raise RetryableTransferError(str(e)) from e

    except FloodWaitError as e:
        await edit_status(
            status_message,
            f"⏳ Telegram 限流：等待 {e.seconds} 秒。"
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


@client.on(events.NewMessage)
async def link_handler(event):
    global BATCH_TOTAL, BATCH_COMPLETED, BATCH_FAILED, BATCH_CANCELLED
    global GLOBAL_STATUS_MESSAGE, GLOBAL_STATUS_CHAT_ID, GLOBAL_STATUS_MESSAGE_ID, GLOBAL_LAST_USER_MESSAGE_ID

    if not is_allowed(event.sender_id):
        return
    if event.raw_text.startswith("/"):
        return

    # >>> 修改开始：媒体直链（m3u8 / mp4 / 图片等）下载转发
    # 直链与 TG 链接共用同一任务队列：统一排队、状态、取消与失败列表。
    media_urls = extract_media_urls(event.raw_text)
    # >>> 修改开始：网页链接（yt-dlp 站点提取）
    web_urls = extract_web_urls(event.raw_text)
    # <<< 修改结束
    name_match = re.search(r"\s-n\s+(.+)$", event.raw_text, re.DOTALL)
    custom_name = name_match.group(1).strip() if name_match else None
    # <<< 修改结束

    # 一条消息中允许粘贴任意多个 Telegram 链接。
    # 一条消息中允许粘贴任意多个 Telegram 链接。
    links = []
    seen = set()
    
    # 检查整条消息是否带有全局的 -r 强制指令
    global_force_user = bool(re.search(r"\b-r\b", event.raw_text))
    global_with_comments = bool(re.search(r"\b-c\b", event.raw_text))

    for match in TG_LINK_RE.finditer(event.raw_text):
        link_text = match.group(0)
        parsed = parse_message_link(link_text)
        if not parsed:
            continue
            
        normalized = link_text.strip()
        
        # 如果整条消息带 -r，或者当前链接后面紧跟 -r，就给该链接字符串打上标记
        tail = event.raw_text[match.end():]
        if global_force_user or re.match(r"^[ \t]+-r\b", tail):
            if not normalized.endswith(" -r"):
                normalized += " -r"
        if global_with_comments or re.match(r"^[ \t]+-c\b", tail):
            if not normalized.endswith(" -c"):
                normalized += " -c"
                
        if normalized not in seen:
            seen.add(normalized)
            links.append((normalized, parsed))

    if not links and not media_urls and not web_urls:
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

    # >>> 修改开始：媒体直链入队（与 TG 链接同批统计、同一状态消息）
    for media_url in media_urls:
        media_job_id = uuid.uuid4().hex
        media_job = TransferJob(
            job_id=media_job_id,
            user_id=event.sender_id,
            link=media_url,
            event=event,
            kind="media",
            custom_name=custom_name,
        )
        JOBS[media_job_id] = media_job
        USER_JOBS.setdefault(event.sender_id, []).append(media_job_id)
        BATCH_TOTAL += 1
        await JOB_QUEUE.put(media_job)
    # <<< 修改结束

    # >>> 修改开始：网页链接入队（与直链同批统计、同一状态消息）
    for web_url in web_urls:
        web_job_id = uuid.uuid4().hex
        web_job = TransferJob(
            job_id=web_job_id,
            user_id=event.sender_id,
            link=web_url,
            event=event,
            kind="web",
            custom_name=custom_name,
        )
        JOBS[web_job_id] = web_job
        USER_JOBS.setdefault(event.sender_id, []).append(web_job_id)
        BATCH_TOTAL += 1
        await JOB_QUEUE.put(web_job)
    # <<< 修改结束

    for link_text, (peer, message_id) in links:
        job_id = uuid.uuid4().hex
        # >>> 修改开始：评论链接尚未解析讨论群，不能用频道帖子 ID 预登记缓存
        cached_dir = (
            None
            if parse_comment_id(link_text) is not None
            else note_new_cache_task(peer, message_id)
        )
        # <<< 修改结束
        job = TransferJob(
            job_id=job_id,
            user_id=event.sender_id,
            link=link_text,
            event=event,
            cache_dir=str(cached_dir) if cached_dir else None,
            custom_name=custom_name,
        )
        if cached_dir:
            reserve_cache(cached_dir)

        JOBS[job_id] = job
        USER_JOBS.setdefault(event.sender_id, []).append(job_id)
        BATCH_TOTAL += 1
        await JOB_QUEUE.put(job)

    save_persistent_queue()
    await refresh_global_status()


async def transfer_worker(worker_id):
    logging.info("Queue worker %s started.", worker_id)

    while True:
        job = await JOB_QUEUE.get()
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
            interrupted = False
            retryable = False
            try:
                result = await job.task
            except RetryableTransferError as e:
                # 网络/Telegram 连接问题：保留任务，不计失败。
                retryable = True
                job.status = "排队中"
                logging.warning(
                    "Job kept for retry after Telegram/network interruption: %s (%s)",
                    job.job_id,
                    e,
                )
            except asyncio.CancelledError:
                # systemd restart、机器人关闭或进程退出时：
                # 不把当前任务转换成“失败”。保持运行中并持久化，
                # 下一次启动会自动恢复为排队中。
                # 但 worker 自己被取消时必须把取消传下去：吞掉会让
                # worker 回到队列等待、main 的 gather 永远等不到，
                # 进程假运行、队列再也不动（2026-12-25 卡死根因）。
                interrupted = True
                logging.warning(
                    "Job interrupted by bot shutdown/restart; preserving: %s",
                    job.job_id,
                )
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
            if job.status == "排队中" and not job.cancelled:
                await asyncio.sleep(5)
                await JOB_QUEUE.put(job)


async def register_bot_commands():
    """注册 Telegram 原生命令菜单，输入 / 时自动显示命令。"""
    commands = [
        types.BotCommand("start", "开始使用"),
        types.BotCommand("target", "设置转存目标"),
        types.BotCommand("range", "区间批量转发"),
        types.BotCommand("stop", "暂停区间转发"),
        types.BotCommand("resume", "继续区间转发"),
        types.BotCommand("status", "查看状态"),
        types.BotCommand("queue", "查看任务队列"),
        types.BotCommand("cancel", "取消一个任务"),
        types.BotCommand("cancelall", "取消全部任务"),
        types.BotCommand("clearqueue", "清空任务队列"),
        types.BotCommand("failed", "查看失败任务链接"),
        types.BotCommand("clearcache", "清理残留缓存"),
        types.BotCommand("restart", "重启机器人（任务自动恢复）"),
    ]

    try:
        await client(
            functions.bots.SetBotCommandsRequest(
                scope=types.BotCommandScopeDefault(),
                lang_code="",
                commands=commands,
            )
        )
        logging.info("Telegram bot command menu registered.")
    except Exception:
        logging.exception("Failed to register Telegram bot command menu.")


# ============================================================
# 启动
# ============================================================
# >>> 修改开始：提供内置用户 Session String 生成模式，无需另建脚本
async def generate_user_session():
    if API_ID == 12345678 or API_HASH == "PUT_YOUR_API_HASH_HERE":
        raise RuntimeError(
            "请先在配置文件 /etc/tg-media-bot/config.json 中填写真实 API_ID 和 API_HASH，再运行 --login-user。"
        )

    login_client = TelegramClient(
        StringSession(),
        API_ID,
        API_HASH,
    )
    try:
        await login_client.start()
        me = await login_client.get_me()
        session_string = login_client.session.save()
        print("\n登录成功。以下是 USER_SESSION_STRING，请妥善保管：\n")
        print(session_string)
        print("\n账号：@%s（ID：%s）" % (me.username or "无用户名", me.id))
        print("将字符串填入 /etc/tg-media-bot/config.json 的 USER_SESSION_STRING，并把 ENABLE_USER_LOGIN 改为 true。")
    finally:
        await login_client.disconnect()
# <<< 修改结束


def check_external_tools():
    """启动自检：媒体下载依赖的外部命令缺失时在日志里写明影响。

    ffmpeg/ffprobe/curl 缺失会影响全部直链下载；openssl 仅在
    AES-128 加密 m3u8 走逐分片回退时才用到；yt-dlp 仅 mpd 与
    单文件直链用到。缺失不阻止机器人启动，只打警告。
    """
    tools = {
        "ffmpeg": "直链下载与视频切片",
        "ffprobe": "读取视频时长/尺寸",
        "curl": "直链与 HLS 分片下载",
        "openssl": "AES-128 加密 m3u8 的分片解密",
    }
    for name, usage in tools.items():
        if shutil.which(name) is None:
            logging.warning("外部命令缺失：%s（影响：%s）", name, usage)
    # yt-dlp 是以当前 Python 的模块方式调用的（-m yt_dlp），查模块而非命令
    if importlib.util.find_spec("yt_dlp") is None:
        logging.warning("外部命令缺失：yt-dlp 模块（影响：mpd 与单文件直链下载）")


async def main():
    global user_client, USER_SESSION_LOCKED

    setup_logging()
    check_external_tools()
    acquire_single_instance()
    ensure_dirs()

    USERS.update(
        load_users()
    )

    logging.info(
        "Starting Telegram media transfer bot..."
    )

    logging.info(
        "Cache limit: %s GB",
        MAX_CACHE_GB,
    )

    logging.info(
        "Video split size: %s MB",
        SPLIT_SIZE_MB,
    )

    logging.info(
        "Album probe radius: %s",
        GROUP_PROBE_RADIUS,
    )

    logging.info(
        "Max concurrent tasks: %s",
        MAX_CONCURRENT_TASKS,
    )

    await client.start(
        bot_token=BOT_TOKEN
    )

    # >>> 修改开始：按开关连接并验证普通用户 Session（个人号全局只连接一个）
    if ENABLE_USER_LOGIN:
        if user_client is None:
            raise RuntimeError(
                "已启用用户登录，但 USER_SESSION_STRING 为空。"
            )
        if user_client.is_connected():
            logging.info(
                "Optional user session already connected; skip duplicate connect."
            )
        elif not acquire_user_session_lock():
            # 个人号已被另一个进程占用：本进程不再重复开启，避免同一会话
            # 被两处使用导致被 Telegram 作废；机器人本体继续运行。
            USER_SESSION_LOCKED = True
            user_client = None
            logging.error(
                "个人号会话已被另一个进程占用，本进程不再重复开启个人号；"
                "需要个人号的功能（评论区等）在本进程不可用。"
            )
        else:
            try:
                await user_client.connect()
            except AuthKeyDuplicatedError:
                USER_SESSION_LOCKED = True
                user_client = None
                logging.error(
                    "Telegram 报告个人号会话已被其他地方使用"
                    "（AuthKeyDuplicatedError），本进程不再重复开启个人号；"
                    "请确认没有其他服务器或进程在用同一个会话字符串。"
                )
            if user_client is not None:
                if not await user_client.is_user_authorized():
                    await user_client.disconnect()
                    raise RuntimeError(
                        "USER_SESSION_STRING 未授权或已失效，请重新生成 Session String。"
                    )
                user_me = await user_client.get_me()
                logging.info(
                    "Optional user session enabled: user_id=%s username=%s",
                    user_me.id,
                    user_me.username or "(no username)",
                )
    else:
        logging.info("Optional user session disabled; using bot client for source reads.")
    # <<< 修改结束

    me = await client.get_me()

    await register_bot_commands()

    # 后台预热 TDLib 高速下载引擎，两个号的状态都会打到日志里（不阻塞启动）
    asyncio.create_task(_init_tdlib_engines())

    # 从磁盘恢复任务：上次“运行中”统一回到排队，完整 ready=True 缓存可直接复用，
    # 未完成缓存会在 run_transfer 中被清理并重新下载。
    restored_jobs = load_persistent_queue()
    rebuild_job_indexes(restored_jobs)

    if restored_jobs:
        for job in restored_jobs:
            await JOB_QUEUE.put(job)
        try:
            # 找到这行！把里面的 force_new=False 改成 True！
            await create_or_move_global_status(force_new=True) 
            await refresh_global_status()
        except Exception:
            logging.exception("Failed to restore global status message.")

    logging.info(
        "Bot started: @%s",
        me.username or me.id,
    )

    logging.info(
        "Restored persistent jobs: %s",
        len(restored_jobs),
    )

    logging.info(
        "Starting FIFO queue workers: %s",
        MAX_CONCURRENT_TASKS,
    )

    for worker_id in range(1, MAX_CONCURRENT_TASKS + 1):
        QUEUE_WORKERS.append(
            asyncio.create_task(
                transfer_worker(worker_id)
            )
        )

    logging.info(
        "Waiting for Telegram message links..."
    )

    try:
        await client.run_until_disconnected()
    finally:
        logging.info("Stopping queue workers...")
        # 兜底硬退出：TDLib 非守护线程可能让进程退不掉、systemd 显示
        # 假运行。清理超过 10 秒直接退出，队列已持久化、重启自动恢复，
        # systemd Restart=always 会把进程拉回来。
        def _force_exit():
            logging.error("Shutdown cleanup timed out; forcing exit.")
            os._exit(0)
        threading.Timer(10, _force_exit).start()

        for engine in list(_td_engines.values()):
            engine.close()

        for worker in QUEUE_WORKERS:
            worker.cancel()

        await asyncio.gather(
            *QUEUE_WORKERS,
            return_exceptions=True,
        )

        QUEUE_WORKERS.clear()

        # >>> 修改开始：正常退出时关闭可选用户客户端
        if user_client is not None and user_client.is_connected():
            await user_client.disconnect()
        # <<< 修改结束


# >>> 修改开始：--login-user 用于一次性生成普通账号 StringSession
if __name__ == "__main__":
    try:
        if "--login-user" in sys.argv:
            asyncio.run(generate_user_session())
        else:
            asyncio.run(main())
    except KeyboardInterrupt:
        print("Bot stopped.")
# <<< 修改结束
