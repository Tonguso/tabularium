"""Which code a worker ran: the Git commit of the checkout that holds the package (2026-10-21; home-independent 2026-11-09).

Until today the source tree had no version history; backups and OPERATIONS.txt helped recovery but could not say
which code, prompts and skills a task actually ran on. Now each worker attempt records the commit it started from,
and a restart refuses to switch the agents to uncommitted changes, so every running release is a commit.
"""
from tabularium.paths import PACKAGE, child_env, home as _home
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

MARKER = "RELEASE.json"           # written beside the package in a snapshot: the release identity it was exported as
SNAPSHOTS = ".release"            # <home>/.release/<commit>/src/tabularium
PIDS = ".pids"                    # <snapshot>/.pids/<pid>: the processes running this snapshot; it is never pruned under them
KEEP_SNAPSHOTS = 2
# What a release is: the package it ships (archive() packs exactly this) and the suites that certify it. Agent folders
# are the home's data, read live by the running agents: the dashboard writes routing.json there and agents edit their
# own skills. Counted as source they failed every release that met a dashboard save (three on 2026-11-15) and could stop
# an agent at startup ('Source changed during agent startup').
SHIPPED = "src/tabularium/"


def certified(name):
    """True for a tracked file a release is made of: the package, the suite, or a suite kept in an agent's folder."""
    parts = name.split("/")
    return name.startswith((SHIPPED, "tests/")) or (len(parts) > 2 and parts[1] == "tests")


def suites(checkout):
    """The test folders of a checkout: its own, then any an agent folder carries (one that holds tests; a left-over
    empty folder is not a suite)."""
    return ("tests", *sorted(p.parent.name + "/tests" for p in Path(checkout).glob("*/tests")
                             if p.parent.name != "src" and any(p.glob("test_*.py"))))

ROOT = _home()


def _register():
    """A process running from a snapshot leaves its pid in it (2026-11-14: a worker's snapshot was pruned under it by
    the second release since, and its next lazy import failed)."""
    if (PACKAGE / MARKER).exists():
        try:
            folder = PACKAGE.parent.parent / PIDS
            folder.mkdir(exist_ok=True)
            (folder / str(os.getpid())).write_text("", encoding="utf-8")
        except OSError:
            pass


_register()


def in_use(base):
    """True while a live process runs from snapshot `base`; the pids of dead processes are forgotten."""
    from tabularium.ops.supervisor import alive
    busy = False
    for entry in (Path(base) / PIDS).glob("*"):
        try:
            if entry.name.isdigit() and alive(int(entry.name)):
                busy = True
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            busy = True
    return busy


CHECKOUT = "TABULARIUM_CHECKOUT"


def repo(start=PACKAGE):
    """The Git checkout that holds the package, else None: an installed package has no release of its own, a home
    that is a Git repository of its own data is not the code's version, and a snapshot (RELEASE.json beside the
    package) is the export of a commit, whatever checkout it sits under. One process runs a snapshot and still has a
    checkout: the supervisor, which the command line moves onto the released snapshot and tells where the checkout
    is (CHECKOUT), because it tests and exports releases from there."""
    if (start / MARKER).exists():
        named = os.environ.get(CHECKOUT, "")
        return Path(named) if named and (Path(named) / ".git").exists() else None
    for folder in (start, *start.parents):
        if (folder / ".git").exists():
            return folder
    return None


REPO = repo()
os.environ.pop(CHECKOUT, None)             # for this process alone: nothing it starts inherits a checkout


def commit(checkout=None):
    """The current commit id of the checkout (default: the package's own), read from .git without running git (cheap
    enough for every worker start); '' if none."""
    repo = Path(checkout) if checkout else REPO
    if repo is None:
        return ""
    git = repo / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head
        ref = head[5:]
        loose = git / ref
        if loose.exists():
            return loose.read_text(encoding="utf-8").strip()
        for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                return line.split()[0]
    except OSError:
        pass
    return ""


def uncommitted(checkout=None):
    """Tracked release files (SHIPPED and its suites) changed since the last commit; [] when clean. The home's data in
    the agent folders is not a release file, whatever git tracks."""
    repo = Path(checkout) if checkout else REPO
    if repo is None:
        return []
    out = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if out.returncode:
        raise RuntimeError("git status failed: " + out.stderr.strip()[:300])
    changed = [line[3:].split(" -> ")[-1].strip('"') for line in out.stdout.splitlines() if line.strip()]
    return [name for name in changed if certified(name)]


def identity(checkout=None):
    """Fingerprint of the code: the checkout's versioned executable files and resources, never task data or memory.
    An installed package without a checkout is fingerprinted from its own files, so startup and adoption still agree."""
    import hashlib
    digest = hashlib.sha256()
    if not checkout and (PACKAGE / MARKER).exists():          # a snapshot carries the identity it was exported as
        return json.loads((PACKAGE / MARKER).read_text(encoding="utf-8"))
    repo = Path(checkout) if checkout else REPO
    if repo is None:
        for path in sorted(p for p in PACKAGE.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            if path.suffix in ('.py', '.bat', '.json', '.js', '.html', '.css'):
                digest.update(path.relative_to(PACKAGE).as_posix().encode() + b'\0')
                digest.update(path.read_bytes())
        return {'commit': '', 'digest': digest.hexdigest()}
    result = subprocess.run(['git', '-C', str(repo), 'ls-files', '-z'], capture_output=True, timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError('Cannot identify release source')
    for name in sorted(result.stdout.decode('utf-8').split('\0')):
        if not name.startswith(SHIPPED):                          # the shipped package only, as archive() packs it
            continue
        if Path(name).suffix not in ('.py', '.bat', '.json', '.js', '.html', '.css'):
            continue
        digest.update(name.encode()+b'\0')
        digest.update((repo/name).read_bytes())
    return {'commit': commit(repo), 'digest': digest.hexdigest()}


def source():
    """The code a release would be made of: the checkout as it stands, or this process's own where there is none."""
    return identity(REPO)


def archive(commit_id):
    """The committed tree as a tar from git: the working tree's edits are never in it."""
    out = subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", commit_id, "src/tabularium"],
                         capture_output=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if out.returncode:
        raise RuntimeError("git archive failed: " + out.stderr.decode("utf-8", errors="replace").strip()[:300])
    return out.stdout


LKG_TAG = "harness/lkg"
LESSON_KEY_RE = re.compile(r"\b(lesson-[A-Za-z0-9_]+)\b")


def lkg_path(root=None) -> Path:
    return Path(root or ROOT) / "dashboard" / "lkg.json"


def read_lkg(root=None) -> dict:
    path = lkg_path(root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record_lkg(root, target: dict, *, tag: str = LKG_TAG) -> dict:
    """Persist last-known-good release in `dashboard/lkg.json` and move Git tag `harness/lkg` to `target['commit']`."""
    from tabularium.core.agent_runtime import atomic_json

    base_root = Path(root or ROOT)
    payload = {
        "commit": str(target.get("commit") or ""),
        "digest": str(target.get("digest") or ""),
        "since": time.time(),
        "tag": tag,
    }
    atomic_json(lkg_path(base_root), payload)
    if REPO is not None and payload["commit"]:
        subprocess.run(
            ["git", "-C", str(REPO), "tag", "-f", tag, payload["commit"]],
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    return payload


def snapshot(target, root=None):
    """The exported package of release `target` (commit and digest), under <home>/.release/<commit>/src: what every
    component and worker runs. Exported once, from the commit, with the identity written beside the package; the
    export of the same release is reused; snapshots beyond KEEP_SNAPSHOTS go (never pruning the LKG snapshot). None without a checkout (an installed
    package runs itself). Until 2026-11-12 every process imported the package from the working tree, so an edit on
    disk reached running agents through their lazy imports and every new worker before any test or commit (the
    themes->dockets rename on disk broke the docket loop in every agent for two hours)."""
    if REPO is None or not target or not target.get("commit"):
        return None
    base = Path(root or ROOT) / SNAPSHOTS / target["commit"]
    marker = base / "src" / "tabularium" / MARKER
    try:
        if json.loads(marker.read_text(encoding="utf-8")) == target:
            return base / "src"
    except (OSError, ValueError):
        pass
    tmp = base.with_name(base.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    with tarfile.open(fileobj=io.BytesIO(archive(target["commit"]))) as tar:
        tar.extractall(tmp, filter="data")
    (tmp / "src" / "tabularium" / MARKER).write_text(json.dumps(target), encoding="utf-8")
    shutil.rmtree(base, ignore_errors=True)
    os.replace(tmp, base)
    lkg_commit = read_lkg(root).get("commit") or ""
    kept = sorted((p for p in base.parent.iterdir() if p.is_dir() and not p.name.endswith(".tmp")),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    for old in kept[KEEP_SNAPSHOTS:]:
        if old.name == lkg_commit:
            continue
        if not in_use(old):
            shutil.rmtree(old, ignore_errors=True)
    return base / "src"


def current(root=None):
    """The release a fresh component runs: the tested one once a release is replacing processes or has completed;
    until then, and after a release that failed, the last one that completed (`running`, carried from record to
    record by queue). A crash restart or a cold start therefore never runs untested code and never waits for a
    release. Only a home that has completed no release yet runs the checkout as it stands.
    Until 2026-12-22 a record that was queued, testing or failed named no release to run, so the supervisor started
    nothing: a release refused on 2026-12-21 13:53 left every agent and the dashboard off after the machine
    restarted the next day, for six hours, with nothing said."""
    record = request(root)
    if record.get("tested") and record.get("status") in ("draining", "complete"):
        return record["tested"]
    if record.get("running"):
        return record["running"]
    lkg = read_lkg(root)
    if lkg.get("commit") and lkg.get("digest"):
        return {"commit": lkg["commit"], "digest": lkg["digest"]}
    return source()


ACTIVE = ("queued", "testing", "draining")


def request(root=None) -> dict:
    """The release record, {} when there is none or it cannot be read."""
    try:
        data = json.loads((Path(root or ROOT) / "dashboard" / "restart_status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def in_flight(root=None) -> bool:
    return request(root).get("status") in ACTIVE


def queue(root, target, **labels) -> dict:
    """Ask for a release of `target`: the one way any release begins, whoever asks (an author, an approved lesson, a
    rollback). The record is written as 'queued' and from there only the supervisor advances it: it tests the
    source, drains, starts and verifies. `labels` say what the release is (lesson_key, rollback_of). A second
    request for the release already in flight returns that one; any other is refused until it ends."""
    from tabularium.core import roster
    from tabularium.core.agent_runtime import atomic_json

    base = Path(root or ROOT)
    prior = request(base)
    if prior.get("target") and prior.get("status") in ACTIVE:
        if prior["target"] == target:
            return prior
        raise RuntimeError("A release is already active; finish it before requesting another")
    record = {"id": uuid.uuid4().hex, "agent": "all", "status": "queued", "target": target,
              "components": [*roster.agents(), "dashboard"], "updated": time.time(), **labels}
    running = prior.get("tested") if prior.get("status") == "complete" else prior.get("running")
    if running:                                   # what is running does not change because a release is asked for
        record["running"] = running
    atomic_json(base / "dashboard" / "restart_status.json", record)
    return record


def same_source(a, b):
    return bool(a and b and a.get('digest') and a.get('digest') == b.get('digest'))


def test_version(root, target):
    """The checkout's suites certify the source, unchanged across the entire run. They run with the checkout as their
    home and without this home's settings, so a green gate does not depend on this machine's credentials. An installed
    package has no suites to run (it was tested when it was built)."""
    import sys
    from tabularium import config
    if not same_source(source(), target) or uncommitted():
        raise RuntimeError('Source changed before tests; request a new release')
    if REPO is None:
        return target
    python = str(Path(sys.executable).with_name('python.exe')) if sys.platform == 'win32' else sys.executable
    settings = config.settings_keys(root)
    env = {k: v for k, v in child_env(REPO).items() if k not in settings}
    repo_src = str((REPO / 'src').resolve())
    if (REPO / 'src').is_dir():
        rest_py = [p for p in env.get('PYTHONPATH', '').split(os.pathsep) if p and p != repo_src]
        env['PYTHONPATH'] = os.pathsep.join([repo_src, *rest_py])
    if (REPO / 'tests' / 'roster.json').is_file():
        env['TABULARIUM_ROSTER'] = str(REPO / 'tests' / 'roster.json')     # the suites' own cast, never this home's
    for directory in suites(REPO):
        result = subprocess.run([python, '-B', '-X', 'utf8', '-m', 'unittest', 'discover', '-s', str(REPO/directory)],
                                capture_output=True, timeout=1200, encoding='utf-8', errors='replace', env=env, cwd=str(REPO),
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        log = root/'logs/release-tests.log'
        log.parent.mkdir(parents=True, exist_ok=True)
        output = log.open('a', encoding='utf-8')
        try: output.write(result.stdout+'\n'+result.stderr)
        finally: output.close()
        if result.returncode:
            raise RuntimeError(f'Tests failed in {directory}; see logs/release-tests.log')
    if not same_source(source(), target) or uncommitted():
        raise RuntimeError('Source changed during tests; request a new release')
    return target


PROBE_SECONDS = 900               # one real turn on each route of an agent's sequence: the CLI start, the model, one tool call


def prove(root, target, agents):
    """Each agent answers one real turn on every route of its sequence on release `target` before any process is
    replaced: `tabularium probe` in its own process, on the release's exported source, with the agent's real prompt
    and tools. The suites replace
    the model with a stand-in, so they cannot see a request the provider refuses (2026-11-24: a fifth cache marker
    passed every test and failed every turn for an hour). Raises naming each agent that did not answer."""
    import sys
    root = Path(root)
    python = str(Path(sys.executable).with_name('python.exe')) if sys.platform == 'win32' else sys.executable
    env = child_env()
    src = snapshot(target, root)
    if src is not None:
        others = [p for p in env.get('PYTHONPATH', '').split(os.pathsep) if p and p not in (str(src), str(PACKAGE.parent))]
        env['PYTHONPATH'] = os.pathsep.join([str(src), *others])
    running = []
    for name in agents:
        folder = root/name/'task_state'/'probe'          # in the agent's own folder: its prompt is written there
        shutil.rmtree(folder, ignore_errors=True)
        (folder/'task_state').mkdir(parents=True)
        running.append((name, subprocess.Popen(
            [python, '-B', '-X', 'utf8', '-m', 'tabularium', '--home', str(root), 'probe', name, str(folder)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace',
            env=env, cwd=str(root), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))))
    failed = []
    for name, process in running:
        try:
            output = process.communicate(timeout=PROBE_SECONDS)[0] or ''
        except subprocess.TimeoutExpired:
            from tabularium.core import execution_host
            execution_host.kill_tree(process.pid)
            process.kill()
            output = (process.communicate()[0] or '') + f'\nPROBE {{"ok": false, "error": "no answer in {PROBE_SECONDS} seconds"}}'
        lines = [line for line in output.splitlines() if line.startswith('PROBE ')]
        try:
            record = json.loads(lines[-1][6:]) if lines else {}
        except ValueError:
            record = {}
        ok = bool(record.get('ok')) and process.returncode == 0
        with (root/'logs/release-tests.log').open('a', encoding='utf-8') as log:
            log.write(f"probe {name}: {'passed' if ok else 'FAILED'} {json.dumps(record, ensure_ascii=False)}\n"
                      + ('' if ok else '\n'.join(output.splitlines()[-30:]) + '\n'))
        if not ok:
            failed.append(f"{name}: {record.get('error') or 'the probe ended without a result'}")
    if failed:
        raise RuntimeError('A real turn failed on this release; see logs/release-tests.log. ' + '; '.join(failed)[:600])


def _git_lines(repo_dir: Path, *args: str) -> list[str]:
    out = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return [line.strip() for line in out.stdout.splitlines() if line.strip()] if out.returncode == 0 else []


def inspect_commits_since_lkg(repo_dir: Path, lkg_commit: str, target_commit: str) -> tuple[list[dict], list[dict]]:
    """Return `(all_commits, lesson_commits)` in `lkg_commit..target_commit` (oldest first)."""
    if not lkg_commit or not target_commit or lkg_commit == target_commit:
        return [], []
    anc = subprocess.run(
        ["git", "-C", str(repo_dir), "merge-base", "--is-ancestor", lkg_commit, target_commit],
        capture_output=True,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if anc.returncode != 0:
        return [], []
    raw_commits = list(reversed(_git_lines(repo_dir, "log", "--format=%H|%s", f"{lkg_commit}..{target_commit}")))
    parsed: list[dict] = []
    reverted_keys: set[str] = set()
    for line in raw_commits:
        sha, _, subject = line.partition("|")
        if subject.lower().startswith("revert "):
            m_rev = LESSON_KEY_RE.search(subject)
            rev_key = m_rev.group(1) if m_rev else None
            if rev_key:
                reverted_keys.add(rev_key)
            parsed.append({"commit": sha, "subject": subject, "lesson_key": None, "revert_of": rev_key, "files": []})
            continue
        tags = _git_lines(repo_dir, "tag", "--points-at", sha, "harness/lesson-*")
        key = None
        if tags:
            key = tags[0].split("/", 1)[1]
        else:
            m = LESSON_KEY_RE.search(subject)
            if m and subject.lower().startswith("harness "):
                key = m.group(1)
        files = _git_lines(repo_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", sha)
        parsed.append({"commit": sha, "subject": subject, "lesson_key": key, "revert_of": None, "files": files})

    all_commits = [
        c for c in parsed
        if not (c.get("lesson_key") in reverted_keys or c.get("revert_of") in reverted_keys)
    ]
    lesson_commits = [c for c in all_commits if c.get("lesson_key")]
    return all_commits, lesson_commits


def _enforce_lesson_release_rules(root, target) -> None:
    """A release brings in one new lesson change at most, and none touches `layers.PROTECTED`. Other authors' commits
    may ride in the same release: a rollback reverts the lesson's own commit, so it does not need the release to hold
    nothing else. New means not in the release now running. Until 2026-12-22 the count ran from last-known-good,
    which stands still for the 24 hours of a lesson's probation: a second lesson the owner approved in that time was
    merged and then refused here (2026-12-21 11:34 and 13:53), and so was every other release until the probation
    ended. A lesson released during another's probation takes the probation over (supervisor.release_step)."""
    if REPO is None or not target or not target.get("commit"):
        return
    base = (request(root).get("running") or read_lkg(root)).get("commit")
    if not base:
        return
    _, lesson_commits = inspect_commits_since_lkg(REPO, base, target["commit"])
    if len(lesson_commits) > 1:
        keys = [c["lesson_key"] for c in lesson_commits]
        raise RuntimeError(f"Refusing release: more than one lesson change that is not in the running release ({', '.join(keys)}).")
    from tabularium.learning import layers

    for lesson in lesson_commits:
        for changed in lesson["files"]:
            if layers.is_protected_path(changed, repo_root=REPO) or Path(changed).name.lower() in layers.EXCLUDED_FILENAMES:
                raise RuntimeError(f"Refusing release: lesson commit {lesson['lesson_key']} touches PROTECTED file {changed}.")


def certify(root, target, agents):
    """What a release shows before any process is replaced: lesson safety rules hold, the suites pass on its source,
    and each agent answers one real turn on it."""
    _enforce_lesson_release_rules(root, target)
    tested = test_version(root, target)
    prove(root, tested, agents)
    return tested


def _owner_git_identity(repo_dir: Path) -> tuple[str, str]:
    from tabularium.core import roster

    name = roster.owner()
    email_lines = _git_lines(repo_dir, "config", "user.email")
    email = email_lines[0] if email_lines else "owner@example.com"
    return name, email


def find_lesson_commit(repo_dir: Path, lesson_key: str) -> str | None:
    tag_ref = f"harness/{lesson_key}"
    tagged = _git_lines(repo_dir, "rev-list", "-n", "1", tag_ref)
    if tagged:
        return tagged[0]
    matched = _git_lines(repo_dir, "log", "--grep", lesson_key, "-n", "1", "--format=%H")
    return matched[0] if matched else None


def _git_done(repo_dir: Path, *args, timeout=60):
    return subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def commit_as_owner(repo_dir: Path, message: str, *paths) -> None:
    """One commit, the owner its sole author. With `paths`, only those files are committed, whatever else is staged."""
    name, email = _owner_git_identity(repo_dir)
    done = _git_done(repo_dir, "-c", f"user.name={name}", "-c", f"user.email={email}", "commit",
                     f"--author={name} <{email}>", "-m", message, *(("--", *paths) if paths else ()))
    if done.returncode != 0:
        raise RuntimeError(f"git commit failed: {(done.stderr or done.stdout).strip()[:300]}")


def rollback(root, lesson_key: str, *, checkout=None, chat: int | None = None) -> dict:
    """Take a lesson's code change back: revert its commit, the owner as author, and queue an ordinary release of the
    result. The supervisor tests and deploys it like any release; nothing is drained or started from here. Used by
    `tabularium release rollback <key>` and by the watchdog, so there is one rollback.

    Refused, with nothing changed, when another release is in flight, when something is already staged (the revert
    would be committed together with it), or when the revert does not apply cleanly."""
    base_root = Path(root or ROOT).resolve()
    sha, repo_dir = _revert_lesson(base_root, lesson_key, checkout, f"Revert {lesson_key}: rollback harness lesson change")
    queued = queue(base_root, identity(repo_dir), rollback_of=lesson_key)
    _lesson_record(base_root, lesson_key, chat, lambda d: d.update(status="rolled_back", rolled_back_at=time.time()))
    return {"rolled_back": True, "lesson_key": lesson_key, "reverted_commit": sha, "release": queued["target"]}


def _revert_lesson(base_root, lesson_key, checkout, message):
    """Revert a lesson's commit, the owner as author. Refused, with nothing changed, while a release is in flight,
    when something is staged, or when the revert does not apply cleanly. Returns the reverted commit and the checkout."""
    repo_dir = Path(checkout) if checkout else REPO
    if repo_dir is None:
        raise RuntimeError("No Git checkout available for rollback.")
    if in_flight(base_root):
        raise RuntimeError("A release is in flight; roll back once it has ended.")
    sha = find_lesson_commit(repo_dir, lesson_key)
    if not sha:
        raise ValueError(f"No commit found for lesson {lesson_key!r}.")
    if _git_done(repo_dir, "diff", "--cached", "--quiet").returncode != 0:
        raise RuntimeError("Changes are staged in the checkout; commit or unstage them, then roll back.")
    rev = _git_done(repo_dir, "revert", "--no-commit", sha)
    if rev.returncode != 0:
        _git_done(repo_dir, "revert", "--abort", timeout=15)
        raise RuntimeError(f"git revert failed for {lesson_key}: {rev.stderr.strip()[:300]}")
    try:
        commit_as_owner(repo_dir, message)
    except RuntimeError:
        _git_done(repo_dir, "revert", "--abort", timeout=15)
        raise
    return sha, repo_dir


def _lesson_record(base_root, lesson_key, chat, change):
    """Apply `change` to the lesson's record, kept by the coordinator, when it is one that was applied."""
    from tabularium.core import roster

    coordinator = roster.by_role("coordinator")
    if coordinator is None or not (base_root / coordinator.name / "task_state").is_dir():
        return
    from tabularium.learning import learning
    if chat is None:
        from tabularium.channels.owner_telegram import OWNER_CHAT_ID as chat
    if any(key == lesson_key for key, _ in learning._lessons(base_root / coordinator.name, chat, ("applied", "verified"))):
        learning._update(base_root / coordinator.name, chat, lesson_key, change)


def withdraw(root, lesson_key: str, reason: str, *, checkout=None, chat: int | None = None) -> dict:
    """A lesson's change whose release failed is taken back: its commit is reverted and the lesson returns to the
    owner's list as a proposal, saying why. Nothing is released from here: the change never ran. Until 2026-12-22 the
    commit stayed in the checkout and the lesson read 'applied': two lessons the owner had approved on 2026-12-21
    were not running for a day, every later release carried them or was refused with them, and nothing said so."""
    base_root = Path(root or ROOT).resolve()
    sha, _ = _revert_lesson(base_root, lesson_key, checkout, f"Revert {lesson_key}: its release failed")
    said = " ".join(str(reason).split())[:300]

    def back(d):
        d["status"] = "proposed"
        d.pop("applied", None)
        d.setdefault("proposal", {}).update(release_ready=False, build_status="release_failed")
        d["code_build_failed"] = {"reason": said, "at": time.time()}

    _lesson_record(base_root, lesson_key, chat, back)
    return {"withdrawn": True, "lesson_key": lesson_key, "reverted_commit": sha}


def cli_main(home_dir: Path, argv: list[str]) -> str:
    """CLI handler for `tabularium release rollback <lesson-key>`."""
    if len(argv) == 2 and argv[0] == "rollback":
        out = rollback(home_dir, argv[1])
        return (f"Reverted {out['lesson_key']} ({out['reverted_commit'][:12]}); release of {out['release']['commit'][:12]} "
                "queued: the supervisor tests it, then the agents come back on it.")
    return "usage: tabularium release rollback <lesson-key>"


# Capture actual disk identity at first import, never a version claimed by the launcher.
LOADED = identity()
