// Cloudflare Worker cron dispatcher for the SynopticWeather feed workflows.
// Deployed as Worker `synoptic-feed-cron` (account 33c419b7cccaf4c20e6cbccdd5fa6314).
// Cron `*/5 * * * *`: dispatch radar every 5 min, models every 15 min (UTC minute % 15 == 0).
// Secret binding required on the Worker: GITHUB_TOKEN (GitHub token with Actions write on the feed repo).
const FEED_REPO = "Pathsis/SynopticWallaper-feed";

async function dispatchWorkflow(env, workflow, inputs) {
  if (!env.GITHUB_TOKEN) {
    console.error("GITHUB_TOKEN secret binding is missing");
    return;
  }
  for (let attempt = 0; attempt < 2; attempt++) {
    const response = await fetch(
      `https://api.github.com/repos/${FEED_REPO}/actions/workflows/${workflow}/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GITHUB_TOKEN}`,
          Accept: "application/vnd.github+json",
          "User-Agent": "synoptic-feed-cron-worker",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: "main", inputs }),
      }
    );
    if (response.ok) return;
    const text = await response.text().catch(() => "");
    console.error(`${workflow} dispatch failed (${response.status}): ${text.slice(0, 200)}`);
  }
}

export default {
  async scheduled(event, env, ctx) {
    const now = new Date(event.scheduledTime || Date.now());
    const minute = now.getUTCMinutes();
    const jobs = [
      dispatchWorkflow(env, "feed-radar.yml", { force: "false" }),
    ];
    if (minute % 15 === 0) {
      // Fast model layers every 15 minutes (HRRR hourly; typhoons only East Asia).
      jobs.push(
        dispatchWorkflow(env, "feed-models.yml", {
          layers: "hrrr,typhoons",
          regions: "east-asia,north-america,europe,oceania",
          force: "false",
        })
      );
    }
    if (minute % 60 === 0) {
      // GFS/ECMWF only cycle every 6 hours; probe once per hour to avoid upstream 503 storms.
      jobs.push(
        dispatchWorkflow(env, "feed-models.yml", {
          layers: "gfs,ecmwf,ecmwfmodel",
          regions: "east-asia,north-america,europe,oceania",
          force: "false",
        })
      );
    }
    ctx.waitUntil(Promise.all(jobs));
  },

  async fetch() {
    return new Response("synoptic feed cron worker\n", {
      status: 200,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  },
};
