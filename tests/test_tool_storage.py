"""A saved tool must work after its creating task disappears."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

from agent_harness import make_agent, AGENTS
from tabularium.core.outcome import Failed, Refused
from tabularium.ops import retention
from tabularium.records import verification


class ToolStorage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def agent(self, name='coordinator'):
        folder = self.home / name
        folder.mkdir()
        return make_agent(name, folder, background=True)

    def test_all_roles_refuse_to_publish_scratch_dependencies_before_writing(self):
        for name in AGENTS:
            agent = self.agent(name)
            dest = self.home / name / 'scripts' / 'chart.py'
            dest.parent.mkdir()
            dest.write_text('value = 42')
            code = "value = open(r'D:\\home\\role\\scratch\\sample.json').read()"
            for result in [agent.tool_write_file(str(dest), code),
                           agent.tool_edit_file(str(dest), 'value = 42', code)]:
                self.assertIsInstance(result, (Failed, Refused))
                self.assertIn('scratch', str(result))
            self.assertEqual(dest.read_text(), 'value = 42')
            self.assertNotIsInstance(agent.tool_write_file(str(dest), '# from scratch\nvalue = 12'), (Failed, Refused))

    def verify(self, body, expr):
        agent = self.agent()
        dest = self.home / 'coordinator/scripts/chart.py'
        dest.parent.mkdir()
        dest.write_text(body)
        exe = str(Path(sys.executable).with_name('python.exe')) if sys.platform == 'win32' else sys.executable
        spec = dict(kind='command', paths=[str(dest)], argv=[exe, '-c', expr, '{artifact}'])
        agent._background.checkpoint(1, 1, 'Check', 'Run', [], guesses=[], completion_items=[
            dict(item='Chart', check='Compute value', critical=True, verification=spec)])
        result = verification.execute(agent, 1, 1, 1)
        return verification.status(agent._background, 1, '', 1), str(result)

    def test_real_check_cannot_read_hidden_input_even_if_present(self):
        folder = self.home / 'coordinator' / 'scratch'
        # Construct the path at runtime. A source-string check alone would miss it.
        body = ("from pathlib import Path\np = Path(__file__).parents[1] / ('scra' + 'tch') / 'key'\n"
                "value = int(p.read_text())")
        old = self.agent
        def prepare():
            agent = old()
            folder.mkdir(exist_ok=True)
            (folder / 'key').write_text('42')
            return agent
        self.agent = prepare
        status, detail = self.verify(body, "import runpy,sys; assert runpy.run_path(sys.argv[1])['value']==42")
        self.assertEqual(status, 'failed', detail)

    def test_real_check_runs_in_clean_directory(self):
        status, detail = self.verify("import os\nvalue = 42 if not os.listdir('.') else 0",
                                     "import runpy,sys; assert runpy.run_path(sys.argv[1])['value']==42")
        self.assertEqual(status, 'passed', detail)

    def test_reading_source_is_not_a_runtime_check(self):
        status, detail = self.verify('value = 42', "import sys; assert '42' in open(sys.argv[1]).read()")
        self.assertNotEqual(status, 'passed', detail)

    @unittest.skipUnless(sys.platform == 'win32', 'PowerShell command paths')
    def test_only_task_owner_can_mass_delete_its_temporary_files(self):
        agent = self.agent()
        # Use a normal Windows command path, independent of the test runner's Temp directory.
        agent.RUNTIME_DIR = Path('D:/home/role/task_state/background/1')
        mine = agent.RUNTIME_DIR / 'scratch'
        self.assertTrue(agent._is_dangerous(f'Remove-Item -Recurse {mine.parent.parent / "2/scratch/data"}'))
        self.assertTrue(agent._is_dangerous(f'Remove-Item -Recurse {agent.AGENT_DIR / "scratch"}'))
        self.assertFalse(agent._is_dangerous(f'Remove-Item -Recurse {mine / "data"}'))

    def test_retention_keeps_unfinished_and_git_managed_work(self):
        folder = self.home / 'coordinator'
        base = folder / 'task_state/background'
        base.mkdir(parents=True)
        conn = sqlite3.connect(base / 'jobs.sqlite3')
        conn.execute('CREATE TABLE tasks(id INTEGER PRIMARY KEY,status TEXT)')
        for i, state in enumerate(['needs_attention', 'interrupted', 'capped', 'running',
                                   'needs_answer', 'finished', 'finished'], 1):
            conn.execute('INSERT INTO tasks VALUES (?,?)', (i, state))
            work = base / str(i) / 'scratch'
            work.mkdir(parents=True)
            (work / 'data').write_text('keep')
            if i == 6:
                (work / '.git').write_text('gitdir: elsewhere')
        conn.commit()
        conn.close()
        trial = folder / 'scratch/old_venv'
        trial.mkdir(parents=True)
        (trial / '.git').write_text('gitdir: elsewhere')
        later = time.time() + 40 * 86400
        retention.sweep_trials(self.home, later)
        retention.sweep_tasks(self.home, later)
        self.assertTrue(trial.is_dir())
        self.assertTrue(all((base / str(i) / 'scratch/data').exists() for i in range(1, 7)))
        self.assertFalse((base / '7').exists())

    def test_program_gets_task_directory_without_leaking_to_other_processes(self):
        import os
        from unittest.mock import patch
        agent = self.agent()
        old = os.environ.get('TABULARIUM_SCRATCH')
        shell = patch('tabularium.core.execution_host.run_shell', return_value=(b'', b'', 0, False))
        run = shell.start()
        try:
            agent.tool_execute_command('Write-Output 42', 1)
            folder = Path(run.call_args.kwargs['env']['TABULARIUM_SCRATCH'])
            self.assertEqual(folder, agent.RUNTIME_DIR / 'scratch')
            self.assertTrue(folder.is_dir())
            self.assertEqual(os.environ.get('TABULARIUM_SCRATCH'), old)
        finally:
            shell.stop()

    def test_data_only_check_for_program_is_not_enough(self):
        agent = self.agent()
        dest = agent.AGENT_DIR / 'scripts/chart.py'
        dest.parent.mkdir(exist_ok=True)
        dest.write_text('value = 42')
        spec = dict(kind='contains', paths=[str(dest)], text='42')
        agent._background.checkpoint(1, 1, 'Check', 'Run', [], guesses=[], completion_items=[
            dict(item='Chart', check='Compute value', critical=True, verification=spec)])
        verification.execute(agent, 1, 1, 1)
        self.assertEqual(verification.status(agent._background, 1, '', 1), 'failed')

    def test_legacy_trial_within_worktree_is_left_alone(self):
        work = self.home / 'coordinator/scratch/branch'
        trial = work / 'smoke_red'
        trial.mkdir(parents=True)
        (work / '.git').write_text('gitdir: elsewhere')
        retention.sweep_trials(self.home, time.time() + 40 * 86400)
        self.assertTrue(trial.is_dir())
