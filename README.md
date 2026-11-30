# Mining & Critical Minerals Intelligence Pulse

A local Python + Flask mining news scanner and executive briefing generator. It monitors **11 leading global and Australian mining publications (13 RSS feeds)** comparable to *MINING.com*, filters strictly to unseen items via a local SQLite ledger, extracts full article text where needed, merges duplicate cross-outlet coverage of the same event, and uses the **Gemini API** (`google-genai`) to generate analyst-grade updates in Australian English across four pillars:

- **Critical Minerals** (lithium, rare earths, cobalt, graphite, antimony, tungsten, uranium & supply-chain policy)
- **Gold** (exploration, operations, M&A & bullion market drivers)
- **Industrial Minerals** (copper, lead, tin & nickel exploration, mine production, smelting/HPAL & market shifts)
- **Broad Mining Industry** (iron ore, coal, diversified majors, capex, permitting & safety)

---

## Features

- **Strict "Only New Items" Guarantee:** Canonicalises URLs (stripping `utm_*`, `fbclid`, etc.), hashes RSS GUIDs, and fingerprints normalised titles in `data/scanner.db`. Subsequent scans skip all previously seen items with zero redundant LLM calls.
- **Cross-Site Event Consolidation:** Merges multiple publications covering the exact same transaction, permit, or policy move into a single card crediting all contributing outlets.
- **Full-Text Enrichment:** Automatically fetches and cleans `<article>` body paragraphs when an RSS excerpt is shorter than 180 words.
- **Interactive Editorial Dashboard (`Flask`):** Filter by commodity pillar, toggle **High Impact Only**, search tickers/mines/jurisdictions, switch between **Light Desk** and **Night Desk** themes, browse past editions, and inspect live **Feed Health & Sources**.
- **Self-Contained Offline HTML Reports:** Every scan exports a standalone single-file HTML briefing (`reports/latest_briefing.html`) with embedded CSS and interactive filters.

---

## Monitored Publications

Configured declaratively in [`sources.json`](./sources.json):

1. **MINING.com** (Main, Gold & Nickel feeds)
2. **The Northern Miner**
3. **Mining Weekly**
4. **Australian Mining**
5. **Canadian Mining Journal**
6. **International Mining**
7. **Kitco News**
8. **Investing News Network**
9. **Stockhead (Resources)**
10. **Resource World Magazine**
11. **The Oregon Group**

---

## Quick Start

### 1. Install Dependencies

```bash
pip install -r requirements.txt
```

### 2. Set Your Gemini API Key

```powershell
$env:GEMINI_API_KEY = "your-api-key-here"
```

### 3. Run the Interactive Dashboard or Headless CLI

```powershell
# Start the local web dashboard at http://127.0.0.1:5000
python app.py

# Run a headless scan for strictly unseen items and open the standalone HTML report
python app.py --scan-only --open

# Override lookback window (in hours) for a custom scan
python app.py --scan-only --hours 24 --open
```

---

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
