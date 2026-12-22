"""Release safety at the real supervisor, source and process boundaries."""
import os, sys, tempfile, unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch
from tabularium.ops import agent_control
from tabularium.ops import supervisor
from tabularium.ops import release
from tabularium.core import roster
from tabularium.records.worker_lease import WorkerLease
from tabularium.core.agent_runtime import atomic_json

class ReleaseFlow(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.target={'commit':'tested','digest':'abc'}
        self.children=[supervisor.Child(n) for n in roster.agents()+('dashboard',)]
        for name,value in [('ROOT',self.root),('STATE',self.root/'logs/supervisor_state.json')]:
            p=patch.object(supervisor,name,value);p.start();self.addCleanup(p.stop)
        self.real_identity=release.identity
        p=patch.object(release,'identity',return_value=self.target,create=True);p.start();self.addCleanup(p.stop)
        p=patch.object(release,'uncommitted',return_value=[]);p.start();self.addCleanup(p.stop)
        p=patch.object(release,'LOADED',self.target,create=True);p.start();self.addCleanup(p.stop)
        self.snapshot=self.root/'.release/tested/src'
        p=patch.object(release,'snapshot',side_effect=lambda target,root=None: self.snapshot if target==self.target else None);p.start();self.addCleanup(p.stop)
    def request(self):
        return agent_control.request_restart(root=self.root)
    def record(self):
        return supervisor.read_json(self.root/'dashboard/restart_status.json')
    def test_request_includes_dashboard_and_writes_no_direct_drains(self):
        p=patch('subprocess.run',return_value=type('Result',(),{'returncode':0,'stdout':'','stderr':''})());p.start()
        try:self.request()
        finally:p.stop()
        r=self.record()
        self.assertIn('dashboard',r.get('components',[]))
        self.assertEqual(r['target'],self.target)
        self.assertEqual(r['status'],'queued')
        self.assertFalse(any(self.root.glob('*/task_state/drain')))
        self.request();self.assertEqual(self.record()['id'],r['id'])
    def test_failed_suite_never_drains_and_never_runs_the_failed_source(self):
        self.request()
        future=Future();future.set_exception(RuntimeError('suite failed'))
        job=supervisor.release_step(self.children,None,lambda *a:future)
        supervisor.release_step(self.children,job,lambda *a:future)
        self.assertEqual(self.record()['status'],'failed')
        self.assertFalse(any(self.root.glob('*/task_state/drain')))
        self.assertNotIn('tested',self.record())
    def test_a_release_that_fails_or_is_still_testing_leaves_the_last_completed_one_starting(self):
        # 2026-12-21 13:53 a release was refused; the machine restarted on 2026-12-22 15:42 and the supervisor started
        # nothing for six hours: a failed record named no release to run, so no start was allowed.
        old={'commit':'older','digest':'older'}
        atomic_json(self.root/'dashboard/restart_status.json',
                    {'id':'r0','status':'complete','target':old,'tested':old,'components':[c.name for c in self.children]})
        self.request()
        self.assertEqual(self.record()['running'],old)
        for stage in ('queued','testing','failed'):
            r=dict(self.record(),status=stage);atomic_json(self.root/'dashboard/restart_status.json',r)
            self.assertTrue(supervisor.release_allows_start('coordinator',r,self.root),stage)       # old rule: no start
            self.assertEqual(release.current(self.root),old,stage)                            # never the untested target
        self.request()                                                # the next request still knows what is running
        self.assertEqual((self.record()['status'],self.record()['running']),('queued',old))
        r=dict(self.record(),status='complete',tested=self.target);atomic_json(self.root/'dashboard/restart_status.json',r)
        self.assertEqual(release.current(self.root),self.target)
    def test_the_supervisor_runs_the_running_release_not_the_checkout(self):
        # 2026-12-22 15:44: after the machine restarted the supervisor ran the checkout as it stood, a commit whose
        # release had been refused the day before. Agents and workers already ran the released snapshot.
        import json
        from tabularium import cli
        checkout=self.root/'checkout';(checkout/'.git').mkdir(parents=True)
        seen={}
        def call(argv,**kw):
            seen.update(argv=argv,env=kw['env']);return 75
        package=self.root/'.release/tested/src/tabularium';(package/'ops').mkdir(parents=True)
        with patch.object(release,'REPO',checkout), patch.object(release,'current',return_value=self.target), patch('subprocess.call',side_effect=call):
            (package/'ops/release.py').write_text('# a release from before the supervisor ran a snapshot\n',encoding='utf-8')
            self.assertIsNone(cli.supervisor_on_the_release(self.root))        # it would not know its checkout
            (package/'ops/release.py').write_text(f'CHECKOUT = "{release.CHECKOUT}"\n',encoding='utf-8')
            self.assertEqual(cli.supervisor_on_the_release(self.root),75)
        self.assertEqual(seen['argv'][-1],'supervisor')
        path=seen['env']['PYTHONPATH'].split(os.pathsep)
        self.assertEqual(path[0],str(self.snapshot))
        self.assertNotIn(str(release.PACKAGE.parent),path)
        self.assertEqual(seen['env'][release.CHECKOUT],str(checkout))
        # The process that then runs is that snapshot: it starts the supervisor itself, knows what it loaded, and
        # still has the checkout it tests and exports releases from. Nothing it starts is told of a checkout.
        (package/release.MARKER).write_text(json.dumps(self.target),encoding='utf-8')
        with patch.object(release,'PACKAGE',package), patch.object(release,'REPO',checkout), patch('subprocess.call',side_effect=AssertionError('started again')):
            self.assertIsNone(cli.supervisor_on_the_release(self.root))
            with patch.object(release,'identity',self.real_identity):
                self.assertEqual(release.identity(),self.target)
        with patch.dict(os.environ,{release.CHECKOUT:str(checkout)}):
            self.assertEqual(release.repo(package),checkout)
        self.assertIsNone(release.repo(package))
        self.assertNotIn(release.CHECKOUT,os.environ)
    def stage_tested(self):
        self.request();r=self.record();r['status']='draining';r['tested']=self.target
        r['previous']={n:'old-'+n for n in r['components']}
        atomic_json(self.root/'dashboard/restart_status.json',r)
        return r
    def test_busy_worker_lease_prevents_replacement_even_after_parent_exits(self):
        r=self.stage_tested();lock=WorkerLease(self.root/'coordinator/task_state/background/1/worker.lock')
        self.assertTrue(lock.acquire())
        try:
            self.assertFalse(supervisor.release_allows_start('coordinator',r,self.root))
        finally:lock.close()
        self.assertTrue(supervisor.release_allows_start('coordinator',r,self.root))
    def test_a_completed_release_on_an_older_commit_never_blocks_a_cold_start(self):
        # 2026-10-29 14:36: the supervisor came back on df40fc0 with the last release complete on 64c3f7d and started nothing.
        r=self.stage_tested();r['status']='complete';r['tested']={'commit':'older','digest':'older'}
        self.assertTrue(supervisor.release_allows_start('coordinator',r,self.root))
    def test_a_start_runs_the_tested_snapshot_whatever_the_working_tree_says(self):
        # 2026-11-12: the working tree is where code is edited; a fresh process runs the export of the tested commit.
        r=self.stage_tested()
        with patch.object(release,'identity',return_value={'commit':'edited','digest':'edited'}):
            self.assertTrue(supervisor.release_allows_start('coordinator',r,self.root))
        r['tested']={'commit':'unknown','digest':'none'}
        self.assertFalse(supervisor.release_allows_start('coordinator',r,self.root))        # nothing to export: no start
        seen={}
        class Proc:
            pid=4242
        with patch.object(release,'current',return_value=self.target), patch.object(supervisor,'process_created',return_value=0), \
             patch('subprocess.Popen',side_effect=lambda argv,**kw: seen.update(argv=argv,env=kw['env']) or Proc()):
            supervisor.start(self.children[0])
        path=seen['env']['PYTHONPATH'].split(os.pathsep)
        self.assertEqual(path[0],str(self.snapshot))
        self.assertNotIn(str(release.PACKAGE.parent),path)
    def test_source_change_after_testing_blocks_every_start(self):
        r=self.stage_tested();self.target['digest']='changed'
        # The persisted tested identity remains abc.
        r=self.record()
        self.assertFalse(supervisor.release_allows_start('dashboard',r,self.root))
        supervisor.release_step(self.children,None,lambda *a:None)
        self.assertEqual(self.record()['status'],'failed')
    def test_partial_release_wrong_version_or_stale_health_never_completes(self):
        r=self.stage_tested()
        view={n:dict(running=True,health_fresh=True,polling_fresh=True,release=self.target,instance='new-'+n) for n in r['components']}
        for field,value in [('release',{}),('health_fresh',False),('running',False),('instance','old-dashboard')]:
            bad={n:dict(v) for n,v in view.items()};bad['dashboard'][field]=value
            self.assertFalse(supervisor.release_complete(r,bad,self.target))
        self.assertTrue(supervisor.release_complete(r,view,self.target))
    def test_old_crash_is_not_a_current_release_failure_after_replacement(self):
        self.stage_tested()
        child=self.children[-1];child.instance='new-dashboard';child.started=200
        child.last_exit={'time':100,'code':1,'planned':False}
        p=patch.object(child,'running',return_value=True);p.start()
        try:supervisor.release_step(self.children,None,lambda *a:None)
        finally:p.stop()
        self.assertNotIn('dashboard: start/crash failure',self.record()['message'])

    def test_failed_start_is_reported_without_crashing_supervisor(self):
        child=self.children[0]
        p=patch.object(supervisor,'start',side_effect=OSError('synthetic start failure'));p.start()
        try:supervisor.start_checked(child)
        finally:p.stop()
        self.assertIsNotNone(child.last_exit)
        self.assertFalse(child.running())
        self.assertEqual(len(child.exits),1)

class TestedSource(unittest.TestCase):
    def test_edit_during_tests_invalidates_test_receipt(self):
        target={'commit':'one','digest':'one'}
        p=patch.object(release,'identity',side_effect=[target,dict(target,digest='two')]);p.start()
        q=patch.object(release,'uncommitted',return_value=[]);q.start()
        cmd=patch('subprocess.run',return_value=type('Result',(),{'returncode':0,'stdout':'','stderr':''})());cmd.start()
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        try:self.assertRaises(RuntimeError,release.test_version,Path(temp.name),target)
        finally:cmd.stop();q.stop();p.stop()


    def test_windowless_supervisor_uses_console_python_for_suites(self):
        target={'commit':'one','digest':'one'}
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        calls=[]
        def run(argv,**kwargs):
            calls.append(argv)
            return type('Result',(),{'returncode':0,'stdout':'','stderr':''})()
        patches=[patch.object(release,'identity',return_value=target),
                 patch.object(release,'uncommitted',return_value=[]),
                 patch.object(sys,'executable',str(Path(sys.executable).with_name('pythonw.exe'))),
                 patch('subprocess.run',side_effect=run)]
        for p in patches:p.start()
        try:
            release.test_version(Path(temp.name),target)
            self.assertEqual([Path(c[0]).name for c in calls],['python.exe']*len(release.suites(release.REPO)))   # one run per suite of the checkouttests
        finally:
            for p in reversed(patches):p.stop()

    def test_failed_supervisor_handoff_keeps_the_ownership_socket(self):
        import socket
        lock=socket.socket();lock.bind(('127.0.0.1',0));address=lock.getsockname()
        p=patch('subprocess.Popen',side_effect=OSError('cannot launch replacement'));p.start()
        try:
            self.assertFalse(supervisor.handoff_supervisor(lock))
            self.assertEqual(lock.getsockname(),address)
        finally:p.stop();lock.close()

    def test_handoff_returns_the_fleet_to_task_scheduler_and_exits_non_zero(self):
        # 2026-10-29 13:38: the replacement used to be the old supervisor's own child, so every release inherited the
        # shell that started the first one; the Codex app's update killed the whole fleet while the task sat Ready.
        import socket
        lock=socket.socket();lock.bind(('127.0.0.1',0));launched=[];exits=[]
        patches=[patch('subprocess.Popen',side_effect=lambda argv,**k:launched.append(argv)),
                 patch('os._exit',side_effect=lambda code:exits.append(code))]
        for p in patches:p.start()
        try:
            supervisor.handoff_supervisor(lock)
            self.assertEqual(exits,[supervisor.RESTART_EXIT])
            self.assertEqual(Path(launched[0][0]).name,'python.exe')
            self.assertIn("'schtasks', '/Run', '/TN', 'AgentsSupervisor'",launched[0][2])
            self.assertNotIn('supervisor.py',' '.join(launched[0]))
        finally:
            for p in reversed(patches):p.stop()
            lock.close()

    def test_a_supervisor_started_by_hand_defers_to_the_scheduled_task(self):
        def run(argv,**kwargs):
            calls.append(argv)
            return type('R',(),{'returncode':rc,'stdout':status})()
        for rc,status,expect in [(0,'Status: Ready\n',True),(0,'Status: Running\n',False),(1,'',False)]:
            calls=[]
            with patch('subprocess.run',side_effect=run):
                self.assertEqual(supervisor.scheduler_owns_start(),expect,(rc,status))
            self.assertEqual([c[1] for c in calls],['/Query','/Run'] if expect else ['/Query'])


class BusyBoundaries(unittest.TestCase):
    def test_foreground_drain_waits_for_background_ownership(self):
        from tabularium.core.engine import AgentRuntime
        from tabularium.core.agent_runtime import DurableInbox
        from types import SimpleNamespace
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);root=Path(temp.name)
        agent=AgentRuntime();agent._background=SimpleNamespace(processes={},agent_dir=root)
        inbox=DurableInbox(root,lambda *a:None)
        lock=WorkerLease(root/'task_state/background/1/worker.lock');self.assertTrue(lock.acquire())
        try:self.assertFalse(agent.wait_for_quiet(inbox,timeout=0.05,poll=0.01))
        finally:lock.close()
        self.assertTrue(agent.wait_for_quiet(inbox,timeout=0.05,poll=0.01))

    def test_dashboard_finishes_inflight_request_before_acknowledging(self):
        import threading, urllib.request
        from http.server import BaseHTTPRequestHandler
        from tabularium.dashboard import server as dashboard
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);root=Path(temp.name)
        entered=threading.Event();finish=threading.Event();closing=threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                entered.set();finish.wait(10)
                self.send_response(200);self.end_headers();self.wfile.write(b'finished')
            def log_message(self,*a):pass
        class Server(dashboard._ExclusiveServer):
            def server_close(self):
                closing.set();super().server_close()
        server=Server(('127.0.0.1',0),Handler);result=[];response=[]
        env=patch.dict(os.environ,AGENT_LAUNCH_ID='dashboard-test');env.start()
        thread=threading.Thread(target=lambda:result.append(dashboard.serve(server,root)))
        def fetch():
            connection=urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}',timeout=10)
            try:response.append(connection.read())
            finally:connection.close()
        client=threading.Thread(target=fetch)
        thread.start();client.start()
        try:
            self.assertTrue(entered.wait(5))
            atomic_json(root/'dashboard/task_state/drain',{'id':'r','instance':'dashboard-test'})
            self.assertTrue(closing.wait(5))
            self.assertTrue(thread.is_alive())
            self.assertNotIn('restart',supervisor.read_json(root/'dashboard/task_state/health.json'))
            finish.set();client.join(5);thread.join(5)
            self.assertEqual(result,[75]);self.assertEqual(response,[b'finished'])
            self.assertEqual(supervisor.read_json(root/'dashboard/task_state/health.json')['restart']['id'],'r')
        finally:
            finish.set();client.join(10);thread.join(10);env.stop()

if __name__=='__main__':unittest.main()


class SnapshotPruning(unittest.TestCase):
    def test_a_snapshot_a_live_process_runs_from_is_never_pruned(self):
        # 2026-11-14: task 843's worker ran from the snapshot of 8be9d03; two releases later it was pruned under the
        # worker and its next import failed. A snapshot with a live pid in it stays; dead pids are forgotten.
        import io, json, tarfile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); base=root/release.SNAPSHOTS
            def make(name,mtime,pid=None):
                d=base/name; (d/'src/tabularium').mkdir(parents=True)
                (d/'src/tabularium'/release.MARKER).write_text(json.dumps({'commit':name,'digest':name}),encoding='utf-8')
                if pid is not None:
                    (d/release.PIDS).mkdir(); (d/release.PIDS/str(pid)).write_text('',encoding='utf-8')
                os.utime(d,(mtime,mtime))
            make('old-live',1,os.getpid()); make('old-dead',2,999999999); make('kept',3)
            buf=io.BytesIO()
            with tarfile.open(fileobj=buf,mode='w') as tar:
                info=tarfile.TarInfo('src/tabularium/__init__.py'); tar.addfile(info,io.BytesIO(b''))
            with patch.object(release,'archive',return_value=buf.getvalue()), patch.object(release,'REPO',root):
                release.snapshot({'commit':'new','digest':'new'},root)
            self.assertEqual(sorted(p.name for p in base.iterdir()),['kept','new','old-live'])
