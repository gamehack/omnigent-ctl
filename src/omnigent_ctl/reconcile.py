"""Bounded, read-only reconciliation against SDK 0.23.0 persisted history."""
from __future__ import annotations

import asyncio
import re
from typing import Any

from .dispatch import DispatchError, is_pending_id, safe_id

_RESPONSE = re.compile(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}|(?:resp|response|task|turn|codex_turn)_[A-Za-z0-9_-]{1,96})")
_TERMINAL = frozenset(("completed", "failed", "cancelled", "incomplete"))


async def reconcile(client: Any, session_id: str, item_id: str, *,
                    limit: int = 100, max_pages: int = 20,
                    timeout: float = 30) -> dict[str, Any]:
    """Find the exact persisted user input, then verify its response.

    Never match by message text, time, latest turn, idle state, or SSE closure.
    Missing inputs/response IDs, stale cursors, incomplete walks, native pending
    IDs and absent response conversation metadata remain unverified.
    Only identifiers/counts/status leave this function, never content or errors.
    """
    pending = is_pending_id(item_id)
    if not safe_id(session_id) or not (safe_id(item_id) or pending):
        raise DispatchError("invalid reconciliation identifiers")
    if not 1 <= limit <= 1000 or not 1 <= max_pages <= 100 or not 0 < timeout <= 120:
        raise DispatchError("invalid reconciliation bounds")
    result = {"session_id": session_id, "item_id": item_id, "response_id": None,
              "status": "unverified", "completion_verified": False,
              "pages": 0, "assistant_messages": 0, "reason": "input_not_found"}
    if pending:
        result["reason"] = "native_pending_input_unverified"
        return result
    seen: set[str] = set()
    cursor = None
    response_id = None
    outputs = 0
    try:
        async with asyncio.timeout(timeout):
            for _ in range(max_pages):
                page = await client.sessions.list_items(
                    session_id, limit=limit, after=cursor, order="asc")
                result["pages"] += 1
                rows = page.data
                if (not isinstance(rows, list) or len(rows) > limit
                        or type(page.has_more) is not bool):
                    raise DispatchError("invalid history page")
                for row in rows:
                    if not isinstance(row, dict):
                        raise DispatchError("invalid history item")
                    row_id = row.get("id")
                    # History contains tool/reasoning IDs outside our public
                    # identifier allowlist. Use them only internally for cursors.
                    if (not isinstance(row_id, str)
                            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", row_id)
                            or row_id.lower().startswith("runner_token_")
                            or row_id in seen):
                        raise DispatchError("duplicate or invalid history item")
                    seen.add(row_id)
                    if row_id == item_id:
                        rid = row.get("response_id")
                        if (row.get("type") != "message" or row.get("role") != "user"
                                or row.get("is_meta") is True
                                or not isinstance(rid, str) or not _RESPONSE.fullmatch(rid)
                                or "runner_token_" in rid.lower()):
                            result["reason"] = "input_correlation_unverified"
                            return result
                        response_id = rid
                    elif (response_id and row.get("response_id") == response_id
                          and row.get("type") == "message" and row.get("role") == "assistant"
                          and row.get("status") == "completed"
                          and row.get("is_meta") is not True
                          and row.get("interrupted") is not True
                          and row.get("phase") != "commentary"):
                        outputs += 1
                if not page.has_more:
                    break
                next_cursor = page.last_id
                if not rows or next_cursor != rows[-1].get("id") or next_cursor == cursor:
                    raise DispatchError("history cursor did not advance")
                cursor = next_cursor
            else:
                result["reason"] = "history_page_budget_exhausted"
                return result
            if response_id is None:
                return result
            result["assistant_messages"] = outputs
            response = await client.responses.get(response_id)
            if (response.id != response_id
                    or getattr(response.conversation, "id", None) != session_id):
                result["reason"] = "response_binding_unverified"
                return result
            status = response.status
            if status not in _TERMINAL and status not in ("queued", "in_progress"):
                result["reason"] = "response_status_unverified"
                return result
            result["response_id"] = response_id
            result["status"] = status
            result["completion_verified"] = status in _TERMINAL
            result["reason"] = "response_verified"
            return result
    except TimeoutError:
        result["reason"] = "read_timeout"
    except Exception:
        # Never echo raw SDK errors or cursor/payload contents.
        result["reason"] = "history_or_response_read_failed"
    return result
