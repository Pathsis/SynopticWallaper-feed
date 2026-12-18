# SynopticWallaper Feed

Public pipeline repository for the **SynopticWeather / SynopticWallaper** Android live wallpaper.
GitHub Actions pack upstream weather data into an app-ready CDN feed: a `manifest.json` plus
immutable, versioned assets. No server runs; GitHub-hosted runners publish everything to the
`feed-data` branch of this repository (or to Cloudflare R2 when the R2 secrets are configured).

## What is published

| Layer | Upstream | Cadence | Published as |
| :--- | :--- | :--- | :--- |
| `gfs` | NOAA GFS 0.25° + GEFS-Aerosols PM2.5 (AWS Open Data) | 4 cycles/day (00/06/12/18Z) | `gfs/<cycle>/f{000..012}.png` (3-panel RGB PNG) + legacy `gfs_latest.json` |
| `ecmwfTemp` | ECMWF Open Data 0.1° 2 m temperature | 4 runs/day | `ecmwf/<run>/step_XXX.bin.gz` (ECM1 binary, gzip) |
| `radar` | RainViewer Doppler radar (East Asia, zoom 4) | ~10 minutes | `radar/<unix-time>.png` (stitched 2048×1536) |
| `typhoons` | CMA typhoon service (`typhoon.nmc.cn`) | 30 min when active, 3 h otherwise | `typhoons/<hash>.json` |

Nothing is re-uploaded when the upstream cycle has not changed: each run first compares with the
existing `manifest.json` and skips layers whose version is unchanged.

## How the Android app consumes it

1. In the app: **设置 → 数据 → 自定义气象源接口**, then set **自定义气象源加速地址** to the feed root.

   **GitHub Raw (first choice while the repository is small):**
   ```
   https://raw.githubusercontent.com/Pathsis/SynopticWallaper-feed/feed-data
   ```
   **jsDelivr CDN:**
   ```
   https://cdn.jsdelivr.net/gh/Pathsis/SynopticWallaper-feed@feed-data
   ```
   (jsDelivr caches branch URLs, so a freshly published `manifest.json` can lag behind a few
   minutes; the app's `If-None-Match` handling still picks changes up once jsDelivr refreshes.)

2. The client fetches `manifest.json` (with `If-None-Match`; 304 means no work), then only the
   layers whose version/frame key changed. The `nextExpectedAt` hints in the manifest tell the
   client when to next check a layer.

3. Any missing layer (or a 404 manifest) falls back to the app's original direct fetching path.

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
