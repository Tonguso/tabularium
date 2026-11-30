"""An agent is a folder of data; this builds the running object from it.

The folder holds what is that agent's own: SKILL.md (its identity), memory.md, skills/, routing.json and its records.
Which code runs it is decided by the roster: each agent names a role, and the role's module here (coordinator,
librarian, engineer, private) carries the role's default configuration, CONFIG, which names nobody. `identify` makes
it this agent's: the key, the names and the owner's name from the roster are written into the identity fields and
into every identity token of the texts (roster.fill). An optional agent.toml in the folder then overrides any field (the prompts, ports,
the voice), so the persona lives with the agent and the mechanism lives in the package. Unknown keys are refused: a
misspelt setting must not pass silently.
"""
import dataclasses
import importlib
import importlib.util
import re
import tomllib
from pathlib import Path

from tabularium.core import roster


def overrides(agent_dir) -> dict:
    path = Path(agent_dir) / "agent.toml"
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def configure(default, values: dict):
    """The role's default Config with the agent's own values applied, each coerced to the field's type."""
    fields = {f.name: f for f in dataclasses.fields(default)}
    unknown = sorted(set(values) - set(fields))
    if unknown:
        raise ValueError("agent.toml: unknown setting(s) " + ", ".join(unknown))
    if {"role", "name", "display"} & set(values):
        raise ValueError("agent.toml: the agent's key, name and role are in the home's roster.json (display is "
                         "display_name there), not in this file; delete the line")
    changes = {}
    for key, value in values.items():
        current = getattr(default, key)
        if isinstance(current, (tuple, frozenset)):
            if not isinstance(value, list):
                raise ValueError(f"agent.toml: {key} must be a list, not {type(value).__name__}")
            sample = next(iter(current), None)
            if isinstance(sample, tuple):                      # a list of lists, each the shape of the default's
                if any(not isinstance(v, list) or len(v) != len(sample) for v in value):
                    raise ValueError(f"agent.toml: every item of {key} must be a list of {len(sample)}")
                value = tuple(tuple(v) for v in value)
            else:
                kind = type(sample) if sample is not None else str
                if any(not isinstance(v, kind) or isinstance(v, bool) != isinstance(sample, bool) for v in value):
                    raise ValueError(f"agent.toml: every item of {key} must be {kind.__name__}")
                value = tuple(value) if isinstance(current, tuple) else frozenset(value)
        elif isinstance(current, dict):
            if not isinstance(value, dict):
                raise ValueError(f"agent.toml: {key} must be a table, not {type(value).__name__}")
            value = dict(current, **value)
        elif isinstance(current, bool) and not isinstance(value, bool) or \
                isinstance(current, int) and not isinstance(current, bool) and (not isinstance(value, int) or isinstance(value, bool)) or \
                isinstance(current, str) and not isinstance(value, str):
            raise ValueError(f"agent.toml: {key} must be {type(current).__name__}, not {type(value).__name__}")
        if key.endswith("_port") and not 0 < value < 65536:
            raise ValueError(f"agent.toml: {key} must be a port number (1-65535)")
        changes[key] = value
    return dataclasses.replace(default, **changes)


def token_env(role, cast):
    """The environment variable that holds an agent's bot token: its role's default, under its own key."""
    default = importlib.import_module(f"tabularium.agents.{role.entry}").CONFIG
    return roster.fill(default.token_env, role, cast)


_WHEN = re.compile(r"\[\[(coordinator|private|librarian|engineer):(.*?)\]\]", re.S)


def present(value, cast):
    """`value` with every `[[role:text]]` span reduced to its text when the installation has an agent in that role,
    and removed when it has none: a default text may speak of another role only where that role exists. Strings
    inside lists, tuples, sets and dicts are treated too."""
    if isinstance(value, str):
        return _WHEN.sub(lambda m: m.group(2) if cast.by_role(m.group(1)) else "", value) if "[[" in value else value
    if isinstance(value, dict):
        return {key: present(item, cast) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return type(value)(present(item, cast) for item in value)
    return value


def identify(default, role, values=None, cast=None):
    """The role's default Config as the configuration of the agent `role`: its identity from the roster, its texts
    kept to the roles the installation has and filled with its names, the other agents' tokens as the ones it must
    never poll, then the folder's agent.toml."""
    cast = cast or roster.current()
    fields = {f.name: roster.fill(present(getattr(default, f.name), cast), role, cast) for f in dataclasses.fields(default)}
    fields.update(name=role.name, role=role, display=role.display,
                  shared_token_envs=tuple(token_env(other, cast) for other in cast.agents if other.name != role.name))
    return configure(dataclasses.replace(default, **fields), values or {})


class ModuleAgent:
    """A module that *is* the agent: its own names first, then its `runtime`; assignments go to the runtime. The form
    the entry-point files had until 2026-11-08 (module-level helpers over a runtime object)."""

    def __init__(self, module):
        object.__setattr__(self, "_module", module)

    def __getattr__(self, name):
        module = object.__getattribute__(self, "_module")
        return getattr(module, name) if hasattr(module, name) else getattr(module.runtime, name)

    def __setattr__(self, name, value):
        setattr(object.__getattribute__(self, "_module").runtime, name, value)


def build(agent_dir, name=None):
    """The agent for this folder: the role module's App over the role's Config with the folder's agent.toml applied.
    Reads the environment (its bot token, its background-task id) as the entry points always did."""
    agent_dir = Path(agent_dir).resolve()
    role = roster.role(name or agent_dir.name)
    name = role.name
    own = agent_dir / "agent.py"
    if own.exists():
        # A bespoke agent: the folder carries its own role module. It defines build(agent_dir, overrides) or a
        # ready `runtime`; the slot still decides its records' shape. The test suite's scripted workers use this.
        spec = importlib.util.spec_from_file_location(f"tabularium_agent_{name}", own)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if hasattr(module, "build"):
            return module.build(agent_dir, overrides(agent_dir))
        return ModuleAgent(module)
    module = importlib.import_module(f"tabularium.agents.{role.entry}")
    return module.build(agent_dir, overrides(agent_dir), role)
