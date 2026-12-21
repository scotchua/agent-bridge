"""Capture and account for a tracked wake launched by an authorized caller."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import sys
from types import MappingProxyType
import time

from . import tracker
from .adapters import launch_env
from .branches import private_directory
from .claude_config import verify_real_config
from .profile import SYSTEM_READ_DIRS, sandbox_command
from .spawn import reap, spawn_wake
from .usage import parse_cli_stream
from .wake_hooks import hook_socket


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


@dataclass(frozen=True, eq=False)
class PreparedWake:
    wake_id: str
    provider: str
    directory: Path
    argv: tuple
    env: MappingProxyType
    cwd: Path
    stdin: str


class ProcessRunner:
    def __init__(self, tree, *, spawn=spawn_wake, reap=reap, clock=time.monotonic,
                 branches, transcripts, executables, egress, home,
                 hooks=hook_socket, sleep=time.sleep, filter_accounts_usage=False, policy_identity=''):
        self.tree, self.spawn, self.reap = tree, spawn, reap
        self.clock, self.sleep = clock, sleep
        self.branches, self.transcripts = branches, transcripts
        self.executables, self.egress, self.hooks = executables, egress, hooks
        self.home = Path(home).resolve()
        self.filter_accounts_usage = filter_accounts_usage
        self.policy_identity = policy_identity
        self._prepared = set()

    def _protected_paths(self):
        return tuple(self.home / name for name in (
            '.codex', '.claude', '.claude.json', 'Library/Keychains', '.ssh', '.config'))

    def provider_executable(self, launch):
        executable = self.executables.get(launch.provider)
        resolved = shutil.which(launch.argv[0], path=launch.env.get('PATH', ''))
        if not isinstance(executable, str) or not Path(executable).is_absolute() or not resolved:
            raise ValueError('Wake executable must be pinned')
        executable = Path(executable).resolve(strict=True)
        excluded = (*self._protected_paths(), self.branches.root.parent)
        denied = (*excluded, *(path.resolve() for path in excluded))
        if (Path(resolved).resolve() != executable
                or any(executable == path or path in executable.parents for path in denied)):
            raise ValueError('Wake executable does not match the pinned provider')
        return executable

    def provenance_identity(self):
        digest = hashlib.sha256()
        system_transport = (self.spawn is spawn_wake and self.reap is reap
                            and type(self.tree) is tracker.WakeProcessTree)
        digest.update(f'{sys.platform}:{system_transport}'.encode('utf-8'))
        digest.update(str(self.filter_accounts_usage).encode('ascii'))
        digest.update(self.policy_identity.encode('utf-8'))
        for name in ('runner.py', 'spawn.py', 'tracker.py', 'usage.py', 'profile.py',
                     'branches.py', 'claude_config.py', 'egress.py', 'wake_hooks.py', 'launcher.py'):
            with Path(__file__).with_name(name).open('rb') as source:
                digest.update(hashlib.file_digest(source, 'sha256').digest())
        return digest.hexdigest()

    @contextmanager
    def prepare(self, launch, wake_id):
        provider, session = launch.provider, launch.session
        if provider not in ('codex', 'claude') or session is None or session.provider != provider:
            raise ValueError('Invalid wake provider')
        directory = self.branches.directory(wake_id)
        branch, temp, capture = (private_directory(directory / name) for name in ('branch', 'tmp', 'capture'))
        cwd = Path(session.cwd)
        home = self.home
        protected = self._protected_paths()
        excluded = (*protected, self.branches.root.parent)
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError('Wake session needs an absolute directory')
        cwd = cwd.resolve()
        if any(cwd == path or cwd in path.parents or path in cwd.parents
               for path in (*excluded, *(path.resolve() for path in excluded))):
            raise ValueError('Wake session overlaps protected state')
        executable = self.provider_executable(launch)
        if Path(session.launch_path).resolve() != executable:
            raise ValueError('Wake executable does not match the pinned provider')
        source = self.transcripts.get(provider, {}).get(session.session_id)
        if not source:
            raise ValueError('No trusted transcript export for wake')
        self.branches.stage(wake_id, provider, session.session_id, source)
        env = launch_env(parent=launch.env, allowed_overrides=())
        env.update(HOME=str(home), TMPDIR=str(temp))
        read_files = [executable]
        denied = [*protected]
        if provider == 'codex':
            env['CODEX_HOME'] = str(branch)
        else:
            if not verify_real_config(home):
                raise ValueError('Claude real config metadata is unverified')
            read_files.append(home / '.claude.json')
            denied.remove(home / '.claude.json')
        with ExitStack() as resources:
            hook_path = resources.enter_context(self.hooks(launch, wake_id, directory))
            proxy = resources.enter_context(self.egress(provider, wake_id, directory))
            endpoint = f'http://127.0.0.1:{proxy.port}'
            env.update(HTTPS_PROXY=endpoint, HTTP_PROXY=endpoint, https_proxy=endpoint,
                       http_proxy=endpoint, SSL_CERT_FILE=str(proxy.certificate),
                       NODE_EXTRA_CA_CERTS=str(proxy.certificate))
            argv = sandbox_command(
                (str(executable), *launch.argv[1:]), cwd=cwd, branch=branch, temp=temp,
                read_files=[*read_files, proxy.certificate], read_dirs=SYSTEM_READ_DIRS,
                port=proxy.port, hook_socket=hook_path, deny_reads=denied,
                record_dir=branch / 'sessions' if provider == 'codex' else None)
            env = tracker.launch_env(env, tracker.new_marker())
            prepared = PreparedWake(wake_id, provider, capture, argv, MappingProxyType(env),
                                    cwd if provider == 'codex' else branch, launch.stdin)
            self._prepared.add(prepared)
            try:
                yield prepared
            finally:
                self._prepared.discard(prepared)

    def start(self, launch, wake_id):
        with ExitStack() as resources:
            prepared = resources.enter_context(self.prepare(launch, wake_id))
            return self.start_prepared(prepared, resources.pop_all())

    def start_prepared(self, prepared, preparation_resources=None):
        wake_id, provider, directory = prepared.wake_id, prepared.provider, prepared.directory
        with ExitStack() as resources, ExitStack() as child_fds:
            if preparation_resources is not None:
                resources.enter_context(preparation_resources)
            self._prepared.remove(prepared)
            stdin = directory / 'stdin'
            with stdin.open('x', encoding='utf-8') as request:
                request.write(prepared.stdin)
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
            pid = self.spawn(prepared.argv, dict(prepared.env), os.fspath(prepared.cwd), stdin=source.fileno(),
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
