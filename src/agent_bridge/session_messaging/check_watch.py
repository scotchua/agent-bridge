"""Holds Claude wakes in the delivery worker until the safety check covers what
is installed, and reruns the check once, in the background, when it does not.

A failed check is not retried for the same program; the operator runs "check".
"""
import os
from pathlib import Path
import threading

from . import check_result


class Watch:
    def __init__(self, say, *, run=None, home=None):
        self.say, self.home = say, home
        self.run = run
        self.thread = None
        # The last attempt, and the stored result it left. The same attempt is
        # made again only once something else has stored another result.
        self.tried = self.left = None

    def _home(self):
        if self.home is None:
            from .install_paths import account_home
            self.home = account_home()
        return Path(self.home)

    def version(self, cfg):
        """Changes when a new result is written, so the worker reloads it."""
        return check_result.stamp(self._root(cfg))

    @staticmethod
    def _root(cfg):
        from . import launcher
        return str(launcher._state(cfg)[0])  # also when it is the default folder

    def holds(self, cfg, registry, target):
        """True while a message for this Claude session must wait."""
        record = registry.lookup_session(target)
        entry = check_result.claude_entry(cfg)
        if record is None or record.provider != 'claude' or entry.get('enabled') is not True:
            return False
        if self.thread is not None and self.thread.is_alive():
            return True
        root, home = self._root(cfg), self._home()
        program = check_result.program(home, entry)
        if program is None:
            return True
        current = check_result.digest(program)
        result = check_result.read(root)
        folder = os.path.realpath(record.cwd)
        same = result is not None and result.get('program') == program and result.get('digest') == current
        if same and not result['passed']:
            return True
        if (same and result.get('identity') == check_result.identity(cfg)
                and (check_result.covered(result, folder) or not os.path.isdir(folder))):
            return False
        attempt = program, current, folder, check_result.identity(cfg)
        if (attempt, check_result.stamp(root)) != (self.tried, self.left) and not check_result.running(root):
            self.tried = attempt
            self._start(cfg, folder, root)
        return True

    def _start(self, cfg, folder, root):
        run = self.run
        if run is None:
            from .safety_check import run

        def work():
            try:
                result = run(cfg, say=lambda line: None, folders=(folder,))
            except Exception as exc:
                self.say(f'the safety check could not run ({type(exc).__name__}); Claude wakes stay held')
                return
            finally:
                self.left = check_result.stamp(root)
            if not result.get('stored', True):
                self.tried = None  # nothing was concluded; look again
            self.say('the safety check passed' if result['passed'] else
                     'the safety check did not pass; Claude wakes stay held: ' + '; '.join(result['reasons'][:3]))

        self.say('running the safety check; Claude wakes are held until it passes')
        self.thread = threading.Thread(target=work, daemon=True, name='wake-safety-check')
        self.thread.start()
