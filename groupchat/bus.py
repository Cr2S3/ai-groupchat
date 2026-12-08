"""消息总线：所有群聊消息存进 SQLite，并实时推送给网页。

消息种类 kind：
  message  普通聊天气泡
  task     任务卡片（派活）
  tool     工具调用/命令执行（可折叠）
  diff     代码改动（可折叠）
  review   审核结果
  system   系统提示（居中灰字）
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any


class Bus:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL, sender TEXT, kind TEXT, text TEXT, meta TEXT)"""
        )
        self.db.commit()
        self._subs: set[asyncio.Queue] = set()

    # ---------- 写入 ----------
    def post(self, sender: str, text: str, kind: str = "message", **meta: Any) -> dict:
        ts = time.time()
        cur = self.db.execute(
            "INSERT INTO messages(ts, sender, kind, text, meta) VALUES (?,?,?,?,?)",
            (ts, sender, kind, text, json.dumps(meta, ensure_ascii=False)),
        )
        self.db.commit()
        msg = {"op": "msg", "id": cur.lastrowid, "ts": ts, "sender": sender,
               "kind": kind, "text": text, "meta": meta}
        self._broadcast(msg)
        return msg

    def attachment_message(self, request_id: str) -> tuple[str, list] | None:
        row = self.db.execute(
            "SELECT text, meta FROM messages WHERE kind='message' AND json_extract(meta, '$.upload_id')=? LIMIT 1",
            (request_id,),
        ).fetchone()
        return (row[0], json.loads(row[1])["attachments"]) if row else None

    def update(self, msg_id: int, text: str) -> None:
        """流式输出时更新同一条气泡。"""
        self.db.execute("UPDATE messages SET text=? WHERE id=?", (text, msg_id))
        self.db.commit()
        self._broadcast({"op": "update", "id": msg_id, "text": text})

    def emit(self, event: dict) -> None:
        """不入库的实时事件（任务板刷新、状态变化）。"""
        self._broadcast(event)

    # ---------- 读取 / 订阅 ----------
    def history(self, after_id: int = 0, limit: int = 5000) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, ts, sender, kind, text, meta FROM messages WHERE id>? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
        return [{"op": "msg", "id": r[0], "ts": r[1], "sender": r[2], "kind": r[3],
                 "text": r[4], "meta": json.loads(r[5] or "{}")} for r in rows]

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=10000)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def _broadcast(self, event: dict) -> None:
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                self._subs.discard(q)
                while not q.empty():
                    q.get_nowait()
                q.put_nowait({"op": "reconnect"})
