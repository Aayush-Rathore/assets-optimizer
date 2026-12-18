import assert from "node:assert/strict";
import crypto from "node:crypto";
import test from "node:test";
import worker, { processMessage } from "../src/index.js";

function makeMessage(id, body) {
  const actions = { acked: false, retried: null };
  return {
    id,
    body,
    ack() {
      actions.acked = true;
    },
    retry(opts) {
      actions.retried = opts;
    },
    actions,
  };
}

function makeR2Bucket(objects) {
  return {
    async head(key) {
      return objects[key] ?? null;
    },
  };
}

function validObject(overrides = {}) {
  return {
    etag: "etag-123",
    size: 4096,
    httpMetadata: { contentType: "image/png" },
    customMetadata: {
      width: "64",
      height: "64",
      formats: "webp,avif",
      compress: "true",
      "remove-metadata": "true",
      "preserve-transparency": "true",
      "on-duplicate": "replace",
    },
    ...overrides,
  };
}

function baseEnv(objects, extra = {}) {
  return {
    ASSETS_BUCKET: makeR2Bucket(objects),
    R2_BUCKET_NAME: "foodazy",
    DAGFLOWS_WEBHOOK_URL: "https://api.dagflows.com/webhooks/wh_123",
    DAGFLOWS_API_BASE_URL: "https://api.dagflows.com/api/v1",
    DAGFLOWS_API_TOKEN: "df-token-secret",
    DAGFLOWS_WEBHOOK_SECRET: "wh-secret",
    DAGFLOWS_WORKFLOW_ID: "wf_abc",
    WORKFLOW_POLL_INTERVAL_MS: "1",
    WORKFLOW_POLL_TIMEOUT_MS: "1000",
    ...extra,
  };
}

test("ignores assets/ directory and DeleteObject events and acks them", async () => {
  const env = baseEnv({});
  const msgAssets = makeMessage("m-assets", {
    action: "PutObject",
    bucket: "foodazy",
    object: { key: "assets/pizza.webp" },
  });
  const msgNested = makeMessage("m-nested", {
    action: "PutObject",
    bucket: "foodazy",
    object: { key: "previews/sub/pizza.png" },
  });
  const msgDelete = makeMessage("m-del", {
    action: "DeleteObject",
    bucket: "foodazy",
    object: { key: "previews/pizza.png" },
  });

  await worker.queue({ messages: [msgAssets, msgNested, msgDelete] }, env);
  assert.equal(msgAssets.actions.acked, true);
  assert.equal(msgNested.actions.acked, true);
  assert.equal(msgDelete.actions.acked, true);
});

test("HTTP 202 async webhook polls event -> run until completed before acking and signs payload", async () => {
  const objects = { "previews/pizza.png": validObject() };
  const env = baseEnv(objects);
  const calls = [];

  const fetchImpl = async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method, headers: init.headers, body: init.body });

    if (String(url).includes("/workflows/wf_abc/runs?limit=10")) {
      return new Response(JSON.stringify({ data: [] }), { status: 200 });
    }
    if (String(url) === env.DAGFLOWS_WEBHOOK_URL) {
      return new Response(JSON.stringify({ event_id: "evt_999" }), { status: 202 });
    }
    if (String(url).endsWith("/events/evt_999")) {
      return new Response(
        JSON.stringify({
          id: "evt_999",
          deliveries: [{ id: "del_1", workflow_id: "wf_abc", run_id: "run_777", status: "STARTED" }],
        }),
        { status: 200 }
      );
    }
    if (String(url).endsWith("/workflows/wf_abc/runs/run_777")) {
      const pollCount = calls.filter((c) => c.url.endsWith("/runs/run_777")).length;
      const status = pollCount === 1 ? "running" : "succeeded";
      return new Response(JSON.stringify({ id: "run_777", status }), { status: 200 });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const msg = makeMessage("msg-1", {
    action: "PutObject",
    bucket: "foodazy",
    object: { key: "previews/pizza.png" },
  });

  const result = await processMessage(msg, env, {
    fetchImpl,
    sleepImpl: async () => {},
    nowImpl: () => 1_700_000_000_000,
  });

  assert.equal(result.status, "completed");
  assert.equal(result.runId, "run_777");

  const webhookCall = calls.find((c) => c.url === env.DAGFLOWS_WEBHOOK_URL);
  assert.ok(webhookCall);
  assert.equal(webhookCall.headers["Idempotency-Key"], "msg-1");

  // Verify HMAC-SHA256 X-Dagflows-Signature header
  const expectedSig = crypto
    .createHmac("sha256", env.DAGFLOWS_WEBHOOK_SECRET)
    .update(`1700000000.${webhookCall.body}`)
    .digest("hex");
  assert.equal(webhookCall.headers["X-Dagflows-Signature"], `t=1700000000,v1=${expectedSig}`);

  // Verify no R2 or Cloudflare API credentials appear in the workflow payload
  const parsedBody = JSON.parse(webhookCall.body);
  assert.equal(parsedBody.eventId, "msg-1");
  assert.equal(parsedBody.source.key, "previews/pizza.png");
  assert.equal("R2_ACCESS_KEY_ID" in parsedBody, false);
  assert.equal("CLOUDFLARE_API_TOKEN" in parsedBody, false);
});

test("never acks HTTP 202 when completion cannot be verified", async () => {
  const objects = { "previews/pizza.png": validObject() };
  const env = baseEnv(objects, {
    DAGFLOWS_API_TOKEN: "",
    DAGFLOWS_WORKFLOW_ID: "",
  });

  const fetchImpl = async () => new Response("", { status: 202 });
  const msg = makeMessage("msg-unverified", {
    action: "PutObject",
    bucket: "foodazy",
    object: { key: "previews/pizza.png" },
  });

  await assert.rejects(
    () =>
      processMessage(msg, env, {
        fetchImpl,
        sleepImpl: async () => {},
      }),
    /refusing to acknowledge|DAGFLOWS_API_TOKEN is missing/i
  );
  assert.equal(msg.actions.acked, false);
});

test("waits for active Dagflows run to complete before dispatching next asset", async () => {
  const objects = { "previews/burger.jpg": validObject({ customMetadata: {
    width: "128",
    height: "128",
    formats: '["webp"]',
    compress: "true",
    "remove-metadata": "true",
    "preserve-transparency": "false",
    "on-duplicate": "replace",
  } }) };
  const env = baseEnv(objects);
  let listCalls = 0;
  let dispatchedAfterFree = false;

  const fetchImpl = async (url) => {
    if (String(url).includes("/workflows/wf_abc/runs?limit=10")) {
      listCalls += 1;
      if (listCalls === 1) {
        return new Response(
          JSON.stringify({ data: [{ id: "run_prev", status: "running", trigger: { id: "msg-prev" } }] }),
          { status: 200 }
        );
      }
      return new Response(
        JSON.stringify({ data: [{ id: "run_prev", status: "completed", trigger: { id: "msg-prev" } }] }),
        { status: 200 }
      );
    }
    if (String(url) === env.DAGFLOWS_WEBHOOK_URL) {
      assert.equal(listCalls >= 2, true, "Must not dispatch while previous run is active");
      dispatchedAfterFree = true;
      return new Response(JSON.stringify({ run_id: "run_new", workflow_id: "wf_abc" }), { status: 202 });
    }
    if (String(url).endsWith("/workflows/wf_abc/runs/run_new")) {
      return new Response(JSON.stringify({ id: "run_new", status: "completed" }), { status: 200 });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const msg = makeMessage("msg-next", {
    action: "PutObject",
    bucket: "foodazy",
    object: { key: "previews/burger.jpg" },
  });

  const result = await processMessage(msg, env, {
    fetchImpl,
    sleepImpl: async () => {},
  });

  assert.equal(dispatchedAfterFree, true);
  assert.equal(result.runId, "run_new");
});

test("retries message if polled Dagflows workflow run fails", async () => {
  const objects = { "previews/pizza.png": validObject() };
  const env = baseEnv(objects);

  const fetchImpl = async (url) => {
    if (String(url).includes("/workflows/wf_abc/runs?limit=10")) {
      return new Response(JSON.stringify({ data: [] }), { status: 200 });
    }
    if (String(url) === env.DAGFLOWS_WEBHOOK_URL) {
      return new Response(JSON.stringify({ run_id: "run_fail", workflow_id: "wf_abc" }), { status: 202 });
    }
    if (String(url).endsWith("/workflows/wf_abc/runs/run_fail")) {
      return new Response(JSON.stringify({ id: "run_fail", status: "failed" }), { status: 200 });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const msg = makeMessage("msg-fail", {
    action: "PutObject",
    bucket: "foodazy",
    object: { key: "previews/pizza.png" },
  });

  await assert.rejects(
    () =>
      processMessage(msg, env, {
        fetchImpl,
        sleepImpl: async () => {},
      }),
    /failed with status 'failed'/i
  );
  assert.equal(msg.actions.acked, false);
});

test("rejects missing or invalid metadata without dispatching", async () => {
  const objects = {
    "previews/bad.png": validObject({
      customMetadata: {
        width: "64.5",
        height: "64",
        formats: "gif",
      },
    }),
  };
  const env = baseEnv(objects);
  let fetchCalled = false;

  const msg = makeMessage("msg-bad-meta", {
    action: "PutObject",
    bucket: "foodazy",
    object: { key: "previews/bad.png" },
  });

  await assert.rejects(
    () =>
      processMessage(msg, env, {
        fetchImpl: async () => {
          fetchCalled = true;
          return new Response("", { status: 200 });
        },
      }),
    /Invalid metadata: width/i
  );
  assert.equal(fetchCalled, false);
});
