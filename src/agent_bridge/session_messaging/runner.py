"""Capture and account for a tracked wake launched by an authorized caller."""
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import time

from . import tracker
from .adapters import launch_env
from .spawn import reap, spawn_wake
from .usage import parse_cli_stream


MAX_OUTPUT_BYTES = 4 * 1024 * 1024  # per stream
POLL_INTERVAL = 0.01


@dataclass(frozen=True)
class WakeHandle:
    wake_id: str
    pid: int
    provider: str
    directory: Path
    resources: ExitStack
    streams: tuple


class ProcessRunner:
    def __init__(self, tree, *, spawn=spawn_wake, reap=reap, clock=time.monotonic,
                 wake_root, sleep=time.sleep):
        self.tree, self.spawn, self.reap = tree, spawn, reap
        self.clock, self.sleep = clock, sleep
        self.wake_root = Path(wake_root)

    def provenance_identity(self):
        digest = hashlib.sha256()
        system_transport = (self.spawn is spawn_wake and self.reap is reap
                            and type(self.tree) is tracker.WakeProcessTree)
        digest.update(f'{sys.platform}:{system_transport}'.encode('utf-8'))
        for name in ('runner.py', 'spawn.py', 'tracker.py', 'usage.py'):
            with Path(__file__).with_name(name).open('rb') as source:
                digest.update(hashlib.file_digest(source, 'sha256').digest())
        return digest.hexdigest()

    def start(self, launch, wake_id):
        self.wake_root.mkdir(mode=0o700, exist_ok=True)
        provider = launch.provider or Path(launch.argv[0]).name
        overrides = ('CODEX_HOME',) if provider == 'codex' else ()
        base_env = launch_env(launch.env, parent=launch.env, allowed_overrides=overrides)
        env = tracker.launch_env(base_env, tracker.new_marker())
        with ExitStack() as resources, ExitStack() as child_fds:
            directory = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix='wake-', dir=self.wake_root)))
            stdin = directory / 'stdin'
            stdin.write_text(launch.stdin, encoding='utf-8')
            source = child_fds.enter_context(stdin.open('rb'))
            streams, writers = [], []
            # Pipes let the parent enforce a hard bound on the capture files
            # without changing the provider's sandbox or resource limits.
            for name in ('stdout', 'stderr'):
                output = resources.enter_context((directory / name).open('x+b', buffering=0))
                reader, writer = os.pipe()
                resources.callback(os.close, reader)
                child_fds.callback(os.close, writer)
                os.set_blocking(reader, False)
                streams.append((reader, output))
                writers.append(writer)
            pid = self.spawn(launch.argv, env, launch.cwd, stdin=source.fileno(),
                             stdout=writers[0], stderr=writers[1])
            try:
                self.tree.bind_launch(wake_id, pid)
            except Exception:
                # A failed bind cannot establish ancestry. The coordinator
                # holds the lease for recovery in that case.
                self.reap(pid, block=False)
                raise
            return WakeHandle(wake_id, pid, provider, directory, resources.pop_all(), tuple(streams))

    def _stop(self, handle, outcome, status):
        wake_id = handle.wake_id
        try:
            self.tree.terminate(wake_id, self.tree.find(wake_id))
        except Exception:
            outcome = 'reply_failed'
        try:
            if status is None:
                self.reap(handle.pid, block=False)
        except OSError:
            outcome = 'reply_failed'
        try:
            if not self.tree.confirm_none_survive(wake_id):
                outcome = 'reply_failed'
        except Exception:
            outcome = 'reply_failed'
        return outcome, None, [None]

    def wait(self, handle, timeout):
        with handle.resources:
            deadline = self.clock() + timeout
            streams = dict(handle.streams)
            status = None
            try:
                while streams or status is None:
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        break
                    read_data = False
                    for reader, output in tuple(streams.items()):
                        try:
                            chunk = os.read(reader, min(65536, MAX_OUTPUT_BYTES - output.tell() + 1))
                        except BlockingIOError:
                            continue
                        if output.tell() + len(chunk) > MAX_OUTPUT_BYTES:
                            raise ValueError('Wake output exceeds limit')
                        if chunk:
                            if output.write(chunk) != len(chunk):
                                raise OSError('Incomplete wake output write')
                            read_data = True
                        else:
                            del streams[reader]
                    if status is None:
                        pid, result = self.reap(handle.pid, block=False)
                        if pid == handle.pid:
                            status = result
                    if (streams or status is None) and not read_data:
                        self.sleep(min(POLL_INTERVAL, remaining))
                else:
                    stdout = handle.streams[0][1]
                    stdout.seek(0)
                    reply, usages = parse_cli_stream(handle.provider, stdout.read(MAX_OUTPUT_BYTES))
                    if status != 0:
                        return 'reply_failed', None, usages
                    return ('reply_posted' if reply else 'reply_failed'), reply, usages
            except (OSError, ValueError):
                return self._stop(handle, 'reply_failed', status)
            return self._stop(handle, 'timed_out', status)
