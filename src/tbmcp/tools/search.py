"""Global search and saved searches.

Two different search engines live behind this toolset, and choosing wrongly is the
main way an agent wastes turns here:

- `search_global` asks Thunderbird's **global index** (Gloda). It is ranked, spans
  every indexed folder and account at once, and understands conversations. It only
  knows about messages the indexer has already processed.
- `mail_search` (the `mail` toolset) filters folder databases directly. It is exact,
  works on anything Thunderbird can see whether indexed or not, and takes structured
  predicates.

Rule of thumb: a vague question about content goes to `search_global`; a precise
question about a known folder, flag, sender or date range goes to `mail_search`.
"""

from typing import Any

from ..errors import TbmcpError, UsageError
from ..safety import (
    large_output,
)
from ..server import Registrar
from ._common import call, clamp, page
from .search_saved import register_saved


async def _indexed_call(method: str, legacy: str, params: dict[str, Any]) -> tuple[dict, bool]:
    """Keep first-page searches usable with 1.3 without pretending cursors exist."""
    try:
        return await call(method, params, timeout=120.0), False
    except TbmcpError as exc:
        if exc.code != "UNSUPPORTED_CAPABILITY" or params.get("cursor"):
            raise
    return await call(legacy, params, timeout=120.0), True


def _legacy_global(result: dict, params: dict) -> dict:
    partial = []
    if result.get("truncated"):
        partial.append("candidate_limit")
    if result.get("indexEnabled") is False:
        partial.append("index_disabled")
    if result.get("unmatchableTerms"):
        partial.append("unmatchable_terms")
    payload = page(
        result.get("hits") or result.get("messages") or [],
        total=None if partial else result.get("matched"),
        query=params["query"],
        engine="global_index",
        coverage="indexed_only",
        requestedScope={"folderId": params["folderId"]} if params.get("folderId") else {},
        snapshotSupported=False,
        pagination="offset",
        offset=params.get("offset", 0),
        partial=bool(partial),
        partialReasons=partial,
        truncated=bool(result.get("truncated")),
        compatibilityNote="The installed add-on does not support stable snapshots; offset pages may change as mail changes.",
        **{
            key: result[key]
            for key in ("matched", "retrieved", "indexEnabled", "unmatchableTerms", "note")
            if result.get(key) is not None
        },
    )
    if "index_disabled" in partial or "unmatchable_terms" in partial:
        payload["alternativeSearch"] = {
            "tool": "mail_search",
            "parameters": {
                "subject": params["query"],
                **({"folder_id": params["folderId"]} if params.get("folderId") else {}),
            },
            "semanticsChanged": True,
            "note": "Literal subject substring only; choose a folder/account and date range before running it.",
        }
    return payload


def _legacy_conversation(result: dict) -> dict:
    items = result.get("messages") or []
    truncated = isinstance(result.get("total"), int) and result["total"] > len(items)
    return page(
        items,
        total=result.get("total"),
        engine="global_index",
        coverage="indexed_only",
        snapshotSupported=False,
        pagination="limit",
        truncated=truncated,
        partialReasons=["conversation_limit"] if truncated else [],
        compatibilityNote="The installed add-on returns a live conversation prefix, without a snapshot cursor; increase limit up to 500 or update the add-on.",
        **{
            key: result[key]
            for key in ("conversationId", "subject", "participants")
            if result.get(key) is not None
        },
    )


def register(reg: Registrar) -> None:
    # ------------------------------------------------------------- global index

    @reg.read_tool(title="Search everything", meta=large_output())
    async def search_global(
        query: str | None = None,
        limit: int = 25,
        offset: int = 0,
        folder_id: str | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Ranked search of indexed mail, with stable snapshot pagination.

        Start with `query`, optionally scoped to a folder. Continue with only
        `cursor=nextCursor` and `limit`; a snapshot expires after five minutes or
        a Thunderbird restart. `offset` remains for older callers. Coverage is
        indexed mail only, never a claim that the whole mailbox was searched.
        `partialReasons` explains retrieval limits or unavailable index terms.
        `alternativeSearch` suggests a literal subject search without running it
        or silently changing the original query's meaning.
        Older add-ons retain live offset pages with `snapshotSupported=false`.
        """
        size = clamp(limit, default=25, minimum=1, maximum=200, field="limit")
        if cursor:
            if query is not None or folder_id is not None or offset:
                raise UsageError("Pass only cursor and limit to continue a search.")
            params: dict[str, Any] = {"cursor": cursor, "limit": size}
        else:
            if not query or not query.strip():
                raise UsageError("query is required — pass the words to search for.")
            if offset < 0:
                raise UsageError("offset cannot be negative.")
            params = {"query": query, "limit": size, "offset": offset}
            if folder_id is not None:
                params["folderId"] = folder_id
        result, legacy = await _indexed_call("search.global", "x.gloda.search", params)
        return _legacy_global(result, params) if legacy else result

    @reg.read_tool(title="Read a whole conversation", meta=large_output())
    async def search_conversation(
        message_id: int | None = None,
        header_message_id: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Read a conversation oldest first, across indexed folders and accounts.

        Start with one message identifier. Continue with only cursor=nextCursor
        and limit. A snapshot holds at most 1,000 messages and expires after five
        minutes; a truncated conversation is explicitly reported.
        """
        params: dict[str, Any] = {
            "limit": clamp(limit, default=100, minimum=1, maximum=500, field="limit")
        }
        if cursor:
            if message_id is not None or header_message_id is not None:
                raise UsageError("Pass only cursor and limit to continue a conversation.")
            params["cursor"] = cursor
        elif message_id is not None:
            if header_message_id is not None:
                raise UsageError("Pass message_id or header_message_id, not both.")
            params["messageId"] = message_id
        elif header_message_id:
            params["headerMessageId"] = header_message_id
        else:
            raise UsageError("Pass message_id or header_message_id.")
        result, legacy = await _indexed_call("search.conversation", "x.gloda.conversation", params)
        return _legacy_conversation(result) if legacy else result

    @reg.read_tool(title="Global index status")
    async def search_index_status() -> dict[str, Any]:
        """Whether Thunderbird's global index is enabled, and how far along it is.

        Call this to explain an empty `search_global` result. When indexing is off,
        `mail_search` with `subject`/`author`/`body` filters still works.
        """
        result = await call("x.gloda.stats", timeout=30.0)
        return result or {}

    register_saved(reg)
