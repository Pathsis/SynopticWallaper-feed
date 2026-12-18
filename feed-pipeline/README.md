# SynopticWeather 统一气象数据打包管线（原型）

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
| `gfs` | NOAA GFS 0.25° + GEFS PM2.5（AWS S3） | 每日 4 次（`00Z/06Z/12Z/18Z` 后 3.5–5h） | 先 `HEAD` 探测 `.idx`；版本未变直接跳过；有新起报时一次性打包 `f000..f012` 3-Panel RGB PNG，同时输出兼容旧版的 `gfs_latest.json` |
| `ecmwfTemp` | ECMWF Open Data 0.1° `2t` | 每日 4 次（滞后 6–8h） | 按 `.index` 探测最新 run + 未来 3 个时效，仅 Range 拉取 `2t` 并打包为客户端原生 `ECM1` 二进制（gzip 压缩约 700 KB） |
| `radar` | RainViewer 多普勒雷达 | 约每 10 分钟 1 帧 | 对比 `past[-1].time`；仅拼接新增的观测帧（12 张 512px 瓦片 → 1 张 PNG），客户端只需增量下最新 1 帧 |
| `typhoons` | 中央气象台台风网 | 每 1–3 小时（有台风时 30 分钟） | 对比 JSON 内容哈希，无变化不上传 |

## 客户端如何配合（UnifiedFeedClient）

- 每次同步先请求 `manifest.json`，带 `If-None-Match`；CDN 返回 304 就不用再下载清单。
- 每个图层把清单里的版本/帧名（如 GFS 的 `version#file`）与本地记录比对，未变化不下载数据文件；雷达帧按观测时间复用已缓存的帧，只下载新到的帧。
- 清单的 `nextExpectedAt` 会写入本地（`feed_gfs_next_ms` / `feed_ecmwf_next_ms` / `feed_radar_next_ms`），后台同步据此判断该图层是否该再检查，而不是等固定的冷却时间。
- 若 `manifest.json` 返回 404/403（未部署），或清单里没有某个图层，该图层自动回退到原有的直连抓取（或旧的 `gfs_latest.json` 自定义源）。
