"""The mode that takes over a Session copies the other mode's new turns as messages."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, SystemMessage, ToolMessage, UserMessage

from jiuwenswarm.agents.harness.common.rails import mode_context_rail as rail_module
from jiuwenswarm.agents.harness.common.rails.mode_context_rail import ModeContextRail
from jiuwenswarm.server.runtime.session import context_snapshot as snapshots
from jiuwenswarm.server.runtime.session import mode_context
from jiuwenswarm.server.runtime.session import session_history
from jiuwenswarm.server.runtime.session import session_metadata
from jiuwenswarm.server.runtime.session.history_replay import HistoryReplayError

SID = "web_mode_context"
HISTORY = Path("history.jsonl")


def user(identity, text="prompt", **metadata):
    return UserMessage(content=text, metadata={"context_message_id": identity, **metadata})


def answer(identity, text="answer", **fields):
    metadata = {"context_message_id": identity, **fields.pop("metadata", {})}
    return AssistantMessage(content=text, metadata=metadata, **fields)


def call(identity, call_id):
    return answer(identity, "", tool_calls=[{"id": call_id, "type": "function", "name": "bash", "arguments": "{}"}])


def result(identity, call_id):
    return ToolMessage(content="done", tool_call_id=call_id, metadata={"context_message_id": identity})


def ids(messages):
    return [mode_context.message_id(message) for message in messages]


def test_select_takes_the_whole_list_on_the_first_handover():
    theirs = [user("a1"), answer("a2")]
    assert ids(mode_context.select_new_messages(theirs, known_ids=set(), marker=None)) == ["a1", "a2"]


def test_select_takes_what_follows_the_marker_on_a_later_handover():
    theirs = [user("a1"), answer("a2"), user("a3"), answer("a4")]
    assert ids(mode_context.select_new_messages(theirs, known_ids=set(), marker="a2")) == ["a3", "a4"]


def test_select_finds_nothing_new_when_the_marker_is_the_last_message():
    theirs = [user("a1"), answer("a2")]
    assert mode_context.select_new_messages(theirs, known_ids=set(), marker="a2") == []
    assert mode_context.select_new_messages(theirs, known_ids={"a1", "a2"}, marker=None) == []


def test_select_stops_at_the_last_message_this_list_holds():
    # The other list holds this mode's own turns (same ids), then its new ones.
    theirs = [user("t1"), answer("t2"), user("a1"), answer("a2"), user("t3"), answer("t4")]
    assert ids(mode_context.select_new_messages(theirs, known_ids={"a1", "a2"}, marker=None)) == ["t3", "t4"]


def test_select_uses_the_marker_after_this_list_was_compacted():
    # Compaction replaced the copies, so no id of the other list is left here.
    theirs = [user("t1"), answer("t2"), user("t3"), answer("t4")]
    fresh = mode_context.select_new_messages(theirs, known_ids={"summary"}, marker="t2")
    assert ids(fresh) == ["t3", "t4"]


def test_copy_keeps_turns_and_leaves_out_notes_and_own_turns():
    note = user("n1", "<system-reminder>", _openjiuwen_prompt_attachment_history=True)
    own = user("a1", **{mode_context.ORIGIN_KEY: "agent"})
    messages = [SystemMessage(content="system"), note, own, user("t1"), call("t2", "c1"), result("t3", "c1"),
                answer("t4")]
    copies = mode_context.copy_turns(messages, own_mode="agent", other_mode="team")
    assert ids(copies) == ["t1", "t2", "t3", "t4"]
    assert [copy.role for copy in copies] == ["user", "assistant", "tool", "assistant"]
    assert all(copy.metadata[mode_context.ORIGIN_KEY] == "team" for copy in copies)
    assert copies[1].tool_calls[0].id == "c1" and copies[2].tool_call_id == "c1"


def test_copy_clears_usage_and_provider_fields_and_local_bookkeeping():
    source = answer(
        "t1", usage_metadata={"input_tokens": 9}, response_id="r1", provider_metadata={"k": "v"},
        reasoning_content="thought", metadata={"jiuwenswarm_request_ids": ["req"], "context_usage_stale": True},
    )
    copy = mode_context.copy_turns([source], own_mode="agent", other_mode="team")[0]
    assert copy.usage_metadata is None and copy.response_id is None and copy.provider_metadata == {}
    assert copy.reasoning_content == "thought" and copy.content == "answer"
    assert copy.metadata == {"context_message_id": "t1", mode_context.ORIGIN_KEY: "team"}
    assert source.usage_metadata is not None and "jiuwenswarm_request_ids" in source.metadata


def test_copy_keeps_the_origin_of_a_turn_copied_before():
    relayed = user("x1", **{mode_context.ORIGIN_KEY: "team"})
    copy = mode_context.copy_turns([relayed], own_mode="agent", other_mode="team")[0]
    assert copy.metadata[mode_context.ORIGIN_KEY] == "team"


def test_copy_drops_a_tool_call_without_all_results_and_orphan_results():
    two = answer("t3", "", tool_calls=[
        {"id": "c2", "type": "function", "name": "bash", "arguments": "{}"},
        {"id": "c3", "type": "function", "name": "bash", "arguments": "{}"},
    ])
    messages = [result("t0", "c0"), user("t1"), call("t2", "c1"), result("t2r", "c1"), two, result("t4", "c2"),
                call("t5", "c4")]
    copies = mode_context.copy_turns(messages, own_mode="agent", other_mode="team")
    assert ids(copies) == ["t1", "t2", "t2r"]


def test_read_state_accepts_only_its_own_shape():
    assert mode_context.read_state({"revision": 3, "marker": "m"}) == (3, "m")
    assert mode_context.read_state({"revision": True, "marker": ""}) == (None, None)
    assert mode_context.read_state("x") == (None, None)


def test_team_prompt_request_ids_reads_team_prompts_from_the_boundary(tmp_path):
    rows = [
        {"role": "user", "request_id": "agent-1", "mode": "agent.work.normal", "content": "a"},
        {"role": "user", "request_id": "team-1", "mode": "team.work.normal", "content": "b"},
        {"role": "leader", "request_id": "team-1", "mode": "team.work.normal", "event_type": "chat.final"},
        {"role": "user", "request_id": "team-2", "mode": "team.work.normal", "content": "c"},
        {"role": "user", "request_id": "agent-2", "mode": "agent.work.normal", "content": "d"},
    ]
    lines = [json.dumps(row).encode() + b"\n" for row in rows]
    path = tmp_path / "history.jsonl"
    path.write_bytes(b"".join(lines))
    second = len(lines[0])
    fourth = second + len(lines[1]) + len(lines[2])
    assert mode_context.team_prompt_rows(path, SID, 0) == {"team-1": second, "team-2": fourth}
    assert mode_context.team_prompt_rows(path, SID, second + len(lines[1])) == {"team-2": fourth}
    assert mode_context.team_prompt_rows(path, SID, path.stat().st_size) == {}
    assert mode_context.team_prompt_rows(tmp_path / "missing.jsonl", SID, 0) == {}


def test_drop_restored_prompts_removes_only_the_named_requests():
    bare_team = user("b1", jiuwenswarm_request_ids=["team-1"])
    bare_agent = user("b2", jiuwenswarm_request_ids=["agent-1"])
    kept = mode_context.drop_restored_prompts([user("a1"), bare_team, bare_agent, answer("a2")], {"team-1"})
    assert ids(kept) == ["a1", "b2", "a2"]


def test_cover_team_prompts_adds_to_the_consumed_requests():
    context = SimpleNamespace(history_recovery_covered={"agent-1"})
    assert mode_context.cover_team_prompts(context, {"team-1", "agent-1"}) == 1
    assert context.history_recovery_covered == {"agent-1", "team-1"}
    assert mode_context.cover_team_prompts(context, {"team-1"}) == 0


class FakeSession:
    def __init__(self, state=None):
        self.values = {mode_context.STATE_KEY: state} if state else {}

    def get_session_id(self):
        return SID

    def get_state(self, key):
        return self.values.get(key)

    def update_state(self, values):
        self.values.update(values)


class FakeContext:
    def __init__(self, messages=()):
        self.messages = list(messages)
        self.history_recovery_covered = set()

    def get_messages(self):
        return list(self.messages)

    def set_messages(self, messages):
        self.messages = list(messages)

    async def add_messages(self, messages):
        self.messages.extend(messages)
        return messages


def make_ctx(messages=(), *, state=None, source="query", parts=("new prompt",)):
    return SimpleNamespace(inputs=SimpleNamespace(source=source, parts=list(parts)),
                           session=FakeSession(state), context=FakeContext(messages))


@pytest.fixture
def handover(monkeypatch):
    """Wire the hook to a fake other executor; returns the knobs and the calls made."""
    knobs = SimpleNamespace(revision=1, theirs=[], snapshot_error=None, loads=[], team_prompts={}, scans=[],
                            boundary=0)

    async def load(session_id, agent_id):
        knobs.loads.append(agent_id)
        if knobs.snapshot_error is not None:
            raise knobs.snapshot_error
        if knobs.theirs is None:
            return None
        return SimpleNamespace(contexts={"default_context_id": {"messages": list(knobs.theirs)}})

    async def agent_id():
        return "agent-card"

    async def leader_id(session_id, team_name):
        return f"{team_name}_leader" if team_name else None

    def rows(path, session_id, start):
        knobs.scans.append(start)
        return {rid: offset for rid, offset in knobs.team_prompts.items() if offset >= start}

    monkeypatch.setattr(session_metadata, "get_session_metadata", lambda session_id: (
        {"team_name": "team"} if knobs.revision is None else {"mode_revision": knobs.revision, "team_name": "team"}))
    monkeypatch.setattr(snapshots, "load_agent_snapshot", load)
    monkeypatch.setattr(rail_module, "_agent_card_id", agent_id)
    monkeypatch.setattr(rail_module, "_leader_card_id", leader_id)
    monkeypatch.setattr(mode_context, "team_prompt_rows", rows)
    monkeypatch.setattr(session_history, "get_read_history_path", lambda session_id: HISTORY)
    return knobs


async def test_hook_copies_the_agent_turns_in_front_of_the_leaders_first_prompt(handover):
    handover.theirs = [user("a1"), call("a2", "c1"), result("a3", "c1"), answer("a4")]
    ctx = make_ctx()
    await ModeContextRail("team").on_user_message(ctx)
    assert handover.loads == ["agent-card"]
    assert ids(ctx.context.messages) == ["a1", "a2", "a3", "a4"]
    assert ctx.session.values[mode_context.STATE_KEY] == {"revision": 1, "marker": "a4"}
    assert ctx.inputs.parts == ["new prompt"]


async def test_hook_does_nothing_on_a_second_prompt_in_the_same_mode(handover):
    handover.theirs = [user("a1"), answer("a2")]
    ctx = make_ctx()
    hook = ModeContextRail("team")
    await hook.on_user_message(ctx)
    await hook.on_user_message(ctx)
    assert handover.loads == ["agent-card"] and ids(ctx.context.messages) == ["a1", "a2"]


async def test_hook_copies_only_the_new_turns_after_the_next_switch(handover):
    # The Agent's list: its turns, the leader's turns it copied, then its new turn.
    handover.revision = 3
    handover.theirs = [user("a1"), answer("a2"), user("t1", **{mode_context.ORIGIN_KEY: "team"}),
                       user("a3"), answer("a4")]
    ctx = make_ctx([user("summary")], state={"revision": 1, "marker": "a2"})
    await ModeContextRail("team").on_user_message(ctx)
    assert ids(ctx.context.messages) == ["summary", "a3", "a4"]
    assert ctx.session.values[mode_context.STATE_KEY] == {"revision": 3, "marker": "a4"}


async def test_agent_hook_reads_the_leader_and_covers_the_team_prompts(handover):
    handover.revision = 2
    handover.theirs = [user("a1", **{mode_context.ORIGIN_KEY: "agent"}), user("t1"), answer("t2")]
    handover.team_prompts = {"team-old": 10, "team-req": 60}
    ctx = make_ctx([user("a1")])
    ctx.context.history_recovery_cursor = SimpleNamespace(path=HISTORY, offset=50)
    await ModeContextRail("agent").on_user_message(ctx)
    assert handover.loads == ["team_leader"] and handover.scans == [50]
    assert ids(ctx.context.messages) == ["a1", "t1", "t2"]
    assert ctx.context.history_recovery_covered == {"team-req"}


async def test_agent_hook_replaces_the_prompts_a_restore_appended(handover):
    # Rebuilt from disk after the Team ran: the restore appended the Team prompt bare.
    handover.revision = 2
    handover.theirs = [user("a1", **{mode_context.ORIGIN_KEY: "agent"}), user("t1"), answer("t2")]
    handover.team_prompts = {"team-req": 40}
    bare = user("b1", "team prompt", jiuwenswarm_request_ids=["team-req"])
    ctx = make_ctx([user("a1"), bare])
    ctx.context.history_recovery_cursor = SimpleNamespace(path=HISTORY, offset=90)
    await ModeContextRail("agent").on_user_message(ctx)
    assert handover.scans == [0]
    assert ids(ctx.context.messages) == ["a1", "t1", "t2"]
    assert ctx.context.history_recovery_covered == set()


async def test_agent_hook_keeps_restored_prompts_when_the_leader_snapshot_is_missing(handover):
    handover.revision, handover.theirs = 2, None
    handover.team_prompts = {"team-req": 40}
    ctx = make_ctx([user("a1"), user("b1", jiuwenswarm_request_ids=["team-req"])])
    await ModeContextRail("agent").on_user_message(ctx)
    assert ids(ctx.context.messages) == ["a1", "b1"] and handover.scans == []


@pytest.mark.parametrize("source, parts", [("steering", ["x"]), ("resume", ["x"]), ("query", [])])
async def test_hook_acts_on_a_new_prompt_only(handover, source, parts):
    handover.theirs = [user("a1")]
    ctx = make_ctx(source=source, parts=parts)
    await ModeContextRail("team").on_user_message(ctx)
    assert handover.loads == [] and ctx.context.messages == [] and ctx.session.values == {}


async def test_hook_leaves_a_session_that_never_switched_alone(handover):
    handover.revision = None
    ctx = make_ctx()
    await ModeContextRail("team").on_user_message(ctx)
    assert handover.loads == [] and ctx.session.values == {}


async def test_hook_records_the_revision_when_the_other_mode_has_no_snapshot(handover):
    handover.theirs = None
    ctx = make_ctx()
    hook = ModeContextRail("team")
    await hook.on_user_message(ctx)
    await hook.on_user_message(ctx)
    assert handover.loads == ["agent-card"] and ctx.context.messages == []
    assert ctx.session.values[mode_context.STATE_KEY] == {"revision": 1, "marker": None}


@pytest.mark.parametrize("error", [HistoryReplayError("missing snapshot file"), ValueError("unreadable state")])
async def test_hook_failure_leaves_the_prompt_alone_and_retries_next_time(handover, error, caplog):
    handover.snapshot_error = error
    ctx = make_ctx()
    hook = ModeContextRail("team")
    await hook.on_user_message(ctx)
    assert ctx.context.messages == [] and ctx.session.values == {} and ctx.inputs.parts == ["new prompt"]
    assert "handover failed" in caplog.text
    handover.snapshot_error, handover.theirs = None, [user("a1")]
    await hook.on_user_message(ctx)
    assert ids(ctx.context.messages) == ["a1"]


async def test_load_agent_snapshot_without_a_reference_returns_none(monkeypatch):
    from jiuwenswarm.server.runtime.agent_adapter import team_permission_recovery as recovery

    async def no_state(session_id, agent_id, **kwargs):
        assert kwargs == {"allow_memory": True, "readonly": True}
        return {}

    monkeypatch.setattr(recovery, "_read_member_state", no_state)
    assert await snapshots.load_agent_snapshot(SID, "agent-card") is None


async def test_load_agent_snapshot_with_a_missing_file_fails(monkeypatch, tmp_path):
    from jiuwenswarm.server.runtime.agent_adapter import team_permission_recovery as recovery

    async def state(session_id, agent_id, **kwargs):
        return {snapshots.SNAPSHOT_KEY: {"version": 1, "file": "0" * 16 + "-" + "1" * 32 + ".json",
                                         "sha256": "0" * 64, "bytes": 10}}

    monkeypatch.setattr(recovery, "_read_member_state", state)
    monkeypatch.setattr(snapshots, "get_agent_sessions_dir", lambda: tmp_path)
    with pytest.raises(HistoryReplayError):
        await snapshots.load_agent_snapshot(SID, "agent-card")
