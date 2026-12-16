"use strict";

const $ = (id) => document.getElementById(id);

const fileInput = $("file-input");
const dropzone = $("dropzone");
const dropzoneText = $("dropzone-text");
const form = $("upload-form");
const submitBtn = $("submit-btn");
const progress = $("progress");
const progressText = $("progress-text");
const errorEl = $("error");
const listEl = $("transcript-list");
const emptyEl = $("empty");

let selectedFile = null;
let currentViewerId = null;
let currentRecord = null; // transcript shown in the viewer

// ---- Auth / view switching --------------------------------------------
function showLogin() {
  $("login").hidden = false;
  $("app").hidden = true;
  $("user-box").hidden = true;
  $("model-info").textContent = "";
}

let me = null; // signed-in user: {username, is_admin}

function showApp(user) {
  me = user;
  $("login").hidden = true;
  $("app").hidden = false;
  $("user-box").hidden = false;
  $("username").textContent = user.username;
  $("admin-menu").hidden = !user.is_admin;
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("login-error").hidden = true;
  try {
    const res = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: $("login-username").value,
        password: $("login-password").value,
      }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || "Login failed");
    }
    $("login-password").value = "";
    await init();
  } catch (err) {
    $("login-error").textContent = err.message;
    $("login-error").hidden = false;
  }
});

$("logout-btn").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST" });
  closeMenus();
  closeSettings();
  closeUsers();
  closeViewer();
  showLogin();
});

// Wrapper that bounces to the login screen on 401.
async function api(url, opts) {
  const res = await fetch(url, opts);
  if (res.status === 401) {
    showLogin();
    throw new Error("Session expired — please sign in again.");
  }
  return res;
}

// The error message from a failed API call, for showing to the user.
async function errorText(res, fallback) {
  const data = await res.json().catch(() => ({}));
  if (typeof data.detail === "string") return data.detail;
  if (res.status === 422) return "Please check the form.";
  return fallback || "Something went wrong.";
}

// A button that needs two clicks: the first arms it for a few seconds and
// changes its label; only a second click within that time runs `action`.
// Returns a function that disarms the button.
const CONFIRM_MS = 4000;
function twoClick(btn, confirmLabel, action) {
  const label = btn.textContent;
  let timer = null;
  const disarm = () => {
    clearTimeout(timer);
    timer = null;
    btn.classList.remove("armed");
    btn.textContent = label;
  };
  btn.addEventListener("click", async () => {
    if (!btn.classList.contains("armed")) {
      btn.classList.add("armed");
      btn.textContent = confirmLabel;
      timer = setTimeout(disarm, CONFIRM_MS);
      return;
    }
    disarm();
    await action();
  });
  return disarm;
}

// ---- Top bar menus (Admin, Account) ----------------------------------
const MENUS = [
  [$("admin-btn"), $("admin-list")],
  [$("account-btn"), $("account-list")],
];

function closeMenus() {
  for (const [btn, list] of MENUS) {
    list.hidden = true;
    btn.setAttribute("aria-expanded", "false");
  }
}

for (const [btn, list] of MENUS) {
  btn.addEventListener("click", (e) => {
    e.stopPropagation(); // the document click below would close it again
    const open = list.hidden;
    closeMenus();
    if (open) {
      list.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      list.querySelector(".menu-item")?.focus();
    }
  });
}

// A click anywhere else, or choosing an item, closes the menu.
document.addEventListener("click", closeMenus);

// Escape closes an open menu, or else the dialog on top.
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  const openMenu = MENUS.find(([, list]) => !list.hidden);
  if (openMenu) {
    closeMenus();
    openMenu[0].focus();
  } else if (!$("users").hidden) closeUsers();
  else if (!$("settings").hidden) closeSettings();
  else if (!$("viewer").hidden) closeViewer();
});

// ---- File selection ----------------------------------------------------
function setFile(file) {
  selectedFile = file || null;
  if (selectedFile) {
    dropzoneText.textContent = selectedFile.name;
    dropzone.classList.add("has-file");
    submitBtn.disabled = false;
  } else {
    dropzoneText.textContent = "Click to choose an audio, video or image file, or drop it here";
    dropzone.classList.remove("has-file");
    submitBtn.disabled = true;
  }
}

fileInput.addEventListener("change", () => setFile(fileInput.files[0]));

["dragover", "dragenter"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => {
    e.preventDefault();
    dropzone.classList.add("dragover");
  })
);
["dragleave", "drop"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
  })
);
dropzone.addEventListener("drop", (e) => {
  const file = e.dataTransfer.files[0];
  if (file) {
    fileInput.files = e.dataTransfer.files;
    setFile(file);
  }
});

// "audio", "video" or "image": picks the busy icon. Uses the MIME type, else
// the file extension; anything unknown counts as audio. (The server decides
// by the file's content; showJob then corrects the icon if needed.)
const VIDEO_EXT = /\.(mp4|m4v|mov|mkv|webm|avi|wmv|mpe?g|3gp)$/i;
const IMAGE_EXT = /\.(png|jpe?g|gif|webp|bmp|tiff?|heic|heif|avif)$/i;
function mediaKind(file) {
  const type = (file?.type || "").split("/")[0];
  if (type === "audio" || type === "video" || type === "image") return type;
  const name = file?.name || "";
  if (VIDEO_EXT.test(name)) return "video";
  if (IMAGE_EXT.test(name)) return "image";
  return "audio";
}

// ---- Upload + poll -----------------------------------------------------
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!selectedFile) return;

  errorEl.hidden = true;
  submitBtn.disabled = true;
  showProgress("Uploading…", null, mediaKind(selectedFile));
  progress.hidden = false;

  try {
    const body = new FormData();
    body.append("file", selectedFile);
    const res = await api("/api/transcribe", { method: "POST", body });
    if (!res.ok) throw new Error((await res.json()).detail || "Upload failed");
    const { job_id } = await res.json();
    await pollJob(job_id);
  } catch (err) {
    showError(err.message);
  } finally {
    progress.hidden = true;
    // After success the file is cleared (button off). After an error the
    // file stays selected, so the button stays on for a retry.
    submitBtn.disabled = !selectedFile;
  }
});

// The busy line: text, percentage (null = none yet) and bar. `kind` picks the
// icon; leave it out to keep the current one. Images have no bar.
function showProgress(text, percent = null, kind = null) {
  const icon = $("progress-icon");
  if (kind) icon.dataset.kind = kind;
  progressText.textContent = text;
  // At 100% only the full bar: "100%" would look finished, but it isn't yet.
  $("progress-percent").textContent = percent === null || percent >= 100 ? "" : `${percent}%`;
  const bar = $("progress-bar");
  bar.hidden = icon.dataset.kind === "image";
  if (percent === null) bar.removeAttribute("aria-valuenow");
  else bar.setAttribute("aria-valuenow", percent);
  $("progress-fill").style.width = `${percent ?? 0}%`;
}

// Show where a waiting or running job is (see app/jobs.py for the phases).
function showJob(job) {
  if (job.status === "queued") {
    const n = job.ahead;
    showProgress(n ? `Waiting: ${n} file${n === 1 ? "" : "s"} before yours` : "Starting…");
    return;
  }
  // The server says "audio" for video too at this point, so only correct the
  // icon when one side says image and the other does not.
  const shown = $("progress-icon").dataset.kind;
  const kind = (job.kind === "image") !== (shown === "image") ? job.kind : null;
  if (job.phase === "reading") showProgress("Reading the text in the image…", null, kind);
  else if (job.phase === "paragraphs") showProgress("Splitting into paragraphs…", 100, kind);
  else if (job.phase === "preparing") showProgress("Preparing…", null, kind);
  // No "0%": the first step can take a while, and a short file has only one.
  else if (!job.progress) showProgress("Transcribing… (this can take a while on CPU)", null, kind);
  else showProgress("Transcribing…", job.progress, kind);
}

// Ask for the job's state until it is done; throws if it fails or is lost.
async function pollJob(jobId) {
  while (true) {
    await new Promise((resolve) => setTimeout(resolve, 1500));
    let res = null;
    try {
      res = await api(`/api/jobs/${jobId}`);
    } catch (err) {
      if (!(err instanceof TypeError)) throw err; // TypeError = no connection
    }
    if (!res || res.status >= 500) {
      // A short network problem, or the server is restarting: keep trying.
      showProgress("No connection to the server, trying again…");
      continue;
    }
    // Jobs are kept in memory, so a restarted server doesn't know them.
    if (res.status === 404) throw new Error("This job was lost, please upload the file again.");
    if (!res.ok) throw new Error(await errorText(res));
    const job = await res.json();
    if (job.status === "error") throw new Error(job.error || "Transcription failed");
    if (job.status === "done") {
      setFile(null);
      fileInput.value = "";
      await loadTranscripts();
      return;
    }
    showJob(job);
  }
}

function showError(msg) {
  errorEl.textContent = msg;
  errorEl.hidden = false;
}

// ---- Transcript list ---------------------------------------------------
// Seconds -> "m:ss", or "h:mm:ss" from one hour up.
function fmtDuration(seconds) {
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

// Whisper language code ("en", "yue", …) -> name ("English", "Cantonese").
// Names are in English to match the rest of the UI. Falls back to the code if
// the browser can't resolve it.
const languageNames = (() => {
  try {
    return new Intl.DisplayNames(["en"], { type: "language" });
  } catch {
    return null;
  }
})();

function fmtLanguage(code) {
  try {
    return languageNames?.of(code) || code;
  } catch {
    return code;
  }
}

function fmtMeta(t) {
  const bits = [];
  const image = t.kind === "image";
  if (t.created_at) bits.push(new Date(t.created_at).toLocaleString());
  if (image) bits.push("Text from image");
  if (t.language) bits.push(fmtLanguage(t.language));
  if (t.duration) bits.push(`Length ${fmtDuration(t.duration)}`);
  // Missing on transcripts made before processing time was recorded.
  if (t.processing_seconds) {
    bits.push(`${image ? "Read" : "Transcribed"} in ${fmtDuration(t.processing_seconds)}`);
  }
  return bits.join(" · ");
}

// Small icon in front of each name: waveform (audio), screen with a play
// button (video) or picture (image). Same 24px grid and stroke as the others.
const KIND_ICONS = {
  audio:
    '<path d="M3 10.5v3M7 7v10M11 4v16M15 8v8M19 10v4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
  video:
    '<rect x="3" y="4.5" width="18" height="15" rx="2" fill="none" stroke="currentColor" stroke-width="1.8"/>' +
    '<path d="M10 8.8v6.4l5.2-3.2z" fill="currentColor" stroke="currentColor" stroke-width="1" stroke-linejoin="round"/>',
  image:
    '<rect x="3" y="4.5" width="18" height="15" rx="2" fill="none" stroke="currentColor" stroke-width="1.8"/>' +
    '<circle cx="8.5" cy="9.5" r="1.6" fill="currentColor"/>' +
    '<path d="M4 18l5-5 3.5 3.2L16 12l4.5 5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>',
};
const KIND_LABELS = { audio: "Audio", video: "Video", image: "Image" };

function kindIcon(kind) {
  const k = KIND_ICONS[kind] ? kind : "audio";
  return (
    `<svg class="t-kind" viewBox="0 0 24 24" width="16" height="16" role="img" aria-label="${KIND_LABELS[k]}">` +
    `<title>${KIND_LABELS[k]}</title>${KIND_ICONS[k]}</svg>`
  );
}

async function loadTranscripts() {
  const res = await api("/api/transcripts");
  const items = await res.json();
  listEl.innerHTML = "";
  emptyEl.hidden = items.length > 0;

  for (const t of items) {
    const li = document.createElement("li");
    li.innerHTML = `
      <div class="t-name"></div>
      <div class="t-meta"></div>
      <div class="t-preview"></div>`;
    li.querySelector(".t-name").textContent = t.original_name || "(untitled)";
    li.querySelector(".t-name").insertAdjacentHTML("afterbegin", kindIcon(t.kind));
    li.querySelector(".t-meta").textContent = fmtMeta(t);
    li.querySelector(".t-preview").textContent = t.preview || "";
    li.addEventListener("click", () => openViewer(t.id));
    listEl.appendChild(li);
  }
}

// Refresh: for transcripts made elsewhere (Telegram bot, another tab). The
// icon turns once to show it did something, even if nothing is new.
async function refreshList() {
  const btn = $("refresh-btn");
  btn.classList.remove("loading");
  void btn.offsetWidth; // restart the animation on a quick second refresh
  btn.classList.add("loading");
  try {
    await loadTranscripts();
  } finally {
    setTimeout(() => btn.classList.remove("loading"), 600);
  }
}

$("refresh-btn").addEventListener("click", refreshList);

// Also refresh when the user comes back to this browser tab. Not on the login
// screen. An open transcript stays as it is; only the list behind it changes.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" || $("app").hidden) return;
  refreshList().catch(() => {}); // e.g. no connection: keep the list we have
});

// ---- Viewer ------------------------------------------------------------
async function openViewer(id) {
  const res = await api(`/api/transcripts/${id}`);
  if (!res.ok) return;
  const rec = await res.json();
  currentViewerId = id;
  $("viewer-title").textContent = rec.original_name || "Transcript";
  $("viewer-meta").textContent = fmtMeta(rec);
  // Text from an image has no subtitles, and "block" keeps its lines.
  const image = rec.kind === "image";
  $("viewer-subtitles").hidden = image;
  $("viewer-subtitles").disabled = image;
  $("viewer-format").querySelector('option[value="block"]').textContent = image
    ? "Lines as in image"
    : "Single block";
  if (image && SUBTITLE_FORMATS.has($("viewer-format").value)) {
    $("viewer-format").value = "paragraphs";
  }
  currentRecord = rec;
  renderViewerText();
  $("viewer").hidden = false;
}

const SUBTITLE_FORMATS = new Set(["srt", "vtt"]);

// Show the text in the chosen format; Copy and Download follow the same choice.
// Subtitles are built by the server, fetched once per format and kept.
async function renderViewerText() {
  const rec = currentRecord;
  if (!rec) return;
  const format = $("viewer-format").value;
  $("viewer-download").href = `/api/transcripts/${rec.id}/download?format=${format}`;
  let text;
  if (SUBTITLE_FORMATS.has(format)) {
    rec.subtitles ??= {};
    if (rec.subtitles[format] === undefined) {
      $("viewer-text").textContent = "Loading…";
      try {
        const res = await api(`/api/transcripts/${rec.id}/download?format=${format}`);
        if (!res.ok) throw new Error();
        rec.subtitles[format] = await res.text();
      } catch {
        if (currentRecord === rec) $("viewer-text").textContent = "(could not load subtitles)";
        return;
      }
    }
    // The viewer may have been closed or switched while loading.
    if (currentRecord !== rec || $("viewer-format").value !== format) return;
    text = rec.subtitles[format];
  } else if (format === "paragraphs" && rec.paragraphs?.length) {
    text = rec.paragraphs.join("\n\n");
  } else {
    text = rec.text;
  }
  $("viewer-text").textContent = text || "(empty)";
}

$("viewer-format").addEventListener("change", renderViewerText);

function closeViewer() {
  $("viewer").hidden = true;
  currentViewerId = null;
  currentRecord = null;
  disarmDelete();
}

$("viewer-close").addEventListener("click", closeViewer);
$("viewer").addEventListener("click", (e) => {
  if (e.target === $("viewer")) closeViewer();
});

$("viewer-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("viewer-text").textContent);
    $("viewer-copy").textContent = "Copied!";
    setTimeout(() => ($("viewer-copy").textContent = "Copy"), 1500);
  } catch {
    /* clipboard may be blocked; ignore */
  }
});

const disarmDelete = twoClick($("viewer-delete"), "Click again to delete", async () => {
  if (!currentViewerId) return;
  await api(`/api/transcripts/${currentViewerId}`, { method: "DELETE" });
  closeViewer();
  await loadTranscripts();
});

// ---- Settings: change own password -----------------------------------
function showFormMessage(el, text, ok = false) {
  el.textContent = text;
  el.classList.toggle("error", !ok);
  el.classList.toggle("muted", ok);
  el.hidden = false;
}

function openSettings() {
  $("settings-form").reset();
  $("settings-msg").hidden = true;
  $("settings").hidden = false;
  $("acc-old").focus();
}

function closeSettings() {
  $("settings").hidden = true;
  $("settings-form").reset();
}

$("settings-btn").addEventListener("click", openSettings);
$("settings-close").addEventListener("click", closeSettings);
$("settings").addEventListener("click", (e) => {
  if (e.target === $("settings")) closeSettings();
});

$("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("settings-msg");
  if ($("acc-new").value !== $("acc-new2").value) {
    showFormMessage(msg, "The new passwords are not the same.");
    return;
  }
  try {
    const res = await api("/api/me/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        old_password: $("acc-old").value,
        new_password: $("acc-new").value,
      }),
    });
    if (!res.ok) throw new Error(await errorText(res, "Could not change the password."));
    $("settings-form").reset();
    showFormMessage(msg, "Your password has been changed.", true);
  } catch (err) {
    showFormMessage(msg, err.message);
  }
});

// ---- User manager (admins only) ---------------------------------------
const PASSWORD_RULE =
  "At least 12 characters, with an uppercase letter, a lowercase letter and a digit.";
let editingUser = null; // user being edited; null when adding a new one

function openUsers() {
  showUserList();
  $("users").hidden = false;
  loadUsers();
}

function closeUsers() {
  $("users").hidden = true;
  disarmUserDelete();
  editingUser = null;
}

$("users-btn").addEventListener("click", openUsers);
$("users-close").addEventListener("click", closeUsers);
$("users").addEventListener("click", (e) => {
  if (e.target === $("users")) closeUsers();
});

function showUserList() {
  disarmUserDelete();
  editingUser = null;
  $("users-title").textContent = "Users";
  $("user-form").hidden = true;
  $("users-list-view").hidden = false;
}

async function loadUsers() {
  const listEl = $("users-list");
  try {
    const res = await api("/api/users");
    if (!res.ok) throw new Error(await errorText(res, "Could not load the users."));
    const items = await res.json();
    listEl.innerHTML = "";
    for (const u of items) {
      const li = document.createElement("li");
      li.innerHTML = `<div class="t-name"></div><div class="t-meta"></div>`;
      const name = li.querySelector(".t-name");
      name.textContent = u.username;
      for (const tag of [u.is_admin && "admin", u.username === me?.username && "you"]) {
        if (!tag) continue;
        const b = document.createElement("span");
        b.className = "badge";
        b.textContent = tag;
        name.appendChild(b);
      }
      const bits = [
        u.telegram_id ? `Telegram ${u.telegram_id}` : "No Telegram",
        `${u.transcripts} transcript${u.transcripts === 1 ? "" : "s"}`,
      ];
      if (u.created_at) bits.push(`Added ${new Date(u.created_at).toLocaleDateString()}`);
      li.querySelector(".t-meta").textContent = bits.join(" · ");
      li.addEventListener("click", () => showUserForm(u));
      listEl.appendChild(li);
    }
  } catch (err) {
    listEl.innerHTML = "";
    const li = document.createElement("li");
    li.className = "error";
    li.textContent = err.message;
    listEl.appendChild(li);
  }
}

// Show the form to add a user (no argument) or edit one.
function showUserForm(user = null) {
  disarmUserDelete();
  editingUser = user;
  const isSelf = !!user && user.username === me?.username;
  $("user-form").reset();
  $("uf-msg").hidden = true;
  $("users-title").textContent = user ? `Edit ${user.username}` : "Add user";
  $("uf-username").value = user ? user.username : "";
  $("uf-username").disabled = !!user;
  $("uf-password-label").textContent = user ? "New password" : "Password";
  $("uf-password").disabled = isSelf;
  $("uf-password2").disabled = isSelf;
  const note = $("uf-password-note");
  note.hidden = false;
  if (!user) note.textContent = PASSWORD_RULE;
  else if (isSelf) note.textContent = "Change your own password under Account → Settings.";
  else note.textContent = "Leave empty to keep the current password. " + PASSWORD_RULE;
  $("uf-telegram").value = user?.telegram_id ?? "";
  $("uf-admin").checked = !!user?.is_admin;
  $("uf-admin").disabled = isSelf;
  $("uf-delete").hidden = !user || isSelf;
  $("users-list-view").hidden = true;
  $("user-form").hidden = false;
  (user ? $("uf-telegram") : $("uf-username")).focus();
}

$("user-add").addEventListener("click", () => showUserForm());
$("uf-cancel").addEventListener("click", showUserList);

$("user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("uf-msg");
  const password = $("uf-password").value;
  if (password !== $("uf-password2").value) {
    showFormMessage(msg, "The passwords are not the same.");
    return;
  }
  const body = {
    telegram_id: $("uf-telegram").value.trim() || null,
    is_admin: $("uf-admin").checked,
  };
  let url = "/api/users";
  let method = "POST";
  if (editingUser) {
    url = `/api/users/${editingUser.id}`;
    method = "PATCH";
    if (password) body.password = password;
  } else {
    body.username = $("uf-username").value.trim();
    body.password = password;
  }
  try {
    const res = await api(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error(await errorText(res, "Could not save the user."));
    showUserList();
    await loadUsers();
  } catch (err) {
    showFormMessage(msg, err.message);
  }
});

const disarmUserDelete = twoClick(
  $("uf-delete"),
  "Click again: also deletes their transcripts",
  async () => {
    if (!editingUser) return;
    try {
      const res = await api(`/api/users/${editingUser.id}`, { method: "DELETE" });
      if (!res.ok) throw new Error(await errorText(res, "Could not delete the user."));
      showUserList();
      await loadUsers();
    } catch (err) {
      showFormMessage($("uf-msg"), err.message);
    }
  }
);

// ---- Init --------------------------------------------------------------
async function init() {
  // Are we logged in?
  const meRes = await fetch("/api/me");
  if (meRes.status === 401) {
    showLogin();
    return;
  }
  showApp(await meRes.json());

  try {
    const res = await api("/api/status");
    const s = await res.json();
    $("model-info").textContent = `model: ${s.model} · ${s.device}/${s.compute_type}`;
  } catch {
    /* non-fatal */
  }
  await loadTranscripts();
}

init();
