"""Generate an experimental, unverified macOS wake profile.

The generated text is not evidence that a launch is confined. Live routes
remain disabled pending the measurements and adversarial tests in the spec.
"""
from pathlib import Path


def _path(value):
    path = Path(value)
    if not path.is_absolute() or any(c in str(path) for c in '\\"\n\r\x00'):
        raise ValueError('unsupported sandbox path')
    return str(path.resolve())


def generate_profile(*, cwd, branch, temp, read_files=(), read_dirs=(), port):
    cwd, branch, temp = map(_path, (cwd, branch, temp))
    if any(Path(p) == Path(cwd) or Path(cwd) in Path(p).parents or Path(p) in Path(cwd).parents for p in (branch, temp)):
        raise ValueError('writable paths overlap session directory')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('invalid egress port')
    reads = [('subpath', p) for p in (cwd, branch, temp)]
    reads += [('literal', _path(p)) for p in read_files]
    reads += [('subpath', _path(p)) for p in read_dirs]
    rules = ['(version 1)', '(allow default)', '(deny file-read*)',
             '(deny file-write*)', '(deny network*)',
             '(allow file-read* (literal "/"))',
             '(allow file-read* ' + ' '.join(f'({kind} "{p}")' for kind, p in reads) + ')',
             f'(allow file-write* (subpath "{branch}") (subpath "{temp}"))',
             f'(allow network-outbound (remote tcp "localhost:{port}"))']
    return '\n'.join(rules) + '\n'


def validate_profile(text, **kwargs):
    """Only accept the exact canonical profile for the supplied inputs."""
    return text == generate_profile(**kwargs)
