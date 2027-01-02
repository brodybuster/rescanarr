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
    activity: ["searches", "downloads", "imports"].includes(stored?.activity) ? stored.activity : "searches",
    expandedActivity: new Set(Array.isArray(stored?.expandedActivity) ? stored.expandedActivity : []),
    scroll: Number.isFinite(stored?.scroll) ? stored.scroll : 0
  };
  let restoring = true;
  let requestNumber = 0;
  let refreshing = false;
  let scrollFrame;
  let loadedReport;
  history.scrollRestoration = "manual";

  function save() {
    try {
      sessionStorage.setItem(storageKey, JSON.stringify({
        ...state, opened: [...state.opened], expandedActivity: [...state.expandedActivity]
      }));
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

  const reportGroups = {
    download_failure: ["Download Failures", "A download or post-processing attempt failed."],
    posting_failure: ["NZB or Indexer Fetch Failures", "The NZB could not be retrieved from the indexer."],
    no_eligible_release: ["No Eligible Release", "No release met the recovery rules for this movie.",
                          "No release qualified as an upgrade for this movie."],
    no_search_results: ["No Search Results", "Radarr returned no releases for the movie."],
    candidate_found: ["Candidates Found in Search-Only Execution", "A release matched during a search-only run."],
    search_error: ["Search Errors", "Rescanarr could not complete the search."],
    unresolved: ["Unconfirmed Submissions or Imports", "The final download or import result could not be confirmed."],
    incorrect_movie_import: ["Incorrect Import Destination", "Radarr imported a download into a different movie."],
    removed: ["Removed from Radarr", "Movies removed from Radarr since this snapshot.",
              "Kept in this pass’s history. No further searches."],
    excluded: ["Excluded", "Movies skipped under the rules for this pass."],
    exhausted_candidates: ["Eligible Postings Exhausted", "No further eligible posting was available to try."],
    other_review: ["Other Recorded Outcomes", "Open a movie’s history to see its recorded outcome."],
    outstanding: ["Outstanding Downloads", "Submitted work still awaiting a download or import result."],
    verified_import: ["Verified Imports", "Radarr confirmed the import for the intended movie."],
    native_retry: ["Radarr Native Retry", "Rescanarr is waiting for Radarr’s own retry to finish."]
  };

  function outcomeGroup(movies, filters, review) {
    const section = document.createElement("section");
    section.dataset.key = review ? "needs-review" : "other-outcomes";
    const title = document.createElement("h3");
    title.textContent = review ? "Needs Review" : "Other Outcomes";
    section.append(title);
    const mode = filters.get("mode");
    for (const [category, [label, description, upgradeDescription = description]] of Object.entries(reportGroups)) {
      const group = movies.filter(movie => movie.needs_review === review && movie.category === category);
      if (!group.length) continue;
      const details = document.createElement("details");
      details.dataset.key = `${mode}:${filters.get("pass_id")}:${section.dataset.key}:${category}`;
      details.open = state.opened.has(details.dataset.key);
      const heading = document.createElement("summary");
      const caption = document.createElement("span");
      caption.textContent = label;
      const explanation = document.createElement("span");
      explanation.className = "report-description";
      explanation.textContent = mode === "upgrade" ? upgradeDescription : description;
      caption.append(explanation);
      const count = document.createElement("span");
      count.className = "report-count";
      count.textContent = new Intl.NumberFormat(document.documentElement.lang).format(group.length);
      heading.append(caption, count);
      details.dataset.category = category;
      const list = document.createElement("ul");
      details.append(heading, list);
      for (const movie of group) {
        const item = document.createElement("li");
        item.dataset.key = String(movie.movie_id);
        const links = document.createElement("div");
        links.className = "report-movie-links";
        const removed = movie.category === "removed";
        const title = document.createElement(removed ? "span" : "a");
        title.textContent = movie.title;
        if (!removed) {
          title.href = `radarr/movie/${movie.movie_id}`;
          title.target = "_blank";
          title.rel = "noopener noreferrer";
        }
        const detailsLink = document.createElement("a");
        detailsLink.className = "movie-details";
        detailsLink.href = `api/v1/movies/${movie.movie_id}/attempts?${filters}`;
        detailsLink.target = "_blank";
        detailsLink.rel = "noopener noreferrer";
        detailsLink.textContent = "Details";
        detailsLink.setAttribute("aria-label", `Details for ${movie.title}`);
        links.append(title, detailsLink);
        item.append(links);
        if (movie.attempts.length) {
          const attempts = document.createElement("ul");
          for (const attempt of movie.attempts) {
            const row = document.createElement("li");
            row.dataset.key = String(attempt.id);
            row.textContent = [attempt.title, attempt.state.split("_").map(word => word.charAt(0).toUpperCase() + word.slice(1)).join(" ")]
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
    for (const link of dashboard.querySelectorAll(".history-links a")) {
      const [path, query] = link.getAttribute("href").split("?");
      const params = new URLSearchParams(query);
      params.set("mode", mode);
      params.set("pass_id", pass);
      link.setAttribute("href", `${path}?${params}`);
    }
    return filters;
  }

  function renderOutcomes() {
    if (!loadedReport?.target.isConnected) return;
    const {target, filters, movies} = loadedReport;
    const incoming = document.createDocumentFragment();
    for (const review of [true, false]) {
      const group = outcomeGroup(movies, filters, review);
      if (group) incoming.append(group);
    }
    withScrollAnchor(() => syncOutcomes(target, incoming));
  }

  function showActivity() {
    for (const tab of dashboard.querySelectorAll("[data-activity-tab]")) {
      tab.setAttribute("aria-pressed", String(tab.dataset.activityTab === state.activity));
    }
    for (const panel of dashboard.querySelectorAll("[data-activity-panel]")) {
      const key = panel.dataset.activityPanel;
      const expanded = state.expandedActivity.has(key);
      panel.hidden = key !== state.activity;
      for (const row of panel.querySelectorAll("[data-extra]")) row.hidden = !expanded;
      const button = panel.querySelector(".show-activity");
      if (button) {
        button.setAttribute("aria-expanded", String(expanded));
        button.textContent = expanded ? "Show Fewer" : "Show More";
      }
    }
  }

  async function jumpToReport(link) {
    const select = selector();
    if (!select) return;
    state.pass = link.dataset.pass;
    const filters = showSummary();
    if (await loadOutcomes(filters, true)) {
      const target = link.dataset.report === "needs-review"
        ? byId("history-outcomes").querySelector('[data-key="needs-review"] h3')
        : byId("history-outcomes").querySelector(`details[data-category="${link.dataset.report}"]`);
      if (target?.nodeName === "DETAILS") target.open = true;
      const heading = target?.querySelector("summary") || target || byId("pass-reports").querySelector("h2");
      heading.tabIndex = heading.nodeName === "SUMMARY" ? 0 : -1;
      heading.focus({preventScroll: true});
      heading.scrollIntoView({block: "start"});
    }
  }

  async function loadOutcomes(filters, changing) {
    const target = byId("history-outcomes");
    if (!filters || !target) return;
    const request = ++requestNumber;
    if (changing || !target.childElementCount && !target.textContent) {
      loadedReport = null;
      target.textContent = "Loading Pass Outcomes";
    }
    try {
      const response = await fetch("api/v1/dashboard/outcomes?" + filters, {cache: "no-store"});
      if (!response.ok) throw Error(response.status);
      const report = await response.json();
      if (request !== requestNumber || !target.isConnected) return;
      loadedReport = {target, filters, movies: report.movies};
      renderOutcomes();
      return true;
    } catch (_) {
      if (request === requestNumber && !target.childElementCount) target.textContent = "Could not load the pass report.";
    }
  }

  function updateDashboard(incoming) {
    for (const source of incoming.querySelectorAll("[data-live]")) {
      const current = dashboard.querySelector(`[data-live="${source.dataset.live}"]`);
      if (!current || current.isEqualNode(source)) continue;
      const focused = document.activeElement;
      const restoreButton = current.contains(focused) && focused.matches(".show-activity");
      if (current.contains(focused) && !restoreButton) continue;
      current.replaceWith(source);
      if (restoreButton) (source.querySelector(".show-activity") ||
        dashboard.querySelector(`[data-activity-tab="${state.activity}"]`))?.focus({preventScroll: true});
    }
    showActivity();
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

  dashboard.addEventListener("click", event => {
    const reportLink = event.target.closest("[data-report]");
    if (reportLink && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
      event.preventDefault();
      jumpToReport(reportLink);
      return;
    }
    const tab = event.target.closest("[data-activity-tab]");
    if (tab) {
      state.activity = tab.dataset.activityTab;
    } else if (event.target.closest(".show-activity")) {
      if (state.expandedActivity.has(state.activity)) state.expandedActivity.delete(state.activity);
      else state.expandedActivity.add(state.activity);
    } else {
      return;
    }
    showActivity();
    save();
  });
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
  showActivity();
  updateStaleStatus();
  loadOutcomes(showSummary(), true).finally(() => requestAnimationFrame(() => {
    scrollTo(0, state.scroll);
    restoring = false;
  }));
  setInterval(refresh, 60000);
})();
