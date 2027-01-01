/**
 * Latest Minerals News — Client Interaction Controller
 *
 * Powers both the live Flask dashboard and standalone/GitHub Pages HTML builds
 * with zero external JS dependencies.
 */

(function () {
    "use strict";

    const THEME_STORAGE_KEY = "miningPulseTheme";

    const filterState = {
        pillar: "all",
        alertsOnly: false,
        highImpactOnly: false,
        query: ""
    };

    let scanPollTimer = null;

    function safeGetStorage(key) {
        try {
            return window.localStorage.getItem(key);
        } catch (_err) {
            return null;
        }
    }

    function safeSetStorage(key, value) {
        try {
            window.localStorage.setItem(key, value);
        } catch (_err) {}
    }

    function applyTheme(theme, persist) {
        const normalised = theme === "dark" ? "dark" : "light";
        document.documentElement.setAttribute("data-theme", normalised);

        const themeBtn = document.getElementById("themeToggleBtn");
        if (themeBtn) {
            themeBtn.setAttribute("aria-pressed", normalised === "dark" ? "true" : "false");
            themeBtn.textContent = normalised === "dark" ? "Light desk" : "Night desk";
        }

        if (persist) {
            safeSetStorage(THEME_STORAGE_KEY, normalised);
        }
    }

    function initTheme() {
        applyTheme(safeGetStorage(THEME_STORAGE_KEY) || "light", false);
        const themeBtn = document.getElementById("themeToggleBtn");
        if (themeBtn) {
            themeBtn.addEventListener("click", function () {
                const current = document.documentElement.getAttribute("data-theme") || "light";
                applyTheme(current === "dark" ? "light" : "dark", true);
            });
        }
    }

    function matchesSecondaryFilters(card) {
        if (filterState.alertsOnly && card.getAttribute("data-alert") !== "true") {
            return false;
        }
        if (filterState.highImpactOnly && card.getAttribute("data-impact") !== "High") {
            return false;
        }
        if (filterState.query) {
            const blob = card.getAttribute("data-search-text") || "";
            if (blob.indexOf(filterState.query) === -1) {
                return false;
            }
        }
        return true;
    }

    function applyStoryFilters() {
        const cards = Array.prototype.slice.call(document.querySelectorAll(".story-entry"));
        if (cards.length === 0) {
            return;
        }

        const pillarCounts = {
            all: 0,
            critical_minerals: 0,
            gold: 0,
            industrial_minerals: 0,
            mining_broad: 0
        };

        let visibleCount = 0;

        cards.forEach(function (card) {
            const cardPillar = card.getAttribute("data-pillar") || "mining_broad";
            const passesSecondary = matchesSecondaryFilters(card);

            if (passesSecondary) {
                pillarCounts.all += 1;
                if (Object.prototype.hasOwnProperty.call(pillarCounts, cardPillar)) {
                    pillarCounts[cardPillar] += 1;
                }
            }

            const passesPillar = filterState.pillar === "all" || cardPillar === filterState.pillar;
            const isVisible = passesSecondary && passesPillar;
            card.hidden = !isVisible;
            if (isVisible) {
                visibleCount += 1;
            }
        });

        document.querySelectorAll(".filter-tab").forEach(function (tab) {
            const tabPillar = tab.getAttribute("data-pillar") || "all";
            const active = tabPillar === filterState.pillar;
            tab.classList.toggle("is-active", active);
            tab.setAttribute("aria-selected", active ? "true" : "false");
            const countEl = tab.querySelector(".tab-num");
            if (countEl && Object.prototype.hasOwnProperty.call(pillarCounts, tabPillar)) {
                countEl.textContent = String(pillarCounts[tabPillar]);
            }
        });

        document.querySelectorAll(".sector-col").forEach(function (col) {
            col.classList.toggle("is-active", col.getAttribute("data-pillar-target") === filterState.pillar);
        });

        document.querySelectorAll(".watchlist-link").forEach(function (link) {
            const q = (link.getAttribute("data-watch-query") || "").toLowerCase();
            link.classList.toggle("is-active", q.length > 0 && filterState.query === q);
        });

        const highCheck = document.getElementById("highImpactCheck");
        if (highCheck) {
            highCheck.checked = filterState.highImpactOnly;
        }
        const alertsCheck = document.getElementById("alertsCheck");
        if (alertsCheck) {
            alertsCheck.checked = filterState.alertsOnly;
        }
        const filterToAlertsBtn = document.getElementById("filterToAlertsBtn");
        if (filterToAlertsBtn) {
            filterToAlertsBtn.textContent = filterState.alertsOnly
                ? "Showing alerts only (show all)"
                : "Filter feed to alerts";
        }

        const visibleCountEl = document.getElementById("visibleStoryCount");
        if (visibleCountEl) {
            visibleCountEl.textContent =
                "Showing " + visibleCount + " of " + cards.length + " developments";
        }

        const hasActiveFilter =
            filterState.pillar !== "all" ||
            filterState.alertsOnly ||
            filterState.highImpactOnly ||
            filterState.query.length > 0;

        const resetBtn = document.getElementById("resetFiltersBtn");
        if (resetBtn) {
            resetBtn.hidden = !hasActiveFilter;
        }

        const noMatchEl = document.getElementById("noMatchingStories");
        if (noMatchEl) {
            noMatchEl.hidden = visibleCount > 0;
        }
    }

    function resetAllFilters() {
        filterState.pillar = "all";
        filterState.alertsOnly = false;
        filterState.highImpactOnly = false;
        filterState.query = "";
        const searchInput = document.getElementById("storySearchInput");
        if (searchInput) {
            searchInput.value = "";
        }
        applyStoryFilters();
    }

    function initFilterControls() {
        document.querySelectorAll(".filter-tab").forEach(function (tab) {
            tab.addEventListener("click", function () {
                filterState.pillar = tab.getAttribute("data-pillar") || "all";
                applyStoryFilters();
            });
        });

        document.querySelectorAll(".sector-col").forEach(function (col) {
            col.addEventListener("click", function () {
                const target = col.getAttribute("data-pillar-target") || "all";
                filterState.pillar = filterState.pillar === target ? "all" : target;
                applyStoryFilters();
            });
        });

        const highCheck = document.getElementById("highImpactCheck");
        if (highCheck) {
            highCheck.addEventListener("change", function () {
                filterState.highImpactOnly = highCheck.checked;
                applyStoryFilters();
            });
        }

        const alertsCheck = document.getElementById("alertsCheck");
        if (alertsCheck) {
            alertsCheck.addEventListener("change", function () {
                filterState.alertsOnly = alertsCheck.checked;
                applyStoryFilters();
            });
        }

        const filterToAlertsBtn = document.getElementById("filterToAlertsBtn");
        if (filterToAlertsBtn) {
            filterToAlertsBtn.addEventListener("click", function () {
                filterState.alertsOnly = !filterState.alertsOnly;
                applyStoryFilters();
            });
        }

        const searchInput = document.getElementById("storySearchInput");
        if (searchInput) {
            searchInput.addEventListener("input", function () {
                filterState.query = searchInput.value.trim().toLowerCase();
                applyStoryFilters();
            });
        }

        document.querySelectorAll(".watchlist-link").forEach(function (link) {
            link.addEventListener("click", function () {
                const target = (link.getAttribute("data-watch-query") || "").trim();
                if (!target) {
                    return;
                }
                if (filterState.query === target.toLowerCase()) {
                    filterState.query = "";
                    if (searchInput) searchInput.value = "";
                } else {
                    filterState.pillar = "all";
                    filterState.query = target.toLowerCase();
                    if (searchInput) searchInput.value = target;
                }
                applyStoryFilters();
            });
        });

        document.querySelectorAll("[data-jump-card]").forEach(function (jumpLink) {
            jumpLink.addEventListener("click", function () {
                const cardId = jumpLink.getAttribute("data-jump-card");
                const targetCard = cardId ? document.getElementById(cardId) : null;
                if (targetCard && targetCard.hidden) {
                    resetAllFilters();
                }
            });
        });

        document.querySelectorAll('[data-action="reset-filters"]').forEach(function (btn) {
            btn.addEventListener("click", resetAllFilters);
        });
    }

    function initFeedHealthDrawer() {
        const toggleBtn = document.getElementById("feedHealthToggleBtn");
        const drawer = document.getElementById("feedHealthDrawer");
        if (toggleBtn && drawer) {
            toggleBtn.addEventListener("click", function () {
                const opening = drawer.hidden;
                drawer.hidden = !opening;
                toggleBtn.setAttribute("aria-expanded", opening ? "true" : "false");
            });
        }

        document.querySelectorAll(".source-toggle-btn").forEach(function (btn) {
            btn.addEventListener("click", async function () {
                const sourceId = btn.getAttribute("data-source-id");
                if (!sourceId) return;
                btn.disabled = true;
                try {
                    const resp = await fetch("/api/sources/toggle", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ sourceId: sourceId })
                    });
                    if (!resp.ok) throw new Error("HTTP " + resp.status);
                    const payload = await resp.json();
                    const isEnabled = Boolean(payload.enabled);
                    btn.setAttribute("data-enabled", isEnabled ? "true" : "false");
                    btn.textContent = isEnabled ? "Enabled" : "Paused";
                    const counter = document.getElementById("enabledSourcesCount");
                    if (counter && typeof payload.enabledCount === "number") {
                        counter.textContent = String(payload.enabledCount);
                    }
                } catch (err) {
                    console.error("Failed to toggle source status:", err);
                } finally {
                    btn.disabled = false;
                }
            });
        });
    }

    function initEditionSelector() {
        const editionSelect = document.getElementById("editionSelect");
        if (!editionSelect) {
            return;
        }
        editionSelect.addEventListener("change", function () {
            const selectedOption = editionSelect.options[editionSelect.selectedIndex];
            const staticUrl = selectedOption ? selectedOption.getAttribute("data-static-url") : null;
            if (staticUrl) {
                window.location.href = staticUrl;
                return;
            }
            const runId = editionSelect.value;
            window.location.href = runId ? "/?run_id=" + encodeURIComponent(runId) : "/";
        });
    }

    function computeStageProgressPercent(stage) {
        const lower = (stage || "").toLowerCase();
        if (lower.indexOf("init") !== -1 || lower.indexOf("source") !== -1) return 14;
        if (lower.indexOf("fetch") !== -1 || lower.indexOf("poll") !== -1) return 32;
        if (lower.indexOf("dedup") !== -1 || lower.indexOf("filter") !== -1) return 48;
        if (lower.indexOf("enrich") !== -1 || lower.indexOf("article") !== -1) return 64;
        if (lower.indexOf("summar") !== -1 || lower.indexOf("gemini") !== -1) return 84;
        if (lower.indexOf("render") !== -1 || lower.indexOf("report") !== -1) return 95;
        if (lower.indexOf("complet") !== -1 || lower.indexOf("done") !== -1) return 100;
        return 25;
    }

    function renderScanProgress(status) {
        const panel = document.getElementById("scanProgressPanel");
        const stageEl = document.getElementById("scanStageLabel");
        const detailEl = document.getElementById("scanDetailLabel");
        const fillEl = document.getElementById("scanProgressFill");
        const scanBtn = document.getElementById("scanNowBtn");
        const errorBox = document.getElementById("scanErrorBanner");

        if (status.error && errorBox) {
            errorBox.textContent = "Scan error: " + status.error;
            errorBox.hidden = false;
        }

        if (status.running) {
            if (panel) panel.hidden = false;
            if (scanBtn) {
                scanBtn.disabled = true;
                scanBtn.textContent = "Scanning feeds…";
            }
            if (stageEl) stageEl.textContent = status.stage || "Scanning";
            if (detailEl) detailEl.textContent = status.detail || "Polling verified mining RSS feeds…";
            if (fillEl) fillEl.style.width = computeStageProgressPercent(status.stage) + "%";
        } else if (scanBtn) {
            scanBtn.disabled = false;
            scanBtn.textContent = "↻ Scan now";
        }
    }

    function startScanPolling() {
        if (scanPollTimer !== null) return;
        scanPollTimer = window.setInterval(async function () {
            try {
                const resp = await fetch("/api/scan/status", { cache: "no-store" });
                if (!resp.ok) return;
                const status = await resp.json();
                renderScanProgress(status);
                if (!status.running) {
                    window.clearInterval(scanPollTimer);
                    scanPollTimer = null;
                    if (!status.error) {
                        window.location.href = "/";
                    } else {
                        const panel = document.getElementById("scanProgressPanel");
                        if (panel) panel.hidden = true;
                    }
                }
            } catch (err) {
                console.error("Status poll failed:", err);
            }
        }, 1000);
    }

    function initScanTrigger() {
        const scanBtn = document.getElementById("scanNowBtn");
        if (!scanBtn) return;

        scanBtn.addEventListener("click", async function () {
            const errorBox = document.getElementById("scanErrorBanner");
            if (errorBox) errorBox.hidden = true;
            renderScanProgress({
                running: true,
                stage: "Initialising",
                detail: "Starting mining intelligence scan pipeline…",
                lastRunId: null,
                error: null
            });

            try {
                const resp = await fetch("/api/scan", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({})
                });
                if (resp.ok || resp.status === 409) {
                    renderScanProgress(await resp.json());
                    startScanPolling();
                } else {
                    const errPayload = await resp.json().catch(function () {
                        return { error: "HTTP " + resp.status };
                    });
                    renderScanProgress({
                        running: false,
                        stage: "Failed",
                        detail: "",
                        lastRunId: null,
                        error: errPayload.error || "Unable to start scan."
                    });
                }
            } catch (err) {
                renderScanProgress({
                    running: false,
                    stage: "Failed",
                    detail: "",
                    lastRunId: null,
                    error: err && err.message ? err.message : "Network error starting scan."
                });
            }
        });

        if (window.__INITIAL_SCAN_RUNNING__ === true) {
            startScanPolling();
        }
    }

    function bootstrapApp() {
        initTheme();
        initFilterControls();
        initFeedHealthDrawer();
        initEditionSelector();
        initScanTrigger();
        applyStoryFilters();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bootstrapApp);
    } else {
        bootstrapApp();
    }
})();
