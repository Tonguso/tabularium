"""Every function the dashboard's scripts call by a bare name exists.

The page's scripts are plain files with no build step, so a call to a name nobody defined is found only when
that line runs in a browser: one such call in the scorecard made every refresh end in "link lost". The Python
runtime has tests/test_shared_handler_references.py for the same class; this is its counterpart for the page.
"""
import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "tabularium" / "dashboard" / "static"

KEYWORDS = set("if for while switch catch function return typeof await new in of do else void delete throw "
               "async super import".split())
BROWSER = set("File Number String Boolean Object Array Date Math JSON Set Map Promise Error Option Event Blob URL "
              "URLSearchParams FormData FileReader Audio Image Notification EventSource AbortController "
              "MediaRecorder MediaSource WebSocket Intl RegExp Symbol Uint8Array Float32Array TextDecoder "
              "TextEncoder fetch setTimeout clearTimeout setInterval clearInterval requestAnimationFrame "
              "cancelAnimationFrame parseInt parseFloat isNaN isFinite encodeURIComponent decodeURIComponent "
              "alert confirm prompt atob btoa structuredClone queueMicrotask getComputedStyle matchMedia "
              "IntersectionObserver ResizeObserver MutationObserver CustomEvent AudioContext".split())

NAME = r"[A-Za-z_$][\w$]*"


def without_text(source):
    """The script with comments and the contents of quoted strings removed (template literals keep their code)."""
    out, i, n, depth = [], 0, len(source), []  # depth: brace counts of the open ${ } of template literals

    def closed(start, quote):
        j = start
        while j < n and source[j] != quote:
            j += 2 if source[j] == "\\" else 1
        return j + 1

    def template(start):
        """Skip template text from start; stop after the closing backtick or after a ${ that opens code."""
        j = start
        while j < n and source[j] != "`":
            if source.startswith("${", j):
                depth.append(0)
                return j + 2
            j += 2 if source[j] == "\\" else 1
        return j + 1

    while i < n:
        c = source[i]
        if source.startswith("//", i):
            i = source.find("\n", i) if "\n" in source[i:] else n
        elif source.startswith("/*", i):
            i = source.find("*/", i) + 2
        elif c in "'\"":
            out.append("''")
            i = closed(i + 1, c)
        elif c == "`":
            out.append("''")
            i = template(i + 1)
        elif c == "/" and re.search(r"(^|[(,=:\[!&|?{};\n]|\breturn)\s*$", "".join(out[-12:])):
            j, in_class = i + 1, False  # a regular expression, not a division
            while j < n and (source[j] != "/" or in_class):
                in_class = source[j] == "[" or (in_class and source[j] != "]")
                j += 2 if source[j] == "\\" else 1
            out.append("''")
            i = j + 1
        elif depth and c in "{}":
            depth[-1] += 1 if c == "{" else -1
            if depth[-1] < 0:
                depth.pop()
                i = template(i + 1)
            else:
                out.append(c)
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


class DashboardScriptNames(unittest.TestCase):
    def test_every_called_name_is_defined(self):
        code = "\n".join(without_text(p.read_text(encoding="utf-8")) for p in sorted(STATIC.glob("*.js")))
        called = set(re.findall(rf"(?<![\w$.])({NAME})\s*\(", code))
        declared = set(re.findall(rf"\bfunction\s+({NAME})", code))
        declared |= set(re.findall(rf"({NAME})\s*\([^()]*\)\s*\{{", code))  # a method written name(args) and a body
        # A name that also stands somewhere without a call is a binding: a parameter, a variable, a callback.
        bound = set(re.findall(rf"(?<![\w$.])({NAME})(?![\w$]|\s*\()", code))
        missing = sorted(called - declared - bound - KEYWORDS - BROWSER)
        self.assertEqual(missing, [], "called in the dashboard scripts but defined nowhere")

    def test_the_check_sees_a_missing_name(self):
        code = without_text("function a(){return b()+c('b(')}")
        called = set(re.findall(rf"(?<![\w$.])({NAME})\s*\(", code))
        self.assertEqual(called - {"a"} - KEYWORDS, {"b", "c"})


if __name__ == "__main__":
    unittest.main()
