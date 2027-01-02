import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const controls = new Map();
const $ = id => {
  if (id === 'liveQueueCard') return null;
  if (!controls.has(id)) controls.set(id, { addEventListener() {}, style: {}, value: '' });
  return controls.get(id);
};
const requests = [];
const notices = [];
const ctx = vm.createContext({ $, LANG: 'en', accounts: [], esc: String,
  taskDuration: () => '—', fmtTime: String,
  toast: msg => notices.push(msg),
  api: path => new Promise((resolve, reject) => requests.push({ path, resolve, reject })),
});
const source = readFileSync(new URL('../web/js/tasks.js', import.meta.url), 'utf8');
vm.runInContext(source, ctx);
const load = expr => vm.runInContext(expr, ctx);
const data = (count, total) => ({ total, tasks: Array.from({ length: count }, (_, i) => ({
  id: 'task-' + i, status: i ? 'completed' : 'queued', prompt: i === 350 ? 'older unique prompt' : 'regular prompt',
})) });

let pending = load('loadTasks()');
assert.equal(requests[0].path, '/admin/tasks?limit=200');
requests[0].resolve(data(200, 425));
await pending;
assert.equal($('btnLoadMoreTasks').hidden, false);
assert.match($('taskHistoryScope').textContent, /200 of 425/);
assert.doesNotMatch($('taskBody').innerHTML, /data-del-task="task-0"/);
assert.match($('taskBody').innerHTML, /data-del-task="task-1"/);

pending = load('loadMoreTasks()');
assert.equal(requests[1].path, '/admin/tasks?limit=400');
requests[1].resolve(data(400, 425));
await pending;
$('taskSearch').value = 'older unique';
assert.equal(load('getFilteredTasks().list[0].id'), 'task-350');

const stale = load('loadTasks()');
pending = load('loadMoreTasks()');
assert.equal(requests[3].path, '/admin/tasks?limit=800');
requests[3].resolve(data(425, 425));
await pending;
requests[2].resolve(data(400, 425));
await stale;
assert.equal($('taskHistoryScope').hidden, true);
assert.equal($('taskCount').textContent, 425);
pending = load('loadTasks(5000)');
requests[4].resolve(data(5000, 5001));
await pending;
assert.equal($('btnLoadMoreTasks').hidden, true);
assert.match($('taskHistoryScope').textContent, /5000 of 5001/);
pending = load('loadTasks()');
requests[5].reject(new Error('offline'));
await pending;
assert.equal(load('allTasks.length'), 5000);
assert.equal($('btnLoadMoreTasks').disabled, false);
assert.equal(notices.at(-1), 'Could not load tasks: offline');
console.log('PASS: history expansion, filtering, active task protection, stale response, cap, and load failure');
