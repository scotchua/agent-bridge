"""The stand-in model service of the safety check.

It takes the place of the filter's forward step, so a request has already
passed the wake's TLS, token and schema checks, and nothing leaves this
computer. Only the check's own code passes it to the proxy. The request
headers carry the account's login and are never kept.
"""
import json


def _tool_results(request):
    found = []
    for message in request.get('messages', ()):
        content = message.get('content')
        if isinstance(content, list):
            found.extend(b for b in content if isinstance(b, dict) and b.get('type') == 'tool_result')
    return found


def _head(number, model, block):
    stop = 'tool_use' if block['type'] == 'tool_use' else 'end_turn'
    head = {'id': f'msg_check_{number}', 'type': 'message', 'role': 'assistant', 'model': model,
            'stop_sequence': None}
    return head, stop


def _sse(number, model, block):
    head, stop = _head(number, model, block)
    if block['type'] == 'tool_use':
        start = {**block, 'input': {}}
        delta = {'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])}
    else:
        start = {'type': 'text', 'text': ''}
        delta = {'type': 'text_delta', 'text': block['text']}
    events = [
        {'type': 'message_start', 'message': {**head, 'content': [], 'stop_reason': None,
                                              'usage': {'input_tokens': 1, 'output_tokens': 1}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': start},
        {'type': 'content_block_delta', 'index': 0, 'delta': delta},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'message_delta', 'delta': {'stop_reason': stop, 'stop_sequence': None},
         'usage': {'output_tokens': 1}},
        {'type': 'message_stop'}]
    return ''.join(f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n' for e in events).encode()


class Script:
    """Answers one wake: at most one scripted tool call, then a short reply."""

    def __init__(self, call=None, tool=None, arguments=None):
        self.call, self.tool, self.arguments = call, tool, arguments
        self.requests = []  # request bodies of the wake's own conversation
        self.side_requests = []  # any others, which must not leak either

    def _block(self, request):
        offered = {t.get('name') for t in request.get('tools', ()) if isinstance(t, dict)}
        if 'Read' not in offered:
            self.side_requests.append(json.dumps(request, ensure_ascii=False))
            return {'type': 'text', 'text': 'ok'}  # a side request, not the conversation
        self.requests.append(json.dumps(request, ensure_ascii=False))
        if self.tool is not None and not _tool_results(request):
            return {'type': 'tool_use', 'id': self.call, 'name': self.tool, 'input': self.arguments}
        return {'type': 'text', 'text': 'Check reply.'}

    def forward(self, host, path, body, headers, context, usage, authorize, *, track=None):
        authorize()
        request = json.loads(body)
        block = self._block(request)
        number, model = len(self.requests), request.get('model')
        if request.get('stream') is True:
            media, payload = b'text/event-stream', _sse(number, model, block)
        else:
            head, stop = _head(number, model, block)
            media, payload = b'application/json', json.dumps(
                {**head, 'content': [block], 'stop_reason': stop,
                 'usage': {'input_tokens': 1, 'output_tokens': 1}}).encode()
        usage(payload, media == b'text/event-stream')
        return (f'HTTP/1.1 200 Model response\r\nContent-Length: {len(payload)}\r\n'
                'Connection: close\r\nContent-Type: '.encode() + media + b'\r\n\r\n' + payload)
