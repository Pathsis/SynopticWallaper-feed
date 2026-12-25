# SynopticWallpaper 统一气象数据打包管线

> **当前生产配置（必须保留，供后续维护者/AI 了解）**
>
> - 版本化 API 网关：`https://api.synoptic.pathos.page/v1`（旧版完整 feed，包含 RainViewer `radar` 层，增强开启时客户端使用）与 `/v2`（从 manifest 去掉 RainViewer、屏蔽其雷达资产，增强关闭时客户端使用）；Worker `synoptic-api` 通过 `FEED_BUCKET` 读取私有 R2，所有 feed 路由要求 `Authorization: Bearer <FEED_API_TOKEN>`（仅 `health`/`app/config` 公开）；Worker secret `FEED_API_TOKEN` 与应用 `local.properties` `feed.apiToken` 对应；部署见 `feed-pipeline/wrangler.toml`
> - 公开法律页面：`https://synoptic.pathos.page/privacy`、`https://synoptic.pathos.page/terms`（Cloudflare Worker `synoptic-legal`，源码 `legal-worker.js`，配置 `wrangler.legal.toml`，自定义域 `synoptic.pathos.page`；部署：`wrangler deploy -c wrangler.legal.toml`）
> - 生产 Feed API 根地址：`https://api.synoptic.pathos.page`（`/v1`、`/v2`）；`feed.pathos.page` 公共 R2 域名已关闭，不再作为客户端回退
> - Cloudflare Account ID：`<CLOUDFLARE_ACCOUNT_ID>`
> - R2 Bucket：`synopticwallaper-feed`（WNAM，私有；自定义域 `feed.pathos.page` 已移除，仅 Worker `FEED_BUCKET` 绑定访问）
> - R2 S3 Endpoint：`https://<CLOUDFLARE_ACCOUNT_ID>.r2.cloudflarestorage.com`
> - R2 API Token 名称：`synopticwallaper-feed-upload`（Account API Token，权限仅 `对象读和写` + 绑定该 bucket）
> - 密钥只保存在 `Pathsis/SynopticWallpaper-feed` 的 GitHub Actions Secrets：`FEED_PUBLIC_BASE_URL`、`R2_ENDPOINT`、`R2_BUCKET`、`R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY`；**不要把密钥写进仓库**
> - 当前生产模式：`R2_BUCKET` 存在 → 两个 workflow 不上传 `feed-data` 分支，直接上传 R2；manifest/资产用相对路径，客户端以 `https://api.synoptic.pathos.page/v1` 或 `/v2` 为根解析；`FeedConfig` 已去掉公共回退
> - 区域：`east-asia`、`north-america`、`europe`、`oceania`、`southeast-asia`、`mediterranean`、`central-asia`；图层：`gfs`、`fronts`、`ecmwfTemp`、`ecmwfModel`、`hrrr`、`radar`、`radarUs`、`radarEu`、`typhoons`
> - 方向不变量：所有 3-panel 模型 PNG 与雷达 PNG 都是北在上（row 0 = 北）；HRRR/DWD 采样后需 `[::-1, :]` 翻转；大洋洲西槽位南界 `-55.776573`
> - 2026-12-24 已实测：未带 token 请求 API 返回 401；带 token 的 `/v1`、`/v2` manifest 与资产返回 200（V2 屏蔽 RainViewer 雷达）；App 1.12.109+ 仅走 API 网关



本目录包含一套面向 **GitHub Actions + CDN** 的统一气象数据探测与打包原型，输出与 Android 客户端 `WeatherField`、`EcmwfTemperature`、`WeatherRepository`、`TyphoonTrackRepository` 完全字节兼容的数据包与 `manifest.json`。

## 两种发布模式（自动切换）

### 模式 A：零配置原型模式（默认开箱即用，无需任何 Secrets）
未配置 R2 Secrets 时，两个 GitHub Actions 工作流会自动将最新产物压缩成单提交（不会膨胀仓库历史），推送到 `feed-data` 分支，并自动清理过期周期文件。

工作流首次运行完成后，在 Android 应用 **设置 → 数据 → 自定义气象源地址** 中填入 `feed-data` 分支对应的 jsDelivr CDN 或 GitHub Raw 根地址即可立即联调。

### 模式 B：Cloudflare R2 商业化模式（配置 Secrets 后自动切换）
在仓库 **Settings → Secrets and variables → Actions** 中添加以下 5 个 Secrets 后，工作流会自动停止推送 `feed-data` 分支，改为直接上传到 R2（版本文件带 `immutable` 缓存头，`manifest.json` 缓存 60 秒）：

- `FEED_PUBLIC_BASE_URL`：你的 CDN 公网根地址
- `R2_ENDPOINT`：Cloudflare R2 S3 API 地址
- `R2_BUCKET`：存储桶名称
- `R2_ACCESS_KEY_ID`：R2 API Token 的 Access Key ID
- `R2_SECRET_ACCESS_KEY`：R2 API Token 的 Secret Access Key

## 工作机制（无新数据不打包）

| 图层 | 上游源 | 更新节奏 | 探测与打包逻辑 |
| :--- | :--- | :--- | :--- |
| `gfs` | NOAA GFS 0.25° + GEFS PM2.5（AWS S3） | 每日 4 次（`00Z/06Z/12Z/18Z` 后 3.5–5h） | 按区域裁剪（东亚 / 北美）并写入 `gfs/<region>/<cycle>/`；先 `HEAD` 探测 `.idx`，有新起报时打包 `f000..f012` 3-Panel RGB PNG；`gfs_latest.json` 保留为东亚旧客户端兼容 |
| `ecmwfTemp` | ECMWF Open Data 0.1° `2t` | 每日 4 次（滞后 6–8h） | 按区域裁剪并写入 `ecmwf/<region>/<run>/`，仅 Range 拉取 `2t` 打包为 `ECM1`（文件头写入该区域 bounds） |
| `radar` | RainViewer 多普勒雷达（按区域多槽位：东亚 z4 4×3 瓦片 2048×1536；东南亚 z5 高清槽位：西槽 4×4 瓦片 2048×2048、东槽 1×4 瓦片 512×2048；北美/欧洲/大洋洲 z5） | 约每 10 分钟 | 对比 `past[-1].time`，拼接新增帧；`layers.radar.regions[]` 含 `id/source/bounds/frames/nextExpectedAt` |
| `radarUs` | NOAA MRMS CONUS 组合反射率 | 约 4–6 分钟 | `radar/north-america-us/<ts>.png`，北在上 RGBA PNG |
| `radarEu` | DWD RADOLAN WN 中欧雷达 | 约 5 分钟 | `radar/europe-dwd/<ts>.png`，北在上 RGBA PNG（`pack_dwd_rv_frame_png` 末尾翻转） |
| `ecmwfModel` | ECMWF Open Data 0.1° 全要素（2t/msl/10u/10v/tprate） | 每日 4 次 | `ecmwf/<region>/<run>/step_XXX.field.png` 3-panel PNG |
| `hrrr` | NOAA HRRR 3 km CONUS 全要素 | 每小时 | `hrrr/<run>/f{000..002}.png`，采样南→北后翻转输出北在上 |
| `fronts` | NOAA GFS 0.5°，850 hPa 温湿风 + 6 小时降水 | 随 GFS 周期，仅 `east-asia`、5 月 1 日至 7 月 20 日 | 对比 GFS 周期；静止锋折线直接写在区域清单里，没有单独文件；出季后清空一次。识别方法与验证见 `stationary_fronts.py` |
| `typhoons` | 中央气象台台风网 | 每 1–3 小时（有台风时 30 分钟） | 对比 JSON 内容哈希；路径为 `typhoons/<YYYYMMDD>/<hash>.json`，同一天内容不变不上传，跨 UTC 日自动重传到新路径，避免被 R2 3 天生命周期删除 |

## 客户端如何配合（UnifiedFeedClient）

- 每次同步先请求 `manifest.json`，带 `If-None-Match`；CDN 返回 304 就不用再下载清单。
- 每个图层把清单里的版本/帧名（如 GFS 的 `version#file`）与本地记录比对，未变化不下载数据文件；雷达帧按观测时间复用已缓存的帧，只下载新到的帧。
- 清单的 `nextExpectedAt` 会写入本地（`feed_gfs_next_ms` / `feed_ecmwf_next_ms` / `feed_radar_next_ms`），后台同步据此判断该图层是否该再检查，而不是等固定的冷却时间。
- 若 `manifest.json` 返回 404/403（未部署），或清单里没有某个图层，该图层自动回退到原有的直连抓取（或旧的 `gfs_latest.json` 自定义源）。


## 区域分片

根 `manifest.json` 仅索引 `regions/<region>/manifest.json`；各区域分片只包含本区域图层元数据与资产。当前支持 `east-asia`、`north-america`、`europe`、`oceania`、`southeast-asia`、`mediterranean`、`central-asia` 七个分片，可通过 `--regions east-asia,north-america,europe,oceania,southeast-asia,mediterranean,central-asia` 选择打包区域。南亚是客户端取景子区，复用 `east-asia` 分片；东南亚有独立 `southeast-asia` 分片（`88–146°E, 30°S–26°N`）；地中海分片数据范围 `20°W–50°E, 5–60°N`（取景范围 `12°W–42°E, 22–46°N`），覆盖赤道以南的印度尼西亚等岛屿。

### Scheduler and retention (Cloudflare)

- **Worker cron dispatcher:** `synoptic-feed-cron` (code: `feed-pipeline/worker-cron.js`, deployed URL
  `https://synoptic-feed-cron.<workers-subdomain>.workers.dev`). Cron trigger `*/5 * * * *` UTC:
  - every 5 min: `feed-radar.yml`
  - every 15 min (`minute % 15 == 0`): `feed-models.yml`; at `:00` one combined run includes
    `gfs,ecmwf,ecmwfmodel,hrrr,typhoons`, at `:15/:30/:45` only fast `hrrr,typhoons`
  Native GitHub `schedule` triggers were removed from both workflows to avoid duplicate dispatches.
  Each workflow uses its own concurrency group (`synoptic-feed-${{ github.workflow }}`); radar and
  model runs can overlap and merge layer updates via R2 conditional `If-Match`, while repeat runs
  of the same workflow serialize. The radar pack step has a 7-minute hard timeout (job 10 min) and
  `pack_feed.py` stops RainViewer tile stitching after a 240 s budget, keeping existing frames so
  a slow/rate-limited tile CDN cannot turn the run red; logs run unbuffered. The models pack step
  has a 6-minute hard timeout; ECMWF probes are cached per process and retries bounded (max 2 attempts, 20 s
  timeout) so an upstream 503 storm cannot block radar for many minutes. The Worker secret binding
  `GITHUB_TOKEN` should be a fine-grained token limited to `Pathsis/SynopticWallpaper-feed` with
  Actions read/write (never commit the value).
- **R2 lifecycle rule:** `expire-feed-assets-3d` deletes all bucket objects older than **3 days**
  (and keeps `Default Multipart Abort Rule`). Current manifests/assets are refreshed much faster
  than 3 days, and the typhoon asset rotates to a new UTC-dated path daily, so this bounds storage
  while preserving cached-manifest grace periods.
- **Failure reporting:** `pack_feed.py` records layer exceptions; only when all attempted layers
  fail does `main()` exit non-zero and turn the workflow red. Partial failures still upload the
  successful layers, emit a GitHub `::warning` annotation and exit 0.
