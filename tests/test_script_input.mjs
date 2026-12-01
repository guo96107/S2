import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const publicDir = new URL('../s2hwctl/app/server/public/', import.meta.url);
const source = readFileSync(new URL('app.js', publicDir), 'utf8');
const html = readFileSync(new URL('index.html', publicDir), 'utf8');
for (const name of ['app.js', 'index.html', 'linear-design.css', 'wocyber-compat.css']) {
  assert.doesNotMatch(readFileSync(new URL(name, publicDir), 'utf8'), /s2auth|need_auth|\/api\/auth\//);
}
assert.match(html, /id="term-input"[^>]*disabled/);
assert.doesNotMatch(html, /type="password"/);
assert.doesNotMatch(source, /\bbindAuthPill\s*\(/);
assert.match(source, /bind\(\);[\s\S]*setInterval\(refresh, 2000\)/);
const input = { value: '', disabled: true, focus() { this.focused = true; } };
const kill = { disabled: true };
const calls = [];
const context = vm.createContext({
  $: selector => selector === '#term-input' ? input : kill,
  api: async (path, body) => { calls.push({ path, body }); return { ok: true }; },
  toast() {},
});
const running = source.match(/function termSetRunning\(on\) \{[\s\S]*?\n\}/)[0];
const send = source.match(/async function termSendLine\(\) \{[\s\S]*?\n\}/)[0];
vm.runInContext('let curJob = null;\n' + running + '\n' + send, context);
vm.runInContext('termSetRunning(false)', context);
assert.equal(input.disabled, true);
input.value = 'idle input';
await vm.runInContext('termSendLine()', context);
assert.equal(calls.length, 0);
vm.runInContext("curJob = 'job1'; termSetRunning(true)", context);
assert.equal(input.disabled, false);
assert.equal(kill.disabled, false);
input.value = 'yes';
await vm.runInContext('termSendLine()', context);
assert.equal(calls[0].path, '/api/script/write');
assert.equal(calls[0].body.data, 'yes\n');
assert.equal(calls[0].body.job, 'job1');
vm.runInContext('curJob = null; termSetRunning(false)', context);
assert.equal(input.disabled, true);
assert.equal(kill.disabled, true);
assert.equal(input.value, '');
console.log('PASS: stale auth hook removed; polling remains initialized; stdin only active during scripts.');
