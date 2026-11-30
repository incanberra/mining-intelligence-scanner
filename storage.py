"""SQLite persistence, URL canonicalisation, and multi-signal deduplication.

Mining news is heavily syndicated and cross-posted across category feeds (for
example, MINING.com's main feed and Gold feed both emit the same Gold story,
while junior miner press releases appear across multiple trade outlets with
tracking query parameters attached). Combining canonical URL matching, GUID
hashing, and normalised title fingerprinting guarantees that once an article is
seen, subsequent scans strictly ignore it.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
from pathlib import Path
import re
import sqlite3
from typing import Iterator
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from config import DB_PATH, MAX_ITEM_AGE_DAYS

# Query parameters injected by RSS aggregators, newsletter platforms, and social
# trackers that change the raw URL string without changing the underlying article.
TRACKING_QUERY_KEYS: frozenset[str] = frozenset({
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "yclid",
    "msclkid",
    "_hsenc",
    "_hsmi",
    "mkt_tok",
})

# Timezone abbreviations encountered across North American, Australian, African,
# and European mining RSS feeds mapped to RFC 2822 numeric offsets.
TZ_OFFSETS: dict[str, str] = {
    "UTC": "+0000",
    "GMT": "+0000",
    "UT": "+0000",
    "EST": "-0500",
    "EDT": "-0400",
    "CST": "-0600",
    "CDT": "-0500",
    "MST": "-0700",
    "MDT": "-0600",
    "PST": "-0800",
    "PDT": "-0700",
    "AEST": "+1000",
    "AEDT": "+1100",
    "ACST": "+0930",
    "ACDT": "+1030",
    "AWST": "+0800",
    "SAST": "+0200",
    "BST": "+0100",
    "CET": "+0100",
    "CEST": "+0200",
    "NZST": "+1200",
    "NZDT": "+1300",
}

_TZ_PATTERN = re.compile(
    r"\b(" + "|".join(sorted(TZ_OFFSETS.keys(), key=len, reverse=True)) + r")\b"
)


def canonicaliseUrl(url: str) -> str:
    """Normalise an article URL so tracking links resolve to one canonical key.

    Strips `utm_*` and known tracking parameters (`fbclid`, `gclid`, `mc_cid`,
    `mc_eid`, `ref`), removes `#fragment` anchors, lowercases the scheme and
    hostname, drops default HTTP/HTTPS ports, sorts remaining query parameters,
    and strips trailing slashes from the path.
    """
    if not url or not url.strip():
        return ""

    raw = url.strip()
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()

    # Preserve non-standard ports (e.g. :8080 in local tests) while stripping
    # redundant :80 / :443 default ports.
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{hostname}:{port}"
    else:
        netloc = hostname

    # Strip trailing slashes so `/news/story/` and `/news/story` collide cleanly.
    cleanPath = parts.path.rstrip("/")

    # Filter out marketing/syndication query parameters while preserving genuine
    # article identifiers (such as `?id=12345` or `?page=2`).
    filteredParams: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=False):
        lowerKey = key.lower()
        if lowerKey.startswith("utm_") or lowerKey in TRACKING_QUERY_KEYS:
            continue
        filteredParams.append((key, value))
    filteredParams.sort()
    cleanQuery = urlencode(filteredParams, doseq=True)

    return urlunsplit((scheme, netloc, cleanPath, cleanQuery, ""))


def buildTitleFingerprint(title: str) -> str:
    """Build a lowercased alphanumeric stem so syndicated reposts match reliably.

    Unescaping HTML entities, folding Unicode width/compatibility forms, stripping
    possessive apostrophes (`BHP's` -> `bhps`), and removing all punctuation and
    whitespace ensures minor punctuation or hyphenation edits across feeds still
    produce the exact same deduplication stem.
    """
    if not title or not title.strip():
        return ""

    unescaped = html.unescape(title)
    normalised = unicodedata.normalize("NFKC", unescaped).lower()
    # Strip apostrophes first so `miner's` and `miners` unify cleanly, then strip
    # all remaining non-alphanumeric characters.
    withoutApostrophes = re.sub(r"['’`]+", "", normalised)
    stem = re.sub(r"[^a-z0-9]+", "", withoutApostrophes)
    return stem[:180]


def _hashGuid(rawGuid: str, fallbackCanonicalUrl: str = "") -> str:
    """Create a deterministic SHA-256 hex digest for an RSS `<guid>` or Atom `<id>`.

    If the GUID itself is a permalink URL, we canonicalise it before hashing so
    a feed switching `utm_source` on `<guid>` does not bypass deduplication.
    Returns an empty string if neither a GUID nor a fallback URL is present.
    """
    candidate = (rawGuid or "").strip()
    if candidate.startswith(("http://", "https://")):
        candidate = canonicaliseUrl(candidate)
    if not candidate:
        candidate = fallbackCanonicalUrl
    if not candidate:
        return ""
    return hashlib.sha256(candidate.encode("utf-8")).hexdigest()


def _parseDateUtcOrNone(rawDate: str | None) -> datetime | None:
    """Parse an ISO-8601 or RFC 2822 timestamp into a UTC-aware datetime.

    Returning `None` when a timestamp is empty or malformed lets `filterUnseenItems`
    avoid discarding breaking items that lack `<pubDate>` metadata.
    """
    if not rawDate or not str(rawDate).strip():
        return None

    cleaned = str(rawDate).strip()

    # Fast path for ISO-8601 strings (including trailing 'Z' UTC designator).
    isoCandidate = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        parsedIso = datetime.fromisoformat(isoCandidate)
        if parsedIso.tzinfo is None:
            return parsedIso.replace(tzinfo=timezone.utc)
        return parsedIso.astimezone(timezone.utc)
    except ValueError:
        pass

    # Replace named timezone abbreviations (e.g. AEDT, EST, AWST, SAST) with
    # explicit numeric offsets because stdlib `parsedate_to_datetime` treats
    # non-US timezone names as naive timestamps.
    normalisedRfc = _TZ_PATTERN.sub(lambda match: TZ_OFFSETS[match.group(1)], cleaned)
    try:
        parsedRfc = parsedate_to_datetime(normalisedRfc)
        if parsedRfc.tzinfo is None:
            return parsedRfc.replace(tzinfo=timezone.utc)
        return parsedRfc.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


class ScannerStorage:
    """SQLite persistence store managing item deduplication, scan runs, and stories."""

    def __init__(self, dbPath: Path = DB_PATH) -> None:
        """Initialise storage at `dbPath` and ensure all tables and indexes exist."""
        self.dbPath: Path = Path(dbPath)
        self.dbPath.parent.mkdir(parents=True, exist_ok=True)
        self._initSchema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open a WAL-enabled SQLite connection and guarantee closure on exit.

        Explicitly calling `conn.close()` in `finally` is vital on Windows: Python's
        `with conn:` context manager only commits transactions without releasing the
        file handle, which would otherwise block `tempfile` cleanup in unit tests.
        """
        conn = sqlite3.connect(str(self.dbPath), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initSchema(self) -> None:
        """Create `seen_items`, `scan_runs`, `stories`, and `feed_health` tables."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS seen_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    canonical_url TEXT NOT NULL DEFAULT '',
                    raw_url TEXT NOT NULL DEFAULT '',
                    guid_hash TEXT NOT NULL DEFAULT '',
                    title_fingerprint TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    source_id TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    was_relevant INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_seen_canonical_url
                    ON seen_items(canonical_url);
                CREATE INDEX IF NOT EXISTS idx_seen_guid_hash
                    ON seen_items(guid_hash);
                CREATE INDEX IF NOT EXISTS idx_seen_title_fingerprint
                    ON seen_items(title_fingerprint);

                CREATE TABLE IF NOT EXISTS scan_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    status TEXT NOT NULL DEFAULT 'running',
                    feeds_checked INTEGER NOT NULL DEFAULT 0,
                    raw_items_found INTEGER NOT NULL DEFAULT 0,
                    new_items_processed INTEGER NOT NULL DEFAULT 0,
                    stories_published INTEGER NOT NULL DEFAULT 0,
                    executive_summary_json TEXT NOT NULL DEFAULT '{}',
                    report_path TEXT,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS stories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL REFERENCES scan_runs(id) ON DELETE CASCADE,
                    pillar TEXT NOT NULL,
                    headline TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    why_it_matters TEXT NOT NULL DEFAULT '',
                    impact_level TEXT NOT NULL DEFAULT 'Medium',
                    commodities_json TEXT NOT NULL DEFAULT '[]',
                    entities_json TEXT NOT NULL DEFAULT '[]',
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    published_at TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_stories_run_id
                    ON stories(run_id);
                CREATE INDEX IF NOT EXISTS idx_stories_published_at
                    ON stories(published_at);

                CREATE TABLE IF NOT EXISTS feed_health (
                    source_id TEXT PRIMARY KEY,
                    source_name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    status INTEGER NOT NULL DEFAULT 0,
                    items_fetched INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    checked_at TEXT NOT NULL
                );
                """
            )

    def hasCompletedRuns(self) -> bool:
        """Return True if at least one scan run has finished with status `'completed'`.

        Used by the pipeline orchestrator to distinguish the very first bootstrap
        scan (which applies `INITIAL_LOOKBACK_HOURS`) from subsequent incremental
        scans (which process any unseen item within `MAX_ITEM_AGE_DAYS`).
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM scan_runs WHERE status = 'completed' LIMIT 1"
            ).fetchone()
            return row is not None

    def _extractItemKeys(self, item: dict) -> tuple[str, str, str]:
        """Derive `(canonicalUrl, guidHash, titleFingerprint)` for an item dict."""
        rawUrl = str(item.get("url") or item.get("canonicalUrl") or "")
        canonicalUrl = str(item.get("canonicalUrl") or canonicaliseUrl(rawUrl))
        if canonicalUrl:
            canonicalUrl = canonicaliseUrl(canonicalUrl)
        guidHash = _hashGuid(str(item.get("guid") or ""), canonicalUrl)
        titleFp = buildTitleFingerprint(str(item.get("title") or ""))
        return canonicalUrl, guidHash, titleFp

    def _isAlreadyInDb(
        self,
        conn: sqlite3.Connection,
        canonicalUrl: str,
        guidHash: str,
        titleFp: str,
    ) -> bool:
        """Check whether any non-empty deduplication signal matches `seen_items`."""
        clauses: list[str] = []
        params: list[str] = []

        if canonicalUrl:
            clauses.append("canonical_url = ?")
            params.append(canonicalUrl)
        if guidHash:
            clauses.append("guid_hash = ?")
            params.append(guidHash)
        if titleFp:
            clauses.append("title_fingerprint = ?")
            params.append(titleFp)

        if not clauses:
            return False

        query = f"SELECT 1 FROM seen_items WHERE {' OR '.join(clauses)} LIMIT 1"
        return conn.execute(query, params).fetchone() is not None

    def filterUnseenItems(
        self,
        items: list[dict],
        lookbackHours: int | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Partition incoming feed items into fresh unseen items and older seeded items.

        Deduplicates both against `seen_items` in SQLite AND within the current
        in-memory batch (preventing duplicate processing when the same story lands
        in both MINING.com's main feed and its commodity-specific Gold/Nickel feed).

        Unseen items older than `lookbackHours` (when supplied) or older than
        `MAX_ITEM_AGE_DAYS` (always enforced) are placed into `olderSeededItems`
        so the caller can mark them as seen in SQLite without spending Gemini tokens
        on historical archive posts.
        """
        if not items:
            return [], []

        nowUtc = datetime.now(timezone.utc)
        maxAgeCutoff = nowUtc - timedelta(days=MAX_ITEM_AGE_DAYS)
        if lookbackHours is not None:
            lookbackCutoff = nowUtc - timedelta(hours=lookbackHours)
            effectiveCutoff = max(maxAgeCutoff, lookbackCutoff)
        else:
            effectiveCutoff = maxAgeCutoff

        seenUrlsInBatch: set[str] = set()
        seenGuidsInBatch: set[str] = set()
        seenTitlesInBatch: set[str] = set()

        unseenItems: list[dict] = []
        olderSeededItems: list[dict] = []

        with self._connect() as conn:
            for item in items:
                canonicalUrl, guidHash, titleFp = self._extractItemKeys(item)

                # Skip empty shells lacking all identifying fields.
                if not canonicalUrl and not guidHash and not titleFp:
                    continue

                # 1. Check within-batch duplicate signals first.
                if (
                    (canonicalUrl and canonicalUrl in seenUrlsInBatch)
                    or (guidHash and guidHash in seenGuidsInBatch)
                    or (titleFp and titleFp in seenTitlesInBatch)
                ):
                    continue

                # 2. Check persistent SQLite deduplication table across all 3 signals.
                if self._isAlreadyInDb(conn, canonicalUrl, guidHash, titleFp):
                    if canonicalUrl:
                        seenUrlsInBatch.add(canonicalUrl)
                    if guidHash:
                        seenGuidsInBatch.add(guidHash)
                    if titleFp:
                        seenTitlesInBatch.add(titleFp)
                    continue

                # Record keys in batch sets so subsequent feed copies in this run are skipped.
                if canonicalUrl:
                    seenUrlsInBatch.add(canonicalUrl)
                if guidHash:
                    seenGuidsInBatch.add(guidHash)
                if titleFp:
                    seenTitlesInBatch.add(titleFp)

                # Ensure `canonicalUrl` is populated on the returned copy for downstream consumers.
                enrichedCopy = dict(item)
                if canonicalUrl and not enrichedCopy.get("canonicalUrl"):
                    enrichedCopy["canonicalUrl"] = canonicalUrl

                pubDt = _parseDateUtcOrNone(enrichedCopy.get("publishedAt"))
                if pubDt is not None and pubDt < effectiveCutoff:
                    olderSeededItems.append(enrichedCopy)
                else:
                    unseenItems.append(enrichedCopy)

        return unseenItems, olderSeededItems

    def markItemsSeen(self, items: list[dict], wasRelevant: bool = True) -> None:
        """Record items in `seen_items` so future scans never re-process them.

        If an item's `canonical_url` or `guid_hash` already exists (for example,
        updating `was_relevant` after Gemini flags an item as off-topic noise),
        the existing row is updated in place rather than duplicated.
        """
        if not items:
            return

        nowIso = datetime.now(timezone.utc).isoformat()
        relevanceFlag = 1 if wasRelevant else 0

        with self._connect() as conn:
            for rawEntry in items:
                # Defensively tolerate plain URL strings if passed by a caller.
                item = {"url": rawEntry} if isinstance(rawEntry, str) else rawEntry
                canonicalUrl, guidHash, titleFp = self._extractItemKeys(item)
                if not canonicalUrl and not guidHash and not titleFp:
                    continue

                rawUrl = str(item.get("url") or canonicalUrl)
                title = str(item.get("title") or "")
                sourceId = str(item.get("sourceId") or "")
                publishedAt = str(item.get("publishedAt") or "")

                existingRow = None
                if canonicalUrl:
                    existingRow = conn.execute(
                        "SELECT id FROM seen_items WHERE canonical_url = ? LIMIT 1",
                        (canonicalUrl,),
                    ).fetchone()
                if existingRow is None and guidHash:
                    existingRow = conn.execute(
                        "SELECT id FROM seen_items WHERE guid_hash = ? LIMIT 1",
                        (guidHash,),
                    ).fetchone()

                if existingRow is not None:
                    conn.execute(
                        """
                        UPDATE seen_items
                        SET last_seen_at = ?,
                            was_relevant = ?,
                            guid_hash = CASE WHEN guid_hash = '' THEN ? ELSE guid_hash END,
                            title_fingerprint = CASE
                                WHEN title_fingerprint = '' THEN ? ELSE title_fingerprint
                            END
                        WHERE id = ?
                        """,
                        (nowIso, relevanceFlag, guidHash, titleFp, existingRow["id"]),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO seen_items (
                            canonical_url,
                            raw_url,
                            guid_hash,
                            title_fingerprint,
                            title,
                            source_id,
                            published_at,
                            first_seen_at,
                            last_seen_at,
                            was_relevant
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            canonicalUrl,
                            rawUrl,
                            guidHash,
                            titleFp,
                            title,
                            sourceId,
                            publishedAt,
                            nowIso,
                            nowIso,
                            relevanceFlag,
                        ),
                    )

    def getRecentStoryHeadlines(self, days: int = 7, limit: int = 80) -> list[dict]:
        """Fetch recent published stories so Gemini can suppress follow-on rewrites.

        Supplying the past week's headlines and summaries into the Gemini prompt
        prevents a minor re-write published 12 hours later on a second outlet
        from being surfaced as a brand-new development.
        """
        cutoffIso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.id, s.pillar, s.headline, s.summary, s.published_at
                FROM stories AS s
                INNER JOIN scan_runs AS r ON r.id = s.run_id
                WHERE (s.published_at >= ? OR r.started_at >= ?)
                ORDER BY s.published_at DESC, s.id DESC
                LIMIT ?
                """,
                (cutoffIso, cutoffIso, limit),
            ).fetchall()

        return [
            {
                "id": int(row["id"]),
                "pillar": row["pillar"],
                "headline": row["headline"],
                "summary": row["summary"],
                "publishedAt": row["published_at"],
            }
            for row in rows
        ]

    def recordFeedHealth(self, healthRecords: list[dict]) -> None:
        """Upsert latest HTTP status, item count, and latency metrics per RSS feed."""
        if not healthRecords:
            return

        nowIso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            for record in healthRecords:
                conn.execute(
                    """
                    INSERT INTO feed_health (
                        source_id,
                        source_name,
                        url,
                        status,
                        items_fetched,
                        latency_ms,
                        error,
                        checked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET
                        source_name = excluded.source_name,
                        url = excluded.url,
                        status = excluded.status,
                        items_fetched = excluded.items_fetched,
                        latency_ms = excluded.latency_ms,
                        error = excluded.error,
                        checked_at = excluded.checked_at
                    """,
                    (
                        str(record.get("sourceId") or ""),
                        str(record.get("sourceName") or ""),
                        str(record.get("url") or ""),
                        int(record.get("status") or 0),
                        int(record.get("itemsFetched") or 0),
                        int(record.get("latencyMs") or 0),
                        record.get("error"),
                        str(record.get("checkedAt") or nowIso),
                    ),
                )

    def getFeedHealth(self) -> list[dict]:
        """Return the latest recorded health snapshot for every polled RSS feed."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    source_id,
                    source_name,
                    url,
                    status,
                    items_fetched,
                    latency_ms,
                    error,
                    checked_at
                FROM feed_health
                ORDER BY source_name ASC
                """
            ).fetchall()

        return [
            {
                "sourceId": row["source_id"],
                "sourceName": row["source_name"],
                "url": row["url"],
                "status": int(row["status"]),
                "itemsFetched": int(row["items_fetched"]),
                "latencyMs": int(row["latency_ms"]),
                "error": row["error"],
                "checkedAt": row["checked_at"],
            }
            for row in rows
        ]

    def createScanRun(self, startedAt: str) -> int:
        """Insert a new `'running'` scan edition row and return its integer ID."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO scan_runs (started_at, status)
                VALUES (?, 'running')
                """,
                (startedAt,),
            )
            return int(cursor.lastrowid)

    def completeScanRun(
        self,
        runId: int,
        stats: dict,
        executiveSummary: dict,
        stories: list[dict],
        reportPath: str | None = None,
    ) -> None:
        """Persist scan metrics, executive summary, and consolidated stories atomically."""
        completedAt = str(
            stats.get("completedAt") or datetime.now(timezone.utc).isoformat()
        )
        status = str(stats.get("status") or "completed")
        feedsChecked = int(stats.get("feedsChecked") or 0)
        rawItemsFound = int(stats.get("rawItemsFound") or 0)
        newItemsProcessed = int(stats.get("newItemsProcessed") or 0)
        storiesPublished = int(stats.get("storiesPublished", len(stories)))
        errorText = stats.get("error")

        normalisedExecSummary = {
            "leadTakeaway": str((executiveSummary or {}).get("leadTakeaway") or ""),
            "critical_minerals": str(
                (executiveSummary or {}).get("critical_minerals") or ""
            ),
            "gold": str((executiveSummary or {}).get("gold") or ""),
            "industrial_minerals": str(
                (executiveSummary or {}).get("industrial_minerals")
                or (executiveSummary or {}).get("nickel")
                or ""
            ),
            "mining_broad": str((executiveSummary or {}).get("mining_broad") or ""),
        }

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE scan_runs
                SET completed_at = ?,
                    status = ?,
                    feeds_checked = ?,
                    raw_items_found = ?,
                    new_items_processed = ?,
                    stories_published = ?,
                    executive_summary_json = ?,
                    report_path = COALESCE(?, report_path),
                    error = ?
                WHERE id = ?
                """,
                (
                    completedAt,
                    status,
                    feedsChecked,
                    rawItemsFound,
                    newItemsProcessed,
                    storiesPublished,
                    json.dumps(normalisedExecSummary, ensure_ascii=False),
                    str(reportPath) if reportPath is not None else None,
                    errorText,
                    runId,
                ),
            )

            # Clear any partial story rows for idempotency before inserting in rank order.
            conn.execute("DELETE FROM stories WHERE run_id = ?", (runId,))
            for story in stories:
                conn.execute(
                    """
                    INSERT INTO stories (
                        run_id,
                        pillar,
                        headline,
                        summary,
                        why_it_matters,
                        impact_level,
                        commodities_json,
                        entities_json,
                        sources_json,
                        published_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        runId,
                        str(story.get("pillar") or "mining_broad"),
                        str(story.get("headline") or ""),
                        str(story.get("summary") or ""),
                        str(story.get("whyItMatters") or ""),
                        str(story.get("impactLevel") or "Medium"),
                        json.dumps(story.get("commodities") or [], ensure_ascii=False),
                        json.dumps(story.get("entities") or [], ensure_ascii=False),
                        json.dumps(story.get("sources") or [], ensure_ascii=False),
                        str(story.get("publishedAt") or ""),
                    ),
                )

    def updateScanReportPath(self, runId: int, reportPath: str) -> None:
        """Attach the generated standalone HTML report path to a completed scan run."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE scan_runs SET report_path = ? WHERE id = ?",
                (str(reportPath), runId),
            )

    def _hydrateScanRun(
        self,
        conn: sqlite3.Connection,
        runRow: sqlite3.Row,
    ) -> dict:
        """Assemble a complete `scanRun` dictionary with nested deserialised stories."""
        runId = int(runRow["id"])
        try:
            execSummary = json.loads(runRow["executive_summary_json"] or "{}")
        except json.JSONDecodeError:
            execSummary = {}

        defaultExec = {
            "leadTakeaway": "",
            "critical_minerals": "",
            "gold": "",
            "industrial_minerals": "",
            "mining_broad": "",
        }
        if isinstance(execSummary, dict):
            defaultExec.update(execSummary)
            if not defaultExec.get("industrial_minerals") and execSummary.get("nickel"):
                defaultExec["industrial_minerals"] = str(execSummary["nickel"])

        storyRows = conn.execute(
            """
            SELECT
                id,
                pillar,
                headline,
                summary,
                why_it_matters,
                impact_level,
                commodities_json,
                entities_json,
                sources_json,
                published_at
            FROM stories
            WHERE run_id = ?
            ORDER BY id ASC
            """,
            (runId,),
        ).fetchall()

        stories: list[dict] = []
        for sRow in storyRows:
            stories.append({
                "id": int(sRow["id"]),
                "pillar": sRow["pillar"],
                "headline": sRow["headline"],
                "summary": sRow["summary"],
                "whyItMatters": sRow["why_it_matters"],
                "impactLevel": sRow["impact_level"],
                "commodities": json.loads(sRow["commodities_json"] or "[]"),
                "entities": json.loads(sRow["entities_json"] or "[]"),
                "sources": json.loads(sRow["sources_json"] or "[]"),
                "publishedAt": sRow["published_at"],
            })

        return {
            "id": runId,
            "startedAt": runRow["started_at"],
            "completedAt": runRow["completed_at"],
            "status": runRow["status"],
            "feedsChecked": int(runRow["feeds_checked"]),
            "rawItemsFound": int(runRow["raw_items_found"]),
            "newItemsProcessed": int(runRow["new_items_processed"]),
            "storiesPublished": int(runRow["stories_published"]),
            "executiveSummary": defaultExec,
            "reportPath": runRow["report_path"],
            "error": runRow["error"],
            "stories": stories,
        }

    def getLatestScanRun(self) -> dict | None:
        """Return the most recent completed scan run (falling back to latest run if none completed)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM scan_runs
                WHERE status = 'completed'
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1"
                ).fetchone()
            if row is None:
                return None
            return self._hydrateScanRun(conn, row)

    def getScanRun(self, runId: int) -> dict | None:
        """Retrieve a specific scan run edition and all of its stories by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM scan_runs WHERE id = ? LIMIT 1",
                (runId,),
            ).fetchone()
            if row is None:
                return None
            return self._hydrateScanRun(conn, row)

    def listScanRuns(self, limit: int = 25) -> list[dict]:
        """List recent scan runs newest-first for the dashboard Edition Archive selector."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM scan_runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._hydrateScanRun(conn, row) for row in rows]
