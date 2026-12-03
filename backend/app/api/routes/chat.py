"""
Chat routes (authenticated; every session belongs to one user).

POST   /api/chat/                         send a message
GET    /api/chat/history                  the user's chat sessions
GET    /api/chat/history/{session_id}     messages of one session
GET    /api/chat/session/{session_id}     current sheet preview / file / last Excel
DELETE /api/chat/history/{session_id}     delete a session, its messages and memory
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import asc, delete as sa_delete, desc, func, select

from app.api.deps import current_user_id
from app.config import settings
from app.models.database import AsyncSessionLocal, ChatMessageRecord, ChatSession

logger = logging.getLogger(__name__)
router = APIRouter()


class ChatRequest(BaseModel):
    message: str = Field(default="", max_length=200_000)
    session_id: Optional[str] = Field(default=None, max_length=100)
    uploaded_file_path: Optional[str] = None
    attached_file_name: Optional[str] = Field(default=None, max_length=255)


class ChatResponse(BaseModel):
    text: str
    intent: str = "question"
    action: dict = {}
    session_id: Optional[str] = None


class ChatSessionOut(BaseModel):
    id: str
    title: str
    message_count: str
    created_at: str
    updated_at: str


class StoredMessageOut(BaseModel):
    id: str
    role: str
    text: str
    action: dict[str, Any] = {}
    created_at: str


def _iso(dt: Optional[datetime]) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat()


async def _owned_session(db, session_id: str, user_id: str) -> Optional[ChatSession]:
    session = (await db.execute(
        select(ChatSession).where(ChatSession.id == session_id))).scalar_one_or_none()
    if session is not None and session.user_id != user_id:
        raise HTTPException(403, "Not authorized for this session")
    return session


def _resolve_upload(path: Optional[str], name: Optional[str], user_id: str):
    """Accept only files inside the caller's own upload folder."""
    if not path:
        return None
    from app.services.conversation_store import ActiveFile
    from app.services.workspace_service import workspace_service

    user_dir = workspace_service.user_dir("incoming", user_id)
    p = Path(path)
    if not workspace_service.is_inside(p, user_dir) or not p.resolve().is_file():
        raise HTTPException(403, "Uploaded file not found for this user. Please upload it again.")
    p = p.resolve()
    display = name or (p.name.split("_", 1)[1] if "_" in p.name else p.name)
    return ActiveFile(path=str(p), name=display, file_type=p.suffix.lower().lstrip("."))


async def _load_state(session_id: str, user_id: str):
    """Session memory; rebuilt from stored messages for chats created before it existed."""
    from app.services.conversation_store import ChatState, conversation_store

    state = await conversation_store.load(session_id)
    if state is not None:
        if state.user_id and state.user_id != user_id:
            raise HTTPException(403, "Not authorized for this session")
        return state
    state = ChatState(session_id=session_id, user_id=user_id)
    async with AsyncSessionLocal() as db:
        if await _owned_session(db, session_id, user_id):
            msgs = (await db.execute(
                select(ChatMessageRecord).where(ChatMessageRecord.session_id == session_id)
                .order_by(asc(ChatMessageRecord.created_at)))).scalars().all()
            for m in msgs[-40:]:
                if m.role in ("user", "assistant") and not m.text.startswith("__choice:"):
                    state.add_turn(m.role, m.text)
    return state


async def _persist_messages(
    *, user_id: str, session_id: str, user_message: str, assistant_text: str,
    user_action: dict, assistant_action: dict,
) -> None:
    now_user = datetime.now(timezone.utc)
    now_assistant = now_user + timedelta(milliseconds=1)
    # Don't store big preview payloads in every message row.
    assistant_action = {k: v for k, v in assistant_action.items() if k not in ("preview", "chart")}

    async with AsyncSessionLocal() as db:
        chat_session = await _owned_session(db, session_id, user_id)
        title = (user_message.splitlines()[0] if user_message else "New Chat")[:100] or "New Chat"
        if chat_session is None:
            chat_session = ChatSession(id=session_id, user_id=user_id, title=title,
                                       message_count="0", created_at=now_user, updated_at=now_assistant)
            db.add(chat_session)
        elif (not chat_session.title or chat_session.title == "New Chat") and user_message:
            chat_session.title = title

        db.add(ChatMessageRecord(id=str(uuid.uuid4()), session_id=session_id, role="user",
                                 text=user_message, action_json=user_action, created_at=now_user))
        db.add(ChatMessageRecord(id=str(uuid.uuid4()), session_id=session_id, role="assistant",
                                 text=assistant_text, action_json=assistant_action,
                                 created_at=now_assistant))
        await db.flush()
        total = (await db.execute(select(func.count()).select_from(ChatMessageRecord)
                                  .where(ChatMessageRecord.session_id == session_id))).scalar_one()
        chat_session.message_count = str(total)
        chat_session.updated_at = now_assistant
        await db.commit()


def _error_text(e: Exception) -> tuple[str, str, dict]:
    from app.agents.quota_helper import get_quota_reset_message, is_provider_error, is_quota_error

    if is_quota_error(e):
        return get_quota_reset_message(e), "error", {"trigger": "quota_exceeded"}
    if is_provider_error(e):
        return ("⚠️ The AI service is unavailable right now. Please try again in a minute."
                + ("" if settings.is_production else f"\n\n`{e}`")), "error", {}
    detail = "" if settings.is_production else f"\n\n`{type(e).__name__}: {e}`"
    return f"❌ Something went wrong while handling that request.{detail}", "error", {}


@router.post("/", response_model=ChatResponse)
async def chat(body: ChatRequest, user_id: str = Depends(current_user_id)):
    from app.agents.chat_agent import handle_message
    from app.services.conversation_store import conversation_store

    session_id = body.session_id or f"chat-{uuid.uuid4()}"
    uploaded = _resolve_upload(body.uploaded_file_path, body.attached_file_name, user_id)
    state = await _load_state(session_id, user_id)
    state.user_id = user_id

    try:
        response = await handle_message(body.message, state, uploaded_file=uploaded)
        text, intent, action = response.text, response.intent, response.action
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Chat error (session %s): %s", session_id, e, exc_info=True)
        text, intent, action = _error_text(e)

    # Picker clicks (__choice:...) are stored but are not conversation turns.
    if not body.message.startswith("__choice:"):
        state.add_turn("user", body.message or f"(attached {uploaded.name if uploaded else 'file'})")
    state.add_turn("assistant", text)

    try:
        await conversation_store.save(state)
    except Exception as e:  # memory loss is bad but must not hide the answer
        logger.error("Failed to save session state %s: %s", session_id, e, exc_info=True)
    try:
        await _persist_messages(
            user_id=user_id, session_id=session_id, user_message=body.message,
            assistant_text=text,
            user_action={"attached_file_name": body.attached_file_name} if body.attached_file_name else {},
            assistant_action=action)
    except Exception as e:
        logger.warning("Failed to persist chat history: %s", e)

    return ChatResponse(text=text, intent=intent, action=action, session_id=session_id)


@router.get("/history", response_model=list[ChatSessionOut])
async def get_chat_history(user_id: str = Depends(current_user_id)):
    async with AsyncSessionLocal() as db:
        sessions = (await db.execute(
            select(ChatSession).where(ChatSession.user_id == user_id)
            .order_by(desc(ChatSession.updated_at), desc(ChatSession.created_at)))).scalars().all()
    return [ChatSessionOut(id=s.id, title=s.title, message_count=s.message_count,
                           created_at=_iso(s.created_at), updated_at=_iso(s.updated_at))
            for s in sessions]


@router.get("/history/{session_id}", response_model=list[StoredMessageOut])
async def get_chat_messages(session_id: str, user_id: str = Depends(current_user_id)):
    async with AsyncSessionLocal() as db:
        if not await _owned_session(db, session_id, user_id):
            raise HTTPException(404, "Chat session not found")
        messages = (await db.execute(
            select(ChatMessageRecord).where(ChatMessageRecord.session_id == session_id)
            .order_by(asc(ChatMessageRecord.created_at), asc(ChatMessageRecord.id)))).scalars().all()
    return [StoredMessageOut(id=m.id, role=m.role, text=m.text, action=m.action_json or {},
                             created_at=_iso(m.created_at))
            for m in messages if not m.text.startswith("__choice:")]


@router.get("/session/{session_id}")
async def get_session_state(session_id: str, user_id: str = Depends(current_user_id)):
    """What the session remembers: active sheet preview, file and last Excel."""
    from app.agents.chat_agent import workbook_preview
    from app.services.conversation_store import conversation_store

    state = await conversation_store.load(session_id)
    if state is None:
        return {"session_id": session_id}
    if state.user_id and state.user_id != user_id:
        raise HTTPException(403, "Not authorized for this session")
    return {
        "session_id": session_id,
        "file": {"name": state.active_file.name, "rows": state.active_file.row_count}
        if state.active_file else None,
        "last_excel": state.last_excel,
        "preferences": {k: v for k, v in state.preferences.items() if not k.startswith("_")},
        **workbook_preview(state.workbook),
    }


@router.delete("/history/{session_id}")
async def delete_chat_session(session_id: str, user_id: str = Depends(current_user_id)):
    from app.services.conversation_store import conversation_store

    async with AsyncSessionLocal() as db:
        if not await _owned_session(db, session_id, user_id):
            raise HTTPException(404, "Chat session not found")
        await db.execute(sa_delete(ChatMessageRecord).where(ChatMessageRecord.session_id == session_id))
        await db.execute(sa_delete(ChatSession).where(ChatSession.id == session_id))
        await db.commit()
    await conversation_store.delete(session_id)
    logger.info("[ChatHistory] Deleted session %s", session_id)
    return {"message": "Session deleted"}


@router.get("/health")
async def health():
    return {"status": "ok", "route": "chat"}
