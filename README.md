# Foodazy Asset Processing Pipeline

Production image optimization and publication pipeline for **Foodazy** built with **Python 3.12**, **Dagflows**, **Cloudflare R2** (S3-compatible API), **Cloudflare D1**, and a **Cloudflare Queues** JavaScript consumer Worker.

---

## Architecture Overview

```text
R2 Upload (previews/<file>)
        |
        v
Cloudflare R2 Event Notification
        |
        v
Cloudflare Queue (foodazy-asset-upload-events)
  [max_concurrency=1, batch_size=1, max_retries=3, DLQ=foodazy-asset-upload-failed]
        |
        v
JavaScript Queue Consumer (foodazy-asset-queue-consumer)
  - Filters direct children of previews/ (ignores assets/, nested keys, deletes)
  - Reads & validates R2 custom metadata via ASSETS_BUCKET.head()
  - Checks active Dagflows runs to guarantee sequential single-workflow execution
  - Triggers signed Dagflows webhook (X-Dagflows-Signature + Idempotency-Key)
  - Polls Dagflows API until terminal status before calling message.ack()
        |
        v
Dagflows Python Workflow (foodazy-asset-pipeline — 2 nodes)
  +----------------------------------------------------------+
  | Node 1: process_and_upload_asset                         |
  |   1. Validate source bucket, previews/ key, filename     |
  |   2. head_object() -> validate R2 custom metadata        |
  |   3. Stream download into isolated TemporaryDirectory    |
  |   4. Pillow verify(), EXIF transpose, aspect ratio check |
  |   5. Explicit transparency & metadata stripping          |
  |   6. Encode requested formats (webp, avif, png, jpeg)    |
  |   7. Upload deterministic assets/<name>.<fmt> to R2      |
  +----------------------------------------------------------+
        |
        v
  +----------------------------------------------------------+
  | Node 2: update_asset_configuration                       |
  |   1. Validate Node 1 variant output                      |
  |   2. Parameterized D1 upsert into configurations         |
  |      (config_key=assets.<name>, type=asset, is_public=1) |
  |   3. Delete previews/<original_filename> from R2         |
  |      (Retains preview if D1 fails; preserves asset if    |
  |       cleanup fails and reports status)                  |
  +----------------------------------------------------------+
        |
        v
Public CDN (https://cdn.foodazy.com/assets/...) + Config API (https://config.foodazy.com/configurations)
```

---

## Verified Existing Infrastructure

Inspected directly against the Cloudflare account (`6764ac6055bdd15d9558b1d0c9f4894a`):

| Resource | Deployed Value / Binding | Notes |
|---|---|---|
| Configuration Worker | `asset-config-api` | Bound to `DB`, custom domain `https://config.foodazy.com` |
| D1 Database | `foodazy` (`13b8f915-8d84-4b5d-b65c-0272a7ab4e85`) | Table `configurations` with `UNIQUE(scope, config_key)` |
| R2 Bucket | `foodazy` | Custom domain `https://cdn.foodazy.com` (active) |
| Queue | `foodazy-asset-upload-events` (`97d2b12de67e4318bcf32465ec9ff3a7`) | `batch_size=1`, `max_concurrency=1`, `max_retries=3`, `retry_delay=30` |
| Dead-letter Queue | `foodazy-asset-upload-failed` (`e1d95c41469d4096be7ee1720b36ce90`) | Configured on consumer |
| Queue Consumer Worker | `foodazy-asset-queue-consumer` | Bound to `ASSETS_BUCKET`, `DAGFLOWS_API_TOKEN`, `DAGFLOWS_WEBHOOK_URL` |

### Infrastructure Gaps Identified During Inspection

1. **R2 Bucket Event Notifications (`foodazy` -> `foodazy-asset-upload-events`)**:
   Querying `GET /accounts/{account_id}/event_notifications/r2/foodazy/configuration` returned HTTP `404` (`No event notification config found for bucket 'foodazy'`). Attach an R2 event notification rule on bucket `foodazy` for `PutObject`, `CopyObject`, and `CompleteMultipartUpload` with prefix `previews/` targeting queue `foodazy-asset-upload-events`.
2. **`foodazy-asset-queue-consumer` Configuration**:
   - `DAGFLOWS_WEBHOOK_URL` is currently set to placeholder `"https://example.com"` — update to the Dagflows webhook URL created for trigger `asset_uploaded`.
   - Set `DAGFLOWS_WORKFLOW_ID` (plain var) and `DAGFLOWS_WEBHOOK_SECRET` (Worker secret, if webhook signing is enabled in Dagflows) so the consumer enforces pre-dispatch sequential serialization and verifies HTTP `202` runs to terminal completion before calling `message.ack()`.

---

## Project Structure

```text
.
├── workflow.py                          # Dagflows Workflow ("foodazy-asset-pipeline") with trigger + 2 nodes
├── main.py                              # Re-exports workflow & nodes
├── upload_ui.py                         # Local R2 uploader server with preflight validation
├── uploader/
│   ├── index.html                       # Browser asset uploader UI (aspect-ratio crop dialog + metadata)
│   ├── styles.css                       # Light/dark accessible styling for uploader UI
│   └── app.js                           # Interactive canvas cropper, metadata validation & upload client
├── pyproject.toml                       # uv / Python 3.12 project & tool configuration
├── uv.lock                              # Exact pinned dependency lockfile for Dagflows & local dev
├── requirements.txt                     # Pip-compatible dependency list
├── .env.example                         # Environment variable template
├── nodes/
│   ├── __init__.py
│   ├── process_and_upload_asset.py      # Node 1: R2 fetch, Pillow processing, R2 upload
│   └── update_asset_configuration.py    # Node 2: D1 upsert & previews/ deletion
├── shared/
│   ├── __init__.py
│   ├── config.py                        # R2, D1, CDN, and safety bounds configuration
│   ├── d1_client.py                     # Cloudflare D1 REST API client (parameterized SQL)
│   ├── errors.py                        # Dagflows Fail-backed domain exceptions
│   ├── image_processor.py               # Pillow validation, EXIF transpose, aspect ratio, encoders
│   ├── models.py                        # TypedDict & dataclass contracts for Dagflows schemas
│   ├── r2_client.py                     # boto3 R2 S3-compatible wrapper
│   └── validators.py                    # Key, path traversal, bucket, metadata & output validators
├── worker/
│   ├── wrangler.jsonc                   # Queue consumer Worker configuration
│   ├── src/
│   │   └── index.js                     # Updated Cloudflare Queue consumer (202 completion polling)
│   └── test/
│       └── index.test.js                # Node built-in test suite for queue consumer
└── tests/
    ├── __init__.py
    ├── conftest.py                      # In-memory R2 S3 mock & SQLite-backed D1 REST mock
    ├── test_asset_validation.py         # Key, filename, bucket, metadata validation tests
    ├── test_d1_upsert.py                # Parameterized D1 upsert & error classification tests
    ├── test_image_processor.py          # Pillow encoding, AVIF/WebP, transparency, EXIF tests
    ├── test_pipeline.py                 # All 12 pipeline scenarios + Dagflows manifest/CLI tests
    └── test_uploader.py                 # Local uploader UI server, crop/aspect-ratio & R2 metadata tests
```

---

## Dependencies & Runtime Verification

Python runtime verified on Python `3.12.12`:

- `dagflows>=0.7.2`
- `boto3>=1.45.2`
- `pillow>=13.0.0` (verified `PIL.features.check("webp") == True`, `PIL.features.check("avif") == True`, `libavif` bundled natively; `shared/image_processor.py` also falls back to importing `pillow_avif` if ever deployed on an older Pillow runtime and fails fast with `EncoderUnavailableError` if an encoder is missing)
- `requests>=2.34.2`
- `python-dotenv>=1.2.4`

Dev dependencies: `pytest>=9.2.0`, `mypy>=2.5.0`, `ruff>=0.17.8`.

---

## Required Environment Variables & Secrets

### Dagflows Node 1 (`process_and_upload_asset`)

Configure in **Dagflows Dashboard → Workflow Settings → ENVs & Secrets**:

| Variable | Type | Purpose |
|---|---|---|
| `R2_ACCOUNT_ID` | Env Var | Cloudflare account ID for R2 S3 endpoint |
| `R2_ACCESS_KEY_ID` | Secret | Scoped R2 S3 API access key |
| `R2_SECRET_ACCESS_KEY` | Secret | Scoped R2 S3 API secret key |
| `R2_BUCKET_NAME` | Env Var | Target R2 bucket (`foodazy`) |
| `CDN_BASE_URL` | Env Var | Public CDN base URL (`https://cdn.foodazy.com`) |

> Node 1 intentionally does **not** declare or receive `CLOUDFLARE_API_TOKEN` or `D1_DATABASE_ID`.

### Dagflows Node 2 (`update_asset_configuration`)

| Variable | Type | Purpose |
|---|---|---|
| `CLOUDFLARE_ACCOUNT_ID` | Env Var | Cloudflare account ID (`6764ac6055bdd15d9558b1d0c9f4894a`) |
| `D1_DATABASE_ID` | Env Var | D1 database UUID (`13b8f915-8d84-4b5d-b65c-0272a7ab4e85`) |
| `CLOUDFLARE_API_TOKEN` | Secret | Cloudflare API token with D1 Write permission |
| `R2_ACCOUNT_ID` | Env Var | Cloudflare account ID for R2 S3 endpoint |
| `R2_ACCESS_KEY_ID` | Secret | Scoped R2 S3 API access key |
| `R2_SECRET_ACCESS_KEY` | Secret | Scoped R2 S3 API secret key |
| `R2_BUCKET_NAME` | Env Var | Target R2 bucket (`foodazy`) |

### Cloudflare Worker (`foodazy-asset-queue-consumer`)

| Variable / Secret | Kind | Value / Notes |
|---|---|---|
| `ASSETS_BUCKET` | R2 Binding | Bucket `foodazy` |
| `R2_BUCKET_NAME` | Var | `foodazy` |
| `DAGFLOWS_WEBHOOK_URL` | Var | Webhook URL from Dagflows Trigger (`asset_uploaded`) |
| `DAGFLOWS_WORKFLOW_ID` | Var | Dagflows workflow UUID (enables active-run serialization & run polling) |
| `DAGFLOWS_API_BASE_URL` | Var | `https://api.dagflows.com/api/v1` |
| `DAGFLOWS_API_TOKEN` | Secret | Dagflows API bearer token for `/events/{id}` and `/workflows/{id}/runs` polling |
| `DAGFLOWS_WEBHOOK_SECRET` | Secret | Webhook HMAC-SHA256 signing secret (`X-Dagflows-Signature`) |

---

## R2 Custom Metadata Contract

Every object uploaded to `previews/<name>.<ext>` must provide R2 custom metadata:

| Key | Format | Example |
|---|---|---|
| `width` | Positive integer (`1..10000`) | `64` |
| `height` | Positive integer (`1..10000`) | `64` |
| `formats` | Comma-separated or JSON array (`webp`, `avif`, `png`, `jpeg`) | `webp,avif` or `["webp","avif"]` |
| `compress` | `"true"` or `"false"` | `true` |
| `remove-metadata` | `"true"` or `"false"` | `true` |
| `preserve-transparency` | `"true"` or `"false"` | `true` |
| `on-duplicate` | `"replace"` (defaults to `"replace"` if omitted) | `replace` |

Aspect ratio is strictly validated without cropping, stretching, or padding (`source_width * target_height == source_height * target_width`) after EXIF orientation transposition.

### Local Asset Uploader UI (Crop + Metadata + R2 Upload)

Instead of uploading raw files manually in the Cloudflare dashboard without metadata, launch the local uploader UI:

```bash
cp .env.example .env   # Fill in R2_* credentials and DAGFLOWS_WEBHOOK_URL
uv run python upload_ui.py --open
```

The UI checks your image's aspect ratio against the desired `width × height`, automatically opens a modal crop dialog when they don't match, collects all required R2 custom metadata, validates filename and transparency rules, uploads directly to `previews/<asset-name>.<ext>`, and automatically fires `DAGFLOWS_WEBHOOK_URL` (`POST {}` with `Content-Type: application/json`) to start processing.

---

## Dagflows Setup & Deployment

1. **Validate locally**:
   ```bash
   uv sync
   uv run python -m dagflows build validate workflow
   uv run python -m dagflows build manifest workflow -o dagflows-manifest.json
   ```
2. **Create & Deploy in Dagflows**:
   - Push this repository to GitHub.
   - In [app.dagflows.com](https://app.dagflows.com), create a workflow pointing to this repository (root directory `/`).
   - Add the required ENVs & Secrets listed above under **Settings → ENVs & Secrets**.
   - Set **Max concurrent runs** to `1`.
   - Click **Deploy**.
3. **Connect Webhook Trigger**:
   - Open the workflow's **Triggers** tab, click **Connect** on `asset_uploaded`, and choose **Create a webhook for this** (keep **Require a signature** enabled).
   - Copy the generated **Webhook URL** and **Signing secret** (plus the workflow ID from the workflow URL/settings).
4. **Update & Deploy Cloudflare Queue Consumer**:
   ```bash
   cd worker
   # Update DAGFLOWS_WEBHOOK_URL and DAGFLOWS_WORKFLOW_ID in wrangler.jsonc
   npx wrangler secret put DAGFLOWS_API_TOKEN --name foodazy-asset-queue-consumer
   npx wrangler secret put DAGFLOWS_WEBHOOK_SECRET --name foodazy-asset-queue-consumer
   npx wrangler deploy
   ```
5. **Attach R2 Event Notification Rule** (if not yet enabled on `foodazy`):
   ```bash
   npx wrangler r2 bucket notification create foodazy \
     --event-type object-create \
     --prefix previews/ \
     --queue foodazy-asset-upload-events
   ```

---

## Testing Instructions

Run Python type checks, linting, formatting checks, and all Python tests:

```bash
uv run mypy . --strict
uv run ruff check .
uv run ruff format --check .
uv run pytest -v --tb=short
```

Run JavaScript queue consumer tests (requires Node.js 22+):

```bash
node --test worker/test/index.test.js
```

### Manual Trigger Mode (Free Plan — No R2 Event Notifications Needed)

The Dagflows workflow `foodazy-asset-pipeline` accepts a minimal `{}` trigger (Dagflows webhook ingress requires `Content-Type: application/json` and a JSON body):

```bash
curl -X POST https://hooks.dagflows.com/hooks/Ak5p1aJoSqiim4wHK4Zg2A \
  -H "Content-Type: application/json" \
  -d '{}'
```

When triggered:
1. **Node 1 (`process_and_upload_asset`)** lists all objects under `foodazy/previews/`, skips folder placeholders and nested paths, validates and encodes each valid image one by one, and uploads variants to `assets/<name>.<fmt>`.
2. **Node 2 (`update_asset_configuration`)** upserts each processed asset into D1 (`configurations`, `is_public=1`) and deletes its original file from `previews/`.
3. Per-asset errors (invalid filename, missing metadata, aspect-ratio mismatch, D1 failure) are isolated and reported in the summary while keeping failed previews in `previews/` untouched.

Run a Dagflows node locally with an empty trigger payload:

```bash
uv run python -m dagflows --json dev run workflow:process_and_upload_asset \
  --input asset_uploaded='{}'
```
