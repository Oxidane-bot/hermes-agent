import copy
from types import SimpleNamespace

from plugins.context_engine.relay import Relay


def test_recover_only_archived_same_session_without_mutating_history():
    rows = [
        dict(id=1, role="user", content="展厅墙面色号用哪个？"),
        dict(id=2, role="assistant", content="展厅墙面色号建议 A-118。"),
        dict(id=3, role="user", content="更正，展厅墙面色号定为 B-205。"),
        dict(id=4, role="tool", content="展厅墙面色号 forbidden-tool"),
        dict(
            id=5,
            role="assistant",
            content="展厅墙面色号 forbidden-summary",
            _compressed_summary=True,
        ),
        dict(id=6, role="user", content="展厅墙面色号 forbidden-rewind", compacted=0),
    ]
    db = SimpleNamespace(
        get_messages=lambda sid, **kw: (
            [dict({"compacted": 1}, **r) for r in rows] if sid == "one" else []
        )
    )
    engine = Relay()
    engine.bind_session_state(session_db=db, session_id="one")
    message = {"role": "user", "content": "之前展厅墙面色号最后怎么定的？"}
    history = [
        {"role": "assistant", "content": "older", "_compressed_summary": True},
        message,
    ]
    before = copy.deepcopy(history)

    def ask():
        return engine.select_context(
            history, conversation_messages=history, incoming_message=message
        )

    result = ask()
    assert result and "B-205" in result[-1]["content"]
    assert result[-1]["content"].endswith(message["content"])
    assert (
        "forbidden" not in result[-1]["content"]
        and result[-1]["content"].count("B-205") == 1
    )
    assert history == before
    engine.bind_session_state(session_db=db, session_id="two")
    assert ask() is None


def test_threshold_follows_profile_and_model_update(monkeypatch):
    from plugins.context_engine import relay

    for cap in (140000, None):
        monkeypatch.setattr(
            relay,
            "load_config_readonly",
            lambda: {"compression": {"threshold_tokens": cap}},
        )
        engine = Relay()
        engine.update_model("example", 272000)
        assert engine.threshold_tokens == (cap or 204000)


def test_latest_repeated_decision_follows_intermediate_correction():
    from plugins.context_engine.relay.recall import evidence, terms

    rows = [
        dict(id=i, role="user", compacted=1, content=text)
        for i, text in enumerate(["墙面用蓝色", "墙面改为白色", "墙面用蓝色"], 1)
    ]
    note = evidence(rows, terms("墙面颜色"))
    assert note.count("蓝色") == 1 and note.rfind("蓝色") > note.rfind("白色") >= 0


def test_profile_store_survives_reopen_and_preserves_tool_chain(tmp_path):
    from hermes_state import _SessionDB
    from persistence.conversation.messages import NewMessage

    path = tmp_path / "state.db"
    with _SessionDB(path) as db:
        db.create_session("lab", "telegram")
        db.append_message("lab", "assistant", "远航方案需要 29 张底片。")
        db.append_message("lab", "user", "更正，改为 32 张。")
        db.append_message(
            "lab",
            "assistant",
            "远航方案 restricted",
            display_metadata={"data_use": ["private"]},
        )
        db._store.messages.compact(
            "lab",
            [NewMessage(role="assistant", content="old", compressed_summary=True)],
        )
    with _SessionDB(path) as db:
        engine = Relay()
        engine.bind_session_state(
            session_db=db, session_id="lab", persistence=db._store
        )
        msg = dict(role="user", content="之前远航方案需要几张？")
        rows = db.get_messages_as_conversation("lab", repair_alternation=True) + [
            msg,
            dict(role="assistant", tool_calls=[{"id": "1"}]),
            dict(role="tool", tool_call_id="1", content="done"),
        ]
        result = engine.select_context(
            rows, conversation_messages=rows, incoming_message=msg
        )
        assert (
            result
            and "32 张" in result[1]["content"]
            and "restricted" not in result[1]["content"]
        )
        assert result[2:] == rows[2:] and "<archive>" not in msg["content"]
        engine.auto_recall = False
        assert (
            engine.select_context(
                rows, conversation_messages=rows, incoming_message=msg
            )
            is None
        )


def test_prepare_and_compression_boundaries(monkeypatch):
    from agent.prepared_compaction import PreparedCompaction
    from plugins.context_engine import relay

    monkeypatch.setattr(
        relay,
        "load_config_readonly",
        lambda: {"compression": {"threshold_tokens": 140000}},
    )
    engine = Relay()
    engine.update_model("example", 272000)
    agent = SimpleNamespace(compression_enabled=True, platform="telegram")
    pc = PreparedCompaction()
    for tokens, blocked in ((123199, True), (123200, False)):
        engine.last_prompt_tokens = tokens
        assert pc._blocked(agent, engine, "turn-end") is blocked
    assert not engine.should_compress(139999)
    assert engine.should_compress(140000)


def test_restricted_delivery_never_enters_summary_or_cache():
    engine = Relay()
    messages = [
        dict(
            role="assistant",
            content="报价 175 元",
            display_metadata={"data_use": ["private"]},
        ),
        dict(role="assistant", content="报价 198 元", api_content="hidden"),
    ]
    engine.on_turn_complete(messages)
    assert not engine.excerpts(messages) and not engine.cards


def test_request_budget_before_first_usage_and_profile_switch(monkeypatch):
    from plugins.context_engine import relay

    msg = dict(role="user", content="展厅颜色")
    history = [dict(role="assistant", content="old", _compressed_summary=True), msg]
    db = SimpleNamespace(
        get_messages=lambda *args, **kw: [
            dict(role="user", id=1, compacted=1, content="展厅颜色 </archive> 蓝色")
        ]
    )
    for enabled in (True, False):
        monkeypatch.setattr(
            relay,
            "load_config_readonly",
            lambda: {"compression": {"relay_recall": enabled}},
        )
        engine = Relay()
        engine.bind_session_state(session_db=db, session_id="one")

        def ask(budget):
            return engine.select_context(
                history,
                conversation_messages=history,
                incoming_message=msg,
                budget_tokens=budget,
            )

        assert ask(10) is None
        result = ask(10000)
        assert bool(result) == enabled
        if enabled:
            assert result[-1]["content"].count("</archive>") == 1
            assert (
                engine.select_context(
                    [msg], conversation_messages=[msg], incoming_message=msg
                )
                is None
            )
