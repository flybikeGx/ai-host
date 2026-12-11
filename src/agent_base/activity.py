"""Read-only project-activity aggregation for the dashboard's activity section.

Only aggregates counters already stored locally (page views, conversations/turns,
run tokens, feedback, users); it never triggers a task or model call. ``days`` is
limited to the three supported windows so a caller cannot force an unbounded scan.
"""
from __future__ import annotations

import time
from collections import defaultdict

DAY = 86400
WINDOWS = (7, 30, 90)
# Runs that back a conversation turn are counted once via conversation_turns;
# this filter keeps business/background runs disjoint from chat activity.
BUSINESS = "NOT EXISTS (SELECT 1 FROM conversation_turns ct WHERE ct.run_id = runs.id)"


def _clamp_days(days) -> int:
    return days if days in WINDOWS else 30


def activity_snapshot(store, control_store, *, days=30) -> dict:
    days = _clamp_days(days)
    now = time.time()
    window_start = now - days * DAY
    now_day = int(now / DAY)

    summary: dict = {}
    trend_by_day = defaultdict(lambda: {"turns": 0, "active_users": 0, "tokens": 0, "visits": 0, "visitors": 0})

    with store.connection() as conn:
        conn.execute("BEGIN")
        summary["visits"] = conn.execute("SELECT count(*) FROM page_views WHERE at>=?", (window_start,)).fetchone()[0]
        summary["visitors"] = conn.execute(
            "SELECT count(DISTINCT visitor_id) FROM page_views WHERE at>=? AND visitor_id!=''", (window_start,)).fetchone()[0]
        summary["active_users"] = conn.execute(
            "SELECT count(DISTINCT owner_user_id) FROM conversations WHERE updated>=? AND owner_user_id IS NOT NULL",
            (window_start,)).fetchone()[0]
        summary["conversations"] = conn.execute("SELECT count(*) FROM conversations WHERE created>=?", (window_start,)).fetchone()[0]
        summary["conversations_total"] = conn.execute("SELECT count(*) FROM conversations").fetchone()[0]
        summary["turns"] = conn.execute("SELECT count(*) FROM conversation_turns WHERE created>=?", (window_start,)).fetchone()[0]
        summary["turns_total"] = conn.execute("SELECT count(*) FROM conversation_turns").fetchone()[0]

        turn_tokens = conn.execute(
            "SELECT COALESCE(sum(input_tokens),0),COALESCE(sum(output_tokens),0),COALESCE(sum(total_tokens),0)"
            " FROM conversation_turns WHERE created>=?", (window_start,)).fetchone()
        run_tokens = conn.execute(
            "SELECT COALESCE(sum(input_tokens),0),COALESCE(sum(output_tokens),0),COALESCE(sum(total_tokens),0)"
            f" FROM runs WHERE total_tokens IS NOT NULL AND COALESCE(finished_at,updated)>=? AND {BUSINESS}",
            (window_start,)).fetchone()
        summary["input_tokens"] = turn_tokens[0] + run_tokens[0]
        summary["output_tokens"] = turn_tokens[1] + run_tokens[1]
        summary["tokens"] = turn_tokens[2] + run_tokens[2]

        summary["feedback"] = conn.execute("SELECT count(*) FROM feedback WHERE created>=?", (window_start,)).fetchone()[0]
        summary["feedback_total"] = conn.execute("SELECT count(*) FROM feedback").fetchone()[0]
        summary["runs"] = conn.execute(
            f"SELECT count(*) FROM runs WHERE created>=? AND {BUSINESS}", (window_start,)).fetchone()[0]
        summary["runs_total"] = conn.execute(f"SELECT count(*) FROM runs WHERE {BUSINESS}").fetchone()[0]
        summary["runs_succeeded"] = conn.execute(
            f"SELECT count(*) FROM runs WHERE status='succeeded' AND COALESCE(finished_at,updated)>=? AND {BUSINESS}",
            (window_start,)).fetchone()[0]
        summary["installed_agents"] = conn.execute(
            "SELECT count(DISTINCT repo_id) FROM repo_installations WHERE status='ready'").fetchone()[0]
        summary["schedules"] = conn.execute("SELECT count(*) FROM works WHERE enabled=1").fetchone()[0]

        # Daily trend buckets: chat activity, business-run tokens and page views.
        for day, turns, users, tokens in conn.execute(
            "SELECT CAST(t.created/86400 AS INTEGER), count(*), count(DISTINCT c.owner_user_id),"
            " COALESCE(sum(t.total_tokens),0) FROM conversation_turns t JOIN conversations c ON c.id=t.conversation_id"
            " WHERE t.created>=? GROUP BY 1", (window_start,)).fetchall():
            bucket = trend_by_day[day]
            bucket["turns"] = turns
            bucket["active_users"] = users
            bucket["tokens"] += tokens
        for day, tokens in conn.execute(
            "SELECT CAST(COALESCE(finished_at,updated)/86400 AS INTEGER), COALESCE(sum(total_tokens),0)"
            f" FROM runs WHERE total_tokens IS NOT NULL AND COALESCE(finished_at,updated)>=? AND {BUSINESS} GROUP BY 1",
            (window_start,)).fetchall():
            trend_by_day[day]["tokens"] += tokens
        for day, visits in conn.execute(
            "SELECT CAST(at/86400 AS INTEGER), count(*) FROM page_views WHERE at>=? GROUP BY 1", (window_start,)).fetchall():
            trend_by_day[day]["visits"] = visits
        for day, visitors in conn.execute(
            "SELECT CAST(at/86400 AS INTEGER), count(DISTINCT visitor_id) FROM page_views"
            " WHERE at>=? AND visitor_id!='' GROUP BY 1", (window_start,)).fetchall():
            trend_by_day[day]["visitors"] = visitors

    with control_store.connection() as conn:
        summary["users_total"] = conn.execute("SELECT count(*) FROM users").fetchone()[0]
        summary["users_new"] = conn.execute("SELECT count(*) FROM users WHERE created>=?", (window_start,)).fetchone()[0]

    trend = []
    for day in range(now_day - days + 1, now_day + 1):
        bucket = trend_by_day.get(day, {})
        trend.append({"ts": day * DAY, "turns": bucket.get("turns", 0), "active_users": bucket.get("active_users", 0),
                      "tokens": bucket.get("tokens", 0), "visits": bucket.get("visits", 0),
                      "visitors": bucket.get("visitors", 0)})

    return {"days": days, "window_start": window_start, "summary": summary, "trend": trend}
