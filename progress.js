(() => {
  const dashboard = document.getElementById("rescanarr-progress");
  const storageKey = "rescanarr-dashboard:" + location.pathname;
  const byId = (id) => document.getElementById(id);
  const selector = () => byId("history-pass");
  let stored;
  try {
    stored = JSON.parse(sessionStorage.getItem(storageKey));
  } catch (_) {
    // Private browsing or disabled storage can prevent persistence.
  }
  const state = {
    pass: typeof stored?.pass === "string" ? stored.pass : "",
    opened: new Set(Array.isArray(stored?.opened) ? stored.opened : []),
    scroll: Number.isFinite(stored?.scroll) ? stored.scroll : 0
  };
  let restoring = true;
  let requestNumber = 0;
  let refreshing = false;
  let scrollFrame;
  history.scrollRestoration = "manual";

  function save() {
    try {
      sessionStorage.setItem(storageKey, JSON.stringify({ ...state, opened: [...state.opened] }));
    } catch (_) {
      // The dashboard still works when storage is unavailable.
    }
  }

  function withScrollAnchor(update) {
    if (restoring) {
      update();
      return;
    }
    const visible = document.elementFromPoint(Math.floor(innerWidth / 2), Math.min(20, innerHeight - 1));
    const anchor = visible?.closest("[data-key], .pass-history, [data-live]");
    const top = anchor?.getBoundingClientRect().top;
    const scroll = scrollY;
    update();
    if (anchor?.isConnected) {
      scrollBy(0, anchor.getBoundingClientRect().top - top);
    } else {
      scrollTo(0, scroll);
    }
  }

  // Keep existing group and movie nodes when counts or neighboring rows change.
  function syncOutcomes(parent, incoming) {
    const key = (node, index) => node.dataset?.key || `${node.nodeName}:${index}`;
    const current = new Map([...parent.childNodes].map((node, index) => [key(node, index), node]));
    for (const [index, desired] of [...incoming.childNodes].entries()) {
      const identity = key(desired, index);
      const existing = current.get(identity);
      if (!existing) {
        parent.insertBefore(desired, parent.childNodes[index] || null);
        continue;
      }
      current.delete(identity);
      if (!existing.isEqualNode(desired)) {
        if (existing.nodeType === Node.TEXT_NODE) existing.nodeValue = desired.nodeValue;
        else syncOutcomes(existing, desired);
      }
      if (parent.childNodes[index] !== existing) parent.insertBefore(existing, parent.childNodes[index] || null);
    }
    for (const obsolete of current.values()) obsolete.remove();
  }

  const labels = {
    download_failure: "Download failures", posting_failure: "NZB or indexer fetch failures",
    no_eligible_release: "No eligible release", no_search_results: "No search results",
    candidate_found: "Candidates found in search-only execution", search_error: "Search errors",
    unresolved: "Unconfirmed submissions or imports", incorrect_movie_import: "Incorrect import destination",
    removed: "Removed from Radarr", excluded: "Excluded", exhausted_candidates: "Eligible postings exhausted",
    other_review: "Other recorded outcomes", outstanding: "Outstanding downloads",
    verified_import: "Verified imports", native_retry: "Radarr native retry"
  };

  function outcomeGroup(movies, filters, review) {
    const section = document.createElement("section");
    section.dataset.key = review ? "needs-review" : "other-outcomes";
    const title = document.createElement("h3");
    title.textContent = review ? "Needs Review" : "Other outcomes";
    section.append(title);
    for (const [category, label] of Object.entries(labels)) {
      const group = movies.filter(movie => movie.needs_review === review && movie.category === category);
      if (!group.length) continue;
      const details = document.createElement("details");
      details.dataset.key = `${filters.get("mode")}:${filters.get("pass_id")}:${section.dataset.key}:${category}`;
      details.open = state.opened.has(details.dataset.key);
      const heading = document.createElement("summary");
      heading.textContent = `${label} (${group.length})`;
      const list = document.createElement("ul");
      details.append(heading, list);
      for (const movie of group) {
        const item = document.createElement("li");
        item.dataset.key = String(movie.movie_id);
        const link = document.createElement("a");
        link.href = `api/v1/movies/${movie.movie_id}/attempts?${filters}`;
        link.textContent = `${movie.title} · ${movie.attempts.length} attempt(s)`;
        item.append(link);
        if (movie.attempts.length) {
          const attempts = document.createElement("ul");
          for (const attempt of movie.attempts) {
            const row = document.createElement("li");
            row.dataset.key = String(attempt.id);
            row.textContent = [attempt.title, attempt.state.replaceAll("_", " "), attempt.download_id]
              .filter(Boolean).join(" · ");
            attempts.append(row);
          }
          item.append(attempts);
        }
        list.append(item);
      }
      section.append(details);
    }
    if (section.childElementCount === 1) {
      if (!review) return null;
      const empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "No movies need review in this pass.";
      section.append(empty);
    }
    return section;
  }

  function showSummary() {
    const select = selector();
    if (!select) return;
    if ([...select.options].some(option => option.value === state.pass)) select.value = state.pass;
    state.pass = select.value;
    save();
    const card = byId(`history-pass-${state.pass}`);
    const historyCard = byId("history-card");
    historyCard.hidden = !card;
    if (historyCard.innerHTML !== (card?.innerHTML || "")) {
      historyCard.replaceChildren(...(card ? [card.content.cloneNode(true)] : []));
    }
    const [mode, pass] = state.pass.split(":");
    const filters = new URLSearchParams({mode, pass_id: pass});
    byId("history-download").href = "api/v1/diagnostics?download=1&" + filters;
    byId("history-summary").href = "api/v1/passes?" + filters;
    return filters;
  }

  async function loadOutcomes(filters, changing) {
    const target = byId("history-outcomes");
    if (!filters || !target) return;
    const request = ++requestNumber;
    if (changing || !target.childElementCount && !target.textContent) target.textContent = "Loading pass outcomes";
    try {
      const response = await fetch("api/v1/diagnostics?" + filters, {cache: "no-store"});
      if (!response.ok) throw Error(response.status);
      const report = await response.json();
      if (request !== requestNumber || !target.isConnected) return;
      const movies = report.passes[0]?.movies || [];
      const incoming = document.createDocumentFragment();
      for (const review of [true, false]) {
        const group = outcomeGroup(movies, filters, review);
        if (group) incoming.append(group);
      }
      withScrollAnchor(() => syncOutcomes(target, incoming));
    } catch (_) {
      if (request === requestNumber && !target.childElementCount) target.textContent = "Could not load the pass report.";
    }
  }

  function updateDashboard(incoming) {
    for (const source of incoming.querySelectorAll("[data-live]")) {
      const current = dashboard.querySelector(`[data-live="${source.dataset.live}"]`);
      if (!current?.contains(document.activeElement) && !current?.isEqualNode(source)) current?.replaceWith(source);
    }
    const nextHistory = incoming.querySelector("#history-region");
    if (!nextHistory) return;
    const nextSelect = nextHistory.querySelector("#history-pass");
    const currentSelect = selector();
    if (!currentSelect || !nextSelect) {
      const current = byId("history-region");
      if (!current.isEqualNode(nextHistory)) current.replaceWith(nextHistory);
      return;
    }
    if (currentSelect.innerHTML !== nextSelect.innerHTML) {
      currentSelect.replaceChildren(...nextSelect.children);
    }
    const templates = byId("history-templates");
    const incomingTemplates = nextHistory.querySelector("#history-templates");
    if (!templates.isEqualNode(incomingTemplates)) templates.replaceWith(incomingTemplates);
  }

  function updateStaleStatus() {
    const lastCheck = dashboard.querySelector("time[data-checked]");
    const stale = byId("rescanarr-stale");
    if (lastCheck && stale) stale.hidden = Date.now() / 1000 - Number(lastCheck.dataset.checked) <= 150;
  }

  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    const request = requestNumber;
    try {
      const response = await fetch(location.href, {cache: "no-store"});
      if (!response.ok) return;
      const updated = new DOMParser().parseFromString(await response.text(), "text/html")
        .getElementById("rescanarr-progress");
      if (!updated) return;
      let filters;
      withScrollAnchor(() => {
        updateDashboard(updated);
        filters = showSummary();
      });
      if (request === requestNumber) await loadOutcomes(filters, false);
    } catch (_) {
      // Keep the current report visible during a temporary connection failure.
    } finally {
      updateStaleStatus();
      refreshing = false;
    }
  }

  dashboard.addEventListener("change", event => {
    if (event.target !== selector()) return;
    state.pass = selector().value;
    loadOutcomes(showSummary(), true);
  });
  dashboard.addEventListener("toggle", event => {
    const details = event.target;
    if (details.nodeName !== "DETAILS" || !details.dataset.key || !details.isConnected) return;
    if (details.open) state.opened.add(details.dataset.key);
    else state.opened.delete(details.dataset.key);
    save();
  }, true);
  window.addEventListener("scroll", () => {
    if (restoring || scrollFrame) return;
    scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0;
      state.scroll = scrollY;
      save();
    });
  }, {passive: true});
  window.addEventListener("pagehide", () => {
    if (!restoring) state.scroll = scrollY;
    save();
  });
  updateStaleStatus();
  loadOutcomes(showSummary(), true).finally(() => requestAnimationFrame(() => {
    scrollTo(0, state.scroll);
    restoring = false;
  }));
  setInterval(refresh, 60000);
})();
