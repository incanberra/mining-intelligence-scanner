"""
Standalone HTML Briefing Renderer & Shared View-Model Builder.

Why `renderer.py` centralises view-model normalisation:
- Both the Flask web dashboard (`app.py`) and offline archival HTML exports
  (`reports/briefing_YYYYMMDD_HHMMSS.html` + `reports/latest_briefing.html`)
  present the exact same four commodity pillars, materiality badges, Australian
  timestamps, top commodity filter chips, and feed health diagnostics.
- Building one normalised view-model here eliminates formatting drift and keeps
  Jinja2 templates clean, deterministic, and completely independent of Flask
  when rendering standalone reports from CLI scripts or background threads.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import shutil
from typing import Any
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

# Safe import of shared config constants with identical fallbacks so `renderer.py`
# remains testable in isolation even before upstream config files are initialised.
try:
    from config import (
        BASE_DIR,
        PILLAR_META,
        REPORTS_DIR,
        loadSources,
        loadWatchlist,
        matchWatchlistAlerts,
    )
except ImportError:
    BASE_DIR = Path(__file__).resolve().parent
    REPORTS_DIR = BASE_DIR / "reports"
    PILLAR_META = {
        "critical_minerals": {
            "label": "Critical Minerals",
            "accent": "#0d746b",
            "description": "Lithium, rare earths, cobalt, graphite, antimony, uranium & supply chains",
        },
        "gold": {
            "label": "Gold",
            "accent": "#b45309",
            "description": "Gold exploration, bullion macro, production & precious metals M&A",
        },
        "industrial_minerals": {
            "label": "Industrial Minerals",
            "accent": "#1d4ed8",
            "description": "Copper, lead, tin & nickel mines, smelting/HPAL & supply balances",
        },
        "mining_broad": {
            "label": "Broad Mining",
            "accent": "#9a3412",
            "description": "Iron ore, coal, diversified majors, operations, safety & sector policy",
        },
    }

    def loadSources(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        """Fallback source loader returning an empty list when config is absent."""
        return []

    def loadWatchlist(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        """Fallback watchlist loader returning an empty list when config is absent."""
        return []

    def matchWatchlistAlerts(*_args: Any, **_kwargs: Any) -> list[str]:
        """Fallback watchlist matcher returning an empty list when config is absent."""
        return []


# Canonical display order and editorial metadata for the four commodity pillars.
PILLAR_ORDER: tuple[str, ...] = (
    "critical_minerals",
    "gold",
    "industrial_minerals",
    "mining_broad",
)

DEFAULT_PILLAR_DISPLAY: dict[str, dict[str, str]] = {
    "critical_minerals": {
        "label": "Critical Minerals",
        "pulseLabel": "Critical Minerals",
        "accent": "#0d746b",
    },
    "gold": {
        "label": "Gold",
        "pulseLabel": "Gold",
        "accent": "#b45309",
    },
    "industrial_minerals": {
        "label": "Industrial Minerals",
        "pulseLabel": "Industrial Minerals",
        "accent": "#1d4ed8",
    },
    "mining_broad": {
        "label": "Broad Mining",
        "pulseLabel": "Broad Industry",
        "accent": "#9a3412",
    },
}


def getAustralianTimezone() -> Any:
    """
    Resolve an Australian timezone safely across Windows, macOS, and Linux.

    Why a multi-step fallback is used:
    - Python on Windows does not bundle IANA tzdata unless the optional `tzdata`
      wheel is installed, so `ZoneInfo("Australia/Sydney")` can raise
      `ZoneInfoNotFoundError`. Falling back to the system's local timezone (when
      running in Australia) or UTC+10 AEST ensures timestamps never crash.
    """
    try:
        return ZoneInfo("Australia/Sydney")
    except Exception:
        localNow = datetime.now().astimezone()
        offset = localNow.utcoffset()
        if offset in (timedelta(hours=10), timedelta(hours=11), timedelta(hours=8), timedelta(hours=9, minutes=30)):
            return localNow.tzinfo
        return timezone(timedelta(hours=10), name="AEST")


def parseFlexibleTimestamp(rawValue: str | None) -> datetime | None:
    """
    Parse ISO-8601 or RFC 2822 timestamps into a timezone-aware `datetime`.

    Returns `None` gracefully when the input string is empty or malformed so
    rendering never fails on quirky upstream feed metadata.
    """
    if not rawValue or not isinstance(rawValue, str):
        return None

    cleaned = rawValue.strip()
    if not cleaned:
        return None

    # Handle ISO-8601 strings including trailing 'Z' UTC designators.
    isoCandidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(isoCandidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass

    # Fallback for RFC 2822 date strings occasionally preserved from RSS items.
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def formatAustralianDateTime(rawValue: str | None, timeOnly: bool = False) -> str:
    """
    Format an ISO/RFC timestamp into crisp Australian English (`DD Mon YYYY, HH:MM TZ`).

    Why Australian formatting matters:
    - Senior Australian resources analysts expect day-first dates (`27 Nov 2026`)
      and explicit local timezone abbreviations rather than ambiguous US `MM/DD`
      or raw UTC strings.
    """
    parsed = parseFlexibleTimestamp(rawValue)
    if parsed is None:
        return rawValue.strip() if isinstance(rawValue, str) and rawValue.strip() else "—"

    ausTz = getAustralianTimezone()
    localDt = parsed.astimezone(ausTz)
    tzLabel = localDt.tzname() or "AEST"
    # Replace verbose Windows timezone names (e.g. 'AUS Eastern Daylight Time') with clean abbreviations.
    if len(tzLabel) > 6:
        offset = localDt.utcoffset()
        if offset == timedelta(hours=11):
            tzLabel = "AEDT"
        elif offset == timedelta(hours=10):
            tzLabel = "AEST"
        elif offset == timedelta(hours=8):
            tzLabel = "AWST"
        else:
            tzLabel = "Local"

    if timeOnly:
        return f"{localDt.strftime('%H:%M')} {tzLabel}"
    return f"{localDt.day} {localDt.strftime('%b %Y, %H:%M')} {tzLabel}"


def buildPillarDefinitions(pillarMeta: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """
    Merge `config.PILLAR_META` with editorial defaults in canonical 4-pillar order.
    """
    metaSource = pillarMeta if isinstance(pillarMeta, dict) else PILLAR_META
    pillars: list[dict[str, str]] = []

    for key in PILLAR_ORDER:
        defaults = DEFAULT_PILLAR_DISPLAY[key]
        configured = metaSource.get(key, {}) if isinstance(metaSource, dict) else {}
        pillars.append(
            {
                "key": key,
                "label": str(configured.get("label") or defaults["label"]),
                "pulseLabel": defaults["pulseLabel"],
                "accent": str(configured.get("accent") or defaults["accent"]),
                "description": str(configured.get("description") or ""),
            }
        )
    return pillars


def mergeSourceHealthRows(
    configuredSources: list[dict[str, Any]] | None,
    feedHealth: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """
    Combine declarative `sources.json` entries with latest SQLite `feed_health`
    telemetry so the Feed Health drawer displays every feed's HTTP status,
    fetched item count, latency, and enabled/paused state in one unified table.
    """
    healthById: dict[str, dict[str, Any]] = {}
    healthByUrl: dict[str, dict[str, Any]] = {}

    for rec in feedHealth or []:
        if not isinstance(rec, dict):
            continue
        srcId = str(rec.get("sourceId") or "")
        srcUrl = str(rec.get("url") or "")
        if srcId:
            healthById[srcId] = rec
        if srcUrl:
            healthByUrl[srcUrl] = rec

    rows: list[dict[str, Any]] = []
    seenSourceIds: set[str] = set()

    for src in configuredSources or []:
        if not isinstance(src, dict):
            continue
        srcId = str(src.get("id") or "")
        srcUrl = str(src.get("url") or "")
        seenSourceIds.add(srcId)
        health = healthById.get(srcId) or healthByUrl.get(srcUrl) or {}

        rows.append(
            {
                "sourceId": srcId,
                "sourceName": str(src.get("name") or health.get("sourceName") or srcId),
                "url": srcUrl or str(health.get("url") or "#"),
                "region": str(src.get("region") or "Global"),
                "defaultFocus": str(src.get("defaultFocus") or ""),
                "enabled": bool(src.get("enabled", True)),
                "status": health.get("status"),
                "itemsFetched": health.get("itemsFetched"),
                "latencyMs": health.get("latencyMs"),
                "error": health.get("error"),
                "checkedAt": health.get("checkedAt"),
                "formattedCheckedAt": formatAustralianDateTime(health.get("checkedAt")),
            }
        )

    # Include any ad-hoc health records not present in `configuredSources` (e.g. unit tests).
    for rec in feedHealth or []:
        if not isinstance(rec, dict):
            continue
        srcId = str(rec.get("sourceId") or "")
        if srcId and srcId in seenSourceIds:
            continue
        rows.append(
            {
                "sourceId": srcId or str(rec.get("sourceName") or "feed"),
                "sourceName": str(rec.get("sourceName") or srcId or "RSS Feed"),
                "url": str(rec.get("url") or "#"),
                "region": str(rec.get("region") or "Global"),
                "defaultFocus": str(rec.get("defaultFocus") or "Mining & Commodities"),
                "enabled": bool(rec.get("enabled", True)),
                "status": rec.get("status"),
                "itemsFetched": rec.get("itemsFetched"),
                "latencyMs": rec.get("latencyMs"),
                "error": rec.get("error"),
                "checkedAt": rec.get("checkedAt"),
                "formattedCheckedAt": formatAustralianDateTime(rec.get("checkedAt")),
            }
        )

    return rows


def buildBriefingViewModel(
    scanRun: dict[str, Any] | None,
    feedHealth: list[dict[str, Any]] | None = None,
    configuredSources: list[dict[str, Any]] | None = None,
    pillarMeta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Transform a raw `ScannerStorage` scanRun dictionary into a rich, defensively
    normalised template view-model ready for either Dashboard or Standalone HTML.
    """
    pillars = buildPillarDefinitions(pillarMeta)
    pillarLabels = {p["key"]: p["label"] for p in pillars}
    activeWatchlist = loadWatchlist()

    pillarCounts: dict[str, int] = {key: 0 for key in PILLAR_ORDER}
    commodityCounter: Counter[str] = Counter()
    normalisedStories: list[dict[str, Any]] = []
    highImpactCount = 0

    rawStories = scanRun.get("stories", []) if isinstance(scanRun, dict) else []
    for rawStory in rawStories or []:
        if not isinstance(rawStory, dict):
            continue

        pillarKey = str(rawStory.get("pillar") or "mining_broad").strip().lower()
        if pillarKey == "nickel":
            pillarKey = "industrial_minerals"
        if pillarKey not in pillarLabels:
            pillarKey = "mining_broad"
        pillarCounts[pillarKey] += 1

        rawImpact = str(rawStory.get("impactLevel") or "Medium").strip().title()
        if rawImpact not in ("High", "Medium", "Watch"):
            rawImpact = "Medium"
        if rawImpact == "High":
            highImpactCount += 1
            impactBadgeLabel = "HIGH IMPACT"
            impactCssClass = "impact-high"
        elif rawImpact == "Watch":
            impactBadgeLabel = "WATCH"
            impactCssClass = "impact-watch"
        else:
            impactBadgeLabel = "MEDIUM"
            impactCssClass = "impact-medium"

        commodities = [
            str(tag).strip()
            for tag in (rawStory.get("commodities") or [])
            if str(tag).strip()
        ]
        for tag in commodities:
            commodityCounter[tag] += 1

        entities = [
            str(ent).strip()
            for ent in (rawStory.get("entities") or [])
            if str(ent).strip()
        ]

        normalisedSources: list[dict[str, str]] = []
        for src in rawStory.get("sources") or []:
            if not isinstance(src, dict):
                continue
            srcPub = str(src.get("publishedAt") or "")
            normalisedSources.append(
                {
                    "sourceName": str(src.get("sourceName") or "Mining Feed"),
                    "title": str(src.get("title") or rawStory.get("headline") or ""),
                    "url": str(src.get("url") or "#"),
                    "publishedAt": srcPub,
                    "formattedPublishedAt": formatAustralianDateTime(srcPub),
                }
            )

        primaryUrl = normalisedSources[0]["url"] if normalisedSources else "#"
        headline = str(rawStory.get("headline") or "Untitled Mining Development")
        summary = str(rawStory.get("summary") or "")
        whyItMatters = str(rawStory.get("whyItMatters") or "")
        publishedAt = str(rawStory.get("publishedAt") or "")

        alertMatches = matchWatchlistAlerts(
            [
                headline,
                summary,
                whyItMatters,
                *entities,
                *(s["title"] for s in normalisedSources),
            ],
            watchlist=activeWatchlist,
        )
        isAlert = bool(alertMatches)
        domId = f"story-{rawStory.get('id') or (len(normalisedStories) + 1)}"

        # Precompute a single lowercased search string so client-side instant
        # filtering runs in O(N) substring checks without DOM text thrashing.
        searchParts = [
            headline,
            summary,
            whyItMatters,
            pillarLabels[pillarKey],
            " ".join(commodities),
            " ".join(entities),
            " ".join(alertMatches),
            "news alert watchlist" if isAlert else "",
            " ".join(s["sourceName"] + " " + s["title"] for s in normalisedSources),
        ]

        normalisedStories.append(
            {
                "id": rawStory.get("id"),
                "domId": domId,
                "pillar": pillarKey,
                "pillarLabel": pillarLabels[pillarKey],
                "headline": headline,
                "summary": summary,
                "whyItMatters": whyItMatters,
                "impactLevel": rawImpact,
                "impactBadgeLabel": impactBadgeLabel,
                "impactCssClass": impactCssClass,
                "commodities": commodities,
                "commoditiesPipe": "|".join(commodities),
                "entities": entities,
                "isAlert": isAlert,
                "alertMatches": alertMatches,
                "alertMatchesPipe": "|".join(alertMatches),
                "sources": normalisedSources,
                "primaryUrl": primaryUrl,
                "publishedAt": publishedAt,
                "formattedPublishedAt": formatAustralianDateTime(publishedAt),
                "searchBlob": " ".join(searchParts).lower(),
            }
        )

    # Float Watchlist News Alerts to the top of the feed while preserving
    # materiality and recency ordering (Python's Timsort is guaranteed stable).
    normalisedStories.sort(key=lambda item: 0 if item["isAlert"] else 1)
    alertStories = [item for item in normalisedStories if item["isAlert"]]

    pillarCounts["all"] = len(normalisedStories)

    topCommodities = [
        {"name": name, "count": count}
        for name, count in sorted(
            commodityCounter.items(), key=lambda item: (-item[1], item[0].lower())
        )[:12]
    ]

    rawExec = (
        scanRun.get("executiveSummary")
        if isinstance(scanRun, dict) and isinstance(scanRun.get("executiveSummary"), dict)
        else {}
    )

    if scanRun is None:
        defaultLead = (
            "No intelligence scan has been executed yet. Trigger a scan to poll 13 verified "
            "global and Australian mining feeds and synthesise the latest 48 hours of developments."
        )
        defaultSector = "Awaiting initial feed ingestion and Gemini analyst synthesis."
    else:
        defaultLead = (
            "No new mining articles were published since the previous scan window."
            if not normalisedStories
            else f"{len(normalisedStories)} distinct mining developments synthesised across active commodity pillars."
        )
        defaultSector = "No new developments recorded in this scan window."

    executiveSummary = {
        "leadTakeaway": str(rawExec.get("leadTakeaway") or defaultLead),
        "critical_minerals": str(rawExec.get("critical_minerals") or defaultSector),
        "gold": str(rawExec.get("gold") or defaultSector),
        "industrial_minerals": str(
            rawExec.get("industrial_minerals")
            or rawExec.get("nickel")
            or defaultSector
        ),
        "mining_broad": str(rawExec.get("mining_broad") or defaultSector),
    }

    sourceRows = mergeSourceHealthRows(configuredSources, feedHealth)
    enabledSourceCount = sum(1 for row in sourceRows if row.get("enabled", True))
    healthySourceCount = sum(
        1
        for row in sourceRows
        if row.get("enabled", True)
        and (
            (isinstance(row.get("status"), int) and 200 <= row["status"] < 400 and not row.get("error"))
            or (row.get("status") is None and not row.get("error"))
        )
    )
    errorSourceCount = sum(
        1
        for row in sourceRows
        if row.get("enabled", True)
        and (bool(row.get("error")) or (isinstance(row.get("status"), int) and row["status"] >= 400))
    )

    completedIso = (
        str(scanRun.get("completedAt") or scanRun.get("startedAt") or "")
        if isinstance(scanRun, dict)
        else ""
    )

    return {
        "hasScanRun": scanRun is not None,
        "editionId": scanRun.get("id") if isinstance(scanRun, dict) else None,
        "formattedCompletedAt": formatAustralianDateTime(completedIso),
        "formattedNow": formatAustralianDateTime(datetime.now(timezone.utc).isoformat()),
        "feedsChecked": int(scanRun.get("feedsChecked", 0)) if isinstance(scanRun, dict) else 0,
        "newItemsProcessed": int(scanRun.get("newItemsProcessed", 0)) if isinstance(scanRun, dict) else 0,
        "storiesPublished": int(scanRun.get("storiesPublished", len(normalisedStories)))
        if isinstance(scanRun, dict)
        else 0,
        "pillars": pillars,
        "pillarCounts": pillarCounts,
        "highImpactCount": highImpactCount,
        "watchlist": activeWatchlist,
        "alertStories": alertStories,
        "alertCount": len(alertStories),
        "topCommodities": topCommodities,
        "executiveSummary": executiveSummary,
        "stories": normalisedStories,
        "sourceRows": sourceRows,
        "totalSourceCount": len(sourceRows),
        "enabledSourceCount": enabledSourceCount,
        "healthySourceCount": healthySourceCount,
        "errorSourceCount": errorSourceCount,
    }


def renderStandaloneReport(
    scanRun: dict[str, Any],
    feedHealth: list[dict[str, Any]] | None = None,
    outputDir: Path = REPORTS_DIR,
) -> Path:
    """
    Render a 100% self-contained, offline-ready HTML intelligence briefing into
    `outputDir/briefing_YYYYMMDD_HHMMSS.html` AND copy it to
    `outputDir/latest_briefing.html`.

    Why CSS and JS are injected inline from `static/`:
    - Embedding `static/styles.css` and `static/app.js` directly into `<style>`
      and `<script>` tags ensures exported reports can be archived, emailed, or
      opened directly via `file://` with full pillar tabs, High Impact toggle,
      commodity chips, instant search, and Night Desk mode — zero server needed.
    """
    targetDir = Path(outputDir)
    targetDir.mkdir(parents=True, exist_ok=True)

    templatesDir = BASE_DIR / "templates"
    staticDir = BASE_DIR / "static"

    stylesPath = staticDir / "styles.css"
    scriptsPath = staticDir / "app.js"

    inlineCss = stylesPath.read_text(encoding="utf-8") if stylesPath.exists() else ""
    inlineJs = scriptsPath.read_text(encoding="utf-8") if scriptsPath.exists() else ""

    # Load configured sources when available so feed region/focus metadata enriches
    # the Feed Health drawer, while gracefully tolerating standalone unit tests.
    try:
        configuredSources = loadSources()
    except Exception:
        configuredSources = []

    viewModel = buildBriefingViewModel(
        scanRun=scanRun,
        feedHealth=feedHealth,
        configuredSources=configuredSources,
    )

    jinjaEnv = Environment(
        loader=FileSystemLoader(str(templatesDir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = jinjaEnv.get_template("report_standalone.html")

    editionSuffix = (
        f" — Edition #{scanRun.get('id')}"
        if isinstance(scanRun, dict) and scanRun.get("id") is not None
        else ""
    )

    renderedHtml = template.render(
        pageTitle=f"Mining & Critical Minerals Intelligence Pulse{editionSuffix}",
        isStandalone=True,
        scanRun=scanRun,
        telemetryRun=scanRun or {},
        viewModel=viewModel,
        inlineCss=inlineCss,
        inlineJs=inlineJs,
        deltaBanner=None,
        scanRuns=[],
        scanStatus=None,
        standaloneReportUrl=None,
    )

    # Derive filename slug from the scan timestamp in local Australian time so
    # archival filenames match the analyst's wall-clock date and time.
    rawTimestamp = (
        str(scanRun.get("completedAt") or scanRun.get("startedAt") or "")
        if isinstance(scanRun, dict)
        else ""
    )
    parsedTs = parseFlexibleTimestamp(rawTimestamp) or datetime.now(timezone.utc)
    localTs = parsedTs.astimezone(getAustralianTimezone())
    timestampSlug = localTs.strftime("%Y%m%d_%H%M%S")

    timestampedPath = targetDir / f"briefing_{timestampSlug}.html"
    latestPath = targetDir / "latest_briefing.html"

    timestampedPath.write_text(renderedHtml, encoding="utf-8")
    # Preserve the most recent populated briefing at `latest_briefing.html` when
    # a subsequent delta check records 0 new stories, while still creating
    # `latest_briefing.html` if none exists yet.
    if bool(viewModel["stories"]) or not latestPath.exists():
        shutil.copyfile(timestampedPath, latestPath)

    return timestampedPath
