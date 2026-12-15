"""Central configuration, file paths, HTTP headers, and commodity pillar metadata.

Centralising these constants ensures the ingestion layer, Gemini summariser,
standalone report renderer, and Flask dashboard share identical directory paths,
lookback rules, and editorial pillar definitions without circular imports.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

# Resolve paths relative to this module so CLI scripts and Flask routes behave
# identically regardless of the shell's current working directory.
BASE_DIR: Path = Path(__file__).resolve().parent
DATA_DIR: Path = BASE_DIR / "data"
DB_PATH: Path = DATA_DIR / "scanner.db"
REPORTS_DIR: Path = BASE_DIR / "reports"
SOURCES_PATH: Path = BASE_DIR / "sources.json"
WATCHLIST_PATH: Path = BASE_DIR / "watchlist.json"

# On the very first scan run (when no completed runs exist in SQLite yet), limit
# Gemini processing to items published within the past 48 hours while seeding
# older archive items as seen so subsequent runs never re-process historical backlog.
INITIAL_LOOKBACK_HOURS: int = 48

# Hard safety ceiling: even if a feed republishes or surfaces archival items
# without an explicit lookback window, anything older than 14 days is seeded as
# seen rather than sent to the LLM as breaking news.
MAX_ITEM_AGE_DAYS: int = 14

# Many RSS feeds only include a 1-2 sentence teaser in <description>. When an
# item's RSS body is shorter than 180 words, we fetch the underlying article web
# page so Gemini has concrete tonnages, grades, and deal metrics to summarise.
MIN_RSS_WORDS_FOR_SKIP: int = 180

# Default Gemini model for fast, structured analytical summarisation.
GEMINI_MODEL: str = "gemini-2.5-flash"

# Realistic desktop Chrome User-Agent and XML/HTML Accept header. Publishers
# behind Cloudflare/WAF rules (notably MINING.com and Stockhead) block default
# Python HTTP client user-agents with HTTP 403 responses.
DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, text/html, */*",
    "Accept-Language": "en-AU,en-GB;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
}

# Editorial metadata for the four core intelligence pillars, pairing human-readable
# Australian English labels with distinct visual accent colours for the UI.
PILLAR_META: dict[str, dict[str, str]] = {
    "critical_minerals": {
        "label": "Critical Minerals",
        "accent": "#0d746b",
        "description": (
            "Lithium, rare earths, cobalt, graphite, antimony, tungsten, uranium, "
            "and strategic supply-chain policy."
        ),
    },
    "gold": {
        "label": "Gold",
        "accent": "#b45309",
        "description": (
            "Bullion macro drivers, gold exploration results, mine production, "
            "and precious metals M&A."
        ),
    },
    "industrial_minerals": {
        "label": "Industrial Minerals",
        "accent": "#1d4ed8",
        "description": (
            "Copper, lead, tin, and nickel exploration, mine production, "
            "smelting/HPAL refining, and base-metal supply shifts."
        ),
    },
    "mining_broad": {
        "label": "Broad Mining",
        "accent": "#9a3412",
        "description": (
            "Iron ore, metallurgical and thermal coal, diversified majors, "
            "mining technology, safety, and sector finance."
        ),
    },
}


def loadSources(sourcesPath: Path = SOURCES_PATH) -> list[dict]:
    """Load the declarative RSS feed configuration from JSON on disk.

    Reading dynamically on each scan or dashboard load allows users to enable
    or disable individual feeds in the UI without restarting the server.
    """
    resolvedPath = Path(sourcesPath)
    if not resolvedPath.exists():
        return []
    with resolvedPath.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"Expected a JSON array of feed objects in {resolvedPath}")
    return data


def saveSources(sources: list[dict], sourcesPath: Path = SOURCES_PATH) -> None:
    """Persist updated RSS feed definitions atomically with clean indentation.

    Writing UTF-8 JSON with 4-space indentation keeps `sources.json` human-editable
    in version control while supporting live UI toggle updates.
    """
    resolvedPath = Path(sourcesPath)
    resolvedPath.parent.mkdir(parents=True, exist_ok=True)
    tempPath = resolvedPath.with_suffix(".json.tmp")
    with tempPath.open("w", encoding="utf-8") as handle:
        json.dump(sources, handle, indent=4, ensure_ascii=False)
        handle.write("\n")
    tempPath.replace(resolvedPath)


DEFAULT_WATCHLIST: list[dict] = [
    {"id": "lynas", "label": "Lynas", "type": "Company", "aliases": ["Lynas", "Lynas Rare Earths"]},
    {"id": "arafura", "label": "Arafura", "type": "Company", "aliases": ["Arafura", "Arafura Rare Earths"]},
    {
        "id": "nolans-bore",
        "label": "Nolans Bore",
        "type": "Project",
        "aliases": ["Nolans Bore", "Nolans Project", "Nolans Rare Earths", "Nolans Rare Earth"],
    },
    {"id": "northern-minerals", "label": "Northern Minerals", "type": "Company", "aliases": ["Northern Minerals"]},
    {"id": "iluka-resources", "label": "Iluka Resources", "type": "Company", "aliases": ["Iluka Resources", "Iluka"]},
    {"id": "browns-range", "label": "Browns Range", "type": "Project", "aliases": ["Browns Range"]},
    {"id": "energy-minerals", "label": "Energy Minerals", "type": "Company", "aliases": ["Energy Minerals"]},
    {"id": "energy-fuels", "label": "Energy Fuels", "type": "Company", "aliases": ["Energy Fuels", "Energy Fuels Inc"]},
    {"id": "mp-materials", "label": "MP Materials", "type": "Company", "aliases": ["MP Materials"]},
    {"id": "mountain-pass", "label": "Mountain Pass", "type": "Project", "aliases": ["Mountain Pass"]},
    {"id": "carester", "label": "Carester", "type": "Company", "aliases": ["Carester"]},
    {"id": "caremag", "label": "Caremag", "type": "Project", "aliases": ["Caremag"]},
]


def loadWatchlist(watchlistPath: Path = WATCHLIST_PATH) -> list[dict]:
    """Load the priority company and project alert watchlist from JSON on disk.

    Falls back to `DEFAULT_WATCHLIST` if `watchlist.json` is missing (for example
    inside isolated unit-test temporary directories).
    """
    resolvedPath = Path(watchlistPath)
    if not resolvedPath.exists():
        return list(DEFAULT_WATCHLIST)
    with resolvedPath.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        return list(DEFAULT_WATCHLIST)
    return data


def matchWatchlistAlerts(
    textParts: list[str],
    watchlist: list[dict] | None = None,
) -> list[str]:
    """Return canonical watchlist labels matched across story/article text fragments.

    Uses case-insensitive word-boundary regexes (allowing trailing possessives like
    `Lynas's`) so watched companies and projects match accurately without partial-word
    false positives.
    """
    activeWatchlist = watchlist if watchlist is not None else loadWatchlist()
    combinedText = " \n ".join(str(part) for part in textParts if part)
    if not combinedText.strip():
        return []

    matchedLabels: list[str] = []
    for entry in activeWatchlist:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip()
        if not label:
            continue
        rawAliases = entry.get("aliases") or [label]
        aliases = [str(a).strip() for a in rawAliases if str(a).strip()]
        if label not in aliases:
            aliases.insert(0, label)

        for alias in aliases:
            pattern = rf"(?<!\w){re.escape(alias)}(?:'s|\u2019s)?(?!\w)"
            if re.search(pattern, combinedText, flags=re.IGNORECASE):
                matchedLabels.append(label)
                break

    return matchedLabels
