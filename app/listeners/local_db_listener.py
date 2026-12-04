"""Adapter A: Strictly read-only listener reusing the local WeChat 4.x WeChatReadonlyStore.

Never modifies the original plugin and never logs or exposes any database keys.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

from app.config import default_readonly_plugin_dir
from app.listeners.base import MessageListener
from app.models import IncomingMessage
from app.storage import StateStore


class LocalWeChatDBListener(MessageListener):
    name = "local_db"

    def __init__(
        self,
        plugin_server_dir: str,
        state_store: StateStore,
        *,
        ignore_history_on_start: bool = True,
    ) -> None:
        resolved = (plugin_server_dir or "").strip() or default_readonly_plugin_dir()
        self.plugin_server_dir = Path(resolved)
        self.state_store = state_store
        self.ignore_history_on_start = ignore_history_on_start
        self._wx_store: Any = None
        self._init_error: str = ""
        self._session_ts: dict[str, int] = {}
        self._chat_cursors: dict[str, tuple[int, int]] = {}  # chat_id -> (last_ts, last_local_id)
        self._initialized = False

    def _ensure_store(self) -> Any:
        if self._wx_store is not None:
            return self._wx_store
        if not self.plugin_server_dir.is_dir():
            self._init_error = f"本地只读插件目录不存在: {self.plugin_server_dir}"
            return None
        dir_str = str(self.plugin_server_dir)
        if dir_str not in sys.path:
            sys.path.insert(0, dir_str)
        try:
            from wechat_store import WeChatReadonlyStore  # type: ignore

            self._wx_store = WeChatReadonlyStore()
            self._init_error = ""
            return self._wx_store
        except Exception as exc:
            self._init_error = f"无法加载本地微信 4.x 只读引擎: {exc}"
            return None

    def initialize(self) -> None:
        store = self._ensure_store()
        if store is None:
            return
        try:
            res = store.list_sessions(limit=80)
            sessions = res.get("sessions") or []
            saved_cursors = self.state_store.get_kv("local_db_cursors", {}) or {}
            now_ts = int(time.time())

            for s in sessions:
                cid = s["chat_id"]
                lts = int(s.get("last_timestamp") or 0)
                self._session_ts[cid] = lts
                if self.ignore_history_on_start:
                    # Record latest message watermark so we never replay old messages
                    self._chat_cursors[cid] = (max(lts, now_ts - 1), 0)
                elif cid in saved_cursors:
                    prev = saved_cursors[cid]
                    self._chat_cursors[cid] = (int(prev[0]), int(prev[1]))
                else:
                    self._chat_cursors[cid] = (lts, 0)
            self._initialized = True
        except Exception as exc:
            self._init_error = f"初始化微信只读游标失败: {exc}"

    def poll(self) -> list[IncomingMessage]:
        store = self._ensure_store()
        if store is None:
            return []
        if not self._initialized:
            self.initialize()
            return []

        new_events: list[IncomingMessage] = []
        try:
            res = store.list_sessions(limit=50)
            sessions = res.get("sessions") or []
        except Exception as exc:
            self._init_error = f"读取微信会话列表失败: {exc}"
            return []

        self._init_error = ""
        changed_chats: list[dict[str, Any]] = []
        for s in sessions:
            cid = s["chat_id"]
            lts = int(s.get("last_timestamp") or 0)
            prev_ts = self._session_ts.get(cid)
            if prev_ts is None:
                # Newly appeared session after startup
                self._session_ts[cid] = lts
                self._chat_cursors[cid] = (lts - 1, 0)
                changed_chats.append(s)
            elif lts > prev_ts:
                self._session_ts[cid] = lts
                changed_chats.append(s)

        cursors_dirty = False
        for s in changed_chats:
            cid = s["chat_id"]
            cname = s.get("name") or cid
            is_group = bool(s.get("is_group"))
            cur_ts, cur_lid = self._chat_cursors.get(cid, (0, 0))
            try:
                msg_res = store.get_messages(
                    cid, limit=15, include_media=False, transcribe_voice=False
                )
                msgs = msg_res.get("messages") or []
            except Exception:
                continue

            max_ts, max_lid = cur_ts, cur_lid
            for m in msgs:
                ts = int(m.get("timestamp") or 0)
                lid = int(m.get("local_id") or 0)
                if (ts, lid) <= (cur_ts, cur_lid):
                    continue
                if (ts, lid) > (max_ts, max_lid):
                    max_ts, max_lid = ts, lid
                mtype = str(m.get("type") or "text")
                sender = str(m.get("sender") or "")
                text = str(m.get("text") or "").strip()
                if mtype in {"system", "revoke"} or not text:
                    continue
                new_events.append(
                    IncomingMessage(
                        chat_id=cid,
                        chat_title=cname,
                        sender=sender,
                        text=text,
                        timestamp=float(ts),
                        local_id=lid,
                        is_group=is_group,
                        is_self=(sender == "我"),
                        msg_type=mtype,
                        source="local_db",
                    )
                )

            if (max_ts, max_lid) > (cur_ts, cur_lid):
                self._chat_cursors[cid] = (max_ts, max_lid)
                cursors_dirty = True

        if cursors_dirty:
            serializable = {k: [v[0], v[1]] for k, v in self._chat_cursors.items()}
            self.state_store.set_kv("local_db_cursors", serializable)

        new_events.sort(key=lambda e: (e.timestamp, e.local_id))
        return new_events

    def list_sessions(self, limit: int = 30, query: str = "") -> list[dict[str, Any]]:
        store = self._ensure_store()
        if store is None:
            return []
        try:
            res = store.list_sessions(limit=limit, query=query)
            return res.get("sessions") or []
        except Exception:
            return []

    def health(self) -> dict[str, Any]:
        store = self._ensure_store()
        if store is None:
            return {
                "ok": False,
                "mode": self.name,
                "detail": self._init_error or "本地只读模块未就绪",
                "tracked_sessions": 0,
            }
        return {
            "ok": not bool(self._init_error),
            "mode": self.name,
            "detail": self._init_error or "已安全接入本机微信 4.x 本地只读数据库（零修改原插件，支持精准检测人工接管）",
            "tracked_sessions": len(self._session_ts),
        }
