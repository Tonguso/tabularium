"""Storage rules for durable programs, shared by file tools and requirement checks."""
import ast
import os
from pathlib import Path
import re
import sys


def reusable(path, agent_dir):
    try:
        rel = Path(path).resolve().relative_to(Path(agent_dir).resolve())
    except ValueError:
        return False
    return len(rel.parts) > 1 and rel.parts[0].lower() in {'scripts', 'tools', 'skills'} and (
        rel.suffix.lower() in {'.py', '.ps1', '.bat', '.cmd', '.sh', '.js', '.mjs', '.ts'})


def temporary(value):
    return isinstance(value, str) and bool(re.search(r'(?i)(?:^|[/\\])scratch(?:[/\\]|$)', value))


def check_source(path, text, agent_dir):
    if not reusable(path, agent_dir):
        return
    if Path(path).suffix.lower() == '.py':
        tree = ast.parse(text, filename=str(path))
        values = ((node.lineno, node.value) for node in ast.walk(tree) if isinstance(node, ast.Constant))
    else:
        values = enumerate(text.splitlines(), 1)
    for line, value in values:
        if temporary(value):
            raise ValueError(f'{Path(path).name}:{line} depends on scratch. Keep installed dependencies in tools, '
                             'pass inputs explicitly and use TABULARIUM_SCRATCH for disposable output.')


def check_command(argv, artifact):
    """Keep the selected interpreter and test, running outside the author's working directory."""
    if not re.fullmatch(r'(?i)python(?:\d+(?:\.\d+)?)?(?:\.exe)?', Path(argv[0]).name):
        raise ValueError('Verify a reusable Python tool with a Python assertion script or python -c.')
    args = list(argv[1:])
    while args:
        if args[0] in ('-B', '-I', '-s', '-E', '-u', '-Xutf8'):
            args.pop(0)
        elif args[:2] == ['-X', 'utf8']:
            del args[:2]
        else:
            break
    if not args or (args[0] not in ('-c', '{artifact}') and not args[0].lower().endswith('.py')):
        raise ValueError('Provide a Python assertion script or -c and the delivered tool as {artifact}.')
    if args[0] not in ('-c', '{artifact}'):
        args[0] = str(Path(args[0]).resolve())
    return [argv[0], '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve()), str(artifact), *args]


def run_check():
    """A reproducibility check for Python, not a security sandbox."""
    import runpy
    import tempfile

    artifact = Path(sys.argv[1]).resolve()
    args = sys.argv[2:]
    original = Path.cwd()
    folder = tempfile.TemporaryDirectory()
    executed = False
    denied = []

    def observe(event, values):
        nonlocal executed
        if event == 'exec' and values[0].co_filename == str(artifact):
            executed = True
        if event in ('open', 'os.listdir', 'os.scandir', 'os.chdir', 'sqlite3.connect'):
            name = values[0] if values else None
            if isinstance(name, (str, bytes)) and temporary(os.path.realpath(os.fsdecode(name))):
                denied.append(str(name))
                raise PermissionError('Verification cannot depend on scratch: ' + str(name))

    try:
        os.chdir(folder.name)
        os.environ['TABULARIUM_SCRATCH'] = folder.name
        sys.path.append(str(artifact.parent))
        sys.addaudithook(observe)
        try:
            if args[0] == '-c':
                sys.argv = ['-c', *args[2:]]
                exec(compile(args[1], '<string>', 'exec'), {'__name__': '__main__'})
            else:
                sys.argv = args
                runpy.run_path(args[0], run_name='__main__')
        except SystemExit as exc:
            if exc.code:
                raise
        if denied or not executed:
            raise RuntimeError('Test must execute the delivered Python file without scratch dependencies.')
    finally:
        os.chdir(original)
        folder.cleanup()


if __name__ == '__main__':
    run_check()
