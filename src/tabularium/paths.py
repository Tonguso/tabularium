"""Where an installation lives: code in the package, state in the home folder.

The home folder holds everything that is the owner's: one folder per agent (its identity, memory, skills and records),
the configuration (.env, POLICY.md), the logs and the dashboard's state files. It is TABULARIUM_HOME when that is set,
otherwise the current directory; the command-line entry point sets the variable before anything is imported, and
passes it to every child process, so one installation never reads another's records.
"""
import os
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent


def home() -> Path:
    return Path(os.environ.get("TABULARIUM_HOME") or os.getcwd()).resolve()


def agent_dir(name) -> Path:
    return home() / name


def logs() -> Path:
    return home() / "logs"


def _prepend_interpreter_path(env: dict) -> None:
    exe_dir = Path(sys.executable).resolve().parent
    prepend = [str(p) for p in (exe_dir, exe_dir / "Scripts") if p.is_dir()]
    if prepend:
        existing = [p for p in env.get("PATH", "").split(os.pathsep) if p and p.lower() not in {x.lower() for x in prepend}]
        env["PATH"] = os.pathsep.join([*prepend, *existing])


def tool_env() -> dict:
    """The environment for a process the model directs (a command, a test run, a script of the agent's own): this
    process's, without anything the home's settings file defines. Until 2026-11-23 every such process inherited
    every agent's bot token, mail key and model key, so one `Get-ChildItem env:` put them in a transcript and any
    program a command started could read them. The runtime's own children (workers, the dashboard) keep them."""
    from tabularium import config
    root = home()
    settings = {key.upper() for key in config.settings_keys(root)}
    env = {key: value for key, value in os.environ.items() if key.upper() not in settings}
    shared_scripts = root / "scripts"
    if shared_scripts.is_dir():
        s_str = str(shared_scripts)
        cur_py = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p and p != s_str]
        env["PYTHONPATH"] = os.pathsep.join([s_str, *cur_py])
    _prepend_interpreter_path(env)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


def child_env(home_dir=None, **extra) -> dict:
    """The environment for a process this installation starts: the same home, the package importable whether or
    not it is installed (its parent folder leads PYTHONPATH), the interpreter's own folder and Scripts folder on PATH
    so bare `python` and installed tools run instead of OS stubs, plus whatever the caller adds. `home_dir` names another
    installation for a child that must not read this one (an isolated evaluation run)."""
    env = dict(os.environ, **{k: str(v) for k, v in extra.items()})
    env["TABULARIUM_HOME"] = str(Path(home_dir).resolve() if home_dir else home())
    src = str(PACKAGE.parent)
    current = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p and p != src]
    env["PYTHONPATH"] = os.pathsep.join([src, *current])
    _prepend_interpreter_path(env)
    return env
