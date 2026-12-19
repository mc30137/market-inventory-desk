"""Short-lived, account-bound trade previews (caller holds its queue lock)."""
from __future__ import annotations

import time
import uuid
from typing import Dict, Generic, Optional, Tuple, TypeVar

T = TypeVar("T")
Account = Tuple[int, str]
PLAN_EXPIRED = "预览方案已过期或账号已切换，请重新预览"


class TradePreviews(Generic[T]):
    def __init__(self) -> None:
        self._entries: Dict[str, Tuple[float, Account, T]] = {}

    def add(self, account: Account, details: T) -> str:
        if len(self._entries) >= 64:
            del self._entries[next(iter(self._entries))]
        token = uuid.uuid4().hex
        self._entries[token] = (time.monotonic(), account, details)
        return token

    def get(self, token: str, account: Account) -> Optional[T]:
        entry = self._entries.get(token)
        if entry is None:
            return None
        created_at, owner, details = entry
        return details if owner == account and 0 <= time.monotonic() - created_at < 300 else None

    def discard(self, token: str) -> None:
        self._entries.pop(token, None)

    def clear(self) -> None:
        self._entries.clear()
