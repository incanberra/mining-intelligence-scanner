"""
Static Site Generator for Automated GitHub Pages Briefings.

Why `build_site.py` exists alongside `app.py` and `renderer.py`:
- GitHub Pages hosts static HTML files at zero cost while keeping `GEMINI_API_KEY`
  safely locked inside GitHub Actions Secrets so public visitors cannot trigger
  arbitrary LLM calls.
- Rather than exporting only a single snapshot, `build_site.py` compiles a full
  multi-edition static site (`dist/index.html` + `dist/editions/edition_<id>.html`)
  from `data/scanner.db` so visitors can browse historical editions, inspect
  live feed health, filter by Critical Minerals / Gold / Nickel / Broad Mining,
  and see up-to-date delta check banners even when the latest scheduled check
  found 0 new items.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import shutil
import sys
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app import runScanPipeline
from config import BASE_DIR, DB_PATH, PILLAR_META, loadSources
from renderer import buildBriefingViewModel, formatAustralianDateTime
from storage import ScannerStorage


def buildStaticSite(
    outputDir: Path,
    dbPath: Path = DB_PATH,
    workflowUrl: str | None = None,
    maxArchivedEditions: int = 20,
) -> Path:
    """
    Compile the SQLite briefing history into a self-contained static website.

    Layout produced inside `outputDir` (default `dist/`):
        - `index.html`: Always displays the most recent populated briefing edition
          (plus a delta-check banner when a newer scheduled scan checked all feeds
          and confirmed 0 new articles).
        - `editions/edition_<id>.html`: Pre-rendered static pages for recent
          populated editions so the masthead Edition selector works without Flask.
        - `.nojekyll`: Disables Jekyll processing on GitHub Pages.
    """
    targetDir = Path(outputDir)
    if targetDir.exists():
        shutil.rmtree(targetDir)
    editionsDir = targetDir / "editions"
    editionsDir.mkdir(parents=True, exist_ok=True)
    (targetDir / ".nojekyll").write_text("", encoding="utf-8")

    storage = ScannerStorage(dbPath=dbPath)
    configuredSources = loadSources()
    feedHealth = storage.getFeedHealth()

    rawRuns = storage.listScanRuns(limit=50)
    completedRuns = [r for r in rawRuns if r.get("status") == "completed"]
    latestCompletedMeta = completedRuns[0] if completedRuns else None

    # Keep only populated editions in the public Edition selector so readers
    # switch directly between substantive briefings rather than empty check ticks.
    populatedMetas = [
        r for r in completedRuns if int(r.get("storiesPublished") or 0) > 0
    ][:maxArchivedEditions]

    populatedRuns: list[dict[str, Any]] = []
    for meta in populatedMetas:
        fullRun = storage.getScanRun(int(meta["id"]))
        if fullRun and fullRun.get("stories"):
            populatedRuns.append(fullRun)

    # Fallback when the database has only an empty run or has never run yet.
    primaryRun: dict[str, Any] | None = (
        populatedRuns[0]
        if populatedRuns
        else (
            storage.getScanRun(int(latestCompletedMeta["id"]))
            if latestCompletedMeta
            else None
        )
    )

    # Surface the up-to-date delta banner on `index.html` whenever a scheduled
    # scan ran more recently than the latest populated edition and found 0 new items.
    rootDeltaBanner: dict[str, Any] | None = None
    if (
        latestCompletedMeta is not None
        and primaryRun is not None
        and int(latestCompletedMeta.get("storiesPublished") or 0) == 0
        and latestCompletedMeta.get("id") != primaryRun.get("id")
    ):
        rootDeltaBanner = {
            "checkedTime": formatAustralianDateTime(
                str(
                    latestCompletedMeta.get("completedAt")
                    or latestCompletedMeta.get("startedAt")
                    or ""
                ),
                timeOnly=True,
            ),
            "latestRunId": latestCompletedMeta.get("id"),
            "feedsChecked": int(latestCompletedMeta.get("feedsChecked") or 0),
            "populatedRunId": primaryRun.get("id"),
            "populatedStoryCount": int(
                primaryRun.get("storiesPublished")
                or len(primaryRun.get("stories") or [])
            ),
            "populatedUrl": "index.html",
            "hideEmptyCheckLink": True,
        }

    templatesDir = BASE_DIR / "templates"
    staticDir = BASE_DIR / "static"
    inlineCss = (staticDir / "styles.css").read_text(encoding="utf-8")
    inlineJs = (staticDir / "app.js").read_text(encoding="utf-8")

    jinjaEnv = Environment(
        loader=FileSystemLoader(str(templatesDir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = jinjaEnv.get_template("report_standalone.html")

    def buildArchiveMenu(fromSubdir: bool) -> list[dict[str, Any]]:
        """Build relative `staticUrl` links for the Edition selector dropdown."""
        menu: list[dict[str, Any]] = []
        for idx, run in enumerate(populatedRuns):
            runId = int(run["id"])
            if idx == 0:
                href = "../index.html" if fromSubdir else "index.html"
            else:
                href = (
                    f"edition_{runId}.html"
                    if fromSubdir
                    else f"editions/edition_{runId}.html"
                )
            menu.append(
                {
                    "id": runId,
                    "storiesPublished": int(
                        run.get("storiesPublished") or len(run.get("stories") or [])
                    ),
                    "formattedTime": formatAustralianDateTime(
                        str(run.get("completedAt") or run.get("startedAt") or "")
                    ),
                    "staticUrl": href,
                }
            )
        return menu

    def renderEditionHtml(
        runData: dict[str, Any] | None,
        telemetryRun: dict[str, Any] | None,
        archiveMenu: list[dict[str, Any]],
        deltaBanner: dict[str, Any] | None,
    ) -> str:
        """Render a single static page with embedded styles, scripts, and navigation."""
        viewModel = buildBriefingViewModel(
            scanRun=runData,
            feedHealth=feedHealth,
            configuredSources=configuredSources,
            pillarMeta=PILLAR_META,
        )
        editionSuffix = (
            f" — Edition #{runData.get('id')}"
            if isinstance(runData, dict) and runData.get("id") is not None
            else ""
        )
        return template.render(
            pageTitle=f"Mining & Critical Minerals Intelligence Pulse{editionSuffix}",
            isStandalone=True,
            scanRun=runData,
            telemetryRun=telemetryRun or (runData or {}),
            viewModel=viewModel,
            inlineCss=inlineCss,
            inlineJs=inlineJs,
            deltaBanner=deltaBanner,
            scanRuns=archiveMenu,
            scanStatus=None,
            standaloneReportUrl=None,
            workflowUrl=workflowUrl,
        )

    # 1. Render root `dist/index.html`
    rootTelemetry = (
        latestCompletedMeta
        if (rootDeltaBanner and latestCompletedMeta is not None)
        else (primaryRun or {})
    )
    indexHtml = renderEditionHtml(
        runData=primaryRun,
        telemetryRun=rootTelemetry,
        archiveMenu=buildArchiveMenu(fromSubdir=False),
        deltaBanner=rootDeltaBanner,
    )
    indexPath = targetDir / "index.html"
    indexPath.write_text(indexHtml, encoding="utf-8")

    # 2. Render `dist/editions/edition_<id>.html` for each populated edition
    subdirMenu = buildArchiveMenu(fromSubdir=True)
    for run in populatedRuns:
        runId = int(run["id"])
        editionHtml = renderEditionHtml(
            runData=run,
            telemetryRun=run,
            archiveMenu=subdirMenu,
            deltaBanner=None,
        )
        (editionsDir / f"edition_{runId}.html").write_text(
            editionHtml, encoding="utf-8"
        )

    return indexPath


def buildCliParser() -> argparse.ArgumentParser:
    """Parse CLI arguments for CI/CD scheduled builds and local static exports."""
    parser = argparse.ArgumentParser(
        description="Run an optional delta scan and compile the static GitHub Pages briefing site."
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="Skip live RSS/Gemini scanning and render static HTML from existing data/scanner.db.",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help="Optional lookback override in hours when running a scan.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=BASE_DIR / "dist",
        help="Target directory for the compiled static site (default: dist/).",
    )
    parser.add_argument(
        "--workflow-url",
        type=str,
        default=None,
        help="Optional GitHub Actions workflow URL for the masthead status badge.",
    )
    parser.add_argument(
        "--graceful-ci",
        action="store_true",
        help=(
            "If an upstream feed/LLM outage occurs during a scheduled CI run, "
            "preserve unseen items for the next run and still compile the static site "
            "from the last healthy edition instead of failing the workflow."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Execute scan (unless `--render-only`) and compile static site into `dist/`."""
    args = buildCliParser().parse_args(argv)

    def logProgress(stage: str, detail: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] [{stage}] {detail}", flush=True)

    if not args.render_only:
        backupDbPath: Path | None = None
        if args.graceful_ci and DB_PATH.exists():
            backupDbPath = DB_PATH.with_suffix(".db.ci_bak")
            shutil.copyfile(DB_PATH, backupDbPath)
        try:
            runScanPipeline(
                lookbackHours=args.hours,
                progressCallback=logProgress,
            )
        except Exception as exc:
            if not args.graceful_ci:
                raise
            print(
                f"[WARNING] Transient scan error encountered ({exc}); "
                "restoring pre-run seen-items ledger so unseen items retry on the next run "
                "and compiling site from latest healthy edition.",
                flush=True,
            )
            if backupDbPath and backupDbPath.exists():
                shutil.copyfile(backupDbPath, DB_PATH)
        finally:
            if backupDbPath and backupDbPath.exists():
                backupDbPath.unlink(missing_ok=True)

    indexPath = buildStaticSite(
        outputDir=args.output_dir,
        workflowUrl=args.workflow_url,
    )
    print(f"Static site compiled successfully -> {indexPath}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
