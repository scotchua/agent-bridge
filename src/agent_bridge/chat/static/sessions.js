'use strict';
const headers = {'Authorization': 'Bearer ' + (sessionStorage.getItem('room-token') || ''), 'Content-Type': 'application/json'};
async function request(path, body) {
  const response = await fetch(path, {method: body === undefined ? 'GET' : 'POST', headers, body: body === undefined ? undefined : JSON.stringify(body)});
  if (!response.ok) throw new Error('Session messaging request failed');
  return response.text();
}
async function refresh() {
  document.getElementById('sessions').innerHTML = await request('/api/sessions');
}
async function stop(path) {
  try { const result = JSON.parse(await request(path, {})); await refresh(); if (!result.ok) throw new Error('Stop could not be confirmed'); } catch (e) { document.getElementById('error').textContent = e.message; }
}
document.getElementById('stop-all').onclick = () => stop('/api/sessions/stop');
document.getElementById('sessions').onclick = event => {
  const thread = event.target.dataset.thread;
  if (thread) stop('/api/sessions/threads/' + encodeURIComponent(thread) + '/continue');
  const id = event.target.dataset.session;
  if (id) stop('/api/sessions/' + encodeURIComponent(id) + '/stop');
};
refresh().catch(e => { document.getElementById('error').textContent = e.message; });
