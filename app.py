import asyncio
import json
import math
import os
import re

import httpx
from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession as CurlSession
from dotenv import load_dotenv
from quart import Quart, Response, render_template, request

load_dotenv(os.path.expanduser('~/.env'))

app = Quart(__name__)

API_KEY    = os.environ.get('NYTIMES_API_KEY', '')
SEARCH_URL = 'https://api.nytimes.com/svc/search/v2/articlesearch.json'
ARCHIVE_URL = 'https://api.nytimes.com/svc/archive/v1/{year}/{month}.json'
MAX_RESULTS = 500
PAGE_DELAY  = 6.2  # seconds between requests (stay under 10/min)


# ── Helpers ──────────────────────────────────────────────────────────────────

def sse(event_type: str, data: dict) -> str:
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


def extract_article(doc: dict) -> dict:
    headline = ''
    if isinstance(doc.get('headline'), dict):
        headline = (doc['headline'].get('main')
                    or doc['headline'].get('print_headline')
                    or '')

    byline = ''
    if isinstance(doc.get('byline'), dict):
        byline = doc['byline'].get('original') or ''

    pub_date = doc.get('pub_date', '') or ''
    if 'T' in pub_date:
        pub_date = pub_date.split('T')[0]

    return {
        'headline':       headline.strip(),
        'abstract':       (doc.get('abstract')        or '').strip(),
        'lead_paragraph': (doc.get('lead_paragraph')  or '').strip(),
        'byline':         byline.strip(),
        'section':        (doc.get('section_name')    or doc.get('news_desk') or '').strip(),
        'pub_date':       pub_date,
        'url':            doc.get('web_url') or '',
    }


def parse_query(query: str):
    """Return (or_groups, excl_terms, excl_phrases).

    or_groups: list of (terms, phrases) — doc must satisfy at least one group (OR logic).
    excl_terms, excl_phrases: applied globally.

    Syntax:
      word              – must contain word
      "exact phrase"    – must contain exact phrase
      -word             – must NOT contain word (global)
      -"exact phrase"   – must NOT contain phrase (global)
      OR                – separates alternatives (any one group must match)
      AND, (, )         – ignored (terms are ANDed implicitly; parens for readability only)

    Example: "trans" OR transgender -"trans-atlantic" -"trans-pacific"
    """
    # Extract global -"phrase" exclusions first
    excl_phrases = [p.lower() for p in re.findall(r'-"([^"]+)"', query)]
    remainder    = re.sub(r'-"[^"]+"', '', query)

    # Strip grouping syntax that users may carry over from other search tools
    remainder = remainder.replace('(', ' ').replace(')', ' ')

    # Split on standalone OR keyword
    or_parts  = re.split(r'(?<!\S)OR(?!\S)', remainder, flags=re.IGNORECASE)

    or_groups  = []
    excl_terms = []

    for part in or_parts:
        part_phrases = [p.lower() for p in re.findall(r'"([^"]+)"', part)]
        part_rest    = re.sub(r'"[^"]+"', '', part)
        part_terms   = []
        for t in part_rest.split():
            if t.upper() == 'AND':        # explicit AND is implicit — skip it
                continue
            if t.startswith('-') and len(t) > 1:
                excl_terms.append(t[1:].lower())
            elif t:
                part_terms.append(t.lower())
        if part_terms or part_phrases:
            or_groups.append((part_terms, part_phrases))

    # Deduplicate while preserving order
    excl_terms = list(dict.fromkeys(excl_terms))

    return or_groups, excl_terms, excl_phrases


def doc_matches(doc: dict, or_groups: list,
                excl_terms: list = None, excl_phrases: list = None,
                headlines_only: bool = False) -> bool:
    headline = ''
    if isinstance(doc.get('headline'), dict):
        headline = doc['headline'].get('main') or ''
    if headlines_only:
        text = headline.lower()
    else:
        text = ' '.join([
            headline,
            doc.get('abstract')        or '',
            doc.get('snippet')         or '',
            doc.get('lead_paragraph')  or '',
        ]).lower()
    excl_terms   = excl_terms   or []
    excl_phrases = excl_phrases or []

    # Global exclusions always apply
    if (any(re.search(r'\b' + re.escape(t) + r'\b', text) for t in excl_terms)
            or any(p in text for p in excl_phrases)):
        return False

    # No inclusion groups means no filtering — pass everything
    if not or_groups:
        return True

    # At least one OR group must fully match
    return any(
        all(re.search(r'\b' + re.escape(t) + r'\b', text) for t in terms)
        and all(p in text for p in phrases)
        for terms, phrases in or_groups
    )


async def keepalive_sleep(seconds: float):
    """Sleep while yielding SSE comment lines every second to keep the connection alive."""
    for _ in range(int(seconds)):
        await asyncio.sleep(1)
        yield ': keepalive\n'
    rem = seconds % 1
    if rem > 0.05:
        await asyncio.sleep(rem)


async def fetch_with_retry(client: httpx.AsyncClient, url: str, params: dict,
                            timeout: float = 30.0):
    """GET with up to 3 retries on 429. Yields SSE status events on rate-limit."""
    for attempt in range(3):
        resp = await client.get(url, params=params, timeout=timeout)
        if resp.status_code == 429:
            wait = 60 * (attempt + 1)
            yield sse('status', {'message': f'Rate limited — waiting {wait}s…'})
            async for hb in keepalive_sleep(wait):
                yield hb
            continue
        yield resp
        return
    yield resp  # return last response even if still 429


# ── Scraping ─────────────────────────────────────────────────────────────────

_SCRAPE_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/121.0.0.0 Safari/537.36'
    ),
    'Accept':          'text/html,application/xhtml+xml',
    'Accept-Language': 'en-US,en;q=0.9',
}

_PARA_TYPES = {'Paragraph', 'TextBlock', 'Heading', 'Summary', 'DetailBlock'}

_PAYWALL_PHRASES = (
    'thank you for your patience while we verify access',
    'log into your times account',
    'subscribe for all of the times',
    'please exit and log into',
    'already a subscriber',
    'create a free account',
)

def _is_paywall(text: str) -> bool:
    # Normalize whitespace (guards against non-breaking spaces, etc.)
    t = re.sub(r'\s+', ' ', text).lower()
    return any(p in t for p in _PAYWALL_PHRASES)


def _strip_paywall(text: str) -> str:
    """Remove any paywall/verification paragraphs from the final assembled text."""
    paras = text.split('\n\n')
    clean = [p for p in paras if not _is_paywall(p)]
    return '\n\n'.join(clean).strip()


def _text_from_next_data(nd: dict) -> str:
    """Extract article paragraph text from NYT's __NEXT_DATA__ JSON blob."""
    paragraphs: list[str] = []
    seen: set[str] = set()

    # ── Path-based extraction (fast, reliable for current NYT layout) ──
    content: list | None = None
    try:
        pp = nd['props']['pageProps']
        article = (
            pp.get('initialData', {}).get('data', {}).get('article')
            or pp.get('initialProps', {}).get('initialData', {}).get('data', {}).get('article')
        )
        if article:
            body = article.get('sprinkledBody') or article.get('body') or {}
            content = body.get('content') or []
    except (KeyError, TypeError, AttributeError):
        pass

    def _collect(blocks: list) -> None:
        for block in blocks:
            if not isinstance(block, dict):
                continue
            typename = block.get('__typename', '')
            if typename in _PARA_TYPES:
                parts: list[str] = []
                nodes = block.get('textNodes') or block.get('content') or []
                for node in nodes:
                    if isinstance(node, dict):
                        parts.append(node.get('text') or node.get('value') or '')
                    elif isinstance(node, str):
                        parts.append(node)
                snippet = ' '.join(parts).strip()
                if snippet and snippet not in seen and len(snippet) > 20 and not _is_paywall(snippet):
                    paragraphs.append(snippet)
                    seen.add(snippet)
            # Recurse into nested containers
            elif typename not in ('Image', 'Video', 'RelatedLinksBlock',
                                   'Advertisement', 'NewsletterModule'):
                for v in block.values():
                    if isinstance(v, list):
                        _collect(v)

    if content:
        _collect(content)
        if paragraphs:
            return '\n\n'.join(paragraphs)

    # ── Recursive fallback for non-standard layouts ──
    def _walk(obj: object, depth: int = 0) -> None:
        if depth > 18 or not obj:
            return
        if isinstance(obj, dict):
            t = obj.get('__typename', '')
            if t in _PARA_TYPES:
                parts = []
                for node in (obj.get('textNodes') or obj.get('content') or []):
                    if isinstance(node, dict):
                        parts.append(node.get('text') or node.get('value') or '')
                    elif isinstance(node, str):
                        parts.append(node)
                snippet = ' '.join(parts).strip()
                if snippet and snippet not in seen and len(snippet) > 20 and not _is_paywall(snippet):
                    paragraphs.append(snippet)
                    seen.add(snippet)
                return
            for v in obj.values():
                _walk(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item, depth + 1)

    _walk(nd)
    return '\n\n'.join(paragraphs)


async def scrape_article_text(session: CurlSession, url: str, cookie: str = '') -> str:
    """Fetch a NYT article URL and return its body text."""
    try:
        headers = dict(_SCRAPE_HEADERS)
        if cookie:
            headers['Cookie'] = cookie
        resp = await session.get(url, headers=headers, impersonate='chrome124',
                                  timeout=15, allow_redirects=True)
        if resp.status_code != 200:
            return ''
        html = resp.text

        # ── Strategy 1: __NEXT_DATA__ JSON (often includes full text) ──
        m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
                      html, re.DOTALL)
        if m:
            try:
                text = _strip_paywall(_text_from_next_data(json.loads(m.group(1))))
                if len(text) > 200:
                    return text
            except (json.JSONDecodeError, Exception):
                pass

        # ── Strategy 2: BeautifulSoup HTML parse ──
        soup = BeautifulSoup(html, 'lxml')
        for tag in soup(['script', 'style', 'nav', 'header', 'footer',
                         'aside', 'figure', 'figcaption', 'noscript']):
            tag.decompose()

        body = (
            soup.find('section', attrs={'name': 'articleBody'})
            or soup.find('div',   class_=lambda c: c and 'StoryBodyCompanionColumn' in c)
            or soup.find('div',   attrs={'itemprop': 'articleBody'})
            or soup.find('article')
        )
        paras = (body or soup).find_all('p')
        text  = '\n\n'.join(
            p.get_text(' ', strip=True)
            for p in paras
            if len(p.get_text(strip=True)) > 40 and not _is_paywall(p.get_text())
        )
        return _strip_paywall(text)

    except Exception:
        return ''


# ── Routes ───────────────────────────────────────────────────────────────────

@app.route('/')
async def index():
    return await render_template('index.html')


@app.route('/api/search/stream')
async def search_stream():
    query      = request.args.get('q', '').strip()
    begin_date = request.args.get('begin_date', '').replace('-', '')
    end_date   = request.args.get('end_date',   '').replace('-', '')

    async def generate():
        if not query:
            yield sse('api_error', {'message': 'Search query is required.'})
            return
        if not API_KEY:
            yield sse('api_error', {'message': 'NYT API key is not configured on the server.'})
            return

        articles_fetched = 0
        total_hits       = 0
        total_pages      = 1

        try:
            async with httpx.AsyncClient() as client:
                # ── Page 0 ────────────────────────────────────────────────
                params = {
                    'q':      query,
                    'page':   0,
                    'sort':   'newest',
                    'api-key': API_KEY,
                    'fl': 'headline,abstract,byline,section_name,pub_date,web_url',
                }
                if begin_date:
                    params['begin_date'] = begin_date
                if end_date:
                    params['end_date'] = end_date

                resp = None
                async for item in fetch_with_retry(client, SEARCH_URL, params):
                    if isinstance(item, str):
                        yield item   # SSE status event (string)
                    else:
                        resp = item

                if resp is None or resp.status_code != 200:
                    code = resp.status_code if resp else '?'
                    yield sse('api_error', {'message': f'API returned HTTP {code}.'})
                    return

                data     = resp.json()

                # Catch API-level errors returned as JSON with HTTP 200
                if data.get('status') == 'ERROR':
                    errors = data.get('errors') or data.get('message') or 'Unknown API error'
                    yield sse('api_error', {'message': f'NYT API error: {errors}'})
                    return

                response = data.get('response')
                if not isinstance(response, dict):
                    top_keys = list(data.keys())
                    yield sse('api_error', {
                        'message': f'Unexpected API response shape. Top-level keys: {top_keys}'
                    })
                    return

                meta = response.get('meta') or response.get('metadata')
                if not isinstance(meta, dict):
                    resp_keys = list(response.keys())
                    yield sse('api_error', {
                        'message': f'Missing "meta" in API response. Response keys: {resp_keys}'
                    })
                    return

                total_hits  = meta.get('hits', 0)
                to_fetch    = min(total_hits, MAX_RESULTS)
                total_pages = max(1, math.ceil(to_fetch / 10))
                est_seconds = int((total_pages - 1) * PAGE_DELAY)

                if total_hits == 0:
                    yield sse('done', {'count': 0, 'total_hits': 0})
                    return

                yield sse('start', {
                    'total_hits':  total_hits,
                    'to_fetch':    to_fetch,
                    'total_pages': total_pages,
                    'est_seconds': est_seconds,
                })

                docs  = response.get('docs') or []
                batch = [extract_article(d) for d in docs]
                articles_fetched += len(batch)

                yield sse('page', {
                    'page':        1,
                    'total_pages': total_pages,
                    'count':       articles_fetched,
                    'total':       to_fetch,
                    'articles':    batch,
                    'progress':    round(min(articles_fetched / to_fetch * 100, 99), 1),
                    'eta':         est_seconds,
                })

                # ── Pages 1..N ────────────────────────────────────────────
                page_start = asyncio.get_running_loop().time()

                for page in range(1, total_pages):
                    async for hb in keepalive_sleep(PAGE_DELAY):
                        yield hb

                    params['page'] = page
                    resp = None
                    async for item in fetch_with_retry(client, SEARCH_URL, params):
                        if isinstance(item, str):
                            yield item
                        else:
                            resp = item

                    if resp is None or resp.status_code != 200:
                        code = resp.status_code if resp else '?'
                        yield sse('api_error', {'message': f'API error on page {page+1}: HTTP {code}.'})
                        return

                    docs = (resp.json().get('response') or {}).get('docs') or []
                    if not docs:
                        break

                    batch = [extract_article(d) for d in docs]
                    articles_fetched += len(batch)

                    elapsed   = asyncio.get_running_loop().time() - page_start
                    avg       = elapsed / page
                    remaining = total_pages - page - 1
                    eta       = int(remaining * max(avg, PAGE_DELAY))
                    progress  = round(min(articles_fetched / to_fetch * 100, 99), 1)

                    yield sse('page', {
                        'page':        page + 1,
                        'total_pages': total_pages,
                        'count':       articles_fetched,
                        'total':       to_fetch,
                        'articles':    batch,
                        'progress':    progress,
                        'eta':         eta,
                    })

            yield sse('done', {'count': articles_fetched, 'total_hits': total_hits})

        except asyncio.CancelledError:
            import traceback
            print(f"[search] CancelledError at page ~{articles_fetched//10}", flush=True)
            traceback.print_exc()
            return
        except httpx.TimeoutException as e:
            print(f"[search] TimeoutException: {e}", flush=True)
            yield sse('api_error', {'message': 'Request timed out. Try again.'})
        except httpx.RequestError as e:
            print(f"[search] RequestError: {e}", flush=True)
            yield sse('api_error', {'message': f'Network error: {e}'})
        except Exception as e:
            import traceback
            print(f"[search] Unexpected {type(e).__name__}: {e}", flush=True)
            traceback.print_exc()
            yield sse('api_error', {'message': f'Unexpected error: {e}'})

    return Response(
        generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control':     'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection':        'keep-alive',
        },
    )


@app.route('/api/search/page')
async def search_page():
    """Return a single page of NYT search results as JSON (no streaming)."""
    query          = request.args.get('q', '').strip()
    page_num       = int(request.args.get('page', '0'))
    begin_date     = request.args.get('begin_date', '').replace('-', '')
    end_date       = request.args.get('end_date',   '').replace('-', '')
    headlines_only = request.args.get('headlines_only', '') == '1'
    sort_order     = request.args.get('sort', 'newest')
    if sort_order not in ('newest', 'oldest', 'relevance'):
        sort_order = 'newest'

    if not query:
        return {'error': 'query_required'}, 400
    if not API_KEY:
        return {'error': 'no_api_key'}, 500

    # Parse query upfront so we can build the right API query for headlines-only mode.
    # For headlines-only, strip exclusions from the API call — the API applies them
    # article-wide (too aggressive); doc_matches will enforce them at headline level.
    or_groups, excl_terms, excl_phrases = parse_query(query)
    if headlines_only:
        # Strip exclusions from the API query — doc_matches enforces them at headline level.
        # Flatten all inclusion terms/phrases across OR groups for the API call.
        inc_phrases = [p for _, phrases in or_groups for p in phrases]
        inc_terms   = [t for terms, _ in or_groups for t in terms]
        api_query   = ' '.join([f'"{p}"' for p in inc_phrases] + inc_terms) or query
    else:
        # Reconstruct a clean API query from parsed groups so parentheses, AND keywords,
        # and unmatched quotes in the raw input don't cause 0 results.
        def _build_group(terms, phrases):
            parts = [f'"{p}"' for p in phrases] + list(terms)
            return ' '.join(parts)
        if or_groups:
            group_strs = [_build_group(t, p) for t, p in or_groups]
            api_query  = ' OR '.join(f'({g})' for g in group_strs) if len(group_strs) > 1 else group_strs[0]
            # Append exclusions so the API can pre-filter
            for ep in excl_phrases:
                api_query += f' -"{ep}"'
            for et in excl_terms:
                api_query += f' -{et}'
        else:
            api_query = query

    params = {
        'q':       api_query,
        'page':    page_num,
        'sort':    sort_order,
        'api-key': API_KEY,
        'fl':      'headline,abstract,lead_paragraph,snippet,byline,section_name,pub_date,web_url',
    }
    if begin_date:
        params['begin_date'] = begin_date
    if end_date:
        params['end_date'] = end_date

    try:
        async with httpx.AsyncClient() as client:
            resp = None
            for attempt in range(3):
                resp = await client.get(SEARCH_URL, params=params, timeout=30.0)
                if resp.status_code != 429:
                    break
                if attempt < 2:
                    await asyncio.sleep(65)

            if resp.status_code == 429:
                return {'error': 'rate_limited'}, 429
            if resp.status_code != 200:
                return {'error': f'http_{resp.status_code}'}, resp.status_code

            data = resp.json()
            if data.get('status') == 'ERROR':
                errors = data.get('errors') or data.get('message') or 'Unknown API error'
                return {'error': str(errors)}, 502

            response = data.get('response') or {}
            all_docs = response.get('docs') or []
            docs = [d for d in all_docs
                    if doc_matches(d, or_groups, excl_terms, excl_phrases,
                                   headlines_only=headlines_only)]
            articles = [extract_article(d) for d in docs]
            result   = {
                'articles':        articles,
                'page':            page_num,
                'raw_count':       len(all_docs),
                'filtered_count':  len(docs),
            }

            if page_num == 0:
                meta        = response.get('meta') or response.get('metadata') or {}
                total_hits  = meta.get('hits', 0)
                to_fetch    = min(total_hits, MAX_RESULTS)
                total_pages = max(1, math.ceil(to_fetch / 10))
                result.update({
                    'total_hits':  total_hits,
                    'to_fetch':    to_fetch,
                    'total_pages': total_pages,
                    'est_seconds': int((total_pages - 1) * PAGE_DELAY),
                })

            return result

    except httpx.TimeoutException:
        return {'error': 'timeout'}, 504
    except Exception as e:
        return {'error': str(e)}, 500


@app.route('/api/archive/stream')
async def archive_stream():
    query          = request.args.get('q', '').strip()
    months         = request.args.getlist('months')
    headlines_only = request.args.get('headlines_only', '') == '1'

    async def generate():
        if not query:
            yield sse('api_error', {'message': 'Search query is required.'})
            return
        if not months:
            yield sse('api_error', {'message': 'Select at least one month.'})
            return
        if not API_KEY:
            yield sse('api_error', {'message': 'NYT API key is not configured on the server.'})
            return

        month_list     = sorted(set(months))
        or_groups, excl_terms, excl_phrases = parse_query(query)
        total_months   = len(month_list)
        total_found    = 0
        start_time     = asyncio.get_running_loop().time()

        yield sse('start', {
            'total_months': total_months,
            'months':       month_list,
        })

        try:
            async with httpx.AsyncClient() as client:
                for i, month_str in enumerate(month_list):
                    try:
                        year, month = month_str.split('-')
                        month_int   = int(month)
                    except ValueError:
                        yield sse('month_error', {'month': month_str, 'message': 'Invalid format.'})
                        continue

                    progress_start = round(i / total_months * 90, 1)
                    progress_mid   = round((i + 0.5) / total_months * 90, 1)
                    progress_end   = round((i + 1) / total_months * 90, 1)

                    yield sse('month_start', {
                        'month':        month_str,
                        'month_num':    i + 1,
                        'total_months': total_months,
                        'progress':     progress_start,
                    })

                    url  = ARCHIVE_URL.format(year=year, month=month_int)
                    resp = None

                    async for item in fetch_with_retry(client, url,
                                                       {'api-key': API_KEY},
                                                       timeout=90.0):
                        if isinstance(item, str):
                            yield item
                        else:
                            resp = item

                    if resp is None or resp.status_code != 200:
                        code = resp.status_code if resp else '?'
                        yield sse('month_error', {'month': month_str, 'message': f'HTTP {code}'})
                        continue

                    docs = (resp.json().get('response') or {}).get('docs') or []

                    yield sse('month_filtering', {
                        'month':          month_str,
                        'total_in_month': len(docs),
                        'progress':       progress_mid,
                    })

                    matches      = [extract_article(d) for d in docs
                                   if doc_matches(d, or_groups, excl_terms, excl_phrases,
                                                  headlines_only)]
                    total_found += len(matches)

                    elapsed   = asyncio.get_running_loop().time() - start_time
                    avg       = elapsed / (i + 1)
                    remaining = total_months - i - 1
                    eta       = int(remaining * avg)

                    yield sse('month_done', {
                        'month':          month_str,
                        'found':          len(matches),
                        'total_found':    total_found,
                        'total_in_month': len(docs),
                        'progress':       progress_end,
                        'eta':            eta,
                        'articles':       matches,
                    })

                    if i < total_months - 1:
                        async for hb in keepalive_sleep(PAGE_DELAY):
                            yield hb

            yield sse('done', {'count': total_found})

        except asyncio.CancelledError:
            return  # client disconnected — stop cleanly
        except httpx.RequestError as e:
            yield sse('api_error', {'message': f'Network error: {e}'})
        except Exception as e:
            yield sse('api_error', {'message': f'Unexpected error: {e}'})

    return Response(
        generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control':     'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection':        'keep-alive',
        },
    )


@app.route('/api/scrape', methods=['POST'])
async def scrape():
    """Scrape full text for a list of URLs. Returns NDJSON stream."""
    body = await request.get_json(force=True, silent=True) or {}
    urls   = body.get('urls',   [])[:500]
    cookie = body.get('cookie', '').strip()

    async def generate():
        if not urls:
            yield json.dumps({'done': True, 'total': 0}) + '\n'
            return

        total     = len(urls)
        completed = 0
        sem       = asyncio.Semaphore(3)  # 3 concurrent fetches

        async with CurlSession() as session:
            async def _scrape_one(idx: int, url: str):
                async with sem:
                    text = await scrape_article_text(session, url, cookie)
                    return idx, url, text

            tasks = [asyncio.create_task(_scrape_one(i, u))
                     for i, u in enumerate(urls)]

            for coro in asyncio.as_completed(tasks):
                idx, url, text = await coro
                completed += 1
                yield json.dumps({
                    'idx':       idx,
                    'url':       url,
                    'text':      text,
                    'completed': completed,
                    'total':     total,
                    'progress':  round(completed / total * 100, 1),
                }) + '\n'

        yield json.dumps({'done': True, 'total': completed}) + '\n'

    return Response(
        generate(),
        mimetype='application/x-ndjson',
        headers={
            'Cache-Control':     'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5001))
    app.run(host='0.0.0.0', port=port, debug=False)
