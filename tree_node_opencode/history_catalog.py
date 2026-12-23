"""Read-only catalog of the native OpenCode session history.

The Tree panel uses this catalog to browse OpenCode sessions before the user
adds them to the sidebar.

Verified against OpenCode 2.3.0: ``GET /api/session`` supports ``limit``,
``order``, ``search`` and an opaque ``cursor``.  The response carries
``cursor.next`` for the next page.
"""

from __future__ import annotations

from urllib.parse import urlencode

from .opencode_api import OpenCodeAPIError, OpenCodeClient, discover_service

PAGE_LIMIT = 50


class OpenCodeHistoryError(RuntimeError):
    pass


def _row(session):
    updated = (session.get("time") or {}).get("updated")
    return {
        "native_session_id": session["id"],
        "title": str(session.get("title") or ""),
        "workspace": str((session.get("location") or {}).get("directory") or ""),
        "updated_at": updated / 1000 if isinstance(updated, (int, float)) else None,
    }


def _client():
    service = discover_service()
    if not service:
        raise OpenCodeHistoryError("请启动 OpenCode 后再读取历史会话。")
    return OpenCodeClient.from_service(service)


def _page(client, *, search="", cursor=None, limit=PAGE_LIMIT):
    query = {"limit": str(limit), "order": "desc"}
    if search:
        query["search"] = search
    if cursor:
        query["cursor"] = cursor
    return client.request("GET", "/api/session?" + urlencode(query))


def list_history(search="", cursor=None):
    """Return one page of OpenCode sessions for a read-only history picker.

    ``search`` filters by title using the native endpoint.  ``cursor`` is the
    opaque ``next_cursor`` from a previous call.  Each row contains exactly
    ``native_session_id``, ``title``, ``workspace`` and ``updated_at``.
    """
    if not isinstance(search, str):
        raise ValueError("search 必须是字符串")
    if cursor is not None and not isinstance(cursor, str):
        raise ValueError("cursor 必须是上一页返回的字符串或 None")
    search = search.strip()
    try:
        page = _page(_client(), search=search, cursor=cursor)
    except (OpenCodeAPIError, ValueError) as exc:
        raise OpenCodeHistoryError("无法读取 OpenCode 历史会话，请检查本机 OpenCode 服务。") from exc
    data = page.get("data") or []
    rows = [_row(session) for session in data if isinstance(session.get("id"), str) and session["id"]]
    next_cursor = (page.get("cursor") or {}).get("next") if len(data) >= PAGE_LIMIT else None
    return {"sessions": rows, "next_cursor": next_cursor}
