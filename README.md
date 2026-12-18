# SynopticWallaper Feed

Public pipeline repository for the **SynopticWeather / SynopticWallaper** Android live wallpaper.
GitHub Actions pack upstream weather data into an app-ready CDN feed: a `manifest.json` plus
immutable, versioned assets. No server runs; GitHub-hosted runners publish everything to the
`feed-data` branch of this repository (or to Cloudflare R2 when the R2 secrets are configured).

## What is published

| Layer | Upstream | Cadence | Published as |
| :--- | :--- | :--- | :--- |
| `gfs` | NOAA GFS 0.25° + GEFS-Aerosols PM2.5 (AWS Open Data) | 4 cycles/day (00/06/12/18Z) | `gfs/<region>/<cycle>/f{000..012}.png` (3-panel RGB PNG); legacy `gfs_latest.json` mirrors East Asia |
| `ecmwfTemp` | ECMWF Open Data 0.1° 2 m temperature | 4 runs/day | `ecmwf/<region>/<run>/step_XXX.bin.gz` (ECM1 binary, gzip, bounds in header) |
| `radar` | RainViewer Doppler radar (East Asia, zoom 4) — prototype slot | ~10 minutes | `radar/<unix-time>.png` (stitched 2048×1536); `layers.radar.regions[]` reserves per-region source slots (`us` → `noaa-mrms`, `global` → `gfs-refc` planned) while legacy clients read top-level `frames`/`bounds` |
| `typhoons` | CMA typhoon service (`typhoon.nmc.cn`) | 30 min when active, 3 h otherwise | `typhoons/<hash>.json` |

Nothing is re-uploaded when the upstream cycle has not changed: each run first compares with the
existing `manifest.json` and skips layers whose version is unchanged.

## How the Android app consumes it

1. In the app: **设置 → 数据 → 统一气象源镜像地址** (any data source can use it beside
   QWeather observations), and set it to the feed root.

   **GitHub Pages + jsDelivr Gcore (current prototype default):**
   ```
   https://pathsis.github.io/SynopticWallaper-feed
   ```
   The manifest is served by GitHub Pages (cache 10 minutes, rebuilt on every publish). Asset
   URLs inside the manifest are absolute and point at `gcore.jsdelivr.net` (published by the
   workflows via `FEED_ASSET_BASE_URL`), because Pages is slow for multi-hundred-KB files and
   because jsDelivr branch URLs cache mutable files for 12 hours while `cdn.jsdelivr.net` /
   `fastly.jsdelivr.net` currently redirect PNG requests to `raw.githubusercontent.com` (blocked
   in mainland China). Do **not** point the app at `cdn.jsdelivr.net/...@feed-data` for the
   manifest: its 12-hour branch cache plus throttled purge lets a stale manifest reference
   deleted radar/model cycles.

   **Alternative (works in the current network but manifest lags 12 h):**
   `https://gcore.jsdelivr.net/gh/Pathsis/SynopticWallaper-feed@feed-data`

   **GitHub Raw:** `https://raw.githubusercontent.com/Pathsis/SynopticWallaper-feed/feed-data`
   (blocked in mainland China; avoid).

   **Production (recommended before Google Play):** configure the R2/ S3-compatible secrets
   below with a custom CDN domain; then the manifest has a 60 s cache header, assets are
   immutable, and no GitHub Pages/jsDelivr indirection is needed. Any S3-compatible domestic
   object storage (Tencent COS, Aliyun OSS) works with a compatible endpoint.

2. The client fetches `manifest.json` (with `If-None-Match`; 304 means no work), then only the
   layers whose version/frame key changed. The `nextExpectedAt` hints in the manifest tell the
   client when to next check a layer. Deleted cycles/radar frames stay on disk for a grace
   window (`retention.json`, recorded by the packer) so clients holding a cached older manifest
   never get HTTP 404 for assets it still references; a missing frame also makes the client try
   the next-best frame / fall back to another source instead of failing the whole sync.

3. Any missing layer (or a 404 manifest) falls back to the app's original direct fetching path.

## Region-sharded manifests (schemaVersion 2)

The root `manifest.json` is now a small index of downloadable region shards:

```json
{
  "schemaVersion": 2,
  "defaultRegion": "east-asia",
  "regions": {
    "east-asia": { "bounds": {}, "manifest": "regions/east-asia/manifest.json" },
    "north-america": { "bounds": {}, "manifest": "regions/north-america/manifest.json" }
  },
  "layers": { "...": "legacy East Asia mirror for old clients" }
}
```

Each `regions/<region>/manifest.json` carries only that region's layers and asset files. The Android
client picks the shard from the current city coordinates (North America, Europe, Oceania, East Asia),
downloads only that shard, and clears the previous region's cached layers when the user searches or
moves to a city in another region. `north-america` is the first non-East-Asia shard (GFS + ECMWF;
radar slot reserved).

## Publishing modes

- **Zero-config (default):** with no R2 secrets, the workflows squash the whole output into one
  commit and force-push it to the `feed-data` branch of this repository.
- **Cloudflare R2:** add the five repository secrets below and the workflows upload to R2
  instead (versioned assets get `immutable` cache headers, `manifest.json` 60 s):
  `FEED_PUBLIC_BASE_URL`, `R2_ENDPOINT`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`.

Workflows: `.github/workflows/feed-models.yml` (GFS, ECMWF, typhoons; every 30 minutes),
`.github/workflows/feed-radar.yml` (radar; every 15 minutes). Both can be run manually from the
**Actions** tab and accept a `force` toggle.

The packer code and detailed format notes live in [`feed-pipeline/`](feed-pipeline/README.md).
