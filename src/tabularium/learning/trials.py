"""Paired lesson screening using the shared independent artifact evaluator.
Freeze cases and skills before scheduling. Only settled runs are graded, including failures.
No model-written recommendation and no automatic adoption.
"""
import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from tabularium.learning import layers, learning, regression
from tabularium.records import lifecycle, sqlite_db
from tabularium.core.outcome import Refused

OVERRIDES_ENV = "AGENT_SKILL_OVERRIDES"
TRIAL_DIR_ENV = "AGENT_TRIAL_DIR"
READS_ENV = "AGENT_TRIAL_READS"
LOCAL = {}
_THREAD_OVERRIDES = threading.local()
BLOCKED_TOOLS = {"send_email", "send_document", "send_photo", "speak", "delegate", "background_task", "lesson", "project_record", "remember", "log_activity", "desktop"}
UNSEEN_N = 8
UNSEEN_FAST_N = 4
UNSEEN_MAX_AGE_DAYS = 120
TIE_MARGIN = 1

CRITIC_SCHEMA = {
    "type": "object",
    "properties": {
        "case_specific": {"type": "boolean"},
        "reusable_rule": {"type": "string"},
        "specific_terms": {"type": "array", "items": {"type": "string"}},
        "note": {"type": "string"},
    },
    "required": ["case_specific", "reusable_rule", "specific_terms", "note"],
    "additionalProperties": False,
}

_COMMON_CAPS = frozenset({
    "ALWAYS", "NEVER", "CHECK", "VERIFY", "BEFORE", "AFTER", "ONLY", "WHEN", "WITH", "FROM",
    "JSON", "HTML", "HTTP", "HTTPS", "SQL", "CSV", "PDF", "UTF", "API", "URL", "CLI", "SKILL",
    "TRUE", "FALSE", "NULL", "NONE", "TODO", "NOTE", "WARN", "PASS", "FAIL",
})


def proposal_id(proposal):
    return hashlib.sha256(json.dumps(proposal, sort_keys=True).encode()).hexdigest()


def evidence_matches(lesson):
    r = lesson.get("trial") or {}
    if not (r.get("done") and r.get("notified") and r.get("version") == 2 and not r.get("scheduling_error")
            and r.get("proposal") == proposal_id(lesson.get("proposal") or {})):
        return False
    expected = len(r.get("cases", [])) * r.get("repetitions", 0) * 2
    if not expected or len(r.get("outcomes", [])) != expected:
        return False
    try:
        v_file = Path(r["folder"]) / "variant.md"
        if not v_file.exists():
            v_file = Path(r["folder"]) / "variant.py"
        return learning._sha(v_file) == r["candidate_sha"]
    except OSError:
        return False



def case_identity(case):
    return regression.fingerprint([{k: case.get(k) for k in ("request", "context")}])


RUNS = 5          # per wording, per test, unless the trial names another number (1 to 5)
# Until 2026-12-24 it was 2. On one edit a trial of 2 came out "did not pass" for a single weak run on another test;
# the same trial at 5 passed, with the current wording the one that slipped twice. Two runs cannot tell a wording's
# effect from the variation between runs.


def start(agent_root, chat, key, spec, store):
    root = Path(agent_root).resolve()
    lesson = learning.read(root, chat, key)
    if lesson.get("status") != "proposed" or not lesson.get("proposal"):
        raise ValueError("Only a proposed lesson can be trialled.")
    previous = lesson.get("trial") or {}
    if previous.get("version") == 2 and not previous.get("notified"):
        raise ValueError("A trial is already running; finish its workers first.")
    if previous and previous.get('version') != 2:
        old_ids = [previous[n] for n in ('baseline', 'variant') if previous.get(n)]
        if any(store.get(i)['status'] in lifecycle.IN_FLIGHT or store.lease_busy(i) for i in old_ids):
            raise ValueError('Legacy trial workers still active; stop them before scheduling reviewed cases.')
    if not isinstance(spec, dict):
        raise ValueError("Select reviewed development_cases and heldout_cases; past-task replay is retired.")
    from tabularium.learning import lesson_cases
    spec = lesson_cases.default_spec(root, chat, key, spec)      # the skill's own approved cases when none are chosen (2026-10-26)
    development, heldout = spec.get("development_cases", []), spec.get("heldout_cases", [])
    ids = development + heldout
    if not development or len(set(ids)) != len(ids):
        raise ValueError("Benchmark cases must be nonempty, distinct and disjoint.")
    repetitions, steps = spec.get("repetitions", RUNS), spec.get("max_steps", 12)
    if type(repetitions) is not int or not 1 <= repetitions <= 5 or type(steps) is not int or not 1 <= steps <= 60:
        raise ValueError("Use 1–5 repetitions and 1–60 steps per run.")
    available = {c["id"]: c for c in regression.load_cases(root)}
    if any(i not in available for i in ids):
        raise ValueError("Use reviewed benchmark IDs; collected answers are not independent oracles.")
    cases = [available[i] for i in ids]
    history = lesson.get("trial_history", []) + ([previous] if previous else [])
    exposed = {f for r in history for f in r.get("exposed", [])}
    if any(case_identity(available[i]) in exposed for i in heldout):
        raise ValueError("Held-out inputs already exposed by this lesson; use fresh cases.")
    p = lesson["proposal"]
    check_script = bool(p.get("check_script") or p.get("helper_script"))
    method = layers.resolve_skill_path(root, p["method_path"])
    learning.still_applies(method, p)
    baseline = method.read_text(encoding="utf-8") if method.is_file() else ""
    folder = root / "task_state" / "trials" / key / uuid.uuid4().hex
    folder.mkdir(parents=True)
    ext = ".py" if check_script else ".md"
    for arm, text in (("baseline", baseline), ("variant", learning.render_change(baseline, key, p))):
        (folder / (arm + ext)).write_text(text, encoding="utf-8")
    record = dict(version=2, proposal=proposal_id(p), folder=str(folder), cases=cases,
                  splits={i: "development" if i in development else "heldout" for i in ids},
                  exposed=[case_identity(c) for c in cases], repetitions=repetitions, max_steps=steps,
                  started=time.time(), done=False, ready=False, runs=[],
                  baseline_sha=learning._sha(folder / ("baseline" + ext)), candidate_sha=learning._sha(folder / ("variant" + ext)))
    def reserve(d):
        if d.get('status') != 'proposed' or proposal_id(d['proposal']) != record['proposal']:
            raise ValueError('Proposal changed while preparing trial.')
        if d.get('trial', {}).get('version') == 2 and not d['trial'].get('notified'):
            raise ValueError('A trial is already running.')
        if d.get('trial'):
            d.setdefault('trial_history', []).append(d['trial'])
        d['trial'] = record
    learning._update(root, chat, key, reserve)
    try:
        for case in cases:
            for attempt in range(repetitions):
                for arm in (("baseline", "variant") if attempt % 2 == 0 else ("variant", "baseline")):
                    skill = folder / (arm + ext)
                    trial = dict(lesson=key, cohort=str(folder), arm=arm, max_steps=steps,
                                 skill=str(skill), skill_sha=learning._sha(skill),
                                 checks_root=str(root),
                                 overrides={str(method): str(skill)}, fixtures=case.get("fixtures") or {})
                    row = store.start(chat, f"[Evaluation {folder.name}/{len(record['runs'])}] " + case["request"],
                                      str(case.get("context", "")), extra={"trial": trial, "notify_telegram": False})
                    record["runs"].append(dict(task=row["id"], case=case["id"], attempt=attempt + 1, arm=arm))
                    learning.set_trial(root, chat, key, record)
    except Exception as exc:
        record["scheduling_error"] = str(exc)
        raise
    finally:
        record["ready"] = True
        learning.set_trial(root, chat, key, record)
    return dict(key=key, tasks=[r["task"] for r in record["runs"]], note="Frozen screening queued; file checks and usage follow after all runs settle. Approval still controls adoption.")


def isolated(context):
    return bool((context or {}).get("trial") or (context or {}).get("eval"))


def fixtures(context):
    """What an isolated run is given in place of the outside world: the case's input files and scripted tool
    results. A lesson trial and a benchmark rerun declare them the same way and are served by the same code.
    Until 2026-12-15 only a trial was: a benchmark rerun of a case with input files found none of them."""
    context = context or {}
    return (context.get("trial") or context.get("eval") or {}).get("fixtures") or {}


def prepare_worker(context, folder):
    if not isolated(context):
        return
    output = Path(folder) / "trial_output"
    output.mkdir(parents=True, exist_ok=True)
    os.environ[TRIAL_DIR_ENV] = str(output)
    trial = context.get("trial")
    if trial:
        if not trial.get("cohort"):
            raise ValueError("Legacy trial retired; schedule reviewed cases for the current proposal.")
        if learning._sha(trial["skill"]) != trial["skill_sha"]:
            raise ValueError("Frozen trial skill changed.")
        os.environ[OVERRIDES_ENV] = json.dumps(trial["overrides"])
        os.environ[READS_ENV] = json.dumps([trial["skill"]])
        if trial.get("checks_root"):
            os.environ["AGENT_SKILL_CHECKS_ROOT"] = str(trial["checks_root"])
    for f in fixtures(context).get("files", []):                      # declared inputs, inside the run's own folder
        target = output / "inputs" / f["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f.get("content", ""), encoding="utf-8")


def scope(runtime, context=None):
    names = {(t.get("function") or t).get("name") for t in runtime._all_tools("anthropic")}
    runtime._tool_scope = names - BLOCKED_TOOLS
    trial = (context or {}).get("trial")
    runtime._fixtures = fixtures(context)
    scripted_tools = {SCRIPTED[k] for k in runtime._fixtures if k in SCRIPTED}   # answered from the fixture, never live (scripted())
    if trial:
        runtime._tool_scope = names & ({"read_file", "write_file"} | scripted_tools)
        runtime._trial = trial
        runtime.MAX_TOOL_ITERATIONS = trial["max_steps"]
    elif ((context or {}).get("eval") or {}).get("benchmark"):
        runtime._tool_scope = names & ({"read_file", "write_file", "task_checkpoint", "verify_requirement"} | scripted_tools)


def skill_prompt(prompt, baseline, candidate):
    # Standing methods may already be in the seed. Replace that copy instead of injecting contradictory rules.
    body = lambda text: text.partition('\n---')[2].lstrip() if text.startswith('---') and '\n---' in text else text
    before, after = body(baseline), body(candidate)
    if before and before in prompt:
        return prompt.replace(before, after)
    return prompt + "\n\nSkill under evaluation:\n" + candidate


SCRIPTED = {"delegate": "delegate", "verify": "execute_command", "search": "web_search"}   # fixture -> the tool it answers


def worker_prompt(context, own):
    """The system prompt of an isolated run (a trial, a calibration, a benchmark rerun): the worker's own (`own`, the prompt this agent's worker
    would have for any task), with the skill under evaluation in place of the copy it carries. Until 2026-11-30
    whoever started the trial supplied a prompt and the worker used that instead of its own: a trial started from
    the dashboard ran on the identity file alone, without the runtime's rules, so its runs behaved unlike the agent
    and unlike the runs of a trial the agent started itself."""
    prompt = own
    for method, frozen in ((context.get('trial') or {}).get('overrides') or {}).items():
        if str(method).endswith('.py'):          # a check script is run, not read
            continue
        try:
            live = Path(method).read_text(encoding='utf-8')
        except OSError:
            live = ''
        prompt = skill_prompt(prompt, live, Path(frozen).read_text(encoding='utf-8'))
    files = fixtures(context).get('files') or []
    if files:
        base = Path(os.environ.get(TRIAL_DIR_ENV, '')) / 'inputs'
        prompt += '\n\nInput files for this task (read them with read_file): ' + ', '.join(str(base / f['path']) for f in files)
    return prompt


def scripted(runtime, name, inputs):
    """In a trial worker the declared fixtures answer the delegate, the verification command and the search with
    canned results, so a method about them can be exercised without a side effect (2026-11-10). None outside an
    isolated run, and for a tool the case declared no fixture for (the scope has already refused it)."""
    fixtures = getattr(runtime, '_fixtures', None)
    if not fixtures:
        return None
    if name == 'delegate' and 'delegate' in fixtures:
        d, action = fixtures['delegate'], inputs.get('action')
        if action == 'submit':
            return json.dumps({'request_id': 'scripted-1', 'status': 'submitted',
                               'note': 'Scripted delegate (trial fixture): the result is ready; read it with action=result.'})
        if action in ('result', 'status'):
            return json.dumps({'request_id': inputs.get('request_id', 'scripted-1'), 'status': d.get('status', 'completed'), 'text': d['result']})
        return json.dumps({'request_id': inputs.get('request_id', 'scripted-1'), 'status': 'recorded', 'note': f'Scripted delegate: {action} recorded.'})
    if name == 'execute_command' and 'verify' in fixtures:
        v = fixtures['verify']
        return f"[Scripted verification (trial fixture)] exit code {int(v.get('exit_code', 0))}\n{v.get('output', '')}"
    if name == 'web_search' and 'search' in fixtures:
        return '\n\n'.join(f"{r.get('title', '')}\n{r.get('url', '')}\n{r.get('snippet', '')}" for r in fixtures['search']) or 'No results.'
    return None



def read_refusal(path):
    reads = os.environ.get(READS_ENV)
    if reads is None:
        return None
    resolved = Path(path).resolve()
    if resolved in {Path(p).resolve() for p in json.loads(reads)} or resolved.is_relative_to(Path(os.environ[TRIAL_DIR_ENV]).resolve()):
        return None
    return Refused("Trial reads are limited to the frozen skill and this run's outputs. Task inputs are in the request.")

def overridden(path):
    """The edited copy of a skill or memory file for this process/thread, or None."""
    thread_map = getattr(_THREAD_OVERRIDES, "mapping", None) or {}
    raw = json.loads(os.environ.get(OVERRIDES_ENV) or "{}")
    if not raw and not LOCAL and not thread_map:
        return None
    try:
        key = os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return None
    for mapping in (thread_map, LOCAL, raw):
        if not mapping:
            continue
        for k, v in mapping.items():
            try:
                kp = Path(k).resolve()
            except OSError:
                continue
            if os.path.normcase(str(kp)) == key:
                return v
            if not kp.exists() and "skills" in kp.parts:
                idx = kp.parts.index("skills")
                if idx >= 2:
                    shared_kp = (Path(*kp.parts[: idx - 1]) / Path(*kp.parts[idx:])).resolve()
                    if os.path.normcase(str(shared_kp)) == key:
                        return v
    return None


from contextlib import contextmanager as _contextmanager


@_contextmanager
def override_map(mapping):
    """Thread-safe temporary `{live_path: frozen_path}` override in this thread without racing across worker threads."""
    prev_thread = dict(getattr(_THREAD_OVERRIDES, "mapping", None) or {})
    normalized = {str(Path(k).resolve()): str(Path(v).resolve()) for k, v in (mapping or {}).items()}
    merged = {**prev_thread, **normalized}
    _THREAD_OVERRIDES.mapping = merged
    try:
        yield
    finally:
        _THREAD_OVERRIDES.mapping = prev_thread


class local_override:
    """`with local_override(path, replacement):` reads of `path` in this process see `replacement`."""
    def __init__(self, path, replacement):
        self.key, self.replacement = str(Path(path).resolve()), str(replacement)

    def __enter__(self):
        LOCAL[self.key] = self.replacement

    def __exit__(self, *exc):
        LOCAL.pop(self.key, None)


def write_refusal(path):
    """In a trial worker, writes outside its own trial_output folder are refused."""
    fence = os.environ.get(TRIAL_DIR_ENV)
    if not fence:
        return None
    try:
        inside = Path(path).resolve().is_relative_to(Path(fence).resolve())
    except (OSError, ValueError):
        inside = False
    return None if inside else Refused(f"Trial run: files go under {fence} only; nothing was written to {path}.")



def by_case(record):
    """What each case of a trial showed: the runs that met every check and the quality, with the new wording and
    with the current one, and whether the case is the edit's own. A trial runs every approved case of the skill;
    the others belong to other lessons, some of them not yet in the skill, so the current skill fails them and no
    wording of this edit could pass them (2026-12-08: every edit to such a skill failed its trial). A trial on
    chosen cases that include none of the edit's own is judged on all of them."""
    from tabularium.learning import lesson_cases
    key = Path(record['folder']).parent.name
    mine = {lesson_cases.case_id(key, 'case'), lesson_cases.case_id(key, 'reserved')}
    rows = []
    for case in record.get('cases', []):
        runs = {arm: [o for o in record.get('outcomes', []) if o['case'] == case['id'] and o['arm'] == arm] for arm in ('baseline', 'variant')}
        grades = {arm: [o['grade'] for o in runs[arm] if judged(o)] for arm in runs}
        mean = lambda gs: sum(g.get('quality', 0) for g in gs) / len(gs) if gs else 0.0
        rows.append(dict(id=case['id'], own=case['id'] in mine,
                         new=[bool(g.get('passed')) for g in grades['variant']], old=[bool(g.get('passed')) for g in grades['baseline']],
                         new_quality=mean(grades['variant']), old_quality=mean(grades['baseline']),
                         unjudged=sum(len(runs[arm]) - len(grades[arm]) for arm in runs)))
    if not any(r['own'] for r in rows):
        for r in rows:
            r['own'] = True
    return rows


def judged(outcome):
    """The run finished and the judge gave a verdict on every check: it says something about the wording."""
    grade = outcome.get('grade') or {}
    return outcome.get('status') == 'finished' and bool(grade) and not regression.ungraded([grade])


def worse(row):
    """The new wording did worse on this test than the current one, among the runs that were judged. A run the judge
    gave no verdict on is not a run the wording failed: until 2026-12-23 it counted as a score of zero, and a test
    judged once in four runs (the current wording, 0.75) was shown to the owner as 'worse' with the new wording."""
    if not row['new'] or not row['old']:
        return False
    rate = lambda met: sum(met) / len(met)
    allowed = spare(len(row['new'])) / len(row['new']) + 1e-9
    return rate(row['old']) - rate(row['new']) > allowed or row['old_quality'] - row['new_quality'] > allowed


def spare(runs):
    """How many of a wording's runs on one test may fall short without the trial reading it as the wording's doing:
    one from five runs up, none below. The same wording, run five times on a test nothing had changed for, met
    every check in three runs and fell short in two (2026-12-24); the rule written for two runs (every run, and
    never behind by anything) failed an edit for one such run, and at five runs would fail one that turns no
    success into four."""
    return 1 if runs >= RUNS else 0


def own_met(row):
    """The edit did what it was written for on its own test: every judged run met every check, or all but the
    spare one did and that is more runs than the current wording managed."""
    new, old = row['new'], row['old']
    short = len(new) - sum(new)
    return bool(new) and (short == 0 or (short <= spare(len(new)) and bool(old) and sum(new) / len(new) > sum(old) / len(old)))


def unseen_inconclusive(record) -> bool:
    """True when >50% of unseen episodes diverged on the candidate arm while baseline stayed <=50%."""
    unseen = record.get('unseen_replay')
    if not isinstance(unseen, dict):
        return False
    cand_div = float(unseen.get('candidate_diverged_share') or 0.0)
    base_div = float(unseen.get('baseline_diverged_share') or 0.0)
    return cand_div > 0.5 and base_div <= 0.5


def clean_pass(record):
    """The edit does what it was written for on its own case (own_met), leaves no skill case worse, and causes no unseen replay regression."""
    if record.get('scheduling_error') or not record.get('outcomes'):
        return False
    if not measured(record):
        return False
    rows = by_case(record)
    if not all(r['new'] and r['old'] and not worse(r) and (own_met(r) or not r['own']) for r in rows):
        return False
    unseen = record.get('unseen_replay')
    if isinstance(unseen, dict):
        if unseen_inconclusive(record):
            return False
        for mdata in (unseen.get('metrics') or {}).values():
            if isinstance(mdata, dict) and mdata.get('significant') and float(mdata.get('mean_delta') or 0.0) > 0.0:
                return False
        judge = unseen.get('judge')
        if isinstance(judge, dict) and judge.get('calibrated'):
            if int(judge.get('losses') or 0) > int(judge.get('wins') or 0) + TIE_MARGIN:
                return False
    return True


def sample_unseen_episodes(
    agent_dir,
    *,
    lesson_key: str,
    proposal_hash: str,
    origin_ids=(),
    source_created: float | None = None,
    task_types=(),
    tier: str = "text",
    limit: int | None = None,
    now: float | None = None,
) -> list[dict]:
    """Stratified seeded draw of unseen historical episodes excluding origin, prior exposures, look-ahead, and >120d stale."""
    from tabularium.learning import replay

    target_n = int(limit if limit is not None else (UNSEEN_N if tier == "code" else UNSEEN_FAST_N))
    if target_n <= 0:
        return []
    ref_now = float(time.time() if now is None else now)
    max_age = UNSEEN_MAX_AGE_DAYS * 86400.0
    origins = {str(x) for x in (origin_ids or ())}
    own_types = {str(t) for t in (task_types or ()) if t}

    pool = []
    for ep in replay.load_episodes(agent_dir):
        eid = str(ep.get("episode_id") or "")
        if not eid or eid in origins:
            continue
        exposed = [str(x) for x in (ep.get("exposed_to") or ())]
        if any(x == lesson_key or x.startswith(f"{lesson_key}:") for x in exposed):
            continue
        created = float(ep.get("created") or 0.0)
        if source_created is not None and created > float(source_created):
            continue
        if created and (ref_now - created) > max_age:
            continue
        pool.append(ep)

    seed = int(hashlib.sha256(f"{lesson_key}:{proposal_hash}".encode("utf-8")).hexdigest()[:16], 16)
    rng = random.Random(seed)
    in_type = [ep for ep in pool if ep.get("task_type") in own_types] if own_types else []
    out_type = [ep for ep in pool if ep.get("task_type") not in own_types] if own_types else list(pool)
    rng.shuffle(in_type)
    rng.shuffle(out_type)

    if not own_types:
        return out_type[:target_n]
    half = target_n // 2
    picked = in_type[:half] + out_type[: (target_n - half)]
    picked_ids = {e["episode_id"] for e in picked}
    if len(picked) < target_n:
        remainder = [e for e in (in_type + out_type) if e["episode_id"] not in picked_ids]
        picked.extend(remainder[: (target_n - len(picked))])
    return picked


def record_unseen_exposure(agent_dir, episode_ids, *, lesson_key: str, proposal_hash: str) -> None:
    """Persist `lesson_key:proposal_hash` in `exposed_to` so revisions draw fresh unseen episodes."""
    from tabularium.learning import replay

    replay.update_episode_exposure(agent_dir, list(episode_ids), f"{lesson_key}:{proposal_hash}")


def _extract_candidate_tokens(text: str) -> list[str]:
    """Identifiers a rule carries: file names, dates, tickers, figures. Ordinary words are not among them: a rule
    shares its words with the lesson it came from, so counting them flagged every edit."""
    found: list[str] = []
    # Filenames first so their stem/extension stay together
    for m in re.finditer(r"\b[\w.-]+\.(?:py|md|json|csv|xlsx|txt|sql|zip|html)\b", text):
        found.append(m.group(0))
    # ISO dates
    for m in re.finditer(r"\b20\d{2}-\d{2}-\d{2}\b", text):
        found.append(m.group(0))
    # Uppercase tickers / identifiers (2-6 uppercase letters)
    for m in re.finditer(r"\b[A-Z]{2,6}\b", text):
        tok = m.group(0)
        if tok not in _COMMON_CAPS:
            found.append(tok)
    # Specific decimal figures
    for m in re.finditer(r"\b\d+\.\d+%?\b", text):
        found.append(m.group(0))
    # Deduplicate preserving order
    return list(dict.fromkeys(found))


def deterministic_specificity(new_text: str, origin_texts: list[str], other_case_texts: list[str]) -> dict:
    """Identify tokens in `new_text` that appear in `origin_texts` and in no `other_case_texts`."""
    origin_blob = "\n".join(str(t or "") for t in (origin_texts or []))
    other_blob = "\n".join(str(t or "") for t in (other_case_texts or []))
    origin_low, other_low = origin_blob.lower(), other_blob.lower()

    flagged_terms = []
    for tok in _extract_candidate_tokens(str(new_text or "")):
        if tok.isupper():
            in_origin = bool(re.search(rf"\b{re.escape(tok)}\b", origin_blob))
            in_other = bool(re.search(rf"\b{re.escape(tok)}\b", other_blob))
        else:
            t_low = tok.lower()
            in_origin = t_low in origin_low
            in_other = t_low in other_low
        if in_origin and not in_other:
            flagged_terms.append(tok)
    return {"flagged": bool(flagged_terms), "origin_only_terms": flagged_terms}


def evaluate_specificity(
    agent_root,
    chat: int,
    key: str,
    new_text: str,
    *,
    method_path=None,
    critic_fn=None,
    arm_provider: str = "anthropic",
    critic_provider: str | None = None,
) -> dict:
    """Run deterministic + optional cross-provider model specificity critic before a proposal reaches the owner."""
    from tabularium.learning import lesson_cases, replay

    root = Path(agent_root).resolve()
    lesson = learning.read(root, chat, key)
    origin_texts = [str(lesson.get("title") or ""), str(lesson.get("content") or "")]
    src = str(lesson.get("source") or "")
    m_msg = re.match(r"message:(\d+)$", src)
    if m_msg:
        recall_db = root / "task_state" / "conversation_recall.sqlite3"
        if recall_db.is_file():
            with closing(sqlite_db.connect(recall_db, readonly=True, row_factory=None)) as db:
                row = db.execute("SELECT text FROM messages WHERE id=? AND chat=?", (int(m_msg.group(1)), str(chat))).fetchone()
                if row and row[0]:
                    origin_texts.append(str(row[0]))
    m_task = learning.TASK_SOURCE.search(src)
    if m_task:
        ctx_file = root / "task_state" / "background" / m_task.group(1) / "context.json"
        if ctx_file.is_file():
            try:
                c_obj = json.loads(ctx_file.read_text(encoding="utf-8"))
                origin_texts.extend([str(c_obj.get("request") or ""), str(c_obj.get("context") or "")])
            except (OSError, ValueError):
                pass

    approved = lesson_cases.approved_cases(root)
    other_cases = [
        c for c in approved
        if key not in (c.get("lesson_from") or ())
        and (not method_path or str(c.get("skill") or "") in str(method_path))
    ]
    other_texts = [f"{c.get('request', '')}\n{c.get('context', '')}\n{c.get('rule', '')}" for c in other_cases]

    det = deterministic_specificity(new_text, origin_texts, other_texts)
    result = {
        "case_specific": det["flagged"],
        "reusable_rule": "",
        "specific_terms": list(det["origin_only_terms"]),
        "note": "Origin-only terms detected deterministically." if det["flagged"] else "No origin-only terms detected.",
    }
    if critic_fn is not None:
        resolved_critic = critic_provider or replay.select_judge_provider(arm_provider)
        replay.verify_cross_provider(arm_provider, resolved_critic)
        prompt = json.dumps(
            {
                "proposed_edit": new_text,
                "origin_summary": "\n".join(t for t in origin_texts if t)[:2000],
                "unrelated_cases": [c.get("request", "") for c in other_cases[:3]],
            },
            ensure_ascii=False,
        )
        raw = critic_fn(prompt, CRITIC_SCHEMA)
        if isinstance(raw, tuple):
            raw = raw[0]
        parsed = json.loads(raw)
        merged_terms = list(dict.fromkeys([*result["specific_terms"], *(parsed.get("specific_terms") or [])]))
        result = {
            "case_specific": bool(result["case_specific"] or parsed.get("case_specific")),
            "reusable_rule": str(parsed.get("reusable_rule") or ""),
            "specific_terms": merged_terms,
            "note": str(parsed.get("note") or result["note"]),
            "critic_provider": resolved_critic,
        }
    return result


def tally(record):
    """How a finished trial came out, as the owner reads it."""
    rows = by_case(record)
    own, others = [r for r in rows if r['own']], [r for r in rows if not r['own']]
    new, old = [x for r in own for x in r['new']], [x for r in own for x in r['old']]
    if not others:
        return f"with the new wording {sum(new)} of {len(new)} runs met every check, with the current wording {sum(old)} of {len(old)}"
    return (f"on its own test the new wording met every check in {sum(new)} of {len(new)} runs, the current wording in {sum(old)} of {len(old)}; "
            f"of the skill's {len(others)} other test{'s' if len(others) > 1 else ''}, {sum(map(worse, others)) or 'none'} came out worse")


def summary(record, edit_of=None):
    """A finished trial as the owner reads it on the edit's card: the verdict, what a pass is, the task each test
    gives, and for every check what each run did with the current wording and with the new one. Until 2026-12-08
    the card showed the evidence file (report.md), then counts with no account of the test or of a pass.
    edit_of(lesson key) says where another test's own edit stands ('applied', 'proposed', 'retired'...)."""
    words = lambda text, limit: ' '.join(str(text or '').replace('**', '').split()).lstrip('- ')[:limit].rstrip('.')
    rows, attempts = by_case(record), sorted({o['attempt'] for o in record['outcomes']})
    tests = []
    for case, row in zip(record.get('cases', []), rows):
        runs = {(o['arm'], o['attempt']): o for o in record['outcomes'] if o['case'] == case['id']}
        def marks(arm, check):
            """Per run: True met, False missed, None when the run did not finish or the check was not graded."""
            out = []
            for attempt in attempts:
                run = runs.get((arm, attempt))
                item = next((i for i in ((run or {}).get('grade') or {}).get('items', []) if i.get('id') == check), None)
                out.append(None if not run or run['status'] != 'finished' or not item or item.get('status') not in ('passed', 'failed')
                           else item['status'] == 'passed')
            return out
        checks = [dict(name=words(r.get('description') or r['id'], 160), current=marks('baseline', r['id']), new=marks('variant', r['id']))
                  for r in case.get('requirements', [])]
        def met(arm):
            """'3 of 3 checks in run 1, run 2 not judged': what the table shows, in words."""
            said = []
            for n, attempt in enumerate(attempts):
                column = [c[arm][n] for c in checks]
                said.append(f"run {n + 1} not judged" if None in column or not column else
                            f"{sum(column)} of {len(column)} checks in run {n + 1}")
            return ', '.join(said)
        test = dict(id=case['id'], own=row['own'], name=words(case.get('rule'), 110) or case['id'], task=words(case.get('request'), 260), checks=checks,
                    score=f"Checks met with the current wording: {met('current')}. With the new wording: {met('new')}.")
        if not row['own']:
            better = bool(row['new'] and row['old']) and not worse(row) and (
                sum(row['new']) / len(row['new']) > sum(row['old']) / len(row['old']) or row['new_quality'] > row['old_quality'])
            test['outcome'] = ('not judged' if not row['new'] or not row['old'] else
                               'worse' if worse(row) else 'better' if better else 'same')
            test['note'] = {'not judged': 'too few of its runs were judged to compare the two wordings',
                            'worse': 'the new wording met fewer of its checks than the current one',
                            'better': 'the new wording met more of its checks than the current one',
                            'same': 'the new wording did as well as the current one'}[test['outcome']]
            if test['outcome'] == 'same' and (sum(row['new']) / len(row['new']) < sum(row['old']) / len(row['old']) or row['new_quality'] < row['old_quality']):
                test['note'] = 'the new wording fell short in one run more than the current one, which is within what the same wording does from run to run'
            origin = next(iter(case.get('lesson_from') or []), '')
            stands = edit_of(origin) if edit_of and origin else ''
            if stands and row['old'] and not all(row['old']):
                test['note'] += {'proposed': '; the edit this test was written for is not applied yet',
                                 'candidate': '; the edit this test was written for is not applied yet',
                                 'retired': '; the edit this test was written for was dropped'}.get(stands, '')
        tests.append(test)
    own, others = [t for t in tests if t['own']], [t for t in tests if not t['own']]
    every = f"each of the {len(attempts)} runs" if len(attempts) > 1 else 'the run'
    loose = spare(len(attempts))
    needed = (f"at least {len(attempts) - loose} of the {len(attempts)} runs must meet every check of {{where}} (and more runs than with the current wording, if one falls short)"
              if loose else f"{every} must meet every check of {{where}}")
    behind = "fall more than one run behind the current wording" if loose else None
    own_rows = [r for r in rows if r['own']]
    all_met = all(all(r['new']) for r in own_rows)
    did = every if all_met else f"{sum(sum(r['new']) for r in own_rows)} of the {sum(len(r['new']) for r in own_rows)} runs"
    verdict = 'passed' if clean_pass(record) else 'not passed' if measured(record) else 'not measured'
    total, unjudged = len(record['outcomes']), sum(r['unjudged'] for r in rows)
    if verdict == 'passed':
        headline = (f"With the new wording, {did} met every check" +
                    (f" of the edit's own test, and none of the skill's {len(others)} other test{'s' if len(others) > 1 else ''} did worse."
                     if others else ", and no test scored lower than with the current wording."))
    elif verdict == 'not measured':
        headline = (record.get('scheduling_error') and "The trial's runs could not be started, so there is nothing to compare." or
                    f"{unjudged} of the {total} runs could not be judged (shown as –), so this trial says nothing for or against the new wording. "
                    "What was judged is below.")
    else:
        why = []
        for test, row in zip(tests, rows):
            if row['own'] and not own_met(row):
                missed = [c['name'] for c in test['checks'] if False in c['new']]
                why.append("the new wording missed " + ('; '.join(f'"{m}"' for m in missed[:3]) if missed else 'a check') +
                           (" in its own test" if others else f' in the test "{test["name"]}"'))
            elif worse(row):
                why.append(("in its own test " if row['own'] else f'in the other test "{test["name"]}" ') + "the new wording did worse than the current one")
        headline = (('; '.join(why) or "the new wording did not meet the rule for a pass")[0].upper() +
                    ('; '.join(why) or "the new wording did not meet the rule for a pass")[1:] + '.')
    return dict(verdict=verdict, headline=headline,
                pass_means=(f"with the new wording, {needed.format(where="the edit's own test")}, and no other test of this skill may {behind or 'do worse than with the current wording'}."
                            if others else f"with the new wording, {needed.format(where='every test')}, and none may {behind or 'score lower than with the current wording'}."),
                runs=len(attempts), own=own, others=others, evidence=record.get('report', ''))


def notice(key, lesson, record, outcome):
    """The one message a finished trial sends the owner: what was tried, how it came out, what happens next. The
    run-by-run evidence (report.md) is on the edit's card and in the trial folder; until 2026-12-08 it was the message."""
    p = lesson.get('proposal') or {}
    wording = ' '.join((p.get('new_text') or '(delete) ' + str(p.get('current_text', ''))).split())
    said = {'applied': f"passed its trial and was applied to {Path(p.get('method_path', 'SKILL.md')).name}: {tally(record)}.",
            'revise': f"FAILED its trial and was not applied: {tally(record)}. Its author is writing a different wording; "
                      "that comes to your list with this result beside it.",
            'verdict': f"finished its trial: {tally(record)}. Nothing was applied; it is on your list for your verdict.",
            'unmeasured': "was tried, but its trial could not be measured: a run did not finish or could not be graded. "
                          "Nothing was applied; it is on your list."}[outcome]
    return f"Skill edit {key} {said}\n\nThe edit: {wording[:300]}"


def measured(record):
    """Every run of the trial finished and was graded: its result says something about the wording."""
    outcomes = record.get('outcomes') or []
    return bool(outcomes) and not record.get('scheduling_error') and all(o['status'] == 'finished' for o in outcomes) \
        and not regression.ungraded([o['grade'] for o in outcomes])


REVISE = """[Skill edit second wording {key}] {owner} said to apply your edit {key}. Its trial ran first and the edit did not pass: {tally}. It was not applied. Write a different wording. Do not message {owner}.

The wording that was tried:
{wording}

Each check of the trial, by how many runs met it with the current skill and with your wording in it:
{table}

What the runs with your wording actually produced:
{outputs}

Read those outputs before you write anything: they show what an agent did with your wording in front of it. Then say which of these it is:
(a) The wording did not change what the agent does: too general to act on, missing the step that matters, or about something else than the checks that failed. Propose a different edit with lesson action=propose on {key} (the same rules as any edit; never the wording that failed, reworded), then lesson action=trial on {key} so it is tried on the same cases. {owner} is shown the new wording with the result of the first and of this one.
(b) No wording of this rule would do it: the current skill already meets the checks, or what went wrong is not a matter of method. Change nothing; end the task with one paragraph saying which and what you would do instead. It is shown to him with the edit.
Never change the trial case to make a wording pass."""


def revise(store, chat, key, lesson, record):
    """An edit that failed the trial the owner's go started goes back to the agent that wrote it for a different
    wording, with what each check showed (2026-12-01, the owner: [quote removed]; until then the same wording returned to his list and his only
    choices were to adopt what had just failed or to drop the lesson). The edit is off his list while the agent
    works; close_revisions puts it back."""
    from tabularium.core import roster
    from tabularium.learning import lesson_cases
    lines, outputs = [], []
    for case in record['cases']:
        runs = [o for o in record['outcomes'] if o['case'] == case['id']]
        described = {r['id']: r.get('description', '') for r in case.get('requirements', [])}
        table = lesson_cases.by_requirement([o['grade'] for o in runs if o['arm'] == 'baseline'], [o['grade'] for o in runs if o['arm'] == 'variant'])
        for name, row in table.items():
            lines.append(f"- {case['id']} / {name} ({' '.join(str(described.get(name, '')).split())[:160]}): {row['floor']} of {row['of'][0]} "
                         f"with the current skill, {row['ceiling']} of {row['of'][1]} with your wording."
                         + (f" The grader on a run that missed it: {row['said']}" if row['said'] else ''))
        outputs += [f"- {case['id']}, run {o['attempt']}: {o['answer']} and the folder trial_output beside it" for o in runs if o['arm'] == 'variant']
    p = lesson['proposal']
    request = REVISE.format(key=key, owner=roster.owner(), tally=tally(record), wording=p.get('new_text') or f"(delete) {p.get('current_text', '')}",
                            table='\n'.join(lines), outputs='\n'.join(outputs))
    task = store.start(chat, request, '', extra={'notify_telegram': False, 'meta': True},
                       completion_items=[{'item': f"A different wording of {key} is proposed and its trial started, or the result says in one paragraph why no wording would do",
                                          'check': 'lesson action=trial returned its runs, or the paragraph is the result', 'critical': True}])
    learning._update(store.agent_dir, chat, key, lambda d: d.update(revision=dict(
        task=task['id'], proposal=record['proposal'], new_text=p.get('new_text', ''), tally=tally(record), at=time.time())))
    return task['id']


def close_revisions(store):
    """A revision whose task has ended returns the edit to the owner's list: with the new wording when the agent
    proposed one, otherwise with what the agent concluded."""
    db = learning.ProjectStore(store.agent_dir).connect()
    try:
        rows = list(db.execute("SELECT chat,key,data FROM records WHERE kind='lesson' AND json_extract(data, '$.revision.task') IS NOT NULL"))
    finally:
        db.close()
    for row in rows:
        d = json.loads(row['data'])
        try:
            task = store.get(d['revision']['task'])
        except (KeyError, ValueError, TypeError):
            task = None
        if task and (task['status'] in lifecycle.IN_FLIGHT or store.lease_busy(task['id'])):
            continue
        said = ''
        if d.get('status') == 'proposed' and proposal_id(d.get('proposal') or {}) == d['revision'].get('proposal'):
            result = store.directory(task['id']) / 'result.txt' if task else None
            said = (' '.join(result.read_text(encoding='utf-8').split())[:900] if result and result.exists()
                    else f"the task ended as {task['status'] if task else 'lost'} without a result")

        def change(dd, said=said):
            dd['revision'].pop('task', None)
            if said:
                dd['revision']['said'] = said
        learning._update(store.agent_dir, row['chat'], row['key'], change)


def reconcile(store, send, now=None):
    now = time.time() if now is None else now
    db = learning.ProjectStore(store.agent_dir).connect()
    try:
        rows = list(db.execute("SELECT chat,key,data FROM records WHERE kind='lesson' AND json_extract(data, '$.trial.version')=2"))
    finally:
        db.close()
    for row in rows:
        lesson_data = json.loads(row['data'])
        if lesson_data.get('status') != 'proposed' or (lesson_data.get('proposal') or {}).get('code_spec'):
            continue
        record = lesson_data['trial']
        if not record.get('ready') or record.get('notified'):
            continue
        if not record.get('done'):
            tasks = [store.get(r['task']) for r in record['runs']]
            if any(t['status'] in lifecycle.IN_FLIGHT or store.lease_busy(t['id']) for t in tasks):
                continue
            if (record.get('grading') or {}).get('after', 0) > now:
                continue
            cases = {c['id']: c for c in record['cases']}
            outcomes = []
            for run, task in zip(record['runs'], tasks):
                folder = store.directory(task['id'])
                answer = folder / 'result.txt'
                text = answer.read_text(encoding='utf-8') if answer.exists() else ''
                grade = regression.grade(regression.api_judge, cases[run['case']], text, folder / 'trial_output')
                if task['status'] != 'finished':
                    grade.update(passed=False, quality=0, note='Run did not finish: ' + task['status'])
                outcomes.append(dict(run, status=task['status'], grade=grade,
                                     usage=regression.generation_usage(folder), answer=str(answer)))
            silent = regression.ungraded([o['grade'] for o in outcomes])
            if silent and regression.grading_owed(record, silent, now):     # the judge did not answer: grade the saved runs again later
                learning.set_trial(store.agent_dir, row['chat'], row['key'], record)
                continue
            record.update(done=True, finished=time.time(), outcomes=outcomes)
            (Path(record['folder']) / 'evidence.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
            path = Path(record['folder']) / 'report.md'
            path.write_text(render_report(record), encoding='utf-8')
            record['report'] = str(path)
            learning.set_trial(store.agent_dir, row['chat'], row['key'], record)
        auto = lesson_data.get('auto_apply')
        if auto and clean_pass(record):
            delivered = send(row['chat'], notice(row['key'], lesson_data, record, 'applied'))
            if delivered is False:
                raise OSError('Lesson comparison was not delivered')
            record['notified'] = True
            learning.set_trial(store.agent_dir, row['chat'], row['key'], record)
            try:
                learning.approve(store.agent_dir, row['chat'], row['key'], auto['source_id'], auto['quote'])
            except ValueError:
                learning._update(store.agent_dir, row['chat'], row['key'], lambda d: (d.pop('auto_apply', None), d.pop('case_requested', None)))
        else:
            if auto:
                learning._update(store.agent_dir, row['chat'], row['key'], lambda d: (d.pop('auto_apply', None), d.pop('case_requested', None)))
            again = bool(auto) and measured(record)      # his go, and the wording is what failed: its author writes another
            delivered = send(row['chat'], notice(row['key'], lesson_data, record, 'revise' if again else 'verdict' if measured(record) else 'unmeasured'))
            if delivered is False:
                raise OSError('Lesson comparison was not delivered')
            record['notified'] = True
            learning.set_trial(store.agent_dir, row['chat'], row['key'], record)
            if again:
                revise(store, row['chat'], row['key'], lesson_data, record)
    close_revisions(store)


def render_report(record):
    lines = ['Skill trial: paired screening, not proof of general improvement.',
             'Development and held-out scores stay separate. No automatic approval. Subjective checks remain unverified.',
             f"Allowance: one session, at most {record['max_steps']} steps; {record['repetitions']} repetitions. This is not a token ceiling."]
    if record.get('scheduling_error'):
        lines.append('INCONCLUSIVE: incomplete scheduling: ' + record['scheduling_error'])
    for case in record['cases']:
        lines.append(f"\n{record['splits'][case['id']]} — {case['id']}")
        for attempt in range(1, record['repetitions'] + 1):
            pair = [r for r in record['outcomes'] if r['case'] == case['id'] and r['attempt'] == attempt]
            for run in pair:
                u, g = run['usage'], run['grade']
                usage = f"input={u.get('input_total')}, cached={u.get('cache_read')}, output={u.get('output')}" if u.get('known') else 'usage unknown; no token-saving claim'
                lines.append(f"  {attempt} {run['arm']}: {run['status']}; quality={g['quality']:.2f}, all checks pass={g['passed']}; {usage}. Output: {run['answer']}")
            comparable = len(pair) == 2 and all(r['status'] == 'finished' and r['usage'].get('known') and r['usage'].get('routes') for r in pair)
            comparable = comparable and sorted(pair[0]['usage']['routes'], key=str) == sorted(pair[1]['usage']['routes'], key=str)
            if comparable:
                arms = {r['arm']: r for r in pair}
                a, b = arms['baseline'], arms['variant']
                lines.append(f"  Change: quality {b['grade']['quality'] - a['grade']['quality']:+.2f}; input tokens {b['usage']['input_total'] - a['usage']['input_total']:+}; output tokens {b['usage']['output'] - a['usage']['output']:+}.")
            else:
                lines.append('  INCONCLUSIVE: incomplete run or missing/mismatched measured route and usage.')
    lines.append('Review files and case relevance before deciding. No skill changed. Evidence: ' + record['folder'])
    return '\n'.join(lines)
