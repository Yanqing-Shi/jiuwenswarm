# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Copy the other mode's new turns into this mode's context before a new prompt."""
from __future__ import annotations

import logging
from typing import Any

from openjiuwen.core.single_agent.rail.base import AgentRail

from jiuwenswarm.server.runtime.session import mode_context

logger = logging.getLogger(__name__)


async def _agent_card_id() -> str:
    from jiuwenswarm.server.runtime.agent_adapter.interface_deep import _AGENT_CARD_ID

    return _AGENT_CARD_ID


async def _leader_card_id(session_id: str, team_name: str) -> str | None:
    """Resolve the Team leader's card id from the Team state stored for the Session."""
    from jiuwenswarm.server.runtime.agent_adapter.team_permission_recovery import _read_team_namespace

    if not team_name:
        return None
    namespace = await _read_team_namespace(session_id, team_name)
    leader = ((namespace.get("spec") or {}).get("agents") or {}).get("leader") or {}
    card_id = (leader.get("card") or {}).get("id")
    if isinstance(card_id, str) and card_id:
        return card_id
    context = namespace.get("context") or {}
    member_name = context.get("member_name")
    if context.get("role") != "leader" or not isinstance(member_name, str) or not member_name:
        return None
    return f"{team_name}_{member_name}"


class ModeContextRail(AgentRail):
    """Bring in the turns the other mode added since this mode last ran.

    Mounted on the Agent and on the Team leader. It acts on a new prompt only,
    after the list was reloaded and before the prompt is written, so the
    copies sit in front of the prompt and are saved with it. A failure is
    logged and the prompt runs without the copies.

    Args:
        mode: The mode this executor serves, ``"agent"`` or ``"team"``.
    """

    def __init__(self, mode: str):
        super().__init__()
        self.mode = mode
        self.other_mode = mode_context.TEAM_MODE if mode == mode_context.AGENT_MODE else mode_context.AGENT_MODE

    async def on_user_message(self, ctx: Any) -> None:
        inputs = getattr(ctx, "inputs", None)
        if getattr(inputs, "source", None) != "query" or not getattr(inputs, "parts", None):
            return
        try:
            await self._hand_over(ctx)
        except Exception:
            logger.warning("[ModeContext] handover failed; the prompt runs without the other mode's turns",
                           exc_info=True)

    async def _hand_over(self, ctx: Any) -> None:
        from jiuwenswarm.server.runtime.session.context_snapshot import load_agent_snapshot
        from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

        session, context = ctx.session, ctx.context
        if session is None or context is None:
            return
        session_id = str(session.get_session_id())
        metadata = get_session_metadata(session_id) or {}
        revision = metadata.get("mode_revision")
        if type(revision) is not int:
            return
        seen_revision, marker = mode_context.read_state(session.get_state(mode_context.STATE_KEY))
        if seen_revision == revision:
            return
        if self.mode == mode_context.TEAM_MODE:
            other_id = await _agent_card_id()
        else:
            other_id = await _leader_card_id(session_id, str(metadata.get("team_name") or ""))
        snapshot = await load_agent_snapshot(session_id, other_id) if other_id else None
        copied = total = 0
        if snapshot is not None and snapshot.contexts:
            theirs = list(next(iter(snapshot.contexts.values())).get("messages") or ())
            total = len(theirs)
            mine = context.get_messages()
            if self.mode == mode_context.AGENT_MODE:
                mine = await self._settle_team_prompts(session_id, context, mine)
            known = {identity for identity in map(mode_context.message_id, mine) if identity}
            fresh = mode_context.select_new_messages(theirs, known_ids=known, marker=marker)
            copies = mode_context.copy_turns(fresh, own_mode=self.mode, other_mode=self.other_mode)
            if copies:
                await context.add_messages(copies)
                copied = len(copies)
            if theirs:
                marker = mode_context.message_id(theirs[-1]) or marker
        session.update_state({mode_context.STATE_KEY: None})
        session.update_state({mode_context.STATE_KEY: {"revision": revision, "marker": marker}})
        logger.info("[ModeContext] session=%s mode=%s revision=%s copied=%d of %d from %s",
                    session_id, self.mode, revision, copied, total, other_id)

    @staticmethod
    async def _settle_team_prompts(session_id: str, context: Any, mine: list[Any]) -> list[Any]:
        """Keep the restore from doubling the Team prompts that the copies carry.

        Prompts recorded after this list's boundary are marked as consumed, so
        a later restore skips them. Prompts a restore already appended as bare
        user messages are removed. Returns this list as it is now.
        """
        from jiuwenswarm.server.runtime.session.history_io import run_history_io
        from jiuwenswarm.server.runtime.session.session_history import get_read_history_path

        path = get_read_history_path(session_id)
        cursor = getattr(context, "history_recovery_cursor", None)
        boundary = cursor.offset if cursor is not None and cursor.path == path else 0
        restored = any(mode_context.restored_request_ids(message) for message in mine)
        rows = await run_history_io(mode_context.team_prompt_rows, path, session_id, 0 if restored else boundary)
        kept = mode_context.drop_restored_prompts(mine, set(rows))
        if len(kept) != len(mine):
            context.set_messages(kept)
        mode_context.cover_team_prompts(context, {rid for rid, offset in rows.items() if offset >= boundary})
        return kept
