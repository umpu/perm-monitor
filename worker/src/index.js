const REPO = "umpu/perm-monitor";
const WORKFLOW = "monitor.yml";
const REF = "main";
const API = `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;

async function dispatch(env) {
  if (!env.GH_TOKEN) {
    console.error("GH_TOKEN is not configured");
    return;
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
      body: JSON.stringify({ ref: REF }),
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

  console.log(`dispatch ok: ${resp.status}`);
}

export default {
  async scheduled(_controller, env, ctx) {
    ctx.waitUntil(dispatch(env));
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
