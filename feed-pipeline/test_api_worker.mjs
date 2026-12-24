import test from "node:test";
import assert from "node:assert/strict";
import worker from "./api-worker.js";

const TOKEN = "test-token-123";

function objectFor(key, value) {
  const bytes = typeof value === "string" ? new TextEncoder().encode(value) : value;
  return {
    key,
    size: bytes.length,
    httpEtag: '"obj-etag"',
    httpMetadata: {
      contentType: key.endsWith(".json") ? "application/json" : "image/png",
      cacheControl: key.endsWith(".json") ? "public, max-age=60" : "public, max-age=604800, immutable",
    },
    body: new ReadableStream({
      start(controller) {
        controller.enqueue(bytes);
        controller.close();
      },
    }),
    async text() {
      return new TextDecoder().decode(bytes);
    },
  };
}

function makeEnv(records = {}) {
  return {
    FEED_API_TOKEN: TOKEN,
    FEED_BUCKET: {
      async get(key) {
        const value = records[key];
        return value === undefined ? null : objectFor(key, value);
      },
    },
  };
}

const manifest = JSON.stringify({
  schemaVersion: 2,
  layers: {
    gfs: { version: "gfs-1" },
    radar: { version: "radar-1" },
    radarSg: { version: "sg-1" },
  },
});

const records = {
  "manifest.json": manifest,
  "regions/east-asia/manifest.json": manifest,
  "radar/east-asia/1.png": "rv-radar",
  "radar/north-america-us/1.png": "mrms",
  "radar/southeast-asia-sg/1.png": "sg",
  "gfs/east-asia/f000.png": "gfs-png",
};

test("health and app config are public and advertise auth", async () => {
  const env = makeEnv(records);
  const health = await worker.fetch(new Request("https://api.example/v1/health"), env);
  assert.equal(health.status, 200);
  const healthBody = await health.json();
  assert.equal(healthBody.ok, true);
  assert.equal(healthBody.authRequired, true);

  const config = await worker.fetch(new Request("https://api.example/v2/app/config"), env);
  assert.equal(config.status, 200);
  const configBody = await config.json();
  assert.equal(configBody.authRequired, true);
  assert.equal(configBody.apiVersion, "v2");
});

test("feed routes require the shared bearer token or X-API-Key", async () => {
  const env = makeEnv(records);
  assert.equal((await worker.fetch(new Request("https://api.example/v1/manifest.json"), env)).status, 401);
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/manifest.json", {
      headers: { Authorization: "Bearer wrong" },
    }), env)).status,
    401
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/manifest.json", {
      headers: { "X-API-Key": "wrong" },
    }), env)).status,
    401
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/manifest.json", {
      headers: { Authorization: `Bearer ${TOKEN}` },
    }), env)).status,
    200
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/manifest.json", {
      headers: { "X-API-Key": TOKEN },
    }), env)).status,
    200
  );
});

test("missing server secret fails closed instead of serving the bucket", async () => {
  const env = { FEED_BUCKET: makeEnv(records).FEED_BUCKET };
  const response = await worker.fetch(
    new Request("https://api.example/v1/manifest.json", { headers: { Authorization: "Bearer anything" } }),
    env
  );
  assert.equal(response.status, 503);
  assert.equal((await response.json()).error, "auth_not_configured");
});

test("v1 strips retired radarSg, v2 also strips RainViewer radar; ETag/304 works", async () => {
  const env = makeEnv(records);
  const auth = { Authorization: `Bearer ${TOKEN}` };
  const v1 = await worker.fetch(new Request("https://api.example/v1/manifest.json", { headers: auth }), env);
  assert.equal(v1.status, 200);
  assert.equal(v1.headers.get("Cache-Control"), "private, max-age=60");
  assert.match(v1.headers.get("Vary") || "", /Authorization/);
  const v1Body = await v1.json();
  assert.ok(v1Body.layers.radar);
  assert.equal(v1Body.layers.radarSg, undefined);
  const v1Etag = v1.headers.get("ETag");

  const notModified = await worker.fetch(new Request("https://api.example/v1/manifest.json", {
    headers: { ...auth, "If-None-Match": v1Etag },
  }), env);
  assert.equal(notModified.status, 304);

  const v2 = await worker.fetch(new Request("https://api.example/v2/regions/east-asia/manifest.json", { headers: auth }), env);
  assert.equal(v2.status, 200);
  const v2Body = await v2.json();
  assert.equal(v2Body.layers.radar, undefined);
  assert.equal(v2Body.layers.radarSg, undefined);
  assert.ok(v2Body.layers.gfs);
});

test("asset access is authenticated and enforces version blocking", async () => {
  const env = makeEnv(records);
  const auth = { Authorization: `Bearer ${TOKEN}` };
  const gfs = await worker.fetch(new Request("https://api.example/v1/gfs/east-asia/f000.png", { headers: auth }), env);
  assert.equal(gfs.status, 200);
  assert.equal(gfs.headers.get("Content-Type"), "image/png");
  assert.equal(gfs.headers.get("Cache-Control"), "private, max-age=604800, immutable");
  assert.match(gfs.headers.get("Vary") || "", /Authorization/);

  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/radar/east-asia/1.png"), env)).status,
    401
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/radar/east-asia/1.png", { headers: auth }), env)).status,
    200
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v2/radar/east-asia/1.png", { headers: auth }), env)).status,
    404
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v2/radar/north-america-us/1.png", { headers: auth }), env)).status,
    200
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/radar/southeast-asia-sg/1.png", { headers: auth }), env)).status,
    404
  );
  assert.equal(
    (await worker.fetch(new Request("https://api.example/v1/does-not-exist.png", { headers: auth }), env)).status,
    404
  );
});
