"""Loopback-only shared agent control panel. No model calls; independent of Telegram."""
from tabularium.paths import home as _home
from tabularium.ops import release
from pathlib import Path
import json, os, re, secrets, sqlite3, threading, time
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
ROOT = _home()
STATIC = Path(__file__).resolve().parent
from tabularium.ops.operations import snapshot, read_json, query, PORT, URL
from tabularium.records.background_runtime import TaskStore
from tabularium.core import roster
from tabularium.ops.scorecard import weekly, OF_A_TURN
from tabularium.models.usage import aggregate, decode
from tabularium.core import trace
from tabularium.learning import regression
from tabularium.learning import research_signal, correction_eval, review_exam
from tabularium.core.agent_runtime import atomic_json
from tabularium.models import provider_routing as routing
from tabularium.tools import search_routing
from tabularium.models.subscription_usage import snapshot as subscription_snapshot
from tabularium.channels.owner_telegram import OWNER_CHAT_ID
from tabularium.dashboard.history import history, export
from tabularium.channels import messaging
from tabularium.core.agent_runtime import DurableInbox
from tabularium.dashboard.audit import response as audit_response, format_audit
_TOKENS = {}


def token():
    """The page's write token, kept in a file so a page opened before a dashboard restart can still save (2026-11-14:
    the token was made per process, and every save from an older page was refused without a word)."""
    path = ROOT / 'dashboard' / 'csrf_token'
    if path not in _TOKENS:
        try:
            value = path.read_text(encoding='utf-8').strip()
        except FileNotFoundError:
            value = ''
        if len(value) < 32:
            value = secrets.token_urlsafe(32)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding='utf-8')
        _TOKENS[path] = value
    return _TOKENS[path]
# Phone access (2026-10-09): Tailscale Serve proxies the tailnet hostname to this loopback server and stamps every
# proxied request with Tailscale-User-Login. Only that hostname with the owner's login is accepted besides loopback.
# Both are the installation's settings (.env: DASHBOARD_TAILNET_HOST, DASHBOARD_TAILNET_LOGIN); without them the
# dashboard answers on loopback only.
TAILNET_HOST = os.environ.get('DASHBOARD_TAILNET_HOST', '').strip()
TAILNET_LOGIN = os.environ.get('DASHBOARD_TAILNET_LOGIN', '').strip()
ALLOWED_HOSTS = {f'127.0.0.1:{PORT}'} | ({TAILNET_HOST} if TAILNET_HOST and TAILNET_LOGIN else set())
ALLOWED_ORIGINS = {URL} | ({'https://' + TAILNET_HOST} if TAILNET_HOST and TAILNET_LOGIN else set())
CLAUDE_LOGIN_LOCK = threading.Lock()
_STORE_LOCK = threading.Lock()
TASK_STORES = {}
TASKS = None


def primary():
    """The agent whose records head the shared views (the register, the search quota): the coordinator, or the
    first agent of an installation that runs without one. None while the roster is empty."""
    cast = roster.current()
    return cast.by_role('coordinator') or (cast.agents[0] if cast.agents else None)


def roster_view():
    """What the page needs to draw the agents: who they are, in the roster's order, and what the owner is called."""
    cast = roster.current()
    return {'owner': cast.owner, 'agents': [{'key': a.name, 'role': a.entry, 'display_name': a.display, 'short_name': a.short,
                                            'title': a.title, 'handle': a.handle, 'delegates': a.delegates,
                                            'delegate': bool(a.request_table), 'avatar_url': '/assets/avatar/' + a.name}
                                           for a in cast.agents]}


AVATAR_TYPES = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.svg': 'image/svg+xml'}


def avatar(key):
    """(bytes, content type) of an agent's picture: the file its roster entry names, when that is a picture inside
    the home, otherwise its initial drawn on a plain square. The package ships no picture of anyone."""
    from xml.sax.saxutils import escape
    agent = roster.role(key)
    if agent.avatar:
        path = (ROOT / agent.avatar).resolve()
        if path.is_relative_to(ROOT) and path.suffix.lower() in AVATAR_TYPES and path.is_file():
            return path.read_bytes(), AVATAR_TYPES[path.suffix.lower()]
    letter = escape((agent.display.strip() or agent.name)[:1].upper())
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96" role="img"><rect width="96" height="96" fill="#161d27"/>'
           '<text x="48" y="50" text-anchor="middle" dominant-baseline="central" font-family="Georgia,serif" font-size="46" fill="#c9d1d9">'
           + letter + '</text></svg>')
    return svg.encode('utf-8'), 'image/svg+xml'


def task_store(name):
    if name not in roster.agents(): raise ValueError('This agent has no background-task manager')
    target = ROOT / name
    with _STORE_LOCK:
        store = TASK_STORES.get(name)
        if store is None or getattr(store, 'agent_dir', target) != target:
            store = TaskStore(target, roster.role(name))
            TASK_STORES[name] = store
        return store


def settle_skill_edit(agent_root, store, key, verdict, note='', prefix=''):
    from tabularium.learning import layers, learning
    from tabularium.memory.conversation_recall import ConversationRecall
    from tabularium.records.outbox import Outbox
    if not isinstance(key, str) or not re.match(r'^lesson-\w+$', key) or verdict not in learning.VERDICTS:
        raise ValueError('Invalid skill edit verdict')
    chosen_prefix = prefix if prefix in ('Skill edit', 'Harness edit', 'Harness release') else ''
    if not chosen_prefix:
        try:
            rec = learning.read(agent_root, OWNER_CHAT_ID, key)
            prop = rec.get('proposal') or {}
            layer = prop.get('layer') or (layers.infer_layer(agent_root, prop['method_path']) if prop.get('method_path') else 'skill')
            chosen_prefix = 'Harness release' if prop.get('release_ready') else ('Skill edit' if layer in ('skill', 'identity_ledger') else 'Harness edit')
        except Exception:
            chosen_prefix = 'Skill edit'
    extra = (note or '').strip()
    text = f'{chosen_prefix} {key}: {verdict}.' + (f'\n{extra}' if extra else '')
    if len(text) > 4000:
        raise ValueError('Note exceeds 4000 characters')
    msg_id = ConversationRecall(agent_root).note(OWNER_CHAT_ID, text, 'dashboard')
    outcome = learning.settle_go(agent_root, OWNER_CHAT_ID, key, verdict, msg_id, text, store)
    Outbox(agent_root, lambda *a: None).put(OWNER_CHAT_ID, [outcome], channel='dashboard', original=outcome)
    return outcome


def clean(value):
    text = str(value)
    text = re.sub(r'(?i)(?:sk-[A-Za-z0-9_-]{12,}|\b\d{8,12}:[A-Za-z0-9_-]{20,}|Bearer\s+[A-Za-z0-9._-]+)', '[redacted]', text)
    text = re.sub(r'(?i)((?:api[_-]?key|access_token|refresh_token|password)[\s\"\x27:=]+)[^\s,\"\x27}]+', r'\1[redacted]', text)
    return text


def tail(name):
    path=ROOT/'logs'/f'{name}.log'
    if not path.exists(): return ''
    with path.open('rb') as stream:
        stream.seek(max(0,path.stat().st_size-18000))
        return clean(stream.read().decode('utf-8','replace'))


_USAGE_DB_CACHE: dict[str, tuple[int, int, float, list, list]] = {}


def usage(name):
    midnight=datetime.now(ZoneInfo('UTC')).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    base=ROOT/name/'task_state'
    dbs=[base/'inbox.sqlite3']+list((base/'background').glob('*/task_state/inbox.sqlite3'))
    groups={}; recent=[]
    for db in dbs:
        try:
            st = db.stat()
        except OSError:
            continue
        key_str = str(db)
        cached = _USAGE_DB_CACHE.get(key_str)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2] == midnight:
            db_recent, db_events = cached[3], cached[4]
        else:
            try:
                db_recent = query(db,"SELECT provider,model,billing,role,created FROM usage_events WHERE kind='response' ORDER BY created DESC LIMIT 1")
                db_events = query(db,"SELECT model,billing,role,metrics FROM usage_events WHERE kind='response' AND created>=?",(midnight,))
            except (sqlite3.Error,ValueError):
                continue
            _USAGE_DB_CACHE[key_str] = (st.st_mtime_ns, st.st_size, midnight, db_recent, db_events)
        recent += db_recent
        for event in db_events:
            key=(event['model'],event['billing'],event['role'])
            row=groups.setdefault(key,dict(model=key[0],billing=key[1],role=key[2],calls=0,records=[]))
            row['calls']+=1; metrics=decode(event['metrics'], event['role'])
            row['records'].append(metrics)
    for row in groups.values():
        totals = aggregate(row.pop('records'))
        sub = totals.get('known_subtotals') or {}
        inp = totals['input_total'] if totals['input_total'] is not None else (sub.get('input_total') if sub.get('input_total') else None)
        out = totals['output'] if totals['output'] is not None else (sub.get('output') if sub.get('output') else None)
        row.update(input=inp, output=out, reported=totals,
                   unknown=max(totals['unknown_fields']['input_total'],totals['unknown_fields']['output']))
    return list(groups.values()), max(recent,key=lambda x:x['created']) if recent else None


def state():
    first=primary()
    data=snapshot(ROOT/first.name,TASKS or task_store(first.name),OWNER_CHAT_ID) if first else {'updated':time.time(),'agents':{}}
    data['roster']=roster_view()
    for name in roster.agents():
        folder=ROOT/name/'task_state'
        transport=read_json(folder/'transport.json')
        agent=data['agents'].setdefault(name,{})
        agent['name']=name; agent['transport']=transport
        if not (ROOT/name/'SKILL.md').exists():   # in the roster, but its folder is not written: show how, not a stale heartbeat
            from tabularium.cli import next_steps
            agent.update(status='not set up',errors=[],setup={'command':f'tabularium --home {ROOT} init {roster.role(name).entry} --key {name}','next':next_steps(ROOT,name)})
            continue
        ui=read_json(folder/'ui_state.json')
        agent['controls_live']=ui.get('pid')==agent['pid'] and time.time()-ui.get('updated',0)<15
        prefs=read_json(ROOT/name/f'model_{OWNER_CHAT_ID}.json')
        agent['model']=ui if agent['controls_live'] else {'provider':prefs.get('provider','unknown'),'model':prefs.get('anthropic_model',prefs.get('model','unknown')) if prefs.get('provider')!='openai' else prefs.get('openai_model','OpenAI (saved)'), 'options':[], 'route':'Saved preference; live controls not connected'}
        agent['routing'] = routing.read(ROOT/name/'routing.json')
        agent['routing_state'] = routing.read(folder/'routing_state.json')
        agent['routing_live'] = agent['controls_live'] and ui.get('routing_version') == 1
        agent['routing_override']=routing.override(ROOT/name)   # temporary route, read by run() every turn
        if agent['routing'].get('enabled'):
            active=agent['routing_state'].get('route') if agent['routing_live'] else None
            current=agent['routing_override']
            preferred=current or agent['routing']['routes'][0]
            route=('Last attempted: '+routing.label(active)) if active else 'Preferred: '+routing.label(preferred)
            if current:
                route=routing.override_label(current)+' · Permanent: '+' → '.join(routing.label(r) for r in agent['routing']['routes'])+(' · Last attempted: '+routing.label(active) if active else '')
            agent['model']=dict(agent['model'],model=(active or preferred)['model'],route=route+('' if agent['routing_live'] else ' · restart pending'))
        agent['usage'],agent['last_response']=usage(name)
        agent['errors']=[]
        if not agent['health_fresh']: agent['errors'].append('Agent heartbeat is stale. The process may have stopped.')
        elif not agent['polling_fresh'] and not agent.get('restart_pending'):agent['errors'].append('Telegram connection is not currently confirmed. Check the network and recent logs.')
        try:   # messages Telegram has not accepted yet (2026-10-22 21:47-21:57: nine minutes of 502s and timeouts, invisible)
            stuck=query(folder/'outbox.sqlite3',"SELECT count(*) n, min(created) since, max(attempts) tries, max(error) err FROM outbox WHERE status='pending'")
            if stuck and stuck[0]['n'] and time.time()-(stuck[0]['since'] or time.time())>60:
                agent['errors'].append(f"{stuck[0]['n']} message(s) waiting for Telegram since {time.strftime('%H:%M',time.localtime(stuck[0]['since']))} ({stuck[0]['tries']} attempts): {str(stuck[0]['err'] or '')[:120]}")
        except sqlite3.Error: pass
        try:
            # only the last seven days: a 12-day-old failure sat on the card as "recent" until 2026-10-24
            failures=query(folder/'inbox.sqlite3',"SELECT id,created,status FROM jobs WHERE chat=? AND status IN ('failed','interrupted') AND created>? ORDER BY id DESC LIMIT 4",(OWNER_CHAT_ID,time.time()-7*86400))
            agent['failures']=failures
        except sqlite3.Error:agent['failures']=[]
        agent['commands']=[read_json(p) for p in sorted((folder/'ui_commands').glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:3]]
        # Routes currently skipped and why (route_<kind>.json cooldowns): a fallback must be visible, not silent.
        agent['errors'].extend(routing.side_warnings(folder))
        agent['route_blocks']=[]
        configured = {r['kind']:r for r in agent['routing'].get('routes', [])}
        if agent['routing_override']:
            configured[agent['routing_override']['kind']] = agent['routing_override']
        for kind, selected in configured.items():
            block=read_json(folder/f'route_{kind}.json')
            if routing.cooling(block, selected):
                agent['route_blocks'].append({'kind':kind,'reason':block.get('reason',''),'retry_at':block['retry_at']})
                agent['errors'].append(routing.KINDS.get(kind,kind)+' is being skipped: '+str(block.get('reason',''))[:160])
        # Liveness that means something (2026-10-11): did a real turn complete, did any fail, did the self-test pass.
        try:
            ok=query(folder/'inbox.sqlite3',"SELECT max(created) AS t FROM jobs WHERE chat=? AND status='done'",(OWNER_CHAT_ID,))
            agent['last_ok_reply']=(ok[0]['t'] if ok and isinstance(ok[0],dict) else (ok[0][0] if ok else None))
            failed=query(folder/'inbox.sqlite3',"SELECT count(*) AS n, max(created) AS t FROM jobs WHERE chat=? AND status='failed' AND created>?",(OWNER_CHAT_ID,time.time()-86400))
            row=failed[0] if failed else {}
            agent['failed_24h']=(row['n'] if isinstance(row,dict) else row[0]) if row else 0
            last_fail=(row['t'] if isinstance(row,dict) else row[1]) if row else None
            if agent['failed_24h'] and (not agent['last_ok_reply'] or (last_fail or 0)>agent['last_ok_reply']):
                agent['errors'].append(f"{agent['failed_24h']} turn(s) failed in the last 24 h and none has succeeded since. Read the log.")
        except (sqlite3.Error,TypeError,KeyError,IndexError):
            agent['last_ok_reply']=None; agent['failed_24h']=0
        agent['selftest']=read_json(folder/'selftest.json')
        try:   # skill edits awaiting the owner's go (2026-11-01: 40 proposals had sat unseen in the register)
            from tabularium.learning import learning
            agent['lessons']=learning.proposals(ROOT/name,OWNER_CHAT_ID)
        except Exception as exc:
            agent['lessons']=[]; agent['errors'].append('Lesson register unreadable: '+str(exc)[:120])
        try:   # method reviews (2026-11-10): dockets the runtime proposed or the agent confirmed, with the review's state
            from tabularium.learning import dockets
            agent['reviews']=dockets.reviews(ROOT/name,OWNER_CHAT_ID,task_store(name)) if roster.role(name).learns else []
        except Exception as exc:
            agent['reviews']=[]; agent['errors'].append('Docket register unreadable: '+str(exc)[:120])
        try:
            from tabularium.learning import replay as _replay
            agent['replay']=_replay.latest_summary(ROOT/name)
        except Exception:
            agent['replay']=None
        try:
            from tabularium.learning import pruning as _pruning
            agent['retirement_candidates']=_pruning.retirement_candidates(ROOT/name,OWNER_CHAT_ID) if roster.role(name).learns else []
        except Exception:
            agent['retirement_candidates']=[]
        # Questions and parked actions are asked in the chat and answered there (the owner, 2026-11-13: the to-do list is
        # for fundamental changes); the "Waiting on you" page carries skill edits only.
        # Foreground usage today (local day): what one message costs on average, so compaction is measurable.
        try:
            midnight=datetime.now(ZoneInfo('UTC')).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
            # his messages' responses only: a release probe or an exam is not a message (scorecard.OF_A_TURN, 2026-11-26)
            rows=query(folder/'inbox.sqlite3',"SELECT job,role,metrics FROM usage_events WHERE kind='response' AND "+OF_A_TURN+" AND created>?",(midnight,))
            turns=len({r.get('job') for r in rows})
            totals=aggregate(decode(r.get('metrics'), r.get('role')) for r in rows)
            inp,cached=totals['input_total'],totals['cache_read']
            agent['today']={'turns':turns,'input_per_turn':int(inp/turns) if turns and inp is not None else None,
                            'output':totals['output'],'cache_pct':int(100*cached/inp) if inp and cached is not None else None}
        except (sqlite3.Error,ValueError,TypeError):
            agent['today']={'turns':0,'input_per_turn':None,'output':None,'cache_pct':None}
        if agent['selftest'] and not agent['selftest'].get('ok'):
            agent['errors'].append('Self-test failed: '+str(agent['selftest'].get('error') or 'a real turn does not complete')[:300])
        for row in (agent['selftest'] or {}).get('routes') or []:      # signed out: only a person can bring it back
            if row.get('ok') is None and not row.get('limit'):
                agent['errors'].append(str(row.get('label'))+' could not be asked by the self-test: '+str(row.get('error'))[12:200])
        # Weekly memory checks (2026-10-11): the exam says whether he remembers this week's facts, the review how much
        # of memory.md is ready for a clean-up he must propose to the owner first.
        agent['memory_exam']=read_json(folder/'memory_exam.json')
        agent['memory_review']=read_json(folder/'memory_review.json')
        try: agent['correction_eval']=correction_eval.latest(ROOT/name)       # recorded corrections replayed (2026-11-23)
        except (OSError, ValueError, KeyError): agent['correction_eval']=None
        try: agent['corrections_week']=correction_eval.live_rate(ROOT/name, OWNER_CHAT_ID)   # what he actually corrected
        except (OSError, sqlite3.Error): agent['corrections_week']=None
        try: agent['review_exam']=review_exam.latest(ROOT/name)               # planted defects the review caught (2026-11-26)
        except (OSError, ValueError): agent['review_exam']=None
        try:   # the latest regression eval against the one before (2026-10-23)
            agent['regression']=regression.latest(ROOT/name)
            r=agent['regression']
            if r and r.get('previous_pass_1') is not None and r.get('n') and r.get('previous_n') and \
               r['pass_1']/r['n'] < r['previous_pass_1']/r['previous_n'] - 0.2:
                agent['errors'].append(f"Regression eval fell: pass@1 {r['pass_1']}/{r['n']} against {r['previous_pass_1']}/{r['previous_n']} last time. Something changed for the worse; read task_state/regression/.")
        except (OSError, ValueError, ZeroDivisionError): agent['regression']=None
        try:   # research-quality signal on real cases: closer / same / further, never a score (2026-10-24)
            agent['research_signal']=research_signal.latest(ROOT/name)
            s=agent['research_signal']
            if s and s.get('drifting'):
                agent['errors'].append(f"Research signal: the last {s['runs']} weekly reruns of real cases came out further from the accepted answers than closer. Something changed for the worse; read task_state/research_signal/.")
        except (OSError, ValueError): agent['research_signal']=None
    data['tasks']=[]
    for name in roster.agents():
        if not (ROOT/name/'SKILL.md').exists() and name not in TASK_STORES: continue
        store=task_store(name)
        for task in store.status(OWNER_CHAT_ID):
            task['agent']=name
            title=(task.get('request') or 'Background work').splitlines()[0]
            task['label']=(title[:100]+'…') if len(title)>100 else title
            task['checkpoint']=read_json(store.directory(task['id'])/'checkpoint.json')
            task['completion']=store.completion(task['id'])   # checks live here, not in his messages (2026-10-24)
            data['tasks'].append(task)
    data['restart']=read_json(ROOT/'dashboard/restart_status.json')
    data['release']=release.LOADED.get('digest','')
    data['supervisor']=read_json(ROOT/'logs/supervisor_state.json')
    data['subscriptions']=subscription_snapshot()
    data['csrf']=token()
    data['search_order']=search_routing.read_order()
    data['claude_login']=read_json(ROOT/'dashboard/claude_login.json')
    data['quota']=read_json(ROOT/first.name/'task_state/search_quota.json') if first else {}
    data['usage_note']='Recorded responses today (local time). Missing measurements are flagged. Subscription allowance, voice charges and dollar costs are not inferred.'
    data['recovery']='Model changes apply between foreground turns. Background workers keep their current model. Resume only after reviewing prior actions to avoid repeating side effects.'
    return data


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def allowed(self,write=False,media=False):
        reason=self.refusal(write,media)
        if reason and write:print('[dashboard refused]',self.path,reason)
        return not reason
    def refusal(self,write,media):
        host=self.headers.get('Host')
        if host not in ALLOWED_HOSTS:return 'host '+str(host)
        if self.headers.get('Sec-Fetch-Site')=='cross-site':return 'cross-site'
        if host==TAILNET_HOST and self.headers.get('Tailscale-User-Login')!=TAILNET_LOGIN:return 'tailnet login'
        origin=self.headers.get('Origin')
        if origin and origin not in ALLOWED_ORIGINS:return 'origin '+origin
        if not write:return ''
        if origin not in ALLOWED_ORIGINS:return 'no origin'
        if self.headers.get('X-CSRF-Token')!=token():return 'stale page token'
        if self.headers.get('Content-Type','').split(';')[0]!=('application/octet-stream' if media else 'application/json'):return 'content type'
        return ''
    def send(self,body,kind='application/json',code=200,filename=None):
        if not isinstance(body,bytes):body=json.dumps(body,ensure_ascii=False).encode('utf-8')
        self.send_response(code);self.send_header('Content-Type',kind);self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff');self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'")
        if filename:self.send_header('Content-Disposition', 'attachment; filename="'+filename+'"')
        self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    def do_GET(self):
        if not self.allowed():self.send_error(403);return
        url=urlsplit(self.path);args=parse_qs(url.query)
        try:
            static={'/':('index.html','text/html; charset=utf-8'),'/app.js':('app.js','text/javascript; charset=utf-8'),'/style.css':('style.css','text/css; charset=utf-8')}
            static['/messaging.js']=('messaging.js','text/javascript; charset=utf-8')
            static['/agents.apk']=('android/build/agents.apk','application/vnd.android.package-archive')
            static['/assets/tabularium.svg']=('assets/tabularium.svg','image/svg+xml')
            static['/assets/tabularium.svg']=('assets/tabularium.svg','image/svg+xml')
            static['/assets/tabularium.svg']=('assets/tabularium.svg','image/svg+xml')
            static['/manifest.webmanifest']=('manifest.webmanifest','application/manifest+json')
            static['/assets/app-icon-512.png']=('assets/tabularium.svg','image/svg+xml')
            static['/assets/apple-touch.png']=('assets/tabularium.svg','image/svg+xml')
            if url.path in static:
                filename,kind=static[url.path]
                self.send((STATIC/('static/'+filename if not filename.startswith('android/') else filename)).read_bytes(),kind)
            elif url.path.startswith('/assets/avatar/'):
                self.send(*avatar(url.path.rsplit('/',1)[1]))
            elif url.path=='/api/roster':self.send(roster_view())
            elif url.path=='/api/messages':
                name=args.get('agent',[''])[0]
                if name not in roster.agents():raise ValueError('Unknown agent')
                data=messaging.conversation(ROOT/name, OWNER_CHAT_ID)
                data['decisions']=[{'id':d['id'],'question':d['question'],'kind':d.get('kind','question')} for d in task_store(name).decisions(OWNER_CHAT_ID)]
                data['ready']=messaging.ready(ROOT/name)
                data['media_ready']=messaging.ready(ROOT/name,media=True)
                self.send(data)
            elif url.path=='/api/state':self.send(state())
            elif url.path=='/api/stream':self.stream_events()
            elif url.path=='/api/scorecard':self.send(weekly(ROOT))
            elif url.path in ('/api/history','/api/history/export'):
                data=history(args.get('agent',[''])[0] or primary().name,OWNER_CHAT_ID,args.get('from',[''])[0],args.get('to',[''])[0],args.get('q',[''])[0])
                if url.path.endswith('/export'):
                    fmt=args.get('format',['md'])[0]
                    body,kind=export(data,fmt)
                    filename=data['agent']+'-history-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'.'+fmt
                    self.send(body,kind,filename=filename)
                else:
                    offset=max(0,int(args.get('offset',['0'])[0]));limit=30
                    latest=list(reversed(data['messages']))
                    data.update(messages=[{**r,'text':r['text'][:6000],'truncated':len(r['text'])>6000} for r in latest[offset:offset+limit]],offset=offset,has_more=offset+limit<len(latest))
                    self.send(data)
            elif url.path in ('/api/communications','/api/communications/detail','/api/communications/export'):
                mode='export' if url.path.endswith('/export') else 'detail' if url.path.endswith('/detail') else 'list'
                data=audit_response(args,mode)
                if mode=='export':
                    fmt=args.get('format',['json'])[0]
                    body=format_audit(data,fmt).encode('utf-8')
                    kind={'json':'application/json','jsonl':'application/x-ndjson','txt':'text/plain; charset=utf-8'}[fmt]
                    self.send(body,kind,filename='inter-agent-audit.'+fmt)
                else:self.send(data)
            elif url.path=='/api/log':
                name=args.get('agent',[''])[0]
                if name not in roster.agents():raise ValueError('Unknown agent')
                self.send({'text':tail(name)})
            elif url.path=='/api/trace':
                store=task_store(args.get('agent',[''])[0] or primary().name)
                task=store.get(int(args.get('task',['0'])[0]))
                if task['chat']!=OWNER_CHAT_ID:raise ValueError('Wrong owner')
                evs=trace.events(store,task['id'])
                self.send({'task':task['id'],'label':store.label(task),'status':task['status'],'summary':trace.summary(evs),'events':evs})
            elif url.path=='/api/result':
                store=task_store(args.get('agent',[''])[0] or primary().name)
                task=store.get(int(args.get('task',['0'])[0]))
                if task['chat']!=OWNER_CHAT_ID:raise ValueError('Wrong owner')
                path=store.directory(task['id'])/'result.txt'
                self.send({'text':clean(path.read_text(encoding='utf-8')[:120000]) if path.exists() else 'No saved result yet.'})
            else:self.send_error(404)
        except (ValueError,FileNotFoundError):self.send({'error':'Requested item is unavailable.'},code=400)
        except Exception as exc:
            print('[dashboard]',type(exc).__name__,url.path,str(exc)[:200]);self.send({'error':'Status is temporarily unavailable; try again.'},code=503)
    def stream_events(self):
        """Server-Sent Events live pulse: streams sub-second agent phase/tool/message changes; exits cleanly on drain."""
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache, no-store')
        self.send_header('Connection', 'keep-alive')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        last_sig = None
        end_at = time.monotonic() + 25.0
        from tabularium.ops.supervisor import active_worker_activity as _worker_pulse
        def _db_mtime(p):
            best = p.stat().st_mtime_ns if p.exists() else 0
            wal = p.with_name(p.name + '-wal')
            if wal.exists():
                best = max(best, wal.stat().st_mtime_ns)
            return best
        while time.monotonic() < end_at:
            if (ROOT / 'dashboard/task_state/drain').exists():
                break
            pulse = {}
            for name in roster.agents():
                base = ROOT / name / 'task_state'
                h = read_json(base / 'health.json')
                w_phase, w_prog = _worker_pulse(ROOT / name)
                out_m = _db_mtime(base / 'outbox.sqlite3')
                in_m = _db_mtime(base / 'inbox.sqlite3')
                jobs_m = _db_mtime(base / 'background/jobs.sqlite3')
                fg_phase = h.get('phase', 'idle')
                pulse[name] = {
                    'phase': w_phase if fg_phase == 'idle' and w_phase else fg_phase,
                    'last_progress': max(h.get('last_progress', 0) or 0, w_prog or 0),
                    'out_m': out_m, 'in_m': in_m, 'jobs_m': jobs_m,
                }
            sig = json.dumps(pulse, sort_keys=True)
            try:
                if sig != last_sig:
                    last_sig = sig
                    payload = json.dumps({'t': time.time(), 'agents': {k: {'phase': v['phase'], 'last_progress': v['last_progress']} for k, v in pulse.items()}})
                    self.wfile.write(f"event: pulse\ndata: {payload}\n\n".encode('utf-8'))
                else:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                break
            time.sleep(0.75)

    def drop_body(self):
        """Read and discard the body of a request that is being refused, before the refusal is sent. A client writes
        its headers and then its body; a refusal sent after the headers alone races the body, and when the body comes
        second it meets a closed connection and the client sees a broken connection instead of the reason
        (2026-11-30: the same fault in the Gemini bridge failed two release gates in ten). A body past the largest
        upload is not read: that client is cut off."""
        self.owed=False
        try:left=min(int(self.headers.get('Content-Length','0') or 0),64*1024*1024)
        except ValueError:return
        while left>0:
            chunk=self.rfile.read(min(left,65536))
            if not chunk:break
            left-=len(chunk)
    def do_POST(self):
        upload = urlsplit(self.path).path == '/api/attachments'
        self.owed=True                                  # the body has not been read yet
        if not self.allowed(True,media=upload):self.drop_body();self.send_error(403);return
        try:
            size=int(self.headers.get('Content-Length','0'))
            if upload:
                args=parse_qs(urlsplit(self.path).query)
                name=args.get('agent',[''])[0]
                if name not in roster.agents():raise ValueError('Unknown agent')
                if not messaging.ready(ROOT/name,media=True):raise ValueError('This agent is not ready for attachments yet')
                self.connection.settimeout(60)
                self.owed=False
                self.send(messaging.store_attachment(ROOT/name,args.get('name',[''])[0],self.rfile,size))
                return
            if not 0<size<=(32768 if self.path=='/api/messages' else 4096):raise ValueError('Invalid request size')
            self.owed=False
            value=json.loads(self.rfile.read(size))
            print('[dashboard write]',self.path,json.dumps({k:v for k,v in value.items() if k not in ('text','client_id')},ensure_ascii=False)[:200])
            if self.path=='/api/skill_edit':
                name=value.get('agent')
                if name not in roster.agents() or not roster.role(name).learns:raise ValueError('This agent has no skill edits')
                outcome=settle_skill_edit(ROOT/name,task_store(name),value.get('key'),value.get('verdict'),value.get('note',''),value.get('prefix',''))
                self.send({'message':outcome});return
            if self.path=='/api/messages':
                name=value.get('agent')
                if name not in roster.agents():raise ValueError('Unknown agent')
                if not messaging.ready(ROOT/name,media=value.get('attachment') is not None):raise ValueError('This agent is offline or has not loaded Messaging. Your message was not queued.')
                inbox=DurableInbox(ROOT/name, lambda *args: None)
                msg_channel = value.get('channel') if value.get('channel') in ('dashboard', 'voice') else 'dashboard'
                self.send(inbox.accept_dashboard(value.get('client_id'),value.get('text'),value.get('decision_id'),skill_edit=value.get('skill_edit'),attachment=value.get('attachment'),channel=msg_channel))
                return
            if self.path=='/api/subscriptions/refresh':
                subscription_snapshot(force=True)
                self.send({'message':'Allowance refresh requested; reads are limited to once every 30 seconds.'}); return
            if self.path in ('/api/claude-connect','/api/connect-subscriptions'):
                if not CLAUDE_LOGIN_LOCK.acquire(blocking=False):
                    raise ValueError('Subscription sign-in is already in progress.')
                from tabularium.models.subscription_connections import connect_all, connect_claude, report
                all_agents=self.path=='/api/connect-subscriptions'
                report('starting','Checking subscription connections…')
                def login():
                    try:
                        if all_agents:
                            connect_all()
                        elif connect_claude():
                            for agent in roster.agents():
                                atomic_json(ROOT/agent/'task_state/route_anthropic_subscription.json',{})
                            report('connected','Claude subscription connected for all agents.')
                        else:
                            report('failed','Claude sign-in did not complete.')
                    except Exception as exc:
                        # OAuth exception bodies may contain credentials. Keep dashboard errors generic.
                        report('failed','Subscription sign-in did not complete ('+type(exc).__name__+'). Existing connections are preserved.')
                    finally:
                        CLAUDE_LOGIN_LOCK.release()
                threading.Thread(target=login,daemon=True).start()
                self.send({'message':'Connecting subscriptions. Complete any authorization pages opened in your browser.'}); return
            if self.path=='/api/model':   # one click (2026-11-14): the temporary route, read by run() every turn
                name=value.get('agent')
                if name not in roster.agents(): raise ValueError('Unknown agent')
                if value.get('kind'):
                    route=routing.set_override(ROOT/name,value['kind'],value.get('model'),'dashboard')
                    self.send({'message':roster.role(name).display+' runs on '+routing.label(route)+' from its next turn, until you choose again.'}); return
                routing.clear_override(ROOT/name)
                self.send({'message':roster.role(name).display+' is back on its default sequence from its next turn.'}); return
            if self.path=='/api/routing':   # the saved order: the fallback sequence behind the one-click pick
                name=value.get('agent')
                if name not in roster.agents(): raise ValueError('Unknown agent')
                routing.save(ROOT/name,value.get('routing'))
                self.send({'message':'Route order saved. Updated runtimes read it at the next turn; older runtimes require restart.'}); return
            if self.path=='/api/search_order':
                search_routing.save_order(value.get('order'))
                self.send({'message':'Search order saved for all agents; it applies to their next search, no restart.'}); return
            if self.path=='/api/restart':
                selected=value.get('agent','all')
                if selected not in ('all',)+roster.agents():raise ValueError('Unknown agent')
                names=roster.agents() if selected=='all' else (selected,)
                # A restart is a flag (2026-10-09): the agent finishes queued work, exits, and the supervisor restarts it.
                from tabularium.ops.agent_control import request_restart
                request_restart(names)
                self.send({'message':'Release queued. The supervisor will test and update the agents and dashboard.'}); return
            elif self.path=='/api/task':
                action=value.get('action')
                if action not in ('cancel','resume'):raise ValueError('Unsupported task action')
                name=value.get('agent') or primary().name
                store=task_store(name)
                health=read_json(ROOT/name/'task_state/health.json')
                if time.time()-health.get('last_progress',0)>150:raise ValueError(roster.role(name).display+' is offline; start the agent before changing tasks.')
                task=store.get(int(value['task']))
                if action=='resume' and task['status'] not in ('failed','interrupted','cancelled'):
                    raise ValueError('Only stopped, failed or cancelled tasks can be resumed.')
                store.control(OWNER_CHAT_ID,task['id'],action)
                self.send({'message':'Cancellation requested; the worker stops at a safe boundary.' if action=='cancel' else 'Resume queued; the worker has not necessarily started yet.'})
            else:self.send_error(404)
        except (ValueError,KeyError,TypeError) as exc:
            if self.owed:self.drop_body()
            self.send({'error':clean(exc)},code=400)
        except Exception as exc:
            if self.owed:self.drop_body()
            print('[dashboard action]',type(exc).__name__);self.send({'error':'Action could not be completed. Refresh status before retrying.'},code=503)


class _ExclusiveServer(ThreadingHTTPServer):
    """HTTPServer enables SO_REUSEADDR, and on Windows that lets a second dashboard bind the
    same port instead of failing -- two were serving 8220 at once on 2026-10-06. Exclusive use
    makes the second bind fail, so the duplicate exits."""
    allow_reuse_address = False

    def server_bind(self):
        import socket
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(server, root=ROOT):
    """Stop accepting requests on drain, finish handlers, then acknowledge the release."""
    import os
    from tabularium.ops.supervisor import read_json, RESTART_EXIT
    health = {'pid': os.getpid(), 'instance': os.environ.get('AGENT_LAUNCH_ID'), 'release': release.LOADED}
    server.timeout = 1
    try:
        while True:
            health.update(phase='idle', last_progress=time.time())
            atomic_json(root/'dashboard/task_state/health.json', health)
            request = read_json(root/'dashboard/task_state/drain')
            if request.get('id') and request.get('instance') == health['instance']:
                break
            server.handle_request()
    finally:
        server.server_close()  # ThreadingHTTPServer waits for in-flight handlers.
    health.update(phase='restart_ready', restart=request, last_progress=time.time())
    atomic_json(root/'dashboard/task_state/health.json', health)
    return RESTART_EXIT


def main():
    import os
    from tabularium.core.agent_logging import start_logging
    if not release.same_source(release.identity(), release.LOADED):
        raise RuntimeError('Source changed during dashboard startup')
    try:server=_ExclusiveServer(('127.0.0.1',PORT),Handler)
    except OSError:
        print('Dashboard already running or port occupied.');return
    start_logging('dashboard')
    print('Agent dashboard:',URL)
    os._exit(serve(server))


if __name__=='__main__':main()
