// 视觉抽检：处理中微光 / 过渡提示 / 成功 / 失败 / 提示 / 未保存标记 / 深色主题
import { launch, PROBE } from './cdp.mjs';
import { setTimeout as sleep } from 'node:timers/promises';
const OUT = 'F:\\VideDev\\s2-uitest\\out-visual';
import { mkdirSync } from 'node:fs'; mkdirSync(OUT, { recursive: true });
const s = await launch();
const BASE = (process.env.S2_BASE_URL || 'http://127.0.0.1:18899').replace(/\/+$/, '');
await s.goto(BASE + '/?t=' + Date.now());
await sleep(3000); await s.eval(PROBE);
const clip = async (name, sel, pad = 60) => {
  const r = await s.eval(`(()=>{const e=${sel.startsWith('js:') ? sel.slice(3) : 'document.querySelector(' + JSON.stringify(sel) + ')'};e.scrollIntoView({block:'center'});const b=e.getBoundingClientRect();return {x:b.left,y:b.top,w:b.width,h:b.height}})()`);
  await sleep(60);
  const r2 = await s.eval(`(()=>{const e=${sel.startsWith('js:') ? sel.slice(3) : 'document.querySelector(' + JSON.stringify(sel) + ')'};const b=e.getBoundingClientRect();return {x:b.left,y:b.top,w:b.width,h:b.height}})()`);
  const shot = await s.send('Page.captureScreenshot', { format: 'png', clip: { x: Math.max(0, r2.x - pad), y: Math.max(0, r2.y - pad), width: r2.w + pad * 2, height: r2.h + pad * 2, scale: 1 } });
  (await import('node:fs')).writeFileSync(`${OUT}\\${name}.png`, Buffer.from(shot.data, 'base64'));
};
const full = async (name) => s.shot(`${OUT}\\${name}.png`);
// 1) 定时开关：处理中（开关微光 + 过渡提示）→ 成功
await s.eval(`document.getElementById('sch-shutdown').value='03:00';document.getElementById('sch-boot').value='03:05'`);
await s.click('js:document.querySelector("#sch-enable").closest("label")');
await sleep(330); await full('1-busy-full');
await clip('1-busy-switch', '#sch-card', 10);
await sleep(2200); await full('2-ok-full');
await s.click('js:document.querySelector("#sch-enable").closest("label")'); await sleep(1500);
// 2) 提示类 / 未保存标记
await s.click('.ovr-seg[data-for=p-ovr] button[aria-pressed=true]'); await sleep(150); await full('3-info-full');
await s.eval(`(()=>{const e=document.getElementById('b-ms');e.value=250;e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
await sleep(200); await clip('4-dirty-beep', '#card-buzzer', 8);
// 3) 失败提示
await s.eval(`document.getElementById('port-v').value='70000'`); await s.click('#port-save'); await sleep(250); await full('5-err-full');
// 4) 深色主题下的成功提示
await s.eval(`S2Theme.set('dark')`); await sleep(300);
await s.click('.ovr-seg[data-for=d-ovr] button[data-v=orange]'); await sleep(120); await full('6-dark-ok');
await s.click('.ovr-seg[data-for=d-ovr] button[data-v=restore]'); await sleep(800);
await s.eval(`S2Theme.set('auto')`);
await s.eval(`(()=>{const e=document.getElementById('b-ms');e.value=savedBeepMs;e.dispatchEvent(new Event('input',{bubbles:true}));})()`);
await s.close();
console.log('done');
