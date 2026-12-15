"""
Gemini AI analyst summarisation and cross-site event deduplication engine.

This module transforms raw, unseen mining RSS/article items into a structured,
decision-focused intelligence briefing organised across four sector pillars:
    - critical_minerals
    - gold
    - nickel
    - mining_broad

Why a two-tier batched + consolidation pipeline is used:
    1. Context quality & token discipline: Passing 60+ full-text articles in a
       single prompt degrades recall on mid-prompt items and risks output token
       truncation. Chunking into batches of up to 20 items keeps Gemini's
       attention sharp so concrete figures (tonnes, grades, capex, tickers) are
       preserved accurately.
    2. Cross-batch event clustering: When an initial 48-hour scan spans multiple
       batches, the same major announcement (e.g. a BHP deal or WA nickel closure)
       may appear in Batch 1 via MINING.com and Batch 2 via Stockhead. A lightweight
       second-stage consolidation pass merges cross-batch duplicates and writes a
       single coherent Executive Summary across all surviving stories.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import inspect
import json
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# Allow summariser.py to run standalone (e.g. isolated smoke tests) even before
# config.py is present or when invoked outside the full application package.
try:
    from config import (
        GEMINI_MODEL as CONFIG_GEMINI_MODEL,
        loadWatchlist,
        matchWatchlistAlerts,
    )
except ImportError:
    CONFIG_GEMINI_MODEL = "gemini-2.5-flash"

    def loadWatchlist(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    def matchWatchlistAlerts(*_args: Any, **_kwargs: Any) -> list[str]:
        return []

logger = logging.getLogger(__name__)

# Batch size balances prompt density against output schema completeness.
MAX_BATCH_SIZE = 20
# Cap per-article body text at ~2,500 characters (~400-450 words) because the
# lead paragraphs of mining press releases and trade articles hold 95% of hard
# metrics (intercepts, capex, deal terms, tickers) while keeping latency low.
MAX_ARTICLE_CHARS = 2500

# Cap concurrent batch requests so a 150+ article 48h bootstrap scan finishes
# ~3x faster without triggering per-minute Gemini rate-limit throttling.
MAX_CONCURRENT_BATCHES = 3

# Ordered fallback chain placing proven low-latency Flash-Lite models ahead of
# heavier preview endpoints so 20-article batches complete in ~8-14s reliably.
FALLBACK_GEMINI_MODELS: tuple[str, ...] = (
    "gemini-flash-lite-latest",
    "gemini-2.5-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-3.8-flash",
    "gemini-2.0-flash",
)

# Cache models confirmed retired/404 and remember the most recently verified
# healthy model across worker threads so multi-batch scans avoid redundant probes.
MODEL_STATE_LOCK = threading.Lock()
UNAVAILABLE_MODELS: set[str] = set()
PREFERRED_WORKING_MODEL: list[str] = []

VALID_PILLARS: tuple[str, ...] = (
    "critical_minerals",
    "gold",
    "industrial_minerals",
    "mining_broad",
)
VALID_IMPACT_LEVELS: tuple[str, ...] = ("High", "Medium", "Watch")
IMPACT_SORT_RANK: dict[str, int] = {"High": 0, "Medium": 1, "Watch": 2}

NO_DEVELOPMENTS_TEXT = "No new developments in this window."

SYSTEM_INSTRUCTION = """You are a senior Australian resources and commodities analyst drafting concise, decision-focused news summaries and takeaways for busy senior readers.

HOUSE WRITING STYLE & QUALITY ASSURANCE (apply strictly to `leadTakeaway`, `summary`, `whyItMatters`, `headline`, and `executiveSummary`):
- **Core standard:** Write correct, lucid, concise, direct Australian English that a busy senior reader grasps in one pass. Never label any text, header, or summary as being from 'Office of National Intelligence' or 'ONI', and never use 'BLUF'.
- **Structure & readability:** Put the main point or key judgment before supporting detail. Prefer subject-verb-object order and active voice (use passive voice only when the actor is unknown, irrelevant, or deliberately de-emphasised). Aim for ~15 words per sentence on average; split or simplify sentences over ~25 words. Remove empty openings ('there is', 'there are'), double negatives, noun trains, long verb strings, and repeated points.
- **Analytical discipline:** Distinguish fact, reported claim, inference, and forecast clearly. Make actors, actions, mechanisms, baselines, and time horizons explicit. Attribute claims accurately without manufacturing precision or distorting quoted meaning.
- **Plain, precise wording:** Use adjectives and adverbs sparingly and avoid emotive labels. Replace inflated phrases with direct words (`use` not `utilise`, `before` not `prior to`, `because` not `due to the fact that`, `help` not `provide assistance`, `about` not `in relation to`, `start` not `commence`, `try` not `attempt`). Replace vague verbs and nouns (`impact`, `shape`, `influence`, `reflect`, `engage`, `affect`, `transform`, `address`, `challenge`, `scenario`, `issue`, `potential`, `process`, `level`) whenever an exact action or measurable claim is available.
- **Australian spelling & house mechanics:** Use Australian spelling and preferred forms: `judgment` (not `judgement`), `while`, `among`, `towards`, `focused`, `targeted`, `under way`, `policymaker`, `learnt`, `macroeconomic`, `socioeconomic`, `drawdown` (noun), `draw down` (verb), `mineralisation` (not `mineralization`), `organisation`, `prioritise`, `optimise`, `stabilise`, `modernise`, `capitalise`, `commercialise`, `decarbonise`, `nationalise`, `realise`, `authorise`, `programme`, `sulphur`/`sulphide`, `aluminium`, `centre`, `labour`, `favour`, `licence` (noun), `tonne` (not `metric ton`).
  * Dates: day-month-year without commas or ordinal suffixes (e.g. `1 December 2026`).
  * Numbers & percentages: words one to nine in ordinary text, numerals for 10 and above; numerals for all compared figures, measurements, statistics, dates, and times; leading `0` before decimals below 1 (`0.5%`); `%` with numerals and no space (`15%`, citing underlying values where a percentage alone could mislead).
  * Currency: symbol before numeral with no space (`A$`, `US$`, `C$`); use `A$` when another currency appears.
  * Punctuation & acronyms: single quotation marks (`'...'`, double only inside quotes); no comma before the final `and` or `or` in a list unless needed for clarity; define unfamiliar acronyms on first use and keep acronym count low.
- **Pre-output QA check:** Before emitting JSON, verify each `leadTakeaway`, `summary`, `whyItMatters`, and `executiveSummary` passes four checks: (1) Meaning & evidence (main point clear on first pass; actors, actions, baselines, and attribution accurate); (2) Structure & readability (main point first; active voice; sentences crisp and under ~25 words); (3) Language (plain precise verbs, no jargon/filler); (4) Mechanics (Australian spelling, date/number/currency/quote rules).

Follow these analytical rules strictly:
1. STRICT MINING RELEVANCE GATE (irrelevantIndices):
   - ONLY include articles directly concerning **mineral extraction (mining/quarrying), mining or mineral exploration companies, smelting/refining/mineral processing/metal recycling, mining equipment/technology/safety, or raw mineral/metal commodity markets & mining policy**.
   - HARD EXCLUDE (`irrelevantIndices`): Pure technology, AI chips/GPUs/semiconductor sales or chip export controls (e.g. Nvidia, AMD, Intel, TSMC, OpenAI, data centres, cloud software, cybersecurity), consumer electronics, biotech/pharma/medtech/clinical trials, cannabis, cryptocurrency/blockchain/altcoins, general equities/housing/macro economic news that does not centre on metals or mining, and conference/summit/webinar/podcast promotional articles without concrete operational or market news. (Note: AI or autonomous tech deployed directly inside a mine or geological exploration project IS relevant mining news; pure semiconductor/AI chip sales like Nvidia chip orders is NOT mining news and MUST be excluded.)

2. SUPPRESS ALREADY-REPORTED EVENTS (duplicateOfRecentIndices):
   - Compare every candidate article against the provided RECENTLY REPORTED STORIES (past 7 days).
   - If an article merely repeats an announcement, price move, or corporate event already covered in RECENTLY REPORTED STORIES with NO material new development (no new regulatory decision, updated deal value, new drill results, or fresh operational change), do NOT create a story for it — place its articleIndex in duplicateOfRecentIndices.

3. STRICT SINGLE-EVENT CONSOLIDATION (NEVER GROUP BY THEME OR SECTOR):
   - DEFAULT TO ONE ARTICLE PER STORY (`articleIndices` of length 1).
   - Merge 2 or more `articleIndices` ONLY when multiple outlets report on the **exact same specific corporate announcement, M&A transaction, mine/project study or drill result, mine incident, or single government policy decision** involving the **same primary company, mine, or project** (for example: two outlets both reporting China Railway's US$600M Zimbabwe gold deal, or two outlets both reporting Tudor Gold's Treaty Creek PEA).
   - STRICTLY FORBID THEMATIC OR SECTOR ROUNDUPS: NEVER bundle separate companies, separate mines/projects, separate countries, separate analyst commentaries, or multiple daily gold/copper market articles into one composite story! Never write composite headlines joining two different stories with "as" or "while" (e.g. "Company A expands X as Company B pursues Y" is FORBIDDEN — emit separate stories!).
   - Two different articles from the SAME `sourceName` are separate editorial stories from that publication — do NOT merge articles sharing the same `sourceName` unless they report on the exact same named company/project transaction.

4. PILLAR CLASSIFICATION (choose strictly ONE per story):
   - "gold": Gold exploration/drilling, gold mine production/guidance, bullion prices & central bank buying, gold M&A, gold royalties/streaming. (Route primary gold stories here unless the story is specifically about shifting into copper/nickel/tin/lead.)
   - "industrial_minerals": Stories about **Copper, Lead, Tin, or Nickel** — including copper/lead/tin/nickel exploration, mine production, smelting/refining/HPAL, concentrates, offtakes, M&A, mine closures/restarts, and market supply-demand balances. IMPORTANT: Always classify Copper, Lead, Tin, and Nickel stories under `"industrial_minerals"` (NOT `"critical_minerals"` and NOT `"mining_broad"`).
   - "critical_minerals": Lithium, rare earths, cobalt, graphite, antimony, tungsten, vanadium, uranium, manganese, scandium, gallium/germanium, battery/magnet supply chains (excluding copper, lead, tin, and nickel), government critical-minerals strategies, mineral export controls, and critical-mineral offtakes/financing.
   - "mining_broad": Iron ore, metallurgical & thermal coal, bauxite/alumina/aluminium, potash/fertilisers, PGMs/silver/zinc (when not primarily lead/copper/tin/nickel), diversified major corporate news, mining equipment/automation/safety, and general sector-wide permitting/taxation/finance.

5. EDITORIAL QUALITY & METRIC PRESERVATION:
   - headline: Crisp, active-voice, single-event analytical headline in Australian English (maximum 14 words; zero clickbait).
   - summary: 2 to 3 concise, active-voice sentences (~15 words average, simplifying any sentence over ~25 words) putting the main development before background. Preserve concrete figures wherever present: tonnages (Mt, kt), grades (g/t Au, % Ni, % Cu, % Li2O, ppm TREO), drill widths, costs, capex/deal values (A$, US$, C$), mine/project names, jurisdictions, dates (`1 December 2026`), and tickers (ASX, TSX, NYSE, LSE). Distinguish fact from reported claim or forecast. NEVER use filler openings ('This article discusses...', 'According to reports...', 'There is...').
   - whyItMatters: Exactly 1 sharp, plain-English analytical sentence naming the concrete market, supply-chain, pricing, or project-economics mechanism (avoid vague verbs like 'impacts', 'shapes', or 'reflects').
   - impactLevel:
       * "High": Major M&A (>US$200M), mine closures/restarts, Tier-1 discovery/resource upgrades, binding government mining policy/export bans/funding, or sharp market-moving supply disruptions.
       * "Medium": Notable feasibility studies (DFS/PFS/PEA), mid-tier project financing/offtakes, meaningful production/guidance updates, or substantial exploration intercepts.
       * "Watch": Early-stage exploration results, minor corporate/board updates, routine permitting milestones, or general market commentary.
   - commodities: 1 to 4 clean Title Case tags (e.g. ["Gold"], ["Nickel", "Indonesia"], ["Rare Earths", "Critical Minerals"], ["Copper", "M&A"]).
   - entities: Up to 5 key companies, projects/mines, or government agencies mentioned.
   - PRIORITY WATCHLIST ALERT ENTITIES: If an input article mentions any of **Lynas (Lynas Rare Earths), Arafura (Arafura Rare Earths), Nolans Bore (or Nolans project), Northern Minerals, Iluka Resources (Iluka), Browns Range, Energy Minerals, Energy Fuels, MP Materials, Mountain Pass, Carester, or Caremag**, ALWAYS retain the mining story, explicitly name that watched company/project in `entities`, and mention its role in `summary` so downstream News Alerts trigger reliably.

6. MUTUAL EXCLUSIVITY:
   - Every input articleIndex in the batch must be accounted for in AT MOST ONE bucket: either cited in a story's articleIndices, listed in irrelevantIndices, or listed in duplicateOfRecentIndices."""


# ============================================================================
# Structured Output Schemas (Pydantic models for google-genai response_schema)
# ============================================================================


class StoryDraftSchema(BaseModel):
    """Schema for a single consolidated mining intelligence story from a batch."""

    articleIndices: list[int] = Field(
        description="Global integer indices of the input articles merged into this story."
    )
    pillar: Literal["critical_minerals", "gold", "industrial_minerals", "mining_broad"] = Field(
        description="Primary commodity/sector pillar for this development ('industrial_minerals' for Copper, Lead, Tin, and Nickel)."
    )
    headline: str = Field(
        description="Crisp, active-voice analytical headline in Australian English (max 14 words)."
    )
    summary: str = Field(
        description="2-3 information-dense sentences preserving concrete figures, project names, jurisdictions, and tickers."
    )
    whyItMatters: str = Field(
        description="1 sharp sentence explaining market, supply-chain, pricing, or strategic significance."
    )
    impactLevel: Literal["High", "Medium", "Watch"] = Field(
        description="Materiality tier: High, Medium, or Watch."
    )
    commodities: list[str] = Field(
        description="1 to 4 clean Title Case commodity or thematic tags."
    )
    entities: list[str] = Field(
        description="Up to 5 key companies, mines, or government bodies."
    )


class ExecutiveSummarySchema(BaseModel):
    """Schema for the five-part executive briefing header."""

    leadTakeaway: str = Field(
        description="1-2 punchy analytical sentences capturing the single most consequential theme or headline event across the scan."
    )
    critical_minerals: str = Field(
        description="1-2 analytical sentences synthesising Critical Minerals stories in this scan, or explicitly stating no new developments occurred."
    )
    gold: str = Field(
        description="1-2 analytical sentences synthesising Gold stories in this scan, or explicitly stating no new developments occurred."
    )
    industrial_minerals: str = Field(
        description="1-2 analytical sentences synthesising Industrial Minerals (Copper, Lead, Tin, and Nickel) stories in this scan, or explicitly stating no new developments occurred."
    )
    mining_broad: str = Field(
        description="1-2 analytical sentences synthesising Broad Mining stories in this scan, or explicitly stating no new developments occurred."
    )


class BatchAnalysisSchema(BaseModel):
    """Schema returned by Gemini for each chunk of up to 20 unseen articles."""

    stories: list[StoryDraftSchema] = Field(
        description="Consolidated, relevant, non-duplicate mining developments extracted from this batch."
    )
    irrelevantIndices: list[int] = Field(
        description="Global integer articleIndices excluded as non-mining noise, promos, or advertorials."
    )
    duplicateOfRecentIndices: list[int] = Field(
        description="Global integer articleIndices suppressed because they repeat RECENTLY REPORTED STORIES with no material new development."
    )
    executiveSummary: ExecutiveSummarySchema = Field(
        description="Grounded executive briefing sentences covering strictly the stories in this batch."
    )


class ConsolidatedStorySchema(BaseModel):
    """Schema for a multi-story duplicate cluster merged across separate batches."""

    candidateIndices: list[int] = Field(
        description="Strictly 2 or more candidateIndices (len >= 2) from candidate stories that cover the exact same underlying event."
    )
    pillar: Literal["critical_minerals", "gold", "industrial_minerals", "mining_broad"]
    headline: str
    summary: str
    whyItMatters: str
    impactLevel: Literal["High", "Medium", "Watch"]
    commodities: list[str]
    entities: list[str]


class MultiBatchConsolidationSchema(BaseModel):
    """
    Delta-only cross-batch consolidation schema.

    Why emit only `mergedGroups` instead of all stories: A 48-hour bootstrap scan
    can yield 100+ candidate stories across batches. Regenerating every singleton
    story would emit ~14k JSON tokens and risk read timeouts; emitting ONLY multi-story
    duplicate merges (`len(candidateIndices) >= 2`) plus the unified `executiveSummary`
    cuts output tokens ~15x so consolidation finishes in a few seconds.
    """

    mergedGroups: list[ConsolidatedStorySchema] = Field(
        description="ONLY multi-story duplicate clusters (each with 2+ candidateIndices) covering the same event. Omit unique singleton stories (use [] if none overlap)."
    )
    executiveSummary: ExecutiveSummarySchema = Field(
        description="Unified executive briefing grounded strictly across ALL candidate stories in this scan."
    )


# ============================================================================
# Helper Functions
# ============================================================================


def buildEmptyResult() -> dict[str, Any]:
    """
    Construct the canonical fast-path payload when zero unseen articles exist.

    Why separate this helper: Both the empty-input fast-path and edge cases where
    all inputs lack usable content share this exact contract structure.
    """
    return {
        "stories": [],
        "executiveSummary": {
            "leadTakeaway": "No new mining articles were published since the previous scan.",
            "critical_minerals": NO_DEVELOPMENTS_TEXT,
            "gold": NO_DEVELOPMENTS_TEXT,
            "industrial_minerals": NO_DEVELOPMENTS_TEXT,
            "mining_broad": NO_DEVELOPMENTS_TEXT,
        },
        "irrelevantUrls": [],
        "duplicateOfRecentUrls": [],
    }


def emitProgress(
    progressCallback: Callable[..., None] | None,
    message: str,
) -> None:
    """
    Safely invoke an optional caller progress callback without risking scan failure.

    Why inspect arity: Callers in CLI vs web-thread contexts sometimes supply a
    1-argument callback `fn(detail)` or a 2-argument callback `fn(stage, detail)`.
    Handling both gracefully decouples the summariser from caller callback wiring.
    """
    if progressCallback is None:
        return
    try:
        sig = inspect.signature(progressCallback)
        requiredPositional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            and p.default is inspect.Parameter.empty
        ]
        if len(requiredPositional) >= 2:
            progressCallback("summarising", message)
        else:
            progressCallback(message)
    except TypeError:
        try:
            progressCallback("summarising", message)
        except Exception:
            pass
    except Exception as exc:
        logger.debug("Progress callback raised non-fatal error: %s", exc)


def cleanTextSnippet(rawText: str | None, maxChars: int = MAX_ARTICLE_CHARS) -> str:
    """
    Normalise whitespace and trim article body text cleanly at a word boundary.

    Why collapse whitespace first: Extracted HTML/RSS bodies often contain runs
    of newlines and tabs that waste character budget without adding information.
    """
    if not rawText:
        return ""
    collapsed = re.sub(r"\s+", " ", str(rawText)).strip()
    if len(collapsed) <= maxChars:
        return collapsed
    clipped = collapsed[:maxChars]
    lastSpace = clipped.rfind(" ")
    if lastSpace > int(maxChars * 0.8):
        clipped = clipped[:lastSpace]
    return f"{clipped}..."


def parseTimestampForSort(publishedAt: str | None) -> float:
    """
    Convert an ISO-8601 or RFC-2822 timestamp string into a UTC POSIX float for sorting.

    Why parse instead of sorting raw strings: While `fetcher.py` normalises dates
    to ISO-8601 UTC, defensive parsing guarantees accurate chronological ordering
    even when unit tests or heterogeneous callers pass RFC-2822 or offset strings.
    """
    if not publishedAt:
        return 0.0
    text = publishedAt.strip()
    try:
        isoCandidate = text.replace("Z", "+00:00") if text.endswith("Z") else text
        dt = datetime.fromisoformat(isoCandidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass

    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def deduplicatePreservingOrder(values: list[str]) -> list[str]:
    """Return non-empty strings with duplicates removed in first-seen order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for val in values:
        cleaned = (val or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def normaliseCommodities(tags: list[str] | None, fallbackPillar: str) -> list[str]:
    """
    Standardise commodity/topic tags to crisp Title Case while preserving acronyms.

    Why preserve uppercase tokens: Mining tags include acronyms like `M&A`, `HPAL`,
    `LNG`, `REE`, and `WA` that naive `.title()` would mangle into `M&a` or `Hpal`.
    """
    acronyms = {"M&A", "HPAL", "REE", "ESG", "WA", "US", "UK", "EU", "ASX", "TSX", "LME", "PGM", "DFE"}
    cleanedTags: list[str] = []
    for rawTag in (tags or []):
        stripped = re.sub(r"\s+", " ", str(rawTag)).strip()
        if not stripped:
            continue
        words = []
        for word in stripped.split(" "):
            upperWord = word.upper()
            if upperWord in acronyms:
                words.append(upperWord)
            elif len(word) > 1 and word.isupper():
                words.append(word.capitalize())
            else:
                words.append(word[0].upper() + word[1:] if word else "")
        formatted = " ".join(words)
        if formatted and formatted not in cleanedTags:
            cleanedTags.append(formatted)
        if len(cleanedTags) >= 4:
            break

    if not cleanedTags:
        pillarDefaults = {
            "critical_minerals": ["Critical Minerals"],
            "gold": ["Gold"],
            "industrial_minerals": ["Industrial Minerals"],
            "mining_broad": ["Mining"],
        }
        return pillarDefaults.get(fallbackPillar, ["Mining"])
    return cleanedTags


INDUSTRIAL_MINERAL_TAGS: frozenset[str] = frozenset(
    {
        "copper",
        "lead",
        "tin",
        "nickel",
        "copper cathode",
        "copper concentrate",
        "nickel sulphate",
        "battery nickel",
        "class 1 nickel",
        "refined tin",
        "refined lead",
    }
)

INDUSTRIAL_HEADLINE_PATTERN = re.compile(
    r"\b(copper|nickel|hpal|tin\b|cassiterite|lead[-\s]zinc|lead[-\s]silver|lead mine|lead smelter|lead concentrate|refined lead)",
    re.IGNORECASE,
)


def normaliseStoryPillar(
    rawPillar: str,
    commodities: list[str] | None,
    headline: str = "",
    summary: str = "",
) -> str:
    """
    Deterministically enforce Industrial Minerals routing for Copper, Lead, Tin, and Nickel.

    Why post-validate LLM pillar assignments:
    - Because government critical-mineral lists often include copper, nickel, and tin,
      LLMs occasionally classify those stories under `critical_minerals` out of prior habit.
    - Checking normalized commodity tags and headline mineral terms guarantees that
      Copper, Lead, Tin, and Nickel stories consistently land in `industrial_minerals`
      (while preserving pure Gold stories that merely carry minor by-product credits).
    """
    pillar = (rawPillar or "mining_broad").strip().lower()
    if pillar == "nickel":
        return "industrial_minerals"
    if pillar not in VALID_PILLARS:
        pillar = "mining_broad"

    tagLowers = [str(t).strip().lower() for t in (commodities or []) if str(t).strip()]
    hasIndustrialTag = any(
        t in INDUSTRIAL_MINERAL_TAGS
        or any(
            metal in re.split(r"[\s/\-]+", t)
            for metal in ("copper", "lead", "tin", "nickel")
        )
        for t in tagLowers
    )
    headlineHasIndustrial = bool(INDUSTRIAL_HEADLINE_PATTERN.search(headline or ""))
    headlineHasGold = bool(re.search(r"\b(gold|bullion)\b", headline or "", re.IGNORECASE))

    # Preserve pure gold stories where Gold is the lead tag and headline subject without an industrial metal in the headline.
    if (
        pillar == "gold"
        and tagLowers
        and tagLowers[0] == "gold"
        and headlineHasGold
        and not headlineHasIndustrial
    ):
        return "gold"

    if hasIndustrialTag or headlineHasIndustrial:
        return "industrial_minerals"

    if re.search(
        r"\b(copper\s+(?:mine|project|output|production|smelter|deposit|cathode|concentrate|price|prices|deficit|surplus)|"
        r"nickel\s+(?:mine|project|output|production|smelter|hpal|sulphate|laterite|sulphide|price|prices)|"
        r"tin\s+(?:mine|project|output|production|smelter|concentrate|price|prices)|"
        r"lead[-\s]zinc|lead\s+(?:mine|smelter|concentrate|production))\b",
        summary or "",
        re.IGNORECASE,
    ) and not headlineHasGold:
        return "industrial_minerals"

    return pillar


def normaliseEntities(entities: list[str] | None) -> list[str]:
    """Clean and cap extracted company, project, and agency names at 5 items."""
    cleaned: list[str] = []
    for rawEntity in (entities or []):
        name = re.sub(r"\s+", " ", str(rawEntity)).strip()
        if name and name not in cleaned:
            cleaned.append(name)
        if len(cleaned) >= 5:
            break
    return cleaned


def formatRecentStoriesContext(recentStories: list[dict] | None) -> str:
    """
    Serialise the past 7 days of already-published stories into a compact reference block.

    Why include brief summaries alongside headlines: Two articles days apart can
    use completely different headlines for the same M&A deal or DFS release; a
    compact summary excerpt lets Gemini spot true repeats accurately.
    """
    if not recentStories:
        return "None (no prior stories recorded in the past 7 days)."

    lines: list[str] = []
    for idx, story in enumerate(recentStories[:80], start=1):
        pillar = story.get("pillar", "mining_broad")
        headline = cleanTextSnippet(story.get("headline", ""), 160)
        summary = cleanTextSnippet(story.get("summary", ""), 260)
        publishedAt = story.get("publishedAt", "")
        lines.append(f"[R{idx}] ({pillar} | {publishedAt}) {headline} — {summary}")
    return "\n".join(lines)


def buildBatchPrompt(
    indexedBatch: list[tuple[int, dict[str, Any]]],
    recentStoriesContext: str,
) -> str:
    """
    Build the structured analyst prompt for a batch of up to 20 candidate articles.

    Why pass explicit JSON records per article: Structured JSON input eliminates
    delimiter ambiguity when article titles or bodies contain markdown symbols.
    """
    articlePayloads: list[dict[str, Any]] = []
    for globalIdx, article in indexedBatch:
        bodySource = article.get("fullText") or article.get("rssText") or ""
        articlePayloads.append(
            {
                "articleIndex": globalIdx,
                "sourceName": article.get("sourceName", "Unknown Source"),
                "publishedAt": article.get("publishedAt", ""),
                "title": cleanTextSnippet(article.get("title", ""), 240),
                "categories": [str(c) for c in (article.get("categories") or [])[:8]],
                "content": cleanTextSnippet(bodySource, MAX_ARTICLE_CHARS),
            }
        )

    validIndices = [idx for idx, _ in indexedBatch]
    return (
        "Analyse the following batch of unseen candidate RSS/news articles.\n"
        f"Valid articleIndex values in this batch: {validIndices}\n\n"
        "=== RECENTLY REPORTED STORIES (PAST 7 DAYS — SUPPRESS REPEATS WITH NO NEW DEVELOPMENT) ===\n"
        f"{recentStoriesContext}\n\n"
        "=== NEW CANDIDATE ARTICLES TO FILTER, DEDUPLICATE, CLASSIFY & SUMMARISE ===\n"
        f"{json.dumps(articlePayloads, ensure_ascii=False, indent=2)}\n\n"
        "CRITICAL REMINDERS:\n"
        "- Exclude pure tech/AI chips/semiconductors (e.g. Nvidia, GPUs, software), biotech, crypto, and conference promos into `irrelevantIndices`.\n"
        "- NEVER bundle separate companies, separate mines/projects, or multiple commentary/market articles into thematic roundups! Default to 1 `articleIndex` per story; merge 2+ `articleIndices` ONLY when different outlets report on the EXACT SAME named company/project event.\n"
        "- Enforce strict Australian English (`mineralisation`, `organisation`, `prioritise`, `programme`, `sulphur`, `aluminium`, `centre`, `labour`) in BOTH `headline` and `summary`.\n"
        "- Ground `executiveSummary` strictly in the stories produced from this batch (stating 'No new developments in this window.' for any pillar with zero stories)."
    )


def buildConsolidationPrompt(candidateStories: list[dict[str, Any]]) -> str:
    """
    Build a compact delta-only prompt to merge cross-batch duplicates and write the briefing summary.

    Why trim per-candidate summaries to ~180 chars and request only `mergedGroups`:
    Keeping both input context and output JSON compact allows 120+ candidate stories
    from a 9-batch bootstrap scan to consolidate in ~4-6 seconds without hitting timeouts.
    """
    payload = []
    for candidateIdx, story in enumerate(candidateStories):
        sourceNames = [
            str(src.get("sourceName", ""))
            for src in story.get("_draftSources", [])[:3]
            if src.get("sourceName")
        ]
        payload.append(
            {
                "candidateIndex": candidateIdx,
                "pillar": story["pillar"],
                "impactLevel": story["impactLevel"],
                "headline": story["headline"],
                "summary": cleanTextSnippet(story["summary"], 180),
                "entities": story["entities"][:4],
                "sources": sourceNames,
            }
        )

    # Pre-group top candidate stories per pillar by materiality so Gemini's unified
    # executiveSummary synthesises every populated pillar (not solely mergedGroups).
    pillarHighlights: dict[str, list[str]] = {p: [] for p in VALID_PILLARS}
    rankedCandidates = sorted(
        candidateStories,
        key=lambda s: IMPACT_SORT_RANK.get(s.get("impactLevel", "Watch"), 2),
    )
    for story in rankedCandidates:
        p = story.get("pillar", "mining_broad")
        if p in pillarHighlights and len(pillarHighlights[p]) < 5:
            pillarHighlights[p].append(
                f"[{story['impactLevel']}] {story['headline']} — {cleanTextSnippet(story['summary'], 140)}"
            )

    highlightLines: list[str] = []
    for p in VALID_PILLARS:
        items = pillarHighlights[p]
        if items:
            highlightLines.append(f"{p} ({len( [s for s in candidateStories if s.get('pillar') == p] )} total stories):")
            for item in items:
                highlightLines.append(f"  - {item}")
        else:
            highlightLines.append(f"{p}: ZERO stories in this scan.")
    highlightsBlock = "\n".join(highlightLines)

    return (
        "The following candidate mining intelligence stories were generated across separate processing batches "
        "from the same scan window. Occasionally, two or more candidate stories from different batches cover "
        "the SAME underlying announcement, transaction, project milestone, or policy move.\n\n"
        "Tasks:\n"
        "1. Identify ONLY genuine cross-outlet duplicate clusters where 2 or more candidate stories (`len(candidateIndices) >= 2`) "
        "report on the EXACT SAME specific company announcement, M&A deal, mine/project milestone, or single government decision "
        "(e.g. two outlets covering Glencore's coal chief appointment or Northern Star's executive changes). "
        "STRICTLY FORBID thematic grouping: NEVER merge separate companies, separate projects, or separate countries!\n"
        "2. DO NOT include unique singleton stories in `mergedGroups`! Any candidateIndex omitted from "
        "`mergedGroups` is automatically preserved unchanged by the pipeline. If no cross-batch duplicates "
        "exist, return `\"mergedGroups\": []`.\n"
        "3. Never reuse the same candidateIndex in more than one mergedGroup.\n"
        "4. Maintain strict Australian English and house writing/QA discipline (`judgment`, `use` not `utilise`, active voice, "
        "~15-word average sentences, main point first, no vague verbs like 'impact'/'shape'/'reflect', single quotes, no Oxford comma) "
        "in headlines, `leadTakeaway`, summaries, and `executiveSummary`, plus strict pillar routing ('gold', 'industrial_minerals' for Copper/Lead/Tin/Nickel, 'critical_minerals', 'mining_broad').\n"
        "5. Write a unified `executiveSummary` (`leadTakeaway`, `critical_minerals`, `gold`, `industrial_minerals`, "
        "`mining_broad`) synthesising ALL stories across the entire scan (using the PILLAR HIGHLIGHTS below — "
        "NOT just `mergedGroups`! Lead with the key judgment first in `leadTakeaway`; every pillar with >=1 story MUST receive a substantive 1-2 sentence analytical "
        "summary passing the 4-part style QA check; use 'No new developments in this window.' ONLY when a pillar has ZERO stories).\n\n"
        "=== PILLAR HIGHLIGHTS ACROSS ENTIRE SCAN (FOR executiveSummary) ===\n"
        f"{highlightsBlock}\n\n"
        f"=== {len(candidateStories)} CANDIDATE STORIES ACROSS BATCHES (FOR CROSS-BATCH DEDUPLICATION) ===\n"
        f"{json.dumps(payload, ensure_ascii=False)}"
    )


def sanitiseApiKey(rawKey: str | None) -> str:
    """
    Strip whitespace, UTF-8 byte-order marks (`\\ufeff`), zero-width characters,
    and stray wrapping quotes from an API key before HTTP header serialisation.

    Why explicit BOM stripping is necessary:
    - Python's `str.strip()` does NOT strip `U+FEFF` (`ZERO WIDTH NO-BREAK SPACE`),
      which Windows PowerShell pipelines prepend when piping secrets into `gh secret set`.
    - `httpx` strictly encodes `x-goog-api-key` as ASCII, raising `UnicodeEncodeError`
      if a leading BOM or invisible Unicode character survives.
    """
    if not rawKey:
        return ""
    cleaned = rawKey.strip().strip("\ufeff\u200b\u200c\u200d\"'").strip()
    return "".join(ch for ch in cleaned if 33 <= ord(ch) <= 126)


def createGeminiClient(apiKey: str) -> genai.Client:
    """
    Instantiate a Gemini client with bounded per-request timeout and single SDK attempt.

    Why instantiate per thread/call with `attempts=1`: `google-genai`'s internal
    retry wrapper otherwise sleeps up to ~60s on 503/504 responses before surfacing
    exceptions to our model-failover loop, and separate clients avoid sharing mutable
    connection state across `ThreadPoolExecutor` workers.
    """
    return genai.Client(
        api_key=sanitiseApiKey(apiKey),
        http_options=types.HttpOptions(
            timeout=35000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def callGeminiStructured(
    client: genai.Client,
    prompt: str,
    schemaClass: type[BaseModel],
    primaryModel: str = CONFIG_GEMINI_MODEL,
) -> BaseModel:
    """
    Execute a structured-JSON Gemini call with fast failover on 404/timeout and retry on transient errors.

    Why step past 404 and 504 immediately:
        - Retired model IDs (`404 NOT_FOUND`) will never succeed on retry, so they are
          recorded in `UNAVAILABLE_MODELS` immediately.
        - Endpoints stalling to a 35s read timeout (`504 DEADLINE_EXCEEDED` / `timed out`)
          indicate heavy backend queue congestion; failing over immediately to a responsive
          Flash-Lite model avoids compounding multi-minute stalls.
    """
    with MODEL_STATE_LOCK:
        preferredSnapshot = list(PREFERRED_WORKING_MODEL[:1])
        unavailableSnapshot = set(UNAVAILABLE_MODELS)

    candidateChain: list[str] = []
    orderedSeeds = (
        *preferredSnapshot,
        primaryModel or "gemini-2.5-flash",
        *FALLBACK_GEMINI_MODELS,
    )
    for candidate in orderedSeeds:
        if (
            candidate
            and candidate not in candidateChain
            and candidate not in unavailableSnapshot
        ):
            candidateChain.append(candidate)
    if not candidateChain:
        candidateChain = list(FALLBACK_GEMINI_MODELS)

    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=schemaClass,
        temperature=0.2,
    )

    lastException: Exception | None = None
    for modelName in candidateChain:
        maxAttempts = 2
        for attempt in range(1, maxAttempts + 1):
            try:
                response = client.models.generate_content(
                    model=modelName,
                    contents=prompt,
                    config=config,
                )
                parsedResult: BaseModel | None = None
                if getattr(response, "parsed", None) is not None and isinstance(
                    response.parsed, schemaClass
                ):
                    parsedResult = response.parsed
                else:
                    rawText = (response.text or "").strip()
                    if not rawText:
                        raise ValueError(f"Empty JSON response from model {modelName}")
                    parsedResult = schemaClass.model_validate_json(rawText)

                with MODEL_STATE_LOCK:
                    PREFERRED_WORKING_MODEL[:] = [modelName]
                return parsedResult
            except Exception as exc:
                lastException = exc
                errStr = str(exc)
                errLower = errStr.lower()
                isModelNotFound = "404" in errStr or "not_found" in errLower
                if isModelNotFound:
                    with MODEL_STATE_LOCK:
                        UNAVAILABLE_MODELS.add(modelName)
                        if PREFERRED_WORKING_MODEL[:1] == [modelName]:
                            PREFERRED_WORKING_MODEL.clear()
                    logger.info(
                        "Model %s unavailable (404 NOT_FOUND); stepping immediately to next Flash model.",
                        modelName,
                    )
                    break

                isTimeoutOrOverload = (
                    "504" in errStr
                    or "deadline_exceeded" in errLower
                    or "timed out" in errLower
                    or isinstance(exc, TimeoutError)
                )
                if isTimeoutOrOverload:
                    with MODEL_STATE_LOCK:
                        if PREFERRED_WORKING_MODEL[:1] == [modelName]:
                            PREFERRED_WORKING_MODEL.clear()
                    logger.warning(
                        "Model %s timed out (%s); failing over immediately to next Flash model.",
                        modelName,
                        exc,
                    )
                    break

                logger.warning(
                    "Gemini structured call failed on model=%s (attempt %d/%d): %s",
                    modelName,
                    attempt,
                    maxAttempts,
                    exc,
                )
                if attempt < maxAttempts:
                    time.sleep(1.5 * (2 ** (attempt - 1)))

    raise RuntimeError(
        f"All Gemini models failed structured summarisation; last error: {lastException}"
    ) from lastException


# Explicit verb stems where US `-ize`/`-izing`/`-ized`/`-ization` maps 1:1 to
# Australian `-ise`/`-ising`/`-ised`/`-isation` without touching words like `size` or `prize`.
AU_ISE_STEMS: tuple[str, ...] = (
    "mineralis", "demineralis", "organis", "reorganis", "prioritis", "optimis",
    "stabilis", "destabilis", "capitalis", "recapitalis", "commercialis",
    "modernis", "decarbonis", "nationalis", "renationalis", "privatis",
    "realis", "utilis", "authoris", "unauthoris", "recognis", "finalis",
    "mobilis", "demobilis", "monetis", "vitalis", "revitalis", "galvanis",
    "incentivis", "subsidis", "penalis", "scrutinis", "characteris",
    "categoris", "summaris", "standardis", "industrialis", "localis",
    "centralis", "decentralis", "energis", "materialis", "crystallis",
    "pelletis", "mechanis", "digitis", "digitalis", "neutralis", "jeopardis",
    "strategis", "specialis", "formalis", "legitimis", "maximis", "minimis",
    "customis", "harmonis", "synchronis", "polaris", "pressuris", "vaporis",
    "oxidis", "ionis", "magnetis", "graphitis", "urbanis", "globalis",
    "rationalis", "modernis",
)

AU_ISE_PATTERN = re.compile(
    r"\b("
    + "|".join(s[:-1] for s in AU_ISE_STEMS)
    + r")iz(e|es|ed|ing|ation|ations|er|ers)\b",
    re.IGNORECASE,
)

AU_IZATION_PATTERN = re.compile(
    r"\b([a-z]{4,})ization(s?)\b",
    re.IGNORECASE,
)

AU_EXACT_WORD_MAP: dict[str, str] = {
    "sulfur": "sulphur",
    "sulfuric": "sulphuric",
    "sulfide": "sulphide",
    "sulfides": "sulphides",
    "sulfate": "sulphate",
    "sulfates": "sulphates",
    "aluminum": "aluminium",
    "jewelry": "jewellery",
    "signaling": "signalling",
    "signaled": "signalled",
    "canceling": "cancelling",
    "canceled": "cancelled",
    "modeling": "modelling",
    "modeled": "modelled",
    "labeling": "labelling",
    "labeled": "labelled",
    "channeling": "channelling",
    "channeled": "channelled",
    "tunneling": "tunnelling",
    "tunneled": "tunnelled",
    "leveling": "levelling",
    "leveled": "levelled",
    "traveling": "travelling",
    "traveled": "travelled",
    "fueled": "fuelled",
    "fueling": "fuelling",
    "totaling": "totalling",
    "totaled": "totalled",
    "favor": "favour",
    "favors": "favours",
    "favored": "favoured",
    "favoring": "favouring",
    "favorable": "favourable",
    "unfavorable": "unfavourable",
    "labor": "labour",
    "labors": "labours",
    "neighbor": "neighbour",
    "neighbors": "neighbours",
    "neighboring": "neighbouring",
    "harbor": "harbour",
    "harbors": "harbours",
    "endeavor": "endeavour",
    "endeavors": "endeavours",
    "behavior": "behaviour",
    "behaviors": "behaviours",
    "color": "colour",
    "colors": "colours",
    "colored": "coloured",
    "honor": "honour",
    "honors": "honours",
    "honored": "honoured",
    "vigor": "vigour",
    "center": "centre",
    "centers": "centres",
    "centered": "centred",
    "epicenter": "epicentre",
    "meter": "metre",
    "meters": "metres",
    "kilometer": "kilometre",
    "kilometers": "kilometres",
}

AU_EXACT_WORD_PATTERN = re.compile(
    r"\b(" + "|".join(sorted(AU_EXACT_WORD_MAP.keys(), key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

AU_PROGRAMME_PATTERN = re.compile(
    r"\b(drilling|drill|exploration|pilot|buyback|repurchase|work|test|testing|"
    r"training|graduate|research|development|sampling|metallurgical|processing|"
    r"rehabilitation|monitoring|incentive|financing|funding)\s+(program)(s?)\b",
    re.IGNORECASE,
)

# Generic sector/geography/market words excluded when testing whether two articles
# share specific proper-noun / company / project / figure event identity.
GENERIC_MINING_STOPWORDS: frozenset[str] = frozenset(
    {
        "mining", "mine", "mines", "miner", "miners", "mineral", "minerals",
        "mineralisation", "mineralization", "mineralised", "mineralized",
        "critical", "gold", "silver", "nickel", "copper", "lithium", "cobalt",
        "rare", "earth", "earths", "iron", "coal", "uranium", "zinc", "lead",
        "aluminium", "aluminum", "bauxite", "potash", "antimony", "tungsten",
        "vanadium", "manganese", "graphite", "scandium", "platinum", "palladium",
        "metal", "metals", "bullion", "spodumene", "sulphide", "sulfide",
        "oxide", "concentrate", "battery", "energy", "power", "project",
        "projects", "deposit", "deposits", "resource", "resources", "reserve",
        "reserves", "company", "companies", "corp", "corporation", "limited",
        "group", "holdings", "ventures", "metals", "exploration", "drilling",
        "drill", "assay", "assays", "grade", "grades", "high", "shallow",
        "zone", "zones", "intercepts", "intersects", "production", "output",
        "processing", "plant", "mill", "smelter", "refinery", "supply",
        "demand", "chain", "chains", "market", "markets", "price", "prices",
        "stock", "stocks", "share", "shares", "equity", "equities", "investor",
        "investors", "analyst", "analysts", "report", "reports", "update",
        "news", "sector", "industry", "global", "world", "international",
        "australia", "australian", "western", "south", "north", "east", "west",
        "northern", "southern", "eastern", "canada", "canadian", "ontario",
        "quebec", "united", "states", "american", "america", "latin", "brazil",
        "chile", "peru", "argentina", "mexico", "africa", "african", "congo",
        "china", "chinese", "indonesia", "indonesian", "europe", "european",
        "million", "billion", "tonnes", "tonne", "ounces", "percent", "year",
        "years", "quarter", "quarterly", "annual", "first", "early", "major",
        "strong", "record", "fresh", "plans", "plan", "targets", "target",
        "expands", "expand", "expansion", "advances", "advance", "launches",
        "launch", "secures", "secure", "hits", "announces", "signs", "deal",
        "agreement", "amid", "after", "ahead", "over", "into", "from", "with",
        "that", "this", "their", "while", "under", "through", "following",
        "boost", "boosts", "lifts", "falls", "drops", "rises", "surges",
        "slips", "tumbles", "study", "permit", "permitting", "government",
    }
)

NON_MINING_TECH_NOISE_PATTERN = re.compile(
    r"\b(nvidia|geforce|cuda|ai chip|ai chips|chip sales|chip orders|gpu|gpus|"
    r"semiconductor fab|tsmc|openai|chatgpt|apple iphone|cybersecurity|saas|"
    r"biotech|oncology|clinical trial|fda approval|memecoin|altcoin|bitcoin etf)\b",
    re.IGNORECASE,
)

GENUINE_MINING_ANCHOR_PATTERN = re.compile(
    r"\b(mine|mining|miner|miners|mineralisation|mineralization|ore|deposit|"
    r"drilling|drillhole|assay|smelter|refinery|tailings|spodumene|bullion|"
    r"lithium|nickel|copper|cobalt|rare earth|uranium|iron ore|bauxite|potash|"
    r"antimony|tungsten|vanadium|graphite|mtpa|g/t)\b",
    re.IGNORECASE,
)


def applyMatchCasing(sourceWord: str, replacementLower: str) -> str:
    """Preserve ALL-CAPS, Title Case, or lowercase styling during spelling normalisation."""
    if sourceWord.isupper():
        return replacementLower.upper()
    if sourceWord[0].isupper():
        return replacementLower[0].upper() + replacementLower[1:]
    return replacementLower


def normaliseAustralianEnglish(text: str) -> str:
    """
    Convert North American `-ize`/`-ization` and spelling variants to Australian English.

    Why enforce deterministically in Python in addition to prompting: North American
    mining feeds (`MINING.com`, `Northern Miner`, `Kitco`, `Investing News`) embed US
    spellings like `mineralization`, `sulfur`, and `aluminum` directly in source titles
    that fast Flash-Lite models occasionally echo into headlines.
    """
    if not text:
        return ""

    def replaceIse(match: re.Match[str]) -> str:
        fullWord = match.group(0)
        stem = match.group(1)
        suffix = match.group(2)
        targetLower = f"{stem.lower()}is{suffix.lower()}"
        return applyMatchCasing(fullWord, targetLower)

    converted = AU_ISE_PATTERN.sub(replaceIse, text)

    def replaceIzation(match: re.Match[str]) -> str:
        fullWord = match.group(0)
        prefix = match.group(1)
        plural = match.group(2)
        targetLower = f"{prefix.lower()}isation{plural.lower()}"
        return applyMatchCasing(fullWord, targetLower)

    converted = AU_IZATION_PATTERN.sub(replaceIzation, converted)

    def replaceExactWord(match: re.Match[str]) -> str:
        word = match.group(0)
        replacement = AU_EXACT_WORD_MAP[word.lower()]
        return applyMatchCasing(word, replacement)

    converted = AU_EXACT_WORD_PATTERN.sub(replaceExactWord, converted)

    def replaceProgramme(match: re.Match[str]) -> str:
        modifier = match.group(1)
        progWord = match.group(2)
        plural = match.group(3)
        targetProg = applyMatchCasing(progWord, f"programme{plural.lower()}")
        return f"{modifier} {targetProg}"

    converted = AU_PROGRAMME_PATTERN.sub(replaceProgramme, converted)
    converted = re.sub(r"\bmetric tons\b", "tonnes", converted, flags=re.IGNORECASE)
    converted = re.sub(r"\bmetric ton\b", "tonne", converted, flags=re.IGNORECASE)
    return converted


def isNonMiningNoiseStory(
    headline: str,
    summary: str,
    contributingArticles: list[dict[str, Any]],
) -> bool:
    """
    Catch non-mining tech/AI-chip/semiconductor/biotech/crypto leaks and conference promos.

    Why check both story text and underlying source text: If a general finance feed
    publishes an AI chip story (e.g. Nvidia GPU export freezes), it matches
    `NON_MINING_TECH_NOISE_PATTERN` while lacking genuine mineral extraction anchors.
    """
    storyBlob = f"{headline} {summary}"
    sourceTitles = " ".join(str(a.get("title") or "") for a in contributingArticles)
    combinedCheck = f"{storyBlob} {sourceTitles}"

    if NON_MINING_TECH_NOISE_PATTERN.search(combinedCheck):
        if not GENUINE_MINING_ANCHOR_PATTERN.search(combinedCheck):
            return True

    # Filter pure conference/summit/webinar promotional recaps lacking hard news.
    if re.search(
        r"\b(winning strategies at|register now for|upcoming webinar|podcast episode)\b",
        combinedCheck,
        re.IGNORECASE,
    ) and not re.search(r"\b(\$\d|\d+\s*mt|\d+\s*g/t|acqui|feasibility)\b", combinedCheck, re.IGNORECASE):
        return True

    return False


def extractSpecificEventTokens(title: str, leadText: str = "") -> tuple[set[str], set[str]]:
    """
    Extract distinctive entity, project, ticker, and figure tokens (excluding generic mining words).

    Returns `(titleSpecificTokens, combinedSpecificTokens)` so callers can require
    stronger title-level entity agreement before allowing two articles to merge.
    """
    def tokenise(raw: str) -> set[str]:
        lowered = normaliseAustralianEnglish(raw).lower()
        words = {
            tok
            for tok in re.findall(r"[a-z]{3,}|[0-9]+(?:\.[0-9]+)?", lowered)
            if tok not in GENERIC_MINING_STOPWORDS and len(tok) >= 3
        }
        return words

    titleTokens = tokenise(title)
    combinedTokens = titleTokens | tokenise(leadText[:320])
    return titleTokens, combinedTokens


def areArticlesSameSpecificEvent(
    idxA: int,
    idxB: int,
    articles: list[dict[str, Any]],
) -> bool:
    """
    Verify whether two input articles genuinely cover the SAME specific company/project event.

    Why enforce deterministically: Flash-Lite models occasionally bundle separate stories
    sharing a broad theme (e.g. 3 separate `MINING.com` critical-mineral articles or 10
    `Kitco News` gold commentary pieces) into one card. Requiring concrete proper-noun /
    project / figure overlap blocks thematic roundups while preserving true cross-outlet
    coverage (such as `MINING.com` + `Mining Weekly` both covering China Railway's $600M deal).
    """
    artA = articles[idxA]
    artB = articles[idxB]

    srcA = str(artA.get("sourceName") or "").strip().lower()
    srcB = str(artB.get("sourceName") or "").strip().lower()

    titleA = str(artA.get("title") or "")
    titleB = str(artB.get("title") or "")
    bodyA = str(artA.get("fullText") or artA.get("rssText") or "")
    bodyB = str(artB.get("fullText") or artB.get("rssText") or "")

    titleTokensA, allTokensA = extractSpecificEventTokens(titleA, bodyA)
    titleTokensB, allTokensB = extractSpecificEventTokens(titleB, bodyB)

    sharedTitleTokens = titleTokensA & titleTokensB
    sharedAllTokens = allTokensA & allTokensB

    # Two distinct URLs from the EXACT same publication in one scan are separate
    # articles unless they share >= 3 specific title tokens (e.g. a direct correction).
    if srcA and srcA == srcB:
        return len(sharedTitleTokens) >= 3

    # Across different outlets, require either >= 2 shared specific title tokens,
    # OR >= 1 distinctive proper-noun title token (>= 5 chars) backed by >= 3 shared
    # specific tokens across title + lead paragraph.
    if len(sharedTitleTokens) >= 2:
        return True
    longSharedTitle = {t for t in sharedTitleTokens if len(t) >= 5}
    if len(longSharedTitle) >= 1 and len(sharedAllTokens) >= 3:
        return True
    if len(sharedAllTokens) >= 5:
        return True
    return False


def partitionSameEventArticleIndices(
    indices: list[int],
    articles: list[dict[str, Any]],
) -> list[list[int]]:
    """
    Split an over-clustered `articleIndices` list into connected components of true same-event articles.
    """
    cleanIndices: list[int] = []
    for idx in indices:
        if isinstance(idx, int) and 0 <= idx < len(articles) and idx not in cleanIndices:
            cleanIndices.append(idx)

    if len(cleanIndices) <= 1:
        return [cleanIndices] if cleanIndices else []

    visited: set[int] = set()
    components: list[list[int]] = []
    for startIdx in cleanIndices:
        if startIdx in visited:
            continue
        component = [startIdx]
        visited.add(startIdx)
        queue = [startIdx]
        while queue:
            curr = queue.pop(0)
            for other in cleanIndices:
                if other not in visited and areArticlesSameSpecificEvent(curr, other, articles):
                    visited.add(other)
                    component.append(other)
                    queue.append(other)
        components.append(component)
    return components


def doCandidateDraftsShareSpecificEvent(
    draftA: dict[str, Any],
    draftB: dict[str, Any],
    articles: list[dict[str, Any]],
) -> bool:
    """
    Validate that two cross-batch candidate stories represent the exact same underlying event.
    """
    for idxA in draftA.get("_articleIndices", []):
        for idxB in draftB.get("_articleIndices", []):
            if areArticlesSameSpecificEvent(idxA, idxB, articles):
                return True

    entitiesA = {e.lower() for e in draftA.get("entities", []) if len(e) >= 3}
    entitiesB = {e.lower() for e in draftB.get("entities", []) if len(e) >= 3}
    titleTokensA, allTokensA = extractSpecificEventTokens(
        draftA.get("headline", ""), draftA.get("summary", "")
    )
    titleTokensB, allTokensB = extractSpecificEventTokens(
        draftB.get("headline", ""), draftB.get("summary", "")
    )
    if entitiesA & entitiesB and len(allTokensA & allTokensB) >= 3:
        return True
    if len(titleTokensA & titleTokensB) >= 3:
        return True
    return False


def mapIndicesToSources(
    articleIndices: list[int],
    articles: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], str, set[int]]:
    """
    Resolve global `articleIndices` into deduplicated source dicts and newest timestamp.

    Why deduplicate by both `canonicalUrl` AND `sourceName`:
        1. Syndicated category feeds can occasionally surface matching items.
        2. Story cards render clickable `sourceName` pills (`MINING.com ↗`); keeping
           the newest article per publication prevents redundant twin badges on one card.
    """
    seenCanonicalUrls: set[str] = set()
    rawSources: list[dict[str, str]] = []
    validUsedIndices: set[int] = set()

    for idx in articleIndices:
        if not isinstance(idx, int) or idx < 0 or idx >= len(articles):
            continue
        validUsedIndices.add(idx)
        article = articles[idx]
        url = str(article.get("url") or article.get("canonicalUrl") or "").strip()
        canonicalKey = str(article.get("canonicalUrl") or url).strip().lower()
        if not url or not canonicalKey:
            continue
        if canonicalKey in seenCanonicalUrls:
            continue
        seenCanonicalUrls.add(canonicalKey)
        rawSources.append(
            {
                "sourceName": str(article.get("sourceName") or "Mining Feed").strip(),
                "title": str(article.get("title") or "Untitled Article").strip(),
                "url": url,
                "publishedAt": str(article.get("publishedAt") or "").strip(),
            }
        )

    # Sort newest-first first, then deduplicate identical publication pill names so
    # each contributing publication appears once with its freshest link.
    rawSources.sort(key=lambda s: parseTimestampForSort(s.get("publishedAt")), reverse=True)
    seenSourceNames: set[str] = set()
    sources: list[dict[str, str]] = []
    for src in rawSources:
        sourceKey = src["sourceName"].lower()
        if sourceKey in seenSourceNames:
            continue
        seenSourceNames.add(sourceKey)
        sources.append(src)

    newestPublishedAt = sources[0]["publishedAt"] if sources else ""
    return sources, newestPublishedAt, validUsedIndices


def enforceGroundedExecutiveSummary(
    rawExec: dict[str, str] | None,
    stories: list[dict[str, Any]],
) -> dict[str, str]:
    """
    Guarantee all 5 executive summary keys exist and match actual pillar story counts.

    Why post-validate pillar grounding: If zero stories landed in e.g. `nickel`
    after validation, forcing `"No new developments in this window."` prevents
    any visual contradiction between a `0 stories` tab badge and the sector card.
    """
    if not stories:
        return {
            "leadTakeaway": "No material new mining developments were identified in the latest feed items.",
            "critical_minerals": NO_DEVELOPMENTS_TEXT,
            "gold": NO_DEVELOPMENTS_TEXT,
            "industrial_minerals": NO_DEVELOPMENTS_TEXT,
            "mining_broad": NO_DEVELOPMENTS_TEXT,
        }

    storiesByPillar: dict[str, list[dict[str, Any]]] = {p: [] for p in VALID_PILLARS}
    for story in stories:
        pillar = story.get("pillar", "mining_broad")
        if pillar in storiesByPillar:
            storiesByPillar[pillar].append(story)

    execData = rawExec or {}
    leadTakeaway = normaliseAustralianEnglish(
        cleanTextSnippet(execData.get("leadTakeaway", ""), 420)
    )
    if not leadTakeaway:
        topStory = stories[0]
        leadTakeaway = normaliseAustralianEnglish(
            f"{topStory['headline']}. {topStory['whyItMatters']}"
        )

    result: dict[str, str] = {"leadTakeaway": leadTakeaway}
    for pillar in VALID_PILLARS:
        pillarStories = storiesByPillar[pillar]
        if not pillarStories:
            result[pillar] = NO_DEVELOPMENTS_TEXT
        else:
            candidateText = normaliseAustralianEnglish(
                cleanTextSnippet(execData.get(pillar, ""), 420)
            )
            if not candidateText or "no new development" in candidateText.lower():
                topPillarStory = pillarStories[0]
                candidateText = normaliseAustralianEnglish(
                    f"{topPillarStory['headline']}. {topPillarStory['whyItMatters']}"
                )
            result[pillar] = candidateText

    return result


def sortConsolidatedStories(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Order stories by materiality (`High` -> `Medium` -> `Watch`) and `publishedAt` descending.

    Why sort deterministically in Python: Even when prompted, LLMs occasionally emit
    chronological rather than materiality order; deterministic sorting guarantees
    High-impact items always lead the briefing.
    """
    return sorted(
        stories,
        key=lambda story: (
            IMPACT_SORT_RANK.get(story.get("impactLevel", "Watch"), 2),
            -parseTimestampForSort(story.get("publishedAt", "")),
        ),
    )


# ============================================================================
# Offline Heuristic Fallback (used ONLY when GEMINI_API_KEY is absent)
# ============================================================================


def summariseOfflineHeuristic(
    articles: list[dict[str, Any]],
    recentStories: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Rule-based Australian-English summariser used strictly when no Gemini API key is set.

    Why provide an offline fallback: Unit and CI test environments frequently run
    without external API credentials; a deterministic keyword/clustering fallback
    preserves the exact return contract without altering live Gemini behaviour.
    """
    noisePattern = re.compile(
        r"\b(podcast|webinar|sponsored|advertorial|biotech|oncology|crypto|bitcoin casino)\b",
        re.IGNORECASE,
    )
    recentTokensList: list[set[str]] = []
    for recent in (recentStories or []):
        tokens = set(re.findall(r"[a-z0-9]{4,}", (recent.get("headline") or "").lower()))
        if len(tokens) >= 3:
            recentTokensList.append(tokens)

    irrelevantUrls: list[str] = []
    duplicateOfRecentUrls: list[str] = []
    clusters: list[dict[str, Any]] = []

    for idx, article in enumerate(articles):
        title = str(article.get("title") or "").strip()
        body = str(article.get("fullText") or article.get("rssText") or "").strip()
        url = str(article.get("url") or article.get("canonicalUrl") or "").strip()
        combinedLower = f"{title} {body[:600]}".lower()

        if noisePattern.search(title):
            if url:
                irrelevantUrls.append(url)
            continue

        titleTokens = set(re.findall(r"[a-z0-9]{4,}", title.lower()))
        isRecentDup = False
        if len(titleTokens) >= 3:
            for rTokens in recentTokensList:
                overlap = len(titleTokens & rTokens) / max(
                    min(len(titleTokens), len(rTokens)), 1
                )
                if overlap >= 0.7:
                    isRecentDup = True
                    break
        if isRecentDup:
            if url:
                duplicateOfRecentUrls.append(url)
            continue

        # Cluster cross-site articles sharing >= 55% of title tokens OR >= 45%
        # of combined title+lead-body tokens (catching reworded headlines for the
        # same ticker/project in offline unit tests).
        stopwords = {
            "this", "that", "with", "from", "into", "over", "after", "amid",
            "more", "than", "will", "have", "been", "million", "billion", "mining",
            "mine", "mines", "company", "group", "resources", "australian",
        }
        bodyTokens = {
            tok
            for tok in re.findall(r"[a-z0-9]{4,}", combinedLower[:400])
            if tok not in stopwords
        }
        matchedCluster = None
        if len(titleTokens) >= 3:
            for cluster in clusters:
                cTitleTokens = cluster["tokens"]
                titleOverlap = len(titleTokens & cTitleTokens) / max(
                    min(len(titleTokens), len(cTitleTokens)), 1
                )
                cBodyTokens = cluster["bodyTokens"]
                bodyOverlap = (
                    len(bodyTokens & cBodyTokens)
                    / max(min(len(bodyTokens), len(cBodyTokens)), 1)
                    if bodyTokens and cBodyTokens
                    else 0.0
                )
                if titleOverlap >= 0.55 or bodyOverlap >= 0.45:
                    matchedCluster = cluster
                    break

        if matchedCluster is not None:
            matchedCluster["indices"].append(idx)
            matchedCluster["tokens"] |= titleTokens
            matchedCluster["bodyTokens"] |= bodyTokens
        else:
            clusters.append(
                {
                    "indices": [idx],
                    "tokens": set(titleTokens),
                    "bodyTokens": set(bodyTokens),
                    "leadTitle": title,
                    "leadBody": body,
                    "combinedLower": combinedLower,
                }
            )

    stories: list[dict[str, Any]] = []
    for cluster in clusters:
        sources, newestPublishedAt, _ = mapIndicesToSources(cluster["indices"], articles)
        if not sources:
            continue

        textLower = cluster["combinedLower"]
        # Classify into the four pillars with explicit priority for Industrial Minerals (Cu/Pb/Sn/Ni) & Gold.
        if re.search(
            r"\bnickel\b|\bhpal\b|\bcopper\b|\btin\b|\blead[-\s]zinc\b|\blead mine\b|\blead smelter\b",
            textLower,
        ):
            pillar = "industrial_minerals"
            commodities = []
            for label, pat in [
                ("Copper", r"\bcopper\b"),
                ("Nickel", r"\bnickel\b|\bhpal\b"),
                ("Tin", r"\btin\b"),
                ("Lead", r"\blead[-\s]zinc\b|\blead mine\b|\blead smelter\b"),
            ]:
                if re.search(pat, textLower) and len(commodities) < 3:
                    commodities.append(label)
            if not commodities:
                commodities = ["Industrial Minerals"]
        elif re.search(r"\bgold\b|\bbullion\b|\bg/t au\b", textLower):
            pillar = "gold"
            commodities = ["Gold"]
        elif re.search(
            r"\blithium\b|\brare earth|\bcobalt\b|\bgraphite\b|\bantimony\b|\buranium\b|\btungsten\b|\bvanadium\b|\bcritical mineral",
            textLower,
        ):
            pillar = "critical_minerals"
            commodities = []
            for label, pat in [
                ("Lithium", r"\blithium\b"),
                ("Rare Earths", r"\brare earth"),
                ("Cobalt", r"\bcobalt\b"),
                ("Graphite", r"\bgraphite\b"),
                ("Uranium", r"\buranium\b"),
                ("Critical Minerals", r"\bcritical mineral"),
            ]:
                if re.search(pat, textLower) and len(commodities) < 3:
                    commodities.append(label)
            if not commodities:
                commodities = ["Critical Minerals"]
        else:
            pillar = "mining_broad"
            commodities = ["Iron Ore"] if "iron ore" in textLower else ["Mining"]

        if re.search(r"\bacqui|\bmerger\b|\btakeover\b|\bbillion\b|\bclosure\b|\bsuspend", textLower):
            impactLevel = "High"
        elif re.search(r"\bfeasibility\b|\bproduction\b|\bresource\b|\bofftake\b|\bfunding\b", textLower):
            impactLevel = "Medium"
        else:
            impactLevel = "Watch"

        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", cleanTextSnippet(cluster["leadBody"], 900))
            if len(s.strip()) > 25
        ]
        summary = " ".join(sentences[:2]) if sentences else cluster["leadTitle"]
        if not summary.endswith((".", "!", "?")):
            summary = f"{summary}."

        headlineWords = cluster["leadTitle"].split()
        headline = (
            " ".join(headlineWords[:14])
            if headlineWords
            else "Mining Sector Operational Update"
        )

        stories.append(
            {
                "pillar": pillar,
                "headline": headline,
                "summary": summary,
                "whyItMatters": f"Provides an operational or market signal within the {pillar.replace('_', ' ')} segment.",
                "impactLevel": impactLevel,
                "commodities": normaliseCommodities(commodities, pillar),
                "entities": [],
                "sources": sources,
                "publishedAt": newestPublishedAt,
            }
        )

    sortedStories = sortConsolidatedStories(stories)
    execSummary = enforceGroundedExecutiveSummary(None, sortedStories)
    return {
        "stories": sortedStories,
        "executiveSummary": execSummary,
        "irrelevantUrls": deduplicatePreservingOrder(irrelevantUrls),
        "duplicateOfRecentUrls": deduplicatePreservingOrder(duplicateOfRecentUrls),
    }


# ============================================================================
# Primary Public Entrypoint
# ============================================================================


def synthesiseFallbackBatchSummaries(
    batchExecSummaries: list[dict[str, str]],
) -> dict[str, str] | None:
    """
    Combine per-batch executive summaries if the cross-batch consolidation call fails.

    Why pick the first substantive entry per pillar across all batches: Relying on
    `batchExecSummaries[0]` alone would falsely report "No new developments" for any
    pillar whose stories happened to land in Batches 2..N.
    """
    if not batchExecSummaries:
        return None
    merged: dict[str, str] = {"leadTakeaway": ""}
    for summary in batchExecSummaries:
        candidateLead = (summary.get("leadTakeaway") or "").strip()
        if candidateLead and "no new" not in candidateLead.lower():
            merged["leadTakeaway"] = candidateLead
            break

    for pillar in VALID_PILLARS:
        merged[pillar] = ""
        for summary in batchExecSummaries:
            candidatePillar = (summary.get(pillar) or "").strip()
            if candidatePillar and "no new development" not in candidatePillar.lower():
                merged[pillar] = candidatePillar
                break
    return merged


def runSingleBatchJob(
    apiKey: str,
    batchNumber: int,
    totalBatches: int,
    indexedBatch: list[tuple[int, dict[str, Any]]],
    recentStoriesContext: str,
    progressCallback: Callable[[str], None] | None,
) -> BatchAnalysisSchema:
    """Execute one 20-article Gemini analysis batch with an isolated HTTP client."""
    emitProgress(
        progressCallback,
        f"Analysing mining intelligence batch {batchNumber} of {totalBatches} "
        f"({len(indexedBatch)} articles) with Gemini...",
    )
    batchClient = createGeminiClient(apiKey)
    batchPrompt = buildBatchPrompt(indexedBatch, recentStoriesContext)
    parsedBatch = callGeminiStructured(
        client=batchClient,
        prompt=batchPrompt,
        schemaClass=BatchAnalysisSchema,
        primaryModel=CONFIG_GEMINI_MODEL,
    )
    assert isinstance(parsedBatch, BatchAnalysisSchema)
    return parsedBatch


def summariseUnseenArticles(
    articles: list[dict[str, Any]],
    recentStories: list[dict[str, Any]] | None = None,
    progressCallback: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    Filter, deduplicate across outlets, classify, and summarise unseen mining articles.

    Args:
        articles: List of unseen article dicts produced by `fetcher.py` / `storage.py`.
        recentStories: Optional list of story headline/summary dicts from the past
            7 days so follow-up reposts with no new news substance are suppressed.
        progressCallback: Optional status callback invoked as batches are analysed.

    Returns:
        Dictionary containing:
            - `stories`: Sorted list of consolidated story dicts ready for `ScannerStorage`.
            - `executiveSummary`: Dict with `leadTakeaway`, `critical_minerals`,
              `gold`, `nickel`, and `mining_broad`.
            - `irrelevantUrls`: List of excluded noise article URLs (`wasRelevant=False`).
            - `duplicateOfRecentUrls`: List of suppressed repeat article URLs.
    """
    # Fast-path: never invoke Gemini when zero unseen articles were discovered.
    if not articles:
        emitProgress(progressCallback, "No unseen articles to summarise.")
        return buildEmptyResult()

    apiKey = sanitiseApiKey(
        os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    )
    if not apiKey:
        logger.warning(
            "GEMINI_API_KEY not found in environment; using offline heuristic summariser."
        )
        emitProgress(
            progressCallback,
            f"Summarising {len(articles)} articles via offline heuristic fallback...",
        )
        return summariseOfflineHeuristic(articles, recentStories)

    recentStoriesContext = formatRecentStoriesContext(recentStories)

    # Pair each article with its stable global index (0 .. N-1) before chunking
    # into batches of up to MAX_BATCH_SIZE (20) items.
    indexedArticles: list[tuple[int, dict[str, Any]]] = list(enumerate(articles))
    batches: list[list[tuple[int, dict[str, Any]]]] = [
        indexedArticles[i : i + MAX_BATCH_SIZE]
        for i in range(0, len(indexedArticles), MAX_BATCH_SIZE)
    ]

    totalBatches = len(batches)
    parsedBatchesByIdx: dict[int, BatchAnalysisSchema] = {}

    # Run Batch 1 first to lock in `PREFERRED_WORKING_MODEL` (and skip any retired 404
    # model IDs once), then fan out Batches 2..N across a bounded ThreadPoolExecutor
    # so large 48-hour bootstrap scans complete ~3x faster.
    parsedBatchesByIdx[0] = runSingleBatchJob(
        apiKey=apiKey,
        batchNumber=1,
        totalBatches=totalBatches,
        indexedBatch=batches[0],
        recentStoriesContext=recentStoriesContext,
        progressCallback=progressCallback,
    )

    if totalBatches > 1:
        workerCount = min(MAX_CONCURRENT_BATCHES, totalBatches - 1)
        with ThreadPoolExecutor(max_workers=workerCount) as executor:
            futureToBatchIdx = {
                executor.submit(
                    runSingleBatchJob,
                    apiKey,
                    batchIdx + 1,
                    totalBatches,
                    batches[batchIdx],
                    recentStoriesContext,
                    progressCallback,
                ): batchIdx
                for batchIdx in range(1, totalBatches)
            }
            for future in as_completed(futureToBatchIdx):
                bIdx = futureToBatchIdx[future]
                parsedBatchesByIdx[bIdx] = future.result()

    allStoryDrafts: list[dict[str, Any]] = []
    batchExecSummaries: list[dict[str, str]] = []
    batchesWithStories = 0

    rawIrrelevantIndices: set[int] = set()
    rawDuplicateRecentIndices: set[int] = set()
    usedStoryArticleIndices: set[int] = set()
    unbundledRecoveryGroups: list[list[int]] = []

    def appendValidatedStoryDraft(
        draftObj: StoryDraftSchema,
        allowedIndices: list[int],
    ) -> bool:
        """Validate relevance, Australian English spelling, and source mapping before recording."""
        sources, newestPublishedAt, resolvedIndices = mapIndicesToSources(
            allowedIndices, articles
        )
        if not sources:
            return False

        contributingArticles = [articles[i] for i in sorted(resolvedIndices)]
        headlineAu = normaliseAustralianEnglish(cleanTextSnippet(draftObj.headline, 180))
        summaryAu = normaliseAustralianEnglish(cleanTextSnippet(draftObj.summary, 900))
        whyAu = normaliseAustralianEnglish(cleanTextSnippet(draftObj.whyItMatters, 360))

        if isNonMiningNoiseStory(headlineAu, summaryAu, contributingArticles):
            rawIrrelevantIndices.update(resolvedIndices)
            return False

        usedStoryArticleIndices.update(resolvedIndices)
        rawPillar = (
            draftObj.pillar if draftObj.pillar in VALID_PILLARS else "mining_broad"
        )
        cleanedCommodities = normaliseCommodities(draftObj.commodities, rawPillar)
        pillar = normaliseStoryPillar(
            rawPillar,
            cleanedCommodities,
            headline=headlineAu,
            summary=summaryAu,
        )
        impact = (
            draftObj.impactLevel
            if draftObj.impactLevel in VALID_IMPACT_LEVELS
            else "Medium"
        )

        # Ensure any watched company/project mentioned anywhere in the underlying
        # source articles is explicitly preserved in `entities` for News Alerts.
        rawSourceTextParts = [headlineAu, summaryAu, whyAu]
        for srcArt in contributingArticles:
            rawSourceTextParts.extend(
                [
                    str(srcArt.get("title") or ""),
                    str(srcArt.get("rssText") or ""),
                    str(srcArt.get("fullText") or ""),
                ]
            )
        watchlistHits = matchWatchlistAlerts(rawSourceTextParts)
        mergedEntities = normaliseEntities(list(draftObj.entities or []) + watchlistHits)
        for hit in watchlistHits:
            if hit.lower() not in {e.lower() for e in mergedEntities}:
                mergedEntities.append(hit)

        allStoryDrafts.append(
            {
                "_articleIndices": sorted(resolvedIndices),
                "_draftSources": sources,
                "pillar": pillar,
                "headline": headlineAu,
                "summary": summaryAu,
                "whyItMatters": whyAu,
                "impactLevel": impact,
                "commodities": normaliseCommodities(cleanedCommodities, pillar),
                "entities": mergedEntities,
                "sources": sources,
                "publishedAt": newestPublishedAt,
            }
        )
        return True

    for batchIdx in range(totalBatches):
        indexedBatch = batches[batchIdx]
        parsedBatch = parsedBatchesByIdx[batchIdx]
        validBatchIndices = {idx for idx, _ in indexedBatch}

        for idx in parsedBatch.irrelevantIndices:
            if idx in validBatchIndices:
                rawIrrelevantIndices.add(idx)

        for idx in parsedBatch.duplicateOfRecentIndices:
            if idx in validBatchIndices:
                rawDuplicateRecentIndices.add(idx)

        batchProducedAny = False
        for draft in parsedBatch.stories:
            scopedIndices = [
                idx for idx in draft.articleIndices if idx in validBatchIndices
            ]
            if not scopedIndices:
                continue

            # Verify multi-article clusters actually cover the SAME specific event;
            # if Gemini grouped unrelated stories into a roundup, split them into
            # true same-event sub-groups for clean individual summarisation below.
            eventComponents = partitionSameEventArticleIndices(scopedIndices, articles)
            if len(eventComponents) > 1:
                unbundledRecoveryGroups.extend(eventComponents)
                continue

            if appendValidatedStoryDraft(draft, eventComponents[0]):
                batchProducedAny = True

        if batchProducedAny:
            batchesWithStories += 1
            batchExecSummaries.append(parsedBatch.executiveSummary.model_dump())

    # If any batch improperly bundled distinct stories into a thematic roundup,
    # recover each unbundled sub-group cleanly as its own distinct story in chunks.
    if unbundledRecoveryGroups:
        emitProgress(
            progressCallback,
            f"Unbundling {len(unbundledRecoveryGroups)} distinct developments for crisp single-event cards...",
        )
        flatRecoveryIndexed: list[tuple[int, dict[str, Any]]] = []
        allowedComponentByLeadIdx: dict[int, list[int]] = {}
        for comp in unbundledRecoveryGroups:
            leadIdx = comp[0]
            if leadIdx not in allowedComponentByLeadIdx:
                allowedComponentByLeadIdx[leadIdx] = comp
                flatRecoveryIndexed.append((leadIdx, articles[leadIdx]))

        for start in range(0, len(flatRecoveryIndexed), MAX_BATCH_SIZE):
            chunk = flatRecoveryIndexed[start : start + MAX_BATCH_SIZE]
            chunkValid = {idx for idx, _ in chunk}
            recoveryPrompt = (
                buildBatchPrompt(chunk, recentStoriesContext)
                + "\n\nSTRICT RECOVERY OVERRIDE: Every single article in this batch represents a "
                "SEPARATE, UNRELATED event. You MUST NOT merge any two articleIndices together — "
                "each output story MUST have `articleIndices` of length 1 (`[articleIndex]`)."
            )
            try:
                recoveryClient = createGeminiClient(apiKey)
                parsedRecovery = callGeminiStructured(
                    client=recoveryClient,
                    prompt=recoveryPrompt,
                    schemaClass=BatchAnalysisSchema,
                    primaryModel=CONFIG_GEMINI_MODEL,
                )
                assert isinstance(parsedRecovery, BatchAnalysisSchema)
                for idx in parsedRecovery.irrelevantIndices:
                    if idx in chunkValid:
                        rawIrrelevantIndices.add(idx)
                for idx in parsedRecovery.duplicateOfRecentIndices:
                    if idx in chunkValid:
                        rawDuplicateRecentIndices.add(idx)
                for rDraft in parsedRecovery.stories:
                    rScoped = [i for i in rDraft.articleIndices if i in chunkValid]
                    if not rScoped:
                        continue
                    # Enforce strictly 1 event component per recovered story.
                    leadRecovered = rScoped[0]
                    compIndices = allowedComponentByLeadIdx.get(
                        leadRecovered, [leadRecovered]
                    )
                    if appendValidatedStoryDraft(rDraft, compIndices):
                        batchesWithStories = max(batchesWithStories, 1)
            except Exception as exc:
                logger.warning("Unbundled story recovery chunk failed: %s", exc)

    # If multiple batches each produced stories, run the delta-only consolidation pass
    # (`mergedGroups` + unified `executiveSummary`) so cross-batch duplicate events are
    # merged in ~5s without regenerating unchanged singleton stories.
    finalStories: list[dict[str, Any]] = []
    chosenExecSummary: dict[str, str] | None = synthesiseFallbackBatchSummaries(
        batchExecSummaries
    )

    if (batchesWithStories > 1 or unbundledRecoveryGroups) and len(allStoryDrafts) > 1:
        emitProgress(
            progressCallback,
            f"Consolidating {len(allStoryDrafts)} candidate developments across {totalBatches} batches...",
        )
        try:
            consolidationClient = createGeminiClient(apiKey)
            consolidationPrompt = buildConsolidationPrompt(allStoryDrafts)
            parsedConsolidation = callGeminiStructured(
                client=consolidationClient,
                prompt=consolidationPrompt,
                schemaClass=MultiBatchConsolidationSchema,
                primaryModel=CONFIG_GEMINI_MODEL,
            )
            assert isinstance(parsedConsolidation, MultiBatchConsolidationSchema)

            consumedCandidates: set[int] = set()
            for merged in parsedConsolidation.mergedGroups:
                validCandIndices: list[int] = []
                for cIdx in merged.candidateIndices:
                    if (
                        isinstance(cIdx, int)
                        and 0 <= cIdx < len(allStoryDrafts)
                        and cIdx not in consumedCandidates
                        and cIdx not in validCandIndices
                    ):
                        validCandIndices.append(cIdx)

                # Strictly apply genuine multi-story same-event merges (2..4 items);
                # reject thematic roundups where candidate stories lack shared specific
                # entity/project tokens so separate developments stay distinct.
                if len(validCandIndices) < 2 or len(validCandIndices) > 4:
                    continue
                anchorDraft = allStoryDrafts[validCandIndices[0]]
                verifiedSameEventGroup = [validCandIndices[0]]
                for otherCandIdx in validCandIndices[1:]:
                    if doCandidateDraftsShareSpecificEvent(
                        anchorDraft, allStoryDrafts[otherCandIdx], articles
                    ):
                        verifiedSameEventGroup.append(otherCandIdx)
                if len(verifiedSameEventGroup) < 2:
                    continue

                consumedCandidates.update(verifiedSameEventGroup)

                combinedArticleIndices: list[int] = []
                for cIdx in verifiedSameEventGroup:
                    combinedArticleIndices.extend(
                        allStoryDrafts[cIdx]["_articleIndices"]
                    )

                sources, newestPublishedAt, _ = mapIndicesToSources(
                    combinedArticleIndices, articles
                )
                if not sources:
                    continue

                rawMergedPillar = (
                    merged.pillar
                    if merged.pillar in VALID_PILLARS
                    else anchorDraft["pillar"]
                )
                mergedHeadlineAu = normaliseAustralianEnglish(
                    cleanTextSnippet(merged.headline, 180)
                )
                mergedSummaryAu = normaliseAustralianEnglish(
                    cleanTextSnippet(merged.summary, 900)
                )
                mergedCommodities = normaliseCommodities(
                    merged.commodities, rawMergedPillar
                )
                pillar = normaliseStoryPillar(
                    rawMergedPillar,
                    mergedCommodities,
                    headline=mergedHeadlineAu,
                    summary=mergedSummaryAu,
                )
                impact = (
                    merged.impactLevel
                    if merged.impactLevel in VALID_IMPACT_LEVELS
                    else anchorDraft["impactLevel"]
                )

                finalStories.append(
                    {
                        "pillar": pillar,
                        "headline": mergedHeadlineAu,
                        "summary": mergedSummaryAu,
                        "whyItMatters": normaliseAustralianEnglish(
                            cleanTextSnippet(merged.whyItMatters, 360)
                        ),
                        "impactLevel": impact,
                        "commodities": normaliseCommodities(
                            mergedCommodities, pillar
                        ),
                        "entities": normaliseEntities(merged.entities),
                        "sources": sources,
                        "publishedAt": newestPublishedAt,
                    }
                )

            # Retain every unmerged candidate story directly from its batch draft.
            for cIdx, originalDraft in enumerate(allStoryDrafts):
                if cIdx not in consumedCandidates:
                    finalStories.append(
                        {
                            k: v
                            for k, v in originalDraft.items()
                            if not k.startswith("_")
                        }
                    )

            chosenExecSummary = parsedConsolidation.executiveSummary.model_dump()
        except Exception as exc:
            logger.warning(
                "Cross-batch consolidation pass failed (%s); preserving batch stories directly.",
                exc,
            )
            finalStories = [
                {k: v for k, v in draft.items() if not k.startswith("_")}
                for draft in allStoryDrafts
            ]
    else:
        finalStories = [
            {k: v for k, v in draft.items() if not k.startswith("_")}
            for draft in allStoryDrafts
        ]

    sortedStories = sortConsolidatedStories(finalStories)
    groundedExecutiveSummary = enforceGroundedExecutiveSummary(
        chosenExecSummary, sortedStories
    )

    # Guarantee mutual exclusivity: any article cited in a published story is never
    # simultaneously flagged as irrelevant or as a suppressed duplicate.
    cleanDuplicateIndices = sorted(rawDuplicateRecentIndices - usedStoryArticleIndices)
    cleanIrrelevantIndices = sorted(
        rawIrrelevantIndices - usedStoryArticleIndices - rawDuplicateRecentIndices
    )

    irrelevantUrls = deduplicatePreservingOrder(
        [
            str(articles[idx].get("url") or articles[idx].get("canonicalUrl") or "")
            for idx in cleanIrrelevantIndices
        ]
    )
    duplicateOfRecentUrls = deduplicatePreservingOrder(
        [
            str(articles[idx].get("url") or articles[idx].get("canonicalUrl") or "")
            for idx in cleanDuplicateIndices
        ]
    )

    emitProgress(
        progressCallback,
        f"Summarisation complete: {len(sortedStories)} distinct developments identified.",
    )

    return {
        "stories": sortedStories,
        "executiveSummary": groundedExecutiveSummary,
        "irrelevantUrls": irrelevantUrls,
        "duplicateOfRecentUrls": duplicateOfRecentUrls,
    }
