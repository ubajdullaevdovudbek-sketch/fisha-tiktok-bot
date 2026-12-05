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
        prepare(sql) {
          return {
            bind() { return this; },
            async run() { return { meta: { changes: 0 } }; },
            async first() {
              return { id: 5, status: "pending", review_sent_at: "2026-12-04T05:00:00Z" };
            },
          };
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

test("duplicate pending news retries private review when the first notification failed", async () => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    const method = String(url).split("/").pop();
    calls.push({ method, payload: JSON.parse(options.body || "{}") });
    return new Response(JSON.stringify({ ok: true, result: { message_id: calls.length } }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    const row = {
      id: 91, title_ru: "Проверка повторной доставки", body_ru: "Описание",
      title_original: "Проверка повторной доставки", source_name: "UzA",
      source_url: "https://uza.uz/ru/posts/test_123", is_official: 1,
      category: "uzbekistan", legal_risk: "low", legal_reasons: "",
      media_url: "", media_type: "", status: "pending", review_sent_at: null,
    };
    const response = await worker.fetch(request(base), {
      WORKER_API_SECRET: "worker-secret", OWNER_ID: "100", BOT_TOKEN: "test-token",
      DB: {
        prepare() {
          return {
            bind() { return this; },
            async run() { return { meta: { changes: 0 } }; },
            async first() { return row; },
          };
        },
      },
    });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), { ok: true, created: false, review_resent: true, id: 91 });
    assert.equal(calls.filter((call) => call.method === "sendMessage").length, 1);
    assert.match(calls.find((call) => call.method === "sendMessage").payload.text, /Проверка повторной доставки/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("Russian-only non-official news is sent privately with available photo and no source attribution", async () => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    const method = String(url).split("/").pop();
    calls.push({ method, payload: JSON.parse(options.body || "{}") });
    return new Response(JSON.stringify({ ok: true, result: { message_id: calls.length } }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    const row = {
      id: 88, title_ru: "Анонс нового сезона", body_ru: "Краткое описание",
      title_original: "Анонс нового сезона", body_original: "Краткое описание",
      title_uz: "", body_uz: "", source_language: "ru",
      source_name: "KUN.UZ PRIVATE TEST", source_url: "https://kun.uz/ru/news/88",
      is_official: 0, category: "anime", media_url: "https://cdn.example/poster.jpg",
      media_type: "photo", legal_risk: "low", legal_reasons: "",
    };
    const response = await worker.fetch(request({
      canonical_url: row.source_url, source_url: row.source_url,
      source_name: row.source_name, is_official: false, source_language: "ru",
      category: "anime", title_ru: row.title_ru, body_ru: row.body_ru,
      media_url: row.media_url, media_type: "photo", legal_risk: "low",
      legal_reasons: [],
    }), {
      WORKER_API_SECRET: "worker-secret", OWNER_ID: "100", BOT_TOKEN: "test-token",
      DB: {
        prepare(sql) {
          return {
            bind() { return this; },
            async run() { return { meta: { changes: 1 } }; },
            async first() { return row; },
          };
        },
      },
    });
    assert.equal(response.status, 200);
    assert.equal((await response.json()).created, true);
    assert.ok(calls.some((call) => call.method === "sendPhoto"));
    const review = calls.find((call) => call.method === "sendMessage");
    assert.ok(review);
    assert.match(review.payload.text, /НЕОФИЦИАЛЬНАЯ ПУБЛИКАЦИЯ/);
    assert.doesNotMatch(review.payload.text, /KUN\.UZ PRIVATE TEST|kun\.uz/);
    assert.equal(review.payload.reply_markup.inline_keyboard[0][0].callback_data, "news:approve:88");
    assert.equal(calls.some((call) => call.payload.chat_id === "@zadrot1705"), false);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("news intake rejects non-Russian-only source items", async () => {
  const response = await worker.fetch(request({
    ...base,
    title_ru: "",
    title_original: "English-only headline",
    source_language: "en",
  }), { WORKER_API_SECRET: "worker-secret" });
  assert.equal(response.status, 400);
  assert.equal((await response.json()).error, "Russian news title is required");
});
