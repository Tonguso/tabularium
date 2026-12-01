"""AST and structural code navigation (`code_outline` and `code_references`).

Gives engineers and reviewers deterministic symbol maps, exact line/character spans for jumping
straight to definitions without blind `read_file` offset guessing, and workspace reference search.
"""
import ast
import json
from pathlib import Path
import re

from tabularium.core.outcome import Failed

SKIP_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "worktrees", "context_archive",
})
CODE_EXTS = frozenset({".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".cs", ".sql"})
NON_PY_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|enum|struct|fn|impl|def)\s+([A-Za-z_]\w*)"
)

CODE_OUTLINE_TOOL = {
    "name": "code_outline",
    "description": (
        "Inspect code structure or jump directly to a symbol definition with exact line numbers and character offsets "
        "for read_file/edit_file. On a directory, lists code files and top-level classes/functions (repo map). "
        "On a file, lists classes, methods, and functions with line ranges and char offsets; pass symbol (e.g. "
        "'ClassName.method' or 'func_name') to return that symbol's exact source body immediately."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path to a source file or directory."},
            "symbol": {"type": "string", "description": "Optional symbol name ('func' or 'Class.method') to extract directly."},
        },
        "required": ["path"],
    },
}

CODE_REFERENCES_TOOL = {
    "name": "code_references",
    "description": (
        "Find definitions and call/reference sites of an identifier across a file or directory tree, returning "
        "exact file paths, line numbers, character offsets, and surrounding context."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path to a source file or directory root to search."},
            "symbol": {"type": "string", "description": "Exact identifier name to locate (e.g. 'merge_task', 'TaskStore')."},
            "context_lines": {"type": "integer", "minimum": 0, "maximum": 5, "description": "Context lines around each match; default 1."},
        },
        "required": ["path", "symbol"],
    },
}


def _line_char_offsets(text: str) -> list[int]:
    offsets = [0]
    pos = 0
    for line in text.splitlines(keepends=True):
        pos += len(line)
        offsets.append(pos)
    return offsets


def _iter_code_files(root: Path, max_files: int = 400):
    if root.is_file():
        yield root
        return
    count = 0
    for p in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.is_file() and p.suffix.lower() in CODE_EXTS and p.stat().st_size <= 1_500_000:
            yield p
            count += 1
            if count >= max_files:
                return


def _py_symbols(text: str) -> list[dict]:
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return [{"kind": "syntax_error", "name": f"line {exc.lineno}: {exc.msg}", "line": exc.lineno or 1, "end_line": exc.lineno or 1, "offset": 0}]
    offsets = _line_char_offsets(text)
    items = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            args = [a.arg for a in node.args.args]
            sig = f"{node.name}({', '.join(args[:6])}{', ...' if len(args) > 6 else ''})"
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            items.append({
                "kind": kind, "name": node.name, "qualname": node.name, "signature": sig,
                "line": node.lineno, "end_line": end_ln,
                "offset": offsets[node.lineno - 1], "end_offset": offsets[min(end_ln, len(offsets) - 1)],
            })
        elif isinstance(node, ast.ClassDef):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            methods = []
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_end = getattr(child, "end_lineno", child.lineno) or child.lineno
                    m_args = [a.arg for a in child.args.args if a.arg != "self"]
                    methods.append({
                        "kind": "method", "name": child.name, "qualname": f"{node.name}.{child.name}",
                        "signature": f"{child.name}({', '.join(m_args[:5])}{', ...' if len(m_args) > 5 else ''})",
                        "line": child.lineno, "end_line": m_end,
                        "offset": offsets[child.lineno - 1], "end_offset": offsets[min(m_end, len(offsets) - 1)],
                    })
            items.append({
                "kind": "class", "name": node.name, "qualname": node.name, "signature": node.name,
                "line": node.lineno, "end_line": end_ln,
                "offset": offsets[node.lineno - 1], "end_offset": offsets[min(end_ln, len(offsets) - 1)],
                "methods": methods,
            })
    return items


def _generic_symbols(text: str) -> list[dict]:
    offsets = _line_char_offsets(text)
    lines = text.splitlines()
    items = []
    for idx, line in enumerate(lines, 1):
        m = NON_PY_DEF_RE.match(line)
        if m:
            items.append({
                "kind": "symbol", "name": m.group(1), "qualname": m.group(1), "signature": line.strip()[:90],
                "line": idx, "end_line": min(len(lines), idx + 40),
                "offset": offsets[idx - 1], "end_offset": offsets[min(len(lines), idx + 40)],
            })
    return items


def code_outline(path: str, symbol: str = "") -> str:
    target = Path(path).resolve()
    if not target.exists():
        return Failed(f"Error: {path} does not exist.")
    sym_query = (symbol or "").strip()
    if target.is_dir():
        lines = []
        matched_bodies = []
        for f in _iter_code_files(target, max_files=250):
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            syms = _py_symbols(text) if f.suffix.lower() == ".py" else _generic_symbols(text)
            rel = str(f.relative_to(target))
            if sym_query:
                for s in syms:
                    candidates = [s] + (s.get("methods") or [])
                    for c in candidates:
                        if sym_query in (c["name"], c["qualname"]):
                            snippet = text[c["offset"]:c["end_offset"]][:8000]
                            matched_bodies.append(
                                f"=== {f} (lines {c['line']}-{c['end_line']}, offset={c['offset']}) ===\n{snippet}"
                            )
            else:
                names = [
                    (f"class {s['name']}" + (f" [{', '.join(m['name'] for m in s.get('methods', [])[:8])}]" if s.get("methods") else ""))
                    if s["kind"] == "class" else f"{s['kind']} {s['name']}"
                    for s in syms if s["kind"] != "syntax_error"
                ]
                lines.append(f"{rel}: " + (", ".join(names[:14]) if names else f"({len(text.splitlines())} lines)"))
        if sym_query:
            return "\n\n".join(matched_bodies[:6]) if matched_bodies else f"Symbol '{sym_query}' not found under {target}."
        out = "\n".join(lines)
        return out[:24000] if out else f"No code files found under {target}."

    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return Failed(f"Error reading {target}: {exc}")
    syms = _py_symbols(text) if target.suffix.lower() == ".py" else _generic_symbols(text)
    if sym_query:
        for s in syms:
            for c in [s] + (s.get("methods") or []):
                if sym_query in (c["name"], c["qualname"]):
                    body = text[c["offset"]:c["end_offset"]]
                    if len(body) > 16000:
                        body = body[:16000] + "\n...[truncated at 16000 chars; use read_file with offset]"
                    return f"{target} :: {c['qualname']} (lines {c['line']}-{c['end_line']}, offset={c['offset']}, end_offset={c['end_offset']})\n\n{body}"
        return f"Symbol '{sym_query}' not found in {target}."

    lines = [f"Outline of {target} ({len(text.splitlines())} lines, {len(text)} chars):"]
    for s in syms:
        lines.append(f"  L{s['line']}-{s['end_line']} (offset={s['offset']}): {s['kind']} {s.get('signature', s['name'])}")
        for m in s.get("methods") or []:
            lines.append(f"    L{m['line']}-{m['end_line']} (offset={m['offset']}): def {m['signature']}")
    return "\n".join(lines)[:24000]


def code_references(path: str, symbol: str, context_lines: int = 1) -> str:
    target = Path(path).resolve()
    if not target.exists():
        return Failed(f"Error: {path} does not exist.")
    ident = (symbol or "").strip()
    if not ident:
        return Failed("Error: symbol must be non-empty.")
    ctx = max(0, min(5, int(context_lines or 1)))
    pat = re.compile(r"(?<!\w)" + re.escape(ident) + r"(?!\w)")
    defs, refs = [], []
    for f in _iter_code_files(target, max_files=350):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if ident not in text:
            continue
        offsets = _line_char_offsets(text)
        lines = text.splitlines()
        def_lines = set()
        if f.suffix.lower() == ".py":
            try:
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == ident:
                        def_lines.add(node.lineno)
            except SyntaxError:
                pass
        for idx, line in enumerate(lines, 1):
            if not pat.search(line):
                continue
            lo = max(1, idx - ctx)
            hi = min(len(lines), idx + ctx)
            snippet = "\n".join(f"  {'>' if ln == idx else ' '} {ln}: {lines[ln - 1][:160]}" for ln in range(lo, hi + 1))
            entry = f"{f}:{idx} (offset={offsets[idx - 1]})\n{snippet}"
            if idx in def_lines or re.match(rf"^\s*(?:def|async\s+def|class|function|interface|type|struct|fn)\s+{re.escape(ident)}\b", line):
                defs.append(entry)
            else:
                refs.append(entry)
            if len(defs) + len(refs) >= 80:
                break
        if len(defs) + len(refs) >= 80:
            break
    if not defs and not refs:
        return f"No occurrences of '{ident}' found in {target}."
    parts = []
    if defs:
        parts.append(f"Definitions ({len(defs)}):\n" + "\n".join(defs[:25]))
    if refs:
        parts.append(f"References ({len(refs)}):\n" + "\n".join(refs[:55]))
    return json.dumps({"symbol": ident, "definitions": len(defs), "references": len(refs)}, ensure_ascii=False) + "\n\n" + "\n\n".join(parts)
