import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";

function request(body, secret = "worker-secret") {
  return new Request("https://worker.test/api/news/submit", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${secret}`,
      "content-type": "application/json",
    },
    body: JSON.stringify(body),
  });
}

const base = {
  canonical_url: "https://uza.uz/ru/posts/test_123",
  source_url: "https://uza.uz/ru/posts/test_123",
  source_name: "UzA",
  is_official: true,
  source_language: "ru",
  title_ru: "Проверочная новость",
  body_ru: "Краткое описание",
  legal_risk: "low",
  legal_reasons: [],
};

test("news submit rejects official claims from domains outside the allowlist", async () => {
  let touched = false;
  const response = await worker.fetch(request({
    ...base,
    canonical_url: "https://fake-uza.example/news",
    source_url: "https://fake-uza.example/news",
  }), {
    WORKER_API_SECRET: "worker-secret",
    DB: { prepare() { touched = true; throw new Error("database should not be touched"); } },
  });
  assert.equal(response.status, 400);
  assert.equal((await response.json()).ok, false);
  assert.equal(touched, false);
});

test("news submit requires HTTPS for all sources", async () => {
  const response = await worker.fetch(request({
    ...base,
    is_official: false,
    canonical_url: "http://example.org/story",
    source_url: "http://example.org/story",
  }), { WORKER_API_SECRET: "worker-secret" });
  assert.equal(response.status, 400);
});

test("official news duplicate is acknowledged without sending another review message", async () => {
  let telegramCalls = 0;
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => {
    telegramCalls += 1;
    return new Response(JSON.stringify({ ok: true, result: {} }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    const response = await worker.fetch(request(base), {
      WORKER_API_SECRET: "worker-secret",
      OWNER_ID: "100",
      BOT_TOKEN: "test-token",
      DB: {
        prepare() {
          return { bind() { return this; }, async run() { return { meta: { changes: 0 } }; } };
        },
      },
    });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { ok: true, created: false, duplicate: true });
    assert.equal(telegramCalls, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
});
