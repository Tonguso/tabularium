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

from tabularium.core.roster import ROLES
from tabularium.memory.fts_index import fts_match_expr, index_text, query_tokens


def eligible(agent_dir) -> bool:
    """Only roles with `learns=True` participate in shared work facts; private roles never touch it."""
    name = Path(agent_dir).resolve().name
    role = ROLES.get(name)
    if role is not None:
        return bool(role.learns)
    return True


def store_path(workspace_root) -> Path:
    root = Path(workspace_root).resolve()
    return root / "task_state" / "work_facts.sqlite3"


def _connect(workspace_root):
    path = store_path(workspace_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=20)
    db.row_factory = sqlite3.Row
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
                recorded_at REAL NOT NULL
            )"""
        )
        db.execute(
            """CREATE VIRTUAL TABLE IF NOT EXISTS work_facts_fts
               USING fts5(fact_id UNINDEXED, body, tokenize='unicode61')"""
        )
    return db


def record(agent_dir, content: str, kind: str, source: str, quote: str, subject: str = "") -> str:
    """Record a provenance-verified domain/repo/vendor work fact if the agent role is eligible."""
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
    with closing(_connect(workspace_root)) as db, db:
        exists = db.execute("SELECT 1 FROM work_facts WHERE id=?", (ident,)).fetchone()
        if exists:
            return ident
        db.execute(
            "INSERT INTO work_facts(id, agent, kind, subject, content, source, quote, recorded_at) VALUES (?,?,?,?,?,?,?,?)",
            (ident, agent_dir.name, kind, subject, content[:1500], source, quote[:1000], now),
        )
        db.execute(
            "INSERT INTO work_facts_fts(fact_id, body) VALUES (?, ?)",
            (ident, index_text(f"{subject} {content} {quote}")),
        )
    return ident


def search(agent_dir, query: str, limit: int = 5) -> list[dict]:
    """Return top BM25-matching shared work facts for `agent_dir` (empty for private roles or missing store)."""
    agent_dir = Path(agent_dir).resolve()
    if not eligible(agent_dir):
        return []
    path = store_path(agent_dir.parent)
    if not path.exists():
        return []
    expr = fts_match_expr(query_tokens(query))
    if not expr:
        return []
    try:
        with closing(_connect(agent_dir.parent)) as db:
            rows = db.execute(
                """SELECT f.id, f.agent, f.kind, f.subject, f.content, f.source, f.recorded_at,
                          -bm25(work_facts_fts) AS raw_score
                   FROM work_facts_fts
                   JOIN work_facts f ON f.id = work_facts_fts.fact_id
                   WHERE work_facts_fts MATCH ?
                   ORDER BY bm25(work_facts_fts), f.recorded_at DESC
                   LIMIT ?""",
                (expr, max(1, int(limit) * 3)),
            ).fetchall()
        if not rows:
            return []
        from tabularium.memory.fts_index import doc_tokens, lucene_bm25_scores
        q_toks = query_tokens(query)
        scores = lucene_bm25_scores([doc_tokens(f"{r['subject']} {r['content']}") for r in rows], q_toks)
        scored = []
        for r, sc in zip(rows, scores):
            item = dict(r)
            item.pop("raw_score", None)
            item["score"] = sc
            if sc > 0:
                scored.append(item)
        scored.sort(key=lambda x: (-x["score"], -x["recorded_at"]))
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
