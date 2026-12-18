import { launch, PROBE, SUMMARY } from './cdp.mjs';
import { setTimeout as sleep } from 'node:timers/promises';
import { writeFileSync, mkdirSync } from 'node:fs';

const BASE = (process.env.S2_BASE_URL || process.argv[2] || 'http://127.0.0.1:18899').replace(/\/+$/, '');
const OUT = process.argv[3] || 'F:\\VideDev\\s2-uitest\\out-baseline';
mkdirSync(OUT, { recursive: true });
const s = await launch({ headless: true });
await s.goto(BASE + '/');
await sleep(2500);
console.log('probe', await s.eval(PROBE));
await s.shot(OUT + '\\00-load.png');

const results = [];
async function step(name, sel, waitMs = 2500, opt = {}) {
  try {
    await s.click(sel, opt);
  } catch (e) { results.push({ name, error: String(e.message) }); console.log('✗', name, e.message); return; }
  await sleep(waitMs);
  const r = await s.eval(SUMMARY);
  r.name = name;
  results.push(r);
  console.log(`• ${name}: first=${r.firstFeedback}ms toasts=${JSON.stringify(r.toasts.map(t => t.t + 'ms ' + t.cls + ' ' + t.txt))} fetch=${JSON.stringify(r.fetch.map(f => f.url.split('?')[0] + ' ' + f.t + '+' + f.dur + 'ms'))}`);
}

await step('模式-硬件控制', '#mode-seg button[data-mode=ops]', 800);
await s.shot(OUT + '\\01-ops.png');
await step('电源灯-自动', '.ovr-seg[data-for=p-ovr] button[data-v=auto]');
await step('电源灯-系统', '.ovr-seg[data-for=p-ovr] button[data-v=restore]');
await step('硬盘灯-休眠', '.ovr-seg[data-for=d-ovr] button[data-v=orange]');
await step('硬盘灯-系统', '.ovr-seg[data-for=d-ovr] button[data-v=restore]');
await step('风扇-性能', '#ov-fan-mode button[data-profile=performance]');
await step('风扇-静音', '#ov-fan-mode button[data-profile=quiet]');
await step('蜂鸣器-试听', '#b-test', 3000);
await step('蜂鸣器-滑块自动保存', '#b-ms');
await step('开关机提示音开关', '#b-enable', 2500);
await step('开关机提示音开关(还原)', '#b-enable', 2500);
await step('服务状态展开', '#svc-hd', 800);
await step('主题切换', '#btn-theme', 800);
await step('主题切换(还原)', '#btn-theme', 800);
await step('执行日志-历史', '#term-tabs button[data-tab=history]', 800);
await step('执行日志-实时', '#term-tabs button[data-tab=live]', 800);
await step('回收站展开', '#trash-hd', 1500);
await step('清空窗口', '#term-clear', 800);
await step('权限徽标按钮', '#s2auth-b', 1000);
await s.shot(OUT + '\\02-after.png');

writeFileSync(OUT + '\\results.json', JSON.stringify({ results, errors: s.errors, consoleErr: s.consoleErr }, null, 1));
console.log('page errors:', s.errors, s.consoleErr);
await s.close();
