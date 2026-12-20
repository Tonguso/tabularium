import json
import re
import time
from pathlib import Path
from tabularium.models import provider_routing as routing
from tabularium.models import structured
from tabularium.core.agent_runtime import atomic_json


def state_path(runtime, call_type):
    if not re.fullmatch('[a-z][a-z0-9_]{0,63}', call_type):
        raise ValueError('Invalid side call name')
    return Path(runtime.AGENT_DIR)/'task_state'/f'side_{call_type}.json'


def ready(runtime, call_type):
    return routing.read(state_path(runtime, call_type)).get('retry_at', 0) <= time.time()


def side_call(runtime, call_type, system, prompt, schema=None, timeout=60, avoid=()):
    path = state_path(runtime, call_type)
    state = routing.read(path)
    errors = []
    try:
        config = routing.config(runtime.AGENT_DIR)
        routes = config.get('side_calls', {}).get(call_type, config['routes'])
    except (ValueError, OSError) as exc:
        errors.append(type(exc).__name__)
        routes = []
    if avoid:
        routes = sorted(routes, key=lambda route: route['kind'].split('_')[0] in avoid)
    for route in routes:
        kind = route['kind']
        token = routing.ACTIVE.set(route)
        try:
            if routing.cooling(routing.read(path.parent/f'route_{kind}.json'), route):
                errors.append(f'{kind}: cooling')
                continue
            text = structured.invoke(runtime, route, call_type, system, prompt, schema, timeout)
            if not text.strip():
                raise ValueError('Empty response')
            if schema is not None:
                import jsonschema
                jsonschema.validate(json.loads(text), schema)
        except routing.Declined:
            raise
        except Exception as exc:
            errors.append(f'{kind}: {type(exc).__name__}')
            continue
        finally:
            routing.ACTIVE.reset(token)
        if state:
            path.unlink(missing_ok=True)
        return text.strip(), route
    failures = state.get('failures', 0)+1
    delay = min(3600, 120*2**min(5, failures-1))
    atomic_json(path, {'failures':failures, 'retry_at':time.time()+delay, 'errors':errors})
    raise routing.Unavailable(f'{call_type} unavailable: {", ".join(errors)}', delay)
