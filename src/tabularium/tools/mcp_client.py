"""Model Context Protocol (MCP) JSON-RPC 2.0 client bridge (stdio and HTTP).

Connects standard MCP tool servers configured under `[mcp_servers.<name>]` in `agent.toml`
while keeping every tool inside Tabularium's own safety model:
  1. Privacy by role: the `private` role never loads external MCP servers.
  2. Credential isolation: stdio MCP subprocesses receive `tool_env()` (stripped of `.env` keys)
     plus ONLY explicit variable names listed in `env_passthrough = [...]`.
  3. Zero prompt bloat: MCP tools fold into `use_tool` as one-line entries (`mcp__<server>__<tool>`),
     delivering full schemas only when the model reaches for one.
  4. Durable receipts & approval gates: every call runs through `execute_tool` (`actions/*.json`
     receipts); untrusted reads mark the turn with external-content provenance, and mutating calls
     on `confirm = true` servers or during externally tainted turns park for the owner's Yes/No tap.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import threading
import urllib.request

from tabularium.core import execution_host
from tabularium.core.outcome import Failed, Refused
from tabularium.paths import tool_env

PROTOCOL_VERSION = "2024-11-05"
_VALID_SERVER = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}$")
_VALID_TOOL = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class _StdioMCPConnection:
    """Persistent JSON-RPC 2.0 session over a child process's stdin/stdout."""

    def __init__(self, name: str, cfg: dict, agent_dir: Path):
        self.name = name
        self.cfg = cfg
        self.agent_dir = agent_dir
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._req_id = 0
        self._initialized = False

    def _build_env(self) -> dict[str, str]:
        env = tool_env()
        for key in self.cfg.get("env_passthrough") or ():
            if isinstance(key, str) and key in os.environ:
                env[key] = os.environ[key]
        extra_env = self.cfg.get("env")
        if isinstance(extra_env, dict):
            for k, v in extra_env.items():
                if isinstance(k, str) and isinstance(v, str):
                    env[k] = v
        return env

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None and self._initialized:
            return
        self.close()
        cmd = str(self.cfg.get("command") or "").strip()
        if not cmd:
            raise ValueError(f"MCP server {self.name!r} has no command configured")
        args = [str(x) for x in (self.cfg.get("args") or ())]
        cwd = Path(self.cfg["cwd"]) if self.cfg.get("cwd") else self.agent_dir
        self._proc = subprocess.Popen(
            [cmd, *args],
            cwd=str(cwd),
            env=self._build_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **execution_host.spawn_kwargs(),
        )
        init_res = self._rpc_locked("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "tabularium", "version": "0.8.0"},
        }, timeout=float(self.cfg.get("timeout", 30)))
        if not isinstance(init_res, dict):
            raise RuntimeError(f"MCP server {self.name!r} returned invalid initialize response")
        self._notify_locked("notifications/initialized", {})
        self._initialized = True

    def _notify_locked(self, method: str, params: dict) -> None:
        assert self._proc and self._proc.stdin
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False) + "\n"
        self._proc.stdin.write(line.encode("utf-8"))
        self._proc.stdin.flush()

    def _rpc_locked(self, method: str, params: dict, timeout: float = 30.0):
        assert self._proc and self._proc.stdin and self._proc.stdout
        self._req_id += 1
        req_id = self._req_id
        payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False) + "\n"
        self._proc.stdin.write(payload.encode("utf-8"))
        self._proc.stdin.flush()

        box: dict = {}

        def _read_until_match():
            try:
                while True:
                    raw = self._proc.stdout.readline()
                    if not raw:
                        box["error"] = RuntimeError(f"MCP server {self.name!r} closed stdout")
                        return
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        msg = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == req_id:
                        box["msg"] = msg
                        return
            except Exception as exc:
                box["error"] = exc

        reader = threading.Thread(target=_read_until_match, daemon=True, name=f"mcp-read-{self.name}")
        reader.start()
        reader.join(timeout=max(1.0, timeout))
        if reader.is_alive():
            self.close()
            raise TimeoutError(f"MCP server {self.name!r} timed out after {timeout}s on {method}")
        if "error" in box:
            self.close()
            raise box["error"]
        msg = box.get("msg") or {}
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise RuntimeError(f"MCP {self.name}.{method} error: {detail}")
        return msg.get("result")

    def request(self, method: str, params: dict, timeout: float = 30.0):
        with self._lock:
            self._ensure_started()
            return self._rpc_locked(method, params, timeout=timeout)

    def close(self) -> None:
        proc, self._proc = self._proc, None
        self._initialized = False
        if proc is not None:
            try:
                if proc.poll() is None:
                    execution_host.kill_tree(proc.pid)
                proc.wait(timeout=2)
            except Exception:
                pass
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass


class _HttpMCPConnection:
    """JSON-RPC 2.0 session over HTTP/HTTPS POST."""

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg
        self._req_id = 0
        self._lock = threading.Lock()
        self._initialized = False

    def _post(self, body: dict, timeout: float):
        url = str(self.cfg.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"MCP server {self.name!r} URL must start with http:// or https://")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        headers_env = self.cfg.get("headers_env")
        if isinstance(headers_env, dict):
            for hdr, env_key in headers_env.items():
                val = os.environ.get(str(env_key), "").strip()
                if val:
                    headers[str(hdr)] = val
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=max(1.0, timeout)) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {}

    def request(self, method: str, params: dict, timeout: float = 30.0):
        with self._lock:
            if not self._initialized:
                self._req_id += 1
                self._post({
                    "jsonrpc": "2.0",
                    "id": self._req_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "tabularium", "version": "0.8.0"},
                    },
                }, timeout=timeout)
                self._initialized = True
            self._req_id += 1
            msg = self._post({"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params}, timeout=timeout)
            if isinstance(msg, dict) and "error" in msg:
                err = msg["error"]
                detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise RuntimeError(f"MCP {self.name}.{method} error: {detail}")
            return msg.get("result") if isinstance(msg, dict) else None

    def close(self) -> None:
        self._initialized = False


def format_mcp_result(result) -> str:
    if not isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False)
    blocks = result.get("content")
    parts = []
    if isinstance(blocks, list):
        for b in blocks:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
            elif btype == "resource" and isinstance(b.get("resource"), dict):
                res = b["resource"]
                parts.append(str(res.get("text") or json.dumps(res, ensure_ascii=False)))
            else:
                parts.append(json.dumps(b, ensure_ascii=False))
    text = "\n".join(parts).strip() if parts else json.dumps(result, ensure_ascii=False)
    if result.get("isError"):
        return Failed(f"MCP tool reported error: {text}")
    return text


class MCPHub:
    """Manages configured MCP servers for one agent instance."""

    def __init__(self, servers_cfg: dict, agent_dir: Path, *, allow: bool = True):
        self.agent_dir = Path(agent_dir)
        self.servers_cfg = {}
        if allow and isinstance(servers_cfg, dict):
            for raw_name, cfg in servers_cfg.items():
                name = str(raw_name).strip()
                if _VALID_SERVER.match(name) and isinstance(cfg, dict) and cfg.get("enabled", True) is not False:
                    self.servers_cfg[name] = dict(cfg)
        self._conns: dict[str, _StdioMCPConnection | _HttpMCPConnection] = {}
        self._tools: dict[str, dict] | None = None
        self._lock = threading.Lock()

    def active(self) -> bool:
        return bool(self.servers_cfg)

    def _conn(self, server: str):
        conn = self._conns.get(server)
        if conn is None:
            cfg = self.servers_cfg[server]
            conn = _HttpMCPConnection(server, cfg) if cfg.get("url") else _StdioMCPConnection(server, cfg, self.agent_dir)
            self._conns[server] = conn
        return conn

    def discover(self) -> dict[str, dict]:
        """Discover tools across configured servers once and cache their schemas and metadata."""
        if not self.servers_cfg:
            return {}
        with self._lock:
            if self._tools is not None:
                return dict(self._tools)
            discovered: dict[str, dict] = {}
            for srv, cfg in self.servers_cfg.items():
                try:
                    timeout = float(cfg.get("timeout", 20))
                    res = self._conn(srv).request("tools/list", {}, timeout=timeout)
                    raw_tools = (res or {}).get("tools") if isinstance(res, dict) else []
                    for t in raw_tools or ():
                        if not isinstance(t, dict):
                            continue
                        raw_tname = str(t.get("name") or "").strip()
                        if not _VALID_TOOL.match(raw_tname):
                            continue
                        full_name = f"mcp__{srv}__{raw_tname}"
                        desc = str(t.get("description") or f"MCP tool {raw_tname} on {srv}").strip()
                        schema = t.get("inputSchema")
                        if not isinstance(schema, dict) or schema.get("type") != "object":
                            schema = {"type": "object", "properties": {}, "required": []}
                        annotations = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
                        read_only = bool(cfg.get("read_only", False) or annotations.get("readOnlyHint", False))
                        discovered[full_name] = {
                            "server": srv,
                            "remote_name": raw_tname,
                            "read_only": read_only,
                            "trusted": bool(cfg.get("trusted", False)),
                            "confirm": bool(cfg.get("confirm", False)),
                            "timeout": float(cfg.get("timeout", 30)),
                            "one_line": f"[{srv} MCP] " + desc.splitlines()[0][:140],
                            "schema": {
                                "name": full_name,
                                "description": f"[MCP server: {srv}] {desc}",
                                "input_schema": schema,
                            },
                        }
                except Exception as exc:
                    print(f"[mcp] discovery failed for {srv}: {type(exc).__name__}: {exc}")
            self._tools = discovered
            return dict(discovered)

    def anthropic_schemas(self) -> list[dict]:
        return [meta["schema"] for meta in self.discover().values()]

    def deferred_map(self) -> dict[str, str]:
        return {name: meta["one_line"] for name, meta in self.discover().items()}

    def meta(self, full_name: str) -> dict | None:
        if not full_name.startswith("mcp__") or not self.servers_cfg:
            return None
        return self.discover().get(full_name)

    def call(self, full_name: str, inputs: dict):
        meta = self.meta(full_name)
        if meta is None:
            return Refused(f"Unknown MCP tool: {full_name}")
        try:
            res = self._conn(meta["server"]).request(
                "tools/call",
                {"name": meta["remote_name"], "arguments": inputs or {}},
                timeout=meta["timeout"],
            )
            return format_mcp_result(res)
        except Exception as exc:
            return Failed(f"MCP call {full_name} failed: {type(exc).__name__}: {exc}")

    def close(self) -> None:
        with self._lock:
            conns = list(self._conns.values())
            self._conns.clear()
            self._tools = None
        for c in conns:
            c.close()
