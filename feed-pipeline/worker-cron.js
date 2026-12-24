// Cloudflare Worker cron dispatcher for the SynopticWallpaper feed workflows.
// Deployed as Worker `synoptic-feed-cron` (account <CLOUDFLARE_ACCOUNT_ID>).
// Cron `*/5 * * * *`: dispatch radar every 5 min, models every 15 min (UTC minute % 15 == 0).
// Secret binding required on the Worker: GITHUB_TOKEN (GitHub token with Actions write on the feed repo).
const FEED_REPO = "Pathsis/SynopticWallpaper-feed";

async function dispatchWorkflow(env, workflow, inputs) {
  if (!env.GITHUB_TOKEN) {
    console.error("GITHUB_TOKEN secret binding is missing");
    return;
  }
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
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
      if (response.ok) return true;
      const text = await response.text().catch(() => "");
      console.error(`${workflow} dispatch failed (${response.status}): ${text.slice(0, 200)}`);
    } catch (error) {
      console.error(`${workflow} dispatch error: ${error?.message || error}`);
    }
  }
  return false;
}

export default {
  async scheduled(event, env, ctx) {
    const now = new Date(event.scheduledTime || Date.now());
    const minute = now.getUTCMinutes();
    const jobs = [
      dispatchWorkflow(env, "feed-radar.yml", { force: "false" }),
    ];
    if (minute % 15 === 0) {
      const fullHour = minute % 60 === 0;
      // At :00 include the slower GFS/ECMWF layers in one workflow; other quarter-hours only
      // dispatch the fast HRRR/typhoon layers so a single models run never doubles up in the queue.
      jobs.push(
        dispatchWorkflow(env, "feed-models.yml", {
          layers: fullHour ? "gfs,ecmwf,ecmwfmodel,hrrr,typhoons" : "hrrr,typhoons",
          regions: "east-asia,north-america,europe,oceania,southeast-asia,mediterranean,central-asia",
          force: "false",
        })
      );
    }
    ctx.waitUntil(Promise.allSettled(jobs));
  },

  async fetch() {
    return new Response("synoptic feed cron worker\n", {
      status: 200,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  },
};
