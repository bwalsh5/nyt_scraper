# NYT Article Research Tool

A local web app for searching and exporting New York Times articles using the [NYT Developer APIs](https://developer.nytimes.com/). Search by keyword across recent articles or deep-dive into specific months via the Archive API. Results export to CSV.

## Features

- **Article Search** — keyword search across the full NYT archive (up to 500 results), with optional date range filtering
- **Archive Search** — retrieve every article from specific months, then filter by keyword client-side
- **CSV export** — download results as a spreadsheet (headline, abstract, byline, section, date, URL)
- **Real-time progress** — live progress bar and ETA via server-sent events
- **Rate-limit safe** — automatically respects NYT's 10 requests/minute limit with keepalive to prevent connection drops

## Requirements

- Python 3.11+
- A free [NYT Developer API key](https://developer.nytimes.com/get-started)

## Installation

```bash
# 1. Clone the repo
git clone https://github.com/YOUR_USERNAME/nyt-article-research.git
cd nyt-article-research

# 2. Create and activate a virtual environment (recommended)
python3 -m venv .venv
source .venv/bin/activate      # macOS/Linux
# .venv\Scripts\activate       # Windows

# 3. Install dependencies
pip install -r requirements.txt
```

## API Key Setup

1. Sign up at [developer.nytimes.com](https://developer.nytimes.com/get-started) (free)
2. Create an app and enable the **Article Search API** and **Archive API**
3. Copy your API key

Set it as an environment variable — either in your shell or in a `.env` file:

**Option A: shell export**
```bash
export NYTIMES_API_KEY=your_key_here
```

**Option B: `.env` file** in your home directory (`~/.env`) or in the project directory:
```
NYTIMES_API_KEY=your_key_here
```

## Running

```bash
python3 app.py
```

Then open [http://localhost:5001](http://localhost:5001) in your browser.

## Usage

### Article Search tab

Searches the NYT Article Search API. Good for finding recent articles or exploring a large date range quickly.

| Field | Description |
|---|---|
| Query | Keywords to search (see syntax below) |
| Start / End date | Optional date range filter |

**Query syntax:**
- `climate change` — articles containing both words (AND logic)
- `"climate change"` — exact phrase match
- `"artificial intelligence" regulation` — phrase + keyword
- `trump tariffs` — multiple keywords

**Examples:**
```
federal reserve interest rates
"student loan" forgiveness
"supreme court" abortion 2024
ozempic weight loss
boeing safety
```

The API returns up to **500 results** sorted by newest. Fetching the maximum takes about 5 minutes due to rate limits.

### Archive Search tab

Downloads the complete article index for selected months (up to 12), then filters locally by your query. Useful when you want comprehensive coverage of a specific time period rather than a relevance-ranked sample.

**When to use Archive vs Article Search:**
- Use **Article Search** when you want the most relevant results quickly
- Use **Archive** when you want *every* article mentioning a topic in a specific month, not just the top 500

**Examples:**
- Select Jan–Mar 2024, query: `"New York City" budget` → all budget coverage that quarter
- Select Nov 2022, query: `election results` → full election night + aftermath coverage
- Select a single month with `"Federal Reserve"` → every Fed mention that month

### Scrape Full Text (optional)

After a search, a **Scrape Full Text** button appears. This attempts to fetch the full article body directly from nytimes.com. Results vary depending on your NYT subscription status — freely available articles will scrape successfully; paywalled ones will return only the abstract/lead paragraph.

## Notes

- The NYT API returns **headline, abstract, byline, section, date, and URL** — not the full article text. Full text requires scraping.
- Rate limit: 10 requests/minute and 4,000/day on the free tier. The app handles this automatically.
- Archive API requests can be large (10,000+ articles per month) and may take 10–30 seconds per month to fetch.
- Dates in the Article Search API use the format `YYYYMMDD` internally; the UI accepts `YYYY-MM-DD`.

## Project Structure

```
.
├── app.py              # Quart backend: routes, SSE streaming, NYT API calls
├── templates/
│   └── index.html      # Single-page UI (Bootstrap 5, vanilla JS)
├── requirements.txt
├── Procfile            # For Render/Heroku deployment
├── runtime.txt         # Python version pin for deployment
└── Dockerfile          # For containerized deployment
```

## Dependencies

| Package | Purpose |
|---|---|
| `quart` | Async web framework (Flask-compatible) |
| `httpx` | Async HTTP client for NYT API requests |
| `hypercorn` | ASGI server |
| `python-dotenv` | Load API key from `.env` file |
| `beautifulsoup4` + `lxml` | HTML parsing for full-text scraping |
| `curl-cffi` | Browser-impersonating HTTP client for scraping |

## License

MIT
