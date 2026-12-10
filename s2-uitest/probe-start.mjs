import { launch, PROBE } from './cdp.mjs';
import { setTimeout as sleep } from 'node:timers/promises';
const s = await launch();
const BASE = (process.env.S2_BASE_URL || 'http://127.0.0.1:18899').replace(/\/+$/, '');
await s.goto(BASE + '/?t=' + Date.now());
await sleep(3000);
await s.eval(PROBE);
for (const name of ['00-', '10-']) {
  await s.eval(`performance.clearResourceTimings()`);
  const t0 = await s.eval('performance.now()');
  await s.click(`js:[...document.querySelectorAll('#scripts .script-item')].find(r=>r.dataset.name&&r.dataset.name.startsWith('${name}')).querySelector('.act-run')`);
  await sleep(3000);
  const tl = await s.eval(`performance.getEntriesByType('resource').filter(e=>/\\/api\\//.test(e.name)).map(e=>({u:e.name.replace(location.origin,'').slice(0,40),start:Math.round(e.startTime-${t0}),dur:Math.round(e.duration),wait:Math.round(e.responseStart-e.requestStart),conn:Math.round(e.connectEnd-e.startTime)}))`);
  console.log('==', name); tl.forEach(x => console.log(JSON.stringify(x)));
  for (let i = 0; i < 40 && await s.eval('!!curJob'); i++) await sleep(500);
  await sleep(1000);
}
await s.close();
