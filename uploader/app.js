const MAX_SOURCE_BYTES = 25 * 1024 * 1024;
const MAX_DIMENSION = 10_000;
const SUPPORTED_INPUT_EXTS = new Set(["png", "jpg", "jpeg", "webp", "avif"]);
const ASSET_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const STRICT_INT_RE = /^[0-9]+$/;
const HANDLE_RADIUS = 16;

const els = {
  r2StatusPill: document.getElementById("r2-status-pill"),
  r2ConfigBanner: document.getElementById("r2-config-banner"),
  dropzone: document.getElementById("dropzone"),
  fileInput: document.getElementById("file-input"),
  previewPanel: document.getElementById("preview-panel"),
  previewImage: document.getElementById("preview-image"),
  previewFileInfo: document.getElementById("preview-file-info"),
  previewDimInfo: document.getElementById("preview-dim-info"),
  previewAlphaInfo: document.getElementById("preview-alpha-info"),
  ratioStatusBox: document.getElementById("ratio-status-box"),
  ratioStatusText: document.getElementById("ratio-status-text"),
  openCropBtn: document.getElementById("open-crop-btn"),
  revertCropBtn: document.getElementById("revert-crop-btn"),
  changeFileBtn: document.getElementById("change-file-btn"),
  form: document.getElementById("asset-form"),
  assetNameInput: document.getElementById("asset-name"),
  duplicateNotice: document.getElementById("duplicate-notice"),
  targetWidthInput: document.getElementById("target-width"),
  targetHeightInput: document.getElementById("target-height"),
  matchSourceBtn: document.getElementById("match-source-btn"),
  presetButtons: Array.from(document.querySelectorAll(".preset-pills .pill-btn[data-w]")),
  formatInputs: Array.from(document.querySelectorAll('input[name="formats"]')),
  formatsError: document.getElementById("formats-error"),
  optCompress: document.getElementById("opt-compress"),
  optRemoveMetadata: document.getElementById("opt-remove-metadata"),
  optPreserveTransparency: document.getElementById("opt-preserve-transparency"),
  jpegAlphaWarning: document.getElementById("jpeg-alpha-warning"),
  r2KeyPreview: document.getElementById("r2-key-preview"),
  d1KeyPreview: document.getElementById("d1-key-preview"),
  cdnPreview: document.getElementById("cdn-preview"),
  formErrorSummary: document.getElementById("form-error-summary"),
  uploadProgressWrap: document.getElementById("upload-progress-wrap"),
  uploadProgress: document.getElementById("upload-progress"),
  uploadProgressLabel: document.getElementById("upload-progress-label"),
  uploadProgressPct: document.getElementById("upload-progress-pct"),
  submitBtn: document.getElementById("submit-btn"),
  uploadResult: document.getElementById("upload-result"),
  bucketLists: document.getElementById("bucket-lists"),
  refreshBucketBtn: document.getElementById("refresh-bucket-btn"),
  cropDialog: document.getElementById("crop-dialog"),
  cropDialogSubtitle: document.getElementById("crop-dialog-subtitle"),
  cropCloseX: document.getElementById("crop-close-x"),
  cropCancelBtn: document.getElementById("crop-cancel-btn"),
  cropCenterBtn: document.getElementById("crop-center-btn"),
  cropApplyBtn: document.getElementById("crop-apply-btn"),
  cropApplyUploadBtn: document.getElementById("crop-apply-upload-btn"),
  cropCanvas: document.getElementById("crop-canvas"),
  cropSelectionReadout: document.getElementById("crop-selection-readout"),
  cropOutputReadout: document.getElementById("crop-output-readout"),
  cropUpscaleWarning: document.getElementById("crop-upscale-warning"),
  cropRatioButtons: Array.from(document.querySelectorAll(".crop-ratio-btn")),
  cropRatioTargetBtn: document.getElementById("crop-ratio-target-btn"),
};

const state = {
  originalFile: null,
  originalBitmap: null,
  originalWidth: 0,
  originalHeight: 0,
  originalHasAlpha: false,
  originalExt: "png",
  originalMime: "image/png",
  activeBlob: null,
  activeExt: "png",
  activeWidth: 0,
  activeHeight: 0,
  activeHasAlpha: false,
  isCropped: false,
  previewUrl: null,
  assetNameEdited: false,
  cdnBaseUrl: "https://cdn.foodazy.com",
  existingAssets: new Set(),
  existingPreviews: new Set(),
  r2Connected: false,
  crop: {
    targetW: 512,
    targetH: 512,
    savedTargetW: "512",
    savedTargetH: "512",
    rect: { x: 0, y: 0, w: 100, h: 100 },
    drawBox: { x: 0, y: 0, w: 100, h: 100, scale: 1 },
    dragMode: null,
    pointerId: null,
    startPx: { x: 0, y: 0 },
    startRect: null,
    activeRatioMode: "target",
  },
};

/* ---------- Math & Formatting Helpers ---------- */

function gcd(a, b) {
  let x = Math.abs(Math.trunc(a));
  let y = Math.abs(Math.trunc(b));
  while (y !== 0) {
    const t = y;
    y = x % y;
    x = t;
  }
  return x || 1;
}

function formatRatio(w, h) {
  if (!w || !h) return "—";
  const g = gcd(w, h);
  return `${w / g}:${h / g}`;
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function parsePositiveDim(raw) {
  const text = String(raw ?? "").trim();
  if (!STRICT_INT_RE.test(text)) return null;
  const n = Number(text);
  if (!Number.isSafeInteger(n) || n <= 0 || n > MAX_DIMENSION) return null;
  return n;
}

function getTargetDimensions() {
  return {
    width: parsePositiveDim(els.targetWidthInput.value),
    height: parsePositiveDim(els.targetHeightInput.value),
  };
}

function getSelectedFormats() {
  return els.formatInputs.filter((input) => input.checked).map((input) => input.value);
}

function isAspectRatioMatch(srcW, srcH, dstW, dstH) {
  if (!srcW || !srcH || !dstW || !dstH) return false;
  return srcW * dstH === srcH * dstW;
}

function sanitizeAssetName(filename) {
  const dotIdx = filename.lastIndexOf(".");
  const stem = dotIdx > 0 ? filename.slice(0, dotIdx) : filename;
  let cleaned = stem
    .replace(/[^A-Za-z0-9._-]+/g, "-")
    .replace(/\.{2,}/g, ".")
    .replace(/^[^A-Za-z0-9]+/, "")
    .replace(/\.+$/, "")
    .replace(/-{2,}/g, "-");
  if (cleaned.length > 128) {
    cleaned = cleaned.slice(0, 128).replace(/\.+$/, "");
  }
  return ASSET_NAME_RE.test(cleaned) ? cleaned : "asset";
}

function extractExtension(filename) {
  const idx = filename.lastIndexOf(".");
  if (idx <= 0 || idx === filename.length - 1) return "";
  return filename.slice(idx + 1).toLowerCase();
}

/* ---------- Modern Web Guidance ARIA & Validation Sync ---------- */

const supportsUserInvalid = (() => {
  try {
    return CSS.supports("selector(:user-invalid)");
  } catch {
    return false;
  }
})();

const announcer = document.createElement("div");
announcer.setAttribute("aria-live", "polite");
announcer.classList.add("visually-hidden");
document.body.append(announcer);
let announceTimer = null;
let announcedField = null;
const dirtyControls = new WeakMap();
const flaggedControls = new WeakSet();
const announcedControls = new WeakSet();

function linkError(el, shown) {
  const errorId = el.dataset.error;
  if (!errorId) return;
  const ids = (el.getAttribute("aria-describedby") || "")
    .split(/\s+/)
    .filter((id) => id && id !== errorId);
  if (shown) ids.push(errorId);
  if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
  else el.removeAttribute("aria-describedby");
}

function spokenText(node) {
  const copy = node.cloneNode(true);
  copy.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
  copy.querySelectorAll('[role="img"][aria-label]').forEach((n) => {
    n.replaceWith(`${n.getAttribute("aria-label")}: `);
  });
  return copy.textContent.replace(/\s+/g, " ").trim();
}

function announceError(el) {
  const errorEl = document.getElementById(el.dataset.error || "");
  if (!errorEl) return;
  const label = el.labels?.[0] ? `${spokenText(el.labels[0])}: ` : "";
  clearTimeout(announceTimer);
  announcer.textContent = "";
  announcedField = el;
  announceTimer = setTimeout(() => {
    announcer.textContent = label + spokenText(errorEl);
  }, 500);
}

function syncCustomValidity(el) {
  if (el === els.assetNameInput) {
    const val = el.value;
    if (!val) {
      el.setCustomValidity("Asset name is required.");
    } else if (val.includes("..") || val.endsWith(".") || !ASSET_NAME_RE.test(val)) {
      el.setCustomValidity(
        "Use 1–128 alphanumeric, '.', '_', or '-' characters without spaces, '..', or trailing dots."
      );
    } else {
      el.setCustomValidity("");
    }
  } else if (el === els.targetWidthInput || el === els.targetHeightInput) {
    const n = parsePositiveDim(el.value);
    el.setCustomValidity(n === null ? "Enter a whole number between 1 and 10000." : "");
  }
}

function syncAria(el, announce = false) {
  if (!el?.matches?.("input, select, textarea")) return;
  if (el.type === "checkbox" || el.type === "radio") return;

  syncCustomValidity(el);

  let isInvalid = false;
  if (supportsUserInvalid) {
    isInvalid = el.matches(":user-invalid");
  } else {
    const stateObj = dirtyControls.get(el);
    isInvalid = Boolean(stateObj?.hasBlurred && !el.validity.valid);
    el.classList.toggle("user-invalid-fallback", isInvalid);
    el.classList.toggle("user-valid-fallback", Boolean(stateObj?.hasBlurred && el.validity.valid));
  }

  if (isInvalid) {
    if (announce && !announcedControls.has(el)) {
      announceError(el);
      announcedControls.add(el);
    }
    el.setAttribute("aria-invalid", "true");
    linkError(el, true);
    flaggedControls.add(el);
  } else if (flaggedControls.has(el) || el.getAttribute("aria-invalid") !== "true") {
    el.setAttribute("aria-invalid", "false");
    linkError(el, false);
    flaggedControls.delete(el);
    announcedControls.delete(el);
    if (announcedField === el) {
      clearTimeout(announceTimer);
      announcer.textContent = "";
    }
  }
}

function initFormValidation() {
  els.form.querySelectorAll('input[type="text"]').forEach((el) => {
    el.setAttribute("aria-invalid", "false");
    syncCustomValidity(el);
  });

  els.form.addEventListener(
    "blur",
    (e) => {
      const target = e.target;
      if (target?.matches?.('input[type="text"]')) {
        const entry = dirtyControls.get(target) || { hasInteracted: false, hasBlurred: false };
        entry.hasBlurred = true;
        dirtyControls.set(target, entry);
        syncAria(target, true);
      }
    },
    true
  );

  els.form.addEventListener("input", (e) => {
    const target = e.target;
    if (target?.matches?.('input[type="text"]')) {
      const entry = dirtyControls.get(target) || { hasInteracted: false, hasBlurred: false };
      entry.hasInteracted = true;
      dirtyControls.set(target, entry);
      syncCustomValidity(target);
      syncAria(target, false);
    }
  });

  els.form.addEventListener(
    "invalid",
    (e) => {
      const target = e.target;
      if (target?.matches?.('input[type="text"]')) {
        const entry = dirtyControls.get(target) || { hasInteracted: false, hasBlurred: false };
        entry.hasInteracted = true;
        entry.hasBlurred = true;
        dirtyControls.set(target, entry);
        announcedControls.add(target);
        syncAria(target, false);
      }
    },
    true
  );
}

/* ---------- Image Decoding & Alpha Inspection ---------- */

async function decodeImageFile(file) {
  if (typeof createImageBitmap === "function") {
    try {
      return await createImageBitmap(file, { imageOrientation: "from-image" });
    } catch {
      try {
        return await createImageBitmap(file);
      } catch {
        // Fall through to HTMLImageElement fallback.
      }
    }
  }

  const url = URL.createObjectURL(file);
  try {
    const img = new Image();
    img.src = url;
    await img.decode();
    return img;
  } finally {
    URL.revokeObjectURL(url);
  }
}

function detectTransparency(source, width, height) {
  const maxProbe = 512;
  const scale = Math.min(1, maxProbe / Math.max(width, height));
  const w = Math.max(1, Math.round(width * scale));
  const h = Math.max(1, Math.round(height * scale));
  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) return false;
  ctx.drawImage(source, 0, 0, w, h);
  const data = ctx.getImageData(0, 0, w, h).data;
  for (let i = 3; i < data.length; i += 4) {
    if (data[i] < 255) return true;
  }
  return false;
}

/* ---------- R2 Status & Bucket Inventory ---------- */

function renderBucketList(container, title, items) {
  const col = document.createElement("div");
  col.className = "bucket-col";

  const heading = document.createElement("h3");
  heading.textContent = `${title} (${items.length})`;
  col.append(heading);

  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No objects found.";
    col.append(empty);
    container.append(col);
    return;
  }

  const ul = document.createElement("ul");
  for (const item of items.slice(0, 20)) {
    const li = document.createElement("li");
    const code = document.createElement("code");
    code.textContent = item.key;
    li.append(code, document.createTextNode(` · ${formatBytes(item.size)}`));
    ul.append(li);
  }
  if (items.length > 20) {
    const more = document.createElement("li");
    more.className = "muted";
    more.textContent = `+ ${items.length - 20} more`;
    ul.append(more);
  }
  col.append(ul);
  container.append(col);
}

async function refreshR2Status() {
  els.r2StatusPill.className = "status-pill";
  els.r2StatusPill.textContent = "Checking R2 connection…";

  try {
    const res = await fetch("/api/status", { cache: "no-store" });
    const data = await res.json();

    state.cdnBaseUrl = data.cdn_base_url || "https://cdn.foodazy.com";
    state.r2Connected = Boolean(data.connected);
    state.existingPreviews = new Set((data.previews || []).map((o) => o.key));
    state.existingAssets = new Set(
      (data.assets || []).map((o) => {
        const key = String(o.key || "");
        const stripped = key.startsWith("assets/") ? key.slice("assets/".length) : key;
        const dot = stripped.lastIndexOf(".");
        return dot > 0 ? stripped.slice(0, dot) : stripped;
      })
    );

    if (data.connected) {
      els.r2StatusPill.className = "status-pill status-pill--ok";
      els.r2StatusPill.textContent = `R2 Connected: ${data.bucket}`;
      els.r2ConfigBanner.hidden = true;
    } else if (!data.configured) {
      els.r2StatusPill.className = "status-pill status-pill--warn";
      els.r2StatusPill.textContent = "R2 .env not configured";
      els.r2ConfigBanner.hidden = false;
      els.r2ConfigBanner.textContent =
        `Local R2 credentials are missing (${data.error}). Copy .env.example to .env and fill R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, and R2_BUCKET_NAME before uploading.`;
    } else {
      els.r2StatusPill.className = "status-pill status-pill--err";
      els.r2StatusPill.textContent = "R2 connection error";
      els.r2ConfigBanner.hidden = false;
      els.r2ConfigBanner.textContent = data.error || "Unable to reach Cloudflare R2 bucket.";
    }

    els.bucketLists.replaceChildren();
    if (data.connected) {
      renderBucketList(els.bucketLists, "Pending in previews/", data.previews || []);
      renderBucketList(els.bucketLists, "Published in assets/", data.assets || []);
    } else {
      const msg = document.createElement("p");
      msg.className = "muted";
      msg.textContent = "Configure .env with R2 credentials to inspect live bucket contents.";
      els.bucketLists.append(msg);
    }

    updateDerivedViews();
  } catch (err) {
    els.r2StatusPill.className = "status-pill status-pill--err";
    els.r2StatusPill.textContent = "Server offline";
    els.r2ConfigBanner.hidden = false;
    els.r2ConfigBanner.textContent = `Could not reach local upload server: ${err.message}`;
  }
}

/* ---------- UI Sync & Validation Feedback ---------- */

function setFormError(message) {
  if (!message) {
    els.formErrorSummary.hidden = true;
    els.formErrorSummary.textContent = "";
    return;
  }
  els.formErrorSummary.hidden = false;
  els.formErrorSummary.textContent = message;
}

function updateDerivedViews() {
  const assetName = els.assetNameInput.value.trim() || "<name>";
  const ext = state.activeExt || state.originalExt || "png";
  const formats = getSelectedFormats();

  els.r2KeyPreview.textContent = `previews/${assetName}.${ext}`;
  els.d1KeyPreview.textContent = `assets.${assetName}`;

  els.cdnPreview.replaceChildren();
  if (!formats.length) {
    els.cdnPreview.textContent = "Select at least one output format";
  } else {
    formats.forEach((fmt, idx) => {
      if (idx > 0) els.cdnPreview.append(document.createTextNode(", "));
      const code = document.createElement("code");
      code.textContent = `${state.cdnBaseUrl}/assets/${assetName}.${fmt}`;
      els.cdnPreview.append(code);
    });
  }

  // Duplicate warning
  if (ASSET_NAME_RE.test(assetName) && state.existingAssets.has(assetName)) {
    els.duplicateNotice.hidden = false;
    els.duplicateNotice.textContent = `Existing asset detected for "${assetName}" in assets/ — uploading will replace it (on-duplicate=replace).`;
  } else {
    els.duplicateNotice.hidden = true;
    els.duplicateNotice.textContent = "";
  }

  // Active preset highlight
  const { width: targetW, height: targetH } = getTargetDimensions();
  els.presetButtons.forEach((btn) => {
    const bw = Number(btn.dataset.w);
    const bh = Number(btn.dataset.h);
    btn.classList.toggle("is-active", targetW === bw && targetH === bh);
  });
  els.matchSourceBtn.disabled = !state.originalBitmap;
  els.matchSourceBtn.classList.toggle(
    "is-active",
    Boolean(
      state.originalBitmap &&
        targetW === state.activeWidth &&
        targetH === state.activeHeight
    )
  );

  // JPEG + transparency warning
  const hasConflict =
    Boolean(state.activeBlob) &&
    state.activeHasAlpha &&
    els.optPreserveTransparency.checked &&
    formats.includes("jpeg");
  els.jpegAlphaWarning.hidden = !hasConflict;

  // Aspect ratio indicator
  if (state.activeBlob) {
    const srcRatio = formatRatio(state.activeWidth, state.activeHeight);
    const dstRatio = targetW && targetH ? formatRatio(targetW, targetH) : "—";
    if (targetW && targetH && isAspectRatioMatch(state.activeWidth, state.activeHeight, targetW, targetH)) {
      els.ratioStatusBox.className = "ratio-box ratio-box--ok";
      els.ratioStatusText.textContent = `Aspect ratio matches (${state.activeWidth}×${state.activeHeight} = ${srcRatio}, target ${targetW}×${targetH} = ${dstRatio}). Ready to upload.`;
    } else if (targetW && targetH) {
      els.ratioStatusBox.className = "ratio-box ratio-box--mismatch";
      els.ratioStatusText.textContent = `Aspect ratio mismatch: image is ${state.activeWidth}×${state.activeHeight} (${srcRatio}), target is ${targetW}×${targetH} (${dstRatio}). Crop required before upload.`;
    } else {
      els.ratioStatusBox.className = "ratio-box ratio-box--mismatch";
      els.ratioStatusText.textContent = "Enter valid target Width and Height to check aspect ratio.";
    }
  }
}

function updatePreviewPanel() {
  if (!state.activeBlob) {
    els.dropzone.hidden = false;
    els.previewPanel.hidden = true;
    return;
  }

  els.dropzone.hidden = true;
  els.previewPanel.hidden = false;

  if (state.previewUrl) {
    URL.revokeObjectURL(state.previewUrl);
  }
  state.previewUrl = URL.createObjectURL(state.activeBlob);
  els.previewImage.src = state.previewUrl;

  const labelTag = state.isCropped ? "Cropped" : "Original";
  els.previewFileInfo.textContent = `${state.originalFile.name} (${labelTag} · .${state.activeExt} · ${formatBytes(state.activeBlob.size)})`;
  els.previewDimInfo.textContent = `${state.activeWidth} × ${state.activeHeight} px (${formatRatio(state.activeWidth, state.activeHeight)})`;
  els.previewAlphaInfo.textContent = state.activeHasAlpha
    ? "Transparent pixels detected"
    : "Opaque (no transparent pixels)";
  els.revertCropBtn.hidden = !state.isCropped;

  updateDerivedViews();
}

/* ---------- File Selection & Dropzone ---------- */

async function handleSelectedFile(file) {
  setFormError("");
  els.uploadResult.hidden = true;

  if (!file) return;
  const ext = extractExtension(file.name);
  if (!SUPPORTED_INPUT_EXTS.has(ext)) {
    setFormError(
      `Unsupported file format ".${ext || "unknown"}". Please select PNG, JPEG, WebP, or AVIF.`
    );
    return;
  }
  if (file.size <= 0) {
    setFormError("The selected image file is empty (0 bytes).");
    return;
  }
  if (file.size > MAX_SOURCE_BYTES) {
    setFormError(
      `Image size (${formatBytes(file.size)}) exceeds the 25 MB maximum.`
    );
    return;
  }

  let bitmap;
  try {
    bitmap = await decodeImageFile(file);
  } catch {
    setFormError("Could not decode the selected image. Please choose a valid, non-corrupted image.");
    return;
  }

  if (state.originalBitmap && typeof state.originalBitmap.close === "function") {
    state.originalBitmap.close();
  }

  state.originalFile = file;
  state.originalBitmap = bitmap;
  state.originalWidth = bitmap.width;
  state.originalHeight = bitmap.height;
  state.originalExt = ext === "jpeg" ? "jpg" : ext;
  state.originalMime = file.type || (state.originalExt === "jpg" ? "image/jpeg" : `image/${state.originalExt}`);
  state.originalHasAlpha = detectTransparency(bitmap, bitmap.width, bitmap.height);

  state.activeBlob = file;
  state.activeExt = state.originalExt;
  state.activeWidth = state.originalWidth;
  state.activeHeight = state.originalHeight;
  state.activeHasAlpha = state.originalHasAlpha;
  state.isCropped = false;

  if (!state.assetNameEdited || !els.assetNameInput.value.trim()) {
    els.assetNameInput.value = sanitizeAssetName(file.name);
    syncCustomValidity(els.assetNameInput);
    syncAria(els.assetNameInput);
  }

  // Smart default for preserve-transparency on opaque JPEGs vs transparent PNGs
  if (state.originalHasAlpha) {
    els.optPreserveTransparency.checked = true;
  }

  updatePreviewPanel();

  const { width: targetW, height: targetH } = getTargetDimensions();
  if (targetW && targetH && !isAspectRatioMatch(state.activeWidth, state.activeHeight, targetW, targetH)) {
    openCropDialog();
  }
}

/* ---------- Interactive Crop Dialog ---------- */

function computeMaxCenteredCrop(srcW, srcH, ratioW, ratioH) {
  const targetRatio = ratioW / ratioH;
  const srcRatio = srcW / srcH;
  let w;
  let h;
  if (srcRatio > targetRatio) {
    h = srcH;
    w = h * targetRatio;
  } else {
    w = srcW;
    h = w / targetRatio;
  }
  return {
    x: (srcW - w) / 2,
    y: (srcH - h) / 2,
    w,
    h,
  };
}

function getRatioFromMode(mode) {
  if (mode === "target") {
    const { width, height } = getTargetDimensions();
    if (width && height) return { w: width, h: height };
  }
  if (mode === "source") {
    return { w: state.originalWidth, h: state.originalHeight };
  }
  const parts = String(mode).split(":");
  if (parts.length === 2) {
    const rw = Number(parts[0]);
    const rh = Number(parts[1]);
    if (rw > 0 && rh > 0) return { w: rw, h: rh };
  }
  return { w: 1, h: 1 };
}

function syncCropTargetDimsForMode(mode) {
  if (mode === "target") return;
  const ratio = getRatioFromMode(mode);
  if (mode === "source") {
    els.targetWidthInput.value = String(state.originalWidth);
    els.targetHeightInput.value = String(state.originalHeight);
  } else if (mode === "1:1") {
    const curW = parsePositiveDim(els.targetWidthInput.value) || 512;
    els.targetWidthInput.value = String(curW);
    els.targetHeightInput.value = String(curW);
  } else {
    const presets = {
      "16:9": [1280, 720],
      "4:3": [800, 600],
      "3:2": [900, 600],
    };
    const preset = presets[mode];
    if (preset) {
      els.targetWidthInput.value = String(preset[0]);
      els.targetHeightInput.value = String(preset[1]);
    } else {
      const curW = parsePositiveDim(els.targetWidthInput.value) || 800;
      const computedH = Math.max(1, Math.min(MAX_DIMENSION, Math.round((curW * ratio.h) / ratio.w)));
      els.targetWidthInput.value = String(curW);
      els.targetHeightInput.value = String(computedH);
    }
  }
  syncCustomValidity(els.targetWidthInput);
  syncCustomValidity(els.targetHeightInput);
  syncAria(els.targetWidthInput);
  syncAria(els.targetHeightInput);
  updateDerivedViews();
}

function computeExportDimensions(rectW, targetW, targetH) {
  const g = gcd(targetW, targetH);
  const ratioW = targetW / g;
  const ratioH = targetH / g;

  if (ratioW <= 128 && ratioH <= 128) {
    const maxK = Math.floor(Math.min(MAX_DIMENSION / ratioW, MAX_DIMENSION / ratioH));
    const k = Math.max(1, Math.min(maxK, Math.round(rectW / ratioW)));
    return { outW: k * ratioW, outH: k * ratioH };
  }
  return { outW: targetW, outH: targetH };
}

function renderCropCanvas() {
  if (!state.originalBitmap) return;
  const canvas = els.cropCanvas;
  const wrap = canvas.parentElement;
  const availW = Math.max(280, Math.min(820, (wrap?.clientWidth || 720) - 16));
  const availH = Math.max(240, Math.min(440, window.innerHeight * 0.48));

  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const srcW = state.originalWidth;
  const srcH = state.originalHeight;
  const fitScale = Math.min(availW / srcW, availH / srcH);
  const displayW = Math.max(160, Math.round(srcW * fitScale));
  const displayH = Math.max(140, Math.round(srcH * fitScale));

  canvas.style.width = `${displayW}px`;
  canvas.style.height = `${displayH}px`;
  canvas.width = Math.round(displayW * dpr);
  canvas.height = Math.round(displayH * dpr);

  state.crop.drawBox = { x: 0, y: 0, w: displayW, h: displayH, scale: fitScale };

  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, displayW, displayH);

  // Full image
  ctx.drawImage(state.originalBitmap, 0, 0, displayW, displayH);

  const r = state.crop.rect;
  const cx = r.x * fitScale;
  const cy = r.y * fitScale;
  const cw = r.w * fitScale;
  const ch = r.h * fitScale;

  // Darken outside crop region
  ctx.save();
  ctx.fillStyle = "rgba(10, 15, 28, 0.6)";
  ctx.beginPath();
  ctx.rect(0, 0, displayW, displayH);
  ctx.rect(cx, cy, cw, ch);
  ctx.fill("evenodd");
  ctx.restore();

  // Crop border
  ctx.save();
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2;
  ctx.strokeRect(cx + 0.5, cy + 0.5, cw - 1, ch - 1);

  // Rule of thirds grid
  ctx.strokeStyle = "rgba(255, 255, 255, 0.45)";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(cx + cw / 3, cy);
  ctx.lineTo(cx + cw / 3, cy + ch);
  ctx.moveTo(cx + (2 * cw) / 3, cy);
  ctx.lineTo(cx + (2 * cw) / 3, cy + ch);
  ctx.moveTo(cx, cy + ch / 3);
  ctx.lineTo(cx + cw, cy + ch / 3);
  ctx.moveTo(cx, cy + (2 * ch) / 3);
  ctx.lineTo(cx + cw, cy + (2 * ch) / 3);
  ctx.stroke();

  // Corner handles
  const handleSize = 10;
  const corners = [
    [cx, cy],
    [cx + cw, cy],
    [cx, cy + ch],
    [cx + cw, cy + ch],
  ];
  ctx.fillStyle = "#ffffff";
  ctx.strokeStyle = "#0b57d0";
  ctx.lineWidth = 2;
  for (const [hx, hy] of corners) {
    ctx.beginPath();
    ctx.rect(hx - handleSize / 2, hy - handleSize / 2, handleSize, handleSize);
    ctx.fill();
    ctx.stroke();
  }
  ctx.restore();

  const { width: targetW, height: targetH } = getTargetDimensions();
  const tW = targetW || state.crop.targetW;
  const tH = targetH || state.crop.targetH;
  const { outW, outH } = computeExportDimensions(r.w, tW, tH);
  const roundedW = Math.round(r.w);
  const roundedH = Math.round(r.h);

  els.cropSelectionReadout.textContent = `Selection: ${roundedW} × ${roundedH} px`;
  els.cropOutputReadout.textContent = `Export size: ${outW} × ${outH} px (Ratio ${formatRatio(outW, outH)} · Target ${tW}×${tH})`;
  els.cropUpscaleWarning.hidden = !(roundedW < tW || roundedH < tH);
}

function updateCropRatioToolbar() {
  const { width: targetW, height: targetH } = getTargetDimensions();
  const tW = targetW || 512;
  const tH = targetH || 512;
  els.cropRatioTargetBtn.textContent = `Target (${tW}×${tH})`;

  els.cropRatioButtons.forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.ratio === state.crop.activeRatioMode);
  });
}

function setCropAspectRatio(mode) {
  state.crop.activeRatioMode = mode;
  syncCropTargetDimsForMode(mode);
  const { width: targetW, height: targetH } = getTargetDimensions();
  state.crop.targetW = targetW || state.originalWidth;
  state.crop.targetH = targetH || state.originalHeight;
  state.crop.rect = computeMaxCenteredCrop(
    state.originalWidth,
    state.originalHeight,
    state.crop.targetW,
    state.crop.targetH
  );
  updateCropRatioToolbar();
  renderCropCanvas();
}

function openCropDialog() {
  if (!state.originalBitmap) return;
  const { width: targetW, height: targetH } = getTargetDimensions();
  if (!targetW || !targetH) {
    setFormError("Please enter valid Width and Height (1–10000) before cropping.");
    return;
  }

  state.crop.savedTargetW = els.targetWidthInput.value;
  state.crop.savedTargetH = els.targetHeightInput.value;
  state.crop.targetW = targetW;
  state.crop.targetH = targetH;
  state.crop.activeRatioMode = "target";
  state.crop.rect = computeMaxCenteredCrop(
    state.originalWidth,
    state.originalHeight,
    targetW,
    targetH
  );

  els.cropDialogSubtitle.textContent =
    `Original is ${state.originalWidth}×${state.originalHeight} (${formatRatio(state.originalWidth, state.originalHeight)}). ` +
    `Target is ${targetW}×${targetH} (${formatRatio(targetW, targetH)}). Drag to reposition or use corner handles to resize.`;

  updateCropRatioToolbar();
  els.cropDialog.showModal();
  requestAnimationFrame(() => renderCropCanvas());
}

function hitTestCrop(clientX, clientY) {
  const rectBounds = els.cropCanvas.getBoundingClientRect();
  const px = clientX - rectBounds.left;
  const py = clientY - rectBounds.top;
  const { scale } = state.crop.drawBox;
  const r = state.crop.rect;
  const cx = r.x * scale;
  const cy = r.y * scale;
  const cw = r.w * scale;
  const ch = r.h * scale;

  const corners = [
    ["nw", cx, cy],
    ["ne", cx + cw, cy],
    ["sw", cx, cy + ch],
    ["se", cx + cw, cy + ch],
  ];
  for (const [name, hx, hy] of corners) {
    if (Math.hypot(px - hx, py - hy) <= HANDLE_RADIUS) {
      return { mode: name, px, py };
    }
  }
  if (px >= cx && px <= cx + cw && py >= cy && py <= cy + ch) {
    return { mode: "move", px, py };
  }
  return { mode: null, px, py };
}

function applyPointerDrag(px, py) {
  const { dragMode, startPx, startRect, drawBox, targetW, targetH } = state.crop;
  if (!dragMode || !startRect) return;

  const srcW = state.originalWidth;
  const srcH = state.originalHeight;
  const ratio = targetW / targetH;
  const minH = Math.min(24, srcH, srcW / ratio);
  const minW = minH * ratio;

  const dxSrc = (px - startPx.x) / drawBox.scale;
  const dySrc = (py - startPx.y) / drawBox.scale;

  if (dragMode === "move") {
    const nx = Math.max(0, Math.min(srcW - startRect.w, startRect.x + dxSrc));
    const ny = Math.max(0, Math.min(srcH - startRect.h, startRect.y + dySrc));
    state.crop.rect = { ...startRect, x: nx, y: ny };
    renderCropCanvas();
    return;
  }

  const curX = px / drawBox.scale;
  const curY = py / drawBox.scale;

  let anchorX;
  let anchorY;
  let maxW;
  let rawW;
  let rawH;

  if (dragMode === "se") {
    anchorX = startRect.x;
    anchorY = startRect.y;
    maxW = Math.min(srcW - anchorX, (srcH - anchorY) * ratio);
    rawW = Math.max(0, curX - anchorX);
    rawH = Math.max(0, curY - anchorY);
    const w = Math.max(minW, Math.min(maxW, Math.max(rawW, rawH * ratio)));
    const h = w / ratio;
    state.crop.rect = { x: anchorX, y: anchorY, w, h };
  } else if (dragMode === "nw") {
    anchorX = startRect.x + startRect.w;
    anchorY = startRect.y + startRect.h;
    maxW = Math.min(anchorX, anchorY * ratio);
    rawW = Math.max(0, anchorX - curX);
    rawH = Math.max(0, anchorY - curY);
    const w = Math.max(minW, Math.min(maxW, Math.max(rawW, rawH * ratio)));
    const h = w / ratio;
    state.crop.rect = { x: anchorX - w, y: anchorY - h, w, h };
  } else if (dragMode === "ne") {
    anchorX = startRect.x;
    anchorY = startRect.y + startRect.h;
    maxW = Math.min(srcW - anchorX, anchorY * ratio);
    rawW = Math.max(0, curX - anchorX);
    rawH = Math.max(0, anchorY - curY);
    const w = Math.max(minW, Math.min(maxW, Math.max(rawW, rawH * ratio)));
    const h = w / ratio;
    state.crop.rect = { x: anchorX, y: anchorY - h, w, h };
  } else if (dragMode === "sw") {
    anchorX = startRect.x + startRect.w;
    anchorY = startRect.y;
    maxW = Math.min(anchorX, (srcH - anchorY) * ratio);
    rawW = Math.max(0, anchorX - curX);
    rawH = Math.max(0, curY - anchorY);
    const w = Math.max(minW, Math.min(maxW, Math.max(rawW, rawH * ratio)));
    const h = w / ratio;
    state.crop.rect = { x: anchorX - w, y: anchorY, w, h };
  }
  renderCropCanvas();
}

function canvasToBlob(canvas, mime, quality) {
  return new Promise((resolve, reject) => {
    canvas.toBlob(
      (blob) => {
        if (blob) resolve(blob);
        else reject(new Error(`Failed to export cropped image as ${mime}`));
      },
      mime,
      quality
    );
  });
}

async function applyCrop({ triggerUpload = false } = {}) {
  if (!state.originalBitmap) return;
  const { width: targetW, height: targetH } = getTargetDimensions();
  const tW = targetW || state.crop.targetW;
  const tH = targetH || state.crop.targetH;
  const r = state.crop.rect;
  const { outW, outH } = computeExportDimensions(r.w, tW, tH);

  const sx = Math.max(0, Math.min(state.originalWidth - 1, r.x));
  const sy = Math.max(0, Math.min(state.originalHeight - 1, r.y));
  const sw = Math.max(1, Math.min(state.originalWidth - sx, r.w));
  const sh = Math.max(1, Math.min(state.originalHeight - sy, r.h));

  const outCanvas = document.createElement("canvas");
  outCanvas.width = outW;
  outCanvas.height = outH;
  const ctx = outCanvas.getContext("2d");
  if (!ctx) {
    setFormError("Unable to initialize 2D canvas for cropping.");
    return;
  }
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(state.originalBitmap, sx, sy, sw, sh, 0, 0, outW, outH);

  const croppedHasAlpha = detectTransparency(outCanvas, outW, outH);
  let mime = state.originalMime === "image/jpeg" && !croppedHasAlpha ? "image/jpeg" : "image/png";
  let ext = mime === "image/jpeg" ? "jpg" : "png";
  let blob = await canvasToBlob(outCanvas, mime, mime === "image/jpeg" ? 0.94 : undefined);

  if (blob.size > MAX_SOURCE_BYTES && mime === "image/png") {
    const webpBlob = await canvasToBlob(outCanvas, "image/webp", 0.94);
    if (webpBlob.size <= MAX_SOURCE_BYTES) {
      blob = webpBlob;
      mime = "image/webp";
      ext = "webp";
    }
  }

  state.activeBlob = blob;
  state.activeExt = ext;
  state.activeWidth = outW;
  state.activeHeight = outH;
  state.activeHasAlpha = croppedHasAlpha;
  state.isCropped = true;

  updatePreviewPanel();
  els.cropDialog.close("applied");

  if (triggerUpload) {
    await submitUpload();
  }
}

/* ---------- Upload Execution ---------- */

function buildUploadPayloadConfig() {
  const assetName = els.assetNameInput.value.trim();
  const ext = state.activeExt || "png";
  const { width, height } = getTargetDimensions();
  const formats = getSelectedFormats();

  return {
    filename: `${assetName}.${ext}`,
    metadata: {
      width: String(width),
      height: String(height),
      formats: formats.join(","),
      compress: els.optCompress.checked ? "true" : "false",
      "remove-metadata": els.optRemoveMetadata.checked ? "true" : "false",
      "preserve-transparency": els.optPreserveTransparency.checked ? "true" : "false",
      "on-duplicate": "replace",
    },
  };
}

function encodeBase64Utf8(obj) {
  const json = JSON.stringify(obj);
  const bytes = new TextEncoder().encode(json);
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary);
}

function validateBeforeUpload() {
  setFormError("");

  if (!state.activeBlob) {
    setFormError("Please select or drop an image file first.");
    els.dropzone.focus();
    return { ok: false };
  }

  // Trigger native + custom validity UI across text fields
  const textFields = [els.assetNameInput, els.targetWidthInput, els.targetHeightInput];
  let firstInvalid = null;
  for (const field of textFields) {
    const entry = dirtyControls.get(field) || { hasInteracted: false, hasBlurred: false };
    entry.hasInteracted = true;
    entry.hasBlurred = true;
    dirtyControls.set(field, entry);
    syncCustomValidity(field);
    if (!field.validity.valid && !firstInvalid) {
      firstInvalid = field;
    }
    syncAria(field, false);
  }

  if (firstInvalid) {
    firstInvalid.focus();
    setFormError("Please fix the highlighted form fields before uploading.");
    return { ok: false };
  }

  const formats = getSelectedFormats();
  if (!formats.length) {
    els.formatsError.hidden = false;
    els.formatsError.classList.add("is-visible");
    els.formatInputs[0].focus();
    setFormError("Select at least one output format.");
    return { ok: false };
  }
  els.formatsError.hidden = true;
  els.formatsError.classList.remove("is-visible");

  if (state.activeHasAlpha && els.optPreserveTransparency.checked && formats.includes("jpeg")) {
    setFormError(
      "Cannot upload with both 'JPEG' and 'Preserve transparency' enabled because the image has transparent pixels."
    );
    els.optPreserveTransparency.focus();
    return { ok: false };
  }

  const { width, height } = getTargetDimensions();
  if (!isAspectRatioMatch(state.activeWidth, state.activeHeight, width, height)) {
    openCropDialog();
    return { ok: false, openedCrop: true };
  }

  if (state.activeBlob.size > MAX_SOURCE_BYTES) {
    setFormError(`Image exceeds maximum 25 MB limit (${formatBytes(state.activeBlob.size)}).`);
    return { ok: false };
  }

  return { ok: true };
}

function renderUploadSuccess(result) {
  els.uploadResult.replaceChildren();
  els.uploadResult.hidden = false;

  const heading = document.createElement("h3");
  heading.textContent = "Uploaded to Cloudflare R2";
  els.uploadResult.append(heading);

  const summary = document.createElement("p");
  summary.append(
    document.createTextNode("Stored at "),
    (() => {
      const c = document.createElement("code");
      c.textContent = `${result.bucket}/${result.key}`;
      return c;
    })(),
    document.createTextNode(
      ` (${result.source_width}×${result.source_height} px, ${formatBytes(result.size)}, ETag ${result.etag || "—"}).`
    )
  );
  els.uploadResult.append(summary);

  const list = document.createElement("ul");
  for (const out of result.expected_outputs || []) {
    const li = document.createElement("li");
    const c = document.createElement("code");
    c.textContent = out.url || out.key;
    li.append(document.createTextNode(`${out.format.toUpperCase()}: `), c);
    list.append(li);
  }
  els.uploadResult.append(list);

  const wh = result.webhook;
  if (wh) {
    const whLine = document.createElement("p");
    if (wh.triggered) {
      const details = [];
      if (wh.event_id) details.push(`event ${wh.event_id}`);
      if (typeof wh.deliveries === "number") details.push(`deliveries: ${wh.deliveries}`);
      whLine.textContent = `Dagflows webhook triggered${details.length ? ` (${details.join(", ")})` : ""}.`;
    } else if (wh.status === "skipped") {
      whLine.textContent = "Dagflows webhook skipped (DAGFLOWS_WEBHOOK_URL is not set in .env).";
    } else {
      whLine.textContent = `Warning: R2 upload succeeded, but Dagflows webhook failed (${wh.error || "unknown error"}).`;
    }
    els.uploadResult.append(whLine);
  }

  announcer.textContent = wh?.triggered
    ? `Upload complete. Stored at ${result.key} and triggered Dagflows webhook.`
    : `Upload complete. Stored at ${result.key}.`;
}

async function submitUpload() {
  const check = validateBeforeUpload();
  if (!check.ok) return;

  const config = buildUploadPayloadConfig();
  els.uploadResult.hidden = true;
  els.submitBtn.disabled = true;
  els.submitBtn.textContent = "Uploading…";
  els.uploadProgressWrap.hidden = false;
  els.uploadProgress.value = 0;
  els.uploadProgressPct.textContent = "0%";
  els.uploadProgressLabel.textContent = `Uploading ${config.filename} to R2…`;

  try {
    const result = await new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/upload");
      xhr.setRequestHeader("Content-Type", state.activeBlob.type || "application/octet-stream");
      xhr.setRequestHeader("X-Asset-Config", encodeBase64Utf8(config));

      xhr.upload.addEventListener("progress", (e) => {
        if (e.lengthComputable) {
          const pct = Math.min(100, Math.round((e.loaded / e.total) * 100));
          els.uploadProgress.value = pct;
          els.uploadProgressPct.textContent = `${pct}%`;
          if (pct === 100) {
            els.uploadProgress.removeAttribute("value");
            els.uploadProgressLabel.textContent = "Verifying & writing object to R2…";
          }
        }
      });

      xhr.addEventListener("load", () => {
        let parsed = null;
        try {
          parsed = JSON.parse(xhr.responseText || "{}");
        } catch {
          parsed = null;
        }
        if (xhr.status >= 200 && xhr.status < 300 && parsed?.ok) {
          resolve(parsed);
        } else {
          reject(new Error(parsed?.error || `Upload failed (HTTP ${xhr.status})`));
        }
      });

      xhr.addEventListener("error", () => {
        reject(new Error("Network error communicating with local uploader server."));
      });

      xhr.send(state.activeBlob);
    });

    els.uploadProgress.value = 100;
    els.uploadProgressPct.textContent = "100%";
    renderUploadSuccess(result);
    await refreshR2Status();
  } catch (err) {
    setFormError(err.message);
  } finally {
    els.submitBtn.disabled = false;
    els.submitBtn.textContent = "Upload to R2";
    els.uploadProgressWrap.hidden = true;
  }
}

/* ---------- Event Wiring ---------- */

function bindEvents() {
  initFormValidation();

  // Dropzone click / keyboard / drag-drop / paste
  els.dropzone.addEventListener("click", () => els.fileInput.click());
  els.dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      els.fileInput.click();
    }
  });
  els.changeFileBtn.addEventListener("click", () => els.fileInput.click());

  els.fileInput.addEventListener("change", () => {
    const file = els.fileInput.files?.[0];
    if (file) handleSelectedFile(file);
    els.fileInput.value = "";
  });

  ["dragenter", "dragover"].forEach((evt) => {
    els.dropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      els.dropzone.classList.add("is-dragover");
    });
  });

  ["dragleave", "drop"].forEach((evt) => {
    els.dropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      els.dropzone.classList.remove("is-dragover");
    });
  });

  els.dropzone.addEventListener("drop", (e) => {
    const file = e.dataTransfer?.files?.[0];
    if (file) handleSelectedFile(file);
  });

  document.addEventListener("paste", (e) => {
    const items = Array.from(e.clipboardData?.items || []);
    const imgItem = items.find((item) => item.type.startsWith("image/"));
    const file = imgItem?.getAsFile();
    if (file) {
      e.preventDefault();
      handleSelectedFile(file);
    }
  });

  // Preview actions
  els.openCropBtn.addEventListener("click", () => openCropDialog());
  els.revertCropBtn.addEventListener("click", () => {
    if (!state.originalFile) return;
    state.activeBlob = state.originalFile;
    state.activeExt = state.originalExt;
    state.activeWidth = state.originalWidth;
    state.activeHeight = state.originalHeight;
    state.activeHasAlpha = state.originalHasAlpha;
    state.isCropped = false;
    updatePreviewPanel();
  });

  // Form inputs
  els.assetNameInput.addEventListener("input", () => {
    state.assetNameEdited = true;
    updateDerivedViews();
  });

  els.targetWidthInput.addEventListener("input", updateDerivedViews);
  els.targetHeightInput.addEventListener("input", updateDerivedViews);

  els.presetButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      els.targetWidthInput.value = btn.dataset.w;
      els.targetHeightInput.value = btn.dataset.h;
      syncCustomValidity(els.targetWidthInput);
      syncCustomValidity(els.targetHeightInput);
      syncAria(els.targetWidthInput);
      syncAria(els.targetHeightInput);
      updateDerivedViews();
    });
  });

  els.matchSourceBtn.addEventListener("click", () => {
    if (!state.activeWidth || !state.activeHeight) return;
    els.targetWidthInput.value = String(state.activeWidth);
    els.targetHeightInput.value = String(state.activeHeight);
    syncCustomValidity(els.targetWidthInput);
    syncCustomValidity(els.targetHeightInput);
    syncAria(els.targetWidthInput);
    syncAria(els.targetHeightInput);
    updateDerivedViews();
  });

  els.formatInputs.forEach((input) => {
    input.addEventListener("change", () => {
      if (getSelectedFormats().length > 0) {
        els.formatsError.hidden = true;
        els.formatsError.classList.remove("is-visible");
      }
      updateDerivedViews();
    });
  });

  els.optPreserveTransparency.addEventListener("change", updateDerivedViews);

  els.form.addEventListener("submit", (e) => {
    e.preventDefault();
    submitUpload();
  });

  els.refreshBucketBtn.addEventListener("click", refreshR2Status);

  // Crop dialog interactions
  els.cropCloseX.addEventListener("click", () => els.cropDialog.close("cancel"));
  els.cropCancelBtn.addEventListener("click", () => els.cropDialog.close("cancel"));
  els.cropCenterBtn.addEventListener("click", () => {
    state.crop.rect = computeMaxCenteredCrop(
      state.originalWidth,
      state.originalHeight,
      state.crop.targetW,
      state.crop.targetH
    );
    renderCropCanvas();
  });

  els.cropRatioButtons.forEach((btn) => {
    btn.addEventListener("click", () => setCropAspectRatio(btn.dataset.ratio));
  });

  els.cropApplyBtn.addEventListener("click", () => applyCrop({ triggerUpload: false }));
  els.cropApplyUploadBtn.addEventListener("click", () => applyCrop({ triggerUpload: true }));

  els.cropDialog.addEventListener("close", () => {
    state.crop.dragMode = null;
    state.crop.pointerId = null;
    if (els.cropDialog.returnValue !== "applied") {
      els.targetWidthInput.value = state.crop.savedTargetW;
      els.targetHeightInput.value = state.crop.savedTargetH;
      syncCustomValidity(els.targetWidthInput);
      syncCustomValidity(els.targetHeightInput);
      syncAria(els.targetWidthInput);
      syncAria(els.targetHeightInput);
      updateDerivedViews();
    }
    els.cropDialog.returnValue = "";
  });

  els.cropCanvas.addEventListener("pointerdown", (e) => {
    const hit = hitTestCrop(e.clientX, e.clientY);
    if (!hit.mode) return;
    state.crop.dragMode = hit.mode;
    state.crop.pointerId = e.pointerId;
    state.crop.startPx = { x: hit.px, y: hit.py };
    state.crop.startRect = { ...state.crop.rect };
    els.cropCanvas.setPointerCapture(e.pointerId);
  });

  els.cropCanvas.addEventListener("pointermove", (e) => {
    const rectBounds = els.cropCanvas.getBoundingClientRect();
    const px = e.clientX - rectBounds.left;
    const py = e.clientY - rectBounds.top;

    if (state.crop.dragMode && state.crop.pointerId === e.pointerId) {
      applyPointerDrag(px, py);
      return;
    }

    const hit = hitTestCrop(e.clientX, e.clientY);
    const cursorMap = {
      nw: "nwse-resize",
      se: "nwse-resize",
      ne: "nesw-resize",
      sw: "nesw-resize",
      move: "move",
    };
    els.cropCanvas.style.cursor = cursorMap[hit.mode] || "default";
  });

  const stopDrag = (e) => {
    if (state.crop.pointerId === e.pointerId) {
      state.crop.dragMode = null;
      state.crop.pointerId = null;
      if (els.cropCanvas.hasPointerCapture(e.pointerId)) {
        els.cropCanvas.releasePointerCapture(e.pointerId);
      }
    }
  };
  els.cropCanvas.addEventListener("pointerup", stopDrag);
  els.cropCanvas.addEventListener("pointercancel", stopDrag);

  els.cropCanvas.addEventListener("keydown", (e) => {
    const r = state.crop.rect;
    const step = e.shiftKey ? 20 : 2;
    const srcW = state.originalWidth;
    const srcH = state.originalHeight;
    const ratio = state.crop.targetW / state.crop.targetH;

    if (e.key === "ArrowLeft") {
      e.preventDefault();
      state.crop.rect = { ...r, x: Math.max(0, r.x - step) };
      renderCropCanvas();
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      state.crop.rect = { ...r, x: Math.min(srcW - r.w, r.x + step) };
      renderCropCanvas();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      state.crop.rect = { ...r, y: Math.max(0, r.y - step) };
      renderCropCanvas();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      state.crop.rect = { ...r, y: Math.min(srcH - r.h, r.y + step) };
      renderCropCanvas();
    } else if (e.key === "+" || e.key === "=") {
      e.preventDefault();
      const nw = Math.min(r.w + step * 4, srcW - r.x, (srcH - r.y) * ratio);
      state.crop.rect = { ...r, w: nw, h: nw / ratio };
      renderCropCanvas();
    } else if (e.key === "-" || e.key === "_") {
      e.preventDefault();
      const minW = Math.min(24 * ratio, srcW);
      const nw = Math.max(minW, r.w - step * 4);
      state.crop.rect = { ...r, w: nw, h: nw / ratio };
      renderCropCanvas();
    }
  });

  window.addEventListener("resize", () => {
    if (els.cropDialog.open) {
      renderCropCanvas();
    }
  });
}

bindEvents();
updateDerivedViews();
refreshR2Status();
