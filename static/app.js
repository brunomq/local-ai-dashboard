/* Local AI Dashboard — front-end controller.
   Talks to /api/status and /api/<id>/<start|stop>; keeps the DOM in sync. */
(() => {
  "use strict";

  const POLL_SECONDS = Math.max(2, Number(document.body.dataset.poll) || 5);

  const STATE_LABEL = {
    ready: "Ready",
    starting: "Starting",
    loading: "Loading",
    stopping: "Stopping",
    unhealthy: "Unhealthy",
    failed: "Failed",
    unknown: "Unknown",
    stopped: "Stopped",
  };

  const REASON_TEXT = {
    ready: "",
    stopped: "",
    starting: "starting up…",
    loading: "loading model…",
    stopping: "stopping…",
    external: "running outside the dashboard — view only",
    "sibling-external": "another group member runs outside the dashboard",
    "sibling-unknown": "another group member has unknown ownership",
    "identity-none": "shared endpoint reports no matching model",
    "identity-ambiguous": "shared endpoint reports ambiguous models",
    "identity-malformed": "shared endpoint response was malformed",
    "identity-unavailable": "shared endpoint did not answer /v1/models",
    "identity-mismatch": "shared endpoint reports another model",
    "startup-timeout": "startup is taking longer than expected",
    "process-unverified": "process could not be verified — view only",
    "ownership-unknown": "ownership could not be verified",
    "path-missing": "configured folder is missing",
    "command-missing": "configured command was not found",
    "group-busy": "group is busy",
    "endpoint-busy": "endpoint is already in use",
    "read-only": "example mode is read-only",
    "spawn-failed": "launch failed",
    "terminate-failed": "process did not exit",
    "port-still-open": "endpoint still answers",
    "check-timeout": "readiness check timed out",
    "check-failed": "readiness check failed",
    "not-listening": "process is alive but not listening",
    "unowned-listener": "listener could not be tied to a managed process",
    "switch": "switch available — stops the active model first",
    "busy": "another action is in progress",
    "configuration-changed": "launch command or cwd changed — restore it or use guarded cleanup",
    "pending-record-unreadable": "launch state file is unreadable — group held",
    "state-record-unreadable": "ownership state file is unreadable — view only",
    "startup-timeout": "startup is taking longer than expected",
    "launcher-exited-unverified": "launcher exited before its child was verified — group held",
    "ownership-save-failed": "ownership record could not be saved — group held",
    "pending-save-failed": "launch record could not be updated — group held",
    "pending-launch-unverified": "unfinished launch needs operator review",
    "pending-record-damaged": "launch state file is damaged — group held",
    "state-record-damaged": "ownership state file is damaged — view only",
    "state-cleanup-failed": "state cleanup failed — group held",
    "pending-cleanup-failed": "launch cleanup failed — group held",
    "launch-record-mismatch": "launch state does not match ownership — group held",
    "launch-intent-save-failed": "could not save launch intent",
    "launch-deadline-save-failed": "could not save launch deadline",
    "spawn-uncertain": "launch outcome is uncertain — group held",
    "reservation-superseded": "launch was superseded",
    "sibling-unverified-launch": "another group member has an unverified launch",
    "script-missing": "configured script was not found",
  };

  function reasonText(svc) {
    const reason = String(svc.reason || "");
    if (!reason) return "";
    if (REASON_TEXT[reason] !== undefined) return REASON_TEXT[reason];
    if (reason.startsWith("http-")) return `readiness returned HTTP ${reason.slice(5)}`;
    if (reason.startsWith("exit-code-")) return `process exited with code ${reason.slice(10)}`;
    return reason.replace(/[-_]/g, " ");
  }

  /* Generic card glyphs — deliberately NOT per-service: the hash of the
     service id picks one deterministically, so any services.yaml works
     without code changes and no service gets its own logo. */
  const GLYPHS = [
    '<rect x="4" y="3.5" width="16" height="6" rx="1.6"/><rect x="4" y="14.5" width="16" height="6" rx="1.6"/><path d="M8 6.5h.01M8 17.5h.01"/>',
    '<rect x="7" y="7" width="10" height="10" rx="1.6"/><path d="M10 2v3M14 2v3M10 19v3M14 19v3M2 10h3M2 14h3M19 10h3M19 14h3"/>',
    '<path d="M3.5 12h2.6l1.8-5.5 2.8 11 2.5-8.5 1.5 3h5.8"/>',
    '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m5 18.5 5-5 3.5 3.5 2.5-2.5 3 3"/>',
    '<path d="M20.5 11.5a7.5 7.5 0 0 1-7.5 7.5c-1.4 0-2.8-.4-3.9-1.1l-4.6 1.6 1.4-3.6a7.5 7.5 0 1 1 14.6-4.4Z"/><path d="M9 11.5h.01M12.5 11.5h.01M16 11.5h.01"/>',
  ];

  const START_ICON =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8.5 5.6v12.8L19 12 8.5 5.6Z" fill="currentColor"/></svg>';
  const STOP_ICON =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="1.6" fill="currentColor"/></svg>';
  const OPEN_ICON =
    '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 4h6v6"/><path d="M20 4 11.5 12.5"/><path d="M19 14.5V19a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h4.5"/></svg>';

  const $ = (id) => document.getElementById(id);

  const els = {
    grid: $("services"),
    empty: $("empty"),
    emptyTitle: $("empty-title"),
    emptySub: $("empty-sub"),
    countUp: $("count-up"),
    countTotal: $("count-total"),
    chipAll: $("chip-all"),
    chipOn: $("chip-on"),
    chipOff: $("chip-off"),
    lede: $("lede"),
    greeting: $("greeting"),
    search: $("search"),
    refresh: $("refresh"),
    banner: $("banner"),
    bannerText: $("banner-text"),
    bannerRetry: $("banner-retry"),
    live: $("live"),
    liveText: $("live-text"),
    pollLabel: $("poll-label"),
    toast: $("toast"),
  };

  const state = {
    services: [],
    filter: "all",
    query: "",
    online: true,
    loaded: false,
    lastChecked: 0,
    pending: new Map(),
  };

  let inFlight = false;
  let streamLive = false;
  let toastTimer = 0;

  /* ---------- helpers ---------------------------------------------------- */

  function hashId(id) {
    let hash = 0;
    const text = String(id || "");
    for (let i = 0; i < text.length; i += 1) {
      hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
    }
    return hash;
  }

  function iconFor(id) {
    const glyph = GLYPHS[hashId(id) % GLYPHS.length];
    return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${glyph}</svg>`;
  }

  function portOf(url) {
    try {
      return new URL(url, location.origin).port || "";
    } catch {
      return "";
    }
  }

  function safeUrl(url) {
    return /^https?:\/\//i.test(String(url || "")) ? url : "";
  }

  function selectorFor(id) {
    const escaped =
      window.CSS && CSS.escape
        ? CSS.escape(id)
        : String(id).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
    return `.card[data-id="${escaped}"]`;
  }

  function greetingText() {
    const hour = new Date().getHours();
    if (hour >= 5 && hour < 12) return "Good morning";
    if (hour >= 12 && hour < 18) return "Good afternoon";
    if (hour >= 18 && hour < 22) return "Good evening";
    return "Good night";
  }

  function plural(n, word) {
    return `${n} ${word}${n === 1 ? "" : "s"}`;
  }

  function relativeTime(ms) {
    const seconds = Math.max(0, Math.round(ms / 1000));
    if (seconds < 2) return "just now";
    if (seconds < 60) return `${seconds}s ago`;
    const minutes = Math.round(seconds / 60);
    return `${minutes}m ago`;
  }

  /* ---------- cards ------------------------------------------------------ */

  function createCard(svc, index) {
    const card = document.createElement("article");
    card.className = "card";
    card.dataset.id = svc.id;
    card.style.setProperty("--i", String(index));
    card.innerHTML = `
      <div class="card-head">
        <span class="glyph" aria-hidden="true">${iconFor(svc.id)}</span>
        <span class="badge"><span class="badge-dot" aria-hidden="true"></span><span class="badge-text"></span></span>
      </div>
      <h2 class="card-name"></h2>
      <p class="group-note" hidden></p>
      <p class="state-note" hidden></p>
      <p class="endpoint">
        <span class="port"></span>
        <span class="url"></span>
      </p>
      <div class="card-actions">
        <button class="btn btn-toggle" type="button"></button>
        <a class="btn btn-open" target="_blank" rel="noopener">Open ${OPEN_ICON}</a>
      </div>`;
    return card;
  }

  function updateCard(card, svc) {
    const id = svc.id;
    const stateName = svc.state || (svc.running ? "ready" : "stopped");
    const running = Boolean(svc.running);
    let pending = state.pending.get(id);

    if (pending) {
      const settled =
        (pending.action === "start" &&
          (stateName === "ready" ||
            stateName === "failed" ||
            stateName === "stopped" ||
            stateName === "unknown" ||
            svc.reason === "startup-timeout")) ||
        (pending.action === "stop" &&
          (stateName === "stopped" || stateName === "failed"));
      if (settled) {
        state.pending.delete(id);
        pending = null;
      }
    }

    card.dataset.running = String(running);
    card.dataset.state = stateName;
    card.dataset.ownership = svc.ownership || "unknown";
    card.querySelector(".card-name").textContent = svc.name || id;
    card.querySelector(".badge-text").textContent = STATE_LABEL[stateName] || stateName;

    const note = card.querySelector(".group-note");
    if (svc.group) {
      note.hidden = false;
      note.textContent = `${String(svc.group).toUpperCase()} · one model at a time`;
      note.title = "Starting this stops the other members of its group to free the GPU.";
    } else {
      note.hidden = true;
      note.textContent = "";
    }

    const stateNote = card.querySelector(".state-note");
    const hint = reasonText(svc);
    const showNote =
      Boolean(hint) &&
      (stateName === "ready"
        ? svc.ownership === "external"
        : stateName !== "stopped" || !svc.can_start || svc.ownership === "external");
    if (showNote) {
      stateNote.hidden = false;
      stateNote.textContent = hint;
      stateNote.title = svc.reason || "";
    } else {
      stateNote.hidden = true;
      stateNote.textContent = "";
      stateNote.title = "";
    }

    const port = portOf(svc.web_url);
    const portEl = card.querySelector(".port");
    portEl.textContent = port ? `:${port}` : "";
    portEl.hidden = !port;

    const urlEl = card.querySelector(".url");
    urlEl.textContent = svc.web_url || "no web address";
    urlEl.title = svc.web_url || "";

    const toggle = card.querySelector(".btn-toggle");
    if (pending) {
      card.classList.add("is-busy");
      toggle.disabled = true;
      toggle.dataset.act = pending.action;
      toggle.innerHTML = `<span class="spinner" aria-hidden="true"></span>${
        pending.action === "start" ? "Starting…" : "Stopping…"
      }`;
      toggle.title = pending.action === "start" ? "Waiting for the service to become ready" : "Waiting for the service to stop";
    } else {
      card.classList.remove("is-busy");
      const canStop = Boolean(svc.can_stop) && state.online;
      const canStart = Boolean(svc.can_start) && state.online;
      if (canStop) {
        toggle.disabled = false;
        toggle.dataset.act = "stop";
        toggle.innerHTML = `${STOP_ICON}<span>Stop</span>`;
        toggle.title = "Stop this verified service";
      } else if (canStart) {
        toggle.disabled = false;
        toggle.dataset.act = "start";
        toggle.innerHTML = `${START_ICON}<span>Start</span>`;
        toggle.title =
          svc.reason === "switch"
            ? "Switch to this model (stops the active group member first)"
            : "Start this service";
      } else {
        toggle.disabled = true;
        toggle.dataset.act = running ? "stop" : "start";
        toggle.innerHTML = running
          ? `${STOP_ICON}<span>Stop</span>`
          : `${START_ICON}<span>Start</span>`;
        toggle.title = hint || STATE_LABEL[stateName] || "Unavailable";
      }
    }

    const open = card.querySelector(".btn-open");
    const url = safeUrl(svc.web_url);
    const canOpen = Boolean(url) && stateName === "ready";
    open.href = url || "#";
    open.setAttribute("aria-disabled", String(!canOpen));
    open.tabIndex = canOpen ? 0 : -1;
    open.title = canOpen ? `Open ${svc.name}` : "Open becomes available when the service is ready";
  }

  function ingest(services) {
    if (!state.loaded) els.grid.replaceChildren();

    const seen = new Set();
    services.forEach((svc, index) => {
      seen.add(svc.id);
      let card = els.grid.querySelector(selectorFor(svc.id));
      if (!card) {
        card = createCard(svc, index);
        els.grid.appendChild(card);
      }
      updateCard(card, svc);
    });

    els.grid.querySelectorAll(".card[data-id]").forEach((card) => {
      if (!seen.has(card.dataset.id)) card.remove();
    });

    state.services = services;
    state.loaded = true;
    els.grid.setAttribute("aria-busy", "false");

    applyFilters();
    updateSummary();
  }

  /* ---------- filters / summary ----------------------------------------- */

  function matches(svc) {
    if (state.filter === "on" && !svc.running) return false;
    if (state.filter === "off" && svc.running) return false;

    const query = state.query.trim().toLowerCase();
    if (!query) return true;

    const port = portOf(svc.web_url);
    return [svc.name, svc.id, svc.web_url, port].some((value) =>
      String(value || "").toLowerCase().includes(query)
    );
  }

  function applyFilters() {
    let visible = 0;

    state.services.forEach((svc) => {
      const card = els.grid.querySelector(selectorFor(svc.id));
      if (!card) return;
      const show = matches(svc);
      card.classList.toggle("is-hidden", !show);
      if (show) visible += 1;
    });

    const isEmpty = state.loaded && visible === 0;
    els.empty.hidden = !isEmpty;

    if (isEmpty) {
      if (!state.services.length) {
        els.emptyTitle.textContent = "No services configured";
        els.emptySub.textContent =
          "Add entries to services.yaml, then restart the dashboard.";
      } else if (state.query.trim()) {
        els.emptyTitle.textContent = "No matches";
        els.emptySub.textContent = `Nothing named “${state.query.trim()}” is on the shelf.`;
      } else if (state.filter === "on") {
        els.emptyTitle.textContent = "Everyone is resting";
        els.emptySub.textContent = "No services are running right now.";
      } else if (state.filter === "off") {
        els.emptyTitle.textContent = "All awake";
        els.emptySub.textContent = "Every service is already running.";
      } else {
        els.emptyTitle.textContent = "Nothing here yet";
        els.emptySub.textContent = "No services match this filter.";
      }
    }
  }

  function updateSummary() {
    const total = state.services.length;
    const up = state.services.filter((svc) => svc.running).length;
    const down = total - up;

    els.countUp.textContent = String(up);
    els.countTotal.textContent = String(total);
    els.chipAll.textContent = String(total);
    els.chipOn.textContent = String(up);
    els.chipOff.textContent = String(down);

    if (!state.loaded) {
      els.lede.textContent = "Connecting to services…";
    } else if (!state.online) {
      els.lede.textContent = "Lost touch with the dashboard — retrying in a moment.";
    } else if (total === 0) {
      els.lede.textContent = "No services configured yet.";
    } else if (up === total) {
      els.lede.textContent = "Everyone is awake and listening.";
    } else if (up === 0) {
      els.lede.textContent = "All quiet — wake someone when you're ready.";
    } else {
      els.lede.textContent = `${up} awake · ${plural(down, "service")} resting.`;
    }
  }

  /* ---------- connection state ------------------------------------------ */

  function setOnline(online) {
    state.online = online;
    els.banner.hidden = online;
    els.grid.classList.toggle("is-stale", !online);
    els.live.classList.toggle("is-offline", !online);

    if (online) {
      updateLive();
    } else {
      els.liveText.textContent = `Offline · retrying every ${POLL_SECONDS}s`;
      els.bannerText.textContent = `Can't reach the dashboard. Retrying every ${POLL_SECONDS}s…`;
      document.querySelectorAll(".btn-toggle").forEach((button) => {
        button.disabled = true;
      });
      updateSummary();
    }
  }

  function updateLive() {
    if (!state.online) return;
    if (!state.lastChecked) {
      els.liveText.textContent = "Connecting…";
      return;
    }
    els.liveText.textContent = `Live · checked ${relativeTime(Date.now() - state.lastChecked)}`;
  }

  /* ---------- toasts ----------------------------------------------------- */

  function showToast(kind, title, message) {
    window.clearTimeout(toastTimer);

    els.toast.dataset.kind = kind;
    els.toast.replaceChildren();

    const icon = document.createElement("span");
    icon.className = "toast-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = kind === "ok" ? "✓" : kind === "error" ? "!" : "i";

    const body = document.createElement("span");
    const strong = document.createElement("strong");
    strong.textContent = title;
    body.append(strong);
    if (message) body.append(document.createTextNode(` — ${message}`));

    els.toast.append(icon, body);
    els.toast.classList.add("is-visible");

    toastTimer = window.setTimeout(
      () => els.toast.classList.remove("is-visible"),
      kind === "error" ? 6000 : 3800
    );
  }

  /* ---------- actions ---------------------------------------------------- */

  function clearPending(ids) {
    ids.forEach((pendingId) => {
      state.pending.delete(pendingId);
      const item = state.services.find((svc) => svc.id === pendingId);
      const el = els.grid.querySelector(selectorFor(pendingId));
      if (item && el) updateCard(el, item);
    });
  }

  async function runAction(card, action) {
    const id = card.dataset.id;
    if (state.pending.has(id) || !state.online) return;

    const svc = state.services.find((item) => item.id === id);
    if (!svc) return;
    const name = svc.name || id;
    let affected = [id];

    // Exclusive group: warn before the guard stops a sibling that is already running.
    if (action === "start" && svc.group) {
      const conflicts = state.services.filter(
        (item) => item.id !== id && item.group === svc.group && item.running
      );
      if (conflicts.length) {
        const names = conflicts.map((item) => item.name || item.id).join(", ");
        const go = window.confirm(
          `${name} needs the GPU to itself.\n\nStarting it will stop: ${names}.\n\nContinue?`
        );
        if (!go) return;
        affected = [id, ...conflicts.map((item) => item.id)];
        conflicts.forEach((item) => state.pending.set(item.id, { action: "stop" }));
        conflicts.forEach((item) => {
          const sibCard = els.grid.querySelector(selectorFor(item.id));
          if (sibCard) updateCard(sibCard, item);
        });
      }
    }

    state.pending.set(id, { action });
    updateCard(card, svc);

    try {
      const res = await fetch(
        `/api/${encodeURIComponent(id)}/${action}`,
        { method: "POST", headers: { Accept: "application/json" } }
      );

      let data = {};
      try {
        data = await res.json();
      } catch {
        /* non-JSON error page */
      }

      if (!res.ok || data.ok === false) {
        // Clear pending indicators for every card affected by this action.
        clearPending(affected);
        const message =
          data.msg ||
          (res.status === 404
            ? "Unknown service."
            : `Request failed (HTTP ${res.status}).`);
        showToast("error", name, message);
        window.setTimeout(load, 600);
        return;
      }

      showToast(
        "ok",
        name,
        data.msg || (action === "start" ? "Starting up…" : "Stopping…")
      );

      window.setTimeout(load, 900);
      window.setTimeout(load, 2800);
      window.setTimeout(load, 6000);
    } catch {
      clearPending(affected);
      showToast("error", name, "Could not reach the dashboard.");
    }
  }

  /* ---------- polling ---------------------------------------------------- */

  function announceChanges(next) {
    if (!state.loaded) return;
    const previous = new Map(state.services.map((svc) => [svc.id, svc.running]));

    next.forEach((svc) => {
      if (!previous.has(svc.id)) return;
      if (previous.get(svc.id) === svc.running) return;
      if (state.pending.has(svc.id)) return;

      showToast(
        svc.running ? "ok" : "error",
        svc.name || svc.id,
        svc.running ? "is online." : "went offline."
      );
    });
  }

  async function load(options = {}) {
    if (inFlight) return;
    inFlight = true;

    const manual = Boolean(options.manual);
    if (manual) {
      els.refresh.classList.add("is-spinning");
      els.refresh.disabled = true;
    }

    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 10000);

    try {
      const res = await fetch("/api/status", {
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);

      const data = await res.json();
      if (!Array.isArray(data.services)) throw new Error("Malformed response");

      applyStatus(data.services, data.check_time);
    } catch {
      setOnline(false);
    } finally {
      window.clearTimeout(timeout);
      inFlight = false;
      if (manual) {
        els.refresh.classList.remove("is-spinning");
        els.refresh.disabled = false;
      }
    }
  }

  /* ---------- live updates: SSE stream with polling fallback ------------- */

  function applyStatus(services, checkTime) {
    const wasOffline = !state.online;
    setOnline(true);
    announceChanges(services);
    ingest(services);

    state.lastChecked =
      typeof checkTime === "number" && checkTime > 0 ? checkTime * 1000 : Date.now();
    updateLive();
    updateSummary();

    if (wasOffline) showToast("ok", "Dashboard", "back online.");
  }

  let source = null;
  let reconnectTimer = 0;
  let reconnectDelay = 2000;
  let lastStreamActivity = 0;

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = 0;
      connectStream();
    }, reconnectDelay);
    reconnectDelay = Math.min(30000, Math.round(reconnectDelay * 1.6));
  }

  function connectStream() {
    // No EventSource (very old browser)? Interval polling below covers it.
    if (!("EventSource" in window)) return;
    if (source) {
      try {
        source.close();
      } catch {
        /* ignore */
      }
      source = null;
    }
    try {
      source = new EventSource("/api/events");
    } catch {
      source = null;
      streamLive = false;
      scheduleReconnect();
      return;
    }
    source.onopen = () => {
      streamLive = true;
      reconnectDelay = 2000;
      lastStreamActivity = Date.now();
    };
    source.onmessage = (event) => {
      lastStreamActivity = Date.now();
      try {
        const data = JSON.parse(event.data);
        if (!Array.isArray(data.services)) throw new Error("Malformed event");
        applyStatus(data.services, data.check_time);
      } catch {
        /* ignore malformed frames — polling covers any gaps */
      }
    };
    source.addEventListener("heartbeat", (event) => {
      lastStreamActivity = Date.now();
      try {
        const data = JSON.parse(event.data);
        if (typeof data.check_time === "number" && data.check_time > 0) {
          state.lastChecked = data.check_time * 1000;
          updateLive();
        }
      } catch {
        /* ignore malformed heartbeat */
      }
    });
    source.onerror = () => {
      if (source) {
        try {
          source.close();
        } catch {
          /* ignore */
        }
      }
      source = null;
      streamLive = false;
      // Fall back to polling immediately and retry SSE with backoff.
      load();
      scheduleReconnect();
    };
  }

  /* ---------- skeleton --------------------------------------------------- */

  function showSkeleton() {
    els.grid.replaceChildren();
    const count = 5;
    for (let i = 0; i < count; i += 1) {
      const card = document.createElement("article");
      card.className = "card skeleton";
      card.style.setProperty("--i", String(i));
      card.setAttribute("aria-hidden", "true");
      card.innerHTML = `
        <div class="card-head"><span class="sk sk-icon"></span><span class="sk sk-badge"></span></div>
        <div class="sk sk-title"></div>
        <div class="sk sk-line"></div>
        <div class="sk sk-actions"></div>`;
      els.grid.appendChild(card);
    }
  }

  /* ---------- wiring ----------------------------------------------------- */

  function wire() {
    els.greeting.textContent = greetingText();
    els.pollLabel.textContent = String(POLL_SECONDS);

    document.querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.filter = chip.dataset.filter || "all";
        document.querySelectorAll(".chip").forEach((other) => {
          const active = other === chip;
          other.classList.toggle("is-active", active);
          other.setAttribute("aria-pressed", String(active));
        });
        applyFilters();
      });
    });

    els.search.addEventListener("input", () => {
      state.query = els.search.value;
      applyFilters();
    });

    els.grid.addEventListener("click", (event) => {
      const button = event.target.closest(".btn-toggle");
      if (!button) return;
      const card = button.closest(".card");
      if (!card) return;
      const action = button.dataset.act;
      if (action === "start" || action === "stop") runAction(card, action);
    });

    els.refresh.addEventListener("click", () => load({ manual: true }));
    els.bannerRetry.addEventListener("click", () => load({ manual: true }));

    document.addEventListener("keydown", (event) => {
      const target = event.target;
      const typing =
        target instanceof HTMLElement &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.isContentEditable);

      if (event.key === "/" && !typing) {
        event.preventDefault();
        els.search.focus();
        els.search.select();
        return;
      }

      if (event.key === "Escape" && document.activeElement === els.search) {
        els.search.value = "";
        state.query = "";
        applyFilters();
        els.search.blur();
        return;
      }

      if (typing) return;

      if (
        event.key.toLowerCase() === "r" &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey
      ) {
        event.preventDefault();
        load({ manual: true });
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) load();
    });
  }

  /* ---------- boot ------------------------------------------------------- */

  wire();
  showSkeleton();
  load();
  connectStream();
  window.setInterval(() => {
    // Fallback only: while the SSE stream is live, updates arrive push-style
    // and polling stays quiet. One interval only — reconnects never add more.
    if (!document.hidden && !streamLive) load();
  }, POLL_SECONDS * 1000);
  window.setInterval(() => {
    // Stale SSE watchdog: if no frame/heartbeat arrives, drop the stream,
    // resume polling immediately and let the backoff reconnect retry.
    if (
      streamLive &&
      source &&
      lastStreamActivity &&
      Date.now() - lastStreamActivity > Math.max(POLL_SECONDS * 3000, 15000)
    ) {
      try {
        source.close();
      } catch {
        /* ignore */
      }
      source = null;
      streamLive = false;
      load();
      scheduleReconnect();
    }
    updateLive();
  }, 1000);
})();
