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
        self.l.acquire('s', 'w'); self.l.running('w'); self.assertTrue(self.l.launching('w', 'codex')); self.log.clear()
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
        def again(run):
            self.l.close()
            self.l = Lifecycle(self.path/'db', self.audit, self.p, self.b, run=run)
            self.addCleanup(self.l.close)
            self.l.accounting_recover = lambda *a: None
        self.p.find = find
        for runs, released in ((('one', 'one'), False), (('two', 'three'), True), ((None, 'four'), True)):
            with self.subTest(runs=runs):
                again(runs[0])
                session = f'session {runs}'
                self.assertTrue(self.l.acquire(session, session))
                self.l.running(session)
                self.assertTrue(self.l.launching(session, 'claude', True))
                self.l.spawning(session)
                again(runs[1])
                self.l.recover()
                self.assertEqual(self.l.active_wakes(session), [] if released else [session])

    def test_recovery_failure(self):
        self.l.acquire('s', 'w'); self.p.survives = True
        self.l.close()
        l = Lifecycle(self.path/'db', self.audit, self.p, self.b)
        self.addCleanup(l.close)
        self.assertFalse(l.acquire('s', 'other')); self.assertNotIn('delete', self.log)
