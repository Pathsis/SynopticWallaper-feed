// Cloudflare Worker: versioned data-plane gateway for SynopticWeather.
// Current stage (stage 1): proxies the existing edge-cached public feed under /v1 without
// authentication so the versioned API URL is live immediately.
// Later commercial stage: verify Play entitlement/device token here and read private R2.
//
// Routes:
//   GET /v1/app/config
//   GET /v1/health
//   GET /v1/manifest.json
//   GET /v1/regions/<region>/manifest.json
//   GET /v1/<immutable-asset-path>

const API_VERSION = "v1";

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-API-Version": API_VERSION,
    },
  });
}

function assetHeaders(obj, request) {
  const headers = new Headers();
  const meta = obj.httpMetadata || {};
  headers.set("Content-Type", meta.contentType || "application/octet-stream");
  headers.set("ETag", obj.httpEtag || `"${obj.etag}"`);
  headers.set("X-API-Version", API_VERSION);
  if (meta.cacheControl) {
    headers.set("Cache-Control", meta.cacheControl);
  } else if (request && request.headers.get("X-API-Version")) {
    headers.set("Cache-Control", "public, max-age=60");
  }
  if (meta.contentDisposition) headers.set("Content-Disposition", meta.contentDisposition);
  if (meta.contentLanguage) headers.set("Content-Language", meta.contentLanguage);
  return headers;
}

function etagMatches(ifNoneMatch, obj) {
  if (!ifNoneMatch) return false;
  const raw = ifNoneMatch.trim().replace(/^W\//, "").replace(/^"|"$/g, "");
  const current = String(obj.etag || "").replace(/^"|"$/g, "");
  return raw === current || ifNoneMatch.trim() === "*";
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method !== "GET" && request.method !== "HEAD") {
      return jsonResponse({ error: "method_not_allowed" }, 405);
    }

    if (path === "/v1/health" || path === "/v1/health/") {
      return jsonResponse({ ok: true, apiVersion: API_VERSION, time: new Date().toISOString() });
    }

    if (path === "/v1/app/config" || path === "/v1/app/config/") {
      return jsonResponse({
        apiVersion: API_VERSION,
        minSupportedVersionCode: 0,
        authRequired: false,
        maintenance: false,
        message: "",
      });
    }

    if (!path.startsWith(`/${API_VERSION}/`)) {
      return jsonResponse({ error: "not_found", apiVersion: API_VERSION }, 404);
    }

    // Strip the /v1 prefix and resolve the immutable object key in R2.
    let key = path.slice(`/${API_VERSION}/`.length);
    try {
      key = decodeURIComponent(key);
    } catch {
      return jsonResponse({ error: "bad_path" }, 400);
    }
    if (!key || key.includes("..") || key.startsWith("/")) {
      return jsonResponse({ error: "not_found" }, 404);
    }

    // Stage 1 gateway: proxy the existing edge-cached public feed while the API layer is
    // being brought online. Later stages switch this to private R2 + entitlement validation.
    const upstreamUrl = new URL(`/${key}`, "https://feed.pathos.page");
    const upstream = await fetch(upstreamUrl.toString(), {
      method: request.method,
      headers: {
        "If-None-Match": request.headers.get("If-None-Match") || "",
        "Accept-Encoding": request.headers.get("Accept-Encoding") || "gzip",
      },
      cf: {
        cacheEverything: true,
        cacheTtl: key.endsWith("manifest.json") ? 60 : 604800,
      },
    });
    if (!upstream.ok && upstream.status !== 304) {
      return jsonResponse({ error: "not_found", key }, upstream.status === 404 ? 404 : 502);
    }
    const headers = new Headers(upstream.headers);
    headers.set("X-API-Version", API_VERSION);
    headers.delete("set-cookie");
    headers.delete("cf-ray");
    return new Response(request.method === "HEAD" ? null : upstream.body, {
      status: upstream.status,
      headers,
    });
  },
};
