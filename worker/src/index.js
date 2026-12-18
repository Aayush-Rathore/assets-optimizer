const PREVIEW_PREFIX = "previews/";
const OUTPUT_PREFIX = "assets/";
const DEFAULT_DAGFLOWS_API_BASE_URL = "https://api.dagflows.com/api/v1";
const DEFAULT_MAX_SOURCE_BYTES = 25 * 1024 * 1024;
const DEFAULT_MAX_DIMENSION = 10_000;
const DEFAULT_POLL_INTERVAL_MS = 3_000;
const DEFAULT_MAX_POLL_INTERVAL_MS = 10_000;
const DEFAULT_POLL_TIMEOUT_MS = 600_000; // 10 minutes (< 15 min Queues duration limit)
const DEFAULT_HTTP_TIMEOUT_MS = 20_000;

const ALLOWED_ACTIONS = new Set([
  "PutObject",
  "CompleteMultipartUpload",
  "CopyObject",
]);

const SUPPORTED_INPUT_EXTENSIONS = new Set([
  "jpg",
  "jpeg",
  "png",
  "webp",
  "avif",
]);

const SUPPORTED_OUTPUT_FORMATS = new Set([
  "webp",
  "avif",
  "png",
  "jpeg",
]);

const TERMINAL_SUCCESS_STATUSES = new Set([
  "success",
  "succeeded",
  "completed",
]);

const TERMINAL_FAILURE_STATUSES = new Set([
  "failed",
  "error",
  "cancelled",
  "canceled",
  "dead",
  "dropped",
]);

const ASSET_NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const STRICT_INT_PATTERN = /^[0-9]+$/;

class RetryableDispatchError extends Error {
  constructor(message, delaySeconds = 30) {
    super(message);
    this.name = "RetryableDispatchError";
    this.delaySeconds = delaySeconds;
  }
}

export default {
  async queue(batch, env) {
    for (const message of batch.messages) {
      try {
        const result = await processMessage(message, env);
        message.ack();
        if (result?.status === "completed") {
          console.log(
            JSON.stringify({
              level: "info",
              event: "asset_workflow_completed",
              messageId: message.id,
              assetName: result.assetName,
              sourceKey: result.sourceKey,
              runId: result.runId ?? null,
              mode: result.mode,
            })
          );
        }
      } catch (error) {
        const delaySeconds =
          error instanceof RetryableDispatchError ? error.delaySeconds : 30;
        console.error(
          JSON.stringify({
            level: "error",
            event: "asset_processing_failed",
            messageId: message.id,
            delaySeconds,
            error: error instanceof Error ? error.message : String(error),
          })
        );
        message.retry({ delaySeconds });
      }
    }
  },
};

export async function processMessage(
  message,
  env,
  { fetchImpl = fetch, sleepImpl = sleep, nowImpl = Date.now } = {}
) {
  if (!env.ASSETS_BUCKET) {
    throw new Error("Missing ASSETS_BUCKET R2 binding");
  }

  if (!env.DAGFLOWS_WEBHOOK_URL) {
    throw new Error("DAGFLOWS_WEBHOOK_URL is not configured");
  }

  const webhookUrl = validateHttpUrl(
    env.DAGFLOWS_WEBHOOK_URL,
    "DAGFLOWS_WEBHOOK_URL"
  );

  const event = parseEvent(message.body);
  const action = event?.action;

  if (!ALLOWED_ACTIONS.has(action)) {
    console.log(
      JSON.stringify({
        level: "info",
        event: "ignored_non_upload_action",
        action: action ?? null,
        messageId: message.id,
      })
    );
    return { status: "ignored", reason: "unsupported_action" };
  }

  const key = event.object?.key;
  if (typeof key !== "string" || !key) {
    console.log(
      JSON.stringify({
        level: "info",
        event: "ignored_missing_key",
        messageId: message.id,
      })
    );
    return { status: "ignored", reason: "missing_key" };
  }

  if (key.startsWith(OUTPUT_PREFIX)) {
    console.log(
      JSON.stringify({
        level: "info",
        event: "ignored_assets_directory",
        key,
        messageId: message.id,
      })
    );
    return { status: "ignored", reason: "assets_prefix" };
  }

  if (!key.startsWith(PREVIEW_PREFIX)) {
    console.log(
      JSON.stringify({
        level: "info",
        event: "ignored_outside_previews",
        key,
        messageId: message.id,
      })
    );
    return { status: "ignored", reason: "outside_previews" };
  }

  // Only direct files inside previews/ are supported.
  const filename = key.slice(PREVIEW_PREFIX.length);
  if (!filename || filename.includes("/") || filename.includes("\\")) {
    console.log(
      JSON.stringify({
        level: "info",
        event: "ignored_nested_preview",
        key,
        messageId: message.id,
      })
    );
    return { status: "ignored", reason: "nested_preview" };
  }

  const configuredBucket = (env.R2_BUCKET_NAME || "").trim();
  const sourceBucket =
    typeof event.bucket === "string" ? event.bucket.trim() : "";
  if (!sourceBucket) {
    throw new Error("Missing bucket name in R2 event payload");
  }
  if (configuredBucket && sourceBucket !== configuredBucket) {
    throw new Error(
      `Event bucket '${sourceBucket}' does not match configured bucket '${configuredBucket}'`
    );
  }

  const { assetName, extension } = parseAndValidateFilename(filename);
  if (!SUPPORTED_INPUT_EXTENSIONS.has(extension)) {
    throw new Error(`Unsupported input format: ${extension}`);
  }

  const object = await env.ASSETS_BUCKET.head(key);
  if (!object) {
    throw new Error(`R2 object not found: ${key}`);
  }

  const maxSourceBytes = positiveIntFromEnv(
    env.MAX_SOURCE_BYTES,
    DEFAULT_MAX_SOURCE_BYTES
  );
  if (!Number.isFinite(object.size) || object.size <= 0) {
    throw new Error(`R2 object is empty: ${key}`);
  }
  if (object.size > maxSourceBytes) {
    throw new Error(
      `R2 object size ${object.size} exceeds limit ${maxSourceBytes}`
    );
  }

  const metadata = normalizeMetadata(object.customMetadata || {});
  const width = parsePositiveInteger(
    metadata.width,
    "width",
    DEFAULT_MAX_DIMENSION
  );
  const height = parsePositiveInteger(
    metadata.height,
    "height",
    DEFAULT_MAX_DIMENSION
  );

  const formats = parseFormats(metadata.formats);
  if (!formats.length) {
    throw new Error("At least one output format is required");
  }
  for (const format of formats) {
    if (!SUPPORTED_OUTPUT_FORMATS.has(format)) {
      throw new Error(`Unsupported output format: ${format}`);
    }
  }

  const compress = parseBoolean(metadata.compress, "compress");
  const removeMetadata = parseBoolean(
    metadata["remove-metadata"],
    "remove-metadata"
  );
  const preserveTransparency = parseBoolean(
    metadata["preserve-transparency"],
    "preserve-transparency"
  );
  const onDuplicate = metadata["on-duplicate"] || "replace";
  if (onDuplicate !== "replace") {
    throw new Error("Only replace duplicate behavior is supported");
  }

  const outputKeys = formats.map(
    (format) => `${OUTPUT_PREFIX}${assetName}.${format}`
  );

  // Never include R2 credentials or Cloudflare API tokens in workflow payloads.
  const payload = {
    eventId: message.id,
    source: {
      bucket: sourceBucket,
      key,
      eTag: object.etag || event.object?.eTag || "",
      size: object.size,
      contentType: object.httpMetadata?.contentType || null,
    },
    asset: {
      assetName,
      originalFilename: filename,
      width,
      height,
      formats,
      compress,
      removeMetadata,
      preserveTransparency,
      onDuplicate,
    },
    output: {
      prefix: OUTPUT_PREFIX,
      keys: outputKeys,
    },
  };

  const apiBaseUrl = normalizeApiBaseUrl(env.DAGFLOWS_API_BASE_URL);
  const apiToken = (env.DAGFLOWS_API_TOKEN || "").trim();
  const workflowId = (env.DAGFLOWS_WORKFLOW_ID || "").trim();
  const pollIntervalMs = positiveIntFromEnv(
    env.WORKFLOW_POLL_INTERVAL_MS,
    DEFAULT_POLL_INTERVAL_MS
  );
  const pollTimeoutMs = positiveIntFromEnv(
    env.WORKFLOW_POLL_TIMEOUT_MS,
    DEFAULT_POLL_TIMEOUT_MS
  );

  // Serialize before dispatching when Dagflows workflow API credentials are available.
  if (apiToken && workflowId) {
    const existing = await ensureNoActiveWorkflowRun({
      apiBaseUrl,
      workflowId,
      apiToken,
      eventId: message.id,
      pollIntervalMs,
      pollTimeoutMs,
      fetchImpl,
      sleepImpl,
      nowImpl,
    });
    if (existing?.completed) {
      return {
        status: "completed",
        mode: "reattached_existing_run",
        assetName,
        sourceKey: key,
        runId: existing.runId,
      };
    }
  }

  const bodyText = JSON.stringify(payload);
  const headers = {
    "Content-Type": "application/json",
    "Idempotency-Key": String(message.id),
  };

  if (apiToken) {
    headers.Authorization = `Bearer ${apiToken}`;
  }

  const webhookSecret = (env.DAGFLOWS_WEBHOOK_SECRET || "").trim();
  if (webhookSecret) {
    const timestamp = Math.floor(nowImpl() / 1000);
    headers["X-Dagflows-Signature"] = await signDagflowsPayload(
      webhookSecret,
      timestamp,
      bodyText
    );
  }

  const dispatchStartedMs = nowImpl();
  const response = await fetchImpl(webhookUrl, {
    method: "POST",
    headers,
    body: bodyText,
    signal: AbortSignal.timeout(DEFAULT_HTTP_TIMEOUT_MS),
  });

  if (!response.ok) {
    const responseText = await safeReadText(response);
    throw new RetryableDispatchError(
      `Dagflows returned ${response.status}: ${responseText.slice(0, 500)}`,
      30
    );
  }

  const responseData = await safeReadJson(response);
  const responseStatus = normalizeStatus(
    responseData?.status ?? responseData?.data?.status
  );

  // Synchronous completion (non-202 response explicitly reporting terminal state).
  if (response.status !== 202 && TERMINAL_SUCCESS_STATUSES.has(responseStatus)) {
    return {
      status: "completed",
      mode: "sync",
      assetName,
      sourceKey: key,
      runId: extractRunId(responseData),
    };
  }

  if (TERMINAL_FAILURE_STATUSES.has(responseStatus)) {
    throw new RetryableDispatchError(
      `Dagflows workflow failed synchronously with status '${responseStatus}'`,
      30
    );
  }

  // Standard Dagflows webhooks return HTTP 202 Accepted and execute asynchronously.
  // Never acknowledge the queue message until completion is verified.
  const completion = await waitForWorkflowCompletion({
    response,
    responseData,
    webhookUrl,
    apiBaseUrl,
    apiToken,
    workflowId,
    eventId: message.id,
    dispatchStartedMs,
    pollIntervalMs,
    pollTimeoutMs,
    fetchImpl,
    sleepImpl,
    nowImpl,
  });

  return {
    status: "completed",
    mode: completion.mode,
    assetName,
    sourceKey: key,
    runId: completion.runId,
  };
}

async function ensureNoActiveWorkflowRun({
  apiBaseUrl,
  workflowId,
  apiToken,
  eventId,
  pollIntervalMs,
  pollTimeoutMs,
  fetchImpl,
  sleepImpl,
  nowImpl,
}) {
  const deadline = nowImpl() + Math.min(pollTimeoutMs, 120_000);

  while (true) {
    const runs = await listWorkflowRuns({
      apiBaseUrl,
      workflowId,
      apiToken,
      fetchImpl,
    });
    const activeRun = runs.find((run) => isRunActive(run.status));
    if (!activeRun) {
      return null;
    }

    const triggerMatchesThisEvent =
      activeRun.trigger?.id === eventId ||
      activeRun.trigger?.event_id === eventId ||
      activeRun.event_id === eventId;

    if (triggerMatchesThisEvent && activeRun.id) {
      const done = await pollRunUntilComplete({
        apiBaseUrl,
        workflowId,
        runId: activeRun.id,
        apiToken,
        pollIntervalMs,
        pollTimeoutMs,
        fetchImpl,
        sleepImpl,
        nowImpl,
      });
      return { completed: true, runId: done.runId };
    }

    if (nowImpl() >= deadline) {
      throw new RetryableDispatchError(
        `Dagflows workflow ${workflowId} still has active run ${activeRun.id || "unknown"}; deferring message`,
        15
      );
    }

    await sleepImpl(pollIntervalMs);
  }
}

async function waitForWorkflowCompletion({
  response,
  responseData,
  webhookUrl,
  apiBaseUrl,
  apiToken,
  workflowId,
  eventId,
  dispatchStartedMs,
  pollIntervalMs,
  pollTimeoutMs,
  fetchImpl,
  sleepImpl,
  nowImpl,
}) {
  const statusUrl = extractStatusUrl(response, responseData, webhookUrl);
  const runId = extractRunId(responseData);
  const resolvedWorkflowId =
    extractWorkflowId(responseData) || workflowId || "";
  const dagflowsEventId = extractEventId(responseData);

  if (statusUrl) {
    return pollStatusUrlUntilComplete({
      statusUrl,
      apiToken,
      pollIntervalMs,
      pollTimeoutMs,
      fetchImpl,
      sleepImpl,
      nowImpl,
    });
  }

  if (!apiToken) {
    throw new RetryableDispatchError(
      `Dagflows returned HTTP ${response.status} asynchronously, but DAGFLOWS_API_TOKEN is missing to verify workflow completion`,
      30
    );
  }

  if (resolvedWorkflowId && runId) {
    return pollRunUntilComplete({
      apiBaseUrl,
      workflowId: resolvedWorkflowId,
      runId,
      apiToken,
      pollIntervalMs,
      pollTimeoutMs,
      fetchImpl,
      sleepImpl,
      nowImpl,
    });
  }

  if (dagflowsEventId) {
    return pollEventThenRunUntilComplete({
      apiBaseUrl,
      dagflowsEventId,
      fallbackWorkflowId: resolvedWorkflowId,
      apiToken,
      pollIntervalMs,
      pollTimeoutMs,
      fetchImpl,
      sleepImpl,
      nowImpl,
    });
  }

  if (resolvedWorkflowId) {
    return pollWorkflowRunsForCompletion({
      apiBaseUrl,
      workflowId: resolvedWorkflowId,
      apiToken,
      eventId,
      dispatchStartedMs,
      pollIntervalMs,
      pollTimeoutMs,
      fetchImpl,
      sleepImpl,
      nowImpl,
    });
  }

  throw new RetryableDispatchError(
    `Dagflows returned HTTP ${response.status} without run/event tracking fields and DAGFLOWS_WORKFLOW_ID is unset; refusing to acknowledge without completion verification`,
    30
  );
}

async function pollStatusUrlUntilComplete({
  statusUrl,
  apiToken,
  pollIntervalMs,
  pollTimeoutMs,
  fetchImpl,
  sleepImpl,
  nowImpl,
}) {
  const deadline = nowImpl() + pollTimeoutMs;
  let interval = pollIntervalMs;

  while (true) {
    const headers = apiToken ? { Authorization: `Bearer ${apiToken}` } : {};
    const res = await fetchImpl(statusUrl, {
      method: "GET",
      headers,
      signal: AbortSignal.timeout(DEFAULT_HTTP_TIMEOUT_MS),
    });

    if (!res.ok) {
      throw new RetryableDispatchError(
        `Dagflows status URL returned HTTP ${res.status}`,
        30
      );
    }

    const body = await safeReadJson(res);
    const payload = body?.data ?? body;
    const status = normalizeStatus(payload?.status);

    if (TERMINAL_SUCCESS_STATUSES.has(status)) {
      return { mode: "status_url_polling", runId: extractRunId(payload) };
    }
    if (TERMINAL_FAILURE_STATUSES.has(status)) {
      throw new RetryableDispatchError(
        `Dagflows workflow run ended with status '${status}'`,
        30
      );
    }

    if (nowImpl() >= deadline) {
      throw new RetryableDispatchError(
        `Timed out waiting for Dagflows status URL completion after ${pollTimeoutMs}ms`,
        30
      );
    }

    await sleepImpl(interval);
    interval = Math.min(Math.round(interval * 1.25), DEFAULT_MAX_POLL_INTERVAL_MS);
  }
}

async function pollEventThenRunUntilComplete({
  apiBaseUrl,
  dagflowsEventId,
  fallbackWorkflowId,
  apiToken,
  pollIntervalMs,
  pollTimeoutMs,
  fetchImpl,
  sleepImpl,
  nowImpl,
}) {
  const deadline = nowImpl() + pollTimeoutMs;
  let interval = pollIntervalMs;

  while (true) {
    const eventUrl = `${apiBaseUrl}/events/${encodeURIComponent(dagflowsEventId)}`;
    const res = await fetchImpl(eventUrl, {
      method: "GET",
      headers: { Authorization: `Bearer ${apiToken}` },
      signal: AbortSignal.timeout(DEFAULT_HTTP_TIMEOUT_MS),
    });

    if (!res.ok) {
      throw new RetryableDispatchError(
        `Dagflows events API returned HTTP ${res.status} for event ${dagflowsEventId}`,
        30
      );
    }

    const body = await safeReadJson(res);
    const eventObj = body?.data ?? body;
    const deliveries = Array.isArray(eventObj?.deliveries)
      ? eventObj.deliveries
      : [];

    const matchingDelivery =
      deliveries.find(
        (d) => !fallbackWorkflowId || d.workflow_id === fallbackWorkflowId
      ) || deliveries[0];

    if (matchingDelivery) {
      const deliveryStatus = normalizeStatus(matchingDelivery.status);
      if (TERMINAL_FAILURE_STATUSES.has(deliveryStatus)) {
        throw new RetryableDispatchError(
          `Dagflows delivery ${matchingDelivery.id || ""} failed with status '${deliveryStatus}': ${matchingDelivery.error || "no detail"}`,
          30
        );
      }

      if (matchingDelivery.run_id) {
        const wfId = matchingDelivery.workflow_id || fallbackWorkflowId;
        if (!wfId) {
          throw new RetryableDispatchError(
            "Dagflows delivery reported run_id without workflow_id",
            30
          );
        }
        const remainingMs = Math.max(pollIntervalMs, deadline - nowImpl());
        return pollRunUntilComplete({
          apiBaseUrl,
          workflowId: wfId,
          runId: matchingDelivery.run_id,
          apiToken,
          pollIntervalMs,
          pollTimeoutMs: remainingMs,
          fetchImpl,
          sleepImpl,
          nowImpl,
        });
      }
    }

    if (nowImpl() >= deadline) {
      throw new RetryableDispatchError(
        `Timed out waiting for Dagflows event ${dagflowsEventId} to start a run`,
        30
      );
    }

    await sleepImpl(interval);
    interval = Math.min(Math.round(interval * 1.25), DEFAULT_MAX_POLL_INTERVAL_MS);
  }
}

async function pollWorkflowRunsForCompletion({
  apiBaseUrl,
  workflowId,
  apiToken,
  eventId,
  dispatchStartedMs,
  pollIntervalMs,
  pollTimeoutMs,
  fetchImpl,
  sleepImpl,
  nowImpl,
}) {
  const deadline = nowImpl() + pollTimeoutMs;
  let interval = pollIntervalMs;
  let trackedRunId = "";

  while (true) {
    if (!trackedRunId) {
      const runs = await listWorkflowRuns({
        apiBaseUrl,
        workflowId,
        apiToken,
        fetchImpl,
      });

      const matched =
        runs.find(
          (run) =>
            run.trigger?.id === eventId ||
            run.trigger?.event_id === eventId ||
            run.event_id === eventId
        ) ||
        runs.find((run) => {
          const createdMs = Date.parse(
            run.created_at || run.started_at || run.trigger?.received_at || ""
          );
          return (
            Number.isFinite(createdMs) &&
            createdMs >= dispatchStartedMs - 10_000
          );
        });

      if (matched?.id) {
        trackedRunId = matched.id;
        const status = normalizeStatus(matched.status);
        if (TERMINAL_SUCCESS_STATUSES.has(status)) {
          return { mode: "workflow_runs_polling", runId: trackedRunId };
        }
        if (TERMINAL_FAILURE_STATUSES.has(status)) {
          throw new RetryableDispatchError(
            `Dagflows run ${trackedRunId} failed with status '${status}'`,
            30
          );
        }
      }
    } else {
      const remainingMs = Math.max(pollIntervalMs, deadline - nowImpl());
      return pollRunUntilComplete({
        apiBaseUrl,
        workflowId,
        runId: trackedRunId,
        apiToken,
        pollIntervalMs,
        pollTimeoutMs: remainingMs,
        fetchImpl,
        sleepImpl,
        nowImpl,
      });
    }

    if (nowImpl() >= deadline) {
      throw new RetryableDispatchError(
        `Timed out waiting for Dagflows workflow ${workflowId} run completion`,
        30
      );
    }

    await sleepImpl(interval);
    interval = Math.min(Math.round(interval * 1.25), DEFAULT_MAX_POLL_INTERVAL_MS);
  }
}

async function pollRunUntilComplete({
  apiBaseUrl,
  workflowId,
  runId,
  apiToken,
  pollIntervalMs,
  pollTimeoutMs,
  fetchImpl,
  sleepImpl,
  nowImpl,
}) {
  const deadline = nowImpl() + pollTimeoutMs;
  let interval = pollIntervalMs;
  const runUrl = `${apiBaseUrl}/workflows/${encodeURIComponent(workflowId)}/runs/${encodeURIComponent(runId)}`;

  while (true) {
    const res = await fetchImpl(runUrl, {
      method: "GET",
      headers: { Authorization: `Bearer ${apiToken}` },
      signal: AbortSignal.timeout(DEFAULT_HTTP_TIMEOUT_MS),
    });

    if (!res.ok) {
      throw new RetryableDispatchError(
        `Dagflows run status API returned HTTP ${res.status} for run ${runId}`,
        30
      );
    }

    const body = await safeReadJson(res);
    const run = body?.data ?? body;
    const status = normalizeStatus(run?.status);

    if (TERMINAL_SUCCESS_STATUSES.has(status)) {
      return { mode: "run_status_polling", runId };
    }
    if (TERMINAL_FAILURE_STATUSES.has(status)) {
      throw new RetryableDispatchError(
        `Dagflows run ${runId} failed with status '${status}'`,
        30
      );
    }

    if (nowImpl() >= deadline) {
      throw new RetryableDispatchError(
        `Timed out waiting for Dagflows run ${runId} to finish after ${pollTimeoutMs}ms`,
        30
      );
    }

    await sleepImpl(interval);
    interval = Math.min(Math.round(interval * 1.25), DEFAULT_MAX_POLL_INTERVAL_MS);
  }
}

async function listWorkflowRuns({
  apiBaseUrl,
  workflowId,
  apiToken,
  fetchImpl,
}) {
  const url = `${apiBaseUrl}/workflows/${encodeURIComponent(workflowId)}/runs?limit=10`;
  const res = await fetchImpl(url, {
    method: "GET",
    headers: { Authorization: `Bearer ${apiToken}` },
    signal: AbortSignal.timeout(DEFAULT_HTTP_TIMEOUT_MS),
  });

  if (!res.ok) {
    throw new RetryableDispatchError(
      `Dagflows runs list API returned HTTP ${res.status}`,
      30
    );
  }

  const body = await safeReadJson(res);
  const rows = Array.isArray(body) ? body : body?.data;
  return Array.isArray(rows) ? rows : [];
}

function isRunActive(status) {
  const normalized = normalizeStatus(status);
  if (!normalized) return false;
  return (
    !TERMINAL_SUCCESS_STATUSES.has(normalized) &&
    !TERMINAL_FAILURE_STATUSES.has(normalized)
  );
}

function normalizeStatus(status) {
  return typeof status === "string" ? status.trim().toLowerCase() : "";
}

function extractStatusUrl(response, data, baseWebhookUrl) {
  const candidate =
    data?.status_url ||
    data?.data?.status_url ||
    response.headers?.get?.("Location") ||
    "";
  if (typeof candidate !== "string" || !candidate.trim()) {
    return "";
  }
  try {
    return new URL(candidate.trim(), baseWebhookUrl).toString();
  } catch {
    return "";
  }
}

function extractRunId(data) {
  const raw = data?.run_id ?? data?.data?.run_id ?? data?.run?.id ?? "";
  return typeof raw === "string" ? raw.trim() : "";
}

function extractWorkflowId(data) {
  const raw = data?.workflow_id ?? data?.data?.workflow_id ?? "";
  return typeof raw === "string" ? raw.trim() : "";
}

function extractEventId(data) {
  const raw =
    data?.event_id ??
    data?.data?.event_id ??
    data?.event?.id ??
    data?.id ??
    data?.data?.id ??
    "";
  return typeof raw === "string" ? raw.trim() : "";
}

async function signDagflowsPayload(secret, timestampSeconds, bodyText) {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const signatureBuffer = await crypto.subtle.sign(
    "HMAC",
    key,
    encoder.encode(`${timestampSeconds}.${bodyText}`)
  );
  const hex = Array.from(new Uint8Array(signatureBuffer), (byte) =>
    byte.toString(16).padStart(2, "0")
  ).join("");
  return `t=${timestampSeconds},v1=${hex}`;
}

function parseAndValidateFilename(filename) {
  if (!filename || filename === "." || filename === ".." || filename.includes("..")) {
    throw new Error(`Invalid image filename: ${filename}`);
  }
  const extensionIndex = filename.lastIndexOf(".");
  if (extensionIndex <= 0 || extensionIndex === filename.length - 1) {
    throw new Error("Invalid image filename");
  }
  const assetName = filename.slice(0, extensionIndex);
  const extension = filename.slice(extensionIndex + 1).toLowerCase();

  if (!ASSET_NAME_PATTERN.test(assetName) || assetName.endsWith(".")) {
    throw new Error(`Invalid asset name: ${assetName}`);
  }
  return { assetName, extension };
}

function parseEvent(body) {
  if (typeof body === "string") {
    return JSON.parse(body);
  }
  return body;
}

function normalizeMetadata(metadata) {
  const result = {};
  for (const [key, value] of Object.entries(metadata)) {
    result[String(key).trim().toLowerCase()] = String(value).trim();
  }
  return result;
}

function parsePositiveInteger(value, field, maxValue) {
  if (typeof value !== "string" || !STRICT_INT_PATTERN.test(value)) {
    throw new Error(`Invalid metadata: ${field}`);
  }
  const number = Number(value);
  if (!Number.isSafeInteger(number) || number <= 0 || number > maxValue) {
    throw new Error(`Invalid metadata: ${field}`);
  }
  return number;
}

function parseBoolean(value, field) {
  const normalized = typeof value === "string" ? value.toLowerCase() : "";
  if (normalized === "true") return true;
  if (normalized === "false") return false;
  throw new Error(`Invalid boolean metadata: ${field}`);
}

function parseFormats(value) {
  if (!value) return [];

  let items;
  if (value.startsWith("[")) {
    let parsed;
    try {
      parsed = JSON.parse(value);
    } catch {
      throw new Error("Invalid JSON array in metadata: formats");
    }
    if (!Array.isArray(parsed) || !parsed.every((item) => typeof item === "string")) {
      throw new Error("Metadata 'formats' JSON value must be an array of strings");
    }
    items = parsed.map((format) => format.trim().toLowerCase());
  } else {
    items = value.split(",").map((format) => format.trim().toLowerCase());
    if (items.some((item) => item === "")) {
      throw new Error("Metadata 'formats' contains an empty entry");
    }
  }

  return Array.from(new Set(items));
}

function validateHttpUrl(raw, fieldName) {
  let parsed;
  try {
    parsed = new URL(String(raw).trim());
  } catch {
    throw new Error(`${fieldName} is not a valid URL`);
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    throw new Error(`${fieldName} must use http or https`);
  }
  return parsed.toString();
}

function normalizeApiBaseUrl(raw) {
  const candidate = (raw || DEFAULT_DAGFLOWS_API_BASE_URL).trim().replace(/\/+$/, "");
  validateHttpUrl(candidate, "DAGFLOWS_API_BASE_URL");
  return candidate;
}

function positiveIntFromEnv(raw, fallback) {
  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return fallback;
  }
  const parsed = Number(raw);
  if (!Number.isSafeInteger(parsed) || parsed <= 0) {
    throw new Error(`Expected positive integer config, got '${raw}'`);
  }
  return parsed;
}

async function safeReadText(response) {
  try {
    return await response.text();
  } catch {
    return "";
  }
}

async function safeReadJson(response) {
  const text = await safeReadText(response);
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
