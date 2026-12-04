"""Subscription sign-in coordination. Persist status only, never OAuth URLs or tokens."""
from tabularium.paths import home as _home
from tabularium.models.openai_chatgpt import ChatGPTPlan
from tabularium.core import roster
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit
from tabularium.core.agent_runtime import atomic_json
from tabularium.models.subscription_runtime import (
    find_cli, subscription_env, auth_status, find_gemini_cli, gemini_subscription_env, gemini_auth_status,
)
ROOT = _home()
STATUS = ROOT/'dashboard/claude_login.json'


def report(status, message):
    atomic_json(STATUS, {'status':status,'message':message,'updated':time.time()})


def _open_auth_url(url: str) -> None:
    if hasattr(os, "startfile"):
        os.startfile(url)
    else:
        import webbrowser
        if not webbrowser.open(url):
            raise OSError("Could not open browser")


def connect_claude():
    status=auth_status()
    if status.get('loggedIn') and status.get('authMethod')=='claude.ai':
        return True
    cli=find_cli()
    if not cli:
        raise RuntimeError('Claude Code is not installed.')
    report('waiting','Complete the Claude authorization page. This one sign-in serves every agent.')
    proc=subprocess.Popen([cli,'auth','login','--claudeai'],env=subscription_env(),
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    opened=False
    def read_output():
        nonlocal opened
        for raw in iter(proc.stdout.readline,b''):
            line=re.sub(r'\x1b\[[0-9;]*[A-Za-z]','',raw.decode('utf-8','replace'))
            for url in re.findall(r'https://[^\s<>]+',line):
                host=(urlsplit(url).hostname or '').lower()
                if not opened and any(host==d or host.endswith('.'+d) for d in ('claude.ai','claude.com','anthropic.com')):
                    try:
                        _open_auth_url(url)
                        opened=True
                    except OSError:
                        report('waiting','Claude authorization could not open in the default browser. Check your default-browser setting.')
    reader=threading.Thread(target=read_output,daemon=True)
    reader.start()
    try:
        proc.wait(timeout=600)
    except subprocess.TimeoutExpired:
        proc.terminate();proc.wait(timeout=10)
        raise RuntimeError('Claude sign-in timed out. No connection was changed.')
    finally:
        reader.join(timeout=2)
        proc.stdout.close()
    status=auth_status()
    return bool(status.get('loggedIn') and status.get('authMethod')=='claude.ai')


def connect_gemini():
    status=gemini_auth_status()
    if status.get('loggedIn'):
        return True
    cli=find_gemini_cli()
    if not cli:
        raise RuntimeError('Antigravity CLI is not installed.')
    report('waiting','Complete the Google authorization page. This one sign-in serves every agent.')
    proc=subprocess.Popen([cli,'acp','--login'],env=gemini_subscription_env(),
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    opened=False
    def read_output():
        nonlocal opened
        for raw in iter(proc.stdout.readline,b''):
            line=re.sub(r'\x1b\[[0-9;]*[A-Za-z]','',raw.decode('utf-8','replace'))
            for url in re.findall(r'https://[^\s<>]+',line):
                host=(urlsplit(url).hostname or '').lower()
                if not opened and any(host==d or host.endswith('.'+d) for d in ('accounts.google.com','google.com','antigravity.google')):
                    try:
                        _open_auth_url(url)
                        opened=True
                    except OSError:
                        report('waiting','Google authorization could not open in the default browser. Check your default-browser setting.')
    reader=threading.Thread(target=read_output,daemon=True)
    reader.start()
    try:
        proc.wait(timeout=600)
    except subprocess.TimeoutExpired:
        proc.terminate();proc.wait(timeout=10)
        raise RuntimeError('Gemini sign-in timed out. No connection was changed.')
    finally:
        reader.join(timeout=2)
        proc.stdout.close()
    return bool(gemini_auth_status().get('loggedIn'))


def connect_all():
    for name in roster.agents():
        plan=ChatGPTPlan(name.capitalize())
        profile=plan.load() or {}
        if 'chatgpt.tokens.use.direct' not in profile.get('scopes',[]):
            report('waiting','Complete OpenAI authorization for '+name+'. Other existing connections are preserved.')
            _,enabled=plan.connect()
            if not enabled:
                raise RuntimeError(name+' did not grant ChatGPT plan usage.')
        atomic_json(ROOT/name/'task_state/route_openai_subscription.json',{})
    if not connect_claude():
        raise RuntimeError('Claude subscription sign-in did not complete.')
    for name in roster.agents():
        atomic_json(ROOT/name/'task_state/route_anthropic_subscription.json',{})
    if find_gemini_cli():
        if not connect_gemini():
            raise RuntimeError('Gemini subscription sign-in did not complete.')
        for name in roster.agents():
            atomic_json(ROOT/name/'task_state/route_gemini_subscription.json',{})
    report('connected','Every agent has OpenAI authorization and access to the shared Claude and Gemini subscription sign-ins.')
