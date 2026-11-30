/**
 * Mining & Critical Minerals Intelligence Pulse — Client Interaction Controller
 *
 * Why a single vanilla JS controller powers both Dashboard & Standalone HTML:
 * - Keeping zero external JS runtime dependencies guarantees that exported
 *   standalone `.html` briefings work 100% offline from disk or email attachments
 *   with identical filtering, search, commodity tag drills, and dark mode.
 * - Server-connected actions (Scan Now polling, Edition switching, Source toggling)
 *   progressively enhance when their DOM controls are present in Flask mode.
 */

(function () {
    "use strict";

    const THEME_STORAGE_KEY = "miningPulseTheme";

    /**
     * Active client-side filter state across pillar tabs, materiality, commodity
     * tag chips, and instant full-text search.
     */
    const filterState = {
        pillar: "all",
        alertsOnly: false,
        highImpactOnly: false,
        commodity: null,
        query: ""
    };

    let scanPollTimer = null;

    /**
     * Safely read a key from localStorage without throwing in restricted `file://`
     * standalone contexts.
     * @param {string} key - Storage key to retrieve.
     * @returns {string|null} Stored value or null if unavailable.
     */
    function safeGetStorage(key) {
        try {
            return window.localStorage.getItem(key);
        } catch (_err) {
            return null;
        }
    }

    /**
     * Safely persist a key-value pair to localStorage.
     * @param {string} key - Storage key to write.
     * @param {string} value - Value to store.
     * @returns {void}
     */
    function safeSetStorage(key, value) {
        try {
            window.localStorage.setItem(key, value);
        } catch (_err) {
            /* Ignore storage errors in sandboxed standalone viewers */
        }
    }

    /**
     * Apply either "light" or "dark" editorial theme to the root document element
     * and synchronise the toggle button copy.
     * @param {string} theme - Target theme ("light" or "dark").
     * @param {boolean} persist - Whether to save the user's preference.
     * @returns {void}
     */
    function applyTheme(theme, persist) {
        const normalisedTheme = theme === "dark" ? "dark" : "light";
        document.documentElement.setAttribute("data-theme", normalisedTheme);

        const themeBtn = document.getElementById("themeToggleBtn");
        if (themeBtn) {
            themeBtn.setAttribute("aria-pressed", normalisedTheme === "dark" ? "true" : "false");
            themeBtn.textContent = normalisedTheme === "dark" ? "☀ Light Desk" : "☾ Night Desk";
        }

        if (persist) {
            safeSetStorage(THEME_STORAGE_KEY, normalisedTheme);
        }
    }

    /**
     * Initialise theme preference from localStorage (falling back to warm editorial
     * light palette by default as specified for the briefing aesthetic).
     * @returns {void}
     */
    function initTheme() {
        const savedTheme = safeGetStorage(THEME_STORAGE_KEY);
        applyTheme(savedTheme || "light", false);

        const themeBtn = document.getElementById("themeToggleBtn");
        if (themeBtn) {
            themeBtn.addEventListener("click", function () {
                const currentTheme = document.documentElement.getAttribute("data-theme") || "light";
                applyTheme(currentTheme === "dark" ? "light" : "dark", true);
            });
        }
    }

    /**
     * Evaluate whether a story card matches the secondary filters (High Impact,
     * active commodity tag, and search query), independent of pillar selection,
     * so pillar tabs can display accurate live counts!
     * @param {HTMLElement} card - Story card DOM element.
     * @returns {boolean} True when the card passes non-pillar filters.
     */
    function matchesSecondaryFilters(card) {
        if (filterState.alertsOnly) {
            if (card.getAttribute("data-alert") !== "true") {
                return false;
            }
        }

        if (filterState.highImpactOnly) {
            const impact = card.getAttribute("data-impact") || "";
            if (impact !== "High") {
                return false;
            }
        }

        if (filterState.commodity) {
            const rawCommodities = card.getAttribute("data-commodities") || "";
            const commodities = rawCommodities.split("|").filter(Boolean);
            const targetLower = filterState.commodity.toLowerCase();
            const hasCommodity = commodities.some(function (c) {
                return c.toLowerCase() === targetLower;
            });
            if (!hasCommodity) {
                return false;
            }
        }

        if (filterState.query) {
            const searchable = card.getAttribute("data-search-text") || "";
            if (searchable.indexOf(filterState.query) === -1) {
                return false;
            }
        }

        return true;
    }

    /**
     * Apply the current `filterState` across all `.story-card` elements, updating
     * pillar tab counts, active visual states, visible result totals, and empty-filter
     * messaging in a single synchronous pass.
     * @returns {void}
     */
    function applyStoryFilters() {
        const cards = Array.prototype.slice.call(document.querySelectorAll(".story-card"));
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

        /* Synchronise Pillar Filter Tabs & Live Counts */
        document.querySelectorAll(".pillar-tab").forEach(function (tab) {
            const tabPillar = tab.getAttribute("data-pillar") || "all";
            const isActive = tabPillar === filterState.pillar;
            tab.classList.toggle("is-active", isActive);
            tab.setAttribute("aria-selected", isActive ? "true" : "false");

            const countEl = tab.querySelector(".tab-count");
            if (countEl && Object.prototype.hasOwnProperty.call(pillarCounts, tabPillar)) {
                countEl.textContent = String(pillarCounts[tabPillar]);
            }
        });

        /* Synchronise Executive Briefing Sector Pulse Cards active highlight */
        document.querySelectorAll(".sector-pulse-card").forEach(function (pulseCard) {
            const pulsePillar = pulseCard.getAttribute("data-pillar-target") || "";
            pulseCard.classList.toggle("is-active-filter", pulsePillar === filterState.pillar);
        });

        /* Synchronise News Alerts & High Impact button states */
        const alertsOnlyBtn = document.getElementById("alertsOnlyToggle");
        if (alertsOnlyBtn) {
            alertsOnlyBtn.setAttribute("aria-pressed", filterState.alertsOnly ? "true" : "false");
        }
        const filterToAlertsBtn = document.getElementById("filterToAlertsBtn");
        if (filterToAlertsBtn) {
            filterToAlertsBtn.textContent = filterState.alertsOnly
                ? "Showing Alerts Only (Show All)"
                : "Filter Feed to Alerts";
        }

        const highImpactBtn = document.getElementById("highImpactToggle");
        if (highImpactBtn) {
            highImpactBtn.setAttribute("aria-pressed", filterState.highImpactOnly ? "true" : "false");
        }

        /* Synchronise Commodity Tag Chips in Toolbar */
        document.querySelectorAll(".commodity-filter-chip").forEach(function (chip) {
            const chipCommodity = chip.getAttribute("data-commodity") || "";
            const isChipActive =
                filterState.commodity !== null &&
                chipCommodity.toLowerCase() === filterState.commodity.toLowerCase();
            chip.classList.toggle("is-active", isChipActive);
            chip.setAttribute("aria-pressed", isChipActive ? "true" : "false");
        });

        /* Update Visible Counter & Reset Button */
        const visibleCountEl = document.getElementById("visibleStoryCount");
        if (visibleCountEl) {
            visibleCountEl.textContent =
                "Showing " + visibleCount + " of " + cards.length + " developments";
        }

        const hasActiveFilter =
            filterState.pillar !== "all" ||
            filterState.alertsOnly ||
            filterState.highImpactOnly ||
            filterState.commodity !== null ||
            filterState.query.length > 0;

        const resetBtn = document.getElementById("resetFiltersBtn");
        if (resetBtn) {
            resetBtn.hidden = !hasActiveFilter;
        }

        const searchClearBtn = document.getElementById("searchClearBtn");
        if (searchClearBtn) {
            searchClearBtn.hidden = filterState.query.length === 0;
        }

        /* Toggle Zero-Match Filter Empty Card */
        const noMatchCard = document.getElementById("noMatchingStories");
        if (noMatchCard) {
            noMatchCard.hidden = visibleCount > 0;
        }
    }

    /**
     * Reset all story filters back to the full unfiltered edition view.
     * @returns {void}
     */
    function resetAllFilters() {
        filterState.pillar = "all";
        filterState.alertsOnly = false;
        filterState.highImpactOnly = false;
        filterState.commodity = null;
        filterState.query = "";

        const searchInput = document.getElementById("storySearchInput");
        if (searchInput) {
            searchInput.value = "";
        }

        applyStoryFilters();
    }

    /**
     * Bind event listeners for Pillar Tabs, Sector Pulse Cards, High Impact toggle,
     * Commodity Tag Chips (both toolbar and card-inline), and Instant Search.
     * @returns {void}
     */
    function initFilterControls() {
        document.querySelectorAll(".pillar-tab").forEach(function (tab) {
            tab.addEventListener("click", function () {
                filterState.pillar = tab.getAttribute("data-pillar") || "all";
                applyStoryFilters();
            });
        });

        /* Clicking a Sector Pulse Card toggles quick-filtering to that pillar */
        document.querySelectorAll(".sector-pulse-card").forEach(function (pulseCard) {
            pulseCard.addEventListener("click", function () {
                const targetPillar = pulseCard.getAttribute("data-pillar-target");
                if (!targetPillar) {
                    return;
                }
                filterState.pillar = filterState.pillar === targetPillar ? "all" : targetPillar;
                applyStoryFilters();
            });
        });

        const alertsOnlyBtn = document.getElementById("alertsOnlyToggle");
        if (alertsOnlyBtn) {
            alertsOnlyBtn.addEventListener("click", function () {
                filterState.alertsOnly = !filterState.alertsOnly;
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

        /* Clicking a monitored watchlist target chip searches for that company/project */
        document.querySelectorAll(".watchlist-target-chip").forEach(function (chip) {
            chip.addEventListener("click", function () {
                const targetQuery = (chip.getAttribute("data-watchlist-query") || "").trim();
                if (!targetQuery) {
                    return;
                }
                const searchBox = document.getElementById("storySearchInput");
                if (filterState.query === targetQuery.toLowerCase()) {
                    filterState.query = "";
                    if (searchBox) {
                        searchBox.value = "";
                    }
                } else {
                    filterState.pillar = "all";
                    filterState.query = targetQuery.toLowerCase();
                    if (searchBox) {
                        searchBox.value = targetQuery;
                    }
                }
                applyStoryFilters();
            });
        });

        /* Ensure 'Read summary ↓' jump links reveal the target card even if another filter hid it */
        document.querySelectorAll("[data-jump-card]").forEach(function (jumpLink) {
            jumpLink.addEventListener("click", function () {
                const cardId = jumpLink.getAttribute("data-jump-card");
                const targetCard = cardId ? document.getElementById(cardId) : null;
                if (targetCard && targetCard.hidden) {
                    resetAllFilters();
                }
            });
        });

        const highImpactBtn = document.getElementById("highImpactToggle");
        if (highImpactBtn) {
            highImpactBtn.addEventListener("click", function () {
                filterState.highImpactOnly = !filterState.highImpactOnly;
                applyStoryFilters();
            });
        }

        /* Toolbar commodity filter chips */
        document.querySelectorAll(".commodity-filter-chip").forEach(function (chip) {
            chip.addEventListener("click", function () {
                const selected = chip.getAttribute("data-commodity") || "";
                if (!selected) {
                    return;
                }
                if (
                    filterState.commodity &&
                    filterState.commodity.toLowerCase() === selected.toLowerCase()
                ) {
                    filterState.commodity = null;
                } else {
                    filterState.commodity = selected;
                }
                applyStoryFilters();
            });
        });

        /* Inline commodity chips inside Story Cards also drill into that commodity */
        document.querySelectorAll(".story-commodity-chip").forEach(function (inlineChip) {
            inlineChip.addEventListener("click", function () {
                const selected = inlineChip.getAttribute("data-commodity") || "";
                if (!selected) {
                    return;
                }
                if (
                    filterState.commodity &&
                    filterState.commodity.toLowerCase() === selected.toLowerCase()
                ) {
                    filterState.commodity = null;
                } else {
                    filterState.commodity = selected;
                }
                applyStoryFilters();
            });
        });

        const searchInput = document.getElementById("storySearchInput");
        if (searchInput) {
            searchInput.addEventListener("input", function () {
                filterState.query = searchInput.value.trim().toLowerCase();
                applyStoryFilters();
            });
        }

        const searchClearBtn = document.getElementById("searchClearBtn");
        if (searchClearBtn && searchInput) {
            searchClearBtn.addEventListener("click", function () {
                searchInput.value = "";
                filterState.query = "";
                searchInput.focus();
                applyStoryFilters();
            });
        }

        document.querySelectorAll("[data-action='reset-filters']").forEach(function (btn) {
            btn.addEventListener("click", resetAllFilters);
        });
    }

    /**
     * Wire up the collapsible Feed Health & Sources drawer and, when running inside
     * the interactive Flask dashboard, the per-source enable/disable toggle buttons.
     * @returns {void}
     */
    function initFeedHealthDrawer() {
        const drawerToggle = document.getElementById("feedHealthToggleBtn");
        const drawer = document.getElementById("feedHealthDrawer");

        if (drawerToggle && drawer) {
            drawerToggle.addEventListener("click", function () {
                const willOpen = drawer.hidden;
                drawer.hidden = !willOpen;
                drawerToggle.setAttribute("aria-expanded", willOpen ? "true" : "false");
            });
        }

        /* Source enable/disable toggles (present in Flask dashboard mode) */
        document.querySelectorAll(".source-toggle-btn").forEach(function (btn) {
            btn.addEventListener("click", async function () {
                const sourceId = btn.getAttribute("data-source-id");
                if (!sourceId) {
                    return;
                }

                btn.disabled = true;
                try {
                    const response = await fetch("/api/sources/toggle", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ sourceId: sourceId })
                    });
                    if (!response.ok) {
                        throw new Error("HTTP " + response.status);
                    }
                    const payload = await response.json();
                    const isEnabled = Boolean(payload.enabled);
                    btn.setAttribute("data-enabled", isEnabled ? "true" : "false");
                    btn.textContent = isEnabled ? "Enabled" : "Paused";

                    const enabledCounter = document.getElementById("enabledSourcesCount");
                    if (enabledCounter && typeof payload.enabledCount === "number") {
                        enabledCounter.textContent = String(payload.enabledCount);
                    }
                } catch (err) {
                    console.error("Failed to toggle source status:", err);
                } finally {
                    btn.disabled = false;
                }
            });
        });
    }

    /**
     * Wire up the Edition Archive `<select>` dropdown for 1-click historical switching
     * across both Flask query routes (`/?run_id=N`) and static GitHub Pages builds
     * (`data-static-url` pointing to pre-rendered `editions/edition_N.html` files).
     * @returns {void}
     */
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
            if (runId) {
                window.location.href = "/?run_id=" + encodeURIComponent(runId);
            } else {
                window.location.href = "/";
            }
        });
    }

    /**
     * Map pipeline stage names to an intuitive progress bar percentage so analysts
     * receive clear visual feedback while feeds are polled and summarised.
     * @param {string} stage - Current backend pipeline stage label.
     * @returns {number} Percentage width between 12 and 100.
     */
    function computeStageProgressPercent(stage) {
        const lower = (stage || "").toLowerCase();
        if (lower.indexOf("init") !== -1 || lower.indexOf("source") !== -1) {
            return 14;
        }
        if (lower.indexOf("fetch") !== -1 || lower.indexOf("poll") !== -1) {
            return 32;
        }
        if (lower.indexOf("dedup") !== -1 || lower.indexOf("filter") !== -1) {
            return 48;
        }
        if (lower.indexOf("enrich") !== -1 || lower.indexOf("article") !== -1) {
            return 64;
        }
        if (lower.indexOf("summar") !== -1 || lower.indexOf("gemini") !== -1 || lower.indexOf("analys") !== -1) {
            return 84;
        }
        if (lower.indexOf("render") !== -1 || lower.indexOf("report") !== -1) {
            return 95;
        }
        if (lower.indexOf("complet") !== -1 || lower.indexOf("done") !== -1) {
            return 100;
        }
        return 25;
    }

    /**
     * Update the live scan progress banner DOM elements from `/api/scan/status`.
     * @param {{running: boolean, stage: string, detail: string, lastRunId: number|null, error: string|null}} status - Backend status payload.
     * @returns {void}
     */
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
            if (panel) {
                panel.hidden = false;
            }
            if (scanBtn) {
                scanBtn.disabled = true;
                scanBtn.textContent = "Scanning Feeds…";
            }
            if (stageEl) {
                stageEl.textContent = status.stage || "Scanning";
            }
            if (detailEl) {
                detailEl.textContent = status.detail || "Polling verified mining RSS feeds…";
            }
            if (fillEl) {
                fillEl.style.width = computeStageProgressPercent(status.stage) + "%";
            }
        } else {
            if (scanBtn) {
                scanBtn.disabled = false;
                scanBtn.textContent = "↻ Scan Now";
            }
        }
    }

    /**
     * Poll `/api/scan/status` until the background pipeline completes, then navigate
     * directly to the refreshed dashboard view.
     * @returns {void}
     */
    function startScanPolling() {
        if (scanPollTimer !== null) {
            return;
        }

        scanPollTimer = window.setInterval(async function () {
            try {
                const resp = await fetch("/api/scan/status", { cache: "no-store" });
                if (!resp.ok) {
                    return;
                }
                const status = await resp.json();
                renderScanProgress(status);

                if (!status.running) {
                    window.clearInterval(scanPollTimer);
                    scanPollTimer = null;

                    if (!status.error) {
                        /* Reload root so the latest edition (or delta banner) renders cleanly */
                        window.location.href = "/";
                    } else {
                        const panel = document.getElementById("scanProgressPanel");
                        if (panel) {
                            panel.hidden = true;
                        }
                    }
                }
            } catch (err) {
                console.error("Status poll failed:", err);
            }
        }, 1000);
    }

    /**
     * Wire up the primary "Scan Now" button and resume status polling automatically
     * if a background scan was already underway when the page loaded.
     * @returns {void}
     */
    function initScanTrigger() {
        const scanBtn = document.getElementById("scanNowBtn");
        if (!scanBtn) {
            return;
        }

        scanBtn.addEventListener("click", async function () {
            const errorBox = document.getElementById("scanErrorBanner");
            if (errorBox) {
                errorBox.hidden = true;
            }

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

                /* Both 200/202 (started) and 409 (already running) attach live status polling */
                if (resp.ok || resp.status === 409) {
                    const initialStatus = await resp.json();
                    renderScanProgress(initialStatus);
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

    /**
     * Initialise all interactive modules once DOM parsing completes.
     * @returns {void}
     */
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
