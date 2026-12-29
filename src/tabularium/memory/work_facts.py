"""Shared provenance-checked work facts across learning roles (coordinator, librarian, engineer).

Roles with `learns=False` in `tabularium.core.roster` (private private conversation role) never read from or write to
this store. Every fact requires a real task action receipt or owner message quote, indexed with FTS5 so
discoveries about APIs, data vendors, schemas and repositories carry across work agents automatically.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from tabularium.core import roster
from tabularium.memory.fts_index import fts_match_expr, index_text, query_tokens


def eligible(agent_dir) -> bool:
    """Only roles with `learns=True` participate in shared work facts; private roles never touch it."""
    name = Path(agent_dir).resolve().name
    role = roster.find(name) or roster.by_role(name)
    return bool(role and role.learns)


def store_path(workspace_root) -> Path:
    root = Path(workspace_root).resolve()
    return root / "task_state" / "work_facts.sqlite3"


def _connect(workspace_root):
    path = store_path(workspace_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    from tabularium.records import sqlite_db
    db = sqlite_db.connect(path, timeout=30)
    with db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS work_facts(
                id TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                kind TEXT NOT NULL,
                subject TEXT NOT NULL,
                content TEXT NOT NULL,
                source TEXT NOT NULL,
                quote TEXT NOT NULL,
                recorded_at REAL NOT NULL,
                valid_from TEXT NOT NULL DEFAULT '',
                valid_to TEXT NOT NULL DEFAULT '',
                superseded_by TEXT NOT NULL DEFAULT ''
            )"""
        )
        cols = {r[1] for r in db.execute("PRAGMA table_info(work_facts)").fetchall()}
        for col, col_def in (
            ("valid_from", "TEXT NOT NULL DEFAULT ''"),
            ("valid_to", "TEXT NOT NULL DEFAULT ''"),
            ("superseded_by", "TEXT NOT NULL DEFAULT ''"),
            ("condition", "TEXT NOT NULL DEFAULT ''"),
            ("repeat_count", "INTEGER NOT NULL DEFAULT 1"),
            ("repeat_sources", "TEXT NOT NULL DEFAULT '[]'"),
            ("memory_digest", "TEXT NOT NULL DEFAULT ''"),
            ("last_seen", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in cols:
                db.execute(f"ALTER TABLE work_facts ADD COLUMN {col} {col_def}")
        db.execute(
            """CREATE VIRTUAL TABLE IF NOT EXISTS work_facts_fts
               USING fts5(fact_id UNINDEXED, body, tokenize='unicode61')"""
        )
    return db


def retire(agent_dir, fact_id: str, superseded_by: str = "", valid_to: str = "") -> bool:
    """Mark an outdated shared work fact as superseded/expired while preserving point-in-time audit history."""
    from datetime import datetime
    agent_dir = Path(agent_dir).resolve()
    if not eligible(agent_dir) or not fact_id:
        return False
    ended = valid_to or datetime.now().strftime("%Y-%m-%d")
    with closing(_connect(agent_dir.parent)) as db, db:
        changed = db.execute(
            "UPDATE work_facts SET valid_to=?, superseded_by=? WHERE id=?",
            (ended, str(superseded_by or "retired"), str(fact_id)),
        ).rowcount
    return bool(changed)


def record(agent_dir, content: str, kind: str, source: str, quote: str, subject: str = "",
           valid_from: str = "", valid_to: str = "", supersedes: str = "", *,
           fact_id: str = "", condition: str = "", said_at: str = "") -> str:
    """Record a provenance-verified shared preference, decision, or domain/repo/vendor work fact if eligible."""
    from datetime import datetime
    agent_dir = Path(agent_dir).resolve()
    if not eligible(agent_dir):
        return ""
    content = " ".join(str(content or "").split()).strip()
    quote = " ".join(str(quote or "").split()).strip()
    source = str(source or "").strip()
    condition = " ".join(str(condition or "").split()).strip()[:200]
    if not content or not source or not quote:
        return ""
    subject = " ".join(str(subject or "").split()).strip()[:160] or content[:100]
    ident = str(fact_id or "").strip() or hashlib.sha256(f"{kind}\0{content}\0{source}".encode("utf-8")).hexdigest()[:16]
    workspace_root = agent_dir.parent
    now = time.time()
    today = datetime.now().strftime("%Y-%m-%d")
    seen_day = str(said_at or valid_from or today)[:10]
    with closing(_connect(workspace_root)) as db, db:
        exists = db.execute("SELECT 1 FROM work_facts WHERE id=?", (ident,)).fetchone()
        if not exists:
            db.execute(
                "INSERT INTO work_facts(id, agent, kind, subject, content, source, quote, recorded_at, valid_from, valid_to, superseded_by, condition, repeat_count, last_seen) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ident, agent_dir.name, kind, subject, content[:1500], source, quote[:1000], now, str(valid_from or seen_day), str(valid_to or ""), "", condition, 1, seen_day),
            )
            db.execute(
                "INSERT INTO work_facts_fts(fact_id, body) VALUES (?, ?)",
                (ident, index_text(f"{condition} {subject} {content} {quote}")),
            )
        if supersedes and str(supersedes) != ident:
            db.execute(
                "UPDATE work_facts SET valid_to=CASE WHEN valid_to='' THEN ? ELSE valid_to END, superseded_by=? WHERE id=?",
                (today, ident, str(supersedes)),
            )
    return ident


def bump_repetition(agent_dir, fact_id: str, said_at: str = "", *, message_id=None) -> int:
    """Increment `repeat_count` on an active shared preference/fact when the owner repeats it."""
    from datetime import datetime
    agent_dir = Path(agent_dir).resolve()
    if not eligible(agent_dir) or not fact_id:
        return 0
    sync_from_memory(agent_dir)
    seen = str(said_at or datetime.now().strftime("%Y-%m-%d"))[:10]
    with closing(_connect(agent_dir.parent)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT repeat_count,repeat_sources,source FROM work_facts "
                         "WHERE id=? AND agent=? AND superseded_by=''", (fact_id, agent_dir.name)).fetchone()
        if not row:
            return 0
        sources = json.loads(row[1])
        if message_id is not None:
            key = f"message:{message_id}"
            if key == row[2] or key in sources:
                return int(row[0])
            sources.append(key)
        db.execute("UPDATE work_facts SET repeat_count=repeat_count+1, repeat_sources=?, "
                   "last_seen=max(last_seen,?) WHERE id=?", (json.dumps(sources), seen, fact_id))
        row = db.execute("SELECT repeat_count FROM work_facts WHERE id=?", (fact_id,)).fetchone()
    return int(row[0]) if row else 0


def sync_from_memory(agent_dir, *, db=None):
    """memory.md owns sourced facts. Replace its derived rows and search entries in one commit."""
    import re
    from tabularium.memory.memory_store import current_facts, SUPERSEDED
    root = Path(agent_dir).resolve()
    path = root / "memory.md"
    empty = {"active": 0, "retired": 0}
    if not eligible(root):
        return empty
    if db is None:
        conn = _connect(root.parent)
        try:
            return sync_from_memory(root, db=conn)
        finally:
            conn.close()
    def snapshot():
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            data = b""
        return data, hashlib.sha256(data).hexdigest()

    data, digest = snapshot()
    previous = db.execute("SELECT memory_digest, count(*), sum(superseded_by!='') FROM work_facts "
                          "WHERE agent=? AND memory_digest<>'' GROUP BY memory_digest", (root.name,)).fetchall()
    if len(previous) == 1 and previous[0][0] == digest:
        _, total, retired = previous[0]
        return dict(active=total-retired, retired=retired)
    if not previous and b"### Fact " not in data and not db.execute(
            "SELECT 1 FROM work_facts WHERE agent=? AND source LIKE 'message:%' LIMIT 1", (root.name,)).fetchone():
        return empty
    db.execute("BEGIN IMMEDIATE")
    try:
        # Another reader may have refreshed this source while we waited. Never publish an older snapshot.
        data, digest = snapshot()
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
        fence = chr(96) * 3
        pattern = re.compile(r"(?ms)^### Fact ([0-9a-f]{16})\n" + fence + "json\n(.*?)\n" + fence)
        active = {fid for fid, _ in pattern.findall(current_facts(text))}
        facts = {}
        replaced = {}
        archived = "\n".join(re.sub(r"(?m)^> ", "", sec) for sec in
                             SUPERSEDED.findall(text))
        for fid, raw in pattern.findall(archived) + pattern.findall(current_facts(text)):
            try:
                f = json.loads(raw)
            except ValueError:
                if fid in active:
                    raise
                continue
            if f.get("supersedes"):
                replaced[str(f["supersedes"])] = fid
            ev = f.get("evidence") or {}
            if f.get("kind") in {"user_preference", "user_decision", "domain_fact", "observation", "inference"} and (
                    f.get("content") and ev.get("source") and ev.get("quote")):
                facts[fid] = f
        # Include legacy sourced rows and any row whose fact id is owned by memory.md. Direct task receipts keep separate ids.
        prior = {r["id"]: r for r in db.execute(
            "SELECT * FROM work_facts WHERE agent=? AND (memory_digest<>'' OR source LIKE 'message:%' "
            "OR kind IN ('observation','inference') AND source LIKE '%.json')", (root.name,))}
        if facts:
            marks = ",".join("?" for _ in facts)
            for r in db.execute(f"SELECT * FROM work_facts WHERE id IN ({marks})", tuple(facts)):
                prior[r["id"]] = r
        for fid in prior:
            db.execute("DELETE FROM work_facts_fts WHERE fact_id=?", (fid,))
            db.execute("DELETE FROM work_facts WHERE id=?", (fid,))
        retired = 0
        for fid, f in facts.items():
            ev = f["evidence"]
            body = f["content"]
            condition = f.get("condition") or ""
            seen = str(ev.get("said_at") or "")[:10]
            old = prior.get(fid)
            end = replaced.get(fid, "" if fid in active else "superseded_in_memory")
            retired += bool(end)
            stamp = old["recorded_at"] if old else path.stat().st_mtime
            db.execute("INSERT INTO work_facts(id,agent,kind,subject,content,source,quote,recorded_at,valid_from,"
                       "valid_to,superseded_by,condition,repeat_count,last_seen,memory_digest,repeat_sources) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (fid, root.name, f["kind"], body[:100], body, ev["source"], ev["quote"], stamp,
                        f.get("valid_from") or seen, f.get("valid_to") or "", end, condition,
                        old["repeat_count"] if old else 1, old["last_seen"] if old else seen, digest, old["repeat_sources"] if old else "[]"))
            db.execute("INSERT INTO work_facts_fts(fact_id,body) VALUES (?,?)",
                       (fid, index_text(f"{condition} {body} {ev['quote']}")))
        db.commit()
        return dict(active=len(facts)-retired, retired=retired)
    except BaseException:
        db.rollback()
        raise


def refresh(agent_dir):
    root = Path(agent_dir).resolve().parent
    if not eligible(agent_dir):
        return
    db = _connect(root)
    try:
        for role in roster.current().agents:
            if role.learns:
                sync_from_memory(root / role.name, db=db)
    finally:
        db.close()


def search(agent_dir, query: str, limit: int = 5, include_expired: bool = False, query_vector=None, *, exclude_agent: str = "") -> list[dict]:
    """Return top hybrid (bilingual FTS5 full-corpus BM25 + cached vector RRF) active work facts."""
    from datetime import datetime
    import math
    from tabularium.memory.fts_index import doc_tokens
    from tabularium.memory.semantic_index import SemanticVectorStore, expand_bilingual_terms, hybrid_rrf
    agent_dir = Path(agent_dir).resolve()
    if not eligible(agent_dir):
        return []
    refresh(agent_dir)
    expanded_terms = expand_bilingual_terms(query, max_terms=48)
    q_toks = list(dict.fromkeys(query_tokens(" ".join(expanded_terms), max_terms=48) + [t for t in expanded_terms if len(t) >= 2]))[:48]
    expr = fts_match_expr(q_toks)
    if not expr and query_vector is None:
        return []
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        with closing(_connect(agent_dir.parent)) as db:
            total_n = db.execute("SELECT COUNT(*) FROM work_facts").fetchone()[0]
            if not total_n:
                return []
            active_clause = "" if include_expired else " AND f.superseded_by = '' AND f.valid_from <= ? AND (f.valid_to = '' OR f.valid_to >= ?)"
            active_args = [] if include_expired else [today, today]
            if exclude_agent:
                active_clause += " AND f.agent <> ?"
                active_args.append(str(exclude_agent))
            rows = []
            if expr:
                rows = db.execute(
                    f"""SELECT f.id, f.agent, f.kind, f.subject, f.content, f.source, f.quote, f.recorded_at,
                               f.valid_from, f.valid_to, f.superseded_by, f.condition, f.repeat_count, f.last_seen
                        FROM work_facts_fts
                        JOIN work_facts f ON f.id = work_facts_fts.fact_id
                        WHERE work_facts_fts MATCH ?{active_clause}
                        ORDER BY bm25(work_facts_fts), f.recorded_at DESC
                        LIMIT ?""",
                    [expr, *active_args, max(15, int(limit) * 5)],
                ).fetchall()
            bm25_ranked = []
            by_id = {r["id"]: dict(r) for r in rows}
            if rows:
                avgdl = sum(max(1, len(f"{r['subject']} {r['content']}")) for r in rows) / len(rows)
                df_map = {}
                for t in q_toks:
                    safe_t = t.replace('"', "")
                    if not safe_t:
                        continue
                    c = db.execute("SELECT COUNT(*) FROM work_facts_fts WHERE work_facts_fts MATCH ?", (f'"{safe_t}"',)).fetchone()[0]
                    if c > 0:
                        df_map[t] = math.log(1.0 + (max(total_n, c) - c + 0.5) / (c + 0.5))
                for r in rows:
                    dtoks = doc_tokens(f"{r['subject']} {r['content']}")
                    dl = max(1, len(f"{r['subject']} {r['content']}"))
                    tf_counts = {}
                    for tok in dtoks:
                        if tok in df_map:
                            tf_counts[tok] = tf_counts.get(tok, 0) + 1
                    sc = round(sum(df_map[tok] * (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * dl / avgdl)) for tok, tf in tf_counts.items()), 4)
                    if sc > 0:
                        by_id[r["id"]]["score"] = sc
                        bm25_ranked.append((r["id"], sc))
                bm25_ranked.sort(key=lambda x: (-x[1], -by_id[x[0]]["recorded_at"]))

            vec_ranked = []
            vec_db = agent_dir.parent / "task_state" / "semantic_vectors.sqlite3"
            if query_vector is not None and vec_db.exists():
                valid_rows = db.execute(
                    f"SELECT id, agent, kind, subject, content, source, quote, recorded_at, valid_from, valid_to, superseded_by, condition, repeat_count, last_seen FROM work_facts WHERE 1=1{active_clause.replace('f.', '')}",
                    active_args,
                ).fetchall()
                valid_map = {r["id"]: dict(r) for r in valid_rows}
                vec_ranked = SemanticVectorStore(vec_db).search_vectors("work_facts", query_vector, set(valid_map), limit=max(10, int(limit) * 3))
                for vid, sim in vec_ranked:
                    if vid not in by_id and vid in valid_map:
                        by_id[vid] = {**valid_map[vid], "score": round(sim, 4)}

        if vec_ranked:
            fused = hybrid_rrf(bm25_ranked, vec_ranked)
            results = []
            for fid, rrf_score in fused[:max(1, int(limit))]:
                item = dict(by_id[fid])
                item["rrf_score"] = round(rrf_score, 5)
                item.setdefault("score", round(rrf_score, 4))
                results.append(item)
            return results

        scored = [by_id[fid] for fid, _ in bm25_ranked]
        return scored[:max(1, int(limit))]
    except sqlite3.Error:
        return []


def format_block(agent_dir, query: str, limit: int = 5, *, exclude_agent: str = "") -> str:
    """Compact prompt block distinguishing owner quotes from agent interpretations."""
    hits = search(agent_dir, query, limit=limit, exclude_agent=exclude_agent)
    if not hits:
        return ""
    lines = [
        '[Shared preferences, decisions & work facts. For owner entries the quoted words are the rule; '
        'the text after "paraphrase:" is an agent\'s interpretation (quote source-checked, interpretation not verified). '
        'Where the paraphrase goes beyond the quote, follow the quote and its context:'
    ]
    for h in hits:
        src_raw = str(h.get("source") or "")
        src_short = Path(src_raw).name if ("\\" in src_raw or "/" in src_raw) else src_raw
        kind = str(h.get("kind") or "")
        if kind in ("user_preference", "user_decision", "taste_rule"):
            label = kind.replace("user_", "")
            rep = int(h.get("repeat_count") or 1)
            rep_note = f", repeated {rep}x" if rep > 1 else ""
            cond = f"[{h['condition']}] " if h.get("condition") else ""
            quote_txt = str(h.get("quote") or "").strip()
            prefix = f'"{quote_txt}" - paraphrase:' if quote_txt else 'paraphrase (no quote):'
            lines.append(f"- ({roster.owner()} {label}, fact {h['id']}, {src_short}{rep_note}) {cond}{prefix} {h['content']}")
        else:
            lines.append(f"- ({h['agent']}, fact {h['id']}) {h['content']} [source: {src_short}]")
    lines.append("]")
    return "\n".join(lines)
