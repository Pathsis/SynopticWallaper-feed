#!/usr/bin/env python3
"""
SynopticWallpaper Unified Feed Packager (GitHub Actions + R2/S3/Static CDN Prototype)

Probes upstream weather sources (NOAA GFS 0.25° + GEFS PM2.5, ECMWF 0.1° 2m temp,
RainViewer Doppler radar, CMA active typhoons), skips any layer whose upstream data
has not changed since the last published manifest, and emits byte-compatible assets
for the SynopticWallpaper Android client alongside a unified `manifest.json`.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import gzip
import hashlib
import io
import json
import math
import os
import re
import struct
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image

import stationary_fronts

try:
    import eccodes
except ImportError:
    eccodes = None

try:
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ClientError as BotoClientError
except ImportError:
    boto3 = None
    BotoConfig = None
    BotoClientError = Exception

# Legacy East Asia domain kept as the default region for old clients and direct fetchers.
LON_MIN = 45.0
LON_MAX = 152.0
LAT_MIN = 0.0
LAT_MAX = 62.0

REGIONS: dict[str, dict[str, Any]] = {
    "east-asia": {
        "id": "east-asia",
        "label": "East Asia",
        "bounds": {"lonMin": LON_MIN, "lonMax": LON_MAX, "latMin": LAT_MIN, "latMax": LAT_MAX},
    },
    "north-america": {
        "id": "north-america",
        "label": "North America",
        # Covers Canada, the contiguous US, Mexico and the Caribbean at the same 0.25° GFS grid.
        "bounds": {"lonMin": -170.0, "lonMax": -50.0, "latMin": 5.0, "latMax": 75.0},
    },
    "europe": {
        "id": "europe",
        "label": "Europe",
        "bounds": {"lonMin": -15.0, "lonMax": 45.0, "latMin": 30.0, "latMax": 72.0},
    },
    "oceania": {
        "id": "oceania",
        "label": "Oceania",
        "bounds": {"lonMin": 105.0, "lonMax": 180.0, "latMin": -50.0, "latMax": 0.0},
    },
    "southeast-asia": {
        "id": "southeast-asia",
        "label": "Southeast Asia",
        # Indochina, Malay Archipelago, Philippines and enough sea margin for portrait framing
        # (including Indonesia south of the equator).
        "bounds": {"lonMin": 88.0, "lonMax": 146.0, "latMin": -30.0, "latMax": 26.0},
    },
    "mediterranean": {
        "id": "mediterranean",
        "label": "Mediterranean",
        # The land framing region is 12W-42E / 22-46N, but the data shard extends well beyond
        # it (to 20W-50E / 5-60N) so a portrait wallpaper frame never clamps/paints edge-row
        # vertical streaks above 46N or below 22N.
        "bounds": {"lonMin": -20.0, "lonMax": 50.0, "latMin": 5.0, "latMax": 60.0},
    },
    "central-asia": {
        "id": "central-asia",
        "label": "Central Asia",
        # Framing is ~45-100E / 32-58N; the shard has generous portrait-frame margins.
        "bounds": {"lonMin": 35.0, "lonMax": 105.0, "latMin": 12.0, "latMax": 68.0},
    },
}
# Production deployment configuration (see README.md / feed-pipeline/README.md).
# Secrets are supplied only by GitHub Actions repository secrets; never put secret keys here.
PRODUCTION_FEED_PUBLIC_URL = "https://feed.pathos.page"
PRODUCTION_R2_BUCKET = "synopticwallaper-feed"
# Required GitHub Actions secrets on Pathsis/SynopticWallpaper-feed:
# FEED_PUBLIC_BASE_URL, R2_ENDPOINT, R2_BUCKET, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY

DEFAULT_REGION = "east-asia"

# RainViewer Web-Mercator tile grids stitched per region (512 px tiles).
RADAR_REGIONS: dict[str, list[dict[str, Any]]] = {
    "east-asia": [
        {
            # z=4, x=11..14, y=5..7: East Asia/South Asia/Southeast Asia at 2048x1536 px.
            # The client downsamples radar to ~1024px, so z5 added 4x server traffic without
            # visible benefit; other regions retain z5 because they already used z5 slots.
            "id": "east-asia",
            "bounds": {"lonMin": 67.5, "lonMax": 157.5, "latMin": 0.0, "latMax": 55.7765736},
            "zoom": 4, "xMin": 11, "xMax": 14, "yMin": 5, "yMax": 7,
        }
    ],
    "north-america": [
        {
            # z=5, x=6..10, y=10..14: eastern US/Canada around NYC at 2560x2560 px.
            "id": "north-america-east",
            "bounds": {"lonMin": -112.5, "lonMax": -56.25, "latMin": 11.178402, "latMax": 55.776573},
            "zoom": 5, "xMin": 6, "xMax": 10, "yMin": 10, "yMax": 14,
        },
        {
            # z=5, x=3..7, y=10..14: western US/Canada at 2560x2560 px.
            "id": "north-america-west",
            "bounds": {"lonMin": -146.25, "lonMax": -90.0, "latMin": 11.178402, "latMax": 55.776573},
            "zoom": 5, "xMin": 3, "xMax": 7, "yMin": 10, "yMax": 14,
        },
        {
            # z=3, x=0..2, y=1..2: Alaska, northern Canada and Greenland at 1536x1024.
            # assetVersion v2 busts the 7-day immutable CDN cache of the old y=0..1 empty frames.
            "id": "north-america-north",
            "assetVersion": "v2",
            "bounds": {"lonMin": -180.0, "lonMax": -45.0, "latMin": 40.979898, "latMax": 79.171335},
            "zoom": 3, "xMin": 0, "xMax": 2, "yMin": 1, "yMax": 2,
        },
    ],
    "europe": [
        {
            # z=5, x=14..17, y=8..13: western Europe (UK, France, Iberia, Italy) at 2048x3072 px.
            "id": "europe-west",
            "bounds": {"lonMin": -22.5, "lonMax": 22.5, "latMin": 21.943046, "latMax": 66.513260},
            "zoom": 5, "xMin": 14, "xMax": 17, "yMin": 8, "yMax": 13,
        },
        {
            # z=5, x=17..20, y=8..13: central/eastern Europe at 2048x3072 px.
            "id": "europe-east",
            "bounds": {"lonMin": 11.25, "lonMax": 56.25, "latMin": 21.943046, "latMax": 66.513260},
            "zoom": 5, "xMin": 17, "xMax": 20, "yMin": 8, "yMax": 13,
        },
    ],
    "oceania": [
        {
            # z=5, x=26..29, y=16..21: Australia and nearby seas at 2048x3072 px.
            "id": "oceania-west",
            "bounds": {"lonMin": 112.5, "lonMax": 157.5, "latMin": -55.776573, "latMax": 0.0},
            "zoom": 5, "xMin": 26, "xMax": 29, "yMin": 16, "yMax": 21,
        },
        {
            # z=5, x=30..31, y=17..21: New Zealand and South Pacific at 1024x2560 px.
            "id": "oceania-east",
            "bounds": {"lonMin": 157.5, "lonMax": 180.0, "latMin": -55.776573, "latMax": -11.178402},
            "zoom": 5, "xMin": 30, "xMax": 31, "yMin": 17, "yMax": 21,
        },
    ],
    "southeast-asia": [
        {
            # z=5, x=24..27, y=13..16: Indochina, Malaysia/Singapore, Indonesia west/central and the
            # Philippines at 2048x2048 (server resolution ~2.4 km/px; client samples to 1024x1024).
            # Dedicated high-resolution SE Asia slice (~4.9 km/px effective, 2x sharper than old z3).
            "id": "southeast-asia-west",
            "bounds": {"lonMin": 90.0, "lonMax": 135.0, "latMin": -11.178402, "latMax": 31.952162},
            "zoom": 5, "xMin": 24, "xMax": 27, "yMin": 13, "yMax": 16,
        },
        {
            # z=5, x=28, y=13..16: Papua / far-east Indonesia at 512x2048.
            "id": "southeast-asia-east",
            "bounds": {"lonMin": 135.0, "lonMax": 146.25, "latMin": -11.178402, "latMax": 31.952162},
            "zoom": 5, "xMin": 28, "xMax": 28, "yMin": 13, "yMax": 16,
        },
    ],
    "mediterranean": [
        # The Europe z5 slots already cover the whole Mediterranean basin down to 21.94N.
        # Reusing the same slot IDs/paths lets both manifests share the same immutable frames.
        {
            "id": "europe-west",
            "bounds": {"lonMin": -22.5, "lonMax": 22.5, "latMin": 21.943046, "latMax": 66.513260},
            "zoom": 5, "xMin": 14, "xMax": 17, "yMin": 8, "yMax": 13,
        },
        {
            "id": "europe-east",
            "bounds": {"lonMin": 11.25, "lonMax": 56.25, "latMin": 21.943046, "latMax": 66.513260},
            "zoom": 5, "xMin": 17, "xMax": 20, "yMin": 8, "yMax": 13,
        },
    ],
    "central-asia": [
        {
            # z=4, x=10..12, y=5..6: Kazakhstan/Uzbekistan/Kyrgyzstan/Tajikistan,
            # Turkmenistan/Iran, Xinjiang and northern South Asia at 1536x1024.
            "id": "central-asia",
            "bounds": {"lonMin": 45.0, "lonMax": 112.5, "latMin": 21.943046, "latMax": 55.776573},
            "zoom": 4, "xMin": 10, "xMax": 12, "yMin": 5, "yMax": 6,
        }
    ],
}


def region_bounds(region: str) -> dict[str, float]:
    return REGIONS[region]["bounds"]


def region_bounds_tuple(region: str) -> tuple[float, float, float, float]:
    b = region_bounds(region)
    return b["lonMin"], b["lonMax"], b["latMin"], b["latMax"]


def region_manifest_rel(region: str) -> str:
    return f"regions/{region}/manifest.json"

# Exact 3-panel PNG encoding ranges shared with WeatherField.kt
T_MIN, T_MAX = -50.0, 50.0
P_MIN, P_MAX = 900.0, 1080.0
UV_MIN, UV_MAX = -45.0, 45.0
DBZ_MIN, DBZ_MAX = 0.0, 70.0
PRATE_MAX = 50.0
PM25_MAX = 350.0

# Forecast hours packed per GFS cycle (covers 12h so clients stay live between 6h cycles)
GFS_FHRS = [0, 3, 6, 9, 12]

# Upstream endpoints
NOAA_GFS_S3 = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
NOAA_GEFS_S3 = "https://noaa-gefs-pds.s3.amazonaws.com"
ECMWF_CLOUDFRONT = "https://d2zvc0wgha4k2l.cloudfront.net"
ECMWF_S3 = "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com"
RAINVIEWER_META = "https://api.rainviewer.com/public/weather-maps.json"
# Full multi-region RainViewer tile restitch is bounded so a slow/rate-limited public tile
# CDN cannot hold the workflow step past its timeout. When exhausted, incomplete slots keep
# their previously published frames and the next scheduled run retries the new timestamp.
RADAR_STITCH_BUDGET_SECONDS = 240
_RADAR_STITCH_DEADLINE: float | None = None
NMC_TYPHOON_LIST = "https://typhoon.nmc.cn/weatherservice/typhoon/jsons/list_default"
NMC_TYPHOON_VIEW = "https://typhoon.nmc.cn/weatherservice/typhoon/jsons/view_"

ECM1_MAGIC = 0x45434D31  # "ECM1"
ECM1_VERSION = 1

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "SynopticWallpaperFeedPacker/1.0"})


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def http_head_ok(url: str, timeout: int = 10) -> bool:
    try:
        r = SESSION.head(url, timeout=timeout, allow_redirects=True)
        return r.status_code == 200
    except requests.RequestException:
        return False


def http_get_bytes(url: str, byte_range: tuple[int, int | None] | None = None, timeout: int = 30) -> bytes:
    headers: dict[str, str] = {}
    if byte_range is not None:
        start, end = byte_range
        headers["Range"] = f"bytes={start}-{'' if end is None else end}"
    deadline = time.monotonic() + max(1, timeout)
    # Stream with a total wall-clock deadline: requests' read timeout only bounds the gap between
    # bytes, so a server trickling a response (or a stalled proxy) could otherwise hold the
    # workflow step until its hard timeout. Raise the connection timeout slightly so a stalled
    # connect fails before the total budget is gone.
    with SESSION.get(
        url, headers=headers, timeout=(min(8, max(1, timeout)), max(1, timeout)), stream=True
    ) as r:
        if byte_range is not None and r.status_code != 206:
            raise RuntimeError(f"Expected HTTP 206 for ranged GET {url}, got {r.status_code}")
        if byte_range is None and r.status_code != 200:
            raise RuntimeError(f"Expected HTTP 200 for {url}, got {r.status_code}")
        buf = bytearray()
        for chunk in r.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            buf.extend(chunk)
            if time.monotonic() > deadline:
                raise requests.Timeout(f"Timed out reading {url} after {timeout}s")
            if len(buf) > 128 * 1024 * 1024:
                raise RuntimeError(f"Download too large for {url}")
        return bytes(buf)


def r2_configured() -> bool:
    return all(
        os.environ.get(k, "").strip()
        for k in ("R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
    )


def r2_client():
    if boto3 is None:
        raise RuntimeError("boto3 is required for R2 access")
    return boto3.client(
        "s3",
        endpoint_url=os.environ.get("R2_ENDPOINT", "").strip(),
        aws_access_key_id=os.environ.get("R2_ACCESS_KEY_ID", "").strip(),
        aws_secret_access_key=os.environ.get("R2_SECRET_ACCESS_KEY", "").strip(),
        region_name="auto",
        config=BotoConfig(
            signature_version="s3v4",
            connect_timeout=10,
            read_timeout=30,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def r2_conditional_client():
    """boto3 client with per-request custom_headers support (for R2 If-Match/If-None-Match)."""
    client = r2_client()

    def process_custom_arguments(params, context, **kwargs):
        headers = params.pop("custom_headers", None)
        if headers:
            context["custom_headers"] = headers

    def add_custom_headers(params, context, **kwargs):
        headers = context.get("custom_headers")
        if headers:
            params.setdefault("headers", {}).update(headers)

    client.meta.events.register("before-parameter-build.s3.PutObject", process_custom_arguments)
    client.meta.events.register("before-call.s3.PutObject", add_custom_headers)
    return client


def r2_get_json_with_etag(rel_key: str) -> tuple[dict[str, Any] | None, str | None]:
    bucket = os.environ.get("R2_BUCKET", "").strip()
    try:
        response = r2_client().get_object(Bucket=bucket, Key=rel_key)
        raw = response["Body"].read()
        etag = str(response.get("ETag") or "")
        return json.loads(raw.decode("utf-8")), etag or None
    except BotoClientError as exc:
        error = exc.response.get("Error", {}) if hasattr(exc, "response") else {}
        code = str(error.get("Code", ""))
        status = (exc.response.get("ResponseMetadata", {}) if hasattr(exc, "response") else {}).get("HTTPStatusCode")
        if code in ("NoSuchKey", "404", "NotFound") or status == 404:
            return None, None
        raise RuntimeError(f"R2 read failed for {rel_key}: {exc}") from exc
    except Exception as exc:
        raise RuntimeError(f"R2 read failed for {rel_key}: {exc}") from exc


def merge_manifest_for_upload(
    local_manifest: dict[str, Any],
    remote_manifest: dict[str, Any] | None,
    plan: dict[str, Any],
) -> dict[str, Any]:
    """Preserves concurrent layer updates from another workflow while applying this run's keys."""
    if remote_manifest is None:
        return local_manifest
    kind = plan.get("kind")
    layer_keys = set(plan.get("layer_keys") or [])
    if kind == "region":
        merged = copy.deepcopy(remote_manifest)
        merged_layers = copy.deepcopy(remote_manifest.get("layers") or {})
        local_layers = local_manifest.get("layers") or {}
        keys = layer_keys if layer_keys else set(local_layers.keys())
        for key in keys:
            if key in local_layers:
                merged_layers[key] = copy.deepcopy(local_layers[key])
            else:
                merged_layers.pop(key, None)
        for key, value in local_manifest.items():
            if key != "layers":
                merged[key] = copy.deepcopy(value)
        merged["layers"] = merged_layers
        return merged
    if kind == "root":
        merged = copy.deepcopy(remote_manifest)
        merged_regions = copy.deepcopy(remote_manifest.get("regions") or {})
        for rid, entry in (local_manifest.get("regions") or {}).items():
            merged_regions[rid] = copy.deepcopy(entry)
        merged_layers = copy.deepcopy(remote_manifest.get("layers") or {})
        local_layers = local_manifest.get("layers") or {}
        # An empty root layer_keys means this run changed only the region index; never let
        # stale local East Asia layers overwrite a concurrent model/radar update on the remote.
        for key in layer_keys:
            if key in local_layers:
                merged_layers[key] = copy.deepcopy(local_layers[key])
            else:
                merged_layers.pop(key, None)
        for key, value in local_manifest.items():
            if key not in ("regions", "layers"):
                merged[key] = copy.deepcopy(value)
        merged["regions"] = merged_regions
        merged["layers"] = merged_layers
        return merged
    return local_manifest


def upload_manifest_conditional(
    client,
    bucket: str,
    rel_key: str,
    file_path: Path,
    plan: dict[str, Any],
    max_attempts: int = 8,
) -> None:
    local_manifest = json.loads(file_path.read_text(encoding="utf-8"))
    for attempt in range(max_attempts):
        remote_manifest, etag = r2_get_json_with_etag(rel_key)
        merged = merge_manifest_for_upload(local_manifest, remote_manifest, plan)
        if etag:
            condition = etag if etag.startswith('"') else f'"{etag}"'
            headers = {"If-Match": condition}
        else:
            headers = {"If-None-Match": "*"}
        body = json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            client.put_object(
                Bucket=bucket,
                Key=rel_key,
                Body=body,
                ContentType="application/json; charset=utf-8",
                CacheControl="public, max-age=60",
                custom_headers=headers,
            )
            print(f"[upload] s3://{bucket}/{rel_key} (public, max-age=60, conditional)")
            return
        except BotoClientError as exc:
            error = exc.response.get("Error", {}) if hasattr(exc, "response") else {}
            code = str(error.get("Code", ""))
            status = (exc.response.get("ResponseMetadata", {}) if hasattr(exc, "response") else {}).get("HTTPStatusCode")
            if code in ("PreconditionFailed", "412") or status == 412:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"Conditional manifest upload failed after {max_attempts} attempts: {rel_key}")


def load_remote_json(rel_key: str, state_url: str | None) -> dict[str, Any] | None:
    """Reads an existing manifest directly from R2 (bypassing the CDN cache).

    Returns None only when the object genuinely does not exist (first initialisation).
    Network/5xx/credential errors abort instead of silently synthesising an empty manifest.
    """
    if r2_configured():
        bucket = os.environ.get("R2_BUCKET", "").strip()
        try:
            response = r2_client().get_object(Bucket=bucket, Key=rel_key)
            raw = response["Body"].read()
        except BotoClientError as exc:
            error = exc.response.get("Error", {}) if hasattr(exc, "response") else {}
            code = str(error.get("Code", ""))
            status = (exc.response.get("ResponseMetadata", {}) if hasattr(exc, "response") else {}).get("HTTPStatusCode")
            if code in ("NoSuchKey", "404", "NotFound") or status == 404:
                return None
            raise RuntimeError(f"R2 read failed for {rel_key}: {exc}") from exc
        except Exception as exc:
            raise RuntimeError(f"R2 read failed for {rel_key}: {exc}") from exc
        print(f"[state] Loaded remote s3://{bucket}/{rel_key} directly from R2")
        return json.loads(raw.decode("utf-8"))
    if state_url:
        url = state_url.rstrip("/") + "/" + rel_key.lstrip("/")
        try:
            r = SESSION.get(url, timeout=15)
        except requests.RequestException as exc:
            raise RuntimeError(f"State URL read failed for {url}: {exc}") from exc
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise RuntimeError(f"State URL {url} returned HTTP {r.status_code}")
        print(f"[state] Loaded remote manifest from {url}")
        return r.json()
    return None


def load_existing_region_manifest(
    out_dir: Path,
    state_url: str | None,
    region: str,
    root_manifest: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    rel = region_manifest_rel(region)
    remote = load_remote_json(rel, state_url)
    if remote is not None:
        return remote, True
    local_file = out_dir / rel
    if local_file.exists():
        print(f"[state] Loaded local region manifest from {local_file}")
        return json.loads(local_file.read_text(encoding="utf-8")), True
    return None, False


def load_existing_manifest(out_dir: Path, state_url: str | None) -> tuple[dict[str, Any] | None, bool]:
    remote = load_remote_json("manifest.json", state_url)
    if remote is not None:
        return remote, True
    local_file = out_dir / "manifest.json"
    if local_file.exists():
        print(f"[state] Loaded local manifest from {local_file}")
        return json.loads(local_file.read_text(encoding="utf-8")), True
    return None, False


# ---------------------------------------------------------------------------
# GRIB2 decoding via eccodes
# ---------------------------------------------------------------------------

def decode_grib2_message(raw: bytes) -> tuple[np.ndarray, float, float, float, float, int, int]:
    """Decodes a single regular lat/lon GRIB2 message into a north-first 2D float32 array."""
    if eccodes is None:
        raise RuntimeError("eccodes Python package is required to decode GRIB2 messages")
    gid = eccodes.codes_new_from_message(raw)
    try:
        ni = int(eccodes.codes_get(gid, "Ni"))
        nj = int(eccodes.codes_get(gid, "Nj"))
        lat1 = float(eccodes.codes_get(gid, "latitudeOfFirstGridPointInDegrees"))
        lat2 = float(eccodes.codes_get(gid, "latitudeOfLastGridPointInDegrees"))
        lon1 = float(eccodes.codes_get(gid, "longitudeOfFirstGridPointInDegrees"))
        di = float(eccodes.codes_get(gid, "iDirectionIncrementInDegrees"))
        dj = float(eccodes.codes_get(gid, "jDirectionIncrementInDegrees"))
        vals = eccodes.codes_get_values(gid).astype(np.float32).reshape((nj, ni))
        if lat1 < lat2:
            vals = vals[::-1, :]
        north_lat = max(lat1, lat2)
        return vals, north_lat, lon1, di, dj, ni, nj
    finally:
        eccodes.codes_release(gid)


def crop_domain(
    vals: np.ndarray,
    north_lat: float,
    lon1: float,
    di: float,
    dj: float,
    bounds: tuple[float, float, float, float] | None = None,
) -> np.ndarray:
    """Crops a north-first global lat/lon grid to the region bounds (East Asia by default)."""
    b_lon_min, b_lon_max, b_lat_min, b_lat_max = bounds or (LON_MIN, LON_MAX, LAT_MIN, LAT_MAX)
    nx = int(round((b_lon_max - b_lon_min) / di)) + 1
    ny = int(round((b_lat_max - b_lat_min) / dj)) + 1
    col0 = int(round(((b_lon_min - lon1 + 360.0) % 360.0) / di))
    row0 = int(round((north_lat - b_lat_max) / dj))
    if row0 < 0 or col0 < 0 or row0 + ny > vals.shape[0] or nx > vals.shape[1]:
        raise RuntimeError(f"Grid {vals.shape} does not cover domain (row0={row0}, col0={col0}, ny={ny}, nx={nx})")
    # Regions such as Europe straddle the prime meridian (0°), so the global grid wraps around.
    cols = [(col0 + k) % vals.shape[1] for k in range(nx)]
    return vals[row0 : row0 + ny, cols]


# ---------------------------------------------------------------------------
# Layer 1: NOAA GFS 0.25° + GEFS-Aerosols PM2.5
# ---------------------------------------------------------------------------

def gfs_s3_key(c_date: str, c_hour: str, fhr: int) -> str:
    return f"gfs.{c_date}/{c_hour}/atmos/gfs.t{c_hour}z.pgrb2.0p25.f{fhr:03d}"


def gefs_chem_s3_key(c_date: str, c_hour: str, fhr: int) -> str:
    return f"gefs.{c_date}/{c_hour}/chem/pgrb2ap25/gefs.chem.t{c_hour}z.a2d_0p25.f{fhr:03d}.grib2"


def locate_noaa_idx_fields(idx_text: str, wanted: set[str], total_aerosol_only: bool) -> dict[str, tuple[int, int | None]]:
    lines = [ln for ln in idx_text.splitlines() if ln.strip()]
    found: dict[str, tuple[int, int | None]] = {}
    for i, line in enumerate(lines):
        parts = line.split(":")
        if len(parts) < 6:
            continue
        try:
            start = int(parts[1])
        except ValueError:
            continue
        var, level, fcst = parts[3], parts[4], parts[5]
        key = f"{var}:{level}"
        if key not in wanted or key in found:
            continue
        if var == "PRATE" and "-" in fcst:
            continue
        if total_aerosol_only and "aerosol=Total aerosol" not in parts[6:]:
            continue
        next_start = None
        if i + 1 < len(lines):
            np_parts = lines[i + 1].split(":")
            if len(np_parts) > 1 and np_parts[1].isdigit():
                next_start = int(np_parts[1]) - 1
        found[key] = (start, next_start)
    missing = wanted - set(found.keys())
    if missing:
        raise RuntimeError(f"NOAA .idx missing fields: {sorted(missing)}")
    return found


_GFS_PROBE_CACHE: dict[str, tuple[datetime, str, str] | None] = {}
_GFS_FIELDS_CACHE: dict[tuple[str, str, int], dict[str, tuple[np.ndarray, float, float, float, float, int, int]]] = {}
_GEFS_PM25_CACHE: dict[tuple[datetime, int], tuple[np.ndarray, float, float, float, float, int, int] | None] = {}


def probe_latest_gfs_cycle(now: datetime) -> tuple[datetime, str, str] | None:
    """Finds the newest 6-hourly GFS cycle whose f000..f012 .idx files are all published."""
    cache_key = now.strftime("%Y%m%d%H")
    if cache_key in _GFS_PROBE_CACHE:
        return _GFS_PROBE_CACHE[cache_key]
    base_hour = (now.hour // 6) * 6
    base_dt = now.replace(hour=base_hour, minute=0, second=0, microsecond=0)
    for back_h in (0, 6, 12, 18, 24):
        cand = base_dt - timedelta(hours=back_h)
        c_date = cand.strftime("%Y%m%d")
        c_hour = cand.strftime("%H")
        # Checking the furthest fhr first quickly confirms the full 0..12h window is published.
        furthest_url = f"{NOAA_GFS_S3}/{gfs_s3_key(c_date, c_hour, GFS_FHRS[-1])}.idx"
        if http_head_ok(furthest_url):
            f0_url = f"{NOAA_GFS_S3}/{gfs_s3_key(c_date, c_hour, GFS_FHRS[0])}.idx"
            if http_head_ok(f0_url):
                result = (cand, c_date, c_hour)
                _GFS_PROBE_CACHE[cache_key] = result
                return result
    _GFS_PROBE_CACHE[cache_key] = None
    return None


def fetch_gefs_pm25_global(target_dt: datetime) -> tuple[np.ndarray, float, float, float, float, int, int] | None:
    chem_hour = 12 if target_dt.hour >= 12 else 0
    chem_base = target_dt.replace(hour=chem_hour, minute=0, second=0, microsecond=0)
    for back_h in (0, 12, 24):
        cand = chem_base - timedelta(hours=back_h)
        diff_h = int(round((target_dt - cand).total_seconds() / 3600.0))
        if not (0 <= diff_h <= 120):
            continue
        cfhr = ((diff_h + 1) // 3) * 3
        cache_key = (cand, cfhr)
        if cache_key in _GEFS_PM25_CACHE:
            cached = _GEFS_PM25_CACHE[cache_key]
            if cached is not None:
                return cached
            continue
        key = gefs_chem_s3_key(cand.strftime("%Y%m%d"), cand.strftime("%H"), cfhr)
        base_url = f"{NOAA_GEFS_S3}/{key}"
        try:
            if not http_head_ok(base_url + ".idx"):
                _GEFS_PM25_CACHE[cache_key] = None
                continue
            idx_text = http_get_bytes(base_url + ".idx", timeout=15).decode("utf-8", errors="replace")
            ranges = locate_noaa_idx_fields(idx_text, {"PMTF:surface"}, total_aerosol_only=True)
            raw = http_get_bytes(base_url, byte_range=ranges["PMTF:surface"], timeout=30)
            decoded = decode_grib2_message(raw)
            _GEFS_PM25_CACHE[cache_key] = decoded
            return decoded
        except Exception as exc:
            print(f"[gfs] GEFS PM2.5 fetch failed for {key}: {exc}")
            _GEFS_PM25_CACHE[cache_key] = None
    return None


def fetch_gefs_pm25_slice(target_dt: datetime, region: str = DEFAULT_REGION) -> np.ndarray | None:
    decoded = fetch_gefs_pm25_global(target_dt)
    if decoded is None:
        return None
    vals, north_lat, lon1, di, dj, _, _ = decoded
    return crop_domain(vals, north_lat, lon1, di, dj, region_bounds_tuple(region))


def fetch_gfs_fields_for_fhr(c_date: str, c_hour: str, fhr: int, wanted: set[str]) -> dict[str, tuple[np.ndarray, float, float, float, float, int, int]]:
    cache_key = (c_date, c_hour, fhr)
    cached = _GFS_FIELDS_CACHE.get(cache_key)
    if cached is not None and wanted.issubset(cached.keys()):
        return cached
    key = gfs_s3_key(c_date, c_hour, fhr)
    base_url = f"{NOAA_GFS_S3}/{key}"
    idx_text = http_get_bytes(base_url + ".idx", timeout=15).decode("utf-8", errors="replace")
    ranges = locate_noaa_idx_fields(idx_text, wanted, total_aerosol_only=False)
    decoded: dict[str, tuple[np.ndarray, float, float, float, float, int, int]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs = {
            pool.submit(http_get_bytes, base_url, byte_range, 30): field_key
            for field_key, byte_range in ranges.items()
        }
        for fut in concurrent.futures.as_completed(futs):
            field_key = futs[fut]
            decoded[field_key] = decode_grib2_message(fut.result())
    _GFS_FIELDS_CACHE[cache_key] = decoded
    return decoded


def encode_u16(arr: np.ndarray, vmin: float, vmax: float) -> np.ndarray:
    norm = np.clip((arr - vmin) / (vmax - vmin), 0.0, 1.0)
    return np.rint(norm * 65535.0).astype(np.uint16)


def encode_u8(arr: np.ndarray, vmin: float, vmax: float) -> np.ndarray:
    norm = np.clip((arr - vmin) / (vmax - vmin), 0.0, 1.0)
    return np.rint(norm * 255.0).astype(np.uint8)


def encode_gfs_3panel_png(
    temp_k: np.ndarray,
    pres_pa: np.ndarray,
    u_ms: np.ndarray,
    v_ms: np.ndarray,
    refc_dbz: np.ndarray,
    prate_kg: np.ndarray,
    pm25_ugm3: np.ndarray,
) -> bytes:
    """Encodes the exact 3-panel opaque RGB PNG decoded by WeatherField.kt."""
    h, w = temp_k.shape
    t16 = encode_u16(temp_k - 273.15, T_MIN, T_MAX)
    p16 = encode_u16(pres_pa / 100.0, P_MIN, P_MAX)
    u8 = encode_u8(u_ms, UV_MIN, UV_MAX)
    v8 = encode_u8(v_ms, UV_MIN, UV_MAX)
    dbz8 = encode_u8(refc_dbz, DBZ_MIN, DBZ_MAX)
    pr_mmh = np.clip(prate_kg * 3600.0, 0.0, PRATE_MAX)
    pr8 = np.rint((np.log1p(pr_mmh) / math.log1p(PRATE_MAX)) * 255.0).astype(np.uint8)
    pm_clamped = np.clip(pm25_ugm3, 0.0, PM25_MAX)
    pm8 = np.rint((np.log1p(pm_clamped) / math.log1p(PM25_MAX)) * 255.0).astype(np.uint8)

    img = np.empty((3 * h, w, 3), dtype=np.uint8)
    # Panel 0: Temp_hi, Temp_lo, U_u8
    img[0:h, :, 0] = (t16 >> 8).astype(np.uint8)
    img[0:h, :, 1] = (t16 & 0xFF).astype(np.uint8)
    img[0:h, :, 2] = u8
    # Panel 1: Pres_hi, Pres_lo, V_u8
    img[h : 2 * h, :, 0] = (p16 >> 8).astype(np.uint8)
    img[h : 2 * h, :, 1] = (p16 & 0xFF).astype(np.uint8)
    img[h : 2 * h, :, 2] = v8
    # Panel 2: Radar_dBZ, Prate_log, PM25_log
    img[2 * h : 3 * h, :, 0] = dbz8
    img[2 * h : 3 * h, :, 1] = pr8
    img[2 * h : 3 * h, :, 2] = pm8

    buf = io.BytesIO()
    Image.fromarray(img, mode="RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def pack_gfs_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    picked = probe_latest_gfs_cycle(now)
    if picked is None:
        print(f"[gfs:{region}] No published NOAA GFS cycle found; keeping existing")
        return existing_layer, [], False

    cycle_dt, c_date, c_hour = picked
    version = f"{c_date}_{c_hour}Z"
    next_expected = cycle_dt + timedelta(hours=10, minutes=15)

    existing_fhrs = [f.get("fhr") for f in (existing_layer or {}).get("frames", [])]
    if not force and existing_layer and existing_layer.get("version") == version and \
        existing_layer.get("bounds") == region_bounds(region) and all(
        fhr in existing_fhrs for fhr in GFS_FHRS
    ):
        print(f"[gfs:{region}] Already up to date at {version}; skipping download")
        return existing_layer, [], False

    print(f"[gfs:{region}] New cycle detected: {version} -> packing fhrs {GFS_FHRS}")
    wanted = {
        "PRMSL:mean sea level",
        "REFC:entire atmosphere",
        "TMP:2 m above ground",
        "UGRD:10 m above ground",
        "VGRD:10 m above ground",
        "PRATE:surface",
    }

    written_files: list[Path] = []
    frames_meta: list[dict[str, Any]] = []
    rel_dir = Path("gfs") / region / version
    (out_dir / rel_dir).mkdir(parents=True, exist_ok=True)

    region_tuple = region_bounds_tuple(region)
    for fhr in GFS_FHRS:
        global_fields = fetch_gfs_fields_for_fhr(c_date, c_hour, fhr, wanted)
        fields: dict[str, np.ndarray] = {}
        for field_key, (vals, north_lat, lon1, di, dj, _ni, _nj) in global_fields.items():
            fields[field_key] = crop_domain(vals, north_lat, lon1, di, dj, region_tuple)

        valid_dt = cycle_dt + timedelta(hours=fhr)
        pm25 = fetch_gefs_pm25_slice(valid_dt, region)
        if pm25 is None or pm25.shape != fields["TMP:2 m above ground"].shape:
            pm25 = np.zeros_like(fields["TMP:2 m above ground"], dtype=np.float32)

        png_bytes = encode_gfs_3panel_png(
            temp_k=fields["TMP:2 m above ground"],
            pres_pa=fields["PRMSL:mean sea level"],
            u_ms=fields["UGRD:10 m above ground"],
            v_ms=fields["VGRD:10 m above ground"],
            refc_dbz=fields["REFC:entire atmosphere"],
            prate_kg=fields["PRATE:surface"],
            pm25_ugm3=pm25,
        )
        rel_path = f"gfs/{region}/{version}/f{fhr:03d}.png"
        dst = out_dir / rel_path
        dst.write_bytes(png_bytes)
        written_files.append(dst)
        frames_meta.append({
            "fhr": fhr,
            "validUtc": iso_utc(valid_dt),
            "file": rel_path,
            "bytes": len(png_bytes),
        })
        print(f"[gfs:{region}] Packed {rel_path} ({len(png_bytes) // 1024} KB)")

    missing_fhrs = [fhr for fhr in GFS_FHRS if fhr not in [f.get("fhr") for f in frames_meta]]
    if missing_fhrs:
        print(f"[gfs:{region}] Incomplete cycle {version}, missing fhrs {missing_fhrs}; keeping existing layer")
        for f in written_files:
            f.unlink(missing_ok=True)
        return existing_layer, [], False

    layer_obj = {
        "schemaVersion": 3,
        "encoding": "rgb-3panel-tp-uv-radar-pm25",
        "source": "NOAA GFS 0.25deg",
        "version": version,
        "cycleUtc": iso_utc(cycle_dt),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(next_expected),
        "region": region,
        "bounds": region_bounds(region),
        "ranges": {
            "tempC": [T_MIN, T_MAX],
            "pressureHpa": [P_MIN, P_MAX],
            "uMs": [UV_MIN, UV_MAX],
            "vMs": [UV_MIN, UV_MAX],
            "radarDbz": [DBZ_MIN, DBZ_MAX],
            "precipMaxMmh": PRATE_MAX,
            "pm25MaxUgm3": PM25_MAX,
        },
        "frames": frames_meta,
    }

    # Backward-compatible gfs_latest.json for existing custom feed clients (East Asia only)
    if region == DEFAULT_REGION:
        legacy_meta = dict(layer_obj)
        legacy_path = out_dir / "gfs_latest.json"
        legacy_path.write_text(json.dumps(legacy_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        written_files.append(legacy_path)
    return layer_obj, written_files, True


# ---------------------------------------------------------------------------
# Layer 1b: stationary fronts (Meiyu front), found here so that phones only draw a line
# ---------------------------------------------------------------------------
# East Asia, 1 May to 20 July: the rains of South China, the Yangtze valley, Korea and Japan. From late
# July on the method found next to nothing, see stationary_fronts.py.
FRONTS_REGION = "east-asia"
FRONTS_SEASON = ((5, 1), (7, 20))
FRONTS_FHRS = (0, 6, 12)
FRONTS_DOMAIN = (90.0, 180.0, 5.0, 65.0)
FRONTS_FIELDS = {"TMP:850 mb": "T", "RH:850 mb": "RH", "UGRD:850 mb": "U", "VGRD:850 mb": "V"}


def fronts_in_season(when: datetime) -> bool:
    return FRONTS_SEASON[0] <= (when.month, when.day) <= FRONTS_SEASON[1]


def gfs_half_degree_url(cycle: datetime, fhr: int) -> str:
    return f"{NOAA_GFS_S3}/gfs.{cycle:%Y%m%d}/{cycle:%H}/atmos/gfs.t{cycle:%H}z.pgrb2.0p50.f{fhr:03d}"


def fetch_fronts_fields(cycle: datetime, fhr: int, wanted: dict[str, str]) -> dict[str, np.ndarray]:
    """
    Half-degree GFS fields over FRONTS_DOMAIN, south row first. `wanted` maps "variable:level", or
    "variable:level:period" where one variable comes for several periods, to a name.
    """
    url = gfs_half_degree_url(cycle, fhr)
    lines = [ln.split(":") for ln in http_get_bytes(url + ".idx", timeout=15).decode("utf-8", errors="replace").splitlines()]
    ranges: dict[str, tuple[int, int | None]] = {}
    for i, parts in enumerate(lines):
        if len(parts) < 6:
            continue
        name = wanted.get(f"{parts[3]}:{parts[4]}") or wanted.get(f"{parts[3]}:{parts[4]}:{parts[5]}")
        if name and name not in ranges:
            end = int(lines[i + 1][1]) - 1 if i + 1 < len(lines) and len(lines[i + 1]) > 1 else None
            ranges[name] = (int(parts[1]), end)
    missing = set(wanted.values()) - set(ranges)
    if missing:
        raise RuntimeError(f"GFS 0.5 deg f{fhr:03d} of {cycle:%Y%m%d_%HZ} lacks {sorted(missing)}")

    def load(item: tuple[str, tuple[int, int | None]]) -> tuple[str, np.ndarray]:
        name, byte_range = item
        vals, north_lat, lon1, di, dj, _ni, _nj = decode_grib2_message(http_get_bytes(url, byte_range=byte_range, timeout=30))
        return name, crop_domain(vals, north_lat, lon1, di, dj, FRONTS_DOMAIN)[::-1].astype(np.float64)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        return dict(pool.map(load, ranges.items()))


def fronts_frame(valid: datetime, fronts: list[np.ndarray]) -> dict[str, Any]:
    """One frame of the layer. A line is "lon,lat lon,lat ...", about a point a degree; nothing where there is no front."""
    lines = []
    for front in fronts:
        east = stationary_fronts.clip_west(front)
        if east is None:
            continue
        points = np.vstack([east[:-1:2], east[-1:]])
        lines.append({"line": " ".join(f"{lon:.2f},{lat:.2f}" for lon, lat in points)})
    return {"validUtc": iso_utc(valid), "stationary": lines}


def pack_fronts_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    """The layer is small enough to stand in the region manifest itself; it has no files."""
    if region != FRONTS_REGION:
        return existing_layer, [], False
    if not fronts_in_season(now):
        if existing_layer and existing_layer.get("frames"):
            print("[fronts] Out of season; emptying the layer")
            return {**existing_layer, "version": "off-season", "publishedAt": iso_utc(now), "frames": []}, [], True
        return existing_layer, [], False
    picked = probe_latest_gfs_cycle(now)
    if picked is None:
        print("[fronts] No published NOAA GFS cycle found; keeping existing")
        return existing_layer, [], False
    cycle = picked[0]
    version = f"{cycle:%Y%m%d_%HZ}"
    if not force and existing_layer and existing_layer.get("version") == version:
        print(f"[fronts] Already up to date at {version}; skipping download")
        return existing_layer, [], False
    if not http_head_ok(gfs_half_degree_url(cycle, FRONTS_FHRS[-1] + 6) + ".idx"):
        print(f"[fronts] {version} is not complete yet; keeping existing")
        return existing_layer, [], False

    frames = []
    for fhr in FRONTS_FHRS:
        valid = cycle + timedelta(hours=fhr)
        here = fetch_fronts_fields(cycle, fhr, FRONTS_FIELDS)
        # Twelve hours earlier there is always an analysis: every cycle up to this one has been run
        before = fetch_fronts_fields(valid - timedelta(hours=12), 0, FRONTS_FIELDS)
        rain = fetch_fronts_fields(cycle, fhr + 6, {f"APCP:surface:{fhr}-{fhr + 6} hour acc fcst": "rain"})["rain"]
        fronts = stationary_fronts.find(FRONTS_DOMAIN[0], FRONTS_DOMAIN[2], here, before, rain)
        frames.append(fronts_frame(valid, fronts))
    print(f"[fronts] {version}: " + ", ".join(f"{f['validUtc']} {len(f['stationary'])}" for f in frames))
    return {
        "schemaVersion": 1,
        "source": "NOAA GFS 0.5deg, 850 hPa",
        "version": version,
        "cycleUtc": iso_utc(cycle),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(cycle + timedelta(hours=10, minutes=15)),
        "region": region,
        "frames": frames,
    }, [], True


# ---------------------------------------------------------------------------
# Layer 2: ECMWF 0.1° 2m Temperature (ECM1 binary, gzipped)
# ---------------------------------------------------------------------------

def ecmwf_bundle_path(run_dt: datetime, step_h: int) -> str:
    d = run_dt.strftime("%Y%m%d")
    h = run_dt.strftime("%H")
    return f"{d}/{h}z/ifs/0p1/oper/{d}{h}0000-{step_h}h-oper-fc-sfc"


_ECMWF_PROBE_CACHE: dict[str, tuple[datetime, int] | None] = {}
_ECMWF_INDEX_CACHE: dict[str, bytes | None] = {}
_ECMWF_2T_FIELD_CACHE: dict[tuple[datetime, int], tuple[np.ndarray, float, float, float, float, int, int] | None] = {}
_ECMWF_PARAM_FIELD_CACHE: dict[tuple[datetime, int, str], tuple[np.ndarray, float, float, float, float, int, int] | None] = {}
_ECMWF_INDEX_TEXT_CACHE: dict[tuple[datetime, int], str | None] = {}


def fetch_ecmwf_with_fallback(
    bundle_rel: str,
    byte_range: tuple[int, int] | None = None,
    max_attempts: int = 2,
    request_timeout: int = 20,
) -> bytes | None:
    """Reads from CloudFront, then the regional S3 replica.

    A bundle that is not published (403/404/410) returns None at once. The mirrors throttle
    anonymous clients on and off (HTTP 503 "SlowDown", 429); bounded retries keep a single slow
    upstream from blocking the shared radar/models workflow queue for many minutes.
    """
    headers = {"Range": f"bytes={byte_range[0]}-{byte_range[0] + byte_range[1] - 1}"} if byte_range else {}
    for attempt in range(max_attempts):
        throttled = False
        for base in (ECMWF_CLOUDFRONT, ECMWF_S3):
            host = base.split("//", 1)[1].split("/", 1)[0]
            url = f"{base}/{bundle_rel}"
            wait = min(6.0, 1.5 * (attempt + 1))
            try:
                r = SESSION.get(url, headers=headers, timeout=request_timeout)
            except requests.RequestException as exc:
                print(f"[ecmwf] {host}: {exc}")
                throttled = True
                continue
            if r.status_code in (403, 404, 410):
                continue
            if (byte_range is not None and r.status_code == 206) or (byte_range is None and r.status_code == 200):
                return r.content
            print(f"[ecmwf] {host} HTTP {r.status_code} for {bundle_rel}")
            if r.status_code in (429, 503) or r.status_code >= 500:
                throttled = True
                retry_after = r.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = min(10.0, max(1.0, float(retry_after)))
                    except ValueError:
                        pass
        if not throttled:
            return None
        if attempt + 1 < max_attempts:
            time.sleep(wait)
    return None


def locate_ecmwf_field(index_text: str, param: str) -> tuple[int, int] | None:
    for line in index_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("param") == param and entry.get("levtype") == "sfc" and entry.get("type") == "fc":
            return int(entry["_offset"]), int(entry["_length"])
    return None


def locate_ecmwf_2t(index_text: str) -> tuple[int, int] | None:
    return locate_ecmwf_field(index_text, "2t")


def fetch_ecmwf_index_text(found_run: datetime, step_h: int) -> str | None:
    bundle = ecmwf_bundle_path(found_run, step_h)
    cache_key = (found_run, step_h)
    if cache_key in _ECMWF_INDEX_TEXT_CACHE:
        return _ECMWF_INDEX_TEXT_CACHE[cache_key]
    raw = _ECMWF_INDEX_CACHE.get(bundle + ".index", "__MISSING__")
    if raw == "__MISSING__":
        raw = fetch_ecmwf_with_fallback(f"{bundle}.index")
        _ECMWF_INDEX_CACHE[bundle + ".index"] = raw
    text = raw.decode("utf-8", errors="replace") if raw is not None else None
    _ECMWF_INDEX_TEXT_CACHE[cache_key] = text
    return text


def fetch_ecmwf_2t_global(found_run: datetime, step_h: int) -> tuple[np.ndarray, float, float, float, float, int, int] | None:
    cache_key = (found_run, step_h)
    if cache_key in _ECMWF_2T_FIELD_CACHE:
        return _ECMWF_2T_FIELD_CACHE[cache_key]
    idx_text = fetch_ecmwf_index_text(found_run, step_h)
    if idx_text is None:
        _ECMWF_2T_FIELD_CACHE[cache_key] = None
        return None
    located = locate_ecmwf_2t(idx_text)
    if located is None:
        _ECMWF_2T_FIELD_CACHE[cache_key] = None
        return None
    bundle = ecmwf_bundle_path(found_run, step_h)
    grib_bytes = fetch_ecmwf_with_fallback(f"{bundle}.grib2", byte_range=located)
    if grib_bytes is None:
        _ECMWF_2T_FIELD_CACHE[cache_key] = None
        return None
    try:
        decoded = decode_grib2_message(grib_bytes)
    except Exception as exc:
        print(f"[ecmwf] Decode failed for {bundle} 2t: {exc}")
        decoded = None
    _ECMWF_2T_FIELD_CACHE[cache_key] = decoded
    return decoded


def fetch_ecmwf_param_global(found_run: datetime, step_h: int, param: str) -> tuple[np.ndarray, float, float, float, float, int, int] | None:
    cache_key = (found_run, step_h, param)
    if cache_key in _ECMWF_PARAM_FIELD_CACHE:
        return _ECMWF_PARAM_FIELD_CACHE[cache_key]
    idx_text = fetch_ecmwf_index_text(found_run, step_h)
    if idx_text is None:
        _ECMWF_PARAM_FIELD_CACHE[cache_key] = None
        return None
    located = locate_ecmwf_field(idx_text, param)
    if located is None:
        print(f"[ecmwfModel] Missing {param} in step {step_h} index")
        _ECMWF_PARAM_FIELD_CACHE[cache_key] = None
        return None
    bundle = ecmwf_bundle_path(found_run, step_h)
    grib_bytes = fetch_ecmwf_with_fallback(f"{bundle}.grib2", byte_range=located)
    if grib_bytes is None:
        _ECMWF_PARAM_FIELD_CACHE[cache_key] = None
        return None
    try:
        decoded = decode_grib2_message(grib_bytes)
    except Exception as exc:
        print(f"[ecmwfModel] Decode failed for {bundle} {param}: {exc}")
        decoded = None
    _ECMWF_PARAM_FIELD_CACHE[cache_key] = decoded
    return decoded


def encode_ecm1_gz(
    temp_c_north_first: np.ndarray,
    run_dt: datetime,
    step_h: int,
    bounds: tuple[float, float, float, float] | None = None,
) -> bytes:
    """Encodes the exact ECM1 big-endian binary expected by EcmwfTemperature.loadCached(), gzipped."""
    # EcmwfTemperature stores rows south-to-north
    south_first = np.ascontiguousarray(temp_c_north_first[::-1, :], dtype=">f4")
    ny, nx = south_first.shape
    run_ms = int(run_dt.timestamp() * 1000)
    b_lon_min, b_lon_max, b_lat_min, b_lat_max = bounds or (LON_MIN, LON_MAX, LAT_MIN, LAT_MAX)
    header = struct.pack(
        ">IIII dddd qI",
        ECM1_MAGIC,
        ECM1_VERSION,
        nx,
        ny,
        b_lon_min,
        b_lon_max,
        b_lat_min,
        b_lat_max,
        run_ms,
        step_h,
    )
    return gzip.compress(header + south_first.tobytes(), compresslevel=6)


def pack_ecmwf_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    probed = _probe_ecmwf_run(now)
    if probed is None:
        print(f"[ecmwf:{region}] No published ECMWF 0.1° run found; keeping existing")
        return existing_layer, [], False
    found_run, found_base_step = probed

    version = f"{found_run.strftime('%Y%m%d_%H')}Z"
    steps_to_pack = [s for s in (found_base_step, found_base_step + 3, found_base_step + 6) if s <= 144]
    existing_steps = [f.get("stepHours") for f in (existing_layer or {}).get("frames", [])]

    if not force and existing_layer and existing_layer.get("version") == version and \
        existing_layer.get("bounds") == region_bounds(region) and all(s in existing_steps for s in steps_to_pack):
        print(f"[ecmwf:{region}] Already up to date at {version} (steps {steps_to_pack}); skipping download")
        return existing_layer, [], False

    print(f"[ecmwf:{region}] New run/steps detected: {version} steps={steps_to_pack}")
    rel_dir = Path("ecmwf") / region / version
    (out_dir / rel_dir).mkdir(parents=True, exist_ok=True)
    written_files: list[Path] = []
    frames_by_step: dict[int, dict[str, Any]] = {}
    same_version = bool(existing_layer and existing_layer.get("version") == version)
    if same_version:
        for frame in (existing_layer or {}).get("frames", []):
            if isinstance(frame, dict) and frame.get("stepHours") in steps_to_pack:
                frames_by_step[int(frame["stepHours"])] = frame

    for step_h in steps_to_pack:
        if step_h in frames_by_step and not force:
            continue
        decoded = fetch_ecmwf_2t_global(found_run, step_h)
        if decoded is None:
            continue
        vals_k, north_lat, lon1, di, dj, _, _ = decoded
        cropped_c = crop_domain(vals_k, north_lat, lon1, di, dj, region_bounds_tuple(region)) - 273.15
        gz_bytes = encode_ecm1_gz(cropped_c, found_run, step_h, region_bounds_tuple(region))
        rel_path = f"ecmwf/{region}/{version}/step_{step_h:03d}.bin.gz"
        dst = out_dir / rel_path
        dst.write_bytes(gz_bytes)
        written_files.append(dst)
        valid_dt = found_run + timedelta(hours=step_h)
        frames_by_step[step_h] = {
            "stepHours": step_h,
            "validUtc": iso_utc(valid_dt),
            "file": rel_path,
            "bytes": len(gz_bytes),
        }
        print(f"[ecmwf:{region}] Packed {rel_path} ({len(gz_bytes) // 1024} KB)")

    missing = [s for s in steps_to_pack if s not in frames_by_step]
    if missing:
        print(f"[ecmwf:{region}] Incomplete run {version}, missing steps {missing}; keeping existing layer")
        for f in written_files:
            f.unlink(missing_ok=True)
        return existing_layer, [], False
    frames_meta = [frames_by_step[s] for s in steps_to_pack]

    next_expected = found_run + timedelta(hours=14, minutes=30)
    layer_obj = {
        "format": "ecm1-gzip",
        "version": version,
        "runUtc": iso_utc(found_run),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(next_expected),
        "region": region,
        "bounds": region_bounds(region),
        "frames": frames_meta,
    }
    return layer_obj, written_files, True


# ---------------------------------------------------------------------------
# Layer 2b: ECMWF 0.1° full surface field (temperature + pressure + wind + precip)
# ---------------------------------------------------------------------------

def _probe_ecmwf_run(now: datetime) -> tuple[datetime, int] | None:
    cache_key = now.strftime("%Y%m%d%H")
    if cache_key in _ECMWF_PROBE_CACHE:
        return _ECMWF_PROBE_CACHE[cache_key]
    base_hour = (now.hour // 6) * 6
    newest_run = now.replace(hour=base_hour, minute=0, second=0, microsecond=0)
    elapsed_h = (now - newest_run).total_seconds() / 3600.0
    step_now = max(0, int(round(elapsed_h / 3.0) * 3))
    result: tuple[datetime, int] | None = None
    for back in range(4):
        cand_run = newest_run - timedelta(hours=back * 6)
        cand_step = min(144, max(0, step_now + back * 6))
        bundle = ecmwf_bundle_path(cand_run, cand_step)
        if fetch_ecmwf_with_fallback(
            f"{bundle}.index", max_attempts=1, request_timeout=10
        ) is not None:
            result = (cand_run, cand_step)
            break
    _ECMWF_PROBE_CACHE[cache_key] = result
    return result


def pack_ecmwf_model_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    probed = _probe_ecmwf_run(now)
    if probed is None:
        print(f"[ecmwfModel:{region}] No published ECMWF 0.1° run found; keeping existing")
        return existing_layer, [], False
    found_run, base_step = probed
    version = f"{found_run.strftime('%Y%m%d_%H')}Z"
    steps_to_pack = [s for s in (base_step, base_step + 3, base_step + 6) if s <= 144]
    existing_steps = [f.get("stepHours") for f in (existing_layer or {}).get("frames", [])]

    if (
        not force
        and existing_layer
        and existing_layer.get("version") == version
        and existing_layer.get("bounds") == region_bounds(region)
        and all(s in existing_steps for s in steps_to_pack)
    ):
        print(f"[ecmwfModel:{region}] Already up to date at {version}; skipping")
        return existing_layer, [], False

    print(f"[ecmwfModel:{region}] New run/steps detected: {version} steps={steps_to_pack}")
    rel_dir = Path("ecmwf") / region / version
    (out_dir / rel_dir).mkdir(parents=True, exist_ok=True)
    written_files: list[Path] = []
    frames_by_step: dict[int, dict[str, Any]] = {}
    same_version = bool(existing_layer and existing_layer.get("version") == version)
    if same_version:
        for frame in (existing_layer or {}).get("frames", []):
            if isinstance(frame, dict) and frame.get("stepHours") in steps_to_pack:
                frames_by_step[int(frame["stepHours"])] = frame
    bounds_tuple = region_bounds_tuple(region)
    needed_params = ("2t", "msl", "10u", "10v", "tprate")

    for step_h in steps_to_pack:
        if step_h in frames_by_step and not force:
            continue
        arrays: dict[str, np.ndarray] = {}
        complete = True
        for param in needed_params:
            decoded = fetch_ecmwf_param_global(found_run, step_h, param)
            if decoded is None:
                complete = False
                break
            vals, north_lat, lon1, di, dj, _, _ = decoded
            arrays[param] = crop_domain(vals, north_lat, lon1, di, dj, bounds_tuple)
        if not complete:
            continue

        temp_k = arrays["2t"]
        msl = arrays["msl"]
        if float(np.mean(msl)) < 2000.0:
            msl = msl * 100.0
        zeros = np.zeros_like(temp_k, dtype=np.float32)
        png_bytes = encode_gfs_3panel_png(
            temp_k=temp_k,
            pres_pa=msl,
            u_ms=arrays["10u"],
            v_ms=arrays["10v"],
            refc_dbz=zeros,
            prate_kg=arrays["tprate"],
            pm25_ugm3=zeros,
        )
        rel_path = f"ecmwf/{region}/{version}/step_{step_h:03d}.field.png"
        dst = out_dir / rel_path
        dst.write_bytes(png_bytes)
        written_files.append(dst)
        valid_dt = found_run + timedelta(hours=step_h)
        frames_by_step[step_h] = {
            "stepHours": step_h,
            "validUtc": iso_utc(valid_dt),
            "file": rel_path,
            "bytes": len(png_bytes),
        }
        print(f"[ecmwfModel:{region}] Packed {rel_path} ({len(png_bytes) // 1024} KB)")

    missing = [s for s in steps_to_pack if s not in frames_by_step]
    if missing:
        print(f"[ecmwfModel:{region}] Incomplete run {version}, missing steps {missing}; keeping existing layer")
        for f in written_files:
            f.unlink(missing_ok=True)
        return existing_layer, [], False
    frames_meta = [frames_by_step[s] for s in steps_to_pack]

    next_expected = found_run + timedelta(hours=14, minutes=30)
    layer_obj = {
        "schemaVersion": 3,
        "format": "field-png-3panel",
        "encoding": "rgb-3panel-tp-uv-radar-pm25",
        "source": "ECMWF Open Data 0.1deg (CC BY 4.0)",
        "version": version,
        "runUtc": iso_utc(found_run),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(next_expected),
        "region": region,
        "bounds": region_bounds(region),
        "ranges": {
            "tempC": [T_MIN, T_MAX],
            "pressureHpa": [P_MIN, P_MAX],
            "uMs": [UV_MIN, UV_MAX],
            "vMs": [UV_MIN, UV_MAX],
            "radarDbz": [DBZ_MIN, DBZ_MAX],
            "precipMaxMmh": PRATE_MAX,
            "pm25MaxUgm3": PM25_MAX,
        },
        "frames": frames_meta,
    }
    return layer_obj, written_files, True


# ---------------------------------------------------------------------------
# Layer 3: RainViewer Doppler Radar (12-tile stitched 2048x1536 PNG)
# ---------------------------------------------------------------------------
# Layer 3b: NOAA MRMS US composite reflectivity (public domain, AWS Open Data)
# ---------------------------------------------------------------------------

MRMS_BOUNDS = {
    "lonMin": -124.995, "lonMax": -66.015,
    "latMin": 24.995, "latMax": 49.995,
}
MRMS_BUCKET = "https://noaa-mrms-pds.s3.amazonaws.com"
MRMS_PREFIX = "CONUS/MergedReflectivityQCComposite_00.50"


def mrms_list_recent(now: datetime) -> list[tuple[int, str]]:
    # Include the previous UTC day so the 00:00-00:35 window can still select frames from
    # 23:30/23:40/23:50 of the previous day instead of publishing 0-1 frames.
    dates = [now.strftime("%Y%m%d"), (now - timedelta(days=1)).strftime("%Y%m%d")]
    keys: list[str] = []
    for date_str in dates:
        url = f"{MRMS_BUCKET}/?list-type=2&prefix={MRMS_PREFIX}/{date_str}/&max-keys=1000"
        xml = http_get_bytes(url, timeout=20).decode("utf-8", errors="replace")
        keys.extend(re.findall(r"<Key>(.*?)</Key>", xml))
    entries: list[tuple[int, str]] = []
    pat = re.compile(r"_(\d{8})-(\d{6})\.grib2\.gz$")
    for key in set(keys):
        m = pat.search(key)
        if not m:
            continue
        dt = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        entries.append((int(dt.timestamp()), key))
    entries.sort()
    if not entries:
        return []
    # Align the 4-frame window to 10-minute UTC buckets so runs inside the same bucket select the
    # same timestamps; subsequent runs then reuse the overlapping 3 frames instead of re-downloading
    # a completely new group every 5 minutes.
    bucket_dt = now.replace(minute=(now.minute // 10) * 10, second=0, microsecond=0)
    bucket_ts = int(bucket_dt.timestamp())
    chosen: dict[int, tuple[int, str]] = {}
    for minutes_back in (30, 20, 10, 0):
        target = bucket_ts - minutes_back * 60
        candidates = [e for e in entries if e[0] <= target]
        pick = candidates[-1] if candidates else entries[0]
        chosen[pick[0]] = pick
    return [chosen[t] for t in sorted(chosen)]


def _mercator_y(lat_deg: float) -> float:
    return math.log(math.tan(math.pi / 4.0 + math.radians(lat_deg) / 2.0))


def warp_equirect_rows_to_mercator(dbz_north_first: np.ndarray, lat_top: float, lat_bottom: float, out_rows: int) -> np.ndarray:
    """Resamples a north-first equirectangular row grid to equal Mercator-y rows for canvas drawing."""
    src_rows = dbz_north_first.shape[0]
    if src_rows <= 1 or out_rows <= 1 or abs(lat_top - lat_bottom) < 1e-9:
        return dbz_north_first
    top = _mercator_y(lat_top)
    bottom = _mercator_y(lat_bottom)
    merc = np.linspace(top, bottom, out_rows)
    lats = np.degrees(2.0 * np.arctan(np.exp(merc)) - math.pi / 2.0)
    rows = np.clip((lat_top - lats) / (lat_top - lat_bottom) * (src_rows - 1), 0.0, src_rows - 1.0)
    r0 = np.floor(rows).astype(np.int32)
    r1 = np.minimum(r0 + 1, src_rows - 1)
    frac = (rows - r0).astype(np.float32)[:, None]
    return (dbz_north_first[r0] * (1.0 - frac) + dbz_north_first[r1] * frac).astype(np.float32)


def colorize_mrms_reflectivity(dbz: np.ndarray) -> np.ndarray:
    h, w = dbz.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    def paint(lo: float, hi: float, r: int, g: int, b: int, a: int):
        m = (dbz >= lo) & (dbz < hi)
        rgba[m, 0] = r; rgba[m, 1] = g; rgba[m, 2] = b; rgba[m, 3] = a
    paint(5.0, 15.0, 20, 70, 220, 140)
    paint(15.0, 25.0, 30, 130, 235, 175)
    paint(25.0, 35.0, 40, 200, 110, 200)
    paint(35.0, 45.0, 250, 215, 50, 225)
    paint(45.0, 55.0, 245, 125, 40, 240)
    paint(55.0, 90.0, 230, 40, 55, 250)
    return rgba


def pack_mrms_frame_png(raw_gz: bytes) -> bytes | None:
    raw = gzip.decompress(raw_gz)
    vals, north_lat, lon1, di, dj, ni, nj = decode_grib2_message(raw)
    if ni < 1000 or nj < 1000:
        raise RuntimeError(f"Unexpected MRMS grid {ni}x{nj}")
    col0 = int(round(((-124.995 - lon1 + 360.0) % 360.0) / di))
    row0 = int(round((north_lat - 49.995) / dj))
    out_rows, out_cols = 1251, 2950  # 25° x 59° at 0.02° sampling
    if row0 < 0 or col0 < 0 or row0 + out_rows * 2 > vals.shape[0] or col0 + out_cols * 2 > vals.shape[1]:
        raise RuntimeError(f"MRMS grid {vals.shape} does not cover US crop (row0={row0}, col0={col0})")
    sub = vals[row0 : row0 + out_rows * 2 : 2, col0 : col0 + out_cols * 2 : 2].astype(np.float32)
    lat_top = north_lat - row0 * dj
    lat_bottom = lat_top - (out_rows - 1) * (2.0 * dj)
    warped = warp_equirect_rows_to_mercator(sub, lat_top, lat_bottom, 1086)
    rgba = colorize_mrms_reflectivity(warped)
    img = Image.fromarray(rgba, mode="RGBA").resize((2560, 1086), Image.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def pack_radar_mrms_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    if region != "north-america":
        return existing_layer, [], False
    recent = mrms_list_recent(now)
    if not recent:
        print("[radarUs] MRMS listing empty; keeping existing")
        return existing_layer, [], False
    version = str(recent[-1][0])
    if not force and existing_layer and existing_layer.get("version") == version:
        print(f"[radarUs] Already up to date at {version}; skipping")
        return existing_layer, [], False
    existing_regions = (existing_layer or {}).get("regions") or []
    existing_by_time = {
        int(f["time"]): f for f in (existing_regions[0].get("frames", []) if existing_regions else []) if "time" in f
    }
    (out_dir / "radar" / "north-america-us").mkdir(parents=True, exist_ok=True)
    written_files: list[Path] = []
    frames_meta: list[dict[str, Any]] = []
    for ts, key in recent:
        rel_path = f"radar/north-america-us/{ts}.png"
        if not force and ts in existing_by_time and existing_by_time[ts].get("file"):
            frames_meta.append(existing_by_time[ts])
            continue
        try:
            raw_gz = http_get_bytes(f"{MRMS_BUCKET}/{key}", timeout=30)
            png_bytes = pack_mrms_frame_png(raw_gz)
        except Exception as exc:
            print(f"[radarUs] Failed {key}: {exc}")
            continue
        if not png_bytes:
            continue
        dst = out_dir / rel_path
        dst.write_bytes(png_bytes)
        written_files.append(dst)
        frames_meta.append({
            "time": ts,
            "validUtc": iso_utc(datetime.fromtimestamp(ts, tz=timezone.utc)),
            "file": rel_path,
            "bytes": len(png_bytes),
        })
        print(f"[radarUs] Packed {rel_path} ({len(png_bytes) // 1024} KB)")
    if not frames_meta:
        return existing_layer, [], False
    next_expected = datetime.fromtimestamp(frames_meta[-1]["time"], tz=timezone.utc) + timedelta(minutes=4)
    region_obj = {
        "id": "north-america-us",
        "source": "noaa-mrms",
        "bounds": MRMS_BOUNDS,
        "nextExpectedAt": iso_utc(next_expected),
        "frames": frames_meta,
    }
    layer_obj = {
        "version": str(frames_meta[-1]["time"]),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(next_expected),
        "region": "north-america",
        "source": "noaa-mrms",
        "bounds": MRMS_BOUNDS,
        "frames": [],
        "regions": [region_obj],
    }
    return layer_obj, written_files, True


# ---------------------------------------------------------------------------
# Layer 2c: NOAA HRRR 3 km CONUS surface field (temp, pressure, wind, precip, reflectivity)
# ---------------------------------------------------------------------------

HRRR_BUCKET = "https://noaa-hrrr-bdp-pds.s3.amazonaws.com"
HRRR_NX, HRRR_NY = 1799, 1059
HRRR_LAT1, HRRR_LON1 = 21.138123, -122.719528
HRRR_LOV, HRRR_STD_LAT = -97.5, 38.5
HRRR_DX = 3000.0
HRRR_BOUNDS = {"lonMin": -125.0, "lonMax": -66.02, "latMin": 24.0, "latMax": 49.98}
HRRR_FHRS = [0, 1, 2]
HRRR_WANTED = {
    "TMP": "TMP:2 m above ground",
    "MSLMA": "MSLMA:mean sea level",
    "UGRD": "UGRD:10 m above ground",
    "VGRD": "VGRD:10 m above ground",
    "PRATE": "PRATE:surface",
    "REFC": "REFC:entire atmosphere",
}


def locate_hrrr_idx_fields(idx_text: str) -> dict[str, tuple[int, int]]:
    records = []
    for line in idx_text.splitlines():
        if not line.strip():
            continue
        parts = line.split(":")
        if len(parts) < 6:
            continue
        try:
            offset = int(parts[1])
        except ValueError:
            continue
        records.append((offset, parts[0], f"{parts[3]}:{parts[4]}"))
    records.sort()
    found: dict[str, tuple[int, int]] = {}
    for i, (offset, _num, key) in enumerate(records):
        if key not in HRRR_WANTED.values() or key in found:
            continue
        end = records[i + 1][0] - 1 if i + 1 < len(records) else offset + 5_000_000
        found[key] = (offset, end)
    return found


def decode_grib2_raw_values(raw: bytes) -> tuple[np.ndarray, int, int]:
    if eccodes is None:
        raise RuntimeError("eccodes Python package is required to decode GRIB2 messages")
    gid = eccodes.codes_new_from_message(raw)
    try:
        ni = int(eccodes.codes_get(gid, "Ni"))
        nj = int(eccodes.codes_get(gid, "Nj"))
        vals = eccodes.codes_get_values(gid).astype(np.float32).reshape((nj, ni))
        return vals, ni, nj
    finally:
        eccodes.codes_release(gid)


def _hrrr_xy(lon_deg: np.ndarray, lat_deg: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    deg = math.pi / 180.0
    lat1 = HRRR_STD_LAT * deg
    lon0 = HRRR_LOV * deg
    R = 6371229.0
    n = math.sin(lat1)
    F = math.cos(lat1) * (math.tan(math.pi / 4.0 + lat1 / 2.0) ** n) / n
    rho0 = R * F / (math.tan(math.pi / 4.0 + lat1 / 2.0) ** n)
    lat = lat_deg * deg
    lon = lon_deg * deg
    rho = R * F / (np.tan(math.pi / 4.0 + lat / 2.0) ** n)
    theta = n * (lon - lon0)
    x = rho * np.sin(theta)
    y = rho0 - rho * np.cos(theta)
    return x, y


def _hrrr_sample(vals: np.ndarray, cols: np.ndarray, rows: np.ndarray) -> np.ndarray:
    r = rows.astype(np.float32)
    c = cols.astype(np.float32)
    # The rectangular CONUS output bounds include small corners outside the native HRRR
    # Lambert grid. Clamp to the nearest valid native grid cell instead of writing zero: zero
    # values encoded as 0 K / 0 Pa became a purple -50 °C and 900 hPa artifact wedge.
    r = np.clip(r, 0.0, vals.shape[0] - 1.001)
    c = np.clip(c, 0.0, vals.shape[1] - 1.001)
    r0 = np.clip(np.floor(r).astype(np.int32), 0, vals.shape[0] - 2)
    c0 = np.clip(np.floor(c).astype(np.int32), 0, vals.shape[1] - 2)
    fr = np.clip(r - r0, 0.0, 1.0)
    fc = np.clip(c - c0, 0.0, 1.0)
    out = (
        vals[r0, c0] * (1 - fr) * (1 - fc) +
        vals[r0, c0 + 1] * (1 - fr) * fc +
        vals[r0 + 1, c0] * fr * (1 - fc) +
        vals[r0 + 1, c0 + 1] * fr * fc
    )
    return out.astype(np.float32)


def hrrr_target_grid() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    nx = int(round((HRRR_BOUNDS["lonMax"] - HRRR_BOUNDS["lonMin"]) / 0.03)) + 1
    ny = int(round((HRRR_BOUNDS["latMax"] - HRRR_BOUNDS["latMin"]) / 0.03)) + 1
    lons = np.linspace(HRRR_BOUNDS["lonMin"], HRRR_BOUNDS["lonMax"], nx)
    lats = np.linspace(HRRR_BOUNDS["latMin"], HRRR_BOUNDS["latMax"], ny)
    lon2d, lat2d = np.meshgrid(lons, lats)
    # Grid indices (row south->north) in the native HRRR Lambert grid.
    x, y = _hrrr_xy(lon2d, lat2d)
    x0, y0 = _hrrr_xy(np.array([HRRR_LON1]), np.array([HRRR_LAT1]))
    cols = (x - float(x0[0])) / HRRR_DX
    rows = (y - float(y0[0])) / HRRR_DX
    return cols, rows, lon2d, lat2d


def rotate_hrrr_winds_to_earth(u_grid: np.ndarray, v_grid: np.ndarray, lon_deg: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Rotates HRRR Lambert grid-relative wind components into earth east/north components."""
    n = math.sin(math.radians(HRRR_STD_LAT))
    theta = n * np.radians(lon_deg - HRRR_LOV)
    cos_t = np.cos(theta)
    sin_t = np.sin(theta)
    u_earth = u_grid * cos_t + v_grid * sin_t
    v_earth = -u_grid * sin_t + v_grid * cos_t
    return u_earth.astype(np.float32), v_earth.astype(np.float32)


def _probe_hrrr_cycle(now: datetime) -> tuple[datetime, str] | None:
    for back in range(0, 12):
        cand = now - timedelta(hours=back)
        c_date = cand.strftime("%Y%m%d")
        c_hour = cand.strftime("%H")
        idx_url = f"{HRRR_BUCKET}/hrrr.{c_date}/conus/hrrr.t{c_hour}z.wrfsfcf00.grib2.idx"
        try:
            idx = http_get_bytes(idx_url, timeout=12).decode("utf-8", errors="replace")
        except Exception:
            continue
        if "TMP:2 m above ground" in idx and "MSLMA:mean sea level" in idx:
            return cand.replace(minute=0, second=0, microsecond=0), idx_url.removesuffix(".idx")
    return None


def pack_hrrr_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    if region != "north-america":
        return existing_layer, [], False
    probed = _probe_hrrr_cycle(now)
    if probed is None:
        print("[hrrr] No HRRR cycle available; keeping existing")
        return existing_layer, [], False
    run_dt, base_url = probed
    # v2 suffix forces clients and R2 paths to refresh the earlier HRRR frames that had
    # out-of-native-grid zero-fill artifacts in the southeast/east corners.
    version = run_dt.strftime("%Y%m%d_%H") + "v3"
    if not force and existing_layer and existing_layer.get("version") == version and all(
        f in [fr.get("stepHours") for fr in existing_layer.get("frames", [])] for f in HRRR_FHRS
    ):
        print(f"[hrrr] Already up to date at {version}; skipping")
        return existing_layer, [], False
    print(f"[hrrr] Packing {version} fhrs {HRRR_FHRS}")
    cols, rows, lon2d, lat2d = hrrr_target_grid()
    (out_dir / "hrrr" / version).mkdir(parents=True, exist_ok=True)
    written_files: list[Path] = []
    frames_meta: list[dict[str, Any]] = []
    for fhr in HRRR_FHRS:
        url = base_url.replace("f00.grib2", f"f{fhr:02d}.grib2")
        try:
            idx_text = http_get_bytes(url + ".idx", timeout=12).decode("utf-8", errors="replace")
            ranges = locate_hrrr_idx_fields(idx_text)
            fields: dict[str, np.ndarray] = {}
            for key, wanted in HRRR_WANTED.items():
                if wanted not in ranges:
                    raise RuntimeError(f"missing {wanted}")
                raw = http_get_bytes(url, byte_range=ranges[wanted], timeout=30)
                vals, ni, nj = decode_grib2_raw_values(raw)
                if ni != HRRR_NX or nj != HRRR_NY:
                    raise RuntimeError(f"unexpected HRRR grid {ni}x{nj}")
                # hrrr_target_grid rows run south -> north; the 3-panel PNG (like GFS/ECMWF)
                # stores its first row at the northern edge.
                fields[key] = _hrrr_sample(vals, cols, rows)[::-1, :]
            temp_k = fields["TMP"]
            msl = fields["MSLMA"]
            if float(np.mean(msl)) < 2000.0:
                msl = msl * 100.0
            zeros = np.zeros_like(temp_k, dtype=np.float32)
            u_earth, v_earth = rotate_hrrr_winds_to_earth(fields["UGRD"], fields["VGRD"], lon2d[::-1, :])
            png_bytes = encode_gfs_3panel_png(
                temp_k=temp_k,
                pres_pa=msl,
                u_ms=u_earth,
                v_ms=v_earth,
                refc_dbz=fields["REFC"],
                prate_kg=fields["PRATE"],
                pm25_ugm3=zeros,
            )
            rel_path = f"hrrr/{version}/f{fhr:03d}.png"
            dst = out_dir / rel_path
            dst.write_bytes(png_bytes)
            written_files.append(dst)
            valid_dt = run_dt + timedelta(hours=fhr)
            frames_meta.append({
                "fhr": fhr,
                "stepHours": fhr,
                "validUtc": iso_utc(valid_dt),
                "file": rel_path,
                "bytes": len(png_bytes),
            })
            print(f"[hrrr] Packed {rel_path} ({len(png_bytes) // 1024} KB)")
        except Exception as exc:
            print(f"[hrrr] Failed fhr {fhr}: {exc}")
            continue
    have_fhrs = {int(fr["stepHours"]) for fr in frames_meta}
    if not frames_meta or any(f not in have_fhrs for f in HRRR_FHRS):
        present = sorted(have_fhrs)
        if existing_layer:
            print(f"[hrrr] Incomplete frame set {present} (need {HRRR_FHRS}); keeping existing layer")
            return existing_layer, [], False
        raise RuntimeError(f"[hrrr] Incomplete first frame set {present} (need {HRRR_FHRS})")
    next_expected = run_dt + timedelta(hours=1, minutes=35)
    layer_obj = {
        "schemaVersion": 3,
        "format": "field-png-3panel",
        "encoding": "rgb-3panel-tp-uv-radar-pm25",
        "source": "NOAA HRRR 3km (public domain)",
        "version": version,
        "runUtc": iso_utc(run_dt),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(next_expected),
        "region": region,
        "bounds": HRRR_BOUNDS,
        "ranges": {
            "tempC": [T_MIN, T_MAX],
            "pressureHpa": [P_MIN, P_MAX],
            "uMs": [UV_MIN, UV_MAX],
            "vMs": [UV_MIN, UV_MAX],
            "radarDbz": [DBZ_MIN, DBZ_MAX],
            "precipMaxMmh": PRATE_MAX,
            "pm25MaxUgm3": PM25_MAX,
        },
        "frames": frames_meta,
    }
    return layer_obj, written_files, True


# ---------------------------------------------------------------------------
# Layer 3c: DWD RADOLAN RV observed radar composite (central Europe, CC BY 4.0)
# ---------------------------------------------------------------------------

DWD_RV_BASE = "https://opendata.dwd.de/weather/radar/composite/wn"
DWD_BOUNDS = {"lonMin": 1.0, "lonMax": 19.5, "latMin": 45.5, "latMax": 56.0}


def dwd_list_recent_tars(limit: int = 4) -> list[tuple[int, str]]:
    html = http_get_bytes(f"{DWD_RV_BASE}/", timeout=20).decode("utf-8", errors="replace")
    names = re.findall(r'href="(composite_wn_(\d{8})_(\d{4})\.tar)"', html)
    entries: list[tuple[int, str]] = []
    for name, date_str, hhmm in names:
        dt = datetime.strptime(date_str + hhmm, "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
        entries.append((int(dt.timestamp()), name))
    entries = sorted(set(entries))
    return entries[-limit:]


def pack_dwd_rv_frame_png(h5_bytes: bytes) -> bytes | None:
    import io
    import tarfile
    import numpy as np
    from pyproj import Transformer
    with tarfile.open(fileobj=io.BytesIO(h5_bytes), mode="r:*") as tf:
        member = None
        for m in tf.getmembers():
            if m.name.endswith("_000-hd5"):
                member = m
                break
        if member is None:
            return None
        raw_h5 = tf.extractfile(member).read()
    import h5py
    with h5py.File(io.BytesIO(raw_h5), "r") as f:
        data = f["dataset1/data1/data"][:]
        what = f["dataset1/data1/what"].attrs
        gain = float(what["gain"]); offset = float(what["offset"])
        where = f["where"].attrs
        projdef = where["projdef"].decode()
        ul_lon = float(where["UL_lon"]); ul_lat = float(where["UL_lat"])
        lr_lon = float(where["LR_lon"]); lr_lat = float(where["LR_lat"])
        ll_lon = float(where["LL_lon"]); ll_lat = float(where["LL_lat"])
        xsize = int(where["xsize"]); ysize = int(where["ysize"])
    dbz = data.astype(np.float32) * gain + offset
    dbz[data == 0] = -99.0
    dbz[data == 65535] = -99.0
    dbz[data == 4294967295] = -99.0
    nx = int(round((DWD_BOUNDS["lonMax"] - DWD_BOUNDS["lonMin"]) / 0.02)) + 1
    ny = int(round((DWD_BOUNDS["latMax"] - DWD_BOUNDS["latMin"]) / 0.02)) + 1
    lons = np.linspace(DWD_BOUNDS["lonMin"], DWD_BOUNDS["lonMax"], nx)
    lats = np.linspace(DWD_BOUNDS["latMin"], DWD_BOUNDS["latMax"], ny)
    lon2d, lat2d = np.meshgrid(lons, lats)
    tr = Transformer.from_crs("EPSG:4326", projdef, always_xy=True)
    x, y = tr.transform(lon2d, lat2d)
    x_ul, y_ul = tr.transform(ul_lon, ul_lat)
    x_lr, y_lr = tr.transform(lr_lon, lr_lat)
    x_ll, y_ll = tr.transform(ll_lon, ll_lat)
    sx = (x_lr - x_ul) / max(1, xsize - 1)
    sy = (y_ll - y_ul) / max(1, ysize - 1)
    cols = (x - x_ul) / sx
    rows = (y - y_ul) / sy
    r = rows.astype(np.float32); c = cols.astype(np.float32)
    valid = (r >= 0) & (r <= ysize - 1) & (c >= 0) & (c <= xsize - 1)
    r0 = np.clip(np.floor(r).astype(np.int32), 0, ysize - 2)
    c0 = np.clip(np.floor(c).astype(np.int32), 0, xsize - 2)
    fr = np.clip(r - r0, 0.0, 1.0); fc = np.clip(c - c0, 0.0, 1.0)
    sample = (
        dbz[r0, c0] * (1 - fr) * (1 - fc) +
        dbz[r0, c0 + 1] * (1 - fr) * fc +
        dbz[r0 + 1, c0] * fr * (1 - fc) +
        dbz[r0 + 1, c0 + 1] * fr * fc
    )
    sample = np.where(valid, sample, -99.0).astype(np.float32)
    north_first = sample[::-1, :]
    warped = warp_equirect_rows_to_mercator(
        north_first, DWD_BOUNDS["latMax"], DWD_BOUNDS["latMin"], north_first.shape[0]
    )
    rgba = colorize_mrms_reflectivity(warped)
    img = Image.fromarray(rgba, mode="RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def pack_radar_dwd_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    if region != "europe":
        return existing_layer, [], False
    recent = dwd_list_recent_tars(4)
    if not recent:
        print("[radarEu] No DWD RV files found; keeping existing")
        return existing_layer, [], False
    version = str(recent[-1][0])
    if not force and existing_layer and existing_layer.get("version") == version:
        print(f"[radarEu] Already up to date at {version}; skipping")
        return existing_layer, [], False
    existing_regions = (existing_layer or {}).get("regions") or []
    existing_by_time = {
        int(f["time"]): f for f in (existing_regions[0].get("frames", []) if existing_regions else []) if "time" in f
    }
    (out_dir / "radar" / "europe-dwd").mkdir(parents=True, exist_ok=True)
    written_files: list[Path] = []
    frames_meta: list[dict[str, Any]] = []
    for ts, name in recent:
        rel_path = f"radar/europe-dwd/{ts}.png"
        if not force and ts in existing_by_time and existing_by_time[ts].get("file"):
            frames_meta.append(existing_by_time[ts])
            continue
        try:
            tar_bytes = http_get_bytes(f"{DWD_RV_BASE}/{name}", timeout=30)
            png_bytes = pack_dwd_rv_frame_png(tar_bytes)
        except Exception as exc:
            print(f"[radarEu] Failed {name}: {exc}")
            continue
        if not png_bytes:
            continue
        dst = out_dir / rel_path
        dst.write_bytes(png_bytes)
        written_files.append(dst)
        frames_meta.append({
            "time": ts,
            "validUtc": iso_utc(datetime.fromtimestamp(ts, tz=timezone.utc)),
            "file": rel_path,
            "bytes": len(png_bytes),
        })
        print(f"[radarEu] Packed {rel_path} ({len(png_bytes) // 1024} KB)")
    if not frames_meta:
        return existing_layer, [], False
    next_expected = datetime.fromtimestamp(frames_meta[-1]["time"], tz=timezone.utc) + timedelta(minutes=6)
    region_obj = {
        "id": "europe-dwd",
        "source": "dwd-radolan-rv",
        "bounds": DWD_BOUNDS,
        "nextExpectedAt": iso_utc(next_expected),
        "frames": frames_meta,
    }
    layer_obj = {
        "version": str(frames_meta[-1]["time"]),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(next_expected),
        "region": "europe",
        "source": "dwd-radolan-rv",
        "bounds": DWD_BOUNDS,
        "frames": [],
        "regions": [region_obj],
    }
    return layer_obj, written_files, True


# ---------------------------------------------------------------------------

def radar_stitch_remaining() -> float | None:
    return None if _RADAR_STITCH_DEADLINE is None else _RADAR_STITCH_DEADLINE - time.monotonic()


def stitch_rainviewer_frame(host: str, frame_path: str, cfg: dict[str, Any]) -> bytes | None:
    xs = range(cfg["xMin"], cfg["xMax"] + 1)
    ys = range(cfg["yMin"], cfg["yMax"] + 1)
    zoom = cfg["zoom"]
    tiles_xy = [(col, row, tx, ty) for row, ty in enumerate(ys) for col, tx in enumerate(xs)]
    thread_local = threading.local()

    def tile_session() -> requests.Session:
        sess = getattr(thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": "SynopticWallpaperFeedPacker/1.0"})
            thread_local.session = sess
        return sess

    def fetch_tile(item: tuple[int, int, int, int]) -> tuple[int, int, str, bytes | None]:
        col, row, tx, ty = item
        url = f"{host}{frame_path}/512/{zoom}/{tx}/{ty}/2/0_0.png"
        last_error = "unknown"
        for attempt in range(4):
            remaining = radar_stitch_remaining()
            if remaining is not None and remaining <= 0:
                last_error = "stitch_budget_exhausted"
                break
            timeout = 15.0 if remaining is None else max(1.0, min(15.0, remaining))
            try:
                response = tile_session().get(url, timeout=timeout)
                if response.status_code == 200 and response.content:
                    return col, row, "ok", response.content
                last_error = f"HTTP {response.status_code}"
                # RainViewer's public tile cache rate-limits bursts; back off and retry.
                if response.status_code not in (429, 500, 502, 503, 504) and response.status_code != 404:
                    break
            except requests.RequestException as exc:
                last_error = type(exc).__name__
            if attempt < 3:
                delay = 0.8 * (2 ** attempt) + 0.15 * (col + row + tx + ty) % 0.7
                remaining = radar_stitch_remaining()
                if remaining is not None:
                    if remaining <= 0:
                        break
                    delay = min(delay, remaining)
                time.sleep(delay)
        return col, row, last_error, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch_tile, tiles_xy))

    failed = [(col, row, err) for col, row, err, b in results if b is None]
    if failed:
        print(f"[radar:stitch] {len(failed)}/{len(tiles_xy)} tile(s) failed for {frame_path}: {failed[:4]}")
        return None

    canvas = Image.new("RGBA", (len(xs) * 512, len(ys) * 512), (0, 0, 0, 0))
    for col, row, _status, raw in results:
        assert raw is not None
        tile = Image.open(io.BytesIO(raw)).convert("RGBA")
        canvas.paste(tile, (col * 512, row * 512))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def remote_immutable_asset_bytes(rel_path: str) -> int | None:
    """Returns size of an already-published immutable radar frame, if present.

    Manifests can be rebuilt or a layer re-enabled after a reset; reusing the existing
    timestamped object avoids re-stitching every historical frame and tripping upstream
    tile rate limits.
    """
    if r2_configured():
        bucket = os.environ.get("R2_BUCKET", "").strip()
        try:
            head = r2_client().head_object(Bucket=bucket, Key=rel_path)
            size = int(head.get("ContentLength") or 0)
            return size if size > 500 else None
        except Exception:
            return None
    state_url = os.environ.get("FEED_PUBLIC_BASE_URL", "").strip()
    if not state_url:
        return None
    try:
        response = SESSION.head(f"{state_url.rstrip('/')}/{rel_path.lstrip('/')}", timeout=12, allow_redirects=True)
        if response.status_code == 200:
            size = int(response.headers.get("Content-Length") or 0)
            return size if size > 500 else None
    except requests.RequestException:
        pass
    return None


def pack_radar_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    global _RADAR_STITCH_DEADLINE
    slots = RADAR_REGIONS.get(region)
    if not slots:
        print(f"[radar:{region}] No radar packer configured for this region; skipping")
        return existing_layer, [], False
    if _RADAR_STITCH_DEADLINE is None:
        _RADAR_STITCH_DEADLINE = time.monotonic() + RADAR_STITCH_BUDGET_SECONDS
    meta = json.loads(http_get_bytes(RAINVIEWER_META, timeout=12).decode("utf-8"))
    host = meta["host"]
    past = meta.get("radar", {}).get("past", [])
    if not past:
        print("[radar] RainViewer returned empty past list; keeping existing")
        return existing_layer, [], False

    recent = past[-4:]
    latest_time = int(recent[-1]["time"])
    version = str(latest_time)
    slot_ids = [
        f"{slot['id']}-{slot['assetVersion']}" if slot.get("assetVersion") else slot["id"]
        for slot in slots
    ]
    existing_regions = {
        r.get("id"): r for r in (existing_layer or {}).get("regions", []) if isinstance(r, dict) and r.get("id")
    }

    def slot_has_latest(sid: str) -> bool:
        frames = (existing_regions.get(sid) or {}).get("frames") or []
        return any(isinstance(f, dict) and f.get("time") == latest_time for f in frames)

    if (
        not force
        and existing_layer
        and existing_layer.get("version") == version
        and all(slot_has_latest(sid) for sid in slot_ids)
    ):
        print(f"[radar:{region}] Already up to date at {version}; skipping tile stitching")
        return existing_layer, [], False

    next_expected = datetime.fromtimestamp(latest_time, tz=timezone.utc) + timedelta(minutes=12)
    next_expected_iso = iso_utc(next_expected)
    written_files: list[Path] = []
    region_objs: list[dict[str, Any]] = []

    for slot in slots:
        base_slot_id = slot["id"]
        asset_ver = str(slot.get("assetVersion") or "").strip()
        slot_id = f"{base_slot_id}-{asset_ver}" if asset_ver else base_slot_id
        rel_dir = f"radar/{base_slot_id}/{asset_ver}" if asset_ver else f"radar/{base_slot_id}"
        existing_frames = {
            int(f["time"]): f for f in (existing_regions.get(slot_id) or {}).get("frames", []) if "time" in f
        }
        (out_dir / rel_dir).mkdir(parents=True, exist_ok=True)
        frames_meta: list[dict[str, Any]] = []
        for item in recent:
            ts = int(item["time"])
            rel_path = f"{rel_dir}/{ts}.png"
            if not force and ts in existing_frames and existing_frames[ts].get("file"):
                frames_meta.append(existing_frames[ts])
                continue
            dst = out_dir / rel_path
            if not force:
                existing_bytes = dst.stat().st_size if dst.exists() else 0
                if existing_bytes <= 500:
                    existing_bytes = remote_immutable_asset_bytes(rel_path) or 0
                if existing_bytes > 500:
                    # Another region (e.g. Mediterranean sharing europe-west/east slots) already
                    # stitched this immutable timestamp, or a published R2 object survived a reset.
                    frames_meta.append({
                        "time": ts,
                        "validUtc": iso_utc(datetime.fromtimestamp(ts, tz=timezone.utc)),
                        "file": rel_path,
                        "bytes": existing_bytes,
                    })
                    continue
            remaining = radar_stitch_remaining()
            if remaining is not None and remaining <= 0:
                print(f"[radar:{slot_id}] Stitch budget exhausted for {ts}; keeping existing frames")
                continue
            png_bytes = stitch_rainviewer_frame(host, item["path"], slot)
            if png_bytes is None:
                print(f"[radar:{slot_id}] Incomplete tile batch for {ts}; skipping frame")
                continue
            dst.write_bytes(png_bytes)
            written_files.append(dst)
            frames_meta.append({
                "time": ts,
                "validUtc": iso_utc(datetime.fromtimestamp(ts, tz=timezone.utc)),
                "file": rel_path,
                "bytes": len(png_bytes),
            })
            print(f"[radar:{slot_id}] Stitched {rel_path} ({len(png_bytes) // 1024} KB)")
        # Never shrink a slot when a forced rebuild or transient tile failure skipped a frame
        # that was already published at the same timestamp.
        have_times = {int(f["time"]) for f in frames_meta}
        for item in recent:
            ts = int(item["time"])
            if ts not in have_times and ts in existing_frames and existing_frames[ts].get("file"):
                frames_meta.append(existing_frames[ts])
                have_times.add(ts)
        frames_meta.sort(key=lambda f: int(f["time"]))
        if not frames_meta:
            # Keep the previously published slot rather than dropping it from the manifest.
            if slot_id in existing_regions:
                print(f"[radar:{slot_id}] No new frames; keeping existing slot metadata")
                region_objs.append(existing_regions[slot_id])
            continue
        region_objs.append({
            "id": slot_id,
            "source": "rainviewer",
            "bounds": slot["bounds"],
            "nextExpectedAt": next_expected_iso,
            "frames": frames_meta,
        })

    if not region_objs:
        return existing_layer, [], False

    primary = region_objs[0]
    layer_obj = {
        "version": str(primary["frames"][-1]["time"]),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": next_expected_iso,
        "region": region,
        "source": "rainviewer",
        "bounds": primary["bounds"],
        "frames": primary["frames"],
        "regions": region_objs,
    }
    return layer_obj, written_files, True


# Layer 4: CMA Active Typhoon Tracks
# ---------------------------------------------------------------------------

def unwrap_jsonp(raw: str) -> dict[str, Any]:
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Invalid NMC JSONP payload")
    return json.loads(raw[start : end + 1])


def parse_nmc_view(raw_text: str) -> dict[str, Any] | None:
    obj = unwrap_jsonp(raw_text)
    ty = obj.get("typhoon")
    if not isinstance(ty, list) or len(ty) < 9:
        return None
    pts_arr = ty[8] or []
    if not pts_arr:
        return None

    past = []
    last_rad7 = 200
    last_rad10 = 70
    last_forecast = []

    for pt in pts_arr:
        if not isinstance(pt, list) or len(pt) < 8:
            continue
        try:
            lon = float(pt[4])
            lat = float(pt[5])
        except (TypeError, ValueError):
            continue
        intensity = str(pt[3] or "TS")
        pressure = int(pt[6] or 995)
        wind = int(pt[7] or 20)
        past.append({"lon": lon, "lat": lat, "p": pressure, "w": wind, "i": intensity, "h": 0})

        if len(pt) > 10 and isinstance(pt[10], list):
            for ring in pt[10]:
                if isinstance(ring, list) and len(ring) >= 5:
                    tag = str(ring[0] or "")
                    avg_km = sum(int(ring[k] or 0) for k in range(1, 5)) // 4
                    if avg_km > 0:
                        if tag.startswith("30"):
                            last_rad7 = avg_km
                        elif tag.startswith("50"):
                            last_rad10 = avg_km

        if len(pt) > 11 and isinstance(pt[11], dict):
            babj = pt[11].get("BABJ")
            if not babj and pt[11]:
                babj = next(iter(pt[11].values()))
            if isinstance(babj, list) and babj:
                fc_list = []
                for fp in babj:
                    if not isinstance(fp, list) or len(fp) < 8:
                        continue
                    try:
                        lead_h = int(fp[0])
                        flon = float(fp[2])
                        flat = float(fp[3])
                    except (TypeError, ValueError):
                        continue
                    if lead_h <= 0:
                        continue
                    fc_list.append({
                        "lon": flon,
                        "lat": flat,
                        "p": int(fp[4] or pressure),
                        "w": int(fp[5] or wind),
                        "i": str(fp[7] or intensity),
                        "h": lead_h,
                    })
                if fc_list:
                    last_forecast = sorted(fc_list, key=lambda x: x["h"])

    if not past:
        return None
    latest = past[-1]
    return {
        "id": str(ty[0] or ""),
        "enName": str(ty[1] or "").strip(),
        "cnName": str(ty[2] or "").strip(),
        "code": str(ty[3] or "").strip(),
        "isActive": True,
        "currentLon": latest["lon"],
        "currentLat": latest["lat"],
        "pressureHpa": latest["p"],
        "windMs": latest["w"],
        "intensity": latest["i"],
        "windRadius7Km": last_rad7,
        "windRadius10Km": last_rad10,
        "isSyntheticGfs": False,
        "pastPoints": past,
        "forecastPoints": last_forecast,
    }


def pack_typhoons_layer(
    now: datetime,
    existing_layer: dict[str, Any] | None,
    out_dir: Path,
    force: bool,
    region: str = DEFAULT_REGION,
) -> tuple[dict[str, Any] | None, list[Path], bool]:
    if region not in (DEFAULT_REGION, "southeast-asia"):
        return existing_layer, [], False
    list_raw = http_get_bytes(NMC_TYPHOON_LIST, timeout=12).decode("utf-8", errors="replace")
    list_obj = unwrap_jsonp(list_raw)
    if "typhoonList" not in list_obj or not isinstance(list_obj.get("typhoonList"), list):
        print("[typhoons] NMC list response has no typhoonList; keeping existing layer")
        return existing_layer, [], False
    ty_list = list_obj["typhoonList"]
    active_ids = [
        str(item[0]).strip()
        for item in ty_list
        if isinstance(item, list) and len(item) > 7 and str(item[7]).lower() == "start" and str(item[0]).strip()
    ][:4]

    tracks = []
    failed_tracks = 0
    for tid in active_ids:
        try:
            view_raw = http_get_bytes(f"{NMC_TYPHOON_VIEW}{tid}", timeout=12).decode("utf-8", errors="replace")
            parsed = parse_nmc_view(view_raw)
            if parsed:
                tracks.append(parsed)
            else:
                failed_tracks += 1
        except Exception as exc:
            failed_tracks += 1
            print(f"[typhoons] Failed fetching track {tid}: {exc}")
    if active_ids and failed_tracks > 0:
        print(f"[typhoons] Incomplete active track fetch ({failed_tracks} failed); keeping existing layer")
        return existing_layer, [], False

    payload = json.dumps(tracks, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:12]

    # The R2 lifecycle rule deletes every object older than 3 days. Content-addressed paths kept
    # the same key for an unchanged (often empty) typhoon payload, so the packer skipped uploads
    # until the object silently expired and manifests pointed at a 404. Put the UTC date in the
    # path so unchanged data is still republished once per day at a fresh immutable URL, while
    # repeated runs during the same day remain upload-free.
    day = now.strftime("%Y%m%d")
    rel_path = f"typhoons/{day}/{digest}.json"
    existing_file = _relative_asset_path(str(existing_layer.get("file") or "")) if existing_layer else ""
    if not force and existing_layer and existing_layer.get("version") == digest and existing_file == rel_path:
        print(f"[typhoons] Unchanged (active={len(tracks)}, hash={digest}, day={day}); skipping upload")
        return existing_layer, [], False

    dst = out_dir / rel_path
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(payload)
    next_expected = now + timedelta(minutes=30 if tracks else 180)
    layer_obj = {
        "version": digest,
        "activeCount": len(tracks),
        "publishedAt": iso_utc(now),
        "nextExpectedAt": iso_utc(next_expected),
        "file": rel_path,
    }
    print(f"[typhoons] Packed {rel_path} (active={len(tracks)})")
    return layer_obj, [dst], True


# ---------------------------------------------------------------------------
# Upload to S3 / Cloudflare R2
# ---------------------------------------------------------------------------

def upload_to_r2(out_dir: Path, files: list[Path], manifest_plan: dict[str, dict[str, Any]] | None = None) -> None:
    endpoint = os.environ.get("R2_ENDPOINT", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    if not (endpoint and bucket and access_key and secret_key):
        print("[upload] R2 credentials not set; skipping remote upload (files kept in out-dir)")
        return
    if boto3 is None:
        raise RuntimeError("boto3 is required for R2 upload")

    client = r2_conditional_client()
    plan_by_key = manifest_plan or {}

    # Upload immutable versioned assets first, then manifest.json / gfs_latest.json last (atomic flip)
    def sort_key(p: Path) -> int:
        return 1 if p.name in ("manifest.json", "gfs_latest.json", RETENTION_FILE) else 0

    for file_path in sorted(files, key=sort_key):
        rel_key = file_path.relative_to(out_dir).as_posix()
        if file_path.name == "manifest.json" and rel_key in plan_by_key:
            upload_manifest_conditional(client, bucket, rel_key, file_path, plan_by_key[rel_key])
            continue
        is_manifest = file_path.name in ("manifest.json", "gfs_latest.json", RETENTION_FILE)
        if file_path.suffix == ".json":
            content_type = "application/json; charset=utf-8"
        elif file_path.suffix == ".png":
            content_type = "image/png"
        elif file_path.suffix == ".gz":
            content_type = "application/gzip"
        else:
            content_type = "application/octet-stream"

        cache_control = "public, max-age=60" if is_manifest else "public, max-age=604800, immutable"
        client.upload_file(
            str(file_path),
            bucket,
            rel_key,
            ExtraArgs={"ContentType": content_type, "CacheControl": cache_control},
        )
        print(f"[upload] s3://{bucket}/{rel_key} ({cache_control})")


# How long an asset stays on disk after the active manifest stops referencing it. CDN edges can
# keep serving an older manifest for a while (jsDelivr branch URLs cache for 12 hours), and those
# cached manifests still point at the previous cycle's files. Deleting them immediately turns those
# clients into HTTP 404s, so prune keeps a grace window before removing old cycles and radar frames.
RETENTION_FILE = "retention.json"
RETENTION_TTL_SECONDS = (
    ("radar/", 2 * 60 * 60),
    ("gfs/", 24 * 60 * 60),
    ("ecmwf/", 24 * 60 * 60),
    ("hrrr/", 24 * 60 * 60),
    ("typhoons/", 24 * 60 * 60),
)
RETENTION_DEFAULT_TTL_SECONDS = 60 * 60


def _retention_ttl(rel: str) -> int:
    for prefix, ttl in RETENTION_TTL_SECONDS:
        if rel.startswith(prefix):
            return ttl
    return RETENTION_DEFAULT_TTL_SECONDS


def _relative_asset_path(file_value: str) -> str:
    """Turns an absolute CDN asset URL back into its repo-relative path."""
    if file_value.startswith("http://") or file_value.startswith("https://"):
        for marker in ("gfs/", "ecmwf/", "hrrr/", "radar/", "typhoons/"):
            idx = file_value.find("/" + marker)
            if idx >= 0:
                return file_value[idx + 1:]
    return file_value


def _iter_manifest_frames(layer: dict[str, Any]):
    """Yields legacy top-level frames plus any regional radar slot frames."""
    for frame in layer.get("frames", []):
        if isinstance(frame, dict):
            yield frame
    for region in layer.get("regions", []) or []:
        if not isinstance(region, dict):
            continue
        for frame in region.get("frames", []):
            if isinstance(frame, dict):
                yield frame


def _manifest_referenced_files(manifest: dict[str, Any]) -> set[str]:
    referenced: set[str] = set()
    layers = manifest.get("layers", {})
    for key in ("gfs", "ecmwfTemp", "ecmwfModel", "hrrr", "radar", "radarUs", "radarEu"):
        layer = layers.get(key)
        if isinstance(layer, dict):
            for frame in _iter_manifest_frames(layer):
                if frame.get("file"):
                    referenced.add(_relative_asset_path(str(frame["file"])))
    typhoons = layers.get("typhoons")
    if isinstance(typhoons, dict) and typhoons.get("file"):
        referenced.add(_relative_asset_path(str(typhoons["file"])))
    return referenced


def apply_asset_base(manifest: dict[str, Any], asset_base: str) -> dict[str, Any]:
    """Publishes immutable assets under a separate CDN origin while keeping manifests source-relative."""
    base = asset_base.strip().rstrip("/")

    def rewrite(file_value: str) -> str:
        rel = _relative_asset_path(file_value).lstrip("/")
        return f"{base}/{rel}" if base else rel

    published = copy.deepcopy(manifest)
    layers = published.get("layers", {})
    for key in ("gfs", "ecmwfTemp", "ecmwfModel", "hrrr", "radar", "radarUs", "radarEu"):
        layer = layers.get(key)
        if isinstance(layer, dict):
            for frame in _iter_manifest_frames(layer):
                if frame.get("file"):
                    frame["file"] = rewrite(str(frame["file"]))
    typhoons = layers.get("typhoons")
    if isinstance(typhoons, dict) and typhoons.get("file"):
        typhoons["file"] = rewrite(str(typhoons["file"]))
    return published


def prune_unreferenced_files(
    out_dir: Path,
    manifest: dict[str, Any],
    previous_manifest: dict[str, Any] | None = None,
    now_epoch: float | None = None,
) -> Path:
    """Deletes expired files while keeping a grace window for cached manifests (keeps feed-data compact)."""
    now = time.time() if now_epoch is None else now_epoch
    keep: set[str] = {"manifest.json", "gfs_latest.json", RETENTION_FILE, ".nojekyll"}
    referenced = _manifest_referenced_files(manifest)
    for region in (manifest.get("regions") or {}).values():
        if isinstance(region, dict) and region.get("manifest"):
            keep.add(str(region["manifest"]).lstrip("/"))
    for shard_path in sorted(out_dir.glob("regions/*/manifest.json")):
        keep.add(shard_path.relative_to(out_dir).as_posix())
        try:
            shard = json.loads(shard_path.read_text(encoding="utf-8"))
            referenced |= _manifest_referenced_files(shard)
        except (OSError, ValueError):
            pass
    keep |= referenced

    retention_path = out_dir / RETENTION_FILE
    try:
        previous = json.loads(retention_path.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            previous = {}
    except (OSError, ValueError):
        previous = {}
    expiry: dict[str, float] = {}
    for rel, expire_at in previous.items():
        if isinstance(expire_at, (int, float)):
            expiry[str(rel)] = float(expire_at)

    # Refresh the grace window for the active manifest and for the manifest that was cached before
    # this publish, so a client holding that older CDN snapshot can still fetch its assets.
    current_and_previous = set(referenced)
    if previous_manifest:
        current_and_previous |= _manifest_referenced_files(previous_manifest)
    for rel in current_and_previous:
        expiry[rel] = max(expiry.get(rel, 0.0), now + _retention_ttl(rel))
    expiry = {rel: ts for rel, ts in expiry.items() if ts > now}

    removed = 0
    for path in list(out_dir.rglob("*")):
        if path.is_dir() or ".git" in path.parts:
            continue
        rel = path.relative_to(out_dir).as_posix()
        if rel not in keep and rel not in expiry:
            path.unlink(missing_ok=True)
            removed += 1
    for d in sorted((p for p in out_dir.rglob("*") if p.is_dir() and ".git" not in p.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass
    retention_path.write_text(json.dumps(dict(sorted(expiry.items())), indent=2), encoding="utf-8")
    if removed:
        print(f"[prune] Removed {removed} stale file(s); kept {len(expiry)} retained asset(s)")
    else:
        print(f"[prune] No stale files; kept {len(expiry)} retained asset(s)")
    return retention_path


def main() -> int:
    parser = argparse.ArgumentParser(description="SynopticWallpaper unified feed packager")
    parser.add_argument(
        "--layers",
        default="gfs,fronts,ecmwf,ecmwfmodel,hrrr,radar,radarus,radareu,typhoons",
        help="Comma-separated layers to check/pack: gfs,fronts,ecmwf,ecmwfmodel,hrrr,radar,radarus,radareu,typhoons",
    )
    parser.add_argument(
        "--regions",
        default=os.environ.get("FEED_REGIONS", "east-asia,north-america,europe,oceania,southeast-asia,mediterranean,central-asia"),
        help="Comma-separated region ids to pack: east-asia,north-america",
    )
    parser.add_argument("--out-dir", default="dist", help="Local output directory")
    parser.add_argument(
        "--state-url",
        default=os.environ.get("FEED_PUBLIC_BASE_URL", ""),
        help="Public base URL to fetch existing manifest.json for freshness comparison",
    )
    parser.add_argument("--force", action="store_true", help="Repack even if version matches existing manifest")
    parser.add_argument("--upload", action="store_true", help="Upload changed files to R2/S3 if credentials are set")
    parser.add_argument("--prune", action="store_true", help="Remove stale files from out-dir not in manifest")
    args = parser.parse_args()

    global _RADAR_STITCH_DEADLINE
    _RADAR_STITCH_DEADLINE = None
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    requested_layers = {x.strip().lower() for x in args.layers.split(",") if x.strip()}
    requested_regions = [x.strip().lower() for x in args.regions.split(",") if x.strip()]
    now = utc_now()
    state_url = args.state_url.strip() or None
    asset_base = os.environ.get("FEED_ASSET_BASE_URL", "")

    loaded_root, root_existed = load_existing_manifest(out_dir, state_url)
    root_manifest = copy.deepcopy(loaded_root) if loaded_root is not None else {"schemaVersion": 1, "layers": {}}
    if isinstance(root_manifest.get("layers"), dict):
        root_manifest["layers"].pop("radarSg", None)
    previous_manifest = copy.deepcopy(root_manifest)
    root_regions = copy.deepcopy(root_manifest.get("regions")) if isinstance(root_manifest.get("regions"), dict) else {}
    changed_files: list[Path] = []
    any_changed = False
    errors: list[str] = []
    layer_attempts = 0
    layer_successes = 0
    manifest_plan: dict[str, dict[str, Any]] = {}
    changed_keys_by_region: dict[str, set[str]] = {}

    runners = [
        ("gfs", "gfs", pack_gfs_layer),
        ("fronts", "fronts", pack_fronts_layer),
        ("ecmwf", "ecmwfTemp", pack_ecmwf_layer),
        ("ecmwfmodel", "ecmwfModel", pack_ecmwf_model_layer),
        ("hrrr", "hrrr", pack_hrrr_layer),
        ("radar", "radar", pack_radar_layer),
        ("radarus", "radarUs", pack_radar_mrms_layer),
        ("radareu", "radarEu", pack_radar_dwd_layer),
        ("typhoons", "typhoons", pack_typhoons_layer),
    ]

    for region in requested_regions:
        if region not in REGIONS:
            print(f"[manifest] Unknown region {region!r}; skipping", file=sys.stderr)
            continue
        loaded_region, region_existed = load_existing_region_manifest(out_dir, state_url, region, root_manifest)
        if loaded_region is not None:
            region_manifest = loaded_region
        else:
            region_manifest = {"schemaVersion": 2, "region": region, "layers": {}}
            if region == DEFAULT_REGION and isinstance(root_manifest.get("layers"), dict):
                # Legacy migration: first v2 shard seeds from the old top-level East Asia layers.
                region_manifest["layers"] = copy.deepcopy(root_manifest["layers"])
        layers = region_manifest.setdefault("layers", {})
        region_changed = False
        changed_manifest_keys: set[str] = set()
        # Retired Singapore NEA radar layer: keep all V1/V2 manifests free of it.
        if layers.pop("radarSg", None) is not None:
            region_changed = True
            any_changed = True
            changed_manifest_keys.add("radarSg")
        for cli_name, manifest_key, fn in runners:
            if cli_name not in requested_layers:
                continue
            layer_attempts += 1
            try:
                updated_layer, files, changed = fn(
                    now, layers.get(manifest_key), out_dir, args.force, region=region
                )
                layer_successes += 1
                if updated_layer is not None:
                    layers[manifest_key] = updated_layer
                if changed:
                    region_changed = True
                    any_changed = True
                    changed_files.extend(files)
                    changed_manifest_keys.add(manifest_key)
            except Exception as exc:
                errors.append(f"{cli_name}:{region}: {exc}")
                print(f"[{cli_name}:{region}] ERROR: {exc}", file=sys.stderr)
        changed_keys_by_region[region] = changed_manifest_keys

        shard_path = out_dir / region_manifest_rel(region)
        shard_changed = region_changed or not region_existed
        if shard_changed:
            region_manifest["schemaVersion"] = 2
            region_manifest["region"] = region
            region_manifest["label"] = REGIONS[region]["label"]
            region_manifest["bounds"] = region_bounds(region)
            region_manifest["generatedAt"] = iso_utc(now)
            shard_path.parent.mkdir(parents=True, exist_ok=True)
            published_shard = apply_asset_base(region_manifest, asset_base)
            shard_path.write_text(json.dumps(published_shard, ensure_ascii=False, indent=2), encoding="utf-8")
            changed_files.append(shard_path)
            manifest_plan[region_manifest_rel(region)] = {
                "kind": "region",
                "region": region,
                "layer_keys": sorted(changed_manifest_keys) if region_existed else sorted(layers.keys()),
            }
        root_regions[region] = {
            "id": region,
            "label": REGIONS[region]["label"],
            "bounds": region_bounds(region),
            "manifest": region_manifest_rel(region),
        }
        if region == DEFAULT_REGION:
            # Legacy clients read only the top-level East Asia layers.
            root_manifest["layers"] = copy.deepcopy(region_manifest.get("layers", {}))
        print(f"[manifest] Region {region}: {'updated' if shard_changed else 'unchanged'}")

    root_manifest["schemaVersion"] = 2
    root_manifest["defaultRegion"] = DEFAULT_REGION
    root_manifest["regions"] = root_regions
    # The root manifest only changes when the region index or legacy East-Asia mirror changes.
    # A radar/model update inside a non-default shard must not invalidate every client's root ETag.
    root_changed = (
        not root_existed
        or previous_manifest.get("schemaVersion") != 2
        or previous_manifest.get("defaultRegion") != DEFAULT_REGION
        or previous_manifest.get("regions") != root_regions
        or previous_manifest.get("layers") != root_manifest.get("layers")
    )
    if root_changed:
        root_manifest["generatedAt"] = iso_utc(now)
        manifest_path = out_dir / "manifest.json"
        published_manifest = apply_asset_base(root_manifest, asset_base)
        manifest_path.write_text(json.dumps(published_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        changed_files.append(manifest_path)
        root_changed_keys = changed_keys_by_region.get(DEFAULT_REGION, set()) if DEFAULT_REGION in requested_regions else set()
        manifest_plan["manifest.json"] = {"kind": "root", "layer_keys": sorted(root_changed_keys)}

    marker = out_dir.parent / ".feed_changed"
    marker.unlink(missing_ok=True)

    if any_changed or root_changed or changed_files:
        if args.prune:
            retention_path = prune_unreferenced_files(out_dir, root_manifest, previous_manifest=previous_manifest)
            changed_files.append(retention_path)
        marker.write_text("1", encoding="utf-8")
        print(f"[manifest] Staged {len(changed_files)} file(s)")
        if args.upload:
            upload_to_r2(out_dir, changed_files, manifest_plan)
    else:
        print("[manifest] No upstream layer changed; zero files written or uploaded.")

    if errors:
        detail = "; ".join(errors)
        if layer_attempts > 0 and layer_successes == 0:
            print(f"[manifest] All attempted layers failed ({len(errors)} error(s)): {detail}", file=sys.stderr)
            return 1
        # Partial success: keep the published layers and mark the run with an annotation
        # instead of turning the whole workflow red (one upstream timeout must not hide
        # that the other layers were updated successfully).
        print(f"::warning title=Partial feed failure::Completed with {len(errors)} layer error(s) while {layer_successes} succeeded: {detail}")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
