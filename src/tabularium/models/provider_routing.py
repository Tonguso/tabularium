"""Ordered primary-inference routes shared by all agents (no credentials here)."""
from contextvars import ContextVar
from pathlib import Path
import json
import re
import time
import uuid
from tabularium.core.agent_runtime import atomic_json

ACTIVE = ContextVar('primary_route', default=None)
KINDS = {'openai_subscription': 'ChatGPT subscription',
         'anthropic_subscription': 'Claude subscription',
         'openai_api': 'OpenAI API (paid)', 'anthropic_api': 'Anthropic API (paid)',
         'gemini_api': 'Gemini API (paid)'}


class Unavailable(RuntimeError):
    def __init__(self, reason, retry_seconds=300, quota=False):
        super().__init__(reason)
        self.retry_seconds = retry_seconds
        self.quota = quota


class Declined(RuntimeError):
    """The provider's safety filter refused the request. Not an outage: it is never handed to another route, and the
    owner is told what happened instead of "something went wrong" (2026-12-17, the third time)."""


def declined(stop_reason, detail):
    """Whether a Claude Code error result is such a refusal. The result's stop reason says so when it is filled in; an
    API error on the last turn carries only the service's sentence, so that wording is recognised here and nowhere else."""
    return stop_reason == 'refusal' or 'safeguards flagged' in (detail or '').lower()


def validate(value):
    if not isinstance(value, dict):
        raise ValueError('Provide a model sequence.')
    rows = value.get('routes')
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(KINDS):
        raise ValueError(f'Choose between one and {len(KINDS)} routes.')
    seen = set()
    clean = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid route.')
        kind, model = row.get('kind'), row.get('model', '')
        if kind not in KINDS or kind in seen:
            raise ValueError('Each billing route can appear once.')
        if not isinstance(model, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{1,99}', model):
            raise ValueError('Enter a valid model ID.')
        prefix = 'gpt-' if kind.startswith('openai') else ('gemini-' if kind.startswith('gemini') else 'claude-')
        if not model.startswith(prefix):
            raise ValueError('The model must match the selected provider.')
        seen.add(kind)
        clean.append({'kind': kind, 'model': model})
    result = {'enabled': True, 'routes': clean}
    if 'side_calls' in value:
        overrides = value['side_calls']
        if not isinstance(overrides, dict) or any(not re.fullmatch('[a-z][a-z0-9_]{0,63}', key) for key in overrides):
            raise ValueError('Invalid side_calls mapping')
        result['side_calls'] = {key:validate({'routes':rows})['routes'] for key, rows in overrides.items()}
    return result


def side_warnings(folder):
    warnings = []
    for path in Path(folder).glob('side_*.json'):
        try:
            state = read(path)
            if state.get('failures', 0) >= 3:
                warnings.append(f"{path.stem[5:]}: {state['failures']} consecutive failures; retry after {time.ctime(state['retry_at'])}.")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    return warnings


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {} if default is None else default


def config(root):
    value = read(Path(root)/'routing.json')
    if not value:
        raise ValueError("No model sequence configured: routing.json is missing from the agent folder.")
    return validate(value)


def save(root, value):
    if isinstance(value, dict) and 'side_calls' not in value:
        previous = read(Path(root)/'routing.json')
        if isinstance(previous, dict) and 'side_calls' in previous:
            value = dict(value, side_calls=previous['side_calls'])
    value = validate(value)
    value.update(revision=uuid.uuid4().hex, updated=time.time())
    atomic_json(Path(root)/'routing.json', value)
    return value


def label(route):
    return f"{route['model']} · {KINDS[route['kind']]}"


# A temporary switch to one route, beside the permanent order: the owner asked to switch to OpenAI for a
# while, not to reorder routing.json (2026-11-14). Its own file, so routing.json is never rewritten.
OVERRIDE = 'routing_override.json'


def _checked_override(kind, model, reason, expires, now):
    route = validate({'routes': [{'kind': kind, 'model': model}]})['routes'][0]
    if not isinstance(reason, str):
        raise ValueError('The reason must be text.')
    if expires is not None and (isinstance(expires, bool) or not isinstance(expires, (int, float)) or expires <= now):
        raise ValueError('The expiry must be a future time, or none until cleared.')
    return route


def override(root, now=None):
    """The valid, unexpired override, or None. Read inside every turn, so it never raises."""
    try:
        value = read(Path(root)/OVERRIDE)
        if not value:
            return None
        now = time.time() if now is None else now
        route = _checked_override(value.get('kind'), value.get('model'), value.get('reason', ''),
                                  value.get('expires'), now)
        return dict(route, reason=value.get('reason', ''), set=value.get('set'), expires=value.get('expires'))
    except Exception:
        return None


def set_override(root, kind, model, reason, expires=None):
    now = time.time()
    route = _checked_override(kind, model, reason, expires, now)
    value = dict(route, reason=reason, set=now, expires=expires)
    atomic_json(Path(root)/OVERRIDE, value)
    return value


def clear_override(root):
    (Path(root)/OVERRIDE).unlink(missing_ok=True)


def effective_routes(root):
    """The override first, then the permanent sequence without its billing kind, in saved order."""
    routes = config(root)['routes']
    current = override(root)
    if not current:
        return routes
    return [{'kind': current['kind'], 'model': current['model']}] + [r for r in routes if r['kind'] != current['kind']]


def cooling(record, route):
    """True while a route's cooldown record still holds for the model it names."""
    return record.get('model') == route['model'] and record.get('retry_at', 0) > time.time()


def override_label(current):
    until = time.strftime('until %Y-%m-%d %H:%M', time.localtime(current['expires'])) if current.get('expires') else 'until cleared'
    return f"Temporary override: {label(current)} ({until})"


def provider():
    route = ACTIVE.get()
    if not route:
        return None
    if route['kind'] == 'gemini_api':
        return 'gemini'
    return 'openai' if route['kind'].startswith('openai') else ('sdk' if route['kind'].endswith('subscription') else 'anthropic')


def model(family):
    route = ACTIVE.get()
    return route['model'] if route and route['kind'].startswith(family) else None


REJECTED_RETRY = 900


def failure(exc):
    """Only known rejected inference requests are safe to hand off automatically.

    A request the provider answered with a client error (400, 404, 403...) did not run: nothing was generated and no
    tool was called, so the next route may take the turn. Until 2026-12-25 such an answer ended the turn as a crash
    ("do not turn bad models into billing switches"), which made one route's fault every task's failure: a tool
    field one provider will not accept, and a model name that provider does not serve, stopped every task the
    engineer started for two hours while two working routes stood behind it. The route is skipped with the
    provider's own sentence as the reason, which the dashboard shows, so the fault is seen without stopping work."""
    if isinstance(exc, Unavailable):
        return exc
    status = getattr(exc, 'status_code', None)
    if status == 401:
        return Unavailable('Sign-in or API key needs attention', 300)
    if status == 429:
        return Unavailable('Provider rate or usage limit reached', 300)
    if status in (500, 502, 503, 529):
        return Unavailable('Provider is temporarily unavailable', 120)
    if isinstance(status, int) and 400 <= status < 500:
        return Unavailable(f'Provider rejected the request ({status}): ' + ' '.join(str(exc).split())[:240], REJECTED_RETRY)
    # Do not turn unknown tool outcomes into billing switches.
    return None


PRE_ACT_RETRY_DELAY = 1.0
PRE_ACT_CONNECTION_WORDS = (
    'econnrefused', 'econnreset', 'enotfound', 'eai_again', 'connection refused',
    'connection reset', 'connection aborted', 'server disconnected', 'socket hang up',
    'network error', 'fetch failed',
)


def has_acted(agent) -> bool:
    """True once this turn has initiated at least one tool call (`tool_ids`)."""
    local = getattr(getattr(agent, '_inbox', None), 'local', None)
    return bool(getattr(local, 'tool_ids', None))


def timed_out_before_acting(exc, agent):
    """A provider timeout that cannot have had an effect, so the next route may answer it.

    Timeouts stay off the hand-off list above because a request that timed out may still have run and
    executed tools, and repeating those on another route is not safe. When this turn has executed no tool
    there is nothing to repeat (2026-11-19: the owner's 20:40 questions died on a Claude Code timeout at step
    zero and the whole turn stopped, though three further routes were configured)."""
    if not any(word in str(exc).lower() for word in ('timed out', 'timeout')):
        return None
    if getattr(getattr(agent, '_inbox', None), 'local', None) is None:
        return None
    if has_acted(agent):
        return None
    return Unavailable('Provider timed out before any tool ran', 60)


def recoverable_before_acting(exc, agent):
    """Any transport or timeout failure before a tool runs has had zero external effect, so retry/failover is safe."""
    timeout_hit = timed_out_before_acting(exc, agent)
    if timeout_hit is not None:
        return timeout_hit
    if getattr(getattr(agent, '_inbox', None), 'local', None) is None or has_acted(agent):
        return None
    low = str(exc).lower()
    if isinstance(exc, (ConnectionError, TimeoutError)) or any(word in low for word in PRE_ACT_CONNECTION_WORDS):
        return Unavailable('Provider connection failed before any tool ran', 60)
    return None


def _transient_pre_act_unavailable(rejected: Unavailable) -> bool:
    if rejected.quota:
        return False
    low = str(rejected).lower()
    return any(w in low for w in ('temporarily unavailable', 'timed out', 'connection failed'))


def run(agent, messages, chat, only=None):
    """One turn on the first route of the sequence that answers. `only` names a single route to run the turn on,
    cooling or not, with nothing behind it: the self-test asks every configured route this way, so a route that is
    wrong is found before a turn has to fall back on it."""
    routes = [only] if only else effective_routes(agent.AGENT_DIR)
    reasons = []
    declined_exc = None
    agent._review_counts[chat] = 0
    agent._strip_old_images(messages, chat)
    state_path = agent.RUNTIME_DIR/'task_state'/'routing_state.json'
    for idx, route in enumerate(routes):
        if declined_exc is not None and route['kind'].startswith('anthropic'):
            continue
        cooldown_path = agent.AGENT_DIR/'task_state'/('route_'+route['kind']+'.json')
        cooldown = read(cooldown_path)
        if cooling(cooldown, route) and not only:
            reasons.append(KINDS[route['kind']] + ': ' + cooldown.get('reason', 'cooldown'))
            continue
        token = ACTIVE.set(route)
        rejected = None
        try:
            kind = route['kind']
            for attempt in (0, 1):
                try:
                    if kind == 'openai_api' and not agent.OPENAI_API_KEY:
                        raise Unavailable('No OpenAI API key configured')
                    if kind == 'anthropic_api' and not agent.ANTHROPIC_API_KEY:
                        raise Unavailable('No Anthropic API key configured')
                    if kind == 'gemini_api' and not getattr(agent, 'GEMINI_API_KEY', ''):
                        raise Unavailable('No Gemini API key configured')
                    atomic_json(state_path, {'route': route, 'status': 'attempting', 'updated': time.time()})
                    if kind == 'anthropic_subscription':
                        from tabularium.models.subscription_runtime import run_claude
                        result = run_claude(agent, messages, chat, route['model'])
                    elif kind == 'anthropic_api':
                        result = agent.run_turn_anthropic(messages, chat)
                    elif kind == 'gemini_api':
                        result = agent.run_turn_gemini(messages, chat)
                    else:
                        result = agent.run_turn_openai(messages, chat)
                    atomic_json(state_path, {'route': route, 'status': 'completed', 'updated': time.time()})
                    atomic_json(cooldown_path, {})
                    return result
                except Declined as exc:
                    has_non_anthropic = any(not r['kind'].startswith('anthropic') for r in routes[idx + 1:])
                    if not has_acted(agent) and 'safeguards flagged' in str(exc).lower() and has_non_anthropic:
                        declined_exc = exc
                        reasons.append(KINDS[route['kind']] + ': safeguards false-positive')
                        break
                    atomic_json(state_path, {'route': route, 'status': 'stopped', 'reason': 'Error requires attention; no automatic replay', 'updated': time.time()})
                    raise
                except Exception as exc:
                    cand = failure(exc) or recoverable_before_acting(exc, agent)
                    if cand is None:
                        atomic_json(state_path, {'route': route, 'status': 'stopped', 'reason': 'Error requires attention; no automatic replay', 'updated': time.time()})
                        raise
                    if attempt == 0 and not has_acted(agent) and _transient_pre_act_unavailable(cand):
                        if PRE_ACT_RETRY_DELAY > 0:
                            time.sleep(PRE_ACT_RETRY_DELAY)
                        continue
                    rejected = cand
                    break
            if rejected is None:
                continue
            reasons.append(KINDS[route['kind']] + ': ' + str(rejected))
            # A quota already announced and merely re-confirmed when its cooldown lapsed is not
            # news: the owner was told "limit reached" again five hours after the first notice
            # (2026-10-05). Announce only when a route newly runs out; success clears the record.
            subscription = route['kind'].endswith('subscription')
            # Needs a person: sign-in expired, or the Claude CLI is missing (2026-10-20: a silent two-day fallback).
            signed_out = subscription and any(x in str(rejected).lower() for x in ('sign-in', 'not installed'))
            already_announced = (bool(cooldown.get('notified') or cooldown.get('quota'))
                                 and cooldown.get('model') == route['model'])
            atomic_json(cooldown_path, {'model': route['model'], 'reason': str(rejected),
                                      'retry_at': time.time()+rejected.retry_seconds,
                                      'quota': bool(rejected.quota),
                                      'notified': bool(rejected.quota or signed_out)})
            atomic_json(state_path, {'route': route, 'status': 'unavailable', 'reason': str(rejected), 'updated': time.time()})
            if (rejected.quota or signed_out) and subscription and not already_announced:
                more = idx < len(routes) - 1
                notice = (KINDS[route['kind']] + ' is unavailable: ' + str(rejected) if 'not installed' in str(rejected).lower()
                          else KINDS[route['kind']] + ' sign-in has expired and needs reconnecting.' if signed_out
                          else KINDS[route['kind']] + ' usage limit reached.')
                notice += ' Continuing through your configured fallback sequence.' if more else ' No further fallback is configured.'
                try:
                    agent.send_message(chat, notice)
                except Exception:
                    print('[routing] Quota notice could not be delivered.')
        finally:
            ACTIVE.reset(token)
    if declined_exc is not None:
        raise declined_exc
    if only:
        raise RuntimeError('; '.join(reasons) or 'The route did not answer.')
    raise RuntimeError('No configured route is available. ' + '; '.join(reasons) + '. Completed tool records are preserved.')
