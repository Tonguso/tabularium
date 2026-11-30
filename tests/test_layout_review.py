"""The code/home boundary, after the 2026-11-09 review: release identity belongs to the checkout that holds the
package (an installed package without one fingerprints its own files); the gate's test processes carry neither this
home's settings nor its path; a child can be bound to another home; agent.toml values are validated, not coerced;
the launch command names its home and adoption matches on it; the browser profile lives in the agent folder."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class ReleaseIdentity(unittest.TestCase):
    def test_identity_is_the_checkouts_not_the_homes(self):
        from tabularium.ops import release
        self.assertEqual(release.identity(), release.identity(release.REPO), "the default is the checkout that holds the package")
        self.assertTrue(release.identity()['digest'])
        with tempfile.TemporaryDirectory() as home:                   # a home that is not a checkout has no identity of its own
            with self.assertRaises(RuntimeError):
                release.identity(Path(home))

    def test_installed_package_without_a_checkout_still_has_a_digest(self):
        from tabularium.ops import release
        with patch.object(release, 'REPO', None):
            first, second = release.identity(), release.identity()
            self.assertEqual(release.uncommitted(), [])
            self.assertEqual(release.commit(), '')
        self.assertTrue(first['digest'])
        self.assertEqual(first, second)
        self.assertEqual(first['commit'], '')
        self.assertTrue(release.same_source(first, second), "startup compares two of these and must agree")

    def test_gate_runs_without_this_homes_settings_and_with_the_checkout_as_home(self):
        from tabularium.ops import release
        calls = []

        def run(argv, **kwargs):
            calls.append(kwargs)
            return type('Result', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
        target = release.identity()
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / '.env').write_text('TELEGRAM_BOT_TOKEN=1:secret\nSOME_KEY=value\n', encoding='utf-8')
            with patch.object(release, 'uncommitted', return_value=[]), patch.object(release, 'identity', return_value=target), \
                    patch('subprocess.run', side_effect=run), \
                    patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '1:secret', 'SOME_KEY': 'value', 'UNRELATED': 'kept'}):
                release.test_version(Path(home), target)
        self.assertTrue(calls)
        env = calls[0]['env']
        self.assertNotIn('TELEGRAM_BOT_TOKEN', env)
        self.assertNotIn('SOME_KEY', env)
        self.assertEqual(env['UNRELATED'], 'kept')
        self.assertEqual(Path(env['TABULARIUM_HOME']), release.REPO)
        self.assertEqual(Path(calls[0]['cwd']), release.REPO)


class Settings(unittest.TestCase):
    def test_settings_keys_names_without_values(self):
        from tabularium import config
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / 'config.bat').write_text('@echo off\nrem settings\nset A_KEY=one\nset "B_KEY=two"\n', encoding='utf-8')
            self.assertEqual(config.settings_keys(home), {'A_KEY', 'B_KEY'})
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('A_KEY', None)
                os.environ.pop('B_KEY', None)
                found = config.load_env(home)
                self.assertEqual(found, {'A_KEY': 'one', 'B_KEY': 'two'})
                self.assertEqual(os.environ['B_KEY'], 'two')
                os.environ.pop('A_KEY'); os.environ.pop('B_KEY')


class ChildEnvironment(unittest.TestCase):
    def test_child_can_be_bound_to_another_home(self):
        from tabularium import paths
        with tempfile.TemporaryDirectory() as other:
            env = paths.child_env(other, PYTHONIOENCODING='utf-8')
            self.assertEqual(Path(env['TABULARIUM_HOME']), Path(other).resolve())
            self.assertEqual(env['PYTHONIOENCODING'], 'utf-8')
        self.assertEqual(Path(paths.child_env()['TABULARIUM_HOME']), paths.home())
        self.assertIn(str(paths.PACKAGE.parent), paths.child_env()['PYTHONPATH'].split(os.pathsep)[0])


class AgentToml(unittest.TestCase):
    def setUp(self):
        from tabularium.agents import configure, coordinator
        self.configure, self.default = configure, coordinator.CONFIG

    def test_a_string_is_not_a_list(self):
        with self.assertRaises(ValueError):
            self.configure(self.default, {'window': 'bad'})
        with self.assertRaises(ValueError):
            self.configure(self.default, {'tools_remove': 'send_email'})

    def test_a_bool_is_not_an_int_and_ports_have_a_range(self):
        with self.assertRaises(ValueError):
            self.configure(self.default, {'instance_port': True})
        with self.assertRaises(ValueError):
            self.configure(self.default, {'instance_port': 70000})
        self.assertEqual(self.configure(self.default, {'instance_port': 8300}).instance_port, 8300)

    def test_well_formed_values_apply(self):
        cfg = self.configure(self.default, {'tools_remove': ['send_email'], 'window': list(self.default.window)})
        self.assertIn('send_email', cfg.tools_remove)
        self.assertEqual(cfg.window, self.default.window)


class Launch(unittest.TestCase):
    def test_launch_command_names_the_home_and_adoption_matches_on_it(self):
        from tabularium.ops import supervisor
        argv = supervisor.command('coordinator')
        self.assertEqual(argv[1:4], ['-m', 'tabularium', '--home'])
        self.assertEqual(Path(argv[4]), supervisor.ROOT)
        self.assertEqual(argv[5:], ['run', 'coordinator'])
        self.assertEqual(supervisor.command('dashboard')[5:], ['dashboard'])
        src = (ROOT / 'src' / 'tabularium' / 'ops' / 'supervisor.py').read_text(encoding='utf-8')
        self.assertNotIn("'D:\\\\\\\\Agents'", src, "no fixed installation path in the adoption query")
        self.assertIn('str(ROOT).replace', src)

    def test_browser_profile_follows_the_agent_folder(self):
        src = (ROOT / 'src' / 'tabularium' / 'core' / 'agent_app.py').read_text(encoding='utf-8')
        self.assertNotIn('D:\\agents', src)
        self.assertIn('self.AGENT_DIR / "browser_profile"', src)

    def test_base_import_does_not_need_pywin32(self):
        import importlib
        import tabularium.models.openai_chatgpt as module
        with patch.dict(sys.modules, {'win32crypt': None}):
            reloaded = importlib.reload(module)
            self.assertIsNone(reloaded.win32crypt)
            with self.assertRaises(RuntimeError):
                reloaded._dpapi()
        importlib.reload(module)

    def test_dashboard_shows_the_rosters_agents_and_no_other(self):
        """Until 2026-11-30 the dashboard drew a card for each of four agents named in the package, and the ones a
        home had not made read "not set up". An agent is on the board because the home's roster lists it; one whose
        folder is not written yet says how to write it."""
        import importlib
        from unittest.mock import Mock
        from tabularium import cli
        from tabularium.core import roster
        dashboard = importlib.import_module('tabularium.dashboard.server')
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            written = cli.init(home, ['coordinator', '--key', 'portia', '--name', 'Portia', '--title', 'Chief of staff', '--owner', 'Sam'])
            self.assertIn(str(home / 'roster.json'), written)
            env = {k: v for k, v in os.environ.items() if k != 'TABULARIUM_ROSTER'}
            with patch.dict(os.environ, dict(env, TABULARIUM_HOME=str(home)), clear=True), \
                 patch.object(dashboard, 'ROOT', home), patch.object(dashboard, 'TASKS', Mock()), patch.object(dashboard, 'TASK_STORES', {}):
                state = dashboard.state()
                self.assertEqual(list(state['agents']), ['portia'])
                self.assertNotIn('setup', state['agents']['portia'])
                self.assertEqual(state['roster']['owner'], 'Sam')
                self.assertEqual([(a['key'], a['role'], a['display_name'], a['title'], a['avatar_url']) for a in state['roster']['agents']],
                                 [('portia', 'coordinator', 'Portia', 'Chief of staff', '/assets/avatar/portia')])
                picture, kind = dashboard.avatar('portia')
                self.assertEqual(kind, 'image/svg+xml')
                self.assertIn(b'>P</text>', picture)                     # no picture named: its initial, drawn
                # in the roster, its folder not written: the card says how, with the same next step init prints
                roster.add(home, {'key': 'vera', 'role': 'engineer', 'display_name': 'Vera', 'short_name': 'Vera', 'title': 'Engineer', 'avatar': ''})
                agents = dashboard.state()['agents']
                self.assertEqual(list(agents), ['portia', 'vera'])
                self.assertEqual((agents['vera']['status'], agents['vera']['errors']), ('not set up', []))
                self.assertEqual(agents['vera']['setup']['command'], f'tabularium --home {home} init engineer --key vera')
                self.assertTrue(cli.init(home, ['engineer', '--key', 'vera']).endswith(agents['vera']['setup']['next']))
                self.assertNotIn('setup', dashboard.state()['agents']['vera'])

    def test_init_adds_one_agent_and_never_a_second_in_its_role(self):
        from tabularium import cli
        from tabularium.core import roster
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            self.assertIn('--owner', cli.init(home, ['coordinator']))            # nobody to ask, no name for the owner: nothing written
            self.assertFalse((home / 'roster.json').exists() or (home / 'coordinator').exists())
            self.assertTrue(cli.init(home, ['butler']).startswith('usage:'))
            asked = []
            answers = iter(['Portia', '', 'Chief of staff', 'Sam'])
            cli.init(home, ['coordinator'], lambda question: asked.append(question) or next(answers))
            cast = roster.load(home / 'roster.json')
            agent = cast.role('coordinator')                                     # the key is the role's word unless one is given
            self.assertEqual((cast.owner, agent.display, agent.short, agent.title), ('Sam', 'Portia', 'Portia', 'Chief of staff'))
            self.assertEqual(len(asked), 4)
            self.assertTrue((home / 'coordinator' / 'SKILL.md').exists())
            self.assertIn("## Sam's Affairs", (home / 'coordinator' / 'memory.md').read_text(encoding='utf-8'))   # the heading the runtime looks for
            self.assertIn('already has a coordinator', cli.init(home, ['coordinator', '--key', 'second']))
            self.assertIn('Nothing to write', cli.init(home, ['coordinator']))   # again: the same agent, nothing renamed
            self.assertEqual(roster.load(home / 'roster.json').keys(), ('coordinator',))

    def test_an_agent_made_by_init_starts_with_one_model_key_or_none(self):
        """The Quickstart on a clean install (2026-11-27): init wrote no style core, which every agent reads at start,
        and the agent stopped without an Anthropic key though the README asks for one key of either provider and the
        first route is a subscription. Which routes can answer is the routing's question, asked on every turn."""
        import os
        from tabularium import cli
        from tabularium.agents import build
        slot = 'portia'
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            cli.init(home, ['coordinator', '--key', slot, '--name', 'Portia', '--owner', 'Sam'])
            env = {k: v for k, v in os.environ.items() if not k.endswith('_API_KEY') and k != 'TABULARIUM_ROSTER'}
            env.update({'OPENAI_API_KEY': 'test', 'TELEGRAM_BOT_TOKEN': '1:a', 'OWNER_TELEGRAM_USER_ID': '1',
                        'TABULARIUM_HOME': str(home), f'{slot.upper()}_BACKGROUND_TASK': '1'})
            (home / slot / 'task_state' / 'background' / '1').mkdir(parents=True)
            with patch.dict(os.environ, env, clear=True):
                agent = build(home / slot, slot)
            self.assertEqual(agent.ANTHROPIC_API_KEY, '')
            self.assertIn('Everyday communication core', agent.SYSTEM_PROMPT)
            self.assertEqual((agent.config.name, agent.config.display, agent.config.role.entry), ('portia', 'Portia', 'coordinator'))


if __name__ == '__main__':
    unittest.main()
