# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hand the other mode's new turns to the mode that takes over a Session.

Agent mode and Team mode each keep their own message list and their own
context snapshot. After a mode switch, the mode that takes over copies the
turns the other mode added meanwhile into its own list as messages: prompts,
tool calls, tool results and answers. The other mode's committed snapshot is
the source. Nothing here adds text for the model.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

STATE_KEY = "jiuwenswarm_mode_context_v1"
ORIGIN_KEY = "jiuwenswarm_mode_context_origin"
AGENT_MODE = "agent"
TEAM_MODE = "team"

_MESSAGE_ID_KEY = "context_message_id"
_ATTACHMENT_KEY = "_openjiuwen_prompt_attachment_history"
_REQUEST_IDS_KEY = "jiuwenswarm_request_ids"
# Bookkeeping of the list a message came from; it must not follow the copy.
_LOCAL_METADATA_PREFIX = "jiuwenswarm_"
_LOCAL_METADATA_KEYS = frozenset({"context_usage_stale", "duplex_history_id"})
# Usage records and provider-only fields describe the other mode's model calls.
_CLEARED_ASSISTANT_FIELDS = {
    "usage_metadata": None, "parser_content": None, "prompt_token_ids": None, "completion_token_ids": None,
    "logprobs": None, "response_id": None, "response_model": None, "provider_metadata": {}, "provider_content": None,
}
_MAX_COVERED_ADDITIONS = 2048


def message_id(message: Any) -> str | None:
    value = (getattr(message, "metadata", None) or {}).get(_MESSAGE_ID_KEY)
    return value if isinstance(value, str) and value else None


def read_state(value: Any) -> tuple[int | None, str | None]:
    """Return the mode revision and the other list's last message id seen by this mode."""
    if not isinstance(value, dict):
        return None, None
    revision, marker = value.get("revision"), value.get("marker")
    return (revision if type(revision) is int else None,
            marker if isinstance(marker, str) and marker else None)


def select_new_messages(theirs: list[Any], *, known_ids: set[str], marker: str | None) -> list[Any]:
    """Return what the other list holds after the last message this mode has seen.

    The search runs from the end. ``marker`` is the other list's last message
    at the previous handover; it still finds the place after this mode's own
    list was compacted. Ids this list holds are the second anchor. With
    neither, the whole other list is new.
    """
    for index in range(len(theirs) - 1, -1, -1):
        identity = message_id(theirs[index])
        if identity is not None and (identity == marker or identity in known_ids):
            return list(theirs[index + 1:])
    return list(theirs)


def copy_turns(messages: list[Any], *, own_mode: str, other_mode: str) -> list[Any]:
    """Keep turns only and return detached copies marked with the mode that produced them.

    Left out: system messages, the other mode's system notes, this mode's own
    turns coming back, and tool calls without all their results (with the
    results of such a call, and results whose call is not in ``messages``).
    """
    turns = []
    for message in messages:
        metadata = getattr(message, "metadata", None) or {}
        if message.role == "system" or metadata.get(_ATTACHMENT_KEY) or metadata.get(ORIGIN_KEY) == own_mode:
            continue
        turns.append(message)
    answered = {message.tool_call_id for message in turns if message.role == "tool"}
    complete: set[str] = set()
    copies = []
    for message in turns:
        calls = [call.id for call in getattr(message, "tool_calls", None) or ()]
        if message.role == "assistant" and calls:
            if any(call not in answered for call in calls):
                continue
            complete.update(calls)
        elif message.role == "tool" and message.tool_call_id not in complete:
            continue
        metadata = getattr(message, "metadata", None) or {}
        kept = {key: value for key, value in metadata.items()
                if not key.startswith(_LOCAL_METADATA_PREFIX) and key not in _LOCAL_METADATA_KEYS}
        kept[ORIGIN_KEY] = metadata.get(ORIGIN_KEY) or other_mode
        update = {"metadata": kept}
        if message.role == "assistant":
            update.update(_CLEARED_ASSISTANT_FIELDS)
        copies.append(message.model_copy(update=update, deep=True))
    return copies


def restored_request_ids(message: Any) -> set[str]:
    """Request ids of a prompt that a restore rebuilt from the history, else empty."""
    value = (getattr(message, "metadata", None) or {}).get(_REQUEST_IDS_KEY)
    if message.role != "user" or not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str) and item}


def drop_restored_prompts(messages: list[Any], request_ids: set[str]) -> list[Any]:
    """Leave out the prompts a restore rebuilt for these requests.

    When the Agent's list is rebuilt from disk after Team prompts, the restore
    appends each of them as a bare user message. The copies of the Team's
    turns replace them.
    """
    return [message for message in messages
            if not (restored := restored_request_ids(message)) or not restored <= request_ids]


def team_prompt_rows(path: Path, session_id: str, start: int) -> dict[str, int]:
    """Map the request id of each Team prompt recorded from ``start`` on to its row offset."""
    from agent_gateway.common.mode_matrix import is_team_mode

    from jiuwenswarm.server.runtime.session.history_stream import iter_history_rows

    def is_prompt(record: dict[str, Any]) -> bool:
        return record.get("role") in ("user", "human")

    if not path.exists() or path.stat().st_size <= start:
        return {}
    result: dict[str, int] = {}
    for row in iter_history_rows(path, session_id=session_id, start=start, include_record=is_prompt):
        record = row.record
        request_id = record.get("request_id")
        if is_prompt(record) and isinstance(request_id, str) and request_id and is_team_mode(record.get("mode")):
            result.setdefault(request_id, row.start)
    return result


def cover_team_prompts(context: Any, request_ids: set[str]) -> int:
    """Mark Team prompts as consumed by the Agent's list, so a restore does not append them again."""
    covered = set(getattr(context, "history_recovery_covered", ()))
    additions = request_ids - covered
    if not additions or len(additions) > _MAX_COVERED_ADDITIONS:
        return 0
    context.history_recovery_covered = covered | additions
    return len(additions)
