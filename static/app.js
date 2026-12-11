/* Cadence — front end (vanilla JS, no framework).
   Mobile-first: every workflow works by tapping buttons; drag is
   an extra for mouse users, never the only way to reorder.
   Copy-to-clipboard uses navigator.clipboard with a textarea
   fallback, because iOS Safari needs it.
   Queue: polls /api/queue every 2s while anything is queued or
   building, so every row shows a live bar + % + stage. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  let browsePath = "";
  let browseParent = "";
  let browseEntries = [];
  let currentJob = null;
  let pollTimer = null;
  let queueTimer = null;
  let logJobId = "app";
  let pickerTarget = null;
  let pickerPath = "/";
  let mountedRoot = ""; // container-side media parent (e.g. /disks) — the picker is rooted here
  let appTz = "UTC"; // configured timezone (from /api/health) — card dates render in it
  let setupDismissed = false;

  async function api(path, opts) {
    const res = await fetch(path, opts);
    const text = await res.text();
    let data = null;
    try { data = JSON.parse(text); } catch (e) { data = { ok: false, error: text }; }
    if (!res.ok && data && !data.error) data.error = "HTTP " + res.status;
    return { res, data };
  }
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

  /* --- Copy to clipboard: navigator.clipboard, textarea fallback for iOS --- */
  async function copyText(text, msgEl) {
    let ok = false;
    try {
      if (navigator.clipboard && window.isSecureContext !== false) {
        await navigator.clipboard.writeText(text);
        ok = true;
      }
    } catch (e) { ok = false; }
    if (!ok) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.cssText = "position:fixed;top:0;left:0;opacity:0;";
      document.body.appendChild(ta);
      ta.focus(); ta.select();
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      document.body.removeChild(ta);
    }
    if (msgEl) msgEl.textContent = ok ? "✓ Copied." : "Copy failed — use Plain-text view.";
    return ok;
  }
  function flashCopied(btn) {
    const old = btn.textContent;
    btn.textContent = "✓ Copied";
    btn.classList.add("copied");
    setTimeout(() => { btn.textContent = old; btn.classList.remove("copied"); }, 2000);
  }
  function progressBar(pct, stage) {
    pct = Math.max(0, Math.min(100, Math.round(pct || 0)));
    return "<div class='progress' role='progressbar' aria-valuenow='" + pct + "' aria-valuemin='0' aria-valuemax='100' aria-label='Progress: " + esc(stage || "") + "'>"
      + "<div class='fill' style='width:" + pct + "%'></div></div>"
      + "<p class='meta-line'><strong>" + pct + "%</strong> · " + esc(stage || "") + "</p>";
  }
  function stageText(job) {
    if (job.paused) return "Paused — server busy";
    const map = { queued: "Queued", scanning: "Scanning", metadata: "Metadata",
      sorting: "Sorting", converting: "Converting", health: "Health check",
      placing: "Placing in Plex",
      done: "Done", failed: "Failed", cancelled: "Cancelled", created: "Needs review",
      needs_health_review: "Needs health review", rejected: "Rejected" };
    return map[job.stage] || map[job.status] || (job.status || "");
  }

  /* --- Tabs --- */
  document.querySelectorAll("nav.tabs button").forEach((b) => {
    b.addEventListener("click", () => showTab(b.dataset.tab));
  });
  function showTab(name, focusJobId) {
    ["browse", "queue", "review", "batch", "cleanup", "job", "jobs", "logs", "settings"].forEach((t) => {
      $("tab-" + t).classList.toggle("hidden", t !== name);
    });
    if (name === "queue") loadQueue();
    if (name === "review") loadReview(focusJobId);
    if (name === "batch") loadBatchStatus();
    if (name === "cleanup") loadCleanup();
    if (name === "jobs") loadJobs();
    if (name === "logs") { loadLogList(); loadRecentErrors(); }
    if (name === "settings") loadSettings();
  }

  /* --- Health / startup errors / last error / setup wizard --- */
  async function loadHealth() {
    const { data } = await api("/api/health");
    if (!data) return;
    if (data.mounted_root) mountedRoot = data.mounted_root;
    if (data.settings && data.settings.timezone) appTz = data.settings.timezone;
    $("inbox-path").textContent = (data.settings && data.settings.inbox_dir) || "(not set yet — finish setup)";
    // Batch tab: prefill the saved categories (only when the
    // field is empty, so a typed value is never clobbered) and
    // set the Build-collections button state from the Plex
    // settings.
    if (data.settings && data.settings.categories !== undefined && !$("batch-categories").value) {
      $("batch-categories").value = data.settings.categories;
    }
    batchPlexConfigured = !!(data.settings && data.settings.plex_url && data.settings.plex_token_set);
    updateCollectionsButton();
    const errs = data.startup_errors || [];
    const setup = data.setup_required;
    if (setup && !setupDismissed) {
      showSetup(data.setup_errors || []);
    } else if (setup) {
      $("startup-banner").innerHTML = '<div class="banner warn"><strong>⚠ Audiobook paths need attention:</strong><ul>'
        + (data.setup_errors || []).map((e) => "<li>" + esc(e.message) + "</li>").join("") + "</ul>"
        + '<button class="secondary" id="banner-setup-btn" type="button">Open setup</button></div>';
      const btn = $("banner-setup-btn");
      if (btn) btn.addEventListener("click", () => { setupDismissed = false; showSetup(data.setup_errors || []); });
    } else {
      $("startup-banner").innerHTML = errs.length
        ? '<div class="banner error"><strong>⚠ Startup problem — fix before building:</strong><ul>'
          + errs.map((e) => "<li>" + esc(e.message) + "</li>").join("") + "</ul></div>"
        : "";
    }
    const badge = $("queue-count-badge");
    const q = (data.queue || {});
    const active = (q.queued || 0) + (q.building || 0);
    if (active > 0) { badge.textContent = String(active); badge.classList.remove("hidden"); }
    else badge.classList.add("hidden");
    const reviewCount = data.review_awaiting || 0;
    const rbadge = $("review-count-badge");
    if (reviewCount > 0) { rbadge.textContent = String(reviewCount); rbadge.classList.remove("hidden"); }
    else rbadge.classList.add("hidden");
    $("review-banner").innerHTML = reviewCount > 0
      ? '<div class="banner warn"><strong>🩺 ' + reviewCount + ' book(s) need a health check</strong> — held in the Review folder, not in Plex. '
        + '<button class="secondary" id="banner-review-btn" type="button">Open Health check</button></div>'
      : "";
    const rbtn = $("banner-review-btn");
    if (rbtn) rbtn.addEventListener("click", () => showTab("review"));
    // No history errors on the main pages, ever. A past error used
    // to sit here as a banner on every screen until something else
    // failed — the stale "Metadata lookup failed" on Browse was the
    // proof. Errors live only in the Logs tab (Recent errors, via
    // loadRecentErrors below); the main pages stay clean.
  }

  // Recent errors live in the Logs tab, not as a banner on the
  // main page — a stale error should not sit at the top of every
  // screen once the underlying problem is fixed.
  async function loadRecentErrors() {
    const { data } = await api("/api/logs/last-errors");
    const errors = (data && data.errors) || [];
    const box = $("recent-errors");
    if (!box) return;
    box.innerHTML = errors.length
      ? '<h3>Recent errors</h3><div class="banner error"><ul>'
        + errors.map((e) => "<li><strong>" + esc(e.short || "Something failed") + "</strong><br>"
          + esc(e.message) + " <em>(job "
          + esc(e.job_id || "?") + ", " + esc(e.ts_local || "") + ")</em></li>").join("")
        + "</ul></div>"
      : "";
  }

  /* --- First-run setup wizard --- */
  const TZ_CHIPS = ["UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles", "Europe/London", "Australia/Sydney"];
  function fillTzChips(el, inputEl) {
    el.innerHTML = "";
    TZ_CHIPS.forEach((tz) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "chip secondary"; b.textContent = tz;
      b.addEventListener("click", () => { inputEl.value = tz; });
      el.appendChild(b);
    });
  }
  async function fillSuggestions(el, inputEl) {
    const { data } = await api("/api/folders/suggestions");
    el.innerHTML = "";
    ((data && data.suggestions) || []).forEach((s) => {
      if (s.path === "/") return; // root is for browsing, not a one-tap pick
      const b = document.createElement("button");
      b.type = "button"; b.className = "chip secondary";
      b.textContent = s.path + " — " + s.label;
      b.addEventListener("click", () => { inputEl.value = s.path; });
      el.appendChild(b);
    });
  }
  function showSetup(errors) {
    $("setup-wizard").classList.remove("hidden");
    const errBox = $("setup-errors");
    if (errors && errors.length) {
      errBox.classList.remove("hidden");
      errBox.innerHTML = "<strong>These paths need fixing:</strong><ul>"
        + errors.map((e) => "<li>" + esc(e.message) + "</li>").join("") + "</ul>";
    } else errBox.classList.add("hidden");
    fillSuggestions($("suggest-w-inbox"), $("w-inbox"));
    fillSuggestions($("suggest-w-output"), $("w-output"));
    fillSuggestions($("suggest-w-processed"), $("w-processed"));
    fillSuggestions($("suggest-w-review"), $("w-review"));
    fillTzChips($("suggest-w-tz"), $("w-tz"));
  }
  function hideSetup() { $("setup-wizard").classList.add("hidden"); }
  $("setup-skip").addEventListener("click", () => { setupDismissed = true; hideSetup(); loadHealth(); });
  $("setup-save").addEventListener("click", async () => {
    const btn = $("setup-save");
    btn.disabled = true;
    const { res, data } = await api("/api/settings", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ inbox_dir: $("w-inbox").value.trim(), output_dir: $("w-output").value.trim(),
        processed_dir: $("w-processed").value.trim(),
        review_dir: $("w-review").value.trim(),
        timezone: $("w-tz").value.trim() || "UTC", create_output: $("w-create-output").checked }) });
    btn.disabled = false;
    if (data && data.ok) {
      hideSetup(); setupDismissed = false;
      await loadHealth(); loadBrowse();
      alert("✓ Setup saved.");
    } else {
      const errs = (data && data.errors) || [{ message: (data && data.error) || "Save failed." }];
      const errBox = $("setup-errors");
      errBox.classList.remove("hidden");
      errBox.innerHTML = "<strong>Could not save — fix these:</strong><ul>"
        + errs.map((e) => "<li>" + esc(e.message) + "</li>").join("") + "</ul>";
    }
  });

  /* --- Server folder picker (used by wizard + Settings) --- */
  document.querySelectorAll("[data-picker]").forEach((b) => {
    // The picker opens at the mounted media root when one is set —
    // it can only ever offer folders the container can see.
    b.addEventListener("click", () => { pickerTarget = b.dataset.picker; openPicker(mountedRoot || "/"); });
  });
  function openPicker(path) {
    pickerPath = path || "/";
    $("folder-picker").classList.remove("hidden");
    loadPicker();
  }
  function closePicker() { $("folder-picker").classList.add("hidden"); pickerTarget = null; }
  async function loadPicker() {
    const { data } = await api("/api/folders?path=" + encodeURIComponent(pickerPath));
    const list = $("picker-list");
    if (!data || !data.ok) { list.innerHTML = "<li class='entry'>Cannot list folders: " + esc((data && data.error) || "unknown") + "</li>"; return; }
    pickerPath = data.path;
    $("picker-crumb").textContent = "Server folder: " + data.path;
    list.innerHTML = "";
    if (!data.entries.length) list.innerHTML = "<li class='entry'>No subfolders here — use this folder, or go up.</li>";
    data.entries.forEach((e) => {
      const li = document.createElement("li");
      li.className = "entry";
      li.innerHTML = "<span class='filename'>📁 " + esc(e.name) + "</span>"
        + "<div class='meta-line'>" + e.audio_files + " audio file(s) directly inside</div>"
        + "<div class='row'><button class='secondary'>Open</button>"
        + "<button class='secondary' data-use='1'>Use this folder</button></div>";
      li.querySelector("button.secondary").addEventListener("click", () => { pickerPath = e.path; loadPicker(); });
      li.querySelector("[data-use]").addEventListener("click", () => { pickFolder(e.path); });
      list.appendChild(li);
    });
  }
  function pickFolder(path) {
    // "browse" is not an input field: picking a folder here moves
    // Browse itself to that folder (any folder under the media root).
    if (pickerTarget === "browse") {
      browsePath = path;
      closePicker();
      loadBrowse();
      return;
    }
    if (pickerTarget) $(pickerTarget).value = path;
    closePicker();
  }
  $("picker-up").addEventListener("click", async () => {
    const { data } = await api("/api/folders?path=" + encodeURIComponent(pickerPath));
    if (data && data.ok) { pickerPath = data.parent; loadPicker(); }
  });
  $("picker-root").addEventListener("click", () => { pickerPath = mountedRoot || "/"; loadPicker(); });
  $("picker-use").addEventListener("click", () => pickFolder(pickerPath));
  $("picker-cancel").addEventListener("click", closePicker);

  /* --- Browse + bulk queueing ---
     Browse starts in the inbox, but it is not locked to it: Up
     walks to the media root, Change folder jumps anywhere under
     it, and Process this folder turns the folder you are IN —
     loose audio files, no subfolder needed — into one book. */
  async function loadBrowse(tidy) {
    const { data } = await api("/api/browse?path=" + encodeURIComponent(browsePath) + (tidy ? "&tidy=1" : ""));
    const list = $("browse-list");
    const tidyMsg = $("browse-tidy");
    if (data && data.tidy) {
      // Quiet by design: the line only ever says something when
      // folders were actually removed. Zero removed = nothing at
      // all, just the normal refresh.
      const n = data.tidy.count || 0;
      tidyMsg.textContent = (tidy && n > 0)
        ? "Tidied up: removed " + n + " empty folder" + (n === 1 ? "" : "s")
        : "";
    } else if (tidyMsg) {
      tidyMsg.textContent = "";
    }
    $("select-all").checked = false;
    if (!data || !data.ok) {
      list.innerHTML = "<li class='entry'>Could not list folder: " + esc((data && data.error) || "unknown error")
        + ((data && data.setup_required) ? " <button class='secondary' id='browse-setup-btn' type='button'>Open setup</button>" : "") + "</li>";
      const b = $("browse-setup-btn");
      if (b) b.addEventListener("click", () => { setupDismissed = false; showSetup([]); });
      return;
    }
    browsePath = data.path || "/";
    browseParent = data.parent || browsePath;
    $("browse-crumb").textContent = browsePath;
    const procBtn = $("browse-process");
    const direct = data.audio_files || 0;
    procBtn.classList.toggle("hidden", direct === 0);
    procBtn.textContent = direct === 1 ? "▶ Process this folder (1 file)" : "▶ Process this folder (" + direct + " files)";
    browseEntries = data.entries || [];
    list.innerHTML = "";
    if (!browseEntries.length) list.innerHTML = "<li class='entry'>Empty folder — nothing here yet.</li>";
    // Loose single files come first (the backend partitions them
    // ahead of the folders) and stand out: a heading over each
    // group and an accent card + pill on every file. Headings
    // only appear when there is at least one loose file — a
    // folders-only listing looks exactly as it always has.
    const fileCount = browseEntries.filter((e) => e.type === "file").length;
    const folderCount = browseEntries.length - fileCount;
    const headingShown = {};
    const addHeading = (key, text) => {
      if (headingShown[key]) return;
      headingShown[key] = true;
      const h = document.createElement("li");
      h.className = "browse-heading";
      h.textContent = text;
      list.appendChild(h);
    };
    browseEntries.forEach((e) => {
      if (fileCount > 0 && e.type === "file") addHeading("files", "Single files (" + fileCount + ")");
      if (fileCount > 0 && e.type === "folder") addHeading("folders", "Folders (" + folderCount + ")");
      const li = document.createElement("li");
      li.className = e.type === "file" ? "entry entry-file" : "entry";
      const entryPath = e.path || e.rel;
      if (e.type === "folder") {
        const routing = e.audio_files === 1 ? "1 file → will auto-queue"
          : e.audio_files === 0 ? "No audio files here"
          : e.audio_files + " files → review order first";
        // A surviving 0-audio folder explains itself: whatever is
        // still in there is not audio (and not a mere leftover, or
        // Refresh would have tidied it away).
        const other = (e.audio_files === 0 && e.other_files > 0)
          ? " · " + e.other_files + " other file(s)" : "";
        li.innerHTML = "<label class='checkrow'><input type='checkbox' class='pick' data-rel='" + esc(entryPath) + "' data-kind='folder'> "
          + "<span class='filename'>📁 " + esc(e.name) + "</span></label>"
          + "<div class='meta-line'>" + e.audio_files + " audio file(s) · " + esc(routing) + other + "</div>"
          + "<div class='row'><button class='secondary'>Open</button>"
          + "<button data-start='1'>▶ Start book from this folder</button></div>";
        li.querySelector("button.secondary").addEventListener("click", () => { browsePath = entryPath; loadBrowse(); });
        li.querySelector("[data-start]").addEventListener("click", () => startJob(entryPath));
      } else {
        li.innerHTML = "<label class='checkrow'><input type='checkbox' class='pick' data-rel='" + esc(entryPath) + "' data-kind='file'> "
          + "<span class='badge single-file'>Single file</span>"
          + "<span class='filename'>🎵 " + esc(e.name) + "</span></label>"
          + "<div class='meta-line'>" + (e.size / 1e6).toFixed(1) + " MB · 1 file → will auto-queue</div>"
          + "<div class='row'><button data-queue-file='1'>▶ Queue this file</button></div>";
        li.querySelector("[data-queue-file]").addEventListener("click", () => queueItems([{ file: entryPath }]));
      }
      list.appendChild(li);
    });
  }
  $("browse-up").addEventListener("click", () => {
    browsePath = browseParent || browsePath;
    loadBrowse();
  });
  $("browse-change").addEventListener("click", () => {
    pickerTarget = "browse";
    openPicker(browsePath || mountedRoot || "/");
  });
  $("browse-process").addEventListener("click", () => {
    if (browsePath) startJob(browsePath);
  });
  $("browse-refresh").addEventListener("click", () => loadBrowse(true));
  $("select-all").addEventListener("change", (e) => {
    document.querySelectorAll("#browse-list .pick").forEach((cb) => { cb.checked = e.target.checked; });
  });
  function selectedItems() {
    const items = [];
    document.querySelectorAll("#browse-list .pick:checked").forEach((cb) => {
      items.push(cb.dataset.kind === "file" ? { file: cb.dataset.rel } : { folder: cb.dataset.rel });
    });
    return items;
  }
  $("queue-selected").addEventListener("click", () => {
    const items = selectedItems();
    if (!items.length) { $("bulk-msg").textContent = "Tick at least one folder or file first."; return; }
    queueItems(items);
  });
  $("queue-all").addEventListener("click", () => {
    const items = browseEntries.map((e) => (e.type === "file" ? { file: e.path || e.rel } : { folder: e.path || e.rel }));
    if (!items.length) { $("bulk-msg").textContent = "Nothing in this folder to queue."; return; }
    queueItems(items);
  });
  async function queueItems(items) {
    $("bulk-msg").textContent = "Queueing " + items.length + " item(s)…";
    const { data } = await api("/api/queue", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ items }) });
    if (!data || !data.ok) { $("bulk-msg").textContent = "✕ Could not queue: " + ((data && data.error) || "unknown error"); return; }
    const lines = (data.results || []).map((r) =>
      "• " + (r.title || r.item) + " — " + (r.route === "auto_queue" ? "queued ✓" : r.route === "direct" ? "will be placed as-is ✓" : r.route === "review" ? "needs review" : "skipped: " + (r.error || r.route)));
    $("bulk-msg").textContent = "Queued " + data.queued + " · " + data.needs_review + " need order review.\n" + lines.join("\n");
    document.querySelectorAll("#browse-list .pick").forEach((cb) => { cb.checked = false; });
    $("select-all").checked = false;
    showTab("queue");
  }

  /* --- Job: create / render / reorder --- */
  async function startJob(folder) {
    const { data } = await api("/api/jobs", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ folder }) });
    if (!data || !data.ok) {
      alert("Could not start job: " + ((data && (data.error || (data.job && data.job.error))) || "unknown error"));
      return;
    }
    currentJob = data.job;
    if (data.route === "auto_queue") {
      alert("✓ Queued automatically.");
      showTab("queue");
    } else if (data.route === "direct") {
      alert("✓ Complete .m4b — will be placed in Plex as-is.");
      showTab("queue");
    } else {
      showTab("job");
      renderJob();
    }
  }
  function fmtDur(s) { s = Math.round(s || 0); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); }

  /* Short card date: "Dec 3, 3:02 PM" in the configured timezone.
     The stored ISO timestamp (with microseconds + offset) never
     shows on a card — it stays in the job record / log. */
  function fmtDate(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: appTz }).format(d);
    } catch (e) { return String(iso); }
  }
  /* One short meta line for a job card: date + file count only.
     The full output path is NOT printed here — it lives on the
     job detail (Current book tab) and in the log. */
  function cardMeta(j) { return fmtDate(j.created) + " · " + (j.files || []).length + " file(s)"; }
  /* Short pause banner — the load numbers already live in the
     "Server:" line at the top of the Queue tab, so the card just
     says it is paused and that it resumes on its own. The full
     reason stays in the job log. */
  function pauseBanner() { return "<div class='banner warn'><strong>⏸ Paused — server busy.</strong> Resumes automatically.</div>"; }
  /* Short wait banner — same idea: no repeated load numbers. The
     schedule reason (not shown anywhere else) is kept. */
  function waitBanner(j) {
    const r = String(j.wait_reason || "").replace(/^Waiting — /, "");
    if (/server busy/i.test(r)) return "<div class='banner warn'><strong>⏳ Waiting — server busy.</strong></div>";
    return "<div class='banner warn'><strong>⏳ Waiting —</strong> " + esc(r) + "</div>";
  }

  function renderJob() {
    if (!currentJob) { $("job-empty").classList.remove("hidden"); $("job-body").classList.add("hidden"); return; }
    $("job-empty").classList.add("hidden");
    $("job-body").classList.remove("hidden");
    const j = currentJob;
    $("job-title").textContent = (j.metadata && j.metadata.title) || j.folder;
    $("job-status").innerHTML = "Status: <span class='badge " + esc(j.status) + "'>" + esc(j.status.toUpperCase()) + "</span>"
      + (j.queue_position ? " · Queue #" + j.queue_position : "")
      + " · " + (j.files || []).length + " file(s)"
      + (j.output_path ? " · Output: " + esc(j.output_path) : "");
    const prog = $("job-progress-wrap");
    if (["queued", "building", "done", "failed", "cancelled", "needs_health_review", "rejected"].includes(j.status)) {
      prog.classList.remove("hidden");
      $("job-progress-fill").style.width = Math.max(0, Math.min(100, j.progress_pct || 0)) + "%";
      $("job-progress-pct").textContent = (j.progress_pct || 0) + "%";
      $("job-progress-stage").textContent = stageText(j);
    } else prog.classList.add("hidden");
    const err = $("job-error");
    if (j.status === "failed" && j.error) { err.classList.remove("hidden"); err.innerHTML = "<strong>⛔ FAILED:</strong> " + esc(j.error); }
    else if (j.status === "cancelled") { err.classList.remove("hidden"); err.innerHTML = "<strong>✕ CANCELLED:</strong> " + esc(j.cancelled_reason || "Cancelled by user."); }
    else { err.classList.add("hidden"); }
    const hb = $("job-health");
    if (j.status === "needs_health_review" && j.health) {
      hb.classList.remove("hidden");
      hb.innerHTML = "<div class='banner warn'><strong>🔍 Held for health review:</strong> expected "
        + esc(j.health.expected_total || "?") + ", got " + esc(j.health.actual_total || "?") + ".<ul>"
        + (j.health.diagnoses || []).map((d) => "<li>" + esc(d) + "</li>").join("") + "</ul></div>";
    } else hb.classList.add("hidden");
    $("cancel-job-btn").classList.toggle("hidden", !["queued", "building", "created"].includes(j.status));
    $("build-btn").textContent = "🔨 Build .m4b (joins the queue)";
    const vissues = j.validation_issues || [];
    const warns = (j.warnings || []).filter((w) => !vissues.includes(w));
    $("sort-warnings").innerHTML = warns.length
      ? '<div class="banner warn"><strong>Auto-sort warnings:</strong><ul>' + warns.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "";
    $("validation-issues").innerHTML = vissues.length
      ? '<div class="banner warn"><strong>Needs attention before queueing:</strong><ul>' + vissues.map((w) => "<li>" + esc(w) + "</li>").join("") + "</ul></div>" : "";
    const m = j.metadata || {};
    $("f-title").value = m.title || ""; $("f-author").value = m.author || "";
    $("f-narrator").value = m.narrator || ""; $("f-series").value = m.series || "";
    $("f-series-pos").value = m.series_position || ""; $("f-year").value = m.year || "";
    $("f-genre").value = m.genre || ""; $("f-asin").value = m.asin || "";
    $("f-desc").value = m.description || ""; $("asin").value = m.asin || "";
    markMissingFields();
    const cover = $("cover-preview");
    if (m.cover_url) { cover.src = m.cover_url; cover.classList.remove("hidden"); $("cover-msg").textContent = "Cover will be embedded in the .m4b."; }
    else { cover.classList.add("hidden"); $("cover-msg").textContent = ""; }
    $("file-count").textContent = String((j.files || []).length);
    renderConfidenceSummary();
    renderFileList();
    // "Rename from book" needs a chapter list in the metadata;
    // without one only the numbered rename is offered.
    const hasChapters = ((j.metadata || {}).chapters || []).length > 0;
    $("rename-book-btn").disabled = !hasChapters;
    $("rename-book-btn").title = hasChapters ? "" : "No chapter list in the metadata for this book — use the numbered rename.";
    if (j.status === "building" || j.status === "queued") startPolling(); else stopPolling();
  }

  // Blank metadata fields are highlighted, so missing info (a
  // series that never came back from the lookup, say) is spotted
  // at a glance instead of found by scrolling. Re-checked whenever
  // the job renders and as the user types.
  const METADATA_FIELDS = ["f-title", "f-author", "f-narrator", "f-series",
    "f-series-pos", "f-year", "f-genre", "f-asin", "f-desc"];
  function markMissingFields() {
    METADATA_FIELDS.forEach((id) => {
      const el = $(id);
      if (el) el.classList.toggle("field-missing", !el.value.trim());
    });
  }

  // Confidence summary, above the file list: the green HIGH badge
  // on each file is auto-sort's confidence that the file sits in
  // the right position. This banner totals it, so a long list can
  // be trusted after a spot-check of the first few — and when
  // anything is unsure, it names exactly those files to check.
  function renderConfidenceSummary() {
    const files = currentJob.files || [];
    const box = $("confidence-summary");
    if (!files.length) { box.innerHTML = ""; return; }
    let high = 0, medium = 0, low = 0;
    const unsure = [];
    files.forEach((f, i) => {
      const c = f.confidence || "low";
      if (c === "high") high++;
      else if (c === "medium") medium++;
      else low++;
      if (c !== "high") unsure.push({ idx: i + 1, file: f, conf: c });
    });
    const total = files.length;
    if (!unsure.length) {
      box.innerHTML = "<div class='banner ok'><strong>✓ Order confidence: "
        + total + "/" + total + " high.</strong> Spot-check the first few, then Build — no need to read the whole list.</div>";
      return;
    }
    box.innerHTML = "<div class='banner warn'><strong>⚠ Order confidence: "
      + high + " high, " + medium + " medium, " + low + " low.</strong> "
      + "Check these " + unsure.length + " file(s) — the rest are high-confidence:"
      + "<ul>" + unsure.map((u) => "<li>#" + u.idx + " — " + esc(u.file.name)
        + " (" + esc(u.conf.toUpperCase()) + ": " + esc(u.file.reason || "") + ")</li>").join("") + "</ul></div>";
  }

  function renderFileList() {
    const list = $("file-list");
    list.innerHTML = "";
    (currentJob.files || []).forEach((f, idx) => {
      const li = document.createElement("li");
      li.className = "filerow";
      li.draggable = true;
      li.dataset.idx = String(idx);
      li.innerHTML =
        "<div><span class='filename'>#" + (idx + 1) + " — " + esc(f.name) + "</span>"
        + "<div class='meta-line'>" + fmtDur(f.duration) + " · " + esc(f.codec || "")
        + " · " + (f.size ? (f.size / 1e6).toFixed(1) + " MB" : "") + "</div>"
        + "<div><span class='badge " + esc(f.confidence || "low") + "'>" + esc((f.confidence || "low").toUpperCase()) + "</span>"
        + "<span class='meta-line'>" + esc(f.reason || "") + "</span></div>"
        + (f.outcome && f.outcome.indexOf("FAILED") !== -1 ? "<div class='banner error'>" + esc(f.outcome) + "</div>" : "")
        + "<label>Chapter title <input class='chapter-title' value='" + esc(f.chapter_title || "Chapter " + (idx + 1)) + "'></label></div>"
        + "<div class='file-controls'>"
        + "<button class='secondary' data-act='up' aria-label='Move up'>↑</button>"
        + "<button class='secondary' data-act='down' aria-label='Move down'>↓</button>"
        + "<span class='move-to'><label>Move to #</label><input type='number' min='1' max='" + (currentJob.files.length) + "' value='" + (idx + 1) + "' aria-label='Move to position'><button class='secondary' data-act='goto'>Go</button></span>"
        + "<button class='danger' data-act='remove'>✕ Remove</button>"
        + "</div>";
      li.querySelector("[data-act='up']").addEventListener("click", () => moveFile(idx, idx - 1));
      li.querySelector("[data-act='down']").addEventListener("click", () => moveFile(idx, idx + 1));
      li.querySelector("[data-act='goto']").addEventListener("click", () => {
        const n = parseInt(li.querySelector(".move-to input").value, 10);
        if (n >= 1 && n <= currentJob.files.length) moveFile(idx, n - 1);
      });
      li.querySelector("[data-act='remove']").addEventListener("click", () => {
        if (confirm("Remove " + f.name + " from this book? (The file stays on the server.)")) {
          currentJob.files.splice(idx, 1); renderFileList();
        }
      });
      li.querySelector(".chapter-title").addEventListener("change", (e) => { f.chapter_title = e.target.value; });
      li.querySelector(".chapter-title").addEventListener("input", (e) => {
        e.target.classList.toggle("field-missing", !e.target.value.trim());
      });
      li.addEventListener("dragstart", (e) => { e.dataTransfer.setData("text/plain", String(idx)); li.classList.add("dragging"); });
      li.addEventListener("dragend", () => li.classList.remove("dragging"));
      li.addEventListener("dragover", (e) => e.preventDefault());
      li.addEventListener("drop", (e) => {
        e.preventDefault();
        const from = parseInt(e.dataTransfer.getData("text/plain"), 10);
        if (!isNaN(from)) moveFile(from, idx);
      });
      // No touch-drag reordering: on a phone, a finger moving down
      // the list is scrolling, and the old handler moved a file one
      // slot for every 64px of scroll — scrolling through a long
      // book scrambled it. Touch reordering is the ↑ ↓ and Move to #
      // buttons; mouse drag still works on desktop.
      list.appendChild(li);
    });
  }
  function moveFile(from, to) {
    const files = currentJob.files;
    if (from < 0 || from >= files.length || to < 0 || to >= files.length || from === to) return;
    const [item] = files.splice(from, 1);
    files.splice(to, 0, item);
    files.forEach((f, i) => { f.guessed_position = i + 1; });
    renderFileList();
  }
  function collectMetadata() {
    return {
      title: $("f-title").value.trim(), author: $("f-author").value.trim(),
      narrator: $("f-narrator").value.trim(), series: $("f-series").value.trim(),
      series_position: $("f-series-pos").value.trim(), year: $("f-year").value.trim(),
      genre: $("f-genre").value.trim(), asin: $("f-asin").value.trim() || $("asin").value.trim(),
      description: $("f-desc").value.trim(),
      cover_url: (currentJob.metadata && currentJob.metadata.cover_url) || "",
    };
  }

  $("lookup-btn").addEventListener("click", async () => {
    const asin = $("asin").value.trim();
    $("lookup-msg").textContent = "Looking up…";
    const { data } = await api("/api/jobs/" + currentJob.id + "/metadata", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ asin, title: $("f-title").value.trim(), author: $("f-author").value.trim() }),
    });
    if (data && data.ok) {
      currentJob.metadata = data.metadata;
      $("lookup-msg").textContent = "✓ Found: " + data.metadata.title + "."
        + (data.metadata.source_label ? " " + data.metadata.source_label + "." : "");
      renderJob();
    } else {
      $("lookup-msg").textContent = "✕ Lookup failed: " + ((data && data.error) || "unknown error") + " — edit the fields manually.";
    }
  });

  $("resort-btn").addEventListener("click", async () => {
    if (!currentJob) return;
    if (!confirm("Re-sort the files by auto-sort? Any manual reordering is discarded.")) return;
    const btn = $("resort-btn");
    btn.disabled = true;
    const { data } = await api("/api/jobs/" + currentJob.id + "/resort", { method: "POST" });
    btn.disabled = false;
    if (data && data.ok) {
      currentJob = data.job;
      renderJob();
      alert("✓ Re-sorted — check the order, then Build.");
    } else {
      alert("Could not re-sort: " + ((data && data.error) || "unknown error"));
    }
  });
  // Chapter titles are what Plex shows for each file's chapter
  // in the finished .m4b — they are not used for sorting. The
  // rename buttons plan new titles for every file, show the full
  // list to verify the order first, and only apply on Confirm.
  function collectFileTitles() {
    document.querySelectorAll("#file-list .filerow").forEach((li, i) => {
      const input = li.querySelector(".chapter-title");
      if (input && currentJob.files[i]) currentJob.files[i].chapter_title = input.value;
    });
  }
  let pendingRenameMode = null;
  async function requestRename(mode) {
    if (!currentJob) return;
    collectFileTitles();
    const { data } = await api("/api/jobs/" + currentJob.id + "/rename-chapters", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ mode, files: currentJob.files }),
    });
    if (!data || !data.ok) {
      alert("Could not plan rename: " + ((data && data.error) || "unknown error"));
      return;
    }
    pendingRenameMode = mode;
    $("rename-preview-title").textContent = mode === "metadata"
      ? "New titles from the book's chapters — check the order, then apply"
      : "New titles Chapter 1, 2, … — check the order, then apply";
    $("rename-preview-note").textContent = data.warnings && data.warnings.length
      ? data.warnings.join(" ") : "";
    $("rename-preview-list").innerHTML = data.preview.map((p) =>
      "<div class='preview-row'>#" + p.index + " — " + esc(p.file) + " → <strong>" + esc(p.new) + "</strong></div>"
    ).join("");
    $("rename-preview").classList.remove("hidden");
    $("rename-preview").scrollIntoView({ behavior: "smooth", block: "start" });
  }
  $("rename-book-btn").addEventListener("click", () => requestRename("metadata"));
  $("rename-numbered-btn").addEventListener("click", () => requestRename("numbered"));
  $("rename-cancel-btn").addEventListener("click", () => {
    pendingRenameMode = null;
    $("rename-preview").classList.add("hidden");
  });
  $("rename-confirm-btn").addEventListener("click", async () => {
    if (!currentJob || !pendingRenameMode) return;
    const btn = $("rename-confirm-btn");
    btn.disabled = true;
    const { data } = await api("/api/jobs/" + currentJob.id + "/rename-chapters", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ mode: pendingRenameMode, apply: true, files: currentJob.files }),
    });
    btn.disabled = false;
    if (data && data.ok) {
      currentJob = data.job;
      pendingRenameMode = null;
      $("rename-preview").classList.add("hidden");
      renderJob();
      alert("✓ Renamed " + data.applied + " chapter titles.");
    } else {
      alert("Could not rename: " + ((data && data.error) || "unknown error"));
    }
  });
  $("build-btn").addEventListener("click", async () => {
    collectFileTitles();
    // A queued job's fields can be saved from the queue row's Edit
    // first; here the Build button confirms a reviewed book.
    const { data } = await api("/api/jobs/" + currentJob.id + "/confirm", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ files: currentJob.files, metadata: collectMetadata() }),
    });
    if (data && data.ok) { currentJob = data.job; renderJob(); showTab("queue"); }
    else alert("Could not queue build: " + ((data && data.error) || "unknown error"));
  });
  $("cancel-job-btn").addEventListener("click", async () => {
    if (!currentJob) return;
    if (!confirm("Cancel this job? Partial output is deleted. Source files are not touched.")) return;
    const { data } = await api("/api/queue/" + currentJob.id + "/cancel", { method: "POST" });
    if (data && data.ok) { currentJob = data.job; renderJob(); loadQueue(); }
    else alert("Could not cancel: " + ((data && data.message) || "unknown error"));
  });
  $("refresh-job-btn").addEventListener("click", async () => {
    if (!currentJob) return;
    const { data } = await api("/api/jobs/" + currentJob.id);
    if (data && data.ok) { currentJob = data.job; renderJob(); }
  });

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(async () => {
      if (!currentJob) return stopPolling();
      const { data } = await api("/api/jobs/" + currentJob.id);
      if (data && data.ok) {
        const was = currentJob.status;
        currentJob = data.job;
        renderJob();
        if (["done", "failed", "cancelled"].includes(currentJob.status)) { stopPolling(); loadHealth(); }
        else if (was !== currentJob.status) loadHealth();
      }
    }, 2000);
  }
  function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }
  // Live missing-field highlight as metadata is typed.
  $("tab-job").addEventListener("input", (e) => {
    if (METADATA_FIELDS.includes(e.target.id)) {
      e.target.classList.toggle("field-missing", !e.target.value.trim());
    }
  });

  /* --- Queue tab --- */
  async function loadQueue() {
    const { data } = await api("/api/queue");
    const qlist = $("queue-list"), rlist = $("review-list"),
      rsection = $("needs-review-section");
    if (!data || !data.ok) { qlist.innerHTML = "<li class='jobrow'>Could not load queue.</li>"; return; }
    const queue = data.queue || [];
    const review = data.needs_review || [];
    const ssEl = $("server-status-line");
    if (ssEl) {
      const ss = data.server_status || {};
      ssEl.textContent = ss.busy
        ? "🔴 Server: Busy — " + (ss.reason || "high load") + "."
        : "🟢 Server: Quiet" + (ss.load_summary ? " — " + ss.load_summary : "") + ".";
    }
    qlist.innerHTML = "";
    if (!queue.length) qlist.innerHTML = "<li class='jobrow'>Queue is empty — pick folders in Browse.</li>";
    queue.forEach((j) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      const title = (j.metadata && j.metadata.title) || j.folder;
      li.innerHTML = "<span class='filename'>#" + (j.queue_position || "?") + " — " + esc(title) + "</span> "
        + "<span class='badge " + esc(j.status) + "'>" + esc(j.status.toUpperCase()) + "</span>"
        + progressBar(j.progress_pct, stageText(j))
        + "<div class='meta-line'>" + esc(cardMeta(j)) + "</div>"
        + (j.status === "failed" && j.error ? "<div class='banner error'><strong>⛔ FAILED:</strong> " + esc(j.error) + "</div>" : "")
        + (j.paused ? pauseBanner() : "")
        + (j.status === "queued" && j.wait_reason ? waitBanner(j) : "")
        + (j.originals_warning ? "<div class='banner warn'><strong>⚠ Done with a warning:</strong> " + esc(j.originals_warning) + "</div>" : "")
        + "<div class='row'><button class='secondary' data-edit='1'>✏️ Edit</button>"
        + "<button class='danger' data-cancel='1'>" + (j.status === "building" ? "✕ Cancel" : "✕ Clear") + "</button></div>";
      li.querySelector("[data-edit]").addEventListener("click", () => { currentJob = j; showTab("job"); renderJob(); });
      li.querySelector("[data-cancel]").addEventListener("click", async () => {
        if (j.status === "building") {
          if (!confirm("Cancel the running encode? Partial output is deleted; source files are not touched.")) return;
          await api("/api/queue/" + j.id + "/cancel", { method: "POST" });
        } else {
          await api("/api/queue/" + j.id, { method: "DELETE" });
        }
        loadQueue(); loadHealth();
      });
      qlist.appendChild(li);
    });
    rlist.innerHTML = "";
    rsection.classList.toggle("hidden", !review.length);
    review.forEach((j) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      const title = (j.metadata && j.metadata.title) || j.folder;
      li.innerHTML = "<span class='filename'>" + esc(title) + "</span> "
        + "<span class='badge created'>NEEDS REVIEW</span>"
        + "<div class='meta-line'>" + (j.files || []).length + " file(s) — " + ((j.validation_issues && j.validation_issues.length) ? esc(j.validation_issues.join(" ")) : "check the order, then confirm.") + "</div>"
        + "<div class='row'><button class='secondary' data-open='1'>📖 Review &amp; confirm</button>"
        + "<button class='danger' data-clear='1'>✕ Clear</button></div>";
      li.querySelector("[data-open]").addEventListener("click", () => { currentJob = j; showTab("job"); renderJob(); });
      li.querySelector("[data-clear]").addEventListener("click", async () => {
        await api("/api/queue/" + j.id, { method: "DELETE" });
        loadQueue(); loadHealth();
      });
      rlist.appendChild(li);
    });
  }
  $("queue-refresh").addEventListener("click", loadQueue);
  $("clear-finished").addEventListener("click", async () => {
    const { data } = await api("/api/queue/clear", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ which: "finished" }) });
    $("queue-msg").textContent = data && data.ok ? "✓ Cleared " + data.removed + " finished job(s)." : "✕ " + ((data && data.error) || "failed");
    loadQueue(); loadJobs(); loadHealth();
  });
  $("clear-failed").addEventListener("click", async () => {
    const { data } = await api("/api/queue/clear", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ which: "failed" }) });
    $("queue-msg").textContent = data && data.ok ? "✓ Cleared " + data.removed + " failed job(s)." : "✕ " + ((data && data.error) || "failed");
    loadQueue(); loadJobs(); loadHealth();
  });
  function startQueuePolling() {
    if (queueTimer) return;
    queueTimer = setInterval(async () => {
      const { data } = await api("/api/queue");
      if (!data || !data.ok) return;
      const active = (data.queue || []).length > 0;
      if (!active) return;
      if (!$("tab-queue").classList.contains("hidden")) loadQueue();
      if (currentJob && ["queued", "building"].includes(currentJob.status)) {
        const updated = (data.queue || []).find((j) => j.id === currentJob.id);
        if (updated) { currentJob = updated; renderJob(); }
      }
      loadHealth();
    }, 2000);
  }

  /* --- Health check tab --- */
  let reviewData = null;
  let reviewAction = null; // { jobId, action: "approve" | "reject" }
  function healthTable(h) {
    const rows = (h && h.chapters) || [];
    if (!rows.length) return "<p class='hint'>No chapter breakdown in this report.</p>";
    return "<div class='tablewrap'><table class='health'><thead><tr>"
      + "<th>#</th><th>Chapter</th><th>Expected</th><th>Actual</th><th>Starts at</th><th>Status</th></tr></thead><tbody>"
      + rows.map((c) => "<tr class='" + (c.status === "SHORT" ? "short" : c.status === "MISSING" ? "missing" : "") + "'>"
        + "<td>" + esc(c.number) + "</td>"
        + "<td>" + esc(c.title) + (c.expected_title && c.expected_title !== c.title ? "<br><span class='meta-line'>expected: " + esc(c.expected_title) + "</span>" : "") + "</td>"
        + "<td>" + (c.expected_sec ? fmtDur(c.expected_sec) : "—") + "</td>"
        + "<td>" + (c.actual_sec == null ? "—" : fmtDur(c.actual_sec)) + "</td>"
        + "<td>" + esc(c.start_timestamp || "") + "</td>"
        + "<td><strong>" + esc(c.status) + "</strong>" + (c.note ? "<br><span class='meta-line'>" + esc(c.note) + "</span>" : "") + "</td></tr>").join("")
      + "</tbody></table></div>";
  }
  async function loadReview(focusJobId) {
    loadTempCheck();
    const { data } = await api("/api/review");
    const list = $("health-list");
    if (!data || !data.ok) {
      $("review-msg").textContent = "✕ Could not load Health check: " + ((data && data.error) || "unknown error");
      list.innerHTML = "";
      return;
    }
    reviewData = data.review || [];
    $("review-msg").textContent = reviewData.length
      ? reviewData.length + " book(s) waiting for a decision · Review folder: " + (data.review_dir || "(not set)")
      : "";
    list.innerHTML = "";
    if (!reviewData.length) list.innerHTML = "<li class='jobrow'>Nothing waiting for a health check.</li>";
    reviewData.forEach((j) => {
      const h = j.health_report || j.health || {};
      const title = (j.metadata && j.metadata.title) || j.folder;
      const verdict = (h.verdict || "unknown").toUpperCase();
      const li = document.createElement("li");
      li.className = "jobrow health-card";
      li.dataset.jobId = j.id;
      const sourceFiles = Array.isArray(j.files) ? j.files : [];
      const firstSource = sourceFiles[0] || {};
      const showSource = sourceFiles.length > 0
        && !(sourceFiles.length === 1 && firstSource.path
             && firstSource.path === j.review_path);
      const sourceBase = "/api/review/" + encodeURIComponent(j.id)
        + "/source-audio/";
      const lastSourceIndex = sourceFiles.length - 1;
      const sourceBlock = showSource
        ? "<div class='listen' data-listen='source'>"
          + "<div class='listen-label'>Source file</div>"
          + "<audio controls preload='metadata' data-source-index='0' src='"
          + sourceBase + "0'></audio>"
          + (sourceFiles.length > 1
            ? "<audio controls preload='metadata' class='hidden' "
              + "data-source-index='" + lastSourceIndex + "' src='"
              + sourceBase + lastSourceIndex + "'></audio>"
            : "")
          + "<div class='row'><button class='secondary' data-hear-start='1' disabled>▶ Hear the start</button>"
          + "<button class='secondary' data-hear-end='1' disabled>▶ Hear the end</button></div>"
          + "<div class='meta-line listen-err hidden'>Couldn't load audio.</div></div>"
        : "";
      li.innerHTML = "<span class='filename'>" + esc(title) + "</span> "
        + "<span class='badge needs_health_review'>" + esc(verdict) + "</span>"
        + "<div class='meta-line'>Expected <strong>" + esc(h.expected_total || "?")
        + "</strong> · got <strong>" + esc(h.actual_total || "?") + "</strong>"
        + (h.missing ? " · <strong>" + esc(h.missing) + " missing</strong>" : "")
        + (h.limited ? " · <em>limited check — no metadata runtime</em>" : "") + "</div>"
        + "<div class='meta-line'>Held file: " + esc(j.review_path || "(unknown)") + "</div>"
        + "<div class='meta-line'>Would go to: " + esc(j.output_path || "(unknown)") + "</div>"
        + "<div class='banner warn'><strong>Health check:</strong><ul>"
        + ((h.diagnoses || ["No details in this report."]).map((d) => "<li>" + esc(d) + "</li>").join("")) + "</ul></div>"
        + healthTable(h)
        + "<div class='listen' data-listen='new'>"
        + "<div class='listen-label'>New file</div>"
        + "<audio controls preload='metadata' src='/api/review/" + encodeURIComponent(j.id) + "/audio'></audio>"
        + "<div class='row'><button class='secondary' data-hear-start='1' disabled>▶ Hear the start</button>"
        + "<button class='secondary' data-hear-end='1' disabled>▶ Hear the end</button></div>"
        + "<div class='meta-line listen-err hidden'>Couldn't load audio.</div></div>"
        + sourceBlock
        + "<div class='row'><button data-approve='1'>✓ Approve</button>"
        + "<button class='danger' data-reject='1'>🗑 Reject</button>"
        + "<button class='secondary' data-rerun='1'>↻ Re-run</button></div>";
      li.querySelector("[data-approve]").addEventListener("click", () => openReviewModal(j, "approve"));
      li.querySelector("[data-reject]").addEventListener("click", () => openReviewModal(j, "reject"));
      li.querySelector("[data-rerun]").addEventListener("click", async () => {
        const { data: rdata } = await api("/api/jobs/" + j.id + "/health/rerun", { method: "POST" });
        if (rdata && rdata.ok) { $("review-msg").textContent = "✓ Re-run: " + (rdata.health.verdict || "?").toUpperCase() + " — still held."; loadReview(); loadHealth(); }
        else $("review-msg").textContent = "✕ Re-run failed: " + ((rdata && rdata.error) || "unknown error");
      });
      const pauseOtherAudio = (current) => {
        li.querySelectorAll("audio").forEach((audio) => {
          if (audio !== current && !audio.paused) audio.pause();
        });
      };
      const wireListen = (block, startAudio, endAudio) => {
        if (!block || !startAudio || !endAudio) return;
        const startBtn = block.querySelector("[data-hear-start]");
        const endBtn = block.querySelector("[data-hear-end]");
        const errorEl = block.querySelector(".listen-err");
        const playFrom = (audio, fromEnd) => {
          pauseOtherAudio(audio);
          [startAudio, endAudio].forEach((candidate) => {
            candidate.classList.toggle("hidden", candidate !== audio);
          });
          audio.currentTime = fromEnd
            ? Math.max(0, (audio.duration || 0) - 30) : 0;
          const playing = audio.play();
          if (playing && playing.catch) {
            playing.catch(() => errorEl.classList.remove("hidden"));
          }
        };
        startAudio.addEventListener("loadedmetadata", () => {
          startBtn.disabled = false;
          if (startAudio === endAudio) endBtn.disabled = false;
        });
        if (endAudio !== startAudio) {
          endAudio.addEventListener("loadedmetadata", () => {
            endBtn.disabled = false;
          });
        }
        [startAudio, endAudio].forEach((audio) => {
          audio.addEventListener("play", () => pauseOtherAudio(audio));
          audio.addEventListener("error", () => {
            errorEl.classList.remove("hidden");
          });
        });
        startBtn.addEventListener("click", () => playFrom(startAudio, false));
        endBtn.addEventListener("click", () => playFrom(endAudio, true));
      };
      const newBlock = li.querySelector("[data-listen='new']");
      const newAudio = newBlock.querySelector("audio");
      wireListen(newBlock, newAudio, newAudio);
      const sourceBlockEl = li.querySelector("[data-listen='source']");
      if (sourceBlockEl) {
        const sourceAudios = sourceBlockEl.querySelectorAll("audio");
        wireListen(sourceBlockEl, sourceAudios[0],
                   sourceAudios[sourceAudios.length - 1]);
      }
      list.appendChild(li);
    });
    if (focusJobId) {
      const card = Array.from(list.querySelectorAll(".health-card"))
        .find((el) => el.dataset.jobId === focusJobId);
      if (card) {
        card.scrollIntoView({ behavior: "smooth", block: "center" });
        card.classList.add("health-focus");
        setTimeout(() => card.classList.remove("health-focus"), 2400);
      }
    }
  }
  function fmtAge(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    if (sec < 60) return sec + "s";
    if (sec < 3600) return Math.floor(sec / 60) + "m";
    if (sec < 86400) return Math.floor(sec / 3600) + "h";
    return Math.floor(sec / 86400) + "d";
  }
  async function tempDelete(filename) {
    if (!confirm("Delete " + filename + " from the temp folder? This cannot be undone.")) return;
    const { data: rdata } = await api("/api/temp-check/delete", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ filename }) });
    $("temp-check-msg").textContent = (rdata && rdata.ok) ? "✓ Deleted." : "✕ Delete failed: " + ((rdata && rdata.error) || "unknown error");
    loadTempCheck();
  }
  async function loadTempCheck() {
    const { data } = await api("/api/temp-check");
    const list = $("temp-check-list");
    if (!data || !data.ok) {
      $("temp-check-msg").textContent = "✕ Could not check temp folder: " + ((data && data.error) || "unknown error");
      list.innerHTML = "";
      return;
    }
    const stuck = data.stuck || [], leftovers = data.leftovers || [];
    const cleaned = data.cleaned_leftovers || 0;
    const msgParts = [];
    if (stuck.length) msgParts.push(stuck.length + " audiobook(s) stuck in temp · " + (data.temp_dir || ""));
    if (cleaned > 0) msgParts.push("Cleaned up " + cleaned + " leftover file(s)");
    $("temp-check-msg").textContent = msgParts.join(" · ");
    list.innerHTML = "";
    if (!stuck.length && !leftovers.length) list.innerHTML = "<li class='jobrow'>Temp folder is clear.</li>";
    stuck.forEach((item) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>" + esc(item.filename) + "</span>"
        + "<div class='meta-line'>" + esc(fmtBytes(item.size)) + " · stuck " + esc(item.age || fmtAge(item.age_sec))
        + " · job " + esc(item.job_id) + " (" + esc(item.job_status) + ")</div>"
        + (item.job_title ? "<div class='meta-line'>" + esc(item.job_title) + "</div>" : "")
        + (item.destination ? "<div class='meta-line'>Would go to: " + esc(item.destination) + "</div>" : "")
        + "<div class='row'>"
        + (item.can_place ? "<button data-place='1'>✓ Place in Plex</button>" : "")
        + "<button class='danger' data-delete='1'>🗑 Delete</button></div>";
      if (item.can_place) li.querySelector("[data-place]").addEventListener("click", async () => {
        const { data: rdata } = await api("/api/temp-check/place", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ filename: item.filename }) });
        $("temp-check-msg").textContent = (rdata && rdata.ok) ? "✓ Placed in Plex." : "✕ Place failed: " + ((rdata && rdata.error) || "unknown error");
        loadTempCheck(); loadJobs();
      });
      li.querySelector("[data-delete]").addEventListener("click", () => tempDelete(item.filename));
      list.appendChild(li);
    });
    leftovers.forEach((item) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      const inUse = item.can_delete === false;
      li.innerHTML = "<span class='filename'>" + esc(item.filename) + "</span>"
        + "<div class='meta-line'>" + esc(fmtBytes(item.size)) + " · "
        + (inUse ? "in use by an active job" : "leftover file")
        + " · " + esc(item.age || fmtAge(item.age_sec)) + "</div>"
        + (inUse ? "" : "<div class='row'><button class='danger' data-delete='1'>🗑 Delete</button></div>");
      const deleteBtn = li.querySelector("[data-delete]");
      if (deleteBtn) deleteBtn.addEventListener("click", () => tempDelete(item.filename));
      list.appendChild(li);
    });
  }
  function openReviewModal(job, action) {
    reviewAction = { jobId: job.id, action };
    const h = job.health_report || job.health || {};
    const title = (job.metadata && job.metadata.title) || job.folder;
    const confirmBtn = $("review-modal-confirm");
    if (action === "approve") {
      $("review-modal-title").textContent = "✓ Approve — place in Plex?";
      $("review-modal-summary").innerHTML = "Move <strong>" + esc(title) + "</strong> into Plex at:<br><code>"
        + esc(job.output_path || "(unknown)") + "</code><br>Originals move to Processed now.";
      confirmBtn.textContent = "✓ Yes, place it in Plex";
      confirmBtn.classList.remove("danger");
    } else {
      $("review-modal-title").textContent = "🗑 Reject — delete the held file?";
      $("review-modal-summary").innerHTML = "Delete the held file <strong>" + esc(title) + "</strong>:<br><code>"
        + esc(job.review_path || "(unknown)") + "</code><br>Originals stay in their source folder. This cannot be undone.";
      confirmBtn.textContent = "✓ Yes, delete the held file";
      confirmBtn.classList.add("danger");
    }
    $("review-modal-diagnoses").innerHTML = "<div class='banner warn'><strong>Health check said:</strong><ul>"
      + ((h.diagnoses || ["No details."]).map((d) => "<li>" + esc(d) + "</li>").join("")) + "</ul></div>";
    $("review-modal-note").value = "";
    $("review-modal").classList.remove("hidden");
  }
  $("review-modal-cancel").addEventListener("click", () => { $("review-modal").classList.add("hidden"); reviewAction = null; });
  $("review-modal-confirm").addEventListener("click", async () => {
    if (!reviewAction) return;
    const btn = $("review-modal-confirm");
    btn.disabled = true;
    const note = $("review-modal-note").value.trim();
    const { data } = await api("/api/jobs/" + reviewAction.jobId + "/" + reviewAction.action,
      { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ note }) });
    btn.disabled = false;
    $("review-modal").classList.add("hidden");
    if (data && data.ok) {
      $("review-msg").textContent = reviewAction.action === "approve"
        ? "✓ Placed in Plex."
        : "✓ Held file deleted.";
    } else {
      $("review-msg").textContent = "✕ " + ((data && data.error) || "unknown error");
    }
    reviewAction = null;
    loadReview(); loadHealth(); loadJobs();
  });
  $("review-refresh").addEventListener("click", loadReview);

  /* --- Batch update tab --- */
  // One-button scan: small fixes (title prefix, folder layout,
  // author canonicalisation, Genre categories) apply themselves;
  // the results page leads with a counts-only summary (what
  // changed in each group, no per-book rows), then the one thing
  // that asks for a tap: the Needs your approval list — one short
  // card per item with big Approve fix / Skip buttons right on
  // it, above any detail. Failed applies are flagged with their
  // reason and no buttons; the file is left as it was. Already
  // fine is a count in the summary, nothing else. Fixed per-book
  // detail hides behind a Show details toggle. The scan also
  // outputs the per-series list (the preview for building Plex
  // collections by hand) and, when Plex is configured, offers to
  // build the collections in Plex itself. The scan is started by
  // tapping Scan, not on tab open — a big library with lookups
  // can take a while.
  // The scan runs in a background thread on the server and its
  // state (status, progress, full results) is persisted in ./data,
  // so a page refresh loses nothing: on tab open the tab loads
  // the last scan state and renders it, and while a scan runs it
  // polls /api/batch-update/status every 2s. The Scan button
  // shows an inline spinner + live count while running; the user
  // can keep using other tabs meanwhile.
  let batchProblems = [];
  let batchSeriesList = [];
  let batchPlexConfigured = false;
  let batchPollTimer = null;
  let batchActionableCount = 0;
  let batchAppliedCount = 0;
  let batchAppliedDetailsOpen = false;
  let batchLastData = null;
  function batchScanBtnScanning(text) {
    const btn = $("batch-scan");
    btn.disabled = true;
    btn.innerHTML = "<span class='spinner' aria-hidden='true'></span>" + esc(text);
  }
  function batchScanBtnIdle() {
    const btn = $("batch-scan");
    btn.disabled = false;
    btn.textContent = "🔍 Scan & fix Plex folder";
  }
  function batchFixRemaining(data) {
    // Countdown during the applying stage, or null when there
    // is nothing to fix (total 0 / unknown) — then the plain
    // "Applying fixes…" text stands on its own, with no countdown.
    const total = data.progress_fix_total || 0;
    if (data.stage !== "applying" || total <= 0) return null;
    return { total: total, remaining: data.progress_fix_remaining || 0 };
  }
  function batchProgressText(data) {
    if (data.stage === "applying") {
      const fix = batchFixRemaining(data);
      return fix ? "Applying fixes… " + fix.remaining + " left"
                 : "Applying fixes…";
    }
    return "Scanning… " + (data.progress_scanned || 0) + " book(s)";
  }
  function batchSetHeadingCounts(fixed, problems) {
    // Live counts beside the Fixed / Needs your approval headings.
    // Empty while nothing has been fixed or flagged yet.
    $("batch-applied-count").textContent = fixed ? " (" + fixed + ")" : "";
    $("batch-problems-count").textContent = problems ? " (" + problems + ")" : "";
  }
  function batchRunningSummary(data) {
    // Live summary while a scan runs: the same shape as the
    // finished message, so the counts climb as fixes land — the
    // detail lists still wait for the end. During applying the
    // remaining count ticks down ("23 of 49 remaining").
    let s;
    const fix = batchFixRemaining(data);
    if (fix) {
      s = "Applying fixes… " + fix.remaining + " of " + fix.total
        + " remaining";
    } else {
      s = batchProgressText(data);
    }
    const fixed = data.progress_applied || 0,
          probs = data.progress_problems || 0,
          fine = data.progress_already_fine || 0;
    if (fixed || probs || fine) {
      s += " · " + fixed + " fixed · " + fine + " already fine"
        + (probs ? " · " + probs + " need approval" : "");
    }
    return s + " — you can keep using other tabs.";
  }
  function batchShowRunning(data) {
    batchScanBtnScanning(batchProgressText(data));
    $("batch-msg").textContent = batchRunningSummary(data);
    batchSetHeadingCounts(data.progress_applied || 0,
                          data.progress_problems || 0);
  }
  function stopBatchPolling() {
    if (batchPollTimer) { clearInterval(batchPollTimer); batchPollTimer = null; }
  }
  function startBatchPolling() {
    stopBatchPolling();
    batchPollTimer = setInterval(async () => {
      const { data } = await api("/api/batch-update/status");
      if (!data || !data.ok) return;
      if (data.status === "running") {
        batchShowRunning(data);
        return;
      }
      stopBatchPolling();
      batchScanBtnIdle();
      if (data.status === "done") renderBatchResults(data);
      else $("batch-msg").textContent = "✕ Scan failed: " + (data.error || "unknown error");
    }, 2000);
  }
  async function loadBatchStatus() {
    // Tab open: restore the last scan (or resume a running one).
    // A scan that finished while the tab was closed renders its
    // results here — no re-scan needed.
    const { data } = await api("/api/batch-update/status");
    if (!data || !data.ok) return;
    if (data.status === "running") {
      batchShowRunning(data);
      startBatchPolling();
    } else if (data.status === "done") {
      batchScanBtnIdle();
      renderBatchResults(data);
    } else if (data.status === "failed") {
      batchScanBtnIdle();
      $("batch-msg").textContent = "✕ Scan failed: " + (data.error || "unknown error");
    }
    // idle (never scanned): leave the empty sections alone.
  }
  function batchProblemKinds(p) {
    // Stable kinds from the scan when the problem carries them;
    // states saved before reason_kinds fall back to matching the
    // reason text — the same kinds as the server's
    // problem_reason_kinds.
    if (Array.isArray(p.reason_kinds) && p.reason_kinds.length) return p.reason_kinds;
    const kinds = [], reason = p.reason || "";
    if (reason.includes("Folder holds") || reason.includes("Shares a folder with")) kinds.push("multi_file_folder");
    if (reason.includes("Already in Plex")) kinds.push("destination_exists");
    if (reason.includes("Destination folder already holds an audiobook")) kinds.push("destination_occupied");
    return kinds.length ? kinds : ["other"];
  }
  function batchRenderSummary() {
    // Re-render the summary from the stored scan-time record
    // plus the live problems list, so the needs line agrees with
    // the heading after an approve or a skip.
    if (!batchLastData || !batchLastData.summary) return;
    $("batch-summary").innerHTML = batchSummaryHtml(batchLastData);
  }
  function batchSummaryHtml(data) {
    // Counts-only summary, rendered from the persisted summary
    // (computed server-side from the same lists). No per-book
    // rows here — the summary is what he reads first.
    const s = data.summary;
    if (!s) return "";
    const plural = (n, one, many) => n + " " + (n === 1 ? one : many);
    const f = s.fixed || {}, n = s.needs_approval || {};
    const lines = ["<div class='meta-line'><strong>" + (s.scanned || 0) + " book(s) scanned</strong></div>"];
    let fixedLine = "Fixed: " + (f.total || 0);
    const fparts = [];
    if (f.title) fparts.push(plural(f.title, "title got the [N] prefix", "titles got the [N] prefix"));
    if (f.album) fparts.push(plural(f.album, "album got the [N] prefix", "albums got the [N] prefix"));
    if (f.author) fparts.push(plural(f.author, "author normalized", "authors normalized"));
    if (f.move) fparts.push(plural(f.move, "folder corrected", "folders corrected"));
    if (f.albumsort) fparts.push(plural(f.albumsort, "sort field set", "sort fields set"));
    if (f.genre) fparts.push(plural(f.genre, "genre tag set", "genre tags set"));
    if (fparts.length) fixedLine += " — " + fparts.join(", ");
    lines.push("<div class='meta-line'>" + esc(fixedLine) + "</div>");
    // Live needs: the scan-time total stays in the summary, but
    // the remaining count and the kind breakdown come from the
    // live problems list, so the heading and the summary agree
    // after every approve or skip. A problem with several
    // reasons counts once in each kind, as at scan time.
    const liveNeeds = batchProblems.filter((p) => p.can_approve);
    const liveKinds = { multi_file_folder: 0, destination_exists: 0,
                        destination_occupied: 0, other: 0 };
    liveNeeds.forEach((p) => {
      batchProblemKinds(p).forEach((k) => {
        if (k in liveKinds) liveKinds[k] += 1;
      });
    });
    let needLine = "Needs your approval: " + liveNeeds.length;
    if (n.total) needLine += " of " + n.total;
    const nparts = [];
    if (liveKinds.multi_file_folder) nparts.push(plural(liveKinds.multi_file_folder, "multi-file folder", "multi-file folders"));
    if (liveKinds.destination_exists) nparts.push(plural(liveKinds.destination_exists, "destination already exists", "destinations already exist"));
    if (liveKinds.destination_occupied) nparts.push(plural(liveKinds.destination_occupied, "destination folder occupied", "destination folders occupied"));
    if (liveKinds.other) nparts.push(plural(liveKinds.other, "other", "other"));
    if (nparts.length) needLine += " — " + nparts.join(", ");
    lines.push("<div class='meta-line'>" + esc(needLine) + "</div>");
    if (s.failed) lines.push("<div class='meta-line'>Couldn't fix: " + s.failed + " — left as they were.</div>");
    lines.push("<div class='meta-line'>Already fine: " + (s.already_fine || 0) + "</div>");
    return lines.join("");
  }
  function batchSetAppliedDetails(open) {
    // Fixed per-book detail hides behind the toggle — the page
    // stays short unless he asks for more.
    batchAppliedDetailsOpen = open;
    $("batch-applied-list").classList.toggle("hidden", !open);
    $("batch-applied-toggle").textContent = open
      ? "Hide fixed details"
      : "Show fixed details (" + batchAppliedCount + ")";
  }
  function batchTechDetailHtml(p) {
    // Raw tool output behind a toggle — the card says what to
    // do in plain words; the ffprobe dump is there if he wants
    // it. Only present when the server split the reason.
    if (!p.technical_detail) return "";
    return "<button type='button' class='secondary tech-toggle'>Show technical details</button>"
      + "<pre class='log tech-detail hidden'>" + esc(p.technical_detail) + "</pre>";
  }
  function batchWireTechToggle(li) {
    const btn = li.querySelector(".tech-toggle");
    if (!btn) return;
    btn.addEventListener("click", () => {
      const detail = li.querySelector(".tech-detail");
      if (!detail) return;
      const hidden = detail.classList.toggle("hidden");
      btn.textContent = hidden ? "Show technical details" : "Hide technical details";
    });
  }
  function renderBatchResults(data) {
    const msg = $("batch-msg");
    const appliedList = $("batch-applied-list"), problemsList = $("batch-problems-list");
    const failedHeading = $("batch-failed-heading"), failedList = $("batch-failed-list");
    const applied = data.applied || [], problems = data.problems || [];
    batchLastData = data;
    batchProblems = problems;
    batchSeriesList = data.series_list || [];
    batchPlexConfigured = !!data.plex_configured;
    const actionable = problems.filter((p) => p.can_approve);
    const failed = problems.filter((p) => !p.can_approve);
    batchActionableCount = actionable.length;
    batchAppliedCount = applied.length;
    batchSetHeadingCounts(applied.length, actionable.length);
    msg.textContent = "";
    batchRenderSummary();
    // Fixed: collapsed detail only, behind the toggle.
    $("batch-applied-toggle").classList.toggle("hidden", !applied.length);
    batchSetAppliedDetails(false);
    appliedList.innerHTML = "";
    if (!applied.length) appliedList.innerHTML = "<li class='jobrow'>Nothing fixed this time.</li>";
    applied.forEach((p) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>✓ " + esc(p.title) + "</span>"
        + "<div class='meta-line'>" + esc(p.author || "(unknown author)") + " · " + esc(p.rel_path) + "</div>"
        + batchChangesHtml(p);
      appliedList.appendChild(li);
    });
    // Needs your approval: the only thing on the page that asks
    // for a tap. One short card per item — title, reason, then
    // the two big buttons right there, above any detail.
    problemsList.innerHTML = "";
    if (!actionable.length) problemsList.innerHTML = "<li class='jobrow'>Nothing needs your approval.</li>";
    problems.forEach((p) => {
      if (!p.can_approve) return;
      const li = document.createElement("li");
      li.className = "jobrow approval-card";
      li.innerHTML = "<span class='filename'>" + esc(p.title) + "</span>"
        + "<div class='meta-line'>" + esc(p.author || "(unknown author)") + " · " + esc(p.rel_path) + "</div>"
        + "<div class='banner warn'><strong>Why:</strong> " + esc(p.reason || "Unknown problem.") + "</div>"
        + batchTechDetailHtml(p)
        + "<div class='meta-line'>Approve moves and retags only this book. The other books in this folder stay where they are.</div>"
        + "<div class='row approval-actions'><button class='approve-btn' data-approve='1'>✓ Approve fix</button>"
        + "<button class='skip-btn' data-deny='1'>✕ Skip</button></div>"
        + batchChangesHtml(p);
      li.querySelector("[data-approve]").addEventListener("click", async (ev) => {
        const abtn = ev.currentTarget;
        abtn.disabled = true; abtn.textContent = "Applying…";
        const { data: rdata } = await api("/api/batch-update/approve", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ rows: [p] }) });
        if (rdata && rdata.ok && (rdata.applied || []).length) {
          batchActionableCount = Math.max(0, batchActionableCount - 1);
          batchSetHeadingCounts(batchAppliedCount, batchActionableCount);
          const idx = batchProblems.indexOf(p);
          if (idx !== -1) batchProblems.splice(idx, 1);
          batchRenderSummary();
          li.innerHTML = "<span class='filename'>✓ " + esc(p.title) + "</span>"
            + "<div class='meta-line'>Approved and applied.</div>" + batchChangesHtml(p);
        } else {
          const reason = ((rdata && rdata.skipped && rdata.skipped[0] && rdata.skipped[0].reason)
            || (rdata && rdata.error) || "unknown error");
          abtn.disabled = false; abtn.textContent = "✓ Approve fix";
          msg.textContent = "✕ Approve failed: " + reason;
        }
      });
      li.querySelector("[data-deny]").addEventListener("click", async () => {
        // Persist the skip first: a client-only removal came
        // back on the next tab open, because the saved state
        // still held the row. On failure the card stays put.
        let rdata = null;
        try {
          ({ data: rdata } = await api("/api/batch-update/skip", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ rows: [p] }) }));
        } catch (e) {
          rdata = { ok: false, error: (e && e.message) || "unknown error" };
        }
        if (!rdata || !rdata.ok) {
          msg.textContent = "✕ Skip failed: " + ((rdata && rdata.error) || "unknown error");
          return;
        }
        batchActionableCount = Math.max(0, batchActionableCount - 1);
        batchSetHeadingCounts(batchAppliedCount, batchActionableCount);
        const idx = batchProblems.indexOf(p);
        if (idx !== -1) batchProblems.splice(idx, 1);
        batchRenderSummary();
        li.remove();
      });
      batchWireTechToggle(li);
      problemsList.appendChild(li);
    });
    // Failed applies: flagged with the reason, no buttons — the
    // file was left exactly as it was.
    failedHeading.classList.toggle("hidden", !failed.length);
    $("batch-failed-count").textContent = failed.length ? " (" + failed.length + ")" : "";
    failedList.innerHTML = "";
    failed.forEach((p) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>" + esc(p.title) + "</span>"
        + "<div class='meta-line'>" + esc(p.author || "(unknown author)") + " · " + esc(p.rel_path) + "</div>"
        + "<div class='banner warn'><strong>Couldn't fix:</strong> " + esc(p.reason || "Unknown problem.") + "</div>"
        + batchTechDetailHtml(p);
      batchWireTechToggle(li);
      failedList.appendChild(li);
    });
    renderSplits(data.author_splits || [], data.author_split_note || "");
    renderSeriesList(batchSeriesList);
    updateCollectionsButton();
  }
  async function scanBatch() {
    const appliedList = $("batch-applied-list"), problemsList = $("batch-problems-list");
    appliedList.innerHTML = ""; problemsList.innerHTML = "";
    $("batch-summary").innerHTML = "";
    $("batch-failed-list").innerHTML = "";
    $("batch-failed-heading").classList.add("hidden");
    $("batch-applied-toggle").classList.add("hidden");
    batchAppliedCount = 0; batchActionableCount = 0;
    batchSetAppliedDetails(false);
    $("batch-series-list").innerHTML = "";
    $("batch-collections-list").innerHTML = "";
    batchSetHeadingCounts(0, 0);
    batchScanBtnScanning("Scanning…");
    $("batch-msg").textContent = "Scanning the Plex folder…";
    const { data } = await api("/api/batch-update/scan", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ categories: $("batch-categories").value }) });
    if (!data || !data.ok) {
      batchScanBtnIdle();
      $("batch-msg").textContent = "✕ Scan failed: " + ((data && data.error) || "unknown error");
      return;
    }
    if (data.status === "done") { batchScanBtnIdle(); renderBatchResults(data); return; }
    if (data.status === "failed") {
      batchScanBtnIdle();
      $("batch-msg").textContent = "✕ Scan failed: " + (data.error || "unknown error");
      return;
    }
    // Running (or already running — a second tap while one runs
    // never starts a second scan): poll until it finishes.
    startBatchPolling();
  }
  function updateCollectionsButton() {
    const btn = $("batch-build-collections"), msg = $("batch-collections-msg");
    if (!batchPlexConfigured) {
      btn.disabled = true;
      msg.textContent = "Set the Plex URL and token in Settings to build collections.";
    } else if (!batchSeriesList.length) {
      btn.disabled = true;
      msg.textContent = "Scan first — the series list is the preview of what will be built.";
    } else {
      btn.disabled = false;
      msg.textContent = "Builds one collection per series in the audiobook library, in reading order.";
    }
  }
  function batchChangesHtml(p) {
    let html = "";
    if (p.new_title) html += "<div class='meta-line'>Title: " + esc(p.current_title) + " → <strong>" + esc(p.new_title) + "</strong></div>";
    if (p.new_album) html += "<div class='meta-line'>Album: " + esc(p.current_album || "(none)") + " → <strong>" + esc(p.new_album) + "</strong></div>";
    if (p.new_album_sort) html += "<div class='meta-line'>Album sort: " + esc(p.current_album_sort || "(none)") + " → <strong>" + esc(p.new_album_sort) + "</strong></div>";
    if (p.new_artist || p.new_artist_sort) {
      html += "<div class='meta-line'>Author: " + esc(p.raw_author || p.author || "(none)") + " → <strong>" + esc(p.new_artist || p.raw_author || p.author || "(none)") + "</strong>";
      if (p.new_artist_sort) html += " · sort: " + esc(p.current_artist_sort || "(none)") + " → <strong>" + esc(p.new_artist_sort) + "</strong>";
      html += "</div>";
    }
    if (p.new_genre) html += "<div class='meta-line'>Genre: " + esc(p.current_genre || "(none)") + " → <strong>" + esc(p.new_genre) + "</strong></div>";
    if (p.new_folder) html += "<div class='meta-line'>Folder: " + esc(p.current_folder) + " → <strong>" + esc(p.new_folder) + "</strong></div>";
    return html;
  }
  function seriesPlainText(series) {
    const lines = [series.series];
    (series.books || []).forEach((b) => {
      lines.push((b.position ? b.position + ". " : "") + b.title + " — " + (b.author || "(unknown author)"));
    });
    return lines.join("\n");
  }
  function renderSeriesList(seriesList) {
    const wrap = $("batch-series-list");
    wrap.innerHTML = "";
    if (!seriesList.length) {
      wrap.innerHTML = "<p class='hint'>No series found in the Plex folder.</p>";
      return;
    }
    seriesList.forEach((s) => {
      const div = document.createElement("div");
      div.className = "jobrow";
      let html = "<span class='filename'>" + esc(s.series) + " (" + s.books.length + " book" + (s.books.length === 1 ? "" : "s") + ")</span>"
        + "<div class='row'><button class='secondary' data-copy-series='1' type='button'>📋 Copy list</button></div>"
        + "<ul class='clean'>";
      (s.books || []).forEach((b) => {
        html += "<li><div class='meta-line'>" + (b.position ? "<strong>" + esc(b.position) + ".</strong> " : "") + esc(b.title) + " — " + esc(b.author || "(unknown author)") + "</div></li>";
      });
      html += "</ul>";
      div.innerHTML = html;
      div.querySelector("[data-copy-series]").addEventListener("click", async (ev) => {
        await copyText(seriesPlainText(s), null);
        flashCopied(ev.currentTarget);
      });
      wrap.appendChild(div);
    });
  }
  function renderSplits(splits, note) {
    const list = $("batch-splits-list");
    list.innerHTML = "";
    if (!splits.length) {
      list.innerHTML = "<li class='jobrow'>No author splits — every author appears in one form.</li>";
      return;
    }
    if (note) {
      const banner = document.createElement("li");
      banner.innerHTML = "<div class='banner warn'>" + esc(note) + "</div>";
      list.appendChild(banner);
    }
    splits.forEach((s) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>" + esc(s.canonical) + "</span>"
        + "<div class='meta-line'>Appeared as: " + s.forms.map((f) => esc(f)).join(" · ") + " — fixed to “" + esc(s.canonical) + "”.</div>";
      list.appendChild(li);
    });
  }
  async function buildCollections() {
    const btn = $("batch-build-collections"), msg = $("batch-collections-msg");
    const list = $("batch-collections-list");
    btn.disabled = true; btn.textContent = "Building…";
    msg.textContent = "Building collections in Plex…";
    list.innerHTML = "";
    const { data } = await api("/api/batch-update/collections", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ series_list: batchSeriesList }) });
    btn.disabled = false; btn.textContent = "📚 Build collections in Plex";
    if (!data || !data.ok) {
      msg.textContent = "✕ Collections failed: " + ((data && data.error) || "unknown error");
      updateCollectionsButton();
      return;
    }
    const results = data.results || [];
    const made = results.filter((r) => r.status === "created").length;
    const updated = results.filter((r) => r.status === "updated").length;
    msg.textContent = results.length + " series · " + made + " created · " + updated + " updated"
      + (data.section ? " · in “" + data.section.title + "”" : "");
    if (!results.length) list.innerHTML = "<li class='jobrow'>No series to build.</li>";
    results.forEach((r) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      let line = "<span class='filename'>" + esc(r.series) + "</span><div class='meta-line'>";
      if (r.status === "created") line += "✓ Created with " + r.added + " book(s).";
      else if (r.status === "updated") line += "✓ Updated — " + r.added + " book(s) added.";
      else if (r.status === "skipped") line += "Skipped — " + esc(r.reason || "");
      else line += "✕ Failed — " + esc(r.reason || "unknown error");
      if (r.missing && r.missing.length) line += " Not in Plex yet: " + r.missing.map((m) => esc(m)).join(", ") + ".";
      line += "</div>";
      li.innerHTML = line;
      list.appendChild(li);
    });
    updateCollectionsButton();
  }
  $("batch-scan").addEventListener("click", scanBatch);
  $("batch-applied-toggle").addEventListener("click", () => {
    batchSetAppliedDetails(!batchAppliedDetailsOpen);
  });
  $("batch-build-collections").addEventListener("click", buildCollections);
  $("batch-save-categories").addEventListener("click", async () => {
    const msg = $("batch-msg");
    const { data } = await api("/api/settings", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ categories: $("batch-categories").value }) });
    msg.textContent = (data && data.ok) ? "✓ Categories saved." : "✕ Save failed: " + ((data && data.error) || "unknown error");
  });

  /* --- Cleanup tab --- */
  function fmtBytes(n) {
    n = Number(n || 0);
    if (n >= 1e9) return (n / 1e9).toFixed(2) + " GB";
    if (n >= 1e6) return (n / 1e6).toFixed(1) + " MB";
    if (n >= 1e3) return (n / 1e3).toFixed(0) + " KB";
    return n + " B";
  }
  let cleanupData = null;
  async function loadCleanup() {
    const showKept = $("cleanup-show-kept").checked;
    const { data } = await api("/api/cleanup?show_kept=" + (showKept ? "1" : "0"));
    const safeList = $("cleanup-safe-list"), reviewList = $("cleanup-review-list"),
      keptList = $("cleanup-kept-list");
    if (!data || !data.ok) {
      $("cleanup-msg").textContent = "✕ Could not load cleanup: " + ((data && data.error) || "unknown error");
      return;
    }
    cleanupData = data;
    $("cleanup-total").textContent = fmtBytes(data.total_reclaimable_bytes)
      + " across " + data.total_reclaimable_count + " book(s)"
      + " · Processed folder: " + (data.processed_dir || "(not set)");
    $("cleanup-msg").textContent = "";
    safeList.innerHTML = "";
    if (!data.safe.length) safeList.innerHTML = "<li class='jobrow'>Nothing safe to delete right now.</li>";
    data.safe.forEach((item) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>" + esc(item.title) + "</span>"
        + (item.author ? " <span class='meta-line'>by " + esc(item.author) + "</span>" : "")
        + " <span class='badge done'>SAFE</span>"
        + "<div class='meta-line'><strong>" + fmtBytes(item.processed_size) + "</strong> · "
        + (item.files || []).length + " source file(s) · "
        + "completed: " + (item.output_duration ? fmtDur(item.output_duration) : "?")
        + " (diff " + (item.diff_pct == null ? "?" : item.diff_pct + "%") + ") · "
        + "job " + esc(item.job_date || "") + "</div>"
        + "<div class='meta-line'>Processed: " + esc(item.processed_path) + "</div>"
        + "<div class='meta-line'>Finished: " + esc(item.output_path) + "</div>"
        + "<div class='row'><button class='secondary' data-keep='1'>✕ Keep</button></div>";
      li.querySelector("[data-keep]").addEventListener("click", async () => {
        await api("/api/cleanup/keep", { method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({ processed_path: item.processed_path, keep: true }) });
        loadCleanup();
      });
      safeList.appendChild(li);
    });
    reviewList.innerHTML = "";
    if (!data.needs_review.length) reviewList.innerHTML = "<li class='jobrow'>Nothing waiting for review.</li>";
    data.needs_review.forEach((item) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>" + esc(item.title) + "</span>"
        + (item.author ? " <span class='meta-line'>by " + esc(item.author) + "</span>" : "")
        + " <span class='badge low'>NOT SAFE</span>"
        + "<div class='meta-line'><strong>" + fmtBytes(item.processed_size) + "</strong> · "
        + (item.files || []).length + " source file(s)</div>"
        + "<div class='meta-line'>Processed: " + esc(item.processed_path) + "</div>"
        + "<div class='banner warn'><strong>Why not safe:</strong><ul>"
        + (item.reasons || ["Unknown reason"]).map((r) => "<li>" + esc(r) + "</li>").join("") + "</ul></div>";
      reviewList.appendChild(li);
    });
    keptList.innerHTML = "";
    const kept = data.kept || [];
    if (!showKept) keptList.innerHTML = "<li class='jobrow'>Tick “Show kept items” above to see them.</li>";
    else if (!kept.length) keptList.innerHTML = "<li class='jobrow'>No kept items.</li>";
    kept.forEach((item) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>" + esc(item.title) + "</span>"
        + " <span class='meta-line'>" + fmtBytes(item.processed_size) + " · kept</span>"
        + "<div class='row'><button class='secondary' data-unkeep='1'>↩ Un-keep</button></div>";
      li.querySelector("[data-unkeep]").addEventListener("click", async () => {
        await api("/api/cleanup/keep", { method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({ processed_path: item.processed_path, keep: false }) });
        loadCleanup();
      });
      keptList.appendChild(li);
    });
    const delBtn = $("cleanup-delete");
    delBtn.disabled = !data.safe.length;
    delBtn.textContent = data.safe.length
      ? "🗑 Delete " + data.safe.length + " safe item(s) (" + fmtBytes(data.total_reclaimable_bytes) + ")"
      : "🗑 Delete safe items";
  }
  $("cleanup-refresh").addEventListener("click", loadCleanup);
  $("cleanup-show-kept").addEventListener("change", loadCleanup);
  $("cleanup-delete").addEventListener("click", () => {
    if (!cleanupData || !cleanupData.safe.length) return;
    const total = fmtBytes(cleanupData.total_reclaimable_bytes);
    $("delete-summary").innerHTML = "Delete <strong>" + cleanupData.safe.length
      + " book(s)</strong>, freeing <strong>" + total + "</strong>. "
      + "Only the listed source files — finished .m4b files stay in Plex.";
    const list = $("delete-list");
    list.innerHTML = "";
    cleanupData.safe.forEach((item) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      li.innerHTML = "<span class='filename'>" + esc(item.title) + "</span>"
        + " <span class='meta-line'>" + fmtBytes(item.processed_size) + " · " + esc(item.processed_path) + "</span>";
      list.appendChild(li);
    });
    $("delete-modal").classList.remove("hidden");
  });
  $("delete-cancel").addEventListener("click", () => $("delete-modal").classList.add("hidden"));
  $("delete-confirm").addEventListener("click", async () => {
    const paths = (cleanupData.safe || []).map((i) => i.processed_path);
    $("delete-confirm").disabled = true;
    const { data } = await api("/api/cleanup/delete", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ processed_paths: paths }) });
    $("delete-confirm").disabled = false;
    $("delete-modal").classList.add("hidden");
    if (data && data.ok) {
      $("cleanup-msg").textContent = "✓ Deleted " + (data.deleted || []).length
        + " item(s), freed " + fmtBytes(data.freed_bytes) + ".";
    } else {
      $("cleanup-msg").textContent = "✕ Delete stopped: " + ((data && data.error) || "unknown error")
        + ((data && data.deleted && data.deleted.length) ? " (" + data.deleted.length + " item(s) were already deleted before it stopped.)" : "");
    }
    loadCleanup();
  });

  /* --- Jobs list --- */
  async function loadJobs() {
    const { data } = await api("/api/jobs");
    const list = $("jobs-list");
    if (!data || !data.ok) { list.innerHTML = "<li class='jobrow'>Could not load jobs.</li>"; return; }
    list.innerHTML = "";
    if (!data.jobs.length) list.innerHTML = "<li class='jobrow'>No jobs yet.</li>";
    data.jobs.forEach((j) => {
      const li = document.createElement("li");
      li.className = "jobrow";
      const title = (j.metadata && j.metadata.title) || j.folder;
      li.innerHTML = "<span class='filename'>" + esc(title) + "</span> "
        + "<span class='badge " + esc(j.status) + "'>" + esc(j.status.toUpperCase()) + "</span>"
        + (["queued", "building", "done", "failed", "cancelled"].includes(j.status) ? progressBar(j.progress_pct, stageText(j)) : "")
        + "<div class='meta-line'>" + esc(cardMeta(j)) + "</div>"
        + (j.status === "failed" && j.error ? "<div class='banner error'><strong>⛔ FAILED:</strong> " + esc(j.error) + "</div>" : "")
        + (j.paused ? pauseBanner() : "")
        + (j.status === "queued" && j.wait_reason ? waitBanner(j) : "")
        + (j.originals_warning ? "<div class='banner warn'><strong>⚠ Done with a warning:</strong> " + esc(j.originals_warning) + "</div>" : "")
        + (j.status === "cancelled" && j.cancelled_reason ? "<div class='meta-line'>✕ Cancelled: " + esc(j.cancelled_reason) + "</div>" : "")
        + (j.status === "needs_health_review" && j.health ? "<div class='banner warn'><strong>🔍 Held for health review:</strong> expected "
          + esc(j.health.expected_total || "?") + ", got " + esc(j.health.actual_total || "?")
          + (j.health.missing ? " — " + esc(j.health.missing) + " missing" : "")
          + ".</div>" : "")
        + (j.status === "rejected" ? "<div class='meta-line'>🗑 Rejected — held file deleted.</div>" : "")
        + "<div class='row'><button class='secondary'>Open</button>"
        + "<a href='/logs/" + j.id + "/text' target='_blank'><button class='secondary' type='button'>📄 Plain-text log</button></a>"
        + (j.status === "building"
            ? "<button class='danger' data-cancel='1'>✕ Cancel</button>"
            : j.status === "needs_health_review"
              ? "<button data-review='1'>🩺 Open in Health check</button>"
              : "<button class='danger' data-clear='1'>✕ Clear</button>") + "</div>";
      li.querySelector("button.secondary").addEventListener("click", () => { currentJob = j; showTab("job"); renderJob(); });
      const reviewBtn = li.querySelector("[data-review]");
      if (reviewBtn) reviewBtn.addEventListener("click", () => showTab("review", j.id));
      const cancelBtn = li.querySelector("[data-cancel]");
      if (cancelBtn) cancelBtn.addEventListener("click", async () => {
        await api("/api/queue/" + j.id + "/cancel", { method: "POST" });
        loadJobs(); loadQueue(); loadHealth();
      });
      const clearBtn = li.querySelector("[data-clear]");
      if (clearBtn) clearBtn.addEventListener("click", async () => {
        await api("/api/queue/" + j.id, { method: "DELETE" });
        loadJobs(); loadQueue(); loadHealth();
      });
      list.appendChild(li);
    });
  }
  $("jobs-refresh").addEventListener("click", loadJobs);
  $("jobs-clear-finished").addEventListener("click", async () => {
    await api("/api/queue/clear", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ which: "finished" }) });
    loadJobs(); loadQueue(); loadHealth();
  });

  /* --- Logs view --- */
  async function loadLogList() {
    const { data } = await api("/api/jobs");
    const sel = $("log-job-select");
    sel.innerHTML = "<option value='app'>🌐 Global log (app.log)</option>";
    (data && data.jobs || []).forEach((j) => {
      const opt = document.createElement("option");
      opt.value = j.id;
      opt.textContent = j.id + " — " + ((j.metadata && j.metadata.title) || j.folder) + " [" + j.status + "]";
      sel.appendChild(opt);
    });
  }
  async function loadLogView() {
    const level = $("log-level").value, q = $("log-search").value.trim();
    let url;
    if (logJobId === "app") url = "/api/logs/app?format=text";
    else url = "/api/jobs/" + logJobId + "/log?format=text";
    const res = await fetch(url);
    let text = await res.text();
    const lines = text.split("\n");
    const filtered = lines.filter((ln) => {
      if (level && ln.indexOf(" " + level + " ") === -1 && ln.indexOf("| " + level + " |") === -1 && ln.indexOf(level) === -1 && level !== "") {
        if (ln.indexOf("===") === 0 || ln.indexOf("Job id:") === 0) return true;
        return false;
      }
      if (q && ln.toLowerCase().indexOf(q.toLowerCase()) === -1) return false;
      return true;
    });
    $("log-view").textContent = filtered.join("\n") || "(no log lines match)";
    $("text-log-link").href = logJobId === "app" ? "/logs/app/text" : "/logs/" + logJobId + "/text";
  }
  $("log-load").addEventListener("click", () => { logJobId = $("log-job-select").value; loadLogView(); });
  $("log-level").addEventListener("change", loadLogView);
  $("log-search").addEventListener("input", loadLogView);
  $("copy-log").addEventListener("click", async (e) => {
    const url = logJobId === "app" ? "/api/logs/app?format=pasteable" : "/api/jobs/" + logJobId + "/log?format=pasteable";
    await copyText(await (await fetch(url)).text(), $("copy-msg"));
    flashCopied(e.currentTarget);
  });
  $("copy-last-error").addEventListener("click", async (e) => {
    const url = logJobId === "app" ? "/api/logs/app?format=last-error" : "/api/jobs/" + logJobId + "/log?format=last-error";
    await copyText(await (await fetch(url)).text(), $("copy-msg"));
    flashCopied(e.currentTarget);
  });
  $("download-log").addEventListener("click", () => {
    window.location = logJobId === "app" ? "/api/logs/app?download=1" : "/api/jobs/" + logJobId + "/log?download=1";
  });

  /* --- Settings --- */
  async function loadSettings() {
    const { data } = await api("/api/settings");
    if (!data) return;
    mountedRoot = data.mounted_root || "";
    const mountsEl = $("mounts-list");
    if (mountsEl) {
      const mounts = data.mounts || [];
      mountsEl.innerHTML = mounts.length
        ? mounts.map((m) => esc(m.label) + ": <code>" + esc(m.path) + "</code>"
            + (m.exists ? (m.writable ? " ✓ readable + writable" : " ✓ readable, not writable")
                        : " ✕ not found — check the mount")
            + (m.source ? " (" + esc(m.source) + ")" : "")).join("<br>")
        : "No mounts reported — the app may not be running in Docker.";
    }
    $("s-inbox").value = data.inbox_dir || ""; $("s-output").value = data.output_dir || "";
    $("s-processed").value = data.processed_dir || "";
    $("s-review").value = data.review_dir || "";
    $("s-temp").value = data.temp_dir || ""; $("s-bitrate").value = data.bitrate || "96k";
    $("s-audnexus").value = data.audnexus_url || ""; $("s-keep").value = data.keep_originals || "processed";
    $("s-tz").value = data.timezone || "UTC";
    appTz = data.timezone || "UTC";
    $("s-backoff").checked = data.backoff_enabled !== false;
    const numOr = (v, dflt) => (v === null || v === undefined || v === "" ? dflt : v);
    $("s-load-threshold").value = numOr(data.load_threshold_pct, 70);
    $("s-quiet-grace").value = numOr(data.quiet_grace_seconds, 120);
    $("s-backoff-check").value = numOr(data.backoff_check_seconds, 30);
    $("s-plex-url").value = data.plex_url || "";
    $("s-plex-token").value = data.plex_token || "";
    $("s-run-start").value = data.run_start || "";
    $("s-run-end").value = data.run_end || "";
    $("cur-inbox").textContent = data.inbox_dir || "(not set)";
    $("cur-output").textContent = data.output_dir || "(not set)";
    fillSuggestions($("suggest-inbox"), $("s-inbox"));
    fillSuggestions($("suggest-output"), $("s-output"));
    fillSuggestions($("suggest-processed"), $("s-processed"));
    fillSuggestions($("suggest-review"), $("s-review"));
    fillTzChips($("suggest-tz"), $("s-tz"));
  }
  $("save-settings").addEventListener("click", async () => {
    const intOr = (v, dflt) => { const n = parseInt(v, 10); return Number.isFinite(n) ? n : dflt; };
    const { data } = await api("/api/settings", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ inbox_dir: $("s-inbox").value, output_dir: $("s-output").value, processed_dir: $("s-processed").value, review_dir: $("s-review").value, temp_dir: $("s-temp").value, bitrate: $("s-bitrate").value, audnexus_url: $("s-audnexus").value, timezone: $("s-tz").value.trim() || "UTC", keep_originals: $("s-keep").value, create_output: $("s-create-output").checked,
        backoff_enabled: $("s-backoff").checked,
        load_threshold_pct: intOr($("s-load-threshold").value, 70),
        quiet_grace_seconds: intOr($("s-quiet-grace").value, 120),
        backoff_check_seconds: intOr($("s-backoff-check").value, 30),
        plex_url: $("s-plex-url").value, plex_token: $("s-plex-token").value,
        run_start: $("s-run-start").value, run_end: $("s-run-end").value }) });
    if (data && data.ok) {
      $("settings-msg").textContent = "✓ Saved." + ((data.startup_errors || []).length ? " Startup errors remain — see the banner." : "");
      loadSettings();
    } else {
      const errs = (data && data.errors) || [{ message: (data && data.error) || "unknown error" }];
      $("settings-msg").textContent = "✕ Not saved: " + errs.map((e) => e.message).join(" ");
    }
    loadHealth();
  });
  $("plex-test").addEventListener("click", async () => {
    const msg = $("plex-test-msg");
    msg.textContent = "Testing…";
    const { data } = await api("/api/settings/plex-test", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ plex_url: $("s-plex-url").value, plex_token: $("s-plex-token").value }) });
    if (data && data.ok) {
      msg.textContent = "✓ Connected: " + data.sessions + " playing, " + data.transcodes + " transcoding"
        + (data.busy ? " — backing off." : " — quiet.");
    } else {
      msg.textContent = "✕ " + ((data && data.error) || "connection failed");
    }
  });

  loadHealth(); loadBrowse(); startQueuePolling();
})();
