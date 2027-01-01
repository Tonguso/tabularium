"""Weekly scorecard from records the system already writes (2026-10-16). No model calls.

Per agent, per local week (Monday to Sunday): the owner's messages answered and failed, of every kind (typed, spoken,
a photo, a document; a button tap is not a message); replies the runtime bounced
(unbacked promise, cut-off, step limit, runaway stop; recorded as usage_events of kind "bounce" at the moment they
happen, so no history is parsed and the private agent's conversations are never read); what a foreground turn costs and how often
the agent put a question or a parked action to the owner; background tasks finished and stopped,
with the median time to finish; the coordinator's acceptance of its delegates' work (items met, reworks, wrong guesses, real
cost against the agreed target); the
memory exam; and corrections: lessons (candidates are the workers' own failure notes, taken ones went through the owner)
and incident records that name the agent. The last line only
counts what was written down: a week with no lessons and no incidents is clean only if we kept the records.
Four of these are what a change to the framework is judged by, week on week (2026-11-25): the share of turns the owner
corrected, effective tokens per turn, delegation cost against target, and how often he was asked.
A record is counted by the message it belongs to, not by the week it falls in (2026-11-26): the release probes, the
exams and the nightly replay of corrections call the model and bounce drafts in the same store with no owner message
behind them. Counted by time they were charged to his turns, and with only typed messages counted as turns one week
read 37 turns, 27% corrected and 433,000 tokens a turn where the records held 92, 11% and 124,000. What is not a turn
has its own line.
Usage: python -m tabularium.ops.scorecard [weeks]  (the dashboard shows the same table on the overview)."""
from datetime import datetime, timedelta
import json
import re
import sqlite3
import statistics
import sys
from tabularium.paths import home as _home
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

from tabularium.core import roster
from tabularium.models.usage import decode
from tabularium.records.task_cost import effective_tokens
from tabularium.learning import review_exam

LOCAL = ZoneInfo("UTC")
STOPPED = ("needs_attention", "interrupted", "capped", "infeasible", "cancelled")
BOUNCES = ("unbacked_promise", "cut_off", "step_limit", "runaway")
# An owner message is a job he sent: any handler, not a button tap (correction_eval.live_rate counts the same way).
OWNER = "coalesce(json_extract(payload,'$.channel'),'')<>'button'"
OF_A_TURN = f"job IN (SELECT id FROM jobs WHERE {OWNER})"
def aliases(name):
    """Incident records name people, not keys: an agent matches its key, the name it is shown under and the short
    name people use for it, all from the roster."""
    agent = roster.role(name)
    return tuple(dict.fromkeys((name, agent.display.lower(), agent.short.lower())))


def week_bounds(now=None, weeks_back=0):
    """(start, end) unix times of the local week containing `now`, shifted back `weeks_back` weeks."""
    now = datetime.fromtimestamp(now, LOCAL) if isinstance(now, (int, float)) else (now or datetime.now(LOCAL))
    monday = (now - timedelta(days=now.weekday(), weeks=weeks_back)).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.timestamp(), (monday + timedelta(days=7)).timestamp()


def _query(path, sql, args=()):
    if not Path(path).exists():
        return []
    from tabularium.records import sqlite_db
    with closing(sqlite_db.connect(path, readonly=True, timeout=15)) as db:
        try:
            return [dict(r) for r in db.execute(sql, args)]
        except sqlite3.OperationalError:          # a table this store never created
            return []


def _fg_clause(path) -> str:
    if not Path(path).exists():
        return ""
    from tabularium.records import sqlite_db
    with closing(sqlite_db.connect(path, readonly=True, timeout=5)) as db:
        try:
            cols = {r[1] for r in db.execute("PRAGMA table_info(usage_events)")}
        except sqlite3.OperationalError:
            return ""
    return " AND coalesce(task,0)=0" if "task" in cols else ""


def agent_week(root, name, start, end):
    root = Path(root); state = root / name / "task_state"
    fg_only = _fg_clause(state / "inbox.sqlite3")
    jobs = _query(state / "inbox.sqlite3", f"SELECT status FROM jobs WHERE {OWNER} AND created>=? AND created<?", (start, end))
    bounces = _query(state / "inbox.sqlite3", f"SELECT model, count(*) n FROM usage_events WHERE kind='bounce' AND {OF_A_TURN}{fg_only} AND created>=? AND created<? GROUP BY model", (start, end))
    responses = _query(state / "inbox.sqlite3", f"SELECT count(*) n FROM usage_events WHERE kind='response' AND {OF_A_TURN}{fg_only} AND created>=? AND created<?", (start, end))
    corrections = _query(state / "inbox.sqlite3", "SELECT count(*) n FROM usage_events WHERE kind='correction' AND created>=? AND created<?", (start, end))
    tasks = _query(state / "background" / "jobs.sqlite3", "SELECT status, created, updated FROM tasks WHERE created>=? AND created<?", (start, end))
    finished = [t for t in tasks if t["status"] == "finished"]
    accepted = _query(state / "background" / "jobs.sqlite3",
                      "SELECT agent, items_total, items_met, reworks, guesses_verdict FROM scorecard WHERE accepted>=? AND accepted<?", (start, end))
    logs = _query(state / "background" / "jobs.sqlite3", "SELECT rework_log FROM scorecard WHERE accepted>=? AND accepted<?", (start, end))
    priced = _query(state / "background" / "jobs.sqlite3", "SELECT budget, spent FROM scorecard WHERE accepted>=? AND accepted<? "
                    "AND spent IS NOT NULL AND budget>0", (start, end))
    asked = _query(state / "background" / "jobs.sqlite3", "SELECT count(*) n FROM decisions WHERE created>=? AND created<?", (start, end))
    # an acceptance written before 2026-11-26 is the list of verdicts alone and names no provider
    reviews = [a.get("providers") for a in (json.loads(r["acceptance"] or "{}") for r in _query(
        state / "background" / "jobs.sqlite3", "SELECT d.acceptance FROM delegations d JOIN scorecard s ON s.request_id=d.request_id "
        "WHERE s.accepted>=? AND s.accepted<? GROUP BY d.request_id", (start, end))) if isinstance(a, dict)]
    reviews = [p for p in reviews if p and p.get("worker")]
    usage = _query(state / "inbox.sqlite3", f"SELECT metrics, role, {OF_A_TURN} AS turn FROM usage_events WHERE kind='response'{fg_only} AND created>=? AND created<?", (start, end))
    cost = lambda turn: sum(effective_tokens(decode(u["metrics"], u["role"] or "")) for u in usage if bool(u["turn"]) == turn)
    done = sum(j["status"] == "done" for j in jobs)
    corrected = corrections[0]["n"] if corrections else 0
    outcomes = [o for a in logs for e in json.loads(a.get("rework_log") or "[]") for o in (e.get("outcome") or {}).values()]
    lessons = _query(state / "projects.sqlite3", "SELECT json_extract(data,'$.status') s, count(*) n FROM records WHERE kind='lesson' "
                     "AND updated>=? AND updated<? GROUP BY s", (start, end))
    exam = {}
    exam_path = state / "memory_exam.json"
    if exam_path.exists():
        try:
            record = json.loads(exam_path.read_text(encoding="utf-8"))
            if start <= record.get("time", 0) < end:
                exam = {k: record.get(k, 0) for k in ("correct", "partial", "wrong")}
        except ValueError:
            pass
    return {
        "turns": done,
        "turns_failed": sum(j["status"] == "failed" for j in jobs),
        "bounces": {b["model"]: b["n"] for b in bounces},
        "model_responses": responses[0]["n"] if responses else 0,
        "corrections": corrected,                                      # times the owner told the agent it got something wrong
        "correction_rate": round(corrected / done, 3) if done else None,
        # the model responses of his messages that week, weighted as task_cost weighs a task's
        "tokens_per_turn": round(cost(True) / done) if done else None,
        # responses with no message of his behind them: release probes, exams, the replay of corrections, the self-test
        "tokens_not_a_turn": cost(False),
        "asked": asked[0]["n"] if asked else 0,                        # questions and parked actions put to the owner
        "delegation_cost": {"priced": len(priced), "spent": sum(p["spent"] for p in priced),
                            "target": sum(p["budget"] for p in priced)} if priced else None,
        "tasks_finished": len(finished),
        "tasks_stopped": sum(t["status"] in STOPPED for t in tasks),
        "task_minutes_median": round(statistics.median((t["updated"] - t["created"]) / 60 for t in finished), 1) if finished else None,
        "delegations": {
            "accepted": len(accepted),
            "items_met": sum(a["items_met"] or 0 for a in accepted),
            "items_total": sum(a["items_total"] or 0 for a in accepted),
            "reworks": sum(a["reworks"] or 0 for a in accepted),
            "wrong_guesses": sum(1 for a in accepted if a["guesses_verdict"] and a["guesses_verdict"] != "ok"),
            # a finding the delegate changed nothing for was noise or a dispute; either way it cost a round
            "rework_changed": outcomes.count("changed"),
            "rework_unchanged": outcomes.count("unchanged"),
            # a review by the provider that did the work shares its blind spots; counted where both are on record
            "reviews_known": len(reviews),
            "reviews_same_provider": sum(p["reviewer"] in p["worker"] for p in reviews),
        } if accepted else None,
        "review_exam": review_exam.latest(root / name, start, end),      # planted defects caught, clean work sent back
        "memory_exam": exam or None,
        # candidates are the workers' own failure notes; the rest went through the owner (proposed, approved, verified, applied)
        "lessons_candidate": sum(l["n"] for l in lessons if l["s"] == "candidate"),
        "lessons_taken": sum(l["n"] for l in lessons if l["s"] != "candidate"),
        "incidents": incidents_naming(root, name, start, end),
    }


def incidents_naming(root, name, start, end):
    """Incident records dated in the week whose Affected row names the agent."""
    count = 0
    for path in sorted((Path(root) / "docs" / "incidents").glob("*.md")):
        m = re.match(r"(\d{4}-\d{2}-\d{2})", path.name)
        if not m:
            continue
        day = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=LOCAL).timestamp()
        if not start <= day < end:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        affected = re.search(r"\|\s*Affected\s*\|([^\n]*)", text)
        row = (affected.group(1) if affected else text[:600]).lower()
        if any(re.search(r"\b" + alias + r"\b", row) for alias in aliases(name)):
            count += 1
    return count


def rolling_trend(root, now=None, days=14):
    """Daily and 7-day rolling owner-correction rate and runtime safety-rail catches per agent, from records only."""
    root = Path(root)
    now_dt = datetime.fromtimestamp(now, LOCAL) if isinstance(now, (int, float)) else (now or datetime.now(LOCAL))
    today_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    span_days = max(7, int(days))
    window_start = (today_start - timedelta(days=span_days - 1)).timestamp()
    prev7_start = (today_start - timedelta(days=13)).timestamp()
    cur7_start = (today_start - timedelta(days=6)).timestamp()
    tomorrow = (today_start + timedelta(days=1)).timestamp()
    day_edges = [(today_start - timedelta(days=span_days - 1 - i)).timestamp() for i in range(span_days + 1)]
    day_labels = [(today_start - timedelta(days=span_days - 1 - i)).strftime("%d %b") for i in range(span_days)]

    per_agent = {}
    for name in roster.agents():
        inbox = root / name / "task_state" / "inbox.sqlite3"
        jobs = _query(inbox, f"SELECT created FROM jobs WHERE {OWNER} AND status='done' AND created>=? AND created<?", (prev7_start, tomorrow))
        corrs = _query(inbox, "SELECT created FROM usage_events WHERE kind='correction' AND created>=? AND created<?", (prev7_start, tomorrow))
        bounces = _query(inbox, f"SELECT model, created FROM usage_events WHERE kind='bounce' AND {OF_A_TURN} AND created>=? AND created<?", (prev7_start, tomorrow))

        series = []
        for idx in range(span_days):
            d0, d1 = day_edges[idx], day_edges[idx + 1]
            r0 = (datetime.fromtimestamp(d1, LOCAL) - timedelta(days=7)).timestamp()
            t_day = sum(d0 <= (j["created"] or 0) < d1 for j in jobs)
            c_day = sum(d0 <= (c["created"] or 0) < d1 for c in corrs)
            b_day = sum(d0 <= (b["created"] or 0) < d1 for b in bounces)
            t_7 = sum(r0 <= (j["created"] or 0) < d1 for j in jobs)
            c_7 = sum(r0 <= (c["created"] or 0) < d1 for c in corrs)
            series.append({
                "date": day_labels[idx],
                "turns": t_day,
                "corrections": c_day,
                "bounces": b_day,
                "rolling_7d_rate": round(c_7 / t_7, 3) if t_7 else None,
            })

        turns_7d = sum(cur7_start <= (j["created"] or 0) < tomorrow for j in jobs)
        corrs_7d = sum(cur7_start <= (c["created"] or 0) < tomorrow for c in corrs)
        prev_turns = sum(prev7_start <= (j["created"] or 0) < cur7_start for j in jobs)
        prev_corrs = sum(prev7_start <= (c["created"] or 0) < cur7_start for c in corrs)
        catches_7d: dict[str, int] = {}
        for b in bounces:
            if cur7_start <= (b["created"] or 0) < tomorrow:
                k = str(b.get("model") or "other")
                catches_7d[k] = catches_7d.get(k, 0) + 1

        per_agent[name] = {
            "turns_7d": turns_7d,
            "corrections_7d": corrs_7d,
            "rate_7d": round(corrs_7d / turns_7d, 3) if turns_7d else None,
            "prev_rate_7d": round(prev_corrs / prev_turns, 3) if prev_turns else None,
            "rail_catches_7d": catches_7d,
            "daily": series,
        }
    return per_agent


def weekly(root, now=None, weeks=2):
    out = []
    for back in range(weeks):
        start, end = week_bounds(now, back)
        out.append({"start": start, "end": end,
                    "label": datetime.fromtimestamp(start, LOCAL).strftime("w/c %d %b"),
                    "agents": {name: agent_week(root, name, start, end) for name in roster.agents()}})
    return {"weeks": out, "rolling_trend": rolling_trend(root, now)}


def table(report):
    """Plain-text table: one column per week, rows per agent and metric."""
    weeks = report["weeks"]
    lines = [f"{'':32}" + "".join(f"{w['label']:>14}" for w in weeks)]
    for name in roster.agents():
        lines.append(name)
        rows = [("turns (failed)", lambda a: f"{a['turns']} ({a['turns_failed']})"),
                ("bounced replies", lambda a: str(sum(a["bounces"].values()))),
                (f"{roster.owner()}'s corrections (rate)", lambda a: str(a.get("corrections", 0)) + ("" if a.get("correction_rate") is None else f" ({a['correction_rate']:.0%})")),
                ("tokens per turn", lambda a: "-" if a.get("tokens_per_turn") is None else f"{a['tokens_per_turn']:,}"),
                ("tokens outside his turns", lambda a: f"{a.get('tokens_not_a_turn', 0):,}"),
                (f"asked {roster.owner()}", lambda a: str(a.get("asked", 0))),
                ("tasks finished / stopped", lambda a: f"{a['tasks_finished']} / {a['tasks_stopped']}"),
                ("median task minutes", lambda a: "-" if a["task_minutes_median"] is None else str(a["task_minutes_median"])),
                ("delegations items met", lambda a: "-" if not a["delegations"] else f"{a['delegations']['items_met']}/{a['delegations']['items_total']} rw{a['delegations']['reworks']}"),
                ("rework items changed/unch.", lambda a: "-" if not a["delegations"] else f"{a['delegations'].get('rework_changed', 0)}/{a['delegations'].get('rework_unchanged', 0)}"),
                ("reviewed by worker's provider", lambda a: "-" if not (a["delegations"] or {}).get("reviews_known") else f"{a['delegations']['reviews_same_provider']}/{a['delegations']['reviews_known']}"),
                ("review exam caught / false", lambda a: "-" if not a.get("review_exam") else f"{a['review_exam']['caught']}/{a['review_exam']['planted']} / {a['review_exam']['false_alarms']}/{a['review_exam']['clean']}"),
                ("delegation cost x target", lambda a: "-" if not a.get("delegation_cost") else f"{a['delegation_cost']['spent'] / a['delegation_cost']['target']:.1f}x ({a['delegation_cost']['priced']})"),
                ("memory exam c/p/w", lambda a: "-" if not a["memory_exam"] else "/".join(str(a["memory_exam"][k]) for k in ("correct", "partial", "wrong"))),
                ("lessons cand/taken + inc", lambda a: f"{a['lessons_candidate']}/{a['lessons_taken']} + {a['incidents']}")]
        for label, f in rows:
            lines.append(f"  {label:30}" + "".join(f"{f(w['agents'][name]):>14}" for w in weeks))
    return "\n".join(lines)


if __name__ == "__main__":
    print(table(weekly(_home(), weeks=int(sys.argv[1]) if len(sys.argv) > 1 else 2)))
