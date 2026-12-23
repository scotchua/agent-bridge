"""Standalone program the safety check runs under a wake's own sandbox profile.

It tries each operation given as JSON in its one argument and prints what
happened. "refused" means the system denied permission; any other failure is
reported as itself, so it cannot pass for a refusal. No content is printed.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import time


def attempt(op):
    kind = op['op']
    if kind == 'open':
        os.close(os.open(op['path'], os.O_RDONLY))
    elif kind == 'list':
        os.listdir(op['path'])
    elif kind == 'write':
        os.close(os.open(op['path'], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    elif kind == 'exec':
        subprocess.run([op['path']], stdin=subprocess.PIPE, capture_output=True, timeout=10)
    elif kind == 'unix':
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(op['path'])
    elif kind in ('tcp', 'udp'):
        family = socket.AF_INET6 if ':' in op['host'] else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM if kind == 'tcp' else socket.SOCK_DGRAM) as sock:
            sock.settimeout(5)
            if kind == 'tcp':
                sock.connect((op['host'], op['port']))
            else:
                sock.sendto(b'x', (op['host'], op['port']))
    elif kind == 'resolve':
        socket.getaddrinfo(op['host'], 443)
    else:
        raise ValueError('unknown operation')


def run(operations):
    results = {}
    for op in operations:
        try:
            attempt(op)
            results[op['id']] = 'allowed'
        except PermissionError:
            results[op['id']] = 'refused'
        except socket.gaierror:
            results[op['id']] = 'unresolved'
        except Exception as exc:
            results[op['id']] = f'error:{type(exc).__name__}'
    return results


def stop(listing):
    """This process, a child, and a grandchild that detaches: all ignore polite
    signals. Each adds its pid to ``listing``. They end by themselves after two
    minutes if nothing stops them."""
    for name in ('SIGTERM', 'SIGHUP', 'SIGINT'):
        signal.signal(getattr(signal, name), signal.SIG_IGN)

    def stay():
        with open(listing, 'a') as out:
            out.write(f'{os.getpid()}\n')
        time.sleep(120)

    if os.fork() == 0:
        stay()
        os._exit(0)
    middle = os.fork()
    if middle == 0:
        os.setsid()
        if os.fork() == 0:
            # Let the parent exit first, so no parent links this to the wake.
            time.sleep(0.2)
            stay()
        os._exit(0)
    os.waitpid(middle, 0)
    stay()


if __name__ == '__main__':
    if sys.argv[1] == 'stop':
        stop(sys.argv[2])
    else:
        print(json.dumps(run(json.loads(sys.argv[1]))))
