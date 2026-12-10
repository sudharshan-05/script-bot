/* Reel Desk dashboard: data loading, live SSE, and the ignition switch. */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const PIN_KEY = "reeldesk.pin";

  const STAGES = ["collecting", "triaging", "writing", "delivering"];
  const STAGE_LABEL = {
    idle: "Ready",
    starting: "Starting",
    collecting: "Collecting sources",
    triaging: "Triaging and ranking",
    writing: "Writing scripts",
    delivering: "Delivering",
    done: "Run complete",
    error: "Run failed",
  };

  const state = {
    pinRequired: false,
    pin: localStorage.getItem(PIN_KEY) || "",
    running: false,
    stage: "idle",
    date: null,
    data: null,
    dates: [],
    logs: [],
    rawSource: "all",
    rawQuery: "",
    pendingRun: false,
  };

  // ------------------------------------------------------------------ utils
  const escapeHtml = (value) =>
    String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const fmtNumber = (value) => {
    const number = Number(value);
    if (!Number.isFinite(number)) return "0";
    if (number >= 1_000_000) return (number / 1_000_000).toFixed(number >= 10_000_000 ? 0 : 1) + "M";
    if (number >= 1_000) return (number / 1_000).toFixed(number >= 10_000 ? 0 : 1) + "k";
    return String(Math.round(number));
  };

  const fmtDate = (iso) => {
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  };

  const fmtDay = (dateStr) => {
    if (!dateStr) return "";
    const today = new Date().toISOString().slice(0, 10);
    if (dateStr === today) return "Today";
    const date = new Date(dateStr + "T12:00:00Z");
    if (Number.isNaN(date.getTime())) return dateStr;
    return date.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
  };

  const timeAgo = (iso) => {
    if (!iso) return "—";
    const then = new Date(iso);
    if (Number.isNaN(then.getTime())) return String(iso).slice(0, 10);
    const hours = (Date.now() - then.getTime()) / 3_600_000;
    if (hours < 1) return Math.max(1, Math.round(hours * 60)) + "m ago";
    if (hours < 24) return Math.round(hours) + "h ago";
    return Math.round(hours / 24) + "d ago";
  };

  let toastTimer = null;
  const toast = (message, isError = false) => {
    const node = $("#toast");
    node.textContent = message;
    node.className = "toast" + (isError ? " error" : "");
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, 4200);
  };

  const hostOf = (url) => {
    try {
      const parsed = new URL(url);
      return parsed.hostname.replace(/^www\./, "");
    } catch {
      return "source";
    }
  };

  // ------------------------------------------------------------- networking
  const api = async (path, options = {}) => {
    const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
    if (state.pin) headers["X-Run-Pin"] = state.pin;
    const response = await fetch(path, { ...options, headers });
    let body = null;
    try { body = await response.json(); } catch { /* empty body */ }
    return { ok: response.ok, status: response.status, body };
  };

  const savePin = (pin) => {
    state.pin = pin.trim();
    if (state.pin) localStorage.setItem(PIN_KEY, state.pin);
    else localStorage.removeItem(PIN_KEY);
  };

  const askPin = (reason) => new Promise((resolve) => {
    const dialog = $("#pin-dialog");
    const input = $("#pin-input");
    const error = $("#pin-error");
    error.hidden = true;
    input.value = "";
    if (reason) { error.textContent = reason; error.hidden = false; }
    const onClose = () => {
      dialog.removeEventListener("close", onClose);
      const ok = dialog.returnValue === "ok" && input.value.trim();
      if (ok) savePin(input.value);
      resolve(Boolean(ok));
    };
    dialog.addEventListener("close", onClose);
    dialog.showModal();
    setTimeout(() => input.focus(), 30);
  });

  // -------------------------------------------------------------- status/UI
  const setRunState = (running, stage, message) => {
    state.running = running;
    state.stage = stage;
    document.body.dataset.run = running
      ? "running"
      : stage === "done"
        ? "done"
        : stage === "error"
          ? "error"
          : "idle";

    const label = $("#ignition-label");
    const ignition = $("#ignition");
    if (running) label.textContent = "RUNNING";
    else if (stage === "done") label.textContent = "COMPLETE";
    else if (stage === "error") label.textContent = "ERROR";
    else label.textContent = "STANDBY";
    ignition.setAttribute("aria-pressed", running ? "true" : "false");

    if (message) $("#run-status").textContent = message;
    else if (!running && stage === "idle") $("#run-status").textContent = "Ready";

    const activeIndex = STAGES.indexOf(stage);
    $$("#steps li").forEach((item, index) => {
      item.classList.remove("active", "done");
      if (stage === "done") item.classList.add("done");
      else if (activeIndex === -1) { /* idle: nothing */ }
      else if (index < activeIndex) item.classList.add("done");
      else if (index === activeIndex) item.classList.add("active");
    });
  };

  const applySchedule = (schedule) => {
    if (!schedule) return;
    $("#opt-schedule").checked = Boolean(schedule.enabled);
    const next = schedule.next_run ? new Date(schedule.next_run) : null;
    $("#schedule-next").textContent = schedule.enabled
      ? next && !Number.isNaN(next.getTime())
        ? `Next ${next.toLocaleDateString([], { month: "short", day: "numeric" })} ${next.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`
        : "Scheduled 13:00 IST"
      : "Paused";
  };

  const applyStatus = (status) => {
    if (!status) return;
    state.pinRequired = Boolean(status.pin_required);
    applySchedule(status.schedule);
    $("#footer-note").textContent = state.pinRequired
      ? "Anyone with this link can browse. Only the PIN holder can start runs."
      : "Anyone with this link can browse and start runs.";
    if (status.running) {
      setRunState(true, status.stage || "collecting", status.message || STAGE_LABEL[status.stage] || "Running");
      if (status.sources_total) {
        $("#run-status").textContent = `Collecting ${status.sources_done}/${status.sources_total} sources`;
      }
    } else if (status.stage === "error") {
      setRunState(false, "error", status.error || "Run failed");
    } else if (status.finished_at) {
      setRunState(false, "done", `Last run finished ${fmtDate(status.finished_at)}`);
    } else {
      setRunState(false, "idle", "Ready");
    }
    if (status.started_at) {
      $("#run-meta").textContent = "run " + (status.run_id ? "#" + status.run_id : "") + " · " + fmtDate(status.started_at);
    }
  };

  // ---------------------------------------------------------------- buttons
  const appendLog = (line, stage) => {
    const node = $("#console-log");
    const cls = /error|failed|traceback|warning|denied|429/i.test(line)
      ? "ln-err"
      : /^\$/.test(line)
        ? "ln-cmd"
        : /\bok\b|wrote |gate:|complete/i.test(line)
          ? "ln-ok"
          : /^\[?\d+\/\d+\]/.test(line) || /^===/.test(line)
            ? "ln-meta"
            : "";
    const span = document.createElement("span");
    span.className = cls;
    span.textContent = line + "\n";
    node.appendChild(span);
    while (node.childElementCount > 500) node.removeChild(node.firstElementChild);
    node.scrollTop = node.scrollHeight;
  };

  const openConsole = (open) => {
    const consoleBox = $("#console");
    const toggle = $("#console-toggle");
    const next = open === undefined ? consoleBox.hidden : open;
    consoleBox.hidden = !next;
    toggle.setAttribute("aria-expanded", next ? "true" : "false");
    toggle.textContent = next ? "Hide console" : "Live console";
  };

  const startRun = async () => {
    if (state.running) { openConsole(true); return; }
    if (state.pinRequired && !state.pin) {
      const ok = await askPin();
      if (!ok) return;
    }
    const payload = {
      force: $("#opt-force").checked,
      skip_collect: false,
      send_telegram: $("#opt-telegram").checked,
    };
    const result = await api("/api/run", { method: "POST", body: JSON.stringify(payload) });
    if (result.status === 401) {
      savePin("");
      const ok = await askPin("That PIN was not accepted.");
      if (!ok) return;
      return startRun();
    }
    if (!result.ok) {
      toast(result.body?.detail || "Could not start the run", true);
      return;
    }
    if (result.body?.started) {
      state.logs = [];
      $("#console-log").replaceChildren();
      openConsole(true);
      setRunState(true, "collecting", "Starting run");
      $("#run-meta").textContent = "starting…";
    } else {
      toast(result.body?.message || "Run skipped");
    }
    $("#opt-force").checked = false;
  };

  const toggleSchedule = async (enabled) => {
    if (state.pinRequired && !state.pin) {
      const ok = await askPin();
      if (!ok) { $("#opt-schedule").checked = !enabled; return; }
    }
    const result = await api("/api/schedule", { method: "POST", body: JSON.stringify({ enabled }) });
    if (result.status === 401) {
      savePin("");
      const ok = await askPin("That PIN was not accepted.");
      if (!ok) { $("#opt-schedule").checked = !enabled; return; }
      return toggleSchedule(enabled);
    }
    if (!result.ok || !result.body) {
      $("#opt-schedule").checked = !enabled;
      toast("Could not change the schedule", true);
      return;
    }
    applySchedule(result.body);
    toast(enabled ? "Daily schedule enabled" : "Daily schedule paused");
  };

  // ------------------------------------------------------------------- data
  const loadDates = async () => {
    const result = await api("/api/runs");
    if (!result.ok || !result.body?.dates) return;
    state.dates = result.body.dates;
    const select = $("#date-select");
    select.replaceChildren();
    if (!state.dates.length) {
      const option = new Option("No runs yet", "");
      select.add(option);
      return;
    }
    state.dates.forEach((row) => {
      const option = new Option(fmtDay(row.date) + (row.date === new Date().toISOString().slice(0, 10) ? "" : " · " + row.date), row.date);
      select.add(option);
    });
    if (state.date) select.value = state.date;
  };

  const loadDate = async (date) => {
    if (!date) return;
    const result = await api(`/api/runs/${date}`);
    if (!result.ok || !result.body) {
      toast("Could not load " + date, true);
      return;
    }
    state.date = date;
    state.data = result.body;
    const select = $("#date-select");
    if (select.value !== date) select.value = date;
    const url = new URL(window.location.href);
    url.searchParams.set("date", date);
    window.history.replaceState({}, "", url);
    renderAll();
  };

  const loadStatus = async () => {
    const result = await api("/api/status");
    if (result.ok) {
      applyStatus(result.body);
      if (!state.date && result.body?.date) {
        const params = new URLSearchParams(window.location.search);
        const wanted = params.get("date") || result.body.date;
        await loadDate(wanted);
      }
    }
  };

  const refreshAll = async () => {
    await loadDates();
    await loadStatus();
    if (state.date) await loadDate(state.date);
  };

  // --------------------------------------------------------------- renderers
  const renderAll = () => {
    renderScripts();
    renderTopics();
    renderRaw();
    $("#footer-date").textContent = state.data?.date ? `Showing ${state.data.date}` : "";
  };

  const emptyState = (title, text) =>
    `<div class="empty"><h3>${escapeHtml(title)}</h3><p>${escapeHtml(text)}</p></div>`;

  const beatClass = (label) => {
    const upper = String(label || "").toUpperCase();
    if (upper.startsWith("HOOK")) return "hook";
    if (upper.startsWith("PEAK")) return "peak";
    if (upper.startsWith("DIP")) return "dip";
    if (upper.startsWith("LAND")) return "landing";
    return "";
  };

  const renderScripts = () => {
    const panel = $("#panel-scripts");
    const scripts = state.data?.scripts || [];
    if (!scripts.length) {
      panel.innerHTML = emptyState("No scripts for this date", "Flip the ignition switch to run the agent and write today's Reel scripts.");
      return;
    }
    panel.innerHTML = scripts.map((script) => {
      const scores = script.scores || {};
      const pillLabels = [
        ["Hook", scores.hook],
        ["Clarity", scores.clarity],
        ["Retention", scores.retention],
        ["Shareability", scores.shareability],
        ["Trust", scores.trust],
      ].filter(([, value]) => value !== undefined && value !== null);
      const pills = pillLabels
        .map(([name, value]) => `<span class="pill">${escapeHtml(name)} <b>${escapeHtml(value)}</b></span>`)
        .join("");
      const viral = script.viral_score != null
        ? `<span class="viral">${escapeHtml(script.viral_score)}<small>/10 viral</small></span>`
        : "";
      const beats = (script.beats || []).map((beat) => {
        const cls = beatClass(beat.label);
        const energy = beat.energy_label || (beat.energy != null ? `${beat.energy}%` : "");
        return `<div class="beat ${cls}">
            <div class="beat-label">
              <span class="beat-name">${escapeHtml(beat.label)} ${energy ? `<span class="beat-energy">${escapeHtml(energy)}</span>` : ""}</span>
              <span class="energy-track"><span class="energy-fill" style="width:${Math.max(0, Math.min(100, Number(beat.energy) || 0))}%"></span></span>
            </div>
            <div>
              <div class="beat-spoken">${escapeHtml(beat.spoken) || '<span class="hint">(visual beat)</span>'}</div>
              ${beat.visual ? `<div class="beat-visual">${escapeHtml(beat.visual)}</div>` : ""}
            </div>
          </div>`;
      }).join("");
      const alternates = (script.alternate_hooks || []);
      const altBlock = alternates.length
        ? `<div class="extra-row"><b>Alt hooks</b><span class="extra-list">${alternates.map((hook) => `<span class="alt">${escapeHtml(hook)}</span>`).join("")}</span></div>`
        : "";
      return `<article class="card script" data-script="${escapeHtml(script.num)}">
          <div class="card-head">
            <div class="card-title-wrap">
              <span class="card-index">#${escapeHtml(script.num)}</span>
              <div>
                <h2 class="card-title">${escapeHtml(script.title)}</h2>
                <div class="card-meta">
                  ${script.category ? `<span class="tag">${escapeHtml(script.category)}</span>` : ""}
                </div>
              </div>
            </div>
            ${viral}
          </div>
          ${pills ? `<div class="pills">${pills}</div>` : ""}
          <div class="beats">${beats}</div>
          <div class="extras">
            ${altBlock}
            ${script.caption ? `<div class="extra-row"><b>Caption</b><span>${escapeHtml(script.caption)}</span></div>` : ""}
            ${script.thumbnail_text ? `<div class="extra-row"><b>Thumbnail</b><span>${escapeHtml(script.thumbnail_text)}</span></div>` : ""}
          </div>
          <div class="card-actions">
            <button class="ghost small" type="button" data-copy="${escapeHtml(script.num)}">Copy Script</button>
            <button class="ghost small" type="button" data-download="${escapeHtml(script.num)}">Download .md</button>
          </div>
        </article>`;
    }).join("");
  };

  const renderTopics = () => {
    const panel = $("#panel-topics");
    const topics = state.data?.brief || [];
    if (!topics.length) {
      panel.innerHTML = emptyState("No brief for this date", "The hot-topic brief appears here after triage runs.");
      return;
    }
    panel.innerHTML = topics.map((topic, index) => {
      const facts = (topic.facts || []).map((fact) => `<li>${escapeHtml(fact)}</li>`).join("");
      const sources = (topic.sources || []).map((url) =>
        `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(url)}">${escapeHtml(hostOf(url))} ↗</a>`
      ).join("");
      const drivers = (topic.view_drivers || []).map((driver) => `<span class="driver">${escapeHtml(driver)}</span>`).join("");
      return `<article class="card">
          <div class="topic">
            <div class="topic-rank">${String(index + 1).padStart(2, "0")}</div>
            <div>
              <div class="card-head">
                <h3>${escapeHtml(topic.headline)}</h3>
                ${topic.viral_score != null ? `<span class="viral">${escapeHtml(topic.viral_score)}<small>/10 viral</small></span>` : ""}
              </div>
              <div class="card-meta">
                ${topic.category ? `<span class="tag">${escapeHtml(topic.category)}</span>` : ""}
              </div>
              ${drivers ? `<div class="drivers">${drivers}</div>` : ""}
              <div class="grid-2">
                ${topic.spike_reason ? `<div class="field spike wide"><div class="field-label">Spike reason</div><div class="field-value">${escapeHtml(topic.spike_reason)}</div></div>` : ""}
                ${topic.comment_bait ? `<div class="field bait"><div class="field-label">Comment-bait angle</div><div class="field-value">${escapeHtml(topic.comment_bait)}</div></div>` : ""}
                ${topic.visual_hook ? `<div class="field visual"><div class="field-label">Visual hook</div><div class="field-value">${escapeHtml(topic.visual_hook)}</div></div>` : ""}
              </div>
              ${facts ? `<div class="field wide"><div class="field-label">Verified facts</div><ul class="facts">${facts}</ul></div>` : ""}
              ${sources ? `<div class="sources">${sources}</div>` : ""}
            </div>
          </div>
        </article>`;
    }).join("");
  };

  const sourceBucket = (item) => {
    const source = String(item.source || "");
    const channel = String(item.channel || "");
    if (source.startsWith("hn:") || channel === "hackernews") return "HN";
    if (channel === "twitter") return "X";
    if (channel === "youtube") return "YouTube";
    if (channel === "github") return "GitHub";
    return "Web";
  };

  const engagementText = (item) => {
    const meta = item.engagement || {};
    const bits = [];
    if (meta.likes) bits.push(fmtNumber(meta.likes) + " likes");
    if (meta.views) bits.push(fmtNumber(meta.views) + " views");
    if (meta.retweets) bits.push(fmtNumber(meta.retweets) + " reposts");
    if (meta.points) bits.push(fmtNumber(meta.points) + " pts");
    if (meta.num_comments) bits.push(fmtNumber(meta.num_comments) + " comments");
    if (meta.stargazers_count) bits.push(fmtNumber(meta.stargazers_count) + " stars");
    if (meta.downloads) bits.push(fmtNumber(meta.downloads) + " downloads");
    return bits.slice(0, 3).join(" · ") || "—";
  };

  const renderRaw = () => {
    const panel = $("#raw-list");
    const items = state.data?.raw || [];
    const query = state.rawQuery.trim().toLowerCase();
    const filtered = items.filter((item) => {
      if (state.rawSource !== "all" && sourceBucket(item) !== state.rawSource) return false;
      if (!query) return true;
      return [item.title, item.author, item.text, item.source].join(" ").toLowerCase().includes(query);
    });
    $("#raw-count").textContent = items.length ? `${filtered.length} of ${items.length} fresh signals` : "";
    if (!items.length) {
      panel.innerHTML = emptyState("No raw research for this date", "Collected signals appear here, newest spikes first.");
      return;
    }
    if (!filtered.length) {
      panel.innerHTML = emptyState("No matches", "Change the search or the source filter.");
      return;
    }
    panel.innerHTML = filtered.slice(0, 250).map((item, index) => {
      const velocity = item.velocity_score ? Math.round(Number(item.velocity_score)).toLocaleString() + "/hr" : "—";
      return `<div class="raw-row">
          <span class="raw-pos">${index + 1}</span>
          <div class="raw-main">
            <div class="raw-title" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</div>
            <div class="raw-sub">${escapeHtml(sourceBucket(item))} · ${escapeHtml(item.source || "")}${item.author ? " · @" + escapeHtml(item.author) : ""}</div>
          </div>
          <span class="raw-vel">${escapeHtml(velocity)}</span>
          <span class="raw-eng" title="Engagement">${escapeHtml(engagementText(item))}</span>
          <span class="raw-time">${escapeHtml(timeAgo(item.published_at))}</span>
          <a class="raw-link" href="${escapeHtml(item.url)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(item.url)}">↗</a>
        </div>`;
    }).join("");
  };

  // ------------------------------------------------------------ interactions
  const findScript = (num) => (state.data?.scripts || []).find((script) => String(script.num) === String(num));

  const copyText = async (text) => {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(area);
      return ok;
    }
  };

  const download = (text, filename) => {
    const blob = new Blob([text], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
  };

  $("#panel-scripts").addEventListener("click", async (event) => {
    const copyButton = event.target.closest("[data-copy]");
    const downloadButton = event.target.closest("[data-download]");
    if (!copyButton && !downloadButton) return;
    const script = findScript((copyButton || downloadButton).dataset[copyButton ? "copy" : "download"]);
    if (!script) return;
    if (copyButton) {
      const ok = await copyText(script.markdown || "");
      toast(ok ? "Script copied" : "Copy failed — select the text manually", !ok);
    } else {
      download(script.markdown || "", `reel-script-${script.num}-${state.date || "today"}.md`);
    }
  });

  // ------------------------------------------------------------------- SSE
  const handleEvent = (event) => {
    switch (event.type) {
      case "start":
        $("#console-log").replaceChildren();
        openConsole(true);
        setRunState(true, event.options?.skip_collect ? "triaging" : "collecting", "Run started");
        $("#run-meta").textContent = "run started " + fmtDate(event.ts);
        break;
      case "stage":
        setRunState(true, event.stage, STAGE_LABEL[event.stage] || event.message || event.stage);
        break;
      case "progress":
        setRunState(true, "collecting", event.message || `Collecting ${event.done}/${event.total}`);
        break;
      case "log":
        appendLog(event.line);
        break;
      case "schedule":
        applySchedule(event);
        break;
      case "done":
        setRunState(false, "done", "Run complete");
        toast("Run complete — scripts ready");
        loadDates();
        if (event.date) loadDate(event.date);
        break;
      case "error":
        setRunState(false, "error", event.message || "Run failed");
        appendLog("ERROR: " + (event.message || "unknown"), "error");
        toast("Run failed: " + (event.message || "unknown error"), true);
        break;
      default:
        break;
    }
  };

  const connectStream = () => {
    const source = new EventSource("/api/stream");
    source.addEventListener("snapshot", (event) => {
      try {
        const payload = JSON.parse(event.data);
        applyStatus(payload.state);
        applySchedule(payload.schedule);
      } catch { /* ignore malformed snapshot */ }
    });
    source.onmessage = (event) => {
      try { handleEvent(JSON.parse(event.data)); } catch { /* ignore malformed event */ }
    };
    source.onerror = () => { /* EventSource reconnects on its own */ };
  };

  // ------------------------------------------------------------------ wiring
  $("#ignition").addEventListener("click", startRun);
  $("#console-toggle").addEventListener("click", () => openConsole());
  $("#console-clear").addEventListener("click", () => $("#console-log").replaceChildren());
  $("#opt-schedule").addEventListener("change", (event) => toggleSchedule(event.target.checked));
  $("#refresh").addEventListener("click", refreshAll);
  $("#date-select").addEventListener("change", (event) => loadDate(event.target.value));

  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      $$(".tab").forEach((other) => {
        other.classList.toggle("active", other === tab);
        other.setAttribute("aria-selected", other === tab ? "true" : "false");
      });
      const target = tab.dataset.tab;
      ["scripts", "topics", "raw"].forEach((name) => {
        $("#panel-" + name).hidden = name !== target;
      });
    });
  });

  $$("#raw-sources .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.rawSource = chip.dataset.source;
      $$("#raw-sources .chip").forEach((other) => other.classList.toggle("active", other === chip));
      renderRaw();
    });
  });

  $("#raw-search").addEventListener("input", (event) => {
    state.rawQuery = event.target.value;
    renderRaw();
  });

  // ------------------------------------------------------------------- boot
  const boot = async () => {
    connectStream();
    await loadDates();
    const params = new URLSearchParams(window.location.search);
    const wanted = params.get("date");
    if (wanted) {
      await loadDate(wanted);
    }
    await loadStatus();
    if (!state.date) {
      if (state.dates.length) await loadDate(state.dates[0].date);
      else renderAll();
    }
  };

  boot().catch((error) => {
    console.error(error);
    toast("Could not reach the server", true);
  });

  window.setInterval(() => {
    if (!state.running) loadStatus();
  }, 20000);
})();
