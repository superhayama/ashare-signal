// A股信号触发器 + 云端健康检查
// Cloudflare Worker 当闹钟，GitHub Actions 当工人
//
// cron: 北京时间 14:25 / 14:30 / 14:35（UTC 06:25 / 06:30 / 06:35），周一到周五
//
// 职责：
//   1. 每天 14:25 先检查「上一个工作日」的运行结果，失败/缺失则推微信告警
//   2. 再检查今天是否已有运行，没有则触发 GitHub Actions
//
// 环境变量（secrets）：
//   GH_TOKEN   GitHub PAT（workflow 权限）
//   PUSHPLUS   PushPlus token（告警用）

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

async function push(env, text) {
  if (!env.PUSHPLUS) return 'no-token';
  try {
    const r = await fetch('https://www.pushplus.plus/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        token: env.PUSHPLUS,
        title: 'A股云端告警',
        content: text,
        template: 'txt',
      }),
    });
    return `${r.status}`;
  } catch (e) {
    return 'push-fail:' + e.message;
  }
}

async function fetchRuns(env, n = 30) {
  const r = await fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?per_page=${n}`,
    { headers: ghHeaders(env) });
  if (!r.ok) return null;
  return await r.json();
}

// 北京时间今天的 YYYY-MM-DD
function cnDate(offsetDays = 0) {
  const t = Date.now() + 8 * 3600 * 1000 + offsetDays * 86400 * 1000;
  return new Date(t).toISOString().slice(0, 10);
}

// 把 UTC 时间戳转成北京时间的 "HH:MM"
function cnHM(iso) {
  const t = new Date(iso).getTime() + 8 * 3600 * 1000;
  return new Date(t).toISOString().slice(11, 16);
}

// 正式窗口开始（北京时间）。早于这个时间的运行视为盘中测试，不算数。
const WINDOW_START = '14:20';

// 上一个工作日（跳过周末）
function prevWorkday() {
  for (let i = 1; i <= 5; i++) {
    const d = cnDate(-i);
    const wd = new Date(d + 'T00:00:00Z').getUTCDay(); // 0=Sun
    if (wd !== 0 && wd !== 6) return d;
  }
  return null;
}

async function healthCheck(env) {
  const prev = prevWorkday();
  if (!prev) return `[健康检查] 找不到上一工作日`;
  const j = await fetchRuns(env);
  if (!j) return `[健康检查] 查不到运行记录（API 异常）`;

  // GitHub 的 created_at 是 UTC；北京时间 14:25 = UTC 06:25 同一天，
  // 所以北京日期 == UTC 日期，可以直接比
  const runs = (j.workflow_runs || []).filter(x => x.created_at.startsWith(prev));

  if (runs.length === 0) {
    await push(env,
      `【A股云端告警】\n\n` +
      `上一个工作日 ${prev} 没有任何运行记录。\n\n` +
      `可能原因：\n` +
      `· Worker 触发失败\n` +
      `· 该日为节假日\n` +
      `· GitHub Actions 被禁用\n\n` +
      `检查：https://github.com/${REPO}/actions`);
    return `[健康检查] ${prev} 无运行记录，已告警`;
  }

  const ok = runs.some(x => x.conclusion === 'success');
  if (!ok) {
    const s = runs.map(x => `#${x.run_number} ${x.status}/${x.conclusion}`).join('，');
    await push(env,
      `【A股云端告警】\n\n` +
      `上一个工作日 ${prev} 全部运行失败。\n\n` +
      `记录：${s}\n\n` +
      `日志：https://github.com/${REPO}/actions`);
    return `[健康检查] ${prev} 失败（${s}），已告警`;
  }

  return `[健康检查] ${prev} 正常（${runs.length} 次运行，至少一次成功）`;
}

async function hasRunToday(env) {
  const j = await fetchRuns(env);
  if (!j) return { ok: false, reason: 'api异常' };
  const today = cnDate(0);
  // 只认「正式窗口开始之后」的运行。
  // 盘中手动触发的测试运行（如 09:48）不算，否则会误判成今天已经跑过，
  // 导致 14:25 不触发，14:41 拿不到正式信号。
  const hit = (j.workflow_runs || []).find(x => {
    if (!x.created_at.startsWith(today)) return false;
    if (cnHM(x.created_at) < WINDOW_START) return false;
    return x.status === 'in_progress' || x.status === 'queued' ||
      (x.status === 'completed' && x.conclusion === 'success');
  });
  const skipped = (j.workflow_runs || [])
    .filter(x => x.created_at.startsWith(today) && cnHM(x.created_at) < WINDOW_START).length;
  return {
    ok: !!hit,
    reason: hit ? `${hit.status}/${hit.conclusion} #${hit.run_number}`
      : (skipped ? `无窗口内运行（已忽略 ${skipped} 次盘中测试）` : 'none'),
  };
}

async function trigger(env) {
  const r = await fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
    { method: 'POST', headers: ghHeaders(env), body: JSON.stringify({ ref: 'master' }) });
  return `trigger ${r.status} ${(await r.text()).slice(0, 100)}`;
}

async function run(env, doHealth) {
  const now = new Date();
  const cn = new Date(now.getTime() + 8 * 3600 * 1000);
  const dow = cn.getUTCDay();
  const ts = cn.toISOString().slice(0, 19).replace('T', ' ');
  const min = cn.getUTCMinutes();

  if (dow === 0 || dow === 6) return `[${ts}] 周末，跳过`;

  const lines = [];

  // 健康检查只在定时触发、且是当天第一次（:25 那一批）时做。
  // 手动 fetch 调用不做，避免每次点一下都推一条告警。
  if (doHealth && min >= 25 && min < 30) {
    lines.push(await healthCheck(env));
  }

  const h = await hasRunToday(env);
  if (h.ok) {
    lines.push(`[${ts}] 今天已有任务 ${h.reason}，跳过触发`);
  } else {
    lines.push(`[${ts}] 今日无任务（${h.reason}）-> ${await trigger(env)}`);
  }

  return lines.join('\n');
}

export default {
  async scheduled(event, env, ctx) {
    console.log(await run(env, true));
  },
  async fetch(request, env) {
    let out;
    try {
      const u = new URL(request.url);
      if (u.searchParams.get('health') === '1') {
        out = await healthCheck(env);
      } else {
        out = await run(env, false);
      }
    } catch (e) {
      out = 'error: ' + e.message;
    }
    return new Response(out, { headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
  },
};
