const REPO = "umpu/perm-monitor";
const WORKFLOW = "monitor.yml";
const REF = "main";
const API = `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;

// Cloudflare отдаёт в controller.cron ту самую строку, что стоит в wrangler.toml,
// посимвольно, без нормализации. Быстрым считаем только пятиминутный проход,
// а всё остальное — суточным полным. Так опечатка в дашборде (лишний пробел
// или 0 12 3 * * *) не приводит к тихой потере ежедневного прохода.
const QUICK_CRON = "*/5 * * * *";

async function dispatch(env, pass) {
  if (!env.GH_TOKEN) {
    console.error("GH_TOKEN is not configured");
    return;
  }

  // pass=full запускает полный проход по API, иначе workflow берёт --quick.
  const body = { ref: REF };
  if (pass) {
    body.inputs = { pass };
  }

  let resp;
  try {
    resp = await fetch(API, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GH_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "perm-monitor-cron-worker",
        "Content-Type": "application/json",
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(10000),
    });
  } catch (err) {
    console.error(`dispatch request failed: ${err?.message ?? "unknown error"}`);
    return;
  }

  if (!resp.ok) {
    const body = await resp.text();
    console.error(`dispatch rejected: ${resp.status} ${body.slice(0, 300)}`);
    return;
  }

  console.log(`dispatch ok: ${resp.status} pass=${pass ?? "quick"}`);
}

export default {
  async scheduled(controller, env, ctx) {
    const pass = controller.cron === QUICK_CRON ? "quick" : "full";
    if (controller.cron !== QUICK_CRON && controller.cron !== "12 3 * * *") {
      console.warn(`неизвестный cron ${JSON.stringify(controller.cron)} — считаю его суточным полным`);
    }
    ctx.waitUntil(dispatch(env, pass));
  },

  async fetch(request, env) {
    if (request.method !== "GET") {
      return new Response("method not allowed\n", { status: 405 });
    }
    const configured = Boolean(env.GH_TOKEN);
    return new Response(
      `perm-monitor cron worker: ${configured ? "configured" : "GH_TOKEN missing"}\n`,
      { status: 200, headers: { "content-type": "text/plain; charset=utf-8" } },
    );
  },
};
