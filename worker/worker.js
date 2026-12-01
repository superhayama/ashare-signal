// A股信号触发器
// Cloudflare Worker 当闹钟，GitHub Actions 当工人
//
// cron: 北京时间 14:25 / 14:30 / 14:35（UTC 06:25 / 06:30 / 06:35），周一到周五
// 每次检查当天是否已有成功或进行中的运行，没有才触发，避免重复 job

const REPO = 'superhayama/ashare-signal';
const WORKFLOW = 'signal.yml';

function ghHeaders(env) {
  return {
    'Authorization': `Bearer ${env.GH_TOKEN}`,
    'Accept': 'application/vnd.github+json',
    'User-Agent': 'ashare-alert-worker',
    'Content-Type': 'application/json',
  };
}

async function hasRunToday(env) {
  try {
    const r = await fetch(
      `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?per_page=10`,
      { headers: ghHeaders(env) });
    if (!r.ok) return { ok: false, reason: `api ${r.status}` };
    const j = await r.json();
    const today = new Date().toISOString().slice(0, 10);
    const hit = (j.workflow_runs || []).find(x =>
      x.created_at.startsWith(today) &&
      (x.status === 'in_progress' || x.status === 'queued' ||
        (x.status === 'completed' && x.conclusion === 'success')));
    return { ok: !!hit, reason: hit ? `${hit.status}/${hit.conclusion} #${hit.run_number}` : 'none' };
  } catch (e) {
    return { ok: false, reason: 'fetch ' + e.message };
  }
}

async function trigger(env) {
  const r = await fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
    { method: 'POST', headers: ghHeaders(env), body: JSON.stringify({ ref: 'master' }) });
  const body = (await r.text()).slice(0, 150);
  return `trigger ${r.status} ${body}`;
}

async function run(env) {
  const now = new Date();
  const cn = new Date(now.getTime() + 8 * 3600 * 1000);
  const hhmm = cn.toISOString().slice(11, 16);
  const dow = cn.getUTCDay();          // 0=Sun
  const ts = cn.toISOString().slice(0, 19).replace('T', ' ');

  if (dow === 0 || dow === 6) return `[${ts}] 周末，跳过`;

  const h = await hasRunToday(env);
  if (h.ok) return `[${ts}] 今天已有任务 ${h.reason}，跳过`;

  const t = await trigger(env);
  return `[${ts}] 今日无任务 -> ${t}`;
}

export default {
  async scheduled(event, env, ctx) {
    const out = await run(env);
    console.log(out);
  },
  async fetch(request, env) {
    const out = await run(env);
    return new Response(out, {
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    });
  },
};
