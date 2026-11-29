"""Bounded, read-only reconciliation against SDK 0.23.0 persisted history."""
from __future__ import annotations

import asyncio
import re
import warnings
from typing import Any

from .dispatch import DispatchError, is_pending_id, safe_id
from .journal import TERMINAL

_TEXT_LIMIT = 8192
_SENSITIVE = re.compile(
    r"runner_token_|(?:bearer|set-cookie|authorization|api[_ -]?key|cookie|password)\s*[:=]|bearer\s+[A-Za-z0-9._~-]+|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY|\b(?:sk[-_]|gh[pousr]_|github_pat_|AKIA|ASIA)[A-Za-z0-9_-]{12,}|"
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
    re.I,
)


def _message_text(row):
    if (
        row.get("type") != "message" or row.get("role") != "assistant"
        or row.get("status") != "completed"
        or row.get("is_meta", False) is not False or row.get("interrupted", False) is not False
        or row.get("phase") not in (None, "final_answer")
    ):
        return None
    content = row.get("content")
    if not isinstance(content, list):
        return None
    texts = [
        block["text"] for block in content
        if isinstance(block, dict) and block.get("type") == "output_text"
        and isinstance(block.get("text"), str)
    ]
    return "\n".join(texts) if texts else None


def _observation(row, relation):
    """A visible persisted message, not a statement about turn completion."""
    if row is None:
        return None
    text = _message_text(row)
    if not text or not safe_id(row.get("id")) or not safe_id(row.get("response_id")):
        return None
    sensitive = bool(_SENSITIVE.search(text))
    return {
        "item_id": row["id"], "response_id": row["response_id"],
        "relation": relation, "phase": row.get("phase"),
        "text": None if sensitive else text[:_TEXT_LIMIT],
        "text_truncated": not sensitive and len(text) > _TEXT_LIMIT,
        "text_withheld": sensitive,
    }


async def reconcile(client: Any, session_id: str, item_id: str | None, *,
                    limit: int = 100, max_pages: int = 20,
                    timeout: float = 30) -> dict[str, Any]:
    """Find the exact persisted user input, then verify its response.

    Exact operation completion never relies on text, time, latest turn, idle
    state or SSE closure. The independent history_observation contains a
    bounded visible message from the same session, explicitly not terminal
    proof. With item_id=None, this is a session-scoped transcript query.
    """
    pending = is_pending_id(item_id)
    session_only = item_id is None
    if not safe_id(session_id) or not (session_only or safe_id(item_id) or pending):
        raise DispatchError("invalid reconciliation identifiers")
    if not 1 <= limit <= 1000 or not 1 <= max_pages <= 100 or not 0 < timeout <= 120:
        raise DispatchError("invalid reconciliation bounds")
    result = {"session_id": session_id, "item_id": item_id, "response_id": None,
              "status": "unverified", "completion_verified": False,
              "pages": 0, "assistant_messages": 0, "reason": "input_not_found",
              "text": None, "text_truncated": False,
              "history_observation": None}
    if session_only:
        result["scope"] = "session"
        result["session_status"] = None
    if pending:
        result["reason"] = "native_pending_input_unverified"
        return result
    seen: set[str] = set()
    cursor = None
    response_id = None
    visible = 0
    final_text = None
    unphased = None
    exact_final_row = exact_unphased_row = None
    observed_final = observed_unphased = None
    # In operation mode only observe the transcript interval after the exact
    # input and before a later visible user input. Session mode observes the
    # latest such interval. Neither interval is exact Response attribution.
    observing = session_only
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
                    visible_user = (
                        row.get("type") == "message" and row.get("role") == "user"
                        and row.get("is_meta", False) is False
                    )
                    if session_only and visible_user:
                        observed_final = observed_unphased = None
                    elif not session_only and visible_user and row_id != item_id and observing:
                        observing = False
                    if row_id == item_id:
                        rid = row.get("response_id")
                        if (row.get("type") != "message" or row.get("role") != "user"
                                or row.get("is_meta", False) is not False
                                or not safe_id(rid) or is_pending_id(rid)):
                            result["reason"] = "input_correlation_unverified"
                            return result
                        response_id = rid
                        observing = True
                    else:
                        text = _message_text(row)
                        if text:
                            if observing:
                                if row.get("phase") == "final_answer":
                                    observed_final = row
                                else:
                                    observed_unphased = row
                            if response_id and row.get("response_id") == response_id:
                                visible += 1
                                if row.get("phase") == "final_answer":
                                    final_text = text
                                    exact_final_row = row
                                else:
                                    unphased = text
                                    exact_unphased_row = row
                if not page.has_more:
                    break
                next_cursor = page.last_id
                if not rows or next_cursor != rows[-1].get("id") or next_cursor == cursor:
                    raise DispatchError("history cursor did not advance")
                cursor = next_cursor
            else:
                result["reason"] = "history_page_budget_exhausted"
                return result
            if session_only:
                # The SDK snapshot is a session-wide status, not a turn receipt.
                snapshot = await client.sessions.get(
                    session_id, include_items=False, include_liveness=False,
                    include_usage=False)
                if snapshot.id != session_id:
                    result["reason"] = "session_binding_unverified"
                    return result
                status = snapshot.status
                result["session_status"] = status if status in (
                    "idle", "running", "waiting", "failed") else None
                result["history_observation"] = _observation(
                    observed_final or observed_unphased, "session_history_only")
                result["reason"] = ("session_history_observed" if result["history_observation"]
                                    else "session_history_no_visible_output")
                return result
            if response_id is None:
                return result
            exact_row = exact_final_row or exact_unphased_row
            result["assistant_messages"] = visible
            result["response_id"] = response_id
            try:
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", message=r"ResponsesNamespace\.get.*", category=DeprecationWarning)
                    response = await client.responses.get(response_id)
            except Exception as exc:
                if getattr(exc, "status_code", None) in (404, 405, 410, 501):
                    result["reason"] = "exact_response_unavailable"
                    result["history_observation"] = _observation(
                        exact_row or observed_final or observed_unphased,
                        "same_response_id" if exact_row else "session_history_only",
                    )
                    return result
                raise
            if (response.id != response_id
                    or getattr(response.conversation, "id", None) != session_id):
                result["reason"] = "response_binding_unverified"
                return result
            status = response.status
            if status not in TERMINAL and status not in ("queued", "in_progress"):
                result["reason"] = "response_status_unverified"
                return result
            result["response_id"] = response_id
            result["status"] = status
            result["completion_verified"] = status in TERMINAL
            result["reason"] = "response_verified"
            if status == "completed":
                text = final_text if final_text is not None else unphased
                if text and _SENSITIVE.search(text):
                    result["reason"] = "sensitive_output_withheld"
                elif text:
                    result["text"] = text[:_TEXT_LIMIT]
                    result["text_truncated"] = len(text) > _TEXT_LIMIT
            return result
    except TimeoutError:
        result["reason"] = "read_timeout"
    except Exception:
        # Never echo raw SDK errors or cursor/payload contents.
        result["reason"] = "history_or_response_read_failed"
    return result
