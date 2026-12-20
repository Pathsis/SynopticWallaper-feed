// Cloudflare Worker: versioned data-plane gateway for SynopticWallpaper.
//
// API versions:
//   /v1/* -> legacy combined feed (includes RainViewer `radar`; current default when enhancement ON)
//   /v2/* -> feed without RainViewer `radar` (used when enhancement OFF; keeps radarUs/radarEu)
// Singapore NEA `radarSg` is retired and stripped/blocked in both versions. V1/V2 proxy the public feed.
//
// Current stage: unauthenticated, proxying the existing edge-cached public feed.
// Later commercial stage: verify Play entitlement/device token here and read private R2.

const API_VERSIONS = new Set(["v1", "v2"]);

function jsonResponse(body, status = 200, version = "v1") {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-API-Version": version,
    },
  });
}

function etagMatches(ifNoneMatch, etagValue) {
  if (!ifNoneMatch || !etagValue) return false;
  const raw = ifNoneMatch.trim().replace(/^W\//, "").replace(/^"|"$/g, "");
  const current = String(etagValue).replace(/^"|"$/g, "");
  return raw === current || ifNoneMatch.trim() === "*";
}

async function sha1Hex(text) {
  const bytes = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-1", bytes);
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

function isRainViewerRadarKey(key) {
  return key.startsWith("radar/") &&
    !key.startsWith("radar/north-america-us/") &&
    !key.startsWith("radar/europe-dwd/");
}

function isRetiredNeaSgRadarKey(key) {
  return key.startsWith("radar/southeast-asia-sg/");
}

function isRegionManifestKey(key) {
  return key === "manifest.json" || /^regions\/[^/]+\/manifest\.json$/.test(key);
}

function filterManifestForVersion(manifest, version) {
  if (!manifest || typeof manifest !== "object") return manifest;
  const copy = JSON.parse(JSON.stringify(manifest));
  if (copy.layers && typeof copy.layers === "object") {
    delete copy.layers.radarSg;
    if (version === "v2") {
      delete copy.layers.radar;
    }
  }
  return copy;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method !== "GET" && request.method !== "HEAD") {
      return jsonResponse({ error: "method_not_allowed" }, 405);
    }

    const match = path.match(/^\/(v1|v2)(?:\/|$)/);
    if (!match) {
      return jsonResponse({ error: "not_found" }, 404);
    }
    const version = match[1];
    if (!API_VERSIONS.has(version)) {
      return jsonResponse({ error: "not_found" }, 404, version);
    }

    if (path === `/${version}/health` || path === `/${version}/health/`) {
      return jsonResponse(
        { ok: true, apiVersion: version, time: new Date().toISOString() },
        200,
        version
      );
    }

    if (path === `/${version}/app/config` || path === `/${version}/app/config/`) {
      return jsonResponse(
        {
          apiVersion: version,
          minSupportedVersionCode: 0,
          authRequired: false,
          maintenance: false,
          message: "",
        },
        200,
        version
      );
    }

    let key;
    try {
      key = decodeURIComponent(path.slice(`/${version}/`.length));
    } catch {
      return jsonResponse({ error: "bad_path" }, 400, version);
    }
    if (!key || key.includes("..") || key.startsWith("/")) {
      return jsonResponse({ error: "not_found" }, 404, version);
    }

    // Retired NEA Singapore radar is blocked in both versions; V2 also blocks RainViewer assets.
    if (isRetiredNeaSgRadarKey(key) || (version === "v2" && isRainViewerRadarKey(key))) {
      return jsonResponse({ error: "not_found", key }, 404, version);
    }
    const needsManifestFilter = isRegionManifestKey(key);

    const upstreamUrl = new URL(`/${key}`, "https://feed.pathos.page");
    const upstreamIfNoneMatch =
      needsManifestFilter ? "" : (request.headers.get("If-None-Match") || "");
    let upstream;
    try {
      upstream = await fetch(upstreamUrl.toString(), {
        method: request.method,
        headers: {
          "If-None-Match": upstreamIfNoneMatch,
          "Accept-Encoding": request.headers.get("Accept-Encoding") || "gzip",
        },
        cf: {
          cacheEverything: true,
          cacheTtl: key.endsWith("manifest.json") ? 60 : 604800,
        },
      });
    } catch {
      return jsonResponse({ error: "upstream_unavailable", key }, 502, version);
    }
    if (!upstream.ok && upstream.status !== 304) {
      return jsonResponse(
        { error: "not_found", key },
        upstream.status === 404 ? 404 : 502,
        version
      );
    }

    const headers = new Headers(upstream.headers);
    headers.set("X-API-Version", version);
    headers.delete("set-cookie");
    headers.delete("cf-ray");

    if (needsManifestFilter) {
      const upstreamText = await upstream.text();
      let parsedUpstream;
      try {
        parsedUpstream = JSON.parse(upstreamText);
      } catch {
        return jsonResponse({ error: "upstream_invalid_manifest", key }, 502, version);
      }
      const cleaned = filterManifestForVersion(parsedUpstream, version);
      const bodyText = JSON.stringify(cleaned);
      const etag = `"${await sha1Hex(bodyText)}"`;
      headers.set("ETag", etag);
      headers.set("Content-Type", "application/json; charset=utf-8");
      headers.set("Cache-Control", "public, max-age=60");
      headers.delete("Content-Length");
      headers.delete("Content-Encoding");
      if (etagMatches(request.headers.get("If-None-Match"), etag)) {
        return new Response(null, { status: 304, headers });
      }
      if (request.method === "HEAD") {
        headers.set("Content-Length", String(new TextEncoder().encode(bodyText).length));
        return new Response(null, { status: 200, headers });
      }
      return new Response(bodyText, { status: 200, headers });
    }

    return new Response(request.method === "HEAD" ? null : upstream.body, {
      status: upstream.status,
      headers,
    });
  },
};
