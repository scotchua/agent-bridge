#!/bin/bash
# Install only. Never bootstrap/bootout the daemon or retain authentication.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
if [[ "$(id -u)" != 0 || "$(uname -s)" != Darwin || $# != 2 ]]; then
  echo 'Run with sudo on macOS: install-authority-service.sh /absolute/root-owned/python3 /absolute/private/policy' >&2
  exit 1
fi
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AUTHORITY_PYTHON="$1"
AUTHORITY_POLICY="$2"
export REPO_ROOT AUTHORITY_POLICY
if [[ "$AUTHORITY_PYTHON" != /* || ! -f "$AUTHORITY_PYTHON" || ! -x "$AUTHORITY_PYTHON" ]]; then
  echo 'Interpreter must be an absolute executable path' >&2
  exit 1
fi
AUTHORITY_CHECK_PATH="$AUTHORITY_PYTHON"
while :; do
  if [[ -L "$AUTHORITY_CHECK_PATH" || "$(stat -f %u "$AUTHORITY_CHECK_PATH")" != 0 ]]; then
    echo 'Interpreter path must be root-owned and contain no symlinks' >&2
    exit 1
  fi
  AUTHORITY_CHECK_MODE="$(stat -f %Lp "$AUTHORITY_CHECK_PATH")"
  if (( (8#$AUTHORITY_CHECK_MODE & 8#022) != 0 )); then
    echo 'Interpreter path must not be group- or world-writable' >&2
    exit 1
  fi
  [[ "$AUTHORITY_CHECK_PATH" == / ]] && break
  AUTHORITY_CHECK_PATH="$(dirname "$AUTHORITY_CHECK_PATH")"
done
# Isolated mode ignores user modules and environment. The interpreter must itself
# be approved, root-owned, and unreachable through user-writable parent paths.
"$AUTHORITY_PYTHON" -I -S -B - <<'PY'
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import grp
import shutil
import stat
import sys
import tempfile

print('1. Validate interpreter, account, and installation ancestors', flush=True)
if sys.version_info < (3, 11):
    raise SystemExit('Python 3.11+ required')

def protected(path, writable=False):
    info = path.lstat()
    if info.st_uid != 0 or stat.S_ISLNK(info.st_mode) or info.st_mode & (0o022 if writable else 0o222):
        raise SystemExit('Unsafe ownership or mode: ' + str(path))

interpreter = Path(sys.executable).resolve()
for path in (interpreter, *interpreter.parents, Path(sys.base_prefix)):
    protected(path, writable=True)
repo = Path(os.environ['REPO_ROOT'])
policy = Path(os.environ['AUTHORITY_POLICY'])
identity = pwd.getpwnam('agentauthority')
group = grp.getgrnam('agentauthority')
if identity.pw_uid in (0, int(os.environ.get('SUDO_UID', '0'))) or group.gr_gid != identity.pw_gid:
    raise SystemExit('Invalid service account/group')
code = Path('/usr/local/libexec/agent-bridge-authority')
root = Path('/Library/Application Support/agent-bridge-authority')
sockets = Path('/var/run/agent-bridge-authority')
plist = Path('/Library/LaunchDaemons/com.agent-bridge.authority.plist')
for destination in (code, root, sockets, plist):
    for parent in destination.parents:
        if parent.exists():
            # /var is a system symlink on macOS; validate its resolved location.
            for resolved in (parent.resolve(), *parent.resolve().parents):
                protected(resolved, writable=True)

# Refuse special files before copying either tree; no owner data is embedded in code.
def regular_tree(path):
    if path.is_symlink() or not path.is_dir():
        raise SystemExit('Expected a regular source directory')
    for child in path.rglob('*'):
        mode = child.lstat().st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise SystemExit('Source tree contains a link or special file')

regular_tree(repo / 'src' / 'agent_bridge' / 'authority')
regular_tree(policy)
os.umask(0o077)
print('2. Build a content-addressed, read-only release', flush=True)
if not code.exists():
    for ancestor in reversed(code.parents):
        if not ancestor.exists():
            ancestor.mkdir(mode=0o755)
            ancestor.chmod(0o755)
    code.mkdir(mode=0o555)
    code.chmod(0o555)
else:
    protected(code)
# Pin the approved interpreter independently of whichever Python invokes apply.
record = code / 'interpreter'
if record.exists() or record.is_symlink():
    protected(record)
    if not record.is_file() or record.read_text() != str(interpreter) + '\n':
        raise SystemExit('Existing interpreter record differs')
else:
    descriptor = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
    with os.fdopen(descriptor, 'w') as handle:
        handle.write(str(interpreter) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    record.chmod(0o444)
with tempfile.TemporaryDirectory() as temporary:
    stage = Path(temporary) / 'release'
    package = stage / 'agent_bridge'
    package.mkdir(parents=True)
    shutil.copyfile(repo / 'src' / 'agent_bridge' / '__init__.py', package / '__init__.py')
    shutil.copytree(repo / 'src' / 'agent_bridge' / 'authority', package / 'authority',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    for name, module in (('service-entry.py', 'agent_bridge.authority.service.__main__'),
                          ('admin-entry.py', 'agent_bridge.authority.admin')):
        (stage / name).write_text('import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent))\nfrom ' + module + ' import main\nmain()\n')
    # Use the staged implementation for validation and the release identity.
    sys.path.insert(0, str(stage))
    from agent_bridge.authority.service.release import release_digest
    from agent_bridge.authority.service.security import validate_tree
    from agent_bridge.authority.ceilings import Ceilings
    from agent_bridge.authority.reserved import load_reserved
    Ceilings.load(policy)
    load_reserved(policy)
    digest = release_digest(stage)
    destination = code / digest
    if destination.exists():
        for child in (destination, *destination.rglob('*')):
            protected(child)
        if release_digest(destination) != digest:
            raise SystemExit('Installed release content mismatch')
    else:
        shutil.copytree(stage, destination)
        for child in (*destination.rglob('*'), destination):
            child.chmod(0o555 if child.is_dir() else 0o444)
    current = code / 'current'
    if current.is_symlink():
        if current.lstat().st_uid != 0 or current.readlink().name != str(current.readlink()):
            raise SystemExit('Unsafe current pointer')
        previous = code / current.readlink()
        if not previous.is_dir() or release_digest(previous) != previous.name:
            raise SystemExit('Invalid current release')
        for child in (previous, *previous.rglob('*')):
            protected(child)
        print('Existing current pointer retained; use a prepared release change to update it', flush=True)
    elif current.exists():
        raise SystemExit('Current pointer is not a symlink')
    else:
        current.symlink_to(digest)
print('3. Initialize protected service storage (existing policy retained)', flush=True)
if root.exists():
    validate_tree(root, identity.pw_uid)
else:
    root.mkdir(mode=0o700)
    shutil.copytree(policy, root / 'policy')
    for name in ('credentials', 'artifacts'):
        (root / name).mkdir(mode=0o700)
    for child in (*root.rglob('*'), root):
        child.chmod(0o700 if child.is_dir() else 0o600)
        os.chown(child, identity.pw_uid, group.gr_gid)
    validate_tree(root, identity.pw_uid)
for name in ('stdout.log', 'stderr.log'):
    path = root / name
    if not path.exists():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        os.chown(path, identity.pw_uid, group.gr_gid)
print('4. Verify the public connection directory', flush=True)
if not sockets.exists():
    sockets.mkdir(mode=0o755)
    sockets.chmod(0o755)
    os.chown(sockets, identity.pw_uid, group.gr_gid)
info = sockets.lstat()
if not stat.S_ISDIR(info.st_mode) or info.st_uid != identity.pw_uid or stat.S_IMODE(info.st_mode) != 0o755:
    raise SystemExit('Unsafe socket directory')
print('5. Write the root-owned LaunchDaemon plist, without loading it', flush=True)
value = plistlib.loads((repo / 'config/com.agent-bridge.authority.plist.example').read_bytes())
value['ProgramArguments'][0] = str(interpreter)
content = plistlib.dumps(value)
if plist.exists() or plist.is_symlink():
    info = plist.lstat()
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o644 or not stat.S_ISREG(info.st_mode):
        raise SystemExit('Unsafe existing plist')
    if plist.read_bytes() != content:
        raise SystemExit('Existing plist differs; refusing an unauthenticated replacement')
else:
    descriptor = os.open(plist, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(content)
    plist.chmod(0o644)
print('Installed release digest: ' + digest, flush=True)
print('Installation complete. Owner must separately load the system LaunchDaemon.', flush=True)
PY
