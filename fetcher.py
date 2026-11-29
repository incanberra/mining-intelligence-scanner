"""Asynchronous RSS/Atom feed harvester and clean full-text article extractor.

Mining news outlets publish across heterogeneous XML dialects (WordPress RSS 2.0
with `<content:encoded>`, Substack RSS, custom XML feeds with UTF-8 BOM bytes,
and Atom `<entry>` feeds) and diverse regional timezones (`EST`, `AEDT`, `AWST`,
`SAST`, `GMT`). Polling feeds concurrently behind a bounded semaphore keeps
wall-clock scan latency low without triggering rate-limit blocks on shared hosts.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import re
import time
from typing import Coroutine, TypeVar
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx

from config import DEFAULT_HEADERS, MIN_RSS_WORDS_FOR_SKIP, loadSources
from storage import TZ_OFFSETS, canonicaliseUrl

T = TypeVar("T")

# Maximum concurrent HTTP connections so multi-feed endpoints (such as the three
# MINING.com feeds) are never hammered simultaneously.
FETCH_CONCURRENCY: int = 6
FEED_TIMEOUT_SECONDS: float = 12.0
ARTICLE_TIMEOUT_SECONDS: float = 10.0
MAX_ARTICLE_CHARS: int = 4000

_TZ_REGEX = re.compile(
    r"\b(" + "|".join(sorted(TZ_OFFSETS.keys(), key=len, reverse=True)) + r")\b"
)
_WHITESPACE_RE = re.compile(r"\s+")

# Boilerplate tags stripped prior to extracting article prose from HTML pages.
_NOISE_TAGS: tuple[str, ...] = (
    "script",
    "style",
    "noscript",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "iframe",
    "svg",
    "button",
)


def _runAsyncSynchronously(coro: Coroutine[object, object, T]) -> T:
    """Execute an async coroutine safely from synchronous CLI or Flask worker threads.

    If no event loop is active on the current thread (the standard case for CLI
    invocations and background `threading.Thread` workers), `asyncio.run` is used
    directly. If called from inside an already-running event loop (e.g. an async
    test harness), we offload execution to a dedicated single-thread executor so
    callers never hit `RuntimeError: asyncio.run() cannot be called from a running event loop`.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(asyncio.run, coro)
        return future.result()


def parsePubDate(rawDate: str | None) -> datetime:
    """Parse RFC 2822 or ISO-8601 publication timestamps into a UTC-aware `datetime`.

    Supports standard numeric offsets (`+0000`, `-05:00`), `Z` designators, and
    regional timezone abbreviations (`EST`, `EDT`, `CST`, `CDT`, `MST`, `MDT`,
    `PST`, `PDT`, `GMT`, `UTC`, `AEST`, `AEDT`, `AWST`, `SAST`). Falls back to
    the current UTC time if `rawDate` is missing or unparseable so malformed
    feed dates never crash a scan run.
    """
    if not rawDate or not str(rawDate).strip():
        return datetime.now(timezone.utc)

    cleaned = html.unescape(str(rawDate)).strip()
    # Collapse internal runs of whitespace/newlines occasionally emitted inside XML tags.
    cleaned = _WHITESPACE_RE.sub(" ", cleaned)

    # 1. Try ISO-8601 (`2026-11-26T14:30:00Z`, `2026-11-26T14:30:00+11:00`, `2026-11-26`).
    isoCandidate = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(isoCandidate)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    # 2. Normalise named timezone abbreviations to numeric RFC 2822 offsets before
    # calling `parsedate_to_datetime`, because Python's email parser ignores
    # Australian (`AEDT`, `AEST`, `AWST`) and South African (`SAST`) zone names.
    rfcCandidate = _TZ_REGEX.sub(lambda match: TZ_OFFSETS[match.group(1)], cleaned)
    try:
        dt = parsedate_to_datetime(rfcCandidate)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass

    # 3. Fallback common `YYYY/MM/DD HH:MM:SS` or `DD Mon YYYY` shapes without time.
    for fmt in ("%Y/%m/%d %H:%M:%S", "%d %b %Y", "%B %d, %Y"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return datetime.now(timezone.utc)


def _stripHtmlToCleanText(rawHtml: str) -> str:
    """Convert HTML markup from RSS `<description>` or `<content:encoded>` to clean prose."""
    if not rawHtml or not rawHtml.strip():
        return ""

    soup = BeautifulSoup(rawHtml, "lxml")
    for tag in soup.find_all(_NOISE_TAGS):
        tag.decompose()

    text = soup.get_text(separator=" ", strip=True)
    return _WHITESPACE_RE.sub(" ", html.unescape(text)).strip()


def _extractEntryUrl(entry: BeautifulSoup, feedBaseUrl: str) -> str:
    """Extract the primary article URL from either an RSS `<item>` or Atom `<entry>`."""
    # Atom `<link rel="alternate" href="..."/>` or `<link href="..."/>`
    for linkTag in entry.find_all("link"):
        relAttr = linkTag.get("rel")
        relValue = (
            " ".join(relAttr).lower()
            if isinstance(relAttr, list)
            else str(relAttr or "").lower()
        )
        if relValue in ("self", "enclosure", "hub", "replies"):
            continue
        href = (linkTag.get("href") or "").strip()
        if href:
            return urljoin(feedBaseUrl, href)
        linkText = linkTag.get_text(strip=True)
        if linkText:
            return urljoin(feedBaseUrl, linkText)

    # Fallback: RSS `<guid isPermaLink="true">https://...</guid>`
    guidTag = entry.find("guid")
    if guidTag:
        isPerma = str(guidTag.get("isPermaLink", "true")).lower() != "false"
        guidText = guidTag.get_text(strip=True)
        if isPerma and guidText.startswith(("http://", "https://")):
            return guidText

    return ""


def _parseFeedXml(rawBytes: bytes, source: dict) -> list[dict]:
    """Parse raw RSS 2.0 or Atom XML bytes into standardised article dictionaries.

    Passing raw `resp.content` bytes (after stripping any leading UTF-8 BOM or
    stray leading whitespace before `<?xml`) avoids encoding mismatches and XML
    prolog parse failures in `lxml`.
    """
    cleanedBytes = rawBytes.lstrip(b"\xef\xbb\xbf \t\r\n")
    soup = BeautifulSoup(cleanedBytes, "xml")

    entries = soup.find_all("item")
    if not entries:
        entries = soup.find_all("entry")

    sourceId = str(source.get("id") or "")
    sourceName = str(source.get("name") or sourceId)
    sourceUrl = str(source.get("url") or "")

    parsedItems: list[dict] = []
    for entry in entries:
        titleTag = entry.find("title")
        rawTitle = titleTag.get_text(" ", strip=True) if titleTag else ""
        # Unescape double-encoded entities (e.g. `&#8217;` inside CDATA titles).
        cleanTitle = _WHITESPACE_RE.sub(" ", html.unescape(rawTitle)).strip()

        url = _extractEntryUrl(entry, sourceUrl)
        if not cleanTitle or not url:
            continue

        canonicalUrl = canonicaliseUrl(url)

        guidTag = entry.find("guid") or entry.find("id")
        guid = guidTag.get_text(strip=True) if guidTag else ""
        if not guid:
            guid = canonicalUrl or url

        dateTag = (
            entry.find("pubDate")
            or entry.find("published")
            or entry.find("updated")
            or entry.find("dc:date")
            or entry.find("date")
        )
        rawDate = dateTag.get_text(strip=True) if dateTag else None
        publishedAt = parsePubDate(rawDate).isoformat()

        # Prefer full `<content:encoded>` / Atom `<content>` when richer than `<description>`.
        encodedTag = (
            entry.find("content:encoded")
            or entry.find("encoded")
            or entry.find("content")
        )
        descTag = entry.find("description") or entry.find("summary")

        encodedText = (
            _stripHtmlToCleanText(encodedTag.get_text()) if encodedTag else ""
        )
        descText = _stripHtmlToCleanText(descTag.get_text()) if descTag else ""
        rssText = encodedText if len(encodedText) >= len(descText) else descText

        # Collect category/topic tags from both RSS text content and Atom `term`/`label` attrs.
        categories: list[str] = []
        seenCats: set[str] = set()
        for catTag in entry.find_all("category"):
            catVal = (
                catTag.get("label")
                or catTag.get("term")
                or catTag.get_text(" ", strip=True)
                or ""
            )
            cleanCat = _WHITESPACE_RE.sub(" ", html.unescape(str(catVal))).strip()
            if cleanCat and cleanCat.lower() not in seenCats:
                seenCats.add(cleanCat.lower())
                categories.append(cleanCat)

        parsedItems.append({
            "sourceId": sourceId,
            "sourceName": sourceName,
            "title": cleanTitle,
            "url": url,
            "canonicalUrl": canonicalUrl,
            "guid": guid,
            "publishedAt": publishedAt,
            "rssText": rssText,
            "fullText": rssText[:MAX_ARTICLE_CHARS],
            "categories": categories,
        })

    return parsedItems


async def _fetchSingleFeed(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    source: dict,
) -> tuple[list[dict], dict]:
    """Fetch and parse a single RSS/Atom feed, capturing health telemetry."""
    sourceId = str(source.get("id") or "")
    sourceName = str(source.get("name") or sourceId)
    url = str(source.get("url") or "")
    checkedAt = datetime.now(timezone.utc).isoformat()

    async with semaphore:
        startPerf = time.perf_counter()
        try:
            resp = await client.get(url)
            latencyMs = int((time.perf_counter() - startPerf) * 1000)

            if resp.status_code >= 400:
                return [], {
                    "sourceId": sourceId,
                    "sourceName": sourceName,
                    "url": url,
                    "status": int(resp.status_code),
                    "itemsFetched": 0,
                    "latencyMs": latencyMs,
                    "error": f"HTTP {resp.status_code}",
                    "checkedAt": checkedAt,
                }

            items = _parseFeedXml(resp.content, source)
            return items, {
                "sourceId": sourceId,
                "sourceName": sourceName,
                "url": url,
                "status": int(resp.status_code),
                "itemsFetched": len(items),
                "latencyMs": latencyMs,
                "error": None,
                "checkedAt": checkedAt,
            }
        except Exception as exc:
            latencyMs = int((time.perf_counter() - startPerf) * 1000)
            return [], {
                "sourceId": sourceId,
                "sourceName": sourceName,
                "url": url,
                "status": 0,
                "itemsFetched": 0,
                "latencyMs": latencyMs,
                "error": f"{type(exc).__name__}: {exc}",
                "checkedAt": checkedAt,
            }


async def fetchAllFeedsAsync(
    sources: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Concurrently poll all enabled RSS feeds using `httpx.AsyncClient`."""
    configuredSources = loadSources() if sources is None else sources
    enabledSources = [s for s in configuredSources if s.get("enabled", True)]
    if not enabledSources:
        return [], []

    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
    async with httpx.AsyncClient(
        headers=DEFAULT_HEADERS,
        follow_redirects=True,
        timeout=FEED_TIMEOUT_SECONDS,
    ) as client:
        tasks = [
            _fetchSingleFeed(client, semaphore, source) for source in enabledSources
        ]
        results = await asyncio.gather(*tasks)

    allRawItems: list[dict] = []
    healthRecords: list[dict] = []
    for feedItems, healthRecord in results:
        allRawItems.extend(feedItems)
        healthRecords.append(healthRecord)

    return allRawItems, healthRecords


def fetchAllFeeds(
    sources: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Fetch all enabled RSS feeds concurrently and return `(rawItems, feedHealthRecords)`."""
    return _runAsyncSynchronously(fetchAllFeedsAsync(sources))


def _extractArticleBody(rawHtml: str) -> str:
    """Extract clean editorial body text from a fetched mining news web page.

    Prioritises semantic `<article>` and `<main>` containers before falling back
    to substantive `<p>` elements across `<body>`, removing navigation chrome,
    scripts, and cookie/newsletter banners, and capping at ~4000 characters so
    LLM context budgets remain crisp and focused on core facts.
    """
    if not rawHtml or not rawHtml.strip():
        return ""

    soup = BeautifulSoup(rawHtml, "lxml")
    for tag in soup.find_all(_NOISE_TAGS):
        tag.decompose()

    # Remove common newsletter/related-posts/cookie clutter blocks by class/id hints
    # while being careful never to strip `<article>` or `<body>` itself.
    clutterPattern = re.compile(
        r"(cookie|newsletter|subscribe|related-posts|share-buttons|comments|sidebar|advert)",
        re.IGNORECASE,
    )
    for node in list(soup.find_all(["div", "section"])):
        if node.attrs is None:
            continue
        classes = " ".join(node.get("class") or [])
        elemId = str(node.get("id") or "")
        if clutterPattern.search(f"{classes} {elemId}"):
            # Only remove if it does not wrap the primary `<article>` tag.
            if node.find("article") is None:
                node.decompose()

    container = soup.find("article") or soup.find("main") or soup.body or soup

    paragraphs: list[str] = []
    for pTag in container.find_all("p"):
        text = _WHITESPACE_RE.sub(" ", html.unescape(pTag.get_text(" ", strip=True))).strip()
        # Skip tiny UI crumbs ("Share", "Read more", "2 min read") under 35 chars.
        if len(text) >= 35:
            paragraphs.append(text)

    combined = "\n\n".join(paragraphs).strip()
    if len(combined) < 120:
        # Fallback if the publisher renders body copy inside `<div>` blocks rather than `<p>`.
        fallbackText = _WHITESPACE_RE.sub(
            " ", html.unescape(container.get_text(" ", strip=True))
        ).strip()
        if len(fallbackText) > len(combined):
            combined = fallbackText

    return combined[:MAX_ARTICLE_CHARS]


async def _enrichSingleArticle(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    item: dict,
    minWords: int,
) -> dict:
    """Fetch full webpage prose for a single item when its RSS snippet is brief."""
    enriched = dict(item)
    rssText = str(enriched.get("rssText") or "")
    existingFull = str(enriched.get("fullText") or "")

    # Skip network round-trip when the RSS feed already supplied a detailed body
    # (for example, Substack essays or full-text WordPress feeds >= 180 words).
    if len(rssText.split()) >= minWords:
        enriched["fullText"] = (existingFull or rssText)[:MAX_ARTICLE_CHARS]
        return enriched

    url = str(enriched.get("url") or "")
    if not url.startswith(("http://", "https://")):
        enriched["fullText"] = rssText[:MAX_ARTICLE_CHARS]
        return enriched

    async with semaphore:
        try:
            resp = await client.get(url)
            if resp.status_code < 400 and resp.text:
                extracted = _extractArticleBody(resp.text)
                # Keep whichever representation carries more substantive detail.
                if len(extracted) > len(rssText):
                    enriched["fullText"] = extracted
                else:
                    enriched["fullText"] = rssText[:MAX_ARTICLE_CHARS]
            else:
                enriched["fullText"] = rssText[:MAX_ARTICLE_CHARS]
        except Exception:
            # Clean fallback on HTTP timeouts, TLS resets, or paywall blocks.
            enriched["fullText"] = rssText[:MAX_ARTICLE_CHARS]

    return enriched


async def enrichArticlesWithFullTextAsync(
    items: list[dict],
    minWords: int = MIN_RSS_WORDS_FOR_SKIP,
) -> list[dict]:
    """Concurrently enrich unseen articles whose RSS body has fewer than `minWords` words."""
    if not items:
        return []

    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
    async with httpx.AsyncClient(
        headers=DEFAULT_HEADERS,
        follow_redirects=True,
        timeout=ARTICLE_TIMEOUT_SECONDS,
    ) as client:
        tasks = [
            _enrichSingleArticle(client, semaphore, item, minWords) for item in items
        ]
        return list(await asyncio.gather(*tasks))


def enrichArticlesWithFullText(
    items: list[dict],
    minWords: int = MIN_RSS_WORDS_FOR_SKIP,
) -> list[dict]:
    """Enrich unseen items with extracted `<article>`/`<main>`/`<p>` text concurrently."""
    return _runAsyncSynchronously(enrichArticlesWithFullTextAsync(items, minWords=minWords))
