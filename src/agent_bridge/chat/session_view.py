"""Read-only session messaging projection for the local operator."""
from html import escape
import sqlite3


def rows(path, query):
    with sqlite3.connect(path) as db:
        return db.execute(query).fetchall()


def render(coordinator):
    sessions = rows(coordinator.registry.path, 'SELECT session_id, provider, label, opted_in FROM sessions ORDER BY session_id')
    messages = rows(coordinator.messages.path, 'SELECT id, thread, kind, sender, target, created, delivered, digest FROM messages ORDER BY id')
    wakes = rows(coordinator.lifecycle.path, 'SELECT wake, session, state, created FROM wakes ORDER BY created')
    audit = coordinator.audit.records()

    def table(title, headings, records):
        cells = lambda values, tag: ''.join('<{0}>{1}</{0}>'.format(tag, escape(str(v if v is not None else ''), quote=True)) for v in values)
        return '<h2>' + title + '</h2><table><thead><tr>' + cells(headings, 'th') + '</tr></thead><tbody>' + ''.join('<tr>' + cells(record, 'td') + '</tr>' for record in records) + '</tbody></table>'

    session_rows = [(sid, provider, label, bool(opted), coordinator.switches.is_enabled(sid)) for sid, provider, label, opted in sessions]
    html = table('Sessions', ('ID', 'Provider', 'Label', 'Opted in', 'Switch enabled'), session_rows)
    html += '<div id="session-stops">' + ''.join('<button type="button" data-session="' + escape(sid, quote=True) + '">Stop ' + escape(sid) + '</button>' for sid, *_ in sessions) + '</div>'
    html += table('Threads', ('Message ID', 'Thread', 'Kind', 'Sender', 'Target', 'Created', 'Delivered', 'Digest'), messages)
    blocked = coordinator.caps.blocked_threads() if coordinator.caps is not None else []
    html += '<h2>Blocked threads</h2>' + ''.join('<div>' + escape(thread) + ' <button type="button" data-thread="' + escape(thread, quote=True) + '">Continue thread</button></div>' for thread in blocked)
    # Both stores are permanent, so show only the newest rows.
    html += table('Wakes', ('Wake', 'Session', 'State', 'Created'), wakes[-500:])
    html += table('Audit', ('Event', 'Digest', 'Reason', 'Time'), ((a['event'], a['digest'], a['reason'], a['created']) for a in audit[-500:]))
    return html.encode('utf-8')
