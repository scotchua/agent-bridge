import tempfile
import unittest
from pathlib import Path
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.lifecycle import Lifecycle
from agent_bridge.session_messaging.switches import Switches
from agent_bridge.session_messaging.tracker import MarkerUnavailable
from agent_bridge.session_messaging.usage import UsageLedger


class Processes:
    def __init__(self, log): self.log, self.survives = log, False
    def find(self, wake): self.log.append('find'); return ['child']
    def terminate(self, wake, found): self.log.append('terminate')
    def confirm_none_survive(self, wake): self.log.append('confirm'); return not self.survives

class Branches:
    def __init__(self, log): self.log, self.fails = log, False
    def create(self, wake): self.log.append('create')
    def delete(self, wake): self.log.append('delete')
    def verify_gone(self, wake): self.log.append('verify'); return not self.fails

class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name); self.log = []
        self.audit = Audit(self.path/'audit'); self.p = Processes(self.log); self.b = Branches(self.log)
        self.l = Lifecycle(self.path/'db', self.audit, self.p, self.b, approval_verifier=lambda wake, x: x == 'valid')
        self.addCleanup(self.l.close)

    def test_second_instance_refused(self):
        with self.assertRaises(RuntimeError):
            Lifecycle(self.path/'db', self.audit, self.p, self.b)

    def test_outcomes_and_exclusive(self):
        for i, outcome in enumerate(('reply_posted', 'reply_failed', 'cancelled', 'timed_out')):
            self.assertTrue(self.l.acquire('s', str(i)))
            self.assertFalse(self.l.acquire('s', 'other'))
            self.l.running(str(i)); self.assertTrue(self.l.finish(str(i), outcome))

    def test_failure_and_approval(self):
        self.l.acquire('s', 'w'); self.p.survives = True
        self.assertFalse(self.l.finish('w'))
        self.assertFalse(self.l.acquire('s', 'other'))
        with self.assertRaises(ValueError): self.l.release_disabled('s', 'invalid')
        with self.assertRaises(ValueError): self.l.release_disabled('s', 'valid')
        self.p.survives = False; self.assertTrue(self.l.finish('w'))
        self.l.release_disabled('s', 'valid'); self.assertTrue(self.l.acquire('s', 'other'))

    def test_delete_failure(self):
        self.l.acquire('s', 'w'); self.b.fails = True
        self.assertFalse(self.l.finish('w')); self.assertFalse(self.l.acquire('s', 'other'))

    def test_recovery(self):
        # S1R-32: only a wake that reached launching has accounting pending.
        self.l.acquire('s', 'w'); self.l.running('w'); self.assertTrue(self.l.launching('w', 'codex'))
        self.l.handing_over('w'); self.log.clear()
        self.l.close()
        replacement = Lifecycle(self.path/'db', self.audit, self.p, self.b)
        self.addCleanup(replacement.close)
        switches = Switches(self.path/'switches', self.audit, approval_verifier=lambda ref: True)
        switches.set_global(True, 'valid'); switches.set_session('s', True, 'valid')
        ledger = UsageLedger(self.path/'usage', switches=switches, audit=self.audit)
        def recover_accounting(wake, session, provider):
            ledger.record_call(wake, provider, None)
            ledger.finish_wake(wake, session)
            self.assertEqual(ledger.shutoff_reason(session), 'usage_missing')
            self.assertFalse(switches.is_enabled(session))
        replacement.accounting_recover = recover_accounting
        replacement.recover()
        self.assertEqual(self.log, ['find', 'terminate', 'confirm', 'find', 'terminate', 'confirm', 'delete', 'verify'])

    def test_stop_terminates_even_if_accounting_fails(self):
        self.assertTrue(self.l.acquire('s', 'w'))
        self.l.running('w')
        self.assertTrue(self.l.launching('w', 'codex'))
        def fail(*args):
            raise RuntimeError('ledger unavailable')
        self.l.accounting_recover = fail
        self.log.clear()
        self.assertFalse(self.l.finish('w', 'cancelled'))
        self.assertIn('terminate', self.log)
        self.assertNotIn('delete', self.log)
        self.assertEqual(self.l.active_wakes('s'), ['w'])

    def test_a_launch_cut_off_by_a_restart_of_the_computer_is_over(self):
        """The process was about to start, or had, and was never recorded."""
        def find(wake):
            raise MarkerUnavailable('synthetic')
        self.p.find = find
        # Without a stored run, as after an upgrade, nothing tells of a restart.
        for runs, released in ((('one', 'one'), False), (('one', 'two'), True), (('one', 'two', 'two'), True),
                               (('one', 'two', 'three'), True), ((None, 'one'), False), ((None, None), False),
                               (('one', None, 'two'), False)):
            with self.subTest(runs=runs):
                used = []
                def again(run):
                    self.l.close()
                    self.l = Lifecycle(self.path/f'db {runs}', self.audit, self.p, self.b, run=run)
                    self.addCleanup(self.l.close)
                again(runs[0])
                self.assertTrue(self.l.acquire('s', 'w'))
                self.l.running('w')
                self.assertTrue(self.l.launching('w', 'claude', True))
                self.l.spawning('w')
                for run in runs[1:]:  # each but the last is cut short
                    again(run)
                self.l.accounting_recover = lambda *a: used.append(a)
                self.l.recover()
                self.assertEqual(self.l.active_wakes('s'), [] if released else ['w'])
                self.assertEqual(used, [])  # it never got the message
                self.assertEqual(self.l.acquire('s', 'next'), released)

    def test_a_wake_of_an_unnamed_run_is_not_an_earlier_runs(self):
        """The run could not be told once, after an earlier one was stored."""
        self.p.survives = True
        for run in ('one', None, 'two'):
            self.l.close()
            self.l = Lifecycle(self.path/'unnamed', self.audit, self.p, self.b, run=run)
            self.addCleanup(self.l.close)
            if run is None:
                self.assertTrue(self.l.acquire('s', 'w'))
                self.l.running('w')
                self.assertTrue(self.l.launching('w', 'claude', True))
                self.l.spawning('w')
                self.l.launched('w')
        self.assertEqual(self.l.active_wakes('s'), ['w'])
        self.assertFalse(self.l.acquire('s', 'next'))

    def test_what_has_the_numbers_after_a_restart_is_not_the_wake(self):
        self.p.survives = True
        for messaged in (True, False):
            with self.subTest(messaged=messaged):
                used = []
                def again(run):
                    self.l.close()
                    self.l = Lifecycle(self.path/f'db {messaged}', self.audit, self.p, self.b, run=run)
                    self.addCleanup(self.l.close)
                again('one')
                self.assertTrue(self.l.acquire('s', 'w'))
                self.l.running('w')
                self.assertTrue(self.l.launching('w', 'claude', True))
                self.l.spawning('w')
                self.l.launched('w')
                if messaged:
                    self.l.handing_over('w')
                self.log.clear()
                again('two')
                self.l.accounting_recover = lambda *a: used.append(a)
                self.l.recover()
                self.assertEqual(self.l.active_wakes('s'), [])
                self.assertEqual(self.log, ['delete', 'verify'])
                self.assertEqual(used, [('w', 's', 'claude')] if messaged else [])

    def test_recovery_failure(self):
        self.l.acquire('s', 'w'); self.p.survives = True
        self.l.close()
        l = Lifecycle(self.path/'db', self.audit, self.p, self.b)
        self.addCleanup(l.close)
        self.assertFalse(l.acquire('s', 'other')); self.assertNotIn('delete', self.log)
