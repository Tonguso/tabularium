"""Hybrid bilingual concept expansion, SQLite-cached embeddings, and Reciprocal Rank Fusion (RRF).

Provides zero-latency offline English <-> Simplified Chinese concept recall across finance, quant,
engineering, research, and personal-assistant domains, plus optional SQLite-cached float32 cosine
similarity fused with FTS5 BM25 via Reciprocal Rank Fusion.
"""
from contextlib import closing
import hashlib
from pathlib import Path
import re
import sqlite3

import numpy as np

# High-signal bilingual concept equivalences across quantitative finance, research, engineering, and operations.
BILINGUAL_CONCEPTS: tuple[tuple[str, ...], ...] = (
    ("work email", "corporate email", "工作邮箱", "公司邮箱"),
    ("personal email", "private email", "私人邮箱", "个人邮箱"),
    ("weekly recap", "weekly market recap", "周报", "每周市场回顾"),
    ("daily recap", "daily market recap", "市场日报", "每日复盘"),
    ("research report", "research reports", "研报", "研究报告"),
    ("zsxq", "知识星球", "默认研报", "默认研报圈"),
    ("background task", "background job", "后台任务"),
    ("memory", "记忆"),
    ("voice", "audio", "声音", "语音"),
    ("calories", "calorie", "nutrition", "卡路里", "热量", "饮食"),
    ("powerpoint", "ppt", "slides", "deck", "幻灯片", "演示文稿", "课件"),
    ("dividend", "dividends", "payout", "股息", "分红", "派息"),
    ("volatility", "vol", "implied volatility", "realized volatility", "波动率", "隐含波动率", "历史波动率"),
    ("cointegration", "cointegrated", "pair trading", "pairs", "协整", "配对交易", "价差交易"),
    ("mean reversion", "ornstein uhlenbeck", "half life", "half-life", "均值回归", "半衰期"),
    ("spread", "zscore", "z-score", "价差", "利差", "标准分"),
    ("basket", "stock basket", "index basket", "constituents", "篮子", "股票篮子", "成分股"),
    ("survivorship bias", "delisted", "delisting", "幸存者偏差", "退市"),
    ("digital asset", "crypto treasury", "bitcoin treasury", "treasury", "数字资产", "金库", "国债", "财库"),
    ("filing", "sec filing", "10-k", "10-q", "8-k", "prospectus", "财报", "年报", "季报", "公告", "招股书"),
    ("earnings", "revenue", "net income", "ebitda", "guidance", "业绩", "营收", "净利润", "指引", "盈利"),
    ("valuation", "multiple", "pe ratio", "pb ratio", "market cap", "估值", "市盈率", "市净率", "市值"),
    ("liquidity", "turnover", "volume", "bid ask", "流动性", "成交量", "换手率", "买卖价差"),
    ("drawdown", "max drawdown", "sharpe", "sortino", "return", "回撤", "最大回撤", "夏普", "收益率"),
    ("hedge", "hedging", "beta", "exposure", "position", "对冲", "敞口", "仓位", "头寸"),
    ("options", "call option", "put option", "gamma", "skew", "tail risk", "期权", "看涨", "看跌", "偏度", "尾部风险"),
    ("corporate action", "split", "spinoff", "merger", "acquisition", "buyback", "公司行动", "拆股", "分拆", "并购", "回购"),
    ("interest rate", "yield curve", "fed", "inflation", "cpi", "利率", "收益率曲线", "美联储", "通胀"),
    ("foreign bank", "investment bank", "broker", "外资行", "投行", "券商"),
    ("mortgage", "loan", "solicitor", "lawyer", "survey", "surveyor", "property", "flat", "按揭", "房贷", "律师", "验房", "房产", "买房"),
    ("tax", "capital gains", "stamp duty", "税务", "税", "资本利得", "印花税"),
    ("flight", "airline", "hotel", "booking", "itinerary", "travel", "机票", "航班", "酒店", "行程", "出差"),
    ("schedule", "calendar", "reminder", "deadline", "日程", "提醒", "截止日期"),
    ("bug", "error", "crash", "timeout", "stuck", "stall", "报错", "故障", "崩溃", "超时", "卡住"),
    ("deploy", "release", "restart", "rollback", "worktree", "部署", "发布", "重启", "回滚", "工作树"),
    ("cache", "prompt cache", "token", "budget", "cost", "缓存", "令牌", "预算", "成本"),
    ("test", "verification", "benchmark", "regression", "review", "测试", "验证", "基准", "回归", "复核", "复盘"),
    ("browser", "login", "session", "cookie", "screenshot", "浏览器", "登录", "会话", "截图"),
    ("spreadsheet", "excel", "workbook", "formula", "表格", "工作簿", "公式"),
)

_CJK_RE = re.compile(r"[\u3400-\u9fff]")


def expand_bilingual_terms(query: str, max_terms: int = 48) -> list[str]:
    """Return query terms expanded across English <-> Chinese concept groups."""
    q_low = (query or "").lower()
    if not q_low.strip():
        return []
    words = re.findall(r"[A-Za-z0-9_]+|[\u3400-\u9fff]+", q_low)
    base = list(dict.fromkeys(
        t for word in words for t in (
            [word] if not _CJK_RE.search(word) or len(word) <= 2
            else [word] + [word[i:i + 2] for i in range(len(word) - 1)]
        )
    ))[:28]
    from tabularium.core import policy as _policy
    if not _policy.current().hybrid_recall:
        return base
    expanded = []
    for group in BILINGUAL_CONCEPTS:
        matched = False
        for alias in group:
            if _CJK_RE.search(alias):
                if alias in q_low:
                    matched = True
                    break
            elif re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", q_low):
                matched = True
                break
        if matched:
            for alias in group:
                if _CJK_RE.search(alias):
                    expanded.append(alias)
                    if len(alias) > 2:
                        expanded.extend(alias[i:i + 2] for i in range(len(alias) - 1))
                else:
                    expanded.extend(w for w in alias.split() if len(w) >= 2)
    return list(dict.fromkeys(base + expanded))[:max_terms]


def hybrid_rrf(bm25_ranked: list[tuple[str, float]], vector_ranked: list[tuple[str, float]], k: int = 60) -> list[tuple[str, float]]:
    """Fuse ranked `(id, score)` lists using Reciprocal Rank Fusion (`sum(1 / (k + rank))`)."""
    fused: dict[str, float] = {}
    for rank, (ident, _) in enumerate(bm25_ranked, 1):
        fused[ident] = fused.get(ident, 0.0) + 1.0 / (k + rank)
    for rank, (ident, sim) in enumerate(vector_ranked, 1):
        if sim > 0.20:
            fused[ident] = fused.get(ident, 0.0) + 1.0 / (k + rank)
    return sorted(fused.items(), key=lambda x: -x[1])


class SemanticVectorStore:
    """SQLite-backed float32 embedding cache with fast numpy cosine search."""

    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from tabularium.records import sqlite_db
        with closing(sqlite_db.connect(self.path, timeout=30, row_factory=None)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS embeddings(
                    namespace TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vec BLOB NOT NULL,
                    PRIMARY KEY(namespace, item_id)
                )"""
            )

    @staticmethod
    def _norm_vec(values) -> np.ndarray:
        arr = np.asarray(values, dtype=np.float32)
        norm = float(np.linalg.norm(arr))
        return arr / norm if norm > 1e-8 else arr

    def upsert_vectors(self, namespace: str, items: list[tuple[str, str, list[float] | np.ndarray]]) -> None:
        if not items:
            return
        rows = []
        for item_id, text, raw_vec in items:
            sha = hashlib.sha256((text or "").encode("utf-8")).hexdigest()
            v = self._norm_vec(raw_vec)
            rows.append((namespace, str(item_id), sha, int(v.shape[0]), v.tobytes()))
        from tabularium.records import sqlite_db
        with closing(sqlite_db.connect(self.path, timeout=30, row_factory=None)) as db, db:
            db.executemany(
                "INSERT OR REPLACE INTO embeddings(namespace, item_id, sha256, dim, vec) VALUES (?,?,?,?,?)",
                rows,
            )

    def unindexed(self, namespace: str, candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
        if not candidates:
            return []
        from tabularium.records import sqlite_db
        with closing(sqlite_db.connect(self.path, readonly=True, timeout=30, row_factory=None)) as db:
            existing = dict(db.execute("SELECT item_id, sha256 FROM embeddings WHERE namespace=?", (namespace,)).fetchall())
        missing = []
        for item_id, text in candidates:
            sha = hashlib.sha256((text or "").encode("utf-8")).hexdigest()
            if existing.get(str(item_id)) != sha:
                missing.append((str(item_id), text))
        return missing

    def search_vectors(self, namespace: str, query_vec: list[float] | np.ndarray, valid_ids: set[str] | None = None, limit: int = 10) -> list[tuple[str, float]]:
        q = self._norm_vec(query_vec)
        dim = int(q.shape[0])
        from tabularium.records import sqlite_db
        with closing(sqlite_db.connect(self.path, readonly=True, timeout=30, row_factory=None)) as db:
            rows = db.execute("SELECT item_id, vec FROM embeddings WHERE namespace=? AND dim=?", (namespace, dim)).fetchall()
        if not rows:
            return []
        ids, blobs = [], []
        for item_id, blob in rows:
            if valid_ids is not None and item_id not in valid_ids:
                continue
            ids.append(item_id)
            blobs.append(np.frombuffer(blob, dtype=np.float32))
        if not blobs:
            return []
        mat = np.vstack(blobs)
        sims = mat @ q
        order = np.argsort(-sims)[:max(1, int(limit))]
        return [(ids[int(i)], float(sims[int(i)])) for i in order]
