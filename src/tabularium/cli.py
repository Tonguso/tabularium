"""The `tabularium` command: every process of an installation starts here.

    tabularium [--home PATH] init <role> [--key KEY] [--name NAME] [--short NAME] [--title TEXT] [--owner NAME]
                                                    add an agent: its roster entry, its folder (SKILL.md, memory.md,
                                                    agent.toml) and, on a new home, .env and POLICY.md
    tabularium [--home PATH] run <agent>            run one agent in the foreground
    tabularium [--home PATH] dashboard              the local web page
    tabularium [--home PATH] supervisor             the process that owns the agents and the dashboard
    tabularium [--home PATH] status | restart [agent ...] | start | open
    tabularium [--home PATH] eval <agent> [...] | lessons [agent ...] | exam | review | corrections
    tabularium [--home PATH] replay <extract|run|report> <agent> [run_id]
    tabularium [--home PATH] release rollback <lesson-key>
    tabularium [--home PATH] worker <task> --agent DIR --role AGENT [--attempt ID]     (started by the task store)

The home folder is --home, else TABULARIUM_HOME, else the current directory. Its .env is loaded before anything else
is imported, and the variable is set so that every child process (workers, agents the supervisor starts) uses the same
home. A role is one of coordinator, private, librarian, engineer; an agent is named by its key in the home's
roster.json, which init writes (see tabularium.core.roster).
"""
import os
import shutil
import sys
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent / "templates"
LEGACY = {"status", "restart", "start", "open", "eval", "lessons", "exam", "review", "corrections"}


def supervisor_on_the_release(home):
    """Run the supervisor from the snapshot of the release that is running, as every agent and worker already runs,
    and return its exit code; None when this process is the one to run it (it is that snapshot, or the package is
    installed and has no checkout). The supervisor is told where the checkout is, because it tests and exports
    releases from there. Until 2026-12-22 the supervisor ran whatever the checkout held when it started: after a
    machine restart that was code no release had tested (2026-12-22 15:44: a commit refused the day before)."""
    import subprocess
    from tabularium.ops import release
    from tabularium.paths import child_env
    if release.REPO is None or (release.PACKAGE / release.MARKER).exists():
        return None
    src = release.snapshot(release.current(home), home)
    try:      # a release from before this arrangement would not know its checkout, and could test nothing
        knows = src is not None and release.CHECKOUT in (src / "tabularium" / "ops" / "release.py").read_text(encoding="utf-8")
    except OSError:
        knows = False
    if not knows:
        return None
    env = child_env(home, **{release.CHECKOUT: release.REPO})
    others = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p and p not in (str(src), str(release.PACKAGE.parent))]
    env["PYTHONPATH"] = os.pathsep.join([str(src), *others])
    return subprocess.call([sys.executable, "-m", "tabularium", "--home", str(home), "supervisor"], env=env, cwd=str(home),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


INIT_OPTIONS = ("--key", "--name", "--short", "--title", "--owner")


def init(home, argv, ask=None):
    """An agent of this installation: its entry in the home's roster, its folder from the templates, plus .env and
    POLICY.md if the home has none. Never overwrites a file and never renames an agent the roster already has.
    What the command line leaves out is asked with `ask(question)` when there is someone to ask, and otherwise
    taken from the key (the name) and the role (the title); only the owner's name has no default."""
    from tabularium.core import roster
    usage = (f"usage: tabularium init <role> [--key KEY] [--name NAME] [--short NAME] [--title TEXT] [--owner NAME]"
             f"   (roles: {', '.join(roster.BEHAVIOUR)})")
    options, rest = {}, list(argv)
    while len(rest) >= 3 and rest[-2] in INIT_OPTIONS:
        options[rest[-2][2:]] = rest[-1]
        rest = rest[:-2]
    if len(rest) != 1 or rest[0] not in roster.BEHAVIOUR or any(not value.strip() for value in options.values()):
        return usage
    role = rest[0]
    file = roster.path(home)
    cast = roster.load(file) if file.exists() else None
    held = cast.by_role(role) if cast else None
    slot = options.get("key") or (held.name if (held and role in roster.SINGLETON_ROLES) else role)
    if role in roster.SINGLETON_ROLES and held and held.name != slot:
        return f"{file} already has a {role}: {held.name}. One agent fills a {role} role."
    existing_slot = cast.find(slot) if cast else None
    if not existing_slot:
        def answer(option, question, default):
            given = options.get(option)
            if not given and ask:
                try:
                    given = ask(question)
                except EOFError:                    # a terminal that is not one after all: nobody answered
                    given = ""
            return (given or "").strip() or default
        # A folder made before the roster existed named its agent in agent.toml; that name is the one to keep.
        import tomllib
        earlier = home / slot / "agent.toml"
        known = tomllib.loads(earlier.read_text(encoding="utf-8")).get("display") if earlier.exists() else None
        name = answer("name", f"What is this {role} called? ", known if isinstance(known, str) and known.strip() else slot.capitalize())
        entry = {"key": slot, "role": role, "display_name": name, "short_name": answer("short", f"Its short name [{name}]: ", name),
                 "title": answer("title", f"Its title on the dashboard [{role.capitalize()}]: ", role.capitalize()), "avatar": ""}
        owner_name = None if cast else answer("owner", "What does it call you? ", "")
        try:
            roster.add(home, entry, owner_name or options.get("owner"))
        except roster.RosterError as exc:
            return str(exc)
    folder = home / slot
    written = [str(file)] if not existing_slot else []
    # The style core is read by every agent at start (agent_runtime.everyday_style_prompt); until 2026-11-27 init did
    # not write it, so an agent made by the Quickstart stopped at its first start.
    for name, template in (("SKILL.md", "SKILL.md"), ("memory.md", "memory.md"), ("agent.toml", "agent.toml"),
                           ("routing.json", "routing.json"),
                           ("skills/talk-like-a-human-being/runtime-core.md", "runtime-core.md")):
        target = folder / name
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            if template == "memory.md":         # its one heading carries the owner's name, as the roster gives it
                target.write_text(roster.fill((TEMPLATES / template).read_text(encoding="utf-8"), cast=roster.load(file)), encoding="utf-8")
            else:
                shutil.copyfile(TEMPLATES / template, target)
            written.append(str(target))
    for name, template in ((".env", "env.example"), ("POLICY.md", "POLICY.md")):
        target = home / name
        if not target.exists():
            shutil.copyfile(TEMPLATES / template, target)
            written.append(str(target))
    (home / "logs").mkdir(exist_ok=True)
    lines = ["Written:"] + ["  " + w for w in written] if written else [f"Nothing to write: {folder} and the home files exist."]
    return "\n".join(lines + ["", "Next: " + next_steps(home, slot)])


def next_steps(home, slot):
    """What a slot needs after init; the dashboard shows the same sentence for a slot that has no SKILL.md yet."""
    return (f"fill in {home / '.env'} (one model key; Telegram user id and bot token are optional for local dashboard mode), edit "
            f"{home / slot / 'SKILL.md'} so it describes you and the agent, then: tabularium --home {home} run {slot}")


def worker(argv):
    from tabularium.core import roster
    from tabularium.records.background_runtime import worker as run_worker
    if len(argv) < 5 or "--agent" not in argv or "--role" not in argv:
        return "usage: tabularium worker <task id> --agent <agent dir> --role <agent> [--attempt <id>]"
    attempt = argv[argv.index("--attempt") + 1] if "--attempt" in argv else None
    run_worker(int(argv[0]), Path(argv[argv.index("--agent") + 1]), roster.role(argv[argv.index("--role") + 1]), attempt)
    return None


def probe(argv):
    """One real turn of an agent on the source this process runs: its real prompt, tools, memory and routes, the
    self-test turn after a conversation, with its runtime records in the folder given. The supervisor runs it on the
    tested release before any process is replaced (ops/release.prove). The turn must be answered on the route the
    next live turn would try first; an answer from a fallback means that route failed. Prints one PROBE line."""
    import json
    from tabularium.core import roster
    if len(argv) != 2 or argv[0] not in roster.agents():
        return "usage: tabularium probe <agent> <runtime folder>"
    os.environ["TABULARIUM_PROBE_DIR"] = str(Path(argv[1]).resolve())
    from tabularium import paths
    from tabularium.agents import build
    from tabularium.models import provider_routing
    agent = build(paths.agent_dir(argv[0]), argv[0])
    agent.send_message = lambda *args, **kwargs: None
    expected = provider_routing.first_open(agent.AGENT_DIR)
    record = agent.run_selftest(follow_up=True)
    if record["ok"] and expected and record.get("route") != expected["kind"]:
        record.update(ok=False, error=f"answered on {record.get('route') or 'no route'}; {expected['kind']} did not answer")
    print("PROBE " + json.dumps(record, ensure_ascii=False))
    return None if record["ok"] else "probe failed: " + record["error"]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--home"] and len(argv) > 1:
        os.environ["TABULARIUM_HOME"] = str(Path(argv[1]).resolve())
        argv = argv[2:]
    elif argv and argv[0].startswith("--home="):
        os.environ["TABULARIUM_HOME"] = str(Path(argv[0][7:]).resolve())
        argv = argv[1:]
    from tabularium import config, paths
    home = paths.home()
    os.environ["TABULARIUM_HOME"] = str(home)
    config.load_env(home)
    command = argv[0] if argv else "help"
    rest = argv[1:]
    if command == "init":
        print(init(home, rest, input if sys.stdin and sys.stdin.isatty() else None))
    elif command == "run":
        from tabularium.core import roster
        if len(rest) != 1 or rest[0] not in roster.agents():
            sys.exit(f"usage: tabularium run <agent>   (one of {', '.join(roster.agents())})")
        from tabularium.core.agent_logging import start_logging
        start_logging(rest[0])
        from tabularium.agents import build
        build(paths.agent_dir(rest[0]), rest[0]).main()
    elif command == "dashboard":
        from tabularium.dashboard import server
        server.main()
    elif command == "supervisor":
        code = supervisor_on_the_release(home)
        if code is not None:
            sys.exit(code)
        from tabularium.ops import supervisor
        supervisor.main()
    elif command == "worker":
        message = worker(rest)
        if message:
            sys.exit(message)
    elif command == "probe":
        message = probe(rest)
        if message:
            sys.exit(message)
    elif command == "replay":
        from tabularium.learning import replay
        print(replay.cli_main(home, rest))
    elif command == "release":
        from tabularium.ops import release
        print(release.cli_main(home, rest))
    elif command in LEGACY:
        from tabularium.ops import agent_control
        agent_control.main(["start_all" if command == "start" else command] + rest)
    else:
        print(__doc__)
        if command not in ("help", "-h", "--help"):
            sys.exit(2)


if __name__ == "__main__":
    main()
