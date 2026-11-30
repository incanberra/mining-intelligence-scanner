"""
Mining & Critical Minerals Intelligence Scanner — Pipeline Orchestrator, Flask Dashboard & CLI.

Why `app.py` unifies pipeline orchestration, web serving, and CLI execution:
- Keeps a single authoritative `runScanPipeline` entrypoint whether triggered
  headlessly via `python app.py --scan-only` (for scheduled tasks or CI checks)
  or interactively from the dashboard's background thread (`POST /api/scan`).
- Enforces strict SQLite deduplication (`ScannerStorage`) so only genuinely
  unseen articles within the lookback window ever reach the Gemini summariser.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import inspect
from pathlib import Path
import sys
import threading
from typing import Any, Callable
import webbrowser

from flask import Flask, Response, abort, jsonify, render_template, request

from config import (
    BASE_DIR,
    DB_PATH,
    INITIAL_LOOKBACK_HOURS,
    PILLAR_META,
    REPORTS_DIR,
    SOURCES_PATH,
    loadSources,
    saveSources,
)
from fetcher import enrichArticlesWithFullText, fetchAllFeeds
from renderer import (
    buildBriefingViewModel,
    formatAustralianDateTime,
    renderStandaloneReport,
)
from storage import ScannerStorage
from summariser import summariseUnseenArticles

app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
)

# Allow unit tests to override persistence paths cleanly via `app.config` while
# defaulting to the canonical workspace paths in `config.py`.
app.config.setdefault("DB_PATH", DB_PATH)
app.config.setdefault("REPORTS_DIR", REPORTS_DIR)
app.config.setdefault("SOURCES_PATH", SOURCES_PATH)

# Thread-safety primitives guarding background UI scans so double-clicks or
# concurrent browser tabs never launch overlapping RSS/Gemini runs.
_scanExecutionLock = threading.Lock()
_scanStateLock = threading.Lock()
_liveScanState: dict[str, Any] = {
    "running": False,
    "stage": "Idle",
    "detail": "Ready to scan.",
    "lastRunId": None,
    "error": None,
}


def _resolveMaybeAsync(value: Any) -> Any:
    """Await a coroutine transparently if an upstream function returns an awaitable."""
    if inspect.isawaitable(value):
        return asyncio.run(value)
    return value


def _getStorage(dbPath: Path | None = None) -> ScannerStorage:
    """Instantiate `ScannerStorage` respecting any test-configured `DB_PATH`."""
    resolvedDbPath = Path(dbPath or app.config.get("DB_PATH") or DB_PATH)
    return ScannerStorage(dbPath=resolvedDbPath)


def _updateLiveScanState(
    *,
    running: bool | None = None,
    stage: str | None = None,
    detail: str | None = None,
    lastRunId: int | None = None,
    clearError: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    """Mutate and snapshot `_liveScanState` atomically under `_scanStateLock`."""
    with _scanStateLock:
        if running is not None:
            _liveScanState["running"] = running
        if stage is not None:
            _liveScanState["stage"] = stage
        if detail is not None:
            _liveScanState["detail"] = detail
        if lastRunId is not None:
            _liveScanState["lastRunId"] = lastRunId
        if clearError:
            _liveScanState["error"] = None
        if error is not None:
            _liveScanState["error"] = error
        return dict(_liveScanState)


def _snapshotLiveScanState() -> dict[str, Any]:
    """Return a thread-safe shallow copy of the current background scan status."""
    with _scanStateLock:
        return dict(_liveScanState)


def runScanPipeline(
    lookbackHours: int | None = None,
    progressCallback: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """
    Execute a full end-to-end mining intelligence scan and standalone HTML render.

    Why lookback behaviour differs between Run #1 and subsequent runs:
    - On the very first scan (`not storage.hasCompletedRuns()`), `INITIAL_LOOKBACK_HOURS`
      (48h) bounds Gemini synthesis to fresh developments while seeding older RSS
      items into `seen_items` so historical feed archives are never summarised later.
    - On every subsequent scan (unless `lookbackHours` is explicitly overridden),
      `effectiveLookbackHours` is `None`, meaning strictly unseen items (up to
      `MAX_ITEM_AGE_DAYS`) are processed and already-seen items are skipped with
      zero redundant LLM calls.
    """
    storage = _getStorage()
    sourcesPath = Path(app.config.get("SOURCES_PATH") or SOURCES_PATH)
    reportsDir = Path(app.config.get("REPORTS_DIR") or REPORTS_DIR)

    def notifyProgress(stage: str, detail: str) -> None:
        """Broadcast pipeline progress to optional caller callback."""
        if progressCallback is not None:
            progressCallback(stage, detail)

    startedAt = datetime.now(timezone.utc).isoformat()
    hasPriorCompletedRuns = storage.hasCompletedRuns()
    effectiveLookbackHours = (
        lookbackHours
        if lookbackHours is not None
        else (INITIAL_LOOKBACK_HOURS if not hasPriorCompletedRuns else None)
    )

    runId = storage.createScanRun(startedAt)
    feedsChecked = 0
    rawItemsFound = 0
    newItemsProcessed = 0

    try:
        notifyProgress("Initialising", "Loading declarative mining RSS feed sources…")
        allSources = loadSources(sourcesPath)
        enabledSources = [src for src in allSources if src.get("enabled", True)]

        windowNote = (
            f"initial {effectiveLookbackHours}h window"
            if effectiveLookbackHours is not None
            else "strict unseen-only delta mode"
        )
        notifyProgress(
            "Polling Feeds",
            f"Fetching {len(enabledSources)} enabled mining RSS feeds ({windowNote})…",
        )
        rawItems, feedHealthRecords = _resolveMaybeAsync(fetchAllFeeds(enabledSources))
        feedsChecked = len(feedHealthRecords)
        rawItemsFound = len(rawItems)

        storage.recordFeedHealth(feedHealthRecords)

        notifyProgress(
            "Deduplicating",
            f"Filtering {rawItemsFound} raw feed entries against seen URLs, GUIDs, and title stems…",
        )
        unseenItems, olderSeededItems = storage.filterUnseenItems(
            rawItems,
            lookbackHours=effectiveLookbackHours,
        )

        # Seed older archive items as seen (`wasRelevant=False`) so future delta
        # scans never mistake historical feed entries for breaking news.
        if olderSeededItems:
            storage.markItemsSeen(olderSeededItems, wasRelevant=False)

        newItemsProcessed = len(unseenItems)

        if unseenItems:
            notifyProgress(
                "Enriching Articles",
                f"Extracting full article prose for {newItemsProcessed} unseen items…",
            )
            enrichedItems = _resolveMaybeAsync(enrichArticlesWithFullText(unseenItems))
            recentStories = storage.getRecentStoryHeadlines(days=7, limit=80)

            def summariserProgressAdapter(*args: str) -> None:
                """Bridge 1-arg summariser progress messages into 2-arg pipeline stage updates."""
                if len(args) >= 2:
                    notifyProgress(str(args[0]), str(args[1]))
                elif len(args) == 1:
                    notifyProgress("Summarising", str(args[0]))

            notifyProgress(
                "Summarising",
                f"Synthesising {len(enrichedItems)} unseen articles with Gemini analyst engine…",
            )
            summaryResult = summariseUnseenArticles(
                enrichedItems,
                recentStories=recentStories,
                progressCallback=summariserProgressAdapter,
            )

            irrelevantUrlSet = {
                str(u).strip()
                for u in (summaryResult.get("irrelevantUrls") or [])
                if str(u).strip()
            }
            irrelevantItems: list[dict[str, Any]] = []
            relevantItems: list[dict[str, Any]] = []

            for item in enrichedItems:
                rawUrl = str(item.get("url") or "").strip()
                canonUrl = str(item.get("canonicalUrl") or "").strip()
                if rawUrl in irrelevantUrlSet or canonUrl in irrelevantUrlSet:
                    irrelevantItems.append(item)
                else:
                    relevantItems.append(item)

            if irrelevantItems:
                storage.markItemsSeen(irrelevantItems, wasRelevant=False)
            if relevantItems:
                storage.markItemsSeen(relevantItems, wasRelevant=True)
        else:
            notifyProgress(
                "Up to Date",
                "Zero unseen articles found — skipping Gemini API calls.",
            )
            summaryResult = summariseUnseenArticles([])

        stories = list(summaryResult.get("stories") or [])
        executiveSummary = dict(summaryResult.get("executiveSummary") or {})

        stats = {
            "completedAt": datetime.now(timezone.utc).isoformat(),
            "status": "completed",
            "feedsChecked": feedsChecked,
            "rawItemsFound": rawItemsFound,
            "newItemsProcessed": newItemsProcessed,
            "storiesPublished": len(stories),
            "error": None,
        }
        storage.completeScanRun(
            runId=runId,
            stats=stats,
            executiveSummary=executiveSummary,
            stories=stories,
        )

        notifyProgress(
            "Rendering Report",
            "Generating offline-ready standalone HTML intelligence briefing…",
        )
        hydratedRun = storage.getScanRun(runId) or {}
        latestHealth = storage.getFeedHealth()
        reportPath = renderStandaloneReport(
            scanRun=hydratedRun,
            feedHealth=latestHealth,
            outputDir=reportsDir,
        )
        storage.updateScanReportPath(runId, str(reportPath))

        finalRun = storage.getScanRun(runId)
        notifyProgress(
            "Completed",
            f"Edition #{runId} ready — {len(stories)} developments from {newItemsProcessed} new articles.",
        )
        return finalRun or hydratedRun

    except Exception as exc:
        failureStats = {
            "completedAt": datetime.now(timezone.utc).isoformat(),
            "status": "failed",
            "feedsChecked": feedsChecked,
            "rawItemsFound": rawItemsFound,
            "newItemsProcessed": newItemsProcessed,
            "storiesPublished": 0,
            "error": str(exc),
        }
        storage.completeScanRun(
            runId=runId,
            stats=failureStats,
            executiveSummary={
                "leadTakeaway": f"Scan #{runId} encountered an error: {exc}",
                "critical_minerals": "",
                "gold": "",
                "industrial_minerals": "",
                "mining_broad": "",
            },
            stories=[],
        )
        raise


def _resolveStandaloneUrl(scanRun: dict[str, Any] | None, reportsDir: Path) -> str | None:
    """Resolve the `/reports/<filename>` URL for a scan edition if its HTML file exists."""
    if isinstance(scanRun, dict) and scanRun.get("reportPath"):
        candidateName = Path(str(scanRun["reportPath"])).name
        if candidateName and (reportsDir / candidateName).exists():
            return f"/reports/{candidateName}"

    if (reportsDir / "latest_briefing.html").exists():
        return "/reports/latest_briefing.html"

    return None


@app.get("/")
def dashboardView() -> str:
    """
    Render the interactive Mining & Critical Minerals Intelligence Dashboard.

    Why zero-story delta checks surface the latest populated edition alongside
    a clear status banner:
    - Analysts clicking "Scan Now" (or opening `/` right after a scheduled delta
      check with 0 unseen items) still want immediate access to their most recent
      substantive briefing cards while clearly seeing that feeds were freshly
      checked at `HH:MM` with zero new developments since `Edition #X`.
    - Requesting `/?run_id=<id>` explicitly renders that exact edition (including
      an empty delta check if specifically inspected).
    """
    storage = _getStorage()
    sourcesPath = Path(app.config.get("SOURCES_PATH") or SOURCES_PATH)
    reportsDir = Path(app.config.get("REPORTS_DIR") or REPORTS_DIR)

    rawRuns = storage.listScanRuns(limit=25)
    completedRuns = [r for r in rawRuns if r.get("status") == "completed"]
    archiveRuns: list[dict[str, Any]] = []
    for run in completedRuns:
        enrichedRun = dict(run)
        enrichedRun["formattedTime"] = formatAustralianDateTime(
            str(run.get("completedAt") or run.get("startedAt") or "")
        )
        archiveRuns.append(enrichedRun)

    latestRun = completedRuns[0] if completedRuns else storage.getLatestScanRun()
    latestPopulatedRun = next(
        (
            r
            for r in completedRuns
            if int(r.get("storiesPublished") or 0) > 0 or len(r.get("stories") or []) > 0
        ),
        None,
    )

    requestedRunId = request.args.get("run_id", type=int)
    explicitRunRequested = requestedRunId is not None

    if explicitRunRequested and requestedRunId is not None:
        displayRun = storage.getScanRun(requestedRunId) or latestRun
    elif (
        latestRun is not None
        and int(latestRun.get("storiesPublished") or 0) == 0
        and not (latestRun.get("stories") or [])
        and latestPopulatedRun is not None
    ):
        # Default `/` to the latest populated edition while displaying the delta banner!
        displayRun = latestPopulatedRun
    else:
        displayRun = latestRun

    deltaBanner: dict[str, Any] | None = None
    if (
        latestRun is not None
        and int(latestRun.get("storiesPublished") or 0) == 0
        and not (latestRun.get("stories") or [])
        and latestPopulatedRun is not None
        and latestRun.get("id") != latestPopulatedRun.get("id")
    ):
        deltaBanner = {
            "checkedTime": formatAustralianDateTime(
                str(latestRun.get("completedAt") or latestRun.get("startedAt") or ""),
                timeOnly=True,
            ),
            "latestRunId": latestRun.get("id"),
            "feedsChecked": int(latestRun.get("feedsChecked") or 0),
            "populatedRunId": latestPopulatedRun.get("id"),
            "populatedStoryCount": int(
                latestPopulatedRun.get("storiesPublished")
                or len(latestPopulatedRun.get("stories") or [])
            ),
        }

    configuredSources = loadSources(sourcesPath)
    feedHealth = storage.getFeedHealth()
    viewModel = buildBriefingViewModel(
        scanRun=displayRun,
        feedHealth=feedHealth,
        configuredSources=configuredSources,
        pillarMeta=PILLAR_META,
    )

    telemetryRun = latestRun if (deltaBanner and not explicitRunRequested) else (displayRun or {})
    standaloneReportUrl = _resolveStandaloneUrl(displayRun, reportsDir)
    scanStatus = _snapshotLiveScanState()

    return render_template(
        "dashboard.html",
        pageTitle="Mining & Critical Minerals Intelligence Pulse",
        isStandalone=False,
        scanRun=displayRun,
        telemetryRun=telemetryRun,
        viewModel=viewModel,
        scanRuns=archiveRuns,
        deltaBanner=deltaBanner,
        standaloneReportUrl=standaloneReportUrl,
        scanStatus=scanStatus,
    )


@app.post("/api/scan")
def triggerBackgroundScan():
    """
    Launch `runScanPipeline` in a background daemon thread guarded by `_scanExecutionLock`.

    Concurrent clicks while a scan is already underway return HTTP 409 with the
    active live progress snapshot rather than spawning duplicate feed/LLM jobs.
    """
    payload = request.get_json(silent=True) or {}
    lookbackHours: int | None = None
    if isinstance(payload, dict) and payload.get("lookbackHours") is not None:
        try:
            parsedHours = int(payload["lookbackHours"])
            if parsedHours > 0:
                lookbackHours = parsedHours
        except (TypeError, ValueError):
            return jsonify({"error": "lookbackHours must be a positive integer."}), 400

    if not _scanExecutionLock.acquire(blocking=False):
        return jsonify(_snapshotLiveScanState()), 409

    initialSnapshot = _updateLiveScanState(
        running=True,
        stage="Initialising",
        detail="Starting mining intelligence scan pipeline…",
        clearError=True,
    )

    def backgroundWorker() -> None:
        """Execute scan pipeline inside background thread and always release lock."""
        try:
            def onProgress(stage: str, detail: str) -> None:
                _updateLiveScanState(running=True, stage=stage, detail=detail)

            completedRun = runScanPipeline(
                lookbackHours=lookbackHours,
                progressCallback=onProgress,
            )
            completedId = int(completedRun["id"]) if completedRun and "id" in completedRun else None
            _updateLiveScanState(
                running=False,
                stage="Completed",
                detail="Scan finished cleanly.",
                lastRunId=completedId,
            )
        except Exception as exc:
            _updateLiveScanState(
                running=False,
                stage="Failed",
                detail=str(exc),
                error=str(exc),
            )
        finally:
            _scanExecutionLock.release()

    worker = threading.Thread(target=backgroundWorker, name="mining-scan-worker", daemon=True)
    worker.start()
    return jsonify(initialSnapshot), 202


@app.get("/api/scan/status")
def getScanStatus():
    """Return live JSON status for active or most recently completed UI scan."""
    statusSnapshot = _snapshotLiveScanState()
    if statusSnapshot.get("lastRunId") is None:
        latest = _getStorage().getLatestScanRun()
        if latest and latest.get("id") is not None:
            statusSnapshot["lastRunId"] = int(latest["id"])
    return jsonify(statusSnapshot)


@app.get("/favicon.ico")
def faviconRoute() -> Response:
    """Serve a compact SVG mineral-prism icon so `/favicon.ico` never logs a 404."""
    svgMarkup = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="6" fill="#0d746b"/>'
        '<path d="M16 5l9 11-9 11-9-11z" fill="#ffffff"/>'
        "</svg>"
    )
    return Response(svgMarkup, mimetype="image/svg+xml")


@app.get("/reports/<path:filename>")
def serveStandaloneReport(filename: str):
    """Serve generated standalone HTML briefings from `REPORTS_DIR`.

    Reading bytes eagerly into a `Response` releases the Windows file handle
    immediately so `tempfile.TemporaryDirectory` test fixtures never hit
    `WinError 32` when a test client inspects `/reports/...` without closing
    a streamed file wrapper.
    """
    reportsDir = Path(app.config.get("REPORTS_DIR") or REPORTS_DIR).resolve()
    targetFile = (reportsDir / filename).resolve()
    # Prevent path traversal outside `REPORTS_DIR`.
    if reportsDir not in targetFile.parents and targetFile != reportsDir:
        abort(404)
    if not targetFile.is_file():
        abort(404)
    mimeType = "text/html; charset=utf-8" if targetFile.suffix.lower() == ".html" else "application/octet-stream"
    return Response(targetFile.read_bytes(), mimetype=mimeType)


@app.post("/api/sources/toggle")
def toggleSourceEnabled():
    """Toggle `enabled` on a configured RSS feed in `sources.json`."""
    payload = request.get_json(silent=True) or {}
    sourceId = str(payload.get("sourceId") or payload.get("id") or "").strip()
    if not sourceId:
        return jsonify({"error": "Missing sourceId in request body."}), 400

    sourcesPath = Path(app.config.get("SOURCES_PATH") or SOURCES_PATH)
    sources = loadSources(sourcesPath)

    matchedSource: dict[str, Any] | None = None
    for src in sources:
        if str(src.get("id") or "") == sourceId:
            src["enabled"] = not bool(src.get("enabled", True))
            matchedSource = src
            break

    if matchedSource is None:
        return jsonify({"error": f"Unknown sourceId: {sourceId}"}), 404

    saveSources(sources, sourcesPath)
    enabledCount = sum(1 for s in sources if s.get("enabled", True))
    return jsonify(
        {
            "ok": True,
            "sourceId": sourceId,
            "enabled": bool(matchedSource["enabled"]),
            "enabledCount": enabledCount,
        }
    )


def buildCliParser() -> argparse.ArgumentParser:
    """Construct the command-line argument parser for headless scans and web server mode."""
    parser = argparse.ArgumentParser(
        description="Mining & Critical Minerals Intelligence Scanner — CLI & Web Dashboard"
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Run a single ingestion + Gemini summarisation + HTML report cycle and exit.",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help="Optional lookback window in hours for unseen items (overrides default 48h initial / strict unseen delta).",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the generated standalone HTML briefing in the default web browser.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5000,
        help="Port for the Flask web dashboard (default: 5000).",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Bind host for the Flask web dashboard (default: 127.0.0.1).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint supporting headless `--scan-only` runs and interactive Flask serving."""
    args = buildCliParser().parse_args(argv)

    def cliProgressPrinter(stage: str, detail: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        print(f"[{timestamp}] [{stage}] {detail}", flush=True)

    if args.scan_only:
        completedRun = runScanPipeline(
            lookbackHours=args.hours,
            progressCallback=cliProgressPrinter,
        )
        reportPathStr = str(completedRun.get("reportPath") or "")
        print(
            "\n--- Scan Summary ---\n"
            f"Edition ID          : #{completedRun.get('id')}\n"
            f"Feeds Polled        : {completedRun.get('feedsChecked')}\n"
            f"Raw Items Fetched   : {completedRun.get('rawItemsFound')}\n"
            f"New Items Processed : {completedRun.get('newItemsProcessed')}\n"
            f"Stories Published   : {completedRun.get('storiesPublished')}\n"
            f"Standalone Report   : {reportPathStr}",
            flush=True,
        )
        if args.open and reportPathStr:
            reportFile = Path(reportPathStr).resolve()
            if reportFile.exists():
                webbrowser.open(reportFile.as_uri())
        return 0

    # If `--hours` was passed when starting the server, run an immediate scan first.
    if args.hours is not None:
        completedRun = runScanPipeline(
            lookbackHours=args.hours,
            progressCallback=cliProgressPrinter,
        )
        if args.open and completedRun.get("reportPath"):
            webbrowser.open(Path(str(completedRun["reportPath"])).resolve().as_uri())
    elif args.open:
        latestReport = (REPORTS_DIR / "latest_briefing.html").resolve()
        if latestReport.exists():
            webbrowser.open(latestReport.as_uri())
        else:
            completedRun = runScanPipeline(progressCallback=cliProgressPrinter)
            if completedRun.get("reportPath"):
                webbrowser.open(Path(str(completedRun["reportPath"])).resolve().as_uri())

    print(
        f"Starting Mining Intelligence Dashboard at http://{args.host}:{args.port}",
        flush=True,
    )
    app.run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
