const state = {
  settings: {},
  stats: {},
  currentArticle: null,
  currentMinutes: null,
  excludedIds: new Set(),
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 3200);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    $("auth-gate").classList.remove("hidden");
    throw new Error("Authentication required");
  }
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

function setTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme || "paper");
  document.querySelectorAll(".theme-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.themeChoice === theme);
  });
}

function switchView(viewName) {
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  $(`view-${viewName}`).classList.add("active");
  document.querySelectorAll(".nav-tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.view === viewName);
  });
  if (viewName === "backlog") loadBacklog();
}

function updateStatsUI(stats) {
  state.stats = stats || {};
  const unread = stats.unread_count ?? 0;
  $("stat-pill").textContent = `${unread} unread`;
  const hrs = ((stats.known_minutes || 0) / 60).toFixed(1);
  $("backlog-summary").textContent =
    `${unread} unread (~${hrs}h estimated across known items) · ${stats.read_this_week || 0} read this week · ${stats.archived_count || 0} archived`;
}

function formatReadTime(mins, words) {
  if (mins == null) return "Length not yet estimated";
  const m = Math.max(1, Math.ceil(mins));
  return words ? `${m} min read · ${words.toLocaleString()} words` : `${m} min read`;
}

function highlightFilterChip(minutes) {
  const key = minutes == null ? "any" : String(minutes);
  document.querySelectorAll(".filter-chips .chip").forEach((c) => {
    c.classList.toggle("active", c.dataset.minutes === key);
  });
}

function renderRecommendation(article) {
  state.currentArticle = article;
  $("time-prompt").classList.add("hidden");
  $("reader-view").classList.add("hidden");
  $("pick-stage").classList.remove("hidden");

  if (!article) {
    $("rec-card").classList.add("hidden");
    $("empty-pick").classList.remove("hidden");
    return;
  }

  $("empty-pick").classList.add("hidden");
  $("rec-card").classList.remove("hidden");
  $("rec-reason").textContent = article.recommendation_reason || "Recommended for you";
  $("rec-readtime").textContent = formatReadTime(article.reading_minutes, article.word_count);
  const accSuffix = article.account_label ? ` · ${article.account_label}` : "";
  $("rec-domain").textContent = `${article.domain || "Web article"}${accSuffix}`;
  $("rec-title").textContent = article.title;
  $("rec-excerpt").textContent = article.excerpt || "No preview text yet — click Read Here or Open Original to jump in.";
  $("open-original-btn").href = article.url;

  const tagsEl = $("rec-tags");
  tagsEl.innerHTML = "";
  (article.tags || []).forEach((tag) => {
    const span = document.createElement("span");
    span.className = "tag";
    span.textContent = `#${tag}`;
    tagsEl.appendChild(span);
  });

  highlightFilterChip(state.currentMinutes);
}

async function requestRecommendation(minutes, excludeCurrent = false) {
  state.currentMinutes = minutes === "any" || minutes == null ? null : Number(minutes);
  if (excludeCurrent && state.currentArticle) {
    state.excludedIds.add(state.currentArticle.id);
  }
  const params = new URLSearchParams();
  if (state.currentMinutes != null) params.set("minutes", String(state.currentMinutes));
  if (state.excludedIds.size > 0) params.set("exclude", Array.from(state.excludedIds).join(","));

  const data = await api(`/api/recommend?${params.toString()}`);
  updateStatsUI(data.stats);
  renderRecommendation(data.article);
}

async function openReader(articleId) {
  const id = articleId || (state.currentArticle && state.currentArticle.id);
  if (!id) return;

  switchView("pick");
  $("time-prompt").classList.add("hidden");
  $("pick-stage").classList.add("hidden");
  $("reader-view").classList.remove("hidden");
  $("reader-title").textContent = "Loading article…";
  $("reader-body").innerHTML = "<p class='muted'>Extracting clean reading view…</p>";
  $("reader-notice").classList.add("hidden");

  try {
    const data = await api(`/api/articles/${id}/read`);
    const article = data.article;
    state.currentArticle = article;
    $("reader-title").textContent = article.title;
    $("reader-meta").textContent = `${article.domain || "Web"} · ${formatReadTime(article.reading_minutes, article.word_count)}`;
    $("reader-original-link").href = article.url;

    if (data.fetch_error) {
      $("reader-notice").textContent = data.fetch_error;
      $("reader-notice").classList.remove("hidden");
      $("reader-body").innerHTML = `<p>${article.excerpt || "Preview unavailable for this site."}</p>`;
    } else if (article.content_html) {
      $("reader-body").innerHTML = article.content_html;
    } else {
      $("reader-body").innerHTML = `<p>${article.excerpt || "Click Original above to read on the publisher's site."}</p>`;
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch (err) {
    showToast(err.message);
  }
}

async function archiveCurrent(pickNext = true) {
  if (!state.currentArticle) return;
  const id = state.currentArticle.id;
  try {
    const data = await api(`/api/articles/${id}/archive`, { method: "POST", body: "{}" });
    updateStatsUI(data.stats);
    showToast(data.message || "Marked as read!");
    state.excludedIds.delete(id);
    if (pickNext) {
      await requestRecommendation(state.currentMinutes, false);
    } else {
      $("reader-view").classList.add("hidden");
      $("pick-stage").classList.add("hidden");
      $("time-prompt").classList.remove("hidden");
    }
  } catch (err) {
    showToast(err.message);
  }
}

async function snoozeCurrent() {
  if (!state.currentArticle) return;
  const id = state.currentArticle.id;
  try {
    const data = await api(`/api/articles/${id}/snooze`, {
      method: "POST",
      body: JSON.stringify({ hours: 24 }),
    });
    updateStatsUI(data.stats);
    showToast("Snoozed for 24h");
    await requestRecommendation(state.currentMinutes, false);
  } catch (err) {
    showToast(err.message);
  }
}

async function loadBacklog() {
  const q = $("backlog-search").value.trim();
  const status = $("backlog-status").value;
  const maxMin = $("backlog-max-min").value;
  const params = new URLSearchParams({ status });
  if (q) params.set("q", q);
  if (maxMin) params.set("max_minutes", maxMin);

  const data = await api(`/api/articles?${params.toString()}`);
  updateStatsUI(data.stats);

  const list = $("backlog-list");
  list.innerHTML = "";
  if (!data.articles.length) {
    list.innerHTML = `<div class="empty-state"><p class="muted">No articles match these filters.</p></div>`;
    return;
  }

  data.articles.forEach((a) => {
    const row = document.createElement("div");
    row.className = "backlog-item";
    const minsLabel = a.reading_minutes != null ? `${Math.max(1, Math.ceil(a.reading_minutes))} min` : "Unknown length";
    row.innerHTML = `
      <div class="backlog-item-main">
        <div class="backlog-item-title"></div>
        <div class="backlog-item-meta">${a.domain || "web"} · ${minsLabel} · ${a.status}${a.account_label ? ` · ${a.account_label}` : ""}</div>
      </div>
      <div class="backlog-item-actions">
        <button class="btn btn-secondary btn-sm-read">Read</button>
        ${
          a.status === "archived"
            ? `<button class="btn btn-ghost btn-sm-restore">Restore</button>`
            : `<button class="btn btn-ghost btn-sm-archive">Done</button>`
        }
      </div>
    `;
    row.querySelector(".backlog-item-title").textContent = a.title;
    row.querySelector(".backlog-item-title").onclick = () => openReader(a.id);
    row.querySelector(".btn-sm-read").onclick = () => openReader(a.id);

    const archBtn = row.querySelector(".btn-sm-archive");
    if (archBtn) {
      archBtn.onclick = async () => {
        await api(`/api/articles/${a.id}/archive`, { method: "POST", body: "{}" });
        showToast("Marked as read");
        loadBacklog();
      };
    }
    const restBtn = row.querySelector(".btn-sm-restore");
    if (restBtn) {
      restBtn.onclick = async () => {
        await api(`/api/articles/${a.id}/restore`, { method: "POST", body: "{}" });
        showToast("Restored to unread");
        loadBacklog();
      };
    }
    list.appendChild(row);
  });
}

function renderAccounts(accounts) {
  const list = $("accounts-list");
  const syncAllBtn = $("sync-all-btn");
  list.innerHTML = "";
  const listArr = accounts || [];
  syncAllBtn.classList.toggle("hidden", listArr.length < 2);

  listArr.forEach((acc) => {
    const row = document.createElement("div");
    row.className = "account-row";
    row.innerHTML = `
      <div class="account-info">
        <strong></strong>
        <small>${acc.unread_count ?? 0} unread · ${acc.last_sync_status || "Ready"}</small>
      </div>
      <div class="account-actions">
        <button class="btn btn-secondary btn-compact btn-acc-sync" type="button">Sync</button>
        <button class="btn btn-ghost btn-compact btn-acc-remove" type="button">Remove</button>
      </div>
    `;
    row.querySelector("strong").textContent = acc.label;
    row.querySelector(".btn-acc-sync").onclick = async () => {
      try {
        const res = await api(`/api/accounts/${acc.id}/sync`, { method: "POST", body: "{}" });
        updateStatsUI(res.stats);
        renderAccounts(res.accounts);
        showToast(`${acc.label}: synced ${res.imported} articles`);
      } catch (err) {
        showToast(err.message);
      }
    };
    row.querySelector(".btn-acc-remove").onclick = async () => {
      const res = await api(`/api/accounts/${acc.id}/remove`, { method: "POST", body: "{}" });
      updateStatsUI(res.stats);
      renderAccounts(res.accounts);
      showToast(`Removed ${acc.label}`);
    };
    list.appendChild(row);
  });
}

function applySettingsUI(settings, accounts) {
  state.settings = settings;
  setTheme(settings.theme || "paper");
  const mode = settings.open_mode || "ask_time";
  const radio = document.querySelector(`input[name="open_mode"][value="${mode}"]`);
  if (radio) radio.checked = true;
  $("wpm-input").value = settings.wpm || "230";
  if (settings.rss_url) $("rss-url-input").value = settings.rss_url;
  const syncStatus = settings.last_sync_status || "Never synced";
  $("sync-status-line").textContent = `Active source: ${settings.source_type || "demo"} · ${syncStatus}`;
  if (accounts !== undefined) renderAccounts(accounts);
}

async function pollEstimate() {
  const banner = $("estimate-banner");
  const data = await api("/api/estimate");
  if (data.running) {
    banner.textContent = `Estimating reading times… ${data.done}/${data.total} articles checked`;
    banner.classList.remove("hidden");
    setTimeout(pollEstimate, 1500);
  } else if (data.total > 0) {
    banner.textContent = `Finished checking ${data.total} articles.`;
    banner.classList.remove("hidden");
    loadBacklog();
    setTimeout(() => banner.classList.add("hidden"), 4000);
  } else {
    banner.classList.add("hidden");
  }
}

async function bootstrap() {
  try {
    const auth = await api("/api/auth/status");
    if (auth.auth_required && !auth.authenticated) {
      $("auth-gate").classList.remove("hidden");
      return;
    }
    const data = await api("/api/bootstrap");
    applySettingsUI(data.settings, data.accounts);
    updateStatsUI(data.stats);

    if (data.settings.open_mode === "instant" && data.initial_pick) {
      state.currentMinutes = null;
      renderRecommendation(data.initial_pick);
    } else {
      $("time-prompt").classList.remove("hidden");
      $("pick-stage").classList.add("hidden");
    }
  } catch (err) {
    console.error(err);
  }
}

// Event Wiring
document.querySelectorAll("[data-view]").forEach((el) => {
  el.addEventListener("click", () => switchView(el.dataset.view));
});

document.querySelectorAll(".theme-btn").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const theme = btn.dataset.themeChoice;
    setTheme(theme);
    await api("/api/settings", { method: "POST", body: JSON.stringify({ theme }) }).catch(() => {});
  });
});

document.querySelectorAll(".time-card").forEach((btn) => {
  btn.addEventListener("click", () => requestRecommendation(btn.dataset.minutes, false));
});

$("custom-time-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const val = Number($("custom-minutes").value || "10");
  requestRecommendation(Math.max(1, val), false);
});

document.querySelectorAll(".filter-chips .chip").forEach((chip) => {
  chip.addEventListener("click", () => requestRecommendation(chip.dataset.minutes, false));
});

$("back-to-time-btn").addEventListener("click", () => {
  $("pick-stage").classList.add("hidden");
  $("reader-view").classList.add("hidden");
  $("time-prompt").classList.remove("hidden");
});

$("read-here-btn").addEventListener("click", () => openReader());
$("mark-read-btn").addEventListener("click", () => archiveCurrent(true));
$("another-pick-btn").addEventListener("click", () => requestRecommendation(state.currentMinutes, true));
$("snooze-btn").addEventListener("click", () => snoozeCurrent());

$("close-reader-btn").addEventListener("click", () => {
  $("reader-view").classList.add("hidden");
  $("pick-stage").classList.remove("hidden");
});
$("reader-mark-read-btn").addEventListener("click", () => archiveCurrent(true));
$("reader-done-btn").addEventListener("click", () => archiveCurrent(true));
$("reader-skip-btn").addEventListener("click", async () => {
  $("reader-view").classList.add("hidden");
  await requestRecommendation(state.currentMinutes, true);
});

$("backlog-search").addEventListener("input", () => loadBacklog());
$("backlog-status").addEventListener("change", () => loadBacklog());
$("backlog-max-min").addEventListener("change", () => loadBacklog());

$("estimate-btn").addEventListener("click", async () => {
  const res = await api("/api/estimate", { method: "POST", body: JSON.stringify({ limit: 25 }) });
  if (res.total === 0) {
    showToast("All unread articles already have estimated reading times.");
    return;
  }
  pollEstimate();
});

$("save-prefs-btn").addEventListener("click", async () => {
  const open_mode = document.querySelector('input[name="open_mode"]:checked')?.value || "ask_time";
  const wpm = Number($("wpm-input").value || "230");
  const data = await api("/api/settings", {
    method: "POST",
    body: JSON.stringify({ open_mode, wpm }),
  });
  applySettingsUI(data.settings);
  showToast("Preferences saved");
});

$("api-v2-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const label = $("api-label-input").value.trim();
    const token = $("api-token-input").value.trim();
    const res = await api("/api/sync/api-v2", {
      method: "POST",
      body: JSON.stringify({ label, token }),
    });
    updateStatsUI(res.stats);
    renderAccounts(res.accounts);
    showToast(`Synced ${res.imported} articles (${res.account_label})!`);
    $("api-label-input").value = "";
    $("api-token-input").value = "";
    const boot = await api("/api/bootstrap");
    applySettingsUI(boot.settings, boot.accounts);
  } catch (err) {
    showToast(err.message);
  }
});

$("sync-all-btn").addEventListener("click", async () => {
  try {
    const res = await api("/api/sync/all", { method: "POST", body: "{}" });
    updateStatsUI(res.stats);
    renderAccounts(res.accounts);
    showToast(`Synced ${res.imported} articles across ${res.accounts_synced} accounts!`);
  } catch (err) {
    showToast(err.message);
  }
});

$("rss-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const rss_url = $("rss-url-input").value.trim();
    const res = await api("/api/sync/rss", { method: "POST", body: JSON.stringify({ rss_url }) });
    updateStatsUI(res.stats);
    showToast(`Synced ${res.imported} articles from RSS!`);
    const boot = await api("/api/bootstrap");
    applySettingsUI(boot.settings);
  } catch (err) {
    showToast(err.message);
  }
});

$("csv-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const file = $("csv-file-input").files[0];
  if (!file) return;
  try {
    const csv_text = await file.text();
    const include_all = $("csv-include-all").checked;
    const res = await api("/api/sync/csv", {
      method: "POST",
      body: JSON.stringify({ csv_text, include_all }),
    });
    updateStatsUI(res.stats);
    showToast(`Imported ${res.imported} articles from CSV!`);
    const boot = await api("/api/bootstrap");
    applySettingsUI(boot.settings);
  } catch (err) {
    showToast(err.message);
  }
});

$("load-demo-btn").addEventListener("click", async () => {
  const res = await api("/api/sync/demo", { method: "POST", body: "{}" });
  updateStatsUI(res.stats);
  showToast(res.message);
});

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ password: $("auth-password").value }),
    });
    $("auth-gate").classList.add("hidden");
    $("auth-error").classList.add("hidden");
    bootstrap();
  } catch (err) {
    $("auth-error").textContent = err.message;
    $("auth-error").classList.remove("hidden");
  }
});

bootstrap();
