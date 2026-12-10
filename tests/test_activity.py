import time

from agent_base.activity import activity_snapshot, _clamp_days
from agent_base.engines import _usage_fields, parse_dsh_output
from agent_base.governance.store import ControlStore
from agent_base.store import Store


def test_clamp_days():
    assert _clamp_days(7) == 7
    assert _clamp_days(30) == 30
    assert _clamp_days(90) == 90
    assert _clamp_days(45) == 30
    assert _clamp_days(0) == 30


def test_usage_fields_normalization():
    assert _usage_fields({"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}) == {
        "input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    assert _usage_fields({"input_tokens": 10, "output_tokens": 5}) == {
        "input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    assert _usage_fields({"inputTokens": 20, "outputTokens": 8, "cacheReadTokens": 4}) == {
        "input_tokens": 24, "output_tokens": 8, "total_tokens": 32}
    assert _usage_fields("nope") is None
    assert _usage_fields({"unknown": 1}) is None


def test_parse_dsh_usage_final(tmp_path):
    file = tmp_path / "events.jsonl"
    file.write_text('{"type":"session","sessionId":"s"}\n'
                    '{"type":"final","text":"ok","usage":{"inputTokens":10,"outputTokens":5,"totalTokens":15}}\n')
    assert parse_dsh_output(file)["usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def test_parse_dsh_usage_event(tmp_path):
    file = tmp_path / "events.jsonl"
    file.write_text('{"type":"session","sessionId":"s"}\n'
                    '{"type":"usage","inputTokens":20,"outputTokens":8,"cacheReadTokens":4}\n'
                    '{"type":"final","text":"ok"}\n')
    assert parse_dsh_output(file)["usage"] == {"input_tokens": 24, "output_tokens": 8, "total_tokens": 32}


def test_parse_dsh_usage_chunk(tmp_path):
    file = tmp_path / "events.jsonl"
    file.write_text('{"type":"session","sessionId":"s"}\n'
                    '{"type":"assistant/chunk","chunk":{"type":"usage","inputTokens":7,"outputTokens":3}}\n'
                    '{"type":"final","text":"ok"}\n')
    assert parse_dsh_output(file)["usage"] == {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}


def test_parse_dsh_no_usage(tmp_path):
    file = tmp_path / "events.jsonl"
    file.write_text('{"type":"session","sessionId":"s"}\n{"type":"final","text":"ok"}\n')
    assert parse_dsh_output(file)["usage"] is None


def test_activity_snapshot(config):
    store = Store(config.data)
    control = ControlStore(config.data)
    # create_app runs migrate_chat at startup; a bare Store has no ownership columns.
    with store.connection() as conn:
        for column in ("owner_user_id", "domain_id"):
            if column not in {r["name"] for r in conn.execute("PRAGMA table_info(conversations)")}:
                conn.execute(f"ALTER TABLE conversations ADD COLUMN {column} TEXT")
    now = time.time()
    with control.connection() as conn:
        conn.execute("INSERT INTO users(id,username,created,updated) VALUES(?,?,?,?)", ("u1", "alice", now, now))

    with store.connection() as conn:
        def conversation(cid, owner, created, updated):
            conn.execute("INSERT INTO conversations(id,title,target,spec,created,updated,owner_user_id,domain_id)"
                         " VALUES(?,?,?,?,?,?,?,?)", (cid, "t", "admin", "{}", created, updated, owner, "d1"))
        conversation("c1", "u1", now - 100, now - 50)
        conversation("c2", "u2", now - 10, now - 5)
        conversation("c3", "u3", now - 40 * 86400, now - 40 * 86400)  # outside 30-day window
        def turn(tid, cid, created, total, input_tokens, output_tokens):
            conn.execute("INSERT INTO conversation_turns(id,conversation_id,client_key,user_text,status,created,updated,root,total_tokens,input_tokens,output_tokens)"
                         " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (tid, cid, "k-" + tid, "hi", "succeeded", created, created, "/tmp", total, input_tokens, output_tokens))
        turn("t1", "c1", now - 1000, 100, 60, 40)
        turn("t2", "c1", now - 500, 50, 30, 20)
        turn("t3", "c2", now - 100, 30, 20, 10)
        conn.execute("INSERT INTO runs(id,status,created,updated,spec,root,finished_at,total_tokens,input_tokens,output_tokens)"
                     " VALUES(?,?,?,?,?,?,?,?,?,?)",
                     ("r1", "succeeded", now - 200, now - 100, "{}", "/tmp", now - 100, 200, 120, 80))
        conn.execute("INSERT INTO feedback(id,text,created) VALUES(?,?,?)", ("f1", "great", now - 10))

    store.record_page_view(path="/dashboard", visitor_id="v1", user_id="u1")
    store.record_page_view(path="/chat", visitor_id="v1", user_id="u1")
    store.record_page_view(path="/chat", visitor_id="v2", user_id="u2")
    store.record_page_view(path="/chat", visitor_id="v2", user_id="u2")
    store.record_page_view(path="/dashboard", visitor_id="v2", user_id="u2")

    result = activity_snapshot(store, control, days=30)
    summary = result["summary"]
    assert summary["visits"] == 5
    assert summary["visitors"] == 2
    assert summary["active_users"] == 2
    assert summary["conversations"] == 2
    assert summary["conversations_total"] == 3
    assert summary["turns"] == 3
    assert summary["tokens"] == 380
    assert summary["input_tokens"] == 230
    assert summary["output_tokens"] == 150
    assert summary["feedback"] == 1
    assert summary["runs"] == 1
    assert summary["runs_total"] == 1
    assert summary["runs_succeeded"] == 1
    assert summary["users_total"] == 1
    assert summary["users_new"] == 1
    assert len(result["trend"]) == 30
    assert sum(day["turns"] for day in result["trend"]) == 3
    assert sum(day["tokens"] for day in result["trend"]) == 380
    assert sum(day["visits"] for day in result["trend"]) == 5
    assert sum(day["visitors"] for day in result["trend"]) == 2
