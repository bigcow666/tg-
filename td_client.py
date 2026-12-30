"""TDLib 客户端层（tg- v2）：一个账号一个 TdClient 实例。

只依赖 tdjson（官方 TDLib 的 C 接口绑定）。所有方法收发 TDLib JSON 对象
（dict），消息 ID 对外用 Telegram 通用编号（即 TDLib id >> 20），
内部自动换算。
"""

import asyncio
import json
import logging
import threading
import time
from pathlib import Path

try:
    import tdjson as _tdjson
except Exception:  # pragma: no cover
    _tdjson = None

_td_log_configured = False

# 下载/上传卡死口径（同口径）：零进展上限、速率窗口、速率下限、轮询间隔。
STALL_ZERO_SECONDS = 120
STALL_WINDOW_SECONDS = 60
STALL_MIN_RATE = 50 * 1024
STALL_POLL_SECONDS = 10


def _as_int(value, default=0):
    """TDLib int64 字段可能是字符串（真实形状），统一转 int。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class StallTracker:
    """进度卡死判定：零进展超时，或窗口平均速率低于下限（trickle）。

    样本只记进展增长点；进度回退（重下/重传）时重置样本，
    避免旧样本让新进度永远不更新（2026-12-30 卡死审计）。
    """

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.size = 0
        self.at = time.monotonic()
        self.samples = [(self.at, 0)]

    def update(self, size):
        size = _as_int(size)
        now = time.monotonic()
        if size < self.size:
            self.size = size
            self.at = now
            self.samples = [(now, size)]
            return
        if size > self.size:
            self.size = size
            self.at = now
            self.samples.append((now, size))
            while (len(self.samples) > 2
                   and self.samples[1][0] <= now - STALL_WINDOW_SECONDS):
                self.samples.pop(0)

    def reset(self):
        self.at = time.monotonic()
        self.samples = [(self.at, self.size)]

    def stalled(self, now=None):
        if not self.enabled:
            return False
        now = time.monotonic() if now is None else now
        if now - self.at >= STALL_ZERO_SECONDS:
            return True
        old = None
        for t, size in self.samples:
            if t <= now - STALL_WINDOW_SECONDS:
                old = (t, size)
            else:
                break
        if old is None:
            return False
        gained = self.samples[-1][1] - old[1]
        return 0 < gained < STALL_MIN_RATE * (now - old[0])

# tdjson 的 td_receive 是全局队列（签名 td_receive(timeout)，不带 client_id），
# 且不允许两个线程同时调用。所以全进程只起一个接收线程，
# 按响应里的 @client_id 把消息分发给对应的 TdClient。
_RECEIVER = {"thread": None, "clients": {}, "lock": threading.Lock()}


def _receiver_loop():
    while True:
        try:
            raw = _tdjson.td_receive(1.0)
        except Exception:
            logging.exception("td_receive failed")
            break
        if not raw:
            continue
        try:
            obj = json.loads(raw.decode())
        except Exception:
            continue
        client = _RECEIVER["clients"].get(obj.get("@client_id"))
        if client is not None:
            client._handle_incoming(obj)


def _register_client(client):
    with _RECEIVER["lock"]:
        _RECEIVER["clients"][client._client_id] = client
        if _RECEIVER["thread"] is None:
            th = threading.Thread(
                target=_receiver_loop, name="td-receiver", daemon=True)
            th.start()
            _RECEIVER["thread"] = th


def _unregister_client(client_id):
    with _RECEIVER["lock"]:
        _RECEIVER["clients"].pop(client_id, None)


def to_td_message_id(message_id):
    return int(message_id) << 20


def from_td_message_id(td_message_id):
    return int(td_message_id) >> 20


def formatted_text(text):
    return {"@type": "formattedText", "text": text or "", "entities": []}


def input_file_local(path):
    return {"@type": "inputFileLocal", "path": str(path)}


class TdError(Exception):
    def __init__(self, error):
        self.code = error.get("code") if isinstance(error, dict) else None
        self.message = (
            error.get("message") if isinstance(error, dict) else str(error)
        )
        super().__init__(f"TDLib 错误 {self.code}: {self.message}")

    @property
    def is_flood(self):
        return self.code == 429 or "Too Many Requests" in (self.message or "")

    def flood_seconds(self):
        """从 429 错误信息里解析需要等待的秒数，解析不到返回 None。"""
        import re

        m = re.search(r"retry after (\d+)", self.message or "", re.I)
        return int(m.group(1)) if m else None



def _raise_if_send_failed(msg):
    state = msg.get("sending_state") or {}
    if state.get("@type") == "messageSendingStateFailed":
        err = state.get("error") or {}
        raise TdError({
            "code": err.get("code") or 400,
            "message": err.get("message") or "message send failed",
        })

class TdClient:
    """一个 Telegram 账号的 TDLib 客户端。

    bot_token 给出时按机器人登录；否则按个人号登录（需要数据库里已有
    登录状态，或用 login_interactive 在装机时登录一次）。
    """

    def __init__(self, name, db_dir, api_id, api_hash, bot_token=None):
        self.name = name
        self.db_dir = Path(db_dir)
        self.files_dir = self.db_dir / "files"
        self.api_id = int(api_id)
        self.api_hash = api_hash
        self.bot_token = bot_token

        self.available = False
        self.needs_login = False
        self.me = None

        self._client_id = None
        self._closed_event = None
        self._loop = None
        self._ready = None
        self._pending = {}          # @extra -> Future
        self._extra_seq = 0
        self._file_cbs = {}         # file_id -> cb(file_dict)
        self._send_waiters = {}     # (chat_id, td_msg_id) -> Future
        self._send_results = {}     # (chat_id, td_msg_id) -> message/TdError
        self._update_handlers = []  # fn(update_dict)
        self._auth_phone = None     # 交互式登录用（装机脚本设置）
        self._auth_code_cb = None
        self._auth_password_cb = None
        self._auth_name_cb = None   # 新号注册时回调返回名字（装机脚本设置）
        self._auth_submit_running = set()
        self._closed = False

    # ------------------------------------------------------------ 基础收发

    def _send(self, obj):
        _tdjson.td_send(self._client_id, json.dumps(obj).encode())

    def _auth_state(self, state):
        t = state.get("@type")
        if t == "authorizationStateWaitTdlibParameters":
            self._send({
                "@type": "setTdlibParameters",
                "database_directory": str(self.db_dir),
                "files_directory": str(self.files_dir),
                "database_encryption_key": "",
                "use_file_database": True,
                "use_chat_info_database": True,
                "use_message_database": True,
                "use_secret_chats": False,
                "api_id": self.api_id,
                "api_hash": self.api_hash,
                "system_language_code": "zh-Hans",
                "device_model": "tg-media-bot",
                "system_version": "",
                "application_version": "2.0",
                "enable_storage_optimizer": True,
            })
        elif t == "authorizationStateWaitEncryptionKey":
            self._send({"@type": "checkDatabaseEncryptionKey",
                        "encryption_key": ""})
        elif t == "authorizationStateWaitPhoneNumber":
            if self.bot_token:
                self._send({"@type": "checkAuthenticationBotToken",
                            "token": self.bot_token})
            elif self._auth_phone:
                self._send({"@type": "setAuthenticationPhoneNumber",
                            "phone_number": self._auth_phone})
            else:
                self._finish_start(False, needs_login=True)
        elif t == "authorizationStateWaitCode":
            if self._auth_code_cb is not None:
                self._schedule_auth_submit("code")
            else:
                self._finish_start(False, needs_login=True)
        elif t == "authorizationStateWaitPassword":
            if self._auth_password_cb is not None:
                self._schedule_auth_submit("password")
            else:
                self._finish_start(False, needs_login=True)
        elif t == "authorizationStateWaitRegistration":
            if self._auth_name_cb is not None:
                first, last = self._auth_name_cb()
                self._send({"@type": "registerUser",
                            "first_name": first,
                            "last_name": last,
                            "disable_notification": False})
            else:
                self._finish_start(False, needs_login=True)
        elif t == "authorizationStateReady":
            self._send({"@type": "getMe", "@extra": "td-self-me"})
            self._finish_start(True)
        elif t in ("authorizationStateClosed", "authorizationStateLoggingOut"):
            self.available = False

    def _schedule_auth_submit(self, kind):
        """把验证码/密码的提交排到事件循环里异步做（见 _auth_submit）。"""
        if kind in self._auth_submit_running or self._loop is None:
            return
        self._auth_submit_running.add(kind)
        asyncio.run_coroutine_threadsafe(self._auth_submit(kind), self._loop)

    async def _auth_submit(self, kind):
        """交互式登录的验证码/密码提交。

        不能用 _send 直发：验证码错误时 TDLib 不会重发授权状态更新，
        直发又拿不到错误响应，就会无提示干等到启动超时（2026-12-09
        真机实测）。这里用 call() 等响应，被拒就打印错误并重新询问。
        """
        try:
            while not self._closed:
                try:
                    if kind == "code":
                        secret = self._auth_code_cb()
                        req = {"@type": "checkAuthenticationCode",
                               "code": secret}
                    else:
                        secret = self._auth_password_cb()
                        req = {"@type": "checkAuthenticationPassword",
                               "password": secret}
                except (EOFError, KeyboardInterrupt):
                    self._finish_start(False, needs_login=True)
                    return
                try:
                    await self.call(req)
                    return
                except TdError as e:
                    print(f"❌ 提交被拒：{e}，请重新输入。", flush=True)
        finally:
            self._auth_submit_running.discard(kind)

    def _finish_start(self, ok, needs_login=False):
        self.available = ok
        self.needs_login = needs_login
        if needs_login:
            logging.warning(
                "TDLib(%s) 未登录：需要先完成一次个人号登录", self.name)
        elif ok:
            logging.info("TDLib(%s) 已就绪", self.name)
        if self._ready is not None and not self._ready.is_set():
            loop = self._loop
            if loop is not None:
                loop.call_soon_threadsafe(self._ready.set)

    def _dispatch(self, update):
        t = update.get("@type")
        if t == "updateFile":
            f = update.get("file") or {}
            cb = self._file_cbs.get(_as_int(f.get("id"), -1))
            if cb is not None:
                try:
                    cb(f)
                except Exception:
                    logging.exception(
                        "TDLib(%s) updateFile callback failed", self.name)
            return
        if t in ("updateMessageSendSucceeded", "updateMessageSendFailed"):
            msg = update.get("message") or {}
            chat_id = _as_int(msg.get("chat_id"))
            old_id = _as_int(update.get("old_message_id"), -1)
            if t == "updateMessageSendSucceeded":
                outcome = msg
            else:
                outcome = TdError(update.get("error") or {})
            fut = None
            for key in ((chat_id, _as_int(msg.get("id"))), (chat_id, old_id)):
                if key in self._send_waiters:
                    fut = self._send_waiters.pop(key)
                    break
            if fut is not None:
                if isinstance(outcome, TdError):
                    self._resolve(fut, None, outcome)
                else:
                    self._resolve(fut, outcome)
            else:
                # 发送方还没来得及登记等待者：先把结果存下，登记时直接取
                for key in ((chat_id, _as_int(msg.get("id"))), (chat_id, old_id)):
                    if key[1] not in (None, -1):
                        self._send_results[key] = outcome
            return
        for fn in self._update_handlers:
            try:
                fn(update)
            except Exception:
                logging.exception("TDLib(%s) update handler failed", self.name)

    def _resolve(self, fut, result, error=None):
        if fut is None or fut.done():
            return
        loop = self._loop
        if loop is None:
            return

        def _do():
            if fut.done():
                return
            if error is not None:
                fut.set_exception(error)
            else:
                fut.set_result(result)

        loop.call_soon_threadsafe(_do)

    def _handle_incoming(self, obj):
        """全局接收线程按 @client_id 分发到这里的消息处理。"""
        t = obj.get("@type")
        if t == "updateAuthorizationState":
            state = obj.get("authorization_state") or obj.get("state") or {}
            self._auth_state(state)
            if state.get("@type") == "authorizationStateClosed":
                _unregister_client(self._client_id)
                if self._closed_event is not None:
                    self._closed_event.set()
            return
        extra = obj.get("@extra")
        if extra == "td-self-me" and t == "user":
            self.me = obj
            return
        if extra is not None and extra in self._pending:
            fut = self._pending.pop(extra)
            if t == "error":
                self._resolve(fut, None, TdError(obj))
            else:
                self._resolve(fut, obj)
            return
        if t and t.startswith("update"):
            self._dispatch(obj)
            return
        # 其余响应（如 close 的 ok）忽略

    # ------------------------------------------------------------ 生命周期

    async def start(self, timeout=60):
        """启动并完成授权。个人号未登录时返回 False（needs_login=True）。"""
        global _td_log_configured
        if _tdjson is None:
            raise RuntimeError("未安装 tdjson")
        if self._client_id is not None:
            return self.available
        if not _td_log_configured:
            _td_log_configured = True
            try:
                _tdjson.td_execute(json.dumps({
                    "@type": "setLogVerbosityLevel", "new_verbosity_level": 1,
                }).encode())
            except Exception:
                pass
        self._loop = asyncio.get_running_loop()
        self._ready = asyncio.Event()
        self._closed_event = threading.Event()
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._client_id = _tdjson.td_create_client_id()
        _register_client(self)
        self._send({"@type": "getAuthorizationState"})
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logging.error("TDLib(%s) 启动超时", self.name)
            return False
        return self.available

    def close(self):
        if self._client_id is None or _tdjson is None:
            return
        self._closed = True
        try:
            self._send({"@type": "close"})
        except Exception:
            pass
        if self._closed_event is not None:
            # 等 TDLib 回 authorizationStateClosed（全局线程会注销本客户端）
            self._closed_event.wait(timeout=10)
        _unregister_client(self._client_id)

    def on_update(self, fn):
        self._update_handlers.append(fn)

    # ------------------------------------------------------------ 通用调用

    async def call(self, obj, timeout=60):
        if not self.available and self._client_id is None:
            raise TdError({"code": 0, "message": "client not started"})
        self._extra_seq += 1
        extra = f"td-{self.name}-{self._extra_seq}"
        fut = self._loop.create_future()
        self._pending[extra] = fut
        payload = dict(obj)
        payload["@extra"] = extra
        self._send(payload)
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(extra, None)
            raise TdError({"code": 0, "message": f"call timeout: {obj.get('@type')}"})

    # ------------------------------------------------------------ 会话/消息

    async def ensure_chat(self, chat_id, username=None):
        """让 TDLib 先认识这个会话（没见过的会话直接取消息会报
        Chat not found）：先直接查，不行按用户名搜公开会话，
        再不行拉一次会话列表载入。"""
        try:
            return await self.call(
                {"@type": "getChat", "chat_id": chat_id}, timeout=30)
        except Exception:
            pass
        if username:
            try:
                return await self.call(
                    {"@type": "searchPublicChat", "username": username},
                    timeout=30)
            except Exception:
                pass
        try:
            await self.call(
                {"@type": "getChats",
                 "chat_list": {"@type": "chatListMain"}, "limit": 500},
                timeout=30)
        except Exception:
            pass
        return await self.call(
            {"@type": "getChat", "chat_id": chat_id}, timeout=30)

    async def get_chat(self, chat_id):
        return await self.call({"@type": "getChat", "chat_id": chat_id})

    async def get_message(self, chat_id, message_id):
        """message_id 用通用编号，内部换算。返回 TDLib message 对象。"""
        return await self.call({
            "@type": "getMessage",
            "chat_id": chat_id,
            "message_id": to_td_message_id(message_id),
        })

    async def get_messages(self, chat_id, message_ids):
        res = await self.call({
            "@type": "getMessages",
            "chat_id": chat_id,
            "message_ids": [to_td_message_id(m) for m in message_ids],
        })
        return res.get("messages") or []

    async def get_chat_history(self, chat_id, from_message_id=0, limit=100,
                               offset=0):
        """from_message_id 用通用编号（0 表示从最新开始）。"""
        res = await self.call({
            "@type": "getChatHistory",
            "chat_id": chat_id,
            "from_message_id": to_td_message_id(from_message_id)
            if from_message_id else 0,
            "offset": offset,
            "limit": limit,
            "only_local": False,
        })
        return res.get("messages") or []

    async def get_message_thread(self, chat_id, message_id):
        """取频道帖的评论线程信息（含讨论组 chat_id 与 thread 根消息）。"""
        return await self.call({
            "@type": "getMessageThread",
            "chat_id": chat_id,
            "message_id": to_td_message_id(message_id),
        })

    async def get_thread_history(self, thread_chat_id, thread_message_id,
                                 limit=100, from_message_id=0):
        """thread_message_id 用通用编号（getMessageThread 返回的
        message_thread_id 换算后传入）。"""
        res = await self.call({
            "@type": "getMessageThreadHistory",
            "chat_id": thread_chat_id,
            "message_id": to_td_message_id(thread_message_id),
            "from_message_id": to_td_message_id(from_message_id)
            if from_message_id else 0,
            "offset": 0,
            "limit": limit,
        })
        return res.get("messages") or []

    # ------------------------------------------------------------ 下载

    async def download(self, chat_id, message_id, progress_cb=None):
        """下载一条消息的媒体，返回本地文件 Path。

        progress_cb(downloaded, total)。失败抛 TdError。
        """
        msg = await self.get_message(chat_id, message_id)
        file_obj = extract_file(msg)
        if file_obj is None:
            raise TdError({"code": 0, "message": "message has no file"})
        file_id = _as_int(file_obj["id"])
        total = _as_int(file_obj.get("size"))
        done = asyncio.get_running_loop().create_future()
        state = {"path": None}
        tracker = StallTracker()

        def _cb(f):
            local = f.get("local") or {}
            downloaded = _as_int(local.get("downloaded_size"))
            tracker.update(downloaded)
            if progress_cb is not None:
                try:
                    progress_cb(downloaded, _as_int(f.get("size")) or total)
                except Exception:
                    pass
            if local.get("is_downloading_completed"):
                state["path"] = local.get("path")
                loop = self._loop

                def _complete():
                    if not done.done():
                        done.set_result(state["path"])

                if loop is not None:
                    loop.call_soon_threadsafe(_complete)

        async def _start():
            res = await self.call({
                "@type": "downloadFile",
                "file_id": file_id,
                "priority": 32,
                "offset": 0,
                "limit": 0,
                "synchronous": False,
            })
            local = res.get("local") or {}
            if local.get("is_downloading_completed"):
                return local["path"]
            return None

        self._file_cbs[file_id] = _cb
        try:
            path = await _start()
            if path:
                return Path(path)
            # 卡住检测：进度 2 分钟不涨、或 60 秒平均低于 50 KB/s
            # （trickle 慢涨也算卡死）就取消并重新下载该文件，
            # 最多重启 3 次；总时长上限仍为 1 小时。
            deadline = time.monotonic() + 3600
            restarts = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError(
                        f"download timed out: file_id={file_id}")
                try:
                    await asyncio.wait_for(
                        asyncio.shield(done),
                        timeout=min(STALL_POLL_SECONDS, remaining))
                    return Path(state["path"])
                except asyncio.TimeoutError:
                    if done.done():
                        return Path(state["path"])
                    if not tracker.stalled():
                        continue
                    if restarts >= 3:
                        raise asyncio.TimeoutError(
                            f"download stalled: file_id={file_id} "
                            f"at {tracker.size} bytes")
                    restarts += 1
                    logging.warning(
                        "Download stalled at %s bytes, restarting "
                        "(%s/3): file_id=%s",
                        tracker.size, restarts, file_id)
                    try:
                        await self.call({
                            "@type": "cancelDownloadFile",
                            "file_id": file_id,
                            "only_if_pending": False,
                        })
                    except Exception:
                        pass
                    tracker.reset()
                    path = await _start()
                    if path:
                        return Path(path)
        finally:
            self._file_cbs.pop(file_id, None)

    # ------------------------------------------------------------ 发送

    def _register_send_waiter(self, msg):
        fut = asyncio.get_running_loop().create_future()
        self._send_waiters[(_as_int(msg.get("chat_id")),
                            _as_int(msg.get("id")))] = fut
        return fut

    async def _send_and_wait(self, obj, timeout=7200):
        """发送并等 updateMessageSendSucceeded；返回最终 message 对象。"""
        res = await self.call(obj)
        return await self._await_send_result(res, timeout=timeout)

    async def _await_send_result(self, res, timeout=7200,
                                 stall_tracker=None, cancel_on_stall=True):
        """等一条已发出（pending）消息的发送结果，返回最终 message。

        stall_tracker 给出时按下载同口径检测上传卡死：零进展/低速
        超限就取消该待发消息并抛 TdError("upload stalled ...")，
        不再干等 7200 秒占满单 worker（2026-12-30 卡死）。
        """
        _raise_if_send_failed(res)
        state = (res.get("sending_state") or {}).get("@type")
        if state != "messageSendingStatePending":
            return res
        key = (_as_int(res.get("chat_id")), _as_int(res.get("id")))
        # 成功/失败更新可能比这里先到（已存进 _send_results），先查再登记，
        # 登记后再查一次，整段同步执行不留竞态窗口
        cached = self._send_results.pop(key, None)
        if cached is None:
            fut = self._register_send_waiter(res)
            cached = self._send_results.pop(key, None)
            if cached is not None:
                self._send_waiters.pop(key, None)
        if cached is not None:
            if isinstance(cached, TdError):
                raise cached
            return cached
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._send_waiters.pop(key, None)
                raise TdError({"code": 0, "message": "send timeout"})
            try:
                return await asyncio.wait_for(
                    asyncio.shield(fut),
                    timeout=min(STALL_POLL_SECONDS, remaining))
            except asyncio.TimeoutError:
                if fut.done():
                    return fut.result()
                if stall_tracker is not None and stall_tracker.stalled():
                    self._send_waiters.pop(key, None)
                    logging.warning(
                        "Upload stalled at %s bytes, cancelling message %s",
                        stall_tracker.size, key)
                    if cancel_on_stall:
                        try:
                            await self.delete_messages(key[0], [key[1] >> 20])
                            logging.warning(
                                "Upload stall cancelled message id=%s chat=%s",
                                key[1] >> 20, key[0])
                        except Exception:
                            logging.exception(
                                "Upload stall cancel FAILED id=%s chat=%s; "
                                "original may still arrive", key[1] >> 20, key[0])
                    raise TdError({
                        "code": 0,
                        "message": f"upload stalled at {stall_tracker.size} bytes",
                    })

    async def send_text(self, chat_id, text, reply_to_message_id=None,
                        disable_preview=True):
        content = {
            "@type": "inputMessageText",
            "text": formatted_text(text),
            "link_preview_options": {
                "@type": "linkPreviewOptions", "is_disabled": disable_preview},
            "disable_web_page_preview": disable_preview,
            "clear_draft": False,
        }
        obj = {
            "@type": "sendMessage",
            "chat_id": chat_id,
            "input_message_content": content,
        }
        if reply_to_message_id:
            obj["reply_to"] = {
                "@type": "inputMessageReplyToMessage",
                "chat_id": chat_id,
                "message_id": to_td_message_id(reply_to_message_id),
            }
        # 必须等发送成功再返回：sendMessage 直接返回的是临时 ID 的待发
        # 消息，成功后 TDLib 会换成正式 ID；存临时 ID 会让后续编辑/删除
        # 全部报 Message not found（2026-12-09 真机日志证实）。
        return await self._send_and_wait(obj, timeout=120)

    async def edit_text(self, chat_id, message_id, text,
                        disable_preview=True):
        return await self.call({
            "@type": "editMessageText",
            "chat_id": chat_id,
            "message_id": to_td_message_id(message_id),
            "input_message_content": {
                "@type": "inputMessageText",
                "text": formatted_text(text),
                "link_preview_options": {
                    "@type": "linkPreviewOptions",
                    "is_disabled": disable_preview},
                "disable_web_page_preview": disable_preview,
                "clear_draft": False,
            },
        })

    async def delete_messages(self, chat_id, message_ids, revoke=True):
        return await self.call({
            "@type": "deleteMessages",
            "chat_id": chat_id,
            "message_ids": [to_td_message_id(m) for m in message_ids],
            "revoke": revoke,
        })

    def track_uploads(self, messages, progress_cb):
        """订阅一组待发消息所含文件的上传进度。

        TDLib 通过 updateFile 回传 remote.uploaded_size；
        progress_cb(已传字节, 总字节, 当前文件序号)。返回停止函数。
        """
        entries = []
        for m in messages:
            fobj = extract_file(m)
            if fobj and fobj.get("id") is not None:
                remote = fobj.get("remote") or {}
                entries.append({"id": _as_int(fobj["id"]),
                                "size": _as_int(fobj.get("size")),
                                "uploaded": _as_int(
                                    remote.get("uploaded_size"))})
        tracker = StallTracker(enabled=bool(entries))
        tracker.update(sum(e["uploaded"] for e in entries))
        if not entries:
            stop = lambda: None
            stop.tracker = tracker
            return stop
        total = sum(e["size"] for e in entries)

        def _make_cb(entry):
            def _cb(f):
                remote = f.get("remote") or {}
                up = remote.get("uploaded_size")
                if remote.get("is_uploading_completed"):
                    up = entry["size"] or up or 0
                if up is not None:
                    entry["uploaded"] = _as_int(up)
                uploaded = sum(e["uploaded"] for e in entries)
                tracker.update(uploaded)
                active = next(
                    (i for i, e in enumerate(entries)
                     if e["uploaded"] < (e["size"] or 0)),
                    len(entries) - 1)
                try:
                    progress_cb(uploaded, total, active)
                except Exception:
                    pass
            return _cb

        for e in entries:
            self._file_cbs[e["id"]] = _make_cb(e)

        def _stop():
            for e in entries:
                self._file_cbs.pop(e["id"], None)

        _stop.tracker = tracker
        return _stop

    async def send_content(self, chat_id, content, reply_to_message_id=None,
                           progress_cb=None):
        obj = {
            "@type": "sendMessage",
            "chat_id": chat_id,
            "input_message_content": content,
        }
        if reply_to_message_id:
            obj["reply_to"] = {
                "@type": "inputMessageReplyToMessage",
                "chat_id": chat_id,
                "message_id": to_td_message_id(reply_to_message_id),
            }
        res = await self.call(obj)
        _raise_if_send_failed(res)
        state = (res.get("sending_state") or {}).get("@type")
        if state != "messageSendingStatePending":
            return res
        stop = self.track_uploads([res], progress_cb or (lambda *a: None))
        try:
            return await self._await_send_result(
                res, stall_tracker=stop.tracker)
        finally:
            stop()

    async def send_album(self, chat_id, contents, reply_to_message_id=None):
        obj = {
            "@type": "sendMessageAlbum",
            "chat_id": chat_id,
            "input_message_contents": contents,
        }
        if reply_to_message_id:
            obj["reply_to"] = {
                "@type": "inputMessageReplyToMessage",
                "chat_id": chat_id,
                "message_id": to_td_message_id(reply_to_message_id),
            }
        return await self.call(obj)

    async def wait_message_sent(self, msg, timeout=7200,
                                stall_tracker=None, cancel_on_stall=True):
        """等一条已发出（pending）消息的发送结果，返回最终 message。

        与 _send_and_wait 共用同一套等待者/结果缓存机制，供
        sendMessageAlbum 等批量发送在拿到消息列表后逐个确认结果。
        """
        return await self._await_send_result(
            msg, timeout=timeout, stall_tracker=stall_tracker,
            cancel_on_stall=cancel_on_stall)

    async def wait_messages_sent(self, messages, progress_cb=None):
        """等一组待发消息（相册）结果，共享一个上传卡死检测器。

        返回与 messages 等长的结果列表，失败项为异常对象（不抛），
        与原 gather(return_exceptions=True) 口径一致；卡死时整组
        待发消息一并删除取消，避免残缺组继续上传占队列。
        """
        stop = self.track_uploads(messages, progress_cb or (lambda *a: None))
        try:
            results = await asyncio.gather(
                *(self.wait_message_sent(
                    m, stall_tracker=stop.tracker, cancel_on_stall=False)
                  for m in messages),
                return_exceptions=True)
        finally:
            stop()
        stalled = [
            m for m, r in zip(messages, results)
            if isinstance(r, TdError)
            and "upload stalled" in (r.message or "")]
        if stalled:
            # 只取消卡死的那几条待发消息；已成功的绝不删（防误删），
            # 残缺组处理仍归调用方原有校验逻辑。
            by_chat = {}
            for m in stalled:
                chat_id = _as_int(m.get("chat_id"))
                msg_id = _as_int(m.get("id")) >> 20
                if chat_id and msg_id > 0:
                    by_chat.setdefault(chat_id, []).append(msg_id)
            for chat_id, ids in by_chat.items():
                try:
                    await self.delete_messages(chat_id, ids)
                    logging.warning(
                        "Upload stall cancelled pending ids=%s chat=%s",
                        ids, chat_id)
                except Exception:
                    logging.exception(
                        "Upload stall cancel FAILED ids=%s chat=%s",
                        ids, chat_id)
        return list(results)

    async def forward_messages(self, to_chat_id, from_chat_id, message_ids,
                               send_copy=False, remove_caption=False,
                               message_thread_id=None):
        """原生转发（message_ids 用通用编号）。返回发出的 message 列表。

        message_thread_id 用通用编号：转发进某个消息线程（频道评论区）
        时传入目标帖线程根 ID（getMessageThread 的 message_thread_id）。
        """
        obj = {
            "@type": "forwardMessages",
            "chat_id": to_chat_id,
            "from_chat_id": from_chat_id,
            "message_ids": [to_td_message_id(m) for m in message_ids],
            "options": {
                "@type": "messageSendOptions",
                "disable_notification": False,
                "from_background": False,
                "protect_content": False,
            },
            "send_copy": send_copy,
            "remove_caption": remove_caption,
        }
        if message_thread_id:
            obj["message_thread_id"] = to_td_message_id(message_thread_id)
        res = await self.call(obj)
        return res.get("messages") or []


# ------------------------------------------------------------ 内容构造/提取

def make_file_content(kind, path, caption="", **meta):
    """按 kind 构造 inputMessage* 内容。meta 可含 duration/width/height/
    title/performer/thumbnail_path 等（由上层提取后传入）。

    注意：现行 TDLib 的 inputMessage* 文件字段是包装对象
    （inputVideo/inputDocument/...），文件、缩略图、时长等都在包装内；
    直接塞裸 InputFile 会被 TDLib 拒为 "InputFile is not specified"
    （2026-12-09 对照官方 td_api.tl 与真机日志定性）。
    """
    cap = formatted_text(caption)
    f = input_file_local(path)
    thumb = None
    if meta.get("thumbnail_path"):
        thumb = {"@type": "inputThumbnail",
                 "thumbnail": input_file_local(meta["thumbnail_path"]),
                 "width": 320, "height": 320}
    if kind == "photo":
        photo = {"@type": "inputPhoto", "photo": f,
                 "width": meta.get("width", 0),
                 "height": meta.get("height", 0)}
        if thumb:
            photo["thumbnail"] = thumb
        return {"@type": "inputMessagePhoto", "photo": photo, "caption": cap}
    if kind == "video":
        video = {"@type": "inputVideo", "video": f,
                 "duration": meta.get("duration", 0),
                 "width": meta.get("width", 0),
                 "height": meta.get("height", 0),
                 "supports_streaming": True}
        if thumb:
            video["thumbnail"] = thumb
        return {"@type": "inputMessageVideo", "video": video, "caption": cap}
    if kind == "audio":
        audio = {"@type": "inputAudio", "audio": f,
                 "duration": meta.get("duration", 0),
                 "title": meta.get("title", ""),
                 "performer": meta.get("performer", "")}
        if thumb:
            audio["album_cover_thumbnail"] = thumb
        return {"@type": "inputMessageAudio", "audio": audio, "caption": cap}
    if kind == "animation":
        anim = {"@type": "inputAnimation", "animation": f,
                "duration": meta.get("duration", 0),
                "width": meta.get("width", 0),
                "height": meta.get("height", 0)}
        if thumb:
            anim["thumbnail"] = thumb
        return {"@type": "inputMessageAnimation", "animation": anim,
                "caption": cap}
    if kind == "voice":
        return {"@type": "inputMessageVoiceNote",
                "voice_note": {"@type": "inputVoiceNote", "voice_note": f,
                               "duration": meta.get("duration", 0)},
                "caption": cap}
    if kind == "video_note":
        vn = {"@type": "inputVideoNote", "video_note": f,
              "duration": meta.get("duration", 0),
              "length": meta.get("length", 0)}
        if thumb:
            vn["thumbnail"] = thumb
        return {"@type": "inputMessageVideoNote", "video_note": vn}
    if kind == "sticker":
        sticker = {"@type": "inputSticker", "sticker": f,
                   "width": meta.get("width", 0),
                   "height": meta.get("height", 0)}
        if thumb:
            sticker["thumbnail"] = thumb
        return {"@type": "inputMessageSticker", "sticker": sticker,
                "emoji": meta.get("emoji", "")}
    doc = {"@type": "inputDocument", "document": f,
           "disable_content_type_detection": False}
    if thumb:
        doc["thumbnail"] = thumb
    return {"@type": "inputMessageDocument", "document": doc, "caption": cap}


def extract_file(message):
    """从 TDLib message 的 content 里取出可下载的 file 对象（或 None）。

    TDLib 的媒体对象是双层同名结构：文件对象挂在与媒体同名的子字段下，
    如 messageVideo 是 content["video"]["video"]、messageDocument 是
    content["document"]["document"]（2026-12-09 真机日志 + 测速脚本证实）。
    """
    content = message.get("content") or {}
    t = content.get("@type")
    inner = {
        "messageDocument": ("document", "document"),
        "messageVideo": ("video", "video"),
        "messageAudio": ("audio", "audio"),
        "messageAnimation": ("animation", "animation"),
        "messageVoiceNote": ("voice_note", "voice"),
        "messageVideoNote": ("video_note", "video"),
        "messageSticker": ("sticker", "sticker"),
    }
    if t in inner:
        outer, key = inner[t]
        holder = content.get(outer) or {}
        return holder.get(key)
    if t == "messagePhoto":
        sizes = (content.get("photo") or {}).get("sizes") or []
        if sizes:
            return (sizes[-1].get("photo") or {})
    return None


def content_kind(message):
    """message content -> 内部 kind 名（与 make_file_content 对齐）。"""
    t = (message.get("content") or {}).get("@type")
    return {
        "messageDocument": "document",
        "messageVideo": "video",
        "messageAudio": "audio",
        "messageAnimation": "animation",
        "messageVoiceNote": "voice",
        "messageVideoNote": "video_note",
        "messageSticker": "sticker",
        "messagePhoto": "photo",
        "messageText": "text",
    }.get(t, "unknown")


def content_caption(message):
    content = message.get("content") or {}
    cap = content.get("caption") or {}
    if cap.get("text"):
        return cap["text"]
    if content.get("@type") == "messageText":
        return (content.get("text") or {}).get("text", "")
    return ""
