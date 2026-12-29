import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { setTimeout as delay } from 'node:timers/promises';

const phase = process.argv[2];
assert.ok(['seed', 'restore'].includes(phase));
const deadline = AbortSignal.timeout(100_000);
const api = 'http://127.0.0.1:9377';
const desktop = '127.0.0.1:6080';
const userId = 'camofox-ci';

async function request(path, body) {
  const response = await fetch(api + path, {
    signal: deadline,
    method: body ? 'POST' : 'GET',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const result = await response.json();
  assert.ok(response.ok, JSON.stringify(result));
  return result;
}

while (true) {
  try {
    const health = await request('/health');
    if (health.ok && (await fetch(`http://${desktop}/vnc.html`, { signal: deadline })).ok) break;
  } catch (error) {
    if (error.cause?.code !== 'ECONNREFUSED') throw error;
  }
  await delay(500, undefined, { signal: deadline });
}

const fixture = createServer((req, res) => {
  res.setHeader('Content-Type', 'text/html');
  res.end(`<h1></h1><script>
    if (location.pathname === '/seed') {
      document.cookie = 'probe=present; Max-Age=600; Path=/';
      localStorage.setItem('probe', 'present');
    }
    document.querySelector('h1').textContent = document.cookie + ' storage=' + localStorage.getItem('probe');
  </script>`);
});
fixture.listen(19737, '127.0.0.1');
await once(fixture, 'listening');
try {
  const tab = await request('/tabs', { userId, sessionKey: phase, url: `http://127.0.0.1:19737/${phase}` });
  assert.ok(tab.tabId);
  const { snapshot } = await request(`/tabs/${tab.tabId}/snapshot?userId=${userId}`);
  assert.match(snapshot, /probe=present storage=present/);
  const socket = new WebSocket(`ws://${desktop}/websockify`, 'binary');
  socket.binaryType = 'arraybuffer';
  try {
    const [frame] = await once(socket, 'message', { signal: AbortSignal.timeout(10_000) });
    assert.match(Buffer.from(frame.data).toString(), /^RFB /);
  } finally {
    socket.close();
  }
  console.log(`${phase}: browser snapshot, cookie, localStorage and noVNC passed`);
} finally {
  fixture.close();
}
