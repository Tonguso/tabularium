"""Shared SQLite FTS5 + Lucene-BM25 (with CJK bigrams) search helpers for memory, recall, lessons and briefs.

Uses SQLite FTS5 (`unicode61`) for fast inverted-index candidate matching and Lucene BM25
(`log(1 + (N - df + 0.5) / (df + 0.5))`) for strictly-positive IDF scoring even on small corpora.
"""
import math
import re
import sqlite3

from tabularium.records import sqlite_db

CJK_RUN = re.compile(r"[\u3400-\u9fff]{2,}")
SINGLE_CJK = re.compile(r"[\u3400-\u9fff]")
WORD_TOKEN = re.compile(r"[A-Za-z0-9_]+|[\u3400-\u9fff]+")

STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had", "not", "are", "was", "were",
    "you", "your", "his", "her", "its", "our", "their", "what", "when", "where", "which", "who", "how", "why",
    "can", "will", "would", "should", "could", "into", "about", "than", "then", "them", "they", "been", "being",
    "also", "just", "only", "more", "some", "such", "make", "made", "does", "did", "done", "use", "used", "using",
})


def index_text(text: str) -> str:
    """Expand CJK runs into space-separated overlapping bigrams alongside original text so unicode61 indexes both."""
    if not text:
        return ""
    text = str(text)
    extras = []
    for m in CJK_RUN.finditer(text):
        s = m.group(0)
        extras.extend(s[i:i + 2] for i in range(len(s) - 1))
    if not extras:
        return text
    return text + " " + " ".join(extras)


def doc_tokens(text: str) -> list[str]:
    """Tokenize document text into lowercase Latin/numeric words + CJK bigrams/chars for Lucene BM25 scoring."""
    if not text:
        return []
    out = []
    for raw in WORD_TOKEN.findall(str(text).lower()):
        if SINGLE_CJK.search(raw):
            if len(raw) == 1:
                out.append(raw)
            else:
                out.extend(raw[i:i + 2] for i in range(len(raw) - 1))
        else:
            out.append(raw)
    return out


def query_tokens(query: str, max_terms: int = 32) -> list[str]:
    """Extract distinctive search tokens (Latin/numeric words + CJK bigrams/chars) for FTS5 MATCH."""
    if not query:
        return []
    out = []
    for raw in WORD_TOKEN.findall(str(query).lower()):
        if SINGLE_CJK.search(raw):
            if len(raw) == 1:
                out.append(raw)
            else:
                out.extend(raw[i:i + 2] for i in range(len(raw) - 1))
        else:
            if len(raw) >= 2 and raw not in STOPWORDS:
                out.append(raw)
            elif raw.isdigit():
                out.append(raw)
    return list(dict.fromkeys(out))[:max_terms]


def fts_match_expr(tokens: list[str]) -> str:
    """Safe OR-joined quoted FTS5 token expression."""
    cleaned = [t.replace('"', "") for t in tokens if t.replace('"', "").strip()]
    if not cleaned:
        return ""
    return " OR ".join(f'"{t}"' for t in cleaned)


def lucene_bm25_scores(tokenized_docs: list[list[str]], q_tokens: list[str], k1: float = 1.2, b: float = 0.75) -> list[float]:
    """Strictly-positive Lucene BM25 (`ln(1 + (N - df + 0.5)/(df + 0.5))`) over `tokenized_docs`."""
    n_docs = len(tokenized_docs)
    if not n_docs or not q_tokens:
        return [0.0] * n_docs
    avgdl = sum(len(d) for d in tokenized_docs) / max(1, n_docs) or 1.0
    df = {t: 0 for t in q_tokens}
    for d in tokenized_docs:
        present = set(d)
        for t in q_tokens:
            if t in present:
                df[t] += 1
    idf = {t: math.log(1.0 + (n_docs - df[t] + 0.5) / (df[t] + 0.5)) for t in q_tokens if df[t] > 0}
    scores = []
    for d in tokenized_docs:
        if not d:
            scores.append(0.0)
            continue
        dl = len(d)
        counts = {}
        for tok in d:
            if tok in idf:
                counts[tok] = counts.get(tok, 0) + 1
        s = 0.0
        for tok, tf in counts.items():
            s += idf[tok] * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avgdl))
        scores.append(s)
    return scores


def rank_documents(docs: list[tuple[object, str]], query: str, limit: int = 6) -> list[tuple[object, float]]:
    """Use SQLite FTS5 inverted index to filter candidates, then rank by strictly-positive Lucene BM25."""
    tokens = query_tokens(query)
    expr = fts_match_expr(tokens)
    if not docs or not expr:
        return []
    conn = sqlite_db.connect(":memory:", row_factory=None)
    try:
        conn.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(pos UNINDEXED, body, tokenize='unicode61')")
        conn.executemany(
            "INSERT INTO docs_fts(pos, body) VALUES (?, ?)",
            [(i, index_text(text)) for i, (_, text) in enumerate(docs)],
        )
        cand_positions = [
            int(r[0])
            for r in conn.execute("SELECT pos FROM docs_fts WHERE docs_fts MATCH ?", (expr,)).fetchall()
        ]
    except sqlite3.Error:
        cand_positions = list(range(len(docs)))
    finally:
        conn.close()
    if not cand_positions:
        return []
    all_toks = [doc_tokens(text) for _, text in docs]
    all_scores = lucene_bm25_scores(all_toks, tokens)
    ranked = [(docs[pos][0], all_scores[pos]) for pos in cand_positions if all_scores[pos] > 0]
    ranked.sort(key=lambda x: -x[1])
    return ranked[:max(1, int(limit))]
