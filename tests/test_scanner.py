"""
Comprehensive unit and integration test suite for the Mining News Intelligence Scanner.

Covers URL canonicalisation, title fingerprinting, multi-timezone date parsing,
SQLite deduplication and persistence in a temporary database, empty-batch
summariser fast-path behaviour, standalone HTML report generation, and Flask
dashboard endpoints.
"""

from datetime import datetime, timedelta, timezone
import html
from pathlib import Path
import sys
import tempfile
import unittest

# Ensure repository root is importable when running `python -m unittest discover -s tests -v`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def buildMockFeedItem(
    title: str = "BHP expands Olympic Dam copper mineralisation programme",
    url: str = "https://www.mining.com/bhp-olympic-dam-copper/?utm_source=rss",
    guid: str = "guid-bhp-1",
    hoursAgo: float = 4.0,
    sourceId: str = "mining-com-main",
    sourceName: str = "MINING.com",
) -> dict:
    """
    Build a synthetic RSS feed item matching the `fetcher.py` item contract.
    Using relative timestamps keeps lookback-window tests deterministic regardless
    of when the test suite is executed.
    """
    from storage import canonicaliseUrl

    publishedDt = datetime.now(timezone.utc) - timedelta(hours=hoursAgo)
    return {
        "sourceId": sourceId,
        "sourceName": sourceName,
        "title": title,
        "url": url,
        "canonicalUrl": canonicaliseUrl(url),
        "guid": guid,
        "publishedAt": publishedDt.isoformat(),
        "rssText": "Detailed operational update on copper and gold production.",
        "fullText": "Detailed operational update on copper and gold production.",
        "categories": ["Copper", "Australia"],
    }


def buildSampleScanRun(runId: int = 1) -> dict:
    """
    Construct a realistic populated scanRun payload spanning all four commodity
    pillars so standalone HTML rendering and dashboard views can be verified
    without making live network or LLM calls.
    """
    nowIso = datetime.now(timezone.utc).isoformat()
    return {
        "id": runId,
        "startedAt": nowIso,
        "completedAt": nowIso,
        "status": "completed",
        "feedsChecked": 13,
        "rawItemsFound": 120,
        "newItemsProcessed": 18,
        "storiesPublished": 4,
        "reportPath": None,
        "executiveSummary": {
            "leadTakeaway": "Australian critical minerals and gold M&A dominated the 48-hour window.",
            "critical_minerals": "Lithium and rare earths processing capacity expanded in Western Australia.",
            "gold": "Bullion producers reported stronger all-in sustaining margins across Kalgoorlie.",
            "industrial_minerals": "Indonesian laterite supply discipline and copper expansions shaped industrial metals.",
            "mining_broad": "Major diversified miners maintained capital discipline across iron ore operations.",
        },
        "stories": [
            {
                "id": 101,
                "pillar": "critical_minerals",
                "headline": "Lynas Commissions Expanded Kalgoorlie Rare Earths Cracking Facility",
                "summary": "Lynas Rare Earths (ASX: LYC) completed ramp-up testing at its Kalgoorlie facility, lifting mixed rare earth carbonate throughput by 18%.",
                "whyItMatters": "Strengthens non-Chinese light and heavy rare earth separation supply chains.",
                "impactLevel": "High",
                "commodities": ["Rare Earths", "Critical Minerals"],
                "entities": ["Lynas Rare Earths"],
                "sources": [
                    {
                        "sourceName": "Australian Mining",
                        "title": "Lynas expands Kalgoorlie facility",
                        "url": "https://www.australianmining.com.au/lynas-kalgoorlie",
                        "publishedAt": nowIso,
                    }
                ],
                "publishedAt": nowIso,
            },
            {
                "id": 102,
                "pillar": "gold",
                "headline": "Northern Star Lifts KCGM Mill Expansion Guidance After High-Grade Intercepts",
                "summary": "Northern Star Resources (ASX: NST) reported 42m at 6.4 g/t Au at East Wall, supporting its A$1.5 billion Fimiston mill expansion.",
                "whyItMatters": "Confirms long-life underground ore feed for one of Australia's flagship gold camps.",
                "impactLevel": "High",
                "commodities": ["Gold"],
                "entities": ["Northern Star Resources"],
                "sources": [
                    {
                        "sourceName": "MINING.com (Gold)",
                        "title": "Northern Star KCGM update",
                        "url": "https://www.mining.com/northern-star-kcgm",
                        "publishedAt": nowIso,
                    }
                ],
                "publishedAt": nowIso,
            },
            {
                "id": 103,
                "pillar": "industrial_minerals",
                "headline": "Indonesian RKAB Quota Tightening Trims Class-1 Nickel Surplus Forecast",
                "summary": "Delayed mining work-plan approvals in Sulawesi curtailed high-grade saprolite ore availability to domestic HPAL plants.",
                "whyItMatters": "Narrows the projected global nickel surplus that pressured Western Australian sulphide operations.",
                "impactLevel": "Medium",
                "commodities": ["Nickel", "Indonesia"],
                "entities": ["Ministry of Energy and Mineral Resources"],
                "sources": [
                    {
                        "sourceName": "MINING.com (Nickel)",
                        "title": "Indonesian nickel quota tightening",
                        "url": "https://www.mining.com/indonesia-nickel-quota",
                        "publishedAt": nowIso,
                    }
                ],
                "publishedAt": nowIso,
            },
            {
                "id": 104,
                "pillar": "mining_broad",
                "headline": "Rio Tinto Advances Autonomous Haulage Fleet Rollout Across Pilbara Hubs",
                "summary": "Rio Tinto (ASX: RIO) commissioned 24 additional autonomous haul trucks across Gudai-Darri, trimming unit haulage costs.",
                "whyItMatters": "Demonstrates ongoing productivity gains offsetting Western Australian labour inflation.",
                "impactLevel": "Watch",
                "commodities": ["Iron Ore", "Automation"],
                "entities": ["Rio Tinto"],
                "sources": [
                    {
                        "sourceName": "International Mining",
                        "title": "Rio Tinto Pilbara autonomous fleet",
                        "url": "https://im-mining.com/rio-tinto-pilbara",
                        "publishedAt": nowIso,
                    }
                ],
                "publishedAt": nowIso,
            },
        ],
    }


class TestUrlAndFingerprintNormalisation(unittest.TestCase):
    """
    Verify URL canonicalisation and title fingerprinting strip marketing noise so
    syndicated or re-shared links are never sent to Gemini twice.
    """

    def testCanonicaliseUrlStripsTrackingAndNormalisesHost(self) -> None:
        from storage import canonicaliseUrl

        dirtyUrl = (
            "HTTPS://WWW.Mining.com/commodity/gold/newmont-deal/"
            "?utm_source=newsletter&utm_medium=email&fbclid=IwAR123&gclid=abc&keep=1#section-2"
        )
        cleaned = canonicaliseUrl(dirtyUrl)

        # Scheme and host must be lowercased, trailing slash stripped, fragment dropped,
        # and tracking params removed while preserving legitimate query parameters.
        self.assertTrue(cleaned.startswith("https://www.mining.com/commodity/gold/newmont-deal"))
        self.assertNotIn("utm_source", cleaned)
        self.assertNotIn("utm_medium", cleaned)
        self.assertNotIn("fbclid", cleaned)
        self.assertNotIn("gclid", cleaned)
        self.assertNotIn("#section-2", cleaned)
        self.assertIn("keep=1", cleaned)

        # Root or path trailing slashes should normalise consistently.
        urlWithSlash = "https://stockhead.com.au/resources/pilbara-lithium-update/"
        urlWithoutSlash = "https://STOCKHEAD.com.au/resources/pilbara-lithium-update?utm_campaign=daily"
        self.assertEqual(canonicaliseUrl(urlWithSlash), canonicaliseUrl(urlWithoutSlash))

    def testBuildTitleFingerprintMatchesSyndicatedHeadlines(self) -> None:
        from storage import buildTitleFingerprint

        headlineA = "Gold hits US$2,900/oz — Australian miners rally!"
        headlineB = "  GOLD hits US$2,900/oz: Australian miners rally  "

        fpA = buildTitleFingerprint(headlineA)
        fpB = buildTitleFingerprint(headlineB)
        self.assertTrue(len(fpA) > 0)
        self.assertEqual(fpA, fpB)


class TestDateParsing(unittest.TestCase):
    """
    Verify `parsePubDate` converts RFC 2822 (including named timezone abbreviations
    used by North American and Australian mining feeds) and ISO-8601 dates to UTC.
    """

    def testParsePubDateRfc2822Timezones(self) -> None:
        from fetcher import parsePubDate

        # EST is UTC-5 -> 10:00 EST should become 15:00 UTC.
        dtEst = parsePubDate("Wed, 25 Nov 2026 10:00:00 EST")
        self.assertIsNotNone(dtEst.tzinfo)
        self.assertEqual(dtEst.utcoffset(), timedelta(0))
        self.assertEqual((dtEst.year, dtEst.month, dtEst.day, dtEst.hour), (2026, 11, 25, 15))

        # GMT is UTC+0 -> 08:30 GMT remains 08:30 UTC.
        dtGmt = parsePubDate("Wed, 25 Nov 2026 08:30:00 GMT")
        self.assertEqual(dtGmt.utcoffset(), timedelta(0))
        self.assertEqual((dtGmt.hour, dtGmt.minute), (8, 30))

        # +0200 (South African Mining Weekly feed) -> 14:15 +0200 becomes 12:15 UTC.
        dtSastOffset = parsePubDate("Wed, 25 Nov 2026 14:15:00 +0200")
        self.assertEqual(dtSastOffset.utcoffset(), timedelta(0))
        self.assertEqual((dtSastOffset.hour, dtSastOffset.minute), (12, 15))

        # AEDT is UTC+11 -> 16:00 AEDT becomes 05:00 UTC.
        dtAedt = parsePubDate("Wed, 25 Nov 2026 16:00:00 AEDT")
        self.assertEqual(dtAedt.utcoffset(), timedelta(0))
        self.assertEqual((dtAedt.hour, dtAedt.minute), (5, 0))

    def testParsePubDateIso8601Strings(self) -> None:
        from fetcher import parsePubDate

        dtZulu = parsePubDate("2026-11-25T21:45:00Z")
        self.assertEqual(dtZulu.utcoffset(), timedelta(0))
        self.assertEqual((dtZulu.year, dtZulu.month, dtZulu.day, dtZulu.hour, dtZulu.minute), (2026, 11, 25, 21, 45))

        dtOffset = parsePubDate("2026-11-26T08:00:00+08:00")
        self.assertEqual(dtOffset.utcoffset(), timedelta(0))
        self.assertEqual((dtOffset.day, dtOffset.hour), (26, 0))


class TestScannerStorageDeduplicationAndPersistence(unittest.TestCase):
    """
    Exercise `ScannerStorage` against an isolated `tempfile` SQLite database to
    confirm initial lookback seeding, strict multi-key deduplication, and scan/story
    persistence.
    """

    def setUp(self) -> None:
        from storage import ScannerStorage

        self.tempDir = tempfile.TemporaryDirectory()
        self.dbPath = Path(self.tempDir.name) / "test_scanner.db"
        self.storage = ScannerStorage(dbPath=self.dbPath)

    def tearDown(self) -> None:
        self.tempDir.cleanup()

    def testInitialLookbackSeedingAndSubsequentStrictDeduplication(self) -> None:
        self.assertFalse(self.storage.hasCompletedRuns())

        freshItem = buildMockFeedItem(
            title="Pilbara Minerals lifts spodumene concentrate recovery",
            url="https://www.australianmining.com.au/pilbara-spodumene/?utm_source=rss",
            guid="guid-fresh-1",
            hoursAgo=6.0,
        )
        # Intra-batch duplicate with tracking query difference should collapse immediately.
        intraBatchDup = buildMockFeedItem(
            title="Pilbara Minerals lifts spodumene concentrate recovery",
            url="https://www.australianmining.com.au/pilbara-spodumene/?fbclid=xyz987",
            guid="guid-fresh-1-dup",
            hoursAgo=5.5,
        )
        # Older than 48h initial lookback -> must be routed to `olderSeededItems`, not `unseenItems`.
        staleWindowItem = buildMockFeedItem(
            title="Last week gold exploration drilling results in WA",
            url="https://www.mining.com/older-gold-drilling/",
            guid="guid-stale-72h",
            hoursAgo=72.0,
        )

        unseenItems, olderSeededItems = self.storage.filterUnseenItems(
            [freshItem, intraBatchDup, staleWindowItem],
            lookbackHours=48,
        )

        self.assertEqual(len(unseenItems), 1)
        self.assertEqual(unseenItems[0]["guid"], "guid-fresh-1")
        self.assertEqual(len(olderSeededItems), 1)
        self.assertEqual(olderSeededItems[0]["guid"], "guid-stale-72h")

        # Seed the older archive item and mark the fresh item seen, just as `runScanPipeline` does.
        self.storage.markItemsSeen(olderSeededItems, wasRelevant=False)
        self.storage.markItemsSeen(unseenItems, wasRelevant=True)

        # Subsequent scan (`lookbackHours=None`) must block:
        # 1. Exact canonical URL match (even with new UTM params & different GUID/title)
        sameUrlVariant = buildMockFeedItem(
            title="Updated headline for Pilbara article",
            url="https://WWW.AustralianMining.com.au/pilbara-spodumene?gclid=newclick",
            guid="guid-brand-new-99",
            hoursAgo=1.0,
        )
        # 2. Same GUID match (even if publisher changed URL slug and headline)
        sameGuidVariant = buildMockFeedItem(
            title="Completely different title on same GUID",
            url="https://www.australianmining.com.au/different-url-slug/",
            guid="guid-fresh-1",
            hoursAgo=1.0,
        )
        # 3. Syndicated repost with identical title fingerprint on a different domain & GUID
        sameTitleFingerprint = buildMockFeedItem(
            title="Pilbara Minerals lifts spodumene concentrate recovery!",
            url="https://investingnews.com/repost-pilbara-spodumene/",
            guid="guid-syndicated-202",
            hoursAgo=0.5,
        )
        # 4. Previously seeded 72h archive item must also stay blocked when `lookbackHours=None`
        previouslySeeded = staleWindowItem
        # 5. Genuinely new item must pass through!
        genuinelyNewItem = buildMockFeedItem(
            title="BHP signs new copper concentrate offtake agreement in South Australia",
            url="https://www.mining.com/bhp-new-copper-offtake/",
            guid="guid-genuinely-new-303",
            hoursAgo=0.5,
        )

        nextUnseen, nextOlder = self.storage.filterUnseenItems(
            [sameUrlVariant, sameGuidVariant, sameTitleFingerprint, previouslySeeded, genuinelyNewItem],
            lookbackHours=None,
        )

        self.assertEqual(len(nextOlder), 0)
        self.assertEqual(len(nextUnseen), 1)
        self.assertEqual(nextUnseen[0]["guid"], "guid-genuinely-new-303")

    def testScanRunStoriesAndFeedHealthPersistence(self) -> None:
        sampleRun = buildSampleScanRun()
        runId = self.storage.createScanRun(sampleRun["startedAt"])
        self.assertIsInstance(runId, int)

        stats = {
            "feedsChecked": 13,
            "rawItemsFound": 120,
            "newItemsProcessed": 18,
            "storiesPublished": len(sampleRun["stories"]),
            "status": "completed",
        }
        self.storage.completeScanRun(
            runId=runId,
            stats=stats,
            executiveSummary=sampleRun["executiveSummary"],
            stories=sampleRun["stories"],
            reportPath="reports/briefing_test.html",
        )
        self.storage.updateScanReportPath(runId, "reports/latest_briefing.html")

        self.assertTrue(self.storage.hasCompletedRuns())

        loadedRun = self.storage.getLatestScanRun()
        self.assertIsNotNone(loadedRun)
        self.assertEqual(loadedRun["id"], runId)
        self.assertEqual(loadedRun["storiesPublished"], 4)
        self.assertEqual(loadedRun["reportPath"], "reports/latest_briefing.html")
        self.assertEqual(len(loadedRun["stories"]), 4)
        self.assertEqual(
            loadedRun["executiveSummary"]["leadTakeaway"],
            sampleRun["executiveSummary"]["leadTakeaway"],
        )

        byId = self.storage.getScanRun(runId)
        self.assertEqual(byId["id"], runId)
        self.assertEqual(len(self.storage.listScanRuns(limit=10)), 1)

        recentHeadlines = self.storage.getRecentStoryHeadlines(days=7, limit=20)
        self.assertEqual(len(recentHeadlines), 4)
        self.assertIn("headline", recentHeadlines[0])
        self.assertIn("pillar", recentHeadlines[0])

        # Verify feed health persistence round-trip.
        nowIso = datetime.now(timezone.utc).isoformat()
        self.storage.recordFeedHealth(
            [
                {
                    "sourceId": "mining-com-main",
                    "sourceName": "MINING.com",
                    "url": "https://www.mining.com/feed/",
                    "status": 200,
                    "itemsFetched": 12,
                    "latencyMs": 340,
                    "error": None,
                    "checkedAt": nowIso,
                }
            ]
        )
        healthList = self.storage.getFeedHealth()
        self.assertEqual(len(healthList), 1)
        self.assertEqual(healthList[0]["sourceId"], "mining-com-main")
        self.assertEqual(healthList[0]["status"], 200)
        self.assertEqual(healthList[0]["itemsFetched"], 12)


class TestSummariserFastPathAndRendererAndFlask(unittest.TestCase):
    """
    Verify empty-article summariser fast-path, standalone HTML report generation,
    and Flask web dashboard routes.
    """

    def testSummariserEmptyFastPathSkipsApiCall(self) -> None:
        from summariser import normaliseStoryPillar, summariseUnseenArticles

        result = summariseUnseenArticles([])
        self.assertEqual(result["stories"], [])
        self.assertIn("leadTakeaway", result["executiveSummary"])
        for pillarKey in ("critical_minerals", "gold", "industrial_minerals", "mining_broad"):
            self.assertIn(pillarKey, result["executiveSummary"])

        # Verify Copper, Lead, Tin, and Nickel stories deterministically route to industrial_minerals.
        self.assertEqual(
            normaliseStoryPillar("critical_minerals", ["Copper"], "BHP expands Copper SA"),
            "industrial_minerals",
        )
        self.assertEqual(
            normaliseStoryPillar("mining_broad", ["Lead", "Zinc"], "Broken Hill lead-zinc update"),
            "industrial_minerals",
        )
        self.assertEqual(
            normaliseStoryPillar("critical_minerals", ["Tin"], "Alphamin boosts Bisie tin output"),
            "industrial_minerals",
        )
        self.assertEqual(
            normaliseStoryPillar("nickel", ["Nickel"], "Indonesian HPAL capacity warning"),
            "industrial_minerals",
        )
        # Verify Lithium & Rare Earths stay in critical_minerals and pure Gold stays in gold.
        self.assertEqual(
            normaliseStoryPillar("critical_minerals", ["Lithium", "Rare Earths"], "Lynas Kalgoorlie update"),
            "critical_minerals",
        )
        self.assertEqual(
            normaliseStoryPillar("gold", ["Gold"], "Northern Star lifts KCGM gold guidance"),
            "gold",
        )

        # Verify Watchlist News Alert matching across all 8 priority companies and projects.
        from config import matchWatchlistAlerts

        self.assertEqual(
            matchWatchlistAlerts(["Lynas Rare Earths and Arafura advance Nolans Bore discussions"]),
            ["Lynas", "Arafura", "Nolans Bore"],
        )
        self.assertEqual(
            matchWatchlistAlerts(["Northern Minerals expands Browns Range dysprosium drilling"]),
            ["Northern Minerals", "Browns Range"],
        )
        self.assertEqual(
            matchWatchlistAlerts(["Iluka refinery update alongside Mountain Pass and Energy Minerals"]),
            ["Iluka Resources", "Energy Minerals", "Mountain Pass"],
        )
        self.assertEqual(
            matchWatchlistAlerts(["MP Materials and Energy Fuels sign domestic rare earth separation agreement"]),
            ["Energy Fuels", "MP Materials"],
        )
        self.assertEqual(
            matchWatchlistAlerts(["Carester advances Caremag rare earth recycling and separation plant in Lacq"]),
            ["Carester", "Caremag"],
        )

    def testRenderStandaloneReportGeneratesSelfContainedHtml(self) -> None:
        from renderer import renderStandaloneReport

        sampleRun = buildSampleScanRun()
        sampleHealth = [
            {
                "sourceId": "australian-mining",
                "sourceName": "Australian Mining",
                "url": "https://www.australianmining.com.au/feed/",
                "status": 200,
                "itemsFetched": 10,
                "latencyMs": 290,
                "error": None,
                "checkedAt": datetime.now(timezone.utc).isoformat(),
            }
        ]

        with tempfile.TemporaryDirectory() as tmpOut:
            outDir = Path(tmpOut)
            reportPath = renderStandaloneReport(sampleRun, feedHealth=sampleHealth, outputDir=outDir)
            self.assertTrue(reportPath.exists())
            latestCopy = outDir / "latest_briefing.html"
            self.assertTrue(latestCopy.exists())

            htmlText = latestCopy.read_text(encoding="utf-8")
            unescapedHtml = html.unescape(htmlText)
            # Must contain embedded CSS & JS so the file works completely offline.
            self.assertIn("<style", htmlText)
            self.assertIn("<script", htmlText)
            # Must contain executive summary and all four commodity pillars + stories.
            self.assertIn(sampleRun["executiveSummary"]["leadTakeaway"], unescapedHtml)
            self.assertIn("Critical Minerals", unescapedHtml)
            self.assertIn("Gold", unescapedHtml)
            self.assertIn("Industrial Minerals", unescapedHtml)
            self.assertIn("Broad Mining", unescapedHtml)
            self.assertIn("Priority Watchlist Mentions Detected", unescapedHtml)
            self.assertIn("NEWS ALERT", unescapedHtml)
            self.assertIn("Lynas Commissions Expanded Kalgoorlie", unescapedHtml)
            self.assertIn("Northern Star Lifts KCGM Mill Expansion", unescapedHtml)
            self.assertIn("Indonesian RKAB Quota Tightening", unescapedHtml)
            self.assertIn("Rio Tinto Advances Autonomous Haulage", unescapedHtml)

            # A subsequent 0-story delta scan should still write its own timestamped
            # audit HTML while preserving the populated `latest_briefing.html`.
            emptyDeltaRun = {
                "id": 2,
                "startedAt": "2026-11-27T06:00:00+00:00",
                "completedAt": "2026-11-27T06:00:05+00:00",
                "status": "completed",
                "feedsChecked": 13,
                "rawItemsFound": 120,
                "newItemsProcessed": 0,
                "storiesPublished": 0,
                "executiveSummary": {
                    "leadTakeaway": "No new mining articles were published since the previous scan.",
                    "critical_minerals": "No new developments in this window.",
                    "gold": "No new developments in this window.",
                    "industrial_minerals": "No new developments in this window.",
                    "mining_broad": "No new developments in this window.",
                },
                "stories": [],
            }
            deltaReportPath = renderStandaloneReport(emptyDeltaRun, feedHealth=sampleHealth, outputDir=outDir)
            self.assertTrue(deltaReportPath.exists())
            preservedLatestHtml = html.unescape(latestCopy.read_text(encoding="utf-8"))
            self.assertIn("Lynas Commissions Expanded Kalgoorlie", preservedLatestHtml)

    def testFlaskDashboardAndApiEndpoints(self) -> None:
        import app as scannerApp
        from config import loadSources, saveSources
        from renderer import renderStandaloneReport
        from storage import ScannerStorage

        # Point Flask `app.config` at an isolated temporary directory so `app.test_client()`
        # never touches or mutates workspace `data/scanner.db`, `reports/`, or `sources.json`.
        with tempfile.TemporaryDirectory() as tmpDir:
            tmpRoot = Path(tmpDir)
            tempDb = tmpRoot / "flask_test.db"
            tempReports = tmpRoot / "reports"
            tempSources = tmpRoot / "sources.json"

            saveSources(loadSources(), tempSources)

            tempStorage = ScannerStorage(dbPath=tempDb)
            sampleRun = buildSampleScanRun()
            runId = tempStorage.createScanRun(sampleRun["startedAt"])
            tempStorage.completeScanRun(
                runId=runId,
                stats={
                    "feedsChecked": 13,
                    "rawItemsFound": 120,
                    "newItemsProcessed": 18,
                    "storiesPublished": 4,
                    "status": "completed",
                },
                executiveSummary=sampleRun["executiveSummary"],
                stories=sampleRun["stories"],
            )
            sampleHealth = [
                {
                    "sourceId": "mining-com-main",
                    "sourceName": "MINING.com",
                    "url": "https://www.mining.com/feed/",
                    "status": 200,
                    "itemsFetched": 15,
                    "latencyMs": 210,
                    "error": None,
                    "checkedAt": sampleRun["completedAt"],
                }
            ]
            tempStorage.recordFeedHealth(sampleHealth)
            hydratedRun = tempStorage.getScanRun(runId)
            renderedPath = renderStandaloneReport(hydratedRun, feedHealth=sampleHealth, outputDir=tempReports)
            tempStorage.updateScanReportPath(runId, str(renderedPath))

            prevDb = scannerApp.app.config.get("DB_PATH")
            prevReports = scannerApp.app.config.get("REPORTS_DIR")
            prevSources = scannerApp.app.config.get("SOURCES_PATH")
            scannerApp.app.config["DB_PATH"] = tempDb
            scannerApp.app.config["REPORTS_DIR"] = tempReports
            scannerApp.app.config["SOURCES_PATH"] = tempSources

            try:
                client = scannerApp.app.test_client()

                # 1. Verify `GET /` renders populated briefing, all pillars, and feed health drawer.
                respIndex = client.get("/")
                self.assertEqual(respIndex.status_code, 200)
                indexHtml = html.unescape(respIndex.get_data(as_text=True))
                self.assertIn("Critical Minerals", indexHtml)
                self.assertIn("Lynas Commissions Expanded Kalgoorlie", indexHtml)
                self.assertIn("MINING.com", indexHtml)
                self.assertIn("210", indexHtml)  # Latency rendered in Feed Health drawer

                # 2. Verify `GET /api/scan/status` returns expected live telemetry schema.
                respStatus = client.get("/api/scan/status")
                self.assertEqual(respStatus.status_code, 200)
                statusJson = respStatus.get_json()
                self.assertIsInstance(statusJson, dict)
                for expectedKey in ("running", "stage", "detail", "lastRunId", "error"):
                    self.assertIn(expectedKey, statusJson)

                # 3. Verify `GET /reports/latest_briefing.html` serves standalone archive cleanly.
                respReport = client.get("/reports/latest_briefing.html")
                self.assertEqual(respReport.status_code, 200)
                self.assertIn("Lynas Commissions Expanded Kalgoorlie", respReport.get_data(as_text=True))

                # 4. Verify `POST /api/sources/toggle` flips enabled flag in isolated sources file.
                respToggle = client.post("/api/sources/toggle", json={"sourceId": "mining-com-main"})
                self.assertEqual(respToggle.status_code, 200)
                toggleJson = respToggle.get_json()
                self.assertFalse(toggleJson["enabled"])
            finally:
                scannerApp.app.config["DB_PATH"] = prevDb
                scannerApp.app.config["REPORTS_DIR"] = prevReports
                scannerApp.app.config["SOURCES_PATH"] = prevSources


if __name__ == "__main__":
    unittest.main()
