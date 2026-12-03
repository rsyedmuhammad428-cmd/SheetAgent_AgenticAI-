"""
Redis Session Store — Phase 5
Replaces the in-memory _sessions dict in agent.py.
Sessions are stored as JSON in Redis with a 24h TTL.
Falls back to in-memory dict if Redis is unavailable.
"""
import json
from typing import Optional
from app.config import settings
from app.utils.logger import get_logger

logger = get_logger(__name__)

SESSION_TTL = 86400  # 24 hours


class RedisSessionStore:
    def __init__(self):
        self._redis = None
        self._fallback: dict = {}
        self._use_fallback = False

    async def _get_redis(self):
        if self._use_fallback:
            return None
        if self._redis is None:
            if not settings.redis_url:
                self._use_fallback = True
                return None
            try:
                import redis.asyncio as aioredis
                self._redis = aioredis.from_url(
                    settings.redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=3,
                    socket_timeout=5,
                )
                await self._redis.ping()
                logger.info("Redis session store connected")
            except Exception as e:
                logger.warning(f"Redis unavailable, using in-memory store: {e}")
                self._use_fallback = True
                self._redis = None
        return self._redis

    async def client(self):
        """The Redis client, or None when Redis is unavailable (in-memory mode)."""
        return await self._get_redis()

    async def set(self, session_id: str, state_dict: dict):
        r = await self._get_redis()
        if r:
            try:
                await r.setex(
                    f"session:{session_id}",
                    SESSION_TTL,
                    json.dumps(state_dict, default=str),
                )
                return
            except Exception as e:
                logger.warning(f"Redis set failed, falling back: {e}")
        self._fallback[session_id] = state_dict

    async def get(self, session_id: str) -> Optional[dict]:
        r = await self._get_redis()
        if r:
            try:
                raw = await r.get(f"session:{session_id}")
                return json.loads(raw) if raw else None
            except Exception as e:
                logger.warning(f"Redis get failed, falling back: {e}")
        return self._fallback.get(session_id)

    async def delete(self, session_id: str):
        r = await self._get_redis()
        if r:
            try:
                await r.delete(f"session:{session_id}")
                return
            except Exception:
                pass
        self._fallback.pop(session_id, None)

    async def exists(self, session_id: str) -> bool:
        result = await self.get(session_id)
        return result is not None


session_store = RedisSessionStore()
