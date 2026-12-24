// Cloudflare Worker: authenticated, versioned data-plane gateway for SynopticWallpaper.
//
// API versions:
//   /v1/* -> legacy combined feed (includes RainViewer `radar`; used when enhancement ON)
//   /v2/* -> feed without RainViewer `radar` (used when enhancement OFF; keeps radarUs/radarEu)
// Singapore NEA `radarSg` is retired and stripped/blocked in both versions.
//
// The Worker reads the private R2 bucket through the `FEED_BUCKET` binding. Every feed request
// requires the shared testing token in `FEED_API_TOKEN` (Authorization: Bearer <token> or
// X-API-Key: <token>). /health and /app/config stay public so clients can probe availability and
// discover that auth is required. Replace this shared token with Play entitlement device tokens
// when billing ships.
//
// Deploy (from feed-pipeline/):
//   wrangler deploy -c wrangler.toml
//   wrangler secret put FEED_API_TOKEN -c wrangler.toml

const API_VERSIONS = new Set(["v1", "v2"]);

function jsonResponse(body, status = 200, version = "v1", extraHeaders = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-API-Version": version,
      ...extraHeaders,
    },
  });
}

function etagMatches(ifNoneMatch, etagValue) {
  if (!ifNoneMatch || !etagValue) return false;
  if (ifNoneMatch.trim() === "*") return true;
  const raw = ifNoneMatch.split(",").map((part) => part.trim().replace(/^W\//, "").replace(/^"|"$/g, ""));
  const current = String(etagValue).replace(/^"|"$/g, "");
  return raw.includes(current);
}

async function sha1Hex(text) {
  const bytes = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-1", bytes);
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const left = new TextEncoder().encode(a);
  const right = new TextEncoder().encode(b);
  let diff = left.length ^ right.length;
  const length = Math.max(left.length, right.length);
  for (let i = 0; i < length; i++) {
    diff |= (left[i] || 0) ^ (right[i] || 0);
  }
  return diff === 0;
}

function requestToken(request) {
  const authorization = (request.headers.get("Authorization") || "").trim();
  if (/^Bearer\s+/i.test(authorization)) {
    return authorization.replace(/^Bearer\s+/i, "").trim();
  }
  return (request.headers.get("X-API-Key") || "").trim();
}

function isAuthorized(request, env) {
  const expected = String(env.FEED_API_TOKEN || "").trim();
  if (!expected) return false;
  const supplied = requestToken(request);
  if (!supplied) return false;
  return constantTimeEqual(supplied, expected);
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

function contentTypeForKey(key, metadata) {
  if (metadata && metadata.contentType) return metadata.contentType;
  if (key.endsWith(".json")) return "application/json; charset=utf-8";
  if (key.endsWith(".png")) return "image/png";
  if (key.endsWith(".gz")) return "application/gzip";
  return "application/octet-stream";
}

function cacheControlForKey(key, _metadata) {
  // Responses past the auth gate are only for the authenticated client; shared caches must not
  // store and replay them to requests without a token.
  return key.endsWith(".json") ? "private, max-age=60" : "private, max-age=604800, immutable";
}

function baseObjectHeaders(obj, key, request, version) {
  const metadata = obj.httpMetadata || {};
  const headers = new Headers();
  headers.set("Content-Type", contentTypeForKey(key, metadata));
  headers.set("Cache-Control", cacheControlForKey(key, metadata));
  headers.set("X-API-Version", version);
  headers.set("Vary", "Authorization, X-API-Key");
  if (obj.httpEtag) headers.set("ETag", obj.httpEtag);
  if (metadata.contentDisposition) headers.set("Content-Disposition", metadata.contentDisposition);
  if (metadata.contentLanguage) headers.set("Content-Language", metadata.contentLanguage);
  headers.set("X-Content-Type-Options", "nosniff");
  return headers;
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
        { ok: true, apiVersion: version, authRequired: true, time: new Date().toISOString() },
        200,
        version
      );
    }

    if (path === `/${version}/app/config` || path === `/${version}/app/config/`) {
      return jsonResponse(
        {
          apiVersion: version,
          minSupportedVersionCode: 0,
          authRequired: true,
          maintenance: false,
          message: "",
        },
        200,
        version
      );
    }

    if (!String(env.FEED_API_TOKEN || "").trim()) {
      return jsonResponse({ error: "auth_not_configured" }, 503, version);
    }
    if (!isAuthorized(request, env)) {
      return jsonResponse(
        { error: "unauthorized" },
        401,
        version,
        { "WWW-Authenticate": 'Bearer realm="synoptic-feed"' }
      );
    }

    let key;
    try {
      key = decodeURIComponent(path.slice(`/${version}/`.length));
    } catch {
      return jsonResponse({ error: "bad_path" }, 400, version);
    }
    if (!key || key.includes("..") || key.startsWith("/") || key.includes("\\")) {
      return jsonResponse({ error: "not_found" }, 404, version);
    }

    // Retired NEA Singapore radar is blocked in both versions; V2 also blocks RainViewer assets.
    if (isRetiredNeaSgRadarKey(key) || (version === "v2" && isRainViewerRadarKey(key))) {
      return jsonResponse({ error: "not_found", key }, 404, version);
    }

    const bucket = env.FEED_BUCKET;
    if (!bucket) {
      return jsonResponse({ error: "storage_not_configured" }, 503, version);
    }

    let obj;
    try {
      obj = await bucket.get(key);
    } catch {
      return jsonResponse({ error: "storage_unavailable", key }, 502, version);
    }
    if (!obj) {
      return jsonResponse({ error: "not_found", key }, 404, version);
    }

    if (isRegionManifestKey(key)) {
      let parsed;
      try {
        parsed = JSON.parse(await obj.text());
      } catch {
        return jsonResponse({ error: "invalid_manifest", key }, 502, version);
      }
      const cleaned = filterManifestForVersion(parsed, version);
      const bodyText = JSON.stringify(cleaned);
      const etag = `"${await sha1Hex(bodyText)}"`;
      const headers = baseObjectHeaders(obj, key, request, version);
      headers.set("Content-Type", "application/json; charset=utf-8");
      headers.set("Cache-Control", "private, max-age=60");
      headers.set("Vary", "Authorization, X-API-Key");
      headers.set("ETag", etag);
      headers.delete("Content-Length");
      if (etagMatches(request.headers.get("If-None-Match"), etag)) {
        return new Response(null, { status: 304, headers });
      }
      if (request.method === "HEAD") {
        headers.set("Content-Length", String(new TextEncoder().encode(bodyText).length));
        return new Response(null, { status: 200, headers });
      }
      return new Response(bodyText, { status: 200, headers });
    }

    const headers = baseObjectHeaders(obj, key, request, version);
    if (etagMatches(request.headers.get("If-None-Match"), obj.httpEtag)) {
      return new Response(null, { status: 304, headers });
    }
    if (request.method === "HEAD") {
      headers.set("Content-Length", String(obj.size));
      return new Response(null, { status: 200, headers });
    }
    return new Response(obj.body, { status: 200, headers });
  },
};
