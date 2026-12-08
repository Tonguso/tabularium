"""No undefined names anywhere in the runtime (2026-10-11).

Why: the 2026-10-11 dedup moved 21 handlers into agent_core/shared_handlers.SharedHandlers and left two references per
agent bare (`{_language_hint(text)}` in an f-string, `_kill_headless_outlook` as a callback); every foreground message
failed with NameError for sixteen minutes (tasks 901-903). The same review found `_background` bare in Cato's delegate
tool since 2026-10-10, waiting for the next accept. Python only resolves a global name when the line runs, so a test
that executes some paths proves nothing about the rest. This test resolves every name statically, pyflakes-style: a
Load of a name that no scope in the file binds and that is not a builtin fails, for every runtime file and every agent.
Rebinding through module __getattr__ or exec would hide a name from this check; neither is used (see
test_namespace_integrity).

2026-12-08: the check is per scope. It used to accept a name bound in any scope of the file, so `import sys` inside
one function hid three other functions that used `sys` with no import: the taskbar icon did nothing for four days.
A name a scope reads from the module must be bound at module level (or declared global where it is bound)."""
import builtins, symtable, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
FILES = sorted((ROOT / "src" / "tabularium").rglob("*.py"))
BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__spec__", "__builtins__"}


def scopes(table):
    yield table
    for child in table.get_children():
        yield from scopes(child)


def undefined(source, name="<source>"):
    """(name, scope, line of the scope) for every name a scope reads from the module that the module never binds."""
    top = symtable.symtable(source, name, "exec")
    module = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
    for table in scopes(top):
        module |= {s.get_name() for s in table.get_symbols()
                   if s.is_declared_global() and (s.is_assigned() or s.is_imported())}
    return sorted({(s.get_name(), table.get_name(), table.get_lineno())
                   for table in scopes(top) for s in table.get_symbols()
                   if s.is_referenced() and (s.is_global() or table is top)
                   and s.get_name() not in module and s.get_name() not in BUILTINS})


class UndefinedNames(unittest.TestCase):
    def test_every_loaded_name_is_bound_where_it_is_read(self):
        found = {str(p.relative_to(ROOT)): undefined(p.read_text(encoding="utf-8"), str(p)) for p in FILES}
        problems = {path: names for path, names in found.items() if names}
        self.assertEqual(problems, {}, f"names used but never bound (NameError waiting to happen): {problems}")

    def test_an_import_inside_one_function_does_not_cover_another(self):
        source = "def a():\n    import sys\n    return sys.platform\n\ndef b():\n    return sys.platform\n"
        self.assertEqual(undefined(source), [("sys", "b", 5)])

    def test_a_bare_name_and_a_callback_are_seen(self):
        source = "def a(text):\n    return f'{_hint(text)}', run(_kill)\n\ndef run(f):\n    return f()\n"
        self.assertEqual([n for n, _, _ in undefined(source)], ["_hint", "_kill"])

    def test_a_global_bound_in_a_function_counts(self):
        self.assertEqual(undefined("def a():\n    global x\n    x = 1\n\ndef b():\n    return x\n"), [])


if __name__ == "__main__":
    unittest.main()
