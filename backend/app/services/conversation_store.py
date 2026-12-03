"""
Persistent conversation memory for the chat agent.

Each chat session keeps a `ChatState`: recent turns, the uploaded file and
what was extracted from it, the active workbook (columns + rows), the last
generated Excel file, style preferences, an operations log and any pending
theme/chart choice.

Storage: the database (`sessions` table, id = "chat:<session_id>") is the
source of truth, so state survives restarts and is shared by all workers.
Redis, when it is really connected, is a read-through cache. The in-memory
fallback of session_store is deliberately NOT used here: with several
workers it would serve stale state.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.agents.sheet_ops import Workbook

logger = logging.getLogger(__name__)

CACHE_TTL = 6 * 3600
MAX_TURNS = 40
MAX_OPS = 50
MAX_FILE_TEXT = 30000
MAX_STATE_ROWS = 20000


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ActiveFile(BaseModel):
    model_config = ConfigDict(extra="ignore")
    path: str
    name: str
    file_type: str = ""
    extracted_text: str = ""
    row_count: int = 0
    columns: list[str] = []
    rows: list[dict] = []        # rows extracted from the file (cached)
    extracted: bool = False


class PendingCreate(BaseModel):
    """A create request waiting for the user's theme/chart choice."""
    stage: Literal["theme", "graph"]
    message: str
    decision: dict[str, Any] = {}
    theme_id: Optional[str] = None


class ChatState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str
    user_id: Optional[str] = None
    history: list[ChatTurn] = []
    active_file: Optional[ActiveFile] = None
    workbook: Optional[Workbook] = None
    task: Optional[dict[str, Any]] = None       # intelligence_engine task, reused on edits
    last_excel: Optional[dict[str, str]] = None  # {filename, title}
    preferences: dict[str, Any] = {}             # theme_id, chart_type
    operations: list[str] = []
    pending: Optional[PendingCreate] = None
    updated_at: str = ""

    # ── helpers ─────────────────────────────────────────────────────────────
    def add_turn(self, role: str, content: str) -> None:
        self.history.append(ChatTurn(role=role, content=content[:4000]))
        self.history = self.history[-MAX_TURNS:]

    def log_ops(self, notes: list[str]) -> None:
        self.operations.extend(notes)
        self.operations = self.operations[-MAX_OPS:]

    def recent_history(self, turns: int) -> list[ChatTurn]:
        return self.history[-turns:]


def _key(session_id: str) -> str:
    return f"chat:{session_id}"


class ConversationStore:
    async def _redis(self):
        try:
            from app.services.session_store import session_store
            return await session_store.client()
        except Exception:  # Redis is optional
            return None

    async def load(self, session_id: str) -> Optional[ChatState]:
        r = await self._redis()
        if r is not None:
            try:
                raw = await r.get(f"session:{_key(session_id)}")
                if raw:
                    return ChatState.model_validate_json(raw)
            except Exception as e:
                logger.warning("Conversation cache read failed: %s", e)

        from app.models.database import AsyncSessionLocal, SessionRecord
        async with AsyncSessionLocal() as db:
            rec = (await db.execute(
                select(SessionRecord).where(SessionRecord.id == _key(session_id))
            )).scalar_one_or_none()
        if rec is None or not rec.state_json:
            return None
        try:
            data = rec.state_json if isinstance(rec.state_json, dict) else json.loads(rec.state_json)
            return ChatState.model_validate(data)
        except Exception as e:
            logger.error("Stored conversation state for %s is invalid: %s", session_id, e)
            return None

    async def save(self, state: ChatState) -> None:
        state.updated_at = datetime.now(timezone.utc).isoformat()
        if state.workbook and len(state.workbook.rows) > MAX_STATE_ROWS:
            state.workbook.rows = state.workbook.rows[:MAX_STATE_ROWS]
        if state.active_file:
            f = state.active_file
            f.extracted_text = f.extracted_text[:MAX_FILE_TEXT]
            f.rows = f.rows[:MAX_STATE_ROWS]
        data = state.model_dump(mode="json")

        from app.models.database import AsyncSessionLocal, SessionRecord
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            rec = (await db.execute(
                select(SessionRecord).where(SessionRecord.id == _key(state.session_id))
            )).scalar_one_or_none()
            if rec is None:
                rec = SessionRecord(id=_key(state.session_id), status="chat", created_at=now)
                db.add(rec)
            rec.state_json = data
            rec.file_name = state.active_file.name if state.active_file else None
            rec.updated_at = now
            await db.commit()

        r = await self._redis()
        if r is not None:
            try:
                await r.setex(f"session:{_key(state.session_id)}", CACHE_TTL, json.dumps(data))
            except Exception as e:
                logger.warning("Conversation cache write failed: %s", e)

    async def delete(self, session_id: str) -> None:
        from sqlalchemy import delete as sa_delete
        from app.models.database import AsyncSessionLocal, SessionRecord
        async with AsyncSessionLocal() as db:
            await db.execute(sa_delete(SessionRecord).where(SessionRecord.id == _key(session_id)))
            await db.commit()
        r = await self._redis()
        if r is not None:
            try:
                await r.delete(f"session:{_key(session_id)}")
            except Exception:
                pass


conversation_store = ConversationStore()
