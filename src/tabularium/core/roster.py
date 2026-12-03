"""Who the agents of an installation are: the roster file, and the roles the framework knows.

Two things are kept apart here. A *role* is the framework's: coordinator, private, librarian, engineer, each with a
role module under tabularium.agents and the behaviour flags below (who delegates, who has a budget of their own, how
many workers). An *identity* is the installation's: which roles it runs, under which folder key, with which name,
title and picture, and what the owner is called. Identities live only in `<home>/roster.json`, written by
`tabularium init`; no name, title or number of agents is in the package.

Until 2026-11-30 this module was a table of four named agents, and the dashboard, the prompts and the tests each
typed the names again, so every installation showed and addressed the author's own agents whatever its owner had
set up. Now an entry point reads the roster once and fails loudly, with the command to run, when it is missing or
wrong; nothing falls back to a built-in list.

    {"version": 1,
     "owner": {"name": "Sam", "never_written": []},
     "agents": [{"key": "portia", "role": "coordinator", "display_name": "Portia", "short_name": "Portia",
                 "title": "Chief of staff", "avatar": "", "handle": "portia"}]}

`key` is the agent's folder under the home, the prefix of its environment variables and its id in records and URLs.
`short_name` is what the other agents and the owner call it. `handle` (optional, the key when absent) is the word a
coordinator uses to address it in a delegation and the value its requests are recorded under. `avatar` is a picture
inside the home, or empty for a drawn monogram. The order of the list is the display order. A role appears at most
once: delegation addresses "the librarian", not one of several. `owner.never_written` (optional) lists spellings of
the owner's name that every outgoing message replaces with the name (a transliteration the owner does not use).
"""
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

VERSION = 1
FILE = "roster.json"
SINGLETON_ROLES = ("coordinator", "private")
# What each role may do. The flags are the framework's and are not settable per installation.
BEHAVIOUR = {
    "coordinator": dict(),
    "private": dict(delegates=False, learns=False),          # in a private conversation "you're wrong" is the conversation
    "librarian": dict(delegates=False, owner_budget=False, request_table="research_requests", workers=2),
    "engineer": dict(delegates=False, owner_budget=False, request_table="engineering_requests", workers=2),
}
_KEY = re.compile(r"[a-z][a-z0-9_]*\Z")
_TEXT = ("display_name", "short_name", "title")


class RosterError(ValueError):
    """The roster file is missing or wrong. The message says which file and what to run."""


@dataclass(frozen=True)
class Role:
    """One agent of this installation: its identity from the roster and its role's behaviour."""
    name: str                     # the key: folder, environment prefix, id in records
    delegates: bool = True        # owns requests to the delegates: parking, delivery gate, scorecard
    owner_budget: bool = True     # own project allowance; delegates run under the caller's cap
    request_table: str = ""       # the caller-side table that maps a delegate request to a local task
    workers: int = 1              # parallel background jobs
    entry: str = ""               # the role: the module under tabularium.agents that builds this agent
    learns: bool = True           # the owner's corrections start a diagnosis and lessons go through the lesson tool
    display: str = ""             # the name shown to the owner
    short: str = ""               # what the owner and the other agents call it
    title: str = ""               # one line under the name on the dashboard
    avatar: str = ""              # a picture inside the home, or empty
    handle: str = ""              # how a coordinator addresses it in a delegation

    @property
    def env_var(self) -> str:
        return f"{self.name.upper()}_BACKGROUND_TASK"


@dataclass(frozen=True)
class Roster:
    path: Path
    owner: str
    agents: tuple                 # of Role, in display order
    never_written: tuple = ()     # spellings of the owner's name that outgoing text replaces with `owner`

    def keys(self) -> tuple:
        return tuple(agent.name for agent in self.agents)

    def find(self, key):
        return next((agent for agent in self.agents if agent.name == key), None)

    def role(self, key) -> Role:
        agent = self.find(key)
        if agent is None:
            raise RosterError(f"Unknown agent {key!r}; the roster at {self.path} has {', '.join(self.keys()) or 'no agents'}")
        return agent

    def by_role(self, role):
        """The agent that fills a role in this installation, or None when it runs without one."""
        return next((agent for agent in self.agents if agent.entry == role), None)

    def by_handle(self, handle):
        return next((agent for agent in self.agents if agent.handle == handle), None)


def path(home=None) -> Path:
    """The roster file of a home. For this process's own home (none given) TABULARIUM_ROSTER names it when set: a
    test suite brings its own cast and never reads the one of the installation it happens to run in."""
    if home is not None:
        return Path(home).resolve() / FILE
    named = os.environ.get("TABULARIUM_ROSTER")
    if named:
        return Path(named).resolve()
    from tabularium import paths
    return paths.home() / FILE


def _setup(file) -> str:
    return f"Create it with: tabularium --home {file.parent} init <role> --name <name>   (roles: {', '.join(BEHAVIOUR)})"


def parse(data, file) -> Roster:
    """A validated roster from the file's decoded content. Every fault names the file and the field."""
    def bad(what):
        return RosterError(f"{file}: {what}")
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise bad(f"version must be {VERSION}")
    owner = data.get("owner")
    if not isinstance(owner, dict) or not isinstance(owner.get("name"), str) or not owner["name"].strip():
        raise bad('owner.name must say what the agents call their owner')
    never_written = owner.get("never_written", [])
    if not isinstance(never_written, list) or any(not isinstance(item, str) or not item.strip() for item in never_written):
        raise bad("owner.never_written must be a list of spellings")
    if sorted(set(owner) - {"name", "never_written"}):
        raise bad("owner has unknown field(s) " + ", ".join(sorted(set(owner) - {"name", "never_written"})))
    entries = data.get("agents")
    if not isinstance(entries, list):
        raise bad("agents must be a list")
    agents = []
    for index, entry in enumerate(entries):
        where = f"agents[{index}]"
        if not isinstance(entry, dict):
            raise bad(f"{where} must be an object")
        key, role = entry.get("key"), entry.get("role")
        if not isinstance(key, str) or not _KEY.match(key):
            raise bad(f"{where}.key must be lower-case letters, digits or underscores, starting with a letter")
        if role not in BEHAVIOUR:
            raise bad(f"{where}.role must be one of {', '.join(BEHAVIOUR)}")
        for name in _TEXT:
            if not isinstance(entry.get(name), str) or not entry[name].strip():
                raise bad(f"{where}.{name} must be text")
        avatar, handle = entry.get("avatar", ""), entry.get("handle", key)
        if not isinstance(avatar, str):
            raise bad(f"{where}.avatar must be a path inside the home, or empty")
        if not isinstance(handle, str) or not _KEY.match(handle):
            raise bad(f"{where}.handle must be lower-case letters, digits or underscores, starting with a letter")
        unknown = sorted(set(entry) - {"key", "role", "avatar", "handle", *_TEXT})
        if unknown:
            raise bad(f"{where} has unknown field(s) {', '.join(unknown)}")
        agents.append(Role(key, entry=role, display=entry["display_name"].strip(), short=entry["short_name"].strip(),
                           title=entry["title"].strip(), avatar=avatar.strip(), handle=handle, **BEHAVIOUR[role]))
    for what, values in (("key", [a.name for a in agents]),
                         ("role", [a.entry for a in agents if a.entry in SINGLETON_ROLES]),
                         ("handle", [a.handle for a in agents])):
        repeated = sorted({v for v in values if values.count(v) > 1})
        if repeated:
            raise bad(f"{what} {', '.join(repeated)} appears more than once")
    return Roster(Path(file), owner["name"].strip(), tuple(agents), tuple(never_written))


def load(file) -> Roster:
    file = Path(file)
    try:
        text = file.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise RosterError(f"This installation has no roster ({file}). " + _setup(file)) from None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RosterError(f"{file}: not valid JSON ({exc})") from None
    return parse(data, file)


_LOADED = {}


def current() -> Roster:
    """This installation's roster, read again whenever the file changes (an agent added while the dashboard runs)."""
    file = path()
    try:
        status = file.stat()
        stamp = (status.st_mtime_ns, status.st_size)
    except FileNotFoundError:
        _LOADED.pop(file, None)
        return load(file)                       # raises, with the command to run
    held = _LOADED.get(file)
    if held is None or held[0] != stamp:
        held = _LOADED[file] = (stamp, load(file))
    return held[1]


def agents() -> tuple:
    """The keys of this installation's agents, in display order."""
    return current().keys()


def role(key) -> Role:
    return current().role(key)


def find(key):
    return current().find(key)


def by_role(role_id):
    return current().by_role(role_id)


def role_of(role_id) -> Role:
    """The agent in a role, for code that cannot work without one."""
    agent = current().by_role(role_id)
    if agent is None:
        raise RosterError(f"This installation has no {role_id} ({current().path}). " + _setup(current().path))
    return agent


def owner() -> str:
    """What the agents and the dashboard call the owner."""
    return current().owner


def called(role_id, cast=None) -> str:
    """What the agent in a role is called in this installation; the role's own words ("the librarian") where nobody
    fills it, so a sentence about a role still reads when the installation runs without one."""
    agent = (cast or current()).by_role(role_id)
    return agent.short if agent else "the " + role_id


_TOKEN = re.compile(r"\{(owner|coordinator|private|librarian|engineer|KEY|key|name|short)\}")


def fill(value, me=None, cast=None):
    """`value` with its identity tokens filled from the roster: {owner} is the owner's name; {coordinator},
    {private}, {librarian} and {engineer} are what the agent in that role is called (see `called`); and, when the
    text belongs to one agent `me`, {KEY} and {key} are its key and {name} and {short} its names. Text that names
    someone is written with these tokens when it is a constant, and filled where it is used; text built in a
    function calls owner() or called() directly. Strings inside lists, tuples, sets and dicts are filled too; any
    other brace is left as it is, and so is a token of `me` when no agent is given."""
    cast = cast or current()

    def word(match):
        token = match.group(1)
        if token == "owner":
            return cast.owner
        if token in BEHAVIOUR:
            return called(token, cast)
        if me is None:
            return match.group(0)
        return {"KEY": me.name.upper(), "key": me.name, "name": me.display, "short": me.short}[token]
    if isinstance(value, str):
        return _TOKEN.sub(word, value) if "{" in value else value
    if isinstance(value, dict):
        return {key: fill(item, me, cast) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return type(value)(fill(item, me, cast) for item in value)
    return value


def add(home, entry, owner_name=None) -> Roster:
    """Append one agent to the home's roster, creating the file with its owner when there is none. Refuses a second
    agent in a role or under a key, by the same validation every reader applies."""
    file = path(home)
    if file.exists():
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    elif not (owner_name or "").strip():
        raise RosterError(f"{file} does not exist yet: say what the agents call you with --owner <name>")
    else:
        data = {"version": VERSION, "owner": {"name": owner_name.strip()}, "agents": []}
    if owner_name and owner_name.strip():
        data.setdefault("owner", {})["name"] = owner_name.strip()
    data.setdefault("agents", []).append(entry)
    roster = parse(data, file)
    file.parent.mkdir(parents=True, exist_ok=True)
    temporary = file.with_name(file.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, file)
    _LOADED.pop(file, None)
    return roster
