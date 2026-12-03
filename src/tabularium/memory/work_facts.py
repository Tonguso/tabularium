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
    role = roster.find(name)
    if role is not None:
        return bool(role.learns)
    return True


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
        for col in ("valid_from", "valid_to", "superseded_by"):
            if col not in cols:
                db.execute(f"ALTER TABLE work_facts ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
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
           valid_from: str = "", valid_to: str = "", supersedes: str = "") -> str:
    """Record a provenance-verified domain/repo/vendor work fact if the agent role is eligible."""
    from datetime import datetime
    agent_dir = Path(agent_dir).resolve()
    if not eligible(agent_dir):
        return ""
    content = " ".join(str(content or "").split()).strip()
    quote = " ".join(str(quote or "").split()).strip()
    source = str(source or "").strip()
    if not content or not source or not quote:
        return ""
    subject = " ".join(str(subject or "").split()).strip()[:160] or content[:100]
    ident = hashlib.sha256(f"{kind}\0{content}\0{source}".encode("utf-8")).hexdigest()[:16]
    workspace_root = agent_dir.parent
    now = time.time()
    today = datetime.now().strftime("%Y-%m-%d")
    with closing(_connect(workspace_root)) as db, db:
        exists = db.execute("SELECT 1 FROM work_facts WHERE id=?", (ident,)).fetchone()
        if not exists:
            db.execute(
                "INSERT INTO work_facts(id, agent, kind, subject, content, source, quote, recorded_at, valid_from, valid_to, superseded_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ident, agent_dir.name, kind, subject, content[:1500], source, quote[:1000], now, str(valid_from or today), str(valid_to or ""), ""),
            )
            db.execute(
                "INSERT INTO work_facts_fts(fact_id, body) VALUES (?, ?)",
                (ident, index_text(f"{subject} {content} {quote}")),
            )
        if supersedes and str(supersedes) != ident:
            db.execute(
                "UPDATE work_facts SET valid_to=CASE WHEN valid_to='' THEN ? ELSE valid_to END, superseded_by=? WHERE id=?",
                (today, ident, str(supersedes)),
            )
    return ident


def search(agent_dir, query: str, limit: int = 5, include_expired: bool = False, query_vector=None) -> list[dict]:
    """Return top hybrid (bilingual FTS5 full-corpus BM25 + cached vector RRF) active work facts."""
    from datetime import datetime
    import math
    from tabularium.memory.fts_index import doc_tokens
    from tabularium.memory.semantic_index import SemanticVectorStore, expand_bilingual_terms, hybrid_rrf
    agent_dir = Path(agent_dir).resolve()
    if not eligible(agent_dir):
        return []
    path = store_path(agent_dir.parent)
    if not path.exists():
        return []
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
            active_clause = "" if include_expired else " AND f.superseded_by = '' AND (f.valid_to = '' OR f.valid_to >= ?)"
            active_args = [] if include_expired else [today]
            rows = []
            if expr:
                rows = db.execute(
                    f"""SELECT f.id, f.agent, f.kind, f.subject, f.content, f.source, f.recorded_at,
                               f.valid_from, f.valid_to, f.superseded_by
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
                    f"SELECT id, agent, kind, subject, content, source, recorded_at, valid_from, valid_to, superseded_by FROM work_facts WHERE 1=1{active_clause.replace('f.', '')}",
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


def format_block(agent_dir, query: str, limit: int = 4) -> str:
    """Compact prompt block of verified shared work facts matching `query`, or ''."""
    hits = search(agent_dir, query, limit=limit)
    if not hits:
        return ""
    lines = ["[Verified shared work facts from prior tasks (provenance-checked):"]
    for h in hits:
        lines.append(f"- ({h['agent']}, fact {h['id']}) {h['content']} [source: {Path(h['source']).name if '\\' in h['source'] or '/' in h['source'] else h['source']}]")
    lines.append("]")
    return "\n".join(lines)
