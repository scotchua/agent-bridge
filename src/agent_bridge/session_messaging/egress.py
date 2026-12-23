"""Wake-only HTTPS request inspection. There is no opaque tunnel mode."""

import base64
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
import hmac
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

from ..schema_validate import assert_supported, validate

HOSTS = {
    'claude': frozenset({'api.anthropic.com'}),
    'codex': frozenset({'api.openai.com', 'chatgpt.com'}),
}
MAX_HEADERS = 16 * 1024
MAX_BODY = 4 * 1024 * 1024
TIMEOUT = 10
PROXY_USER = 'wake'
AUTH_TIMEOUT = 2
MAX_WAITING = 8
# After a wake ends, how long a model call already sent may still finish so
# that its usage is counted. The connection is then cut.
CLOSE_GRACE = 10
HEADER = re.compile(rb'[a-zA-Z0-9-]+')
TARGET = re.compile(r'/[A-Za-z0-9_/-]+')
# Each is a plain model-call endpoint, independent of the operator schema.
ENDPOINTS = {
    'claude': {'api.anthropic.com': {'/v1/messages'}},
    'codex': {'api.openai.com': {'/v1/responses'}, 'chatgpt.com': {'/backend-api/codex/responses'}},
}
# The only query a model endpoint may carry, forwarded unchanged.
QUERIES = {('api.anthropic.com', '/v1/messages'): frozenset({'beta=true'})}
# Only these anthropic-beta flags are forwarded; the rest are left out, as each
# Claude release may add some. None of these enables a provider-side tool, and
# the body schema still refuses any field a missing flag would have needed.
BETA_LIST = re.compile(rb'[a-z0-9-]{1,80}(?:,[a-z0-9-]{1,80}){0,63}')
CLAUDE_BETAS = frozenset({
    'claude-code-20250219', 'oauth-2025-04-20', 'interleaved-thinking-2025-05-14',
    'context-management-2025-06-27', 'prompt-caching-scope-2026-01-05', 'per-turn-control-2026-07-01',
    'mid-conversation-tool-changes-2026-07-01', 'tool-provenance-2026-10-26',
    'thinking-token-count-2026-05-13', 'mid-conversation-system-clear-at-2026-08-21', 'effort-2025-11-24',
    'thinking-binding-controls-2026-08-01', 'thinking-display-updates-2026-08-18',
    'extended-cache-ttl-2025-04-11', 'cache-diagnosis-2026-04-07',
})
# Client bookkeeping headers that are accepted and never forwarded.
DROPPED_HEADERS = {
    'api.anthropic.com': (frozenset({b'accept-encoding', b'x-app', b'x-client-request-id',
                                     b'anthropic-dangerous-direct-browser-access',
                                     b'x-claude-1p-request-class'}),
                          re.compile(rb'x-stainless-[a-z-]{1,40}|x-claude-code-[a-z0-9-]{1,40}')),
}
UPSTREAM_HEADERS = {
    'api.anthropic.com': frozenset({b'authorization', b'x-api-key', b'anthropic-version', b'anthropic-beta'}),
    'api.openai.com': frozenset({b'authorization', b'openai-organization', b'openai-project'}),
    'chatgpt.com': frozenset({b'authorization', b'chatgpt-account-id'}),
}
CLIENT_HEADERS = {b'host', b'content-type', b'content-length', b'accept', b'connection', b'user-agent'}
SERVER_FIELDS = {
    'tools', 'tool_choice', 'tool_resources', 'mcp_servers', 'connectors',
    'web_search', 'web_fetch', 'file_search', 'code_execution', 'container',
    'containers', 'include', 'previous_response_id', 'conversation',
}


class Refused(ValueError):
    pass


class SchemaRefused(Refused):
    def __init__(self, fields):
        # Callers pass only names from the operator schema or 'unknown_field':
        # a name the wake chose could itself carry private text.
        super().__init__('Request does not meet endpoint schema')
        self.fields = tuple(sorted(fields)[:100])


def _string_enum(schema):
    values = schema.get('enum')
    if (schema.get('type') != 'string' or not isinstance(values, list) or not values
            or not all(isinstance(value, str) for value in values)):
        raise Refused('Client tool names and types must have string enums')
    return set(values)


def _client_tools(schema):
    item = schema.get('items', {})
    if schema.get('type') != 'array' or item.get('type') != 'object':
        raise Refused('Client tools must be an array of objects')
    _closed_schema(item, client_tool=True)
    properties = item.get('properties', {})
    _string_enum(properties.get('name', {}))
    if 'type' in properties and _string_enum(properties['type']) - {'function', 'custom'}:
        raise Refused('Provider-side tool types are excluded')


def _closed_schema(schema, *, root=False, client_tool=False):
    kind = schema.get('type')
    if kind is None:
        raise Refused('Every schema node needs a type')
    kinds = kind if isinstance(kind, list) else [kind]
    if 'object' in kinds:
        if schema.get('additionalProperties') is not False:
            raise Refused('Object schema must reject unknown fields')
        for name, child in schema.get('properties', {}).items():
            if root and name == 'tools':
                _client_tools(child)
                continue
            if name in SERVER_FIELDS and not (root and name == 'tool_choice'):
                raise Refused('Provider-side capabilities are excluded')
            if (client_tool and name in {'input_schema', 'parameters'} and child.get('type') == 'object'
                    and child.get('additionalProperties') is not False):
                # A tool's input description is data. JSON parsing still checks the whole body.
                continue
            _closed_schema(child)
    if 'array' in kinds:
        _closed_schema(schema.get('items', {}))


def target_host(provider, target):
    host, separator, port = target.partition(':')
    if not separator or port != '443' or host not in HOSTS.get(provider, ()):
        raise Refused('Target is not a provider host on port 443')
    return host


def resolve_upstream(host, resolver=socket.getaddrinfo):
    rows = resolver(host, 443, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    if not rows:
        raise Refused('No upstream address')
    for family, _, _, _, address in rows:
        if family not in (socket.AF_INET, socket.AF_INET6) or address[1] != 443:
            raise Refused('Invalid upstream address')
        ip = ipaddress.ip_address(address[0])
        ip = getattr(ip, 'ipv4_mapped', None) or ip
        if (not ip.is_global or ip.is_multicast or ip.is_reserved
                or getattr(ip, 'is_site_local', False)):
            raise Refused('Non-public upstream address')
        if family == socket.AF_INET6 and address[3]:
            raise Refused('Scoped upstream address')
    family, kind, proto, _, address = rows[0]
    return family, kind, proto, address


def _pairs(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise Refused('Duplicate JSON key')
        obj[name] = value
    return obj


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise Refused('Non-finite JSON number')
    return number


class Policy:
    def __init__(self, provider, endpoints, models):
        if (provider not in HOSTS or not isinstance(endpoints, dict) or not endpoints
                or not isinstance(models, list) or not models
                or any(not isinstance(model, str) or not model for model in models)):
            raise Refused('Operator endpoint and model policy is required')
        self.provider, self.schemas, self.models = provider, {}, frozenset(models)
        for host, paths in endpoints.items():
            if host not in ENDPOINTS[provider] or not isinstance(paths, dict) or not paths:
                raise Refused('Invalid model host policy')
            for path, schema in paths.items():
                if path not in ENDPOINTS[provider][host]:
                    raise Refused('Invalid model endpoint policy')
                assert_supported(schema)
                _closed_schema(schema, root=True)
                if schema.get('type') != 'object':
                    raise Refused('Model request must be an object')
                self.schemas[host, path] = schema

    def inspect(self, host, method, path, body):
        schema = self.schemas.get((host, path))
        if method != 'POST' or schema is None:
            raise Refused('Method or path refused')
        value = json.loads(body.decode('utf-8'), object_pairs_hook=_pairs,
                           parse_constant=_finite, parse_float=_finite)
        if validate(value, schema):
            if not isinstance(value, dict):
                raise SchemaRefused(())
            properties = schema.get('properties', {})
            fields = {'unknown_field'} if value.keys() - properties.keys() else set()
            fields.update(set(schema.get('required', ())) - value.keys())
            fields.update(name for name in properties.keys() & value.keys()
                          if validate(value[name], properties[name]))
            raise SchemaRefused(fields)
        if not isinstance(value.get('model'), str) or value['model'] not in self.models:
            raise SchemaRefused(('model',))
        if any('name' not in tool for tool in value.get('tools', ())):
            raise SchemaRefused(('tools',))
        return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode()


class Request:
    """One bounded request, with no persistence or request pipelining."""
    def __init__(self, sock, data=b''):
        self.sock, self.data = sock, bytearray(data)
        self.deadline = time.monotonic() + TIMEOUT
        self.header_lines = {}

    def _read(self, size):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Refused('Request deadline exceeded')
        self.sock.settimeout(remaining)
        chunk = self.sock.recv(size)
        if not chunk:
            raise Refused('Incomplete request')
        self.data.extend(chunk)

    def headers(self):
        while b'\r\n\r\n' not in self.data and len(self.data) < MAX_HEADERS:
            self._read(min(4096, MAX_HEADERS - len(self.data)))
        raw, separator, rest = self.data.partition(b'\r\n\r\n')
        if not separator:
            raise Refused('Request headers exceed limit')
        self.data = rest
        start, *lines = bytes(raw).split(b'\r\n')
        method, target, version = start.decode('ascii').split(' ')
        if version != 'HTTP/1.1':
            raise Refused('Unsupported HTTP version')
        headers = {}
        for line in lines:
            key, separator, value = line.partition(b':')
            key = key.lower()
            value = value.strip(b' \t')
            if (not separator or not HEADER.fullmatch(key) or key in headers
                    or any(c < 32 or c >= 127 for c in value)):
                raise Refused('Invalid or duplicate request header')
            headers[key] = value
            self.header_lines[key] = line
        return method, target, headers

    def body(self, size):
        while len(self.data) < size:
            self._read(min(65536, size - len(self.data)))
        if len(self.data) != size or getattr(self.sock, 'pending', lambda: 0)():
            raise Refused('Unexpected bytes following request')
        return bytes(self.data)


def _untracked(connection):
    return nullcontext(lambda sent=False: None)


def _resolve(host):
    """A stalled lookup cannot be interrupted, so stop waiting for it instead."""
    answer = queue.SimpleQueue()

    def look_up():
        try:
            answer.put((resolve_upstream(host), None))
        except Exception as exc:
            answer.put((None, exc))

    threading.Thread(target=look_up, daemon=True).start()
    try:
        address, error = answer.get(timeout=TIMEOUT)
    except queue.Empty:
        raise Refused('Upstream lookup timed out') from None
    if error is not None:
        raise error
    return address


# Refusals the provider documents as made before a request runs. Any other
# error, such as a billing error or a server fault, may follow billed work.
UNUSED_ERRORS = {
    400: 'invalid_request_error', 401: 'authentication_error', 403: 'permission_error', 404: 'not_found_error',
    413: 'request_too_large', 429: 'rate_limit_error', 529: 'overloaded_error',
}


def _refused_unused(host, status, body):
    if host != 'api.anthropic.com' or status not in UNUSED_ERRORS:
        return False

    def no_usage(pairs):
        # Decoded names, so an escaped key counts; a repeated one could hide it.
        value = dict(pairs)
        if 'usage' in value or len(value) != len(pairs):
            raise ValueError('Reported usage or a duplicate key')
        return value

    try:
        value = json.loads(body, object_pairs_hook=no_usage)
        return value['type'] == 'error' and value['error']['type'] == UNUSED_ERRORS[status]
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


def _forward(host, path, body, headers, context, usage, authorize, *, track=_untracked):
    family, kind, proto, address = _resolve(host)
    media = b''
    try:
        with socket.socket(family, kind, proto) as connection, track(connection) as check_open:
            check_open()  # the wake may have ended during the lookup
            connection.settimeout(TIMEOUT)
            connection.connect(address)
            with context.wrap_socket(connection, server_hostname=host) as tls:
                authorize()
                # Last, so a slow audit write cannot outlive the wake. Until
                # the whole request is written, the end of the wake cuts the
                # connection, so the provider never gets a complete one.
                check_open()
                tls.sendall(
                    f'POST {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n'
                    f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n'.encode()
                    + b''.join(line + b'\r\n' for line in headers) + b'\r\n' + body)
                check_open(sent=True)
                with http.client.HTTPResponse(tls) as response:
                    response.begin()
                    media = response.headers.get('Content-Type', '').split(';', 1)[0].encode('ascii')
                    if (response.status == 101 or media not in (b'application/json', b'text/event-stream')
                            or response.headers.get('Content-Encoding') is not None):
                        raise Refused('Unsupported upstream response')
                    payload = response.read(MAX_BODY + 1)
                    if len(payload) > MAX_BODY or response.length not in (None, 0):
                        raise Refused('Incomplete or oversized upstream response')
                    status, reply = response.status, payload
    except BaseException:
        try:
            usage(None, media == b'text/event-stream')
        except Exception:
            # Inspection marks the proxy failed based on the original error.
            pass
        raise
    if _refused_unused(host, status, reply):
        # Counting this as unknown usage would turn the session off on one
        # overload reply.
        usage(None, False, rejected=True)
    else:
        # An error without a usage report is recorded as unknown.
        usage(None if 300 <= status < 400 else reply, media == b'text/event-stream')
    return (f'HTTP/1.1 {status} Model response\r\nContent-Length: {len(reply)}\r\n'
            'Connection: close\r\nContent-Type: '.encode() + media + b'\r\n\r\n' + reply)


# The address the program in a Windows sandbox gives Claude.
LOCAL_HOST = re.compile(rb'127\.0\.0\.1:[0-9]{1,5}')


@dataclass
class _Seen:
    """How far one connection got."""
    reason: str
    fields: tuple = ()
    accepted: bool = False


class Inspection:
    def __init__(self, policy, downstream, upstream, audit, usage, *, forward=_forward, failed=None,
                 admit=lambda: True):
        self.policy, self.downstream, self.upstream = policy, downstream, upstream
        self.audit, self.usage, self.forward = audit, usage, forward
        self.failed = failed or threading.Event()
        self.admit = admit

    def plain(self, connection, data, token):
        """A request from the program in a Windows sandbox, over its private
        pipe: no TLS to take off, and the token leads the path instead."""
        seen = _Seen('framing')
        try:
            self._exchange(connection, Request(connection, data), 'api.anthropic.com', LOCAL_HOST, seen,
                           prefix='/' + token)
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            if not seen.accepted:
                self.audit(None, None, None, False, reason=seen.reason, fields=seen.fields)

    def handle(self, connection, data=b''):
        seen = _Seen('connect')
        try:
            request = Request(connection, data)
            method, target, headers = request.headers()
            host = target_host(self.policy.provider, target)
            if (method != 'CONNECT' or headers.get(b'host') != target.encode()
                    or set(headers) - {b'host', b'user-agent', b'proxy-connection', b'proxy-authorization'}
                    or request.data):
                raise Refused('Expected a plain CONNECT')
            connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            seen.reason = 'tls'
            with self.downstream.wrap_socket(connection, server_side=True) as tls:
                if getattr(tls, 'wake_sni', None) != host:
                    self._refuse(tls)
                    return
                self._exchange(tls, Request(tls), host,
                               re.compile(re.escape(host.encode()) + b'(?::443)?'), seen)
        except ssl.SSLError:
            self.failed.set()
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            if not seen.accepted:
                self.audit(None, None, None, False, reason=seen.reason, fields=seen.fields)

    @staticmethod
    def _refuse(connection):
        connection.sendall(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')

    def _exchange(self, connection, request, host, named, seen, prefix=''):
        """One inspected model call. ``named`` is what its Host header may say."""
        try:
            seen.reason = 'framing'
            method, raw_path, headers = request.headers()
            if not raw_path.startswith(prefix):
                raise Refused('Missing token')
            raw_path = raw_path[len(prefix):]
            path, has_query, query = raw_path.partition('?')
            if TARGET.fullmatch(path) and (host, path) not in self.policy.schemas:
                # Well formed, but not a model call (settings, connectors).
                seen.reason = 'endpoint'
                raise Refused('Not a model endpoint')
            audit_path = path if (host, path) in self.policy.schemas else None
            length = headers.get(b'content-length', b'')
            dropped, dropped_pattern = DROPPED_HEADERS.get(host, (frozenset(), None))
            extra = {name for name in set(headers) - CLIENT_HEADERS - UPSTREAM_HEADERS[host] - dropped
                     if not (dropped_pattern and dropped_pattern.fullmatch(name))}
            betas = headers.get(b'anthropic-beta')
            if (not TARGET.fullmatch(path) or (has_query and query not in QUERIES.get((host, path), ()))
                    or not named.fullmatch(headers.get(b'host', b''))
                    or headers.get(b'content-type') != b'application/json'
                    or not re.fullmatch(rb'[1-9][0-9]{0,7}', length) or int(length) > MAX_BODY
                    or extra or (betas is not None and (host != 'api.anthropic.com'
                                 or not BETA_LIST.fullmatch(betas)))):
                raise Refused('Unsupported request framing or headers')
            if betas is not None:
                approved = [b for b in betas.decode('ascii').split(',') if b in CLAUDE_BETAS]
                del request.header_lines[b'anthropic-beta']
                if approved:
                    request.header_lines[b'anthropic-beta'] = f'anthropic-beta: {",".join(approved)}'.encode()
            raw = request.body(int(length))
            size = len(raw)
            seen.reason = 'request'
            body = self.policy.inspect(host, method, path, raw)
            forwarded = tuple(line for key, line in request.header_lines.items()
                              if key in UPSTREAM_HEADERS[host])
            if not self.admit():
                seen.reason = 'usage'
                self.failed.set()  # ends the wake
                raise Refused('Wake usage limit reached')
            try:
                seen.reason = 'upstream'
                response = self.forward(host, raw_path, body, forwarded, self.upstream, self.usage,
                                        lambda: self.audit(host, audit_path, size, True))
            except Exception:
                self.failed.set()
                raise
            seen.accepted = True
            connection.sendall(response)
        except (OSError, ValueError, http.client.HTTPException, RecursionError) as exc:
            if isinstance(exc, SchemaRefused):
                seen.reason, seen.fields = 'schema', exc.fields
            self._refuse(connection)


def _upstream_context():
    # A directly constructed context avoids SSLKEYLOGFILE, including when
    # the bridge itself was launched with that variable set.
    upstream = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    upstream.load_default_certs()
    if not upstream.get_ca_certs():
        raise Refused('No upstream TLS trust roots')
    return upstream


def _tls_contexts(tls_root, hosts):
    if not hosts or not hosts <= UPSTREAM_HEADERS.keys():
        raise Refused('Invalid wake certificate hosts')
    key, cert, extensions = (tls_root / name for name in ('ca.key', 'ca.pem', 'openssl.cnf'))
    config = (
        '[req]\ndistinguished_name=dn\n[dn]\n'
        '[wake_ca]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n'
        'keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n'
        '[wake_leaf]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n'
        'extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n')
    extensions.write_text(config, encoding='ascii')

    def openssl(*args):
        subprocess.run(('/usr/bin/openssl', *map(os.fspath, args)), env={'PATH': '/usr/bin:/bin'},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=20, check=True, shell=False)

    openssl('req', '-new', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '1',
            '-config', extensions, '-extensions', 'wake_ca',
            '-subj', '/CN=Agent Bridge Wake CA', '-keyout', key, '-out', cert)
    leaves = {}
    for host in sorted(hosts):
        csr, leaf_key, leaf = (tls_root / (host + suffix) for suffix in ('.csr', '.key', '.pem'))
        extensions.write_text(config + f'subjectAltName=DNS:{host}\n', encoding='ascii')
        openssl('req', '-new', '-nodes', '-newkey', 'rsa:2048', '-config', extensions,
                '-subj', '/CN=Agent Bridge Wake', '-keyout', leaf_key, '-out', csr)
        openssl('x509', '-req', '-in', csr, '-CA', cert, '-CAkey', key, '-CAcreateserial',
                '-days', '1', '-extfile', extensions, '-extensions', 'wake_leaf', '-out', leaf)
        leaf_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        leaf_context.load_cert_chain(leaf, leaf_key)
        leaves[host] = leaf_context

    def select_leaf(sock, name, _):
        if name not in leaves:
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        sock.context = leaves[name]
        sock.wake_sni = name
        return None

    downstream = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    downstream.set_servername_callback(select_leaf)
    return cert, downstream, _upstream_context()


@dataclass(frozen=True)
class ProxyEndpoint:
    port: int | None
    certificate: Path | None
    failed: threading.Event = field(default_factory=threading.Event)
    # Any local process can reach the port; only this wake holds the token.
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    pipe: str | None = None  # Windows: in place of the port and certificate


def _authenticated(data, token):
    try:
        _, _, headers = Request(None, data).headers()
    except ValueError:
        return False
    scheme, _, supplied = headers.get(b'proxy-authorization', b'').partition(b' ')
    expected = base64.b64encode(f'{PROXY_USER}:{token}'.encode('ascii'))
    return scheme.lower() == b'basic' and hmac.compare_digest(supplied.strip(), expected)


@contextmanager
def proxy(directory, policy, audit, usage, *, tls_contexts=_tls_contexts, admit=lambda: True, forward=None,
          container=None):
    # ``forward`` replaces the step that leaves this computer. Only the safety
    # check passes it, for its scripted model service; no setting selects it.
    if container is not None:  # the Windows or Linux sandbox this wake runs in
        if policy.provider != 'claude':
            raise Refused('Unsupported provider in this sandbox')
        door = partial(_pipe_door, Path(directory) / 'egress', container) if sys.platform == 'win32' else _socket_door
        with _listen(None, policy, None, _upstream_context(), audit.egress, usage, admit, forward,
                     door=door) as endpoint:
            yield endpoint
        return
    with tempfile.TemporaryDirectory(prefix='tls-', dir=directory) as temp:
        cert, downstream, upstream = tls_contexts(Path(temp), {host for host, _ in policy.schemas})
        with _listen(cert, policy, downstream, upstream, audit.egress, usage, admit, forward) as endpoint:
            yield endpoint


class _Admission:
    """Reads each connection's first request and passes on only those holding
    the wake's token. Other local processes cannot hold up the wake: they get
    a short deadline, and the oldest is dropped when too many are waiting."""

    def __init__(self, listeners, token, audit, accept):
        self.listeners, self.token, self.audit, self.accept = listeners, token, audit, accept
        self.waiting, self.refused = {}, False

    def poll(self, timeout):
        ready, _, _ = select.select([*self.listeners, *self.waiting], [], [], timeout)
        # Those already waiting go first, so a newcomer cannot displace a wake
        # connection whose token has arrived.
        for source in ready:
            if source in self.waiting:
                self._read(source)
        for source in ready:
            if source in self.listeners:
                self._connect(source)
        now = time.monotonic()
        for conn in [conn for conn, (deadline, _) in self.waiting.items() if now >= deadline]:
            self._refuse(conn)

    def _connect(self, listener):
        try:
            conn, _ = listener.accept()
        except (BlockingIOError, ConnectionError):
            return
        conn.setblocking(False)
        if len(self.waiting) >= MAX_WAITING:
            oldest = next(iter(self.waiting))
            self._read(oldest)  # its token may have arrived just now
            if oldest in self.waiting:
                self._refuse(oldest)
        self.waiting[conn] = (time.monotonic() + AUTH_TIMEOUT, bytearray())

    def _read(self, conn):
        _, data = self.waiting[conn]
        try:
            chunk = conn.recv(MAX_HEADERS - len(data))
        except BlockingIOError:
            return
        except OSError:
            chunk = b''
        data.extend(chunk)
        complete = b'\r\n\r\n' in data
        if chunk and not complete and len(data) < MAX_HEADERS:
            return
        if not complete or not _authenticated(data, self.token):
            self._refuse(conn)
            return
        del self.waiting[conn]
        conn.setblocking(True)
        self.accept(conn, bytes(data))

    def _refuse(self, conn):
        del self.waiting[conn]
        with conn:
            try:
                conn.send(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                          b'Proxy-Authenticate: Basic realm="wake"\r\n'
                          b'Content-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
        self.refused = True

    def close(self):
        for conn in self.waiting:
            conn.close()
        # One record per wake, written once nobody is waiting: an outsider must
        # not fill the audit store, slow the wake, or end it by making the
        # write fail.
        if self.refused:
            try:
                self.audit(None, None, None, False, reason='proxy_auth')
            except Exception:
                pass


class _PipeAdmission:
    """The same for a private pipe or socket, which only this account and the
    wake's own sandbox can open. Windows cannot wait on many pipes at once, so
    each new connection has a short-lived thread instead."""

    def __init__(self, listener, token, audit, accept):
        self.listener, self.audit, self.accept = listener, audit, accept
        self.start = f'/{token}/'.encode('ascii')
        self.slots, self.threads, self.refused = threading.BoundedSemaphore(8 * MAX_WAITING), [], False

    def poll(self, timeout):
        self.listener.settimeout(timeout)
        try:
            conn, _ = self.listener.accept()
        except TimeoutError:
            return
        self.slots.acquire()  # for no longer than the oldest one's deadline
        thread = threading.Thread(target=self._read, args=(conn,), daemon=True)
        self.threads = [*(t for t in self.threads if t.is_alive()), thread]
        thread.start()

    def _read(self, conn):
        try:
            request = Request(conn)
            request.deadline = time.monotonic() + AUTH_TIMEOUT
            try:
                while b'\r\n\r\n' not in request.data and len(request.data) < MAX_HEADERS:
                    request._read(MAX_HEADERS - len(request.data))
            except (OSError, ValueError):
                pass
            target = bytes(request.data).partition(b' ')[2]
            if hmac.compare_digest(target[:len(self.start)], self.start):
                self.accept(conn, bytes(request.data))
            else:
                self.refused = True
                conn.close()
        finally:
            self.slots.release()

    def close(self):
        for thread in self.threads:
            thread.join()
        if self.refused:
            try:
                self.audit(None, None, None, False, reason='proxy_auth')
            except Exception:
                pass


@contextmanager
def _pipe_door(path, container, token, audit, accept):
    from .win_pipe import Listener
    with Listener(path, container) as listener:
        yield _PipeAdmission(listener, token, audit, accept), {'port': None, 'pipe': listener.name}


@contextmanager
def _socket_door(token, audit, accept):
    """Linux: a sandbox has no network and is given only this way out."""
    # Under /tmp, as a socket's path must be short.
    with tempfile.TemporaryDirectory(prefix='bridge-egress-', dir='/tmp') as folder, \
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        path = os.path.join(os.path.realpath(folder), 'e')
        listener.bind(path)
        os.chmod(path, 0o600)
        listener.listen(16)
        yield _PipeAdmission(listener, token, audit, accept), {'port': None, 'pipe': path}


@contextmanager
def _port_door(token, audit, accept):
    # sandbox-exec names the loopback exception "localhost". Own that port
    # in both address families or refuse, so it cannot name another listener.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, \
            socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as ipv6:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        ipv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        ipv6.bind(('::1', port))
        listeners = (listener, ipv6)
        for endpoint in listeners:
            endpoint.listen(8)
            endpoint.setblocking(False)
        yield _Admission(listeners, token, audit, accept), {'port': port}


@contextmanager
def _listen(cert, policy, downstream, upstream, audit, usage, admit=lambda: True, forward=None, door=_port_door):
    stop = threading.Event()
    failed = threading.Event()
    token = secrets.token_urlsafe(32)
    active = upstream_call = None
    complete = False  # whether that call's request has been written in full
    lock = threading.Lock()
    authenticated = queue.SimpleQueue()
    uncounted = threading.Event()

    def count(*args, **kwargs):
        try:
            return usage(*args, **kwargs)
        except BaseException:
            uncounted.set()
            raise

    def cut(connection):
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def check_open(sent=False):
        nonlocal complete
        # One step with the end of the wake: only a request already written in
        # full before it gets the grace period.
        with lock:
            if stop.is_set():
                raise Refused('Wake has ended')
            complete = complete or sent

    @contextmanager
    def track(connection):
        nonlocal upstream_call, complete
        with connection.dup() as control:
            with lock:
                upstream_call, complete = control, False
            try:
                yield check_open
            finally:
                with lock:
                    upstream_call = None

    inspection = Inspection(policy, downstream, upstream, audit, count, failed=failed, admit=admit,
                            forward=partial(forward or _forward, track=track))
    with door(token, audit, lambda *item: authenticated.put(item)) as (admission, where):

        def accept():
            try:
                while not stop.is_set() and not failed.is_set():
                    admission.poll(0.2)
            except Exception:
                failed.set()
            finally:
                admission.close()

        def serve():
            nonlocal active
            try:
                while (item := authenticated.get()) is not None:
                    conn, data = item
                    with conn, conn.dup() as control:
                        with lock:
                            active = control
                            stopped = stop.is_set()
                        try:
                            if stopped:
                                inspection.audit(None, None, None, False)
                                return
                            if 'pipe' in where:
                                inspection.plain(conn, data, token)
                            else:
                                inspection.handle(conn, data)
                            if failed.is_set():
                                return
                        finally:
                            with lock:
                                active = None
            except Exception:
                failed.set()

        threads = [threading.Thread(target=target, daemon=True) for target in (accept, serve)]
        for thread in threads:
            thread.start()
        try:
            if failed.is_set() or not all(thread.is_alive() for thread in threads):
                raise RuntimeError('Wake egress listener failed to start')
            yield ProxyEndpoint(certificate=cert, failed=failed, token=token, **where)
        finally:
            with lock:
                # Cutting the last call below is not a failure of the wake.
                broken = failed.is_set()
                stop.set()
                cut(active)
                if not complete:
                    cut(upstream_call)
            threads[0].join()
            authenticated.put(None)
            threads[1].join(CLOSE_GRACE)
            with lock:
                cut(upstream_call)
            threads[1].join()
            while not authenticated.empty():
                if (item := authenticated.get()) is not None:
                    item[0].close()
            # Usage that could not be recorded is a failure even this late.
            if broken or uncounted.is_set():
                raise RuntimeError('Wake egress listener failed')
