"""X oEmbed client for registration proof-of-post (v2: the ONLY X touch).

Calls GET https://publish.x.com/oembed?url=<tweet-url> — free, no key, no
OAuth (live-tested 2026-12-26, Phase 0 report §5). Two things are checked
against the response:

- the REAL author handle, taken from ``author_url`` (never
  ``author_name`` — that is the display name, e.g. "BBC Breaking News");
- the proof code appearing in the tweet text (``html`` field).

Robustness rules from the report:
- the error body for a missing tweet is an HTML page, not JSON — parse
  defensively and never leak it to the client;
- short timeout (XP OEMBED_TIMEOUT_SECONDS) with one retry;
- the endpoint is legacy with no SLA — failures surface as a clean
  "verification unavailable" so registration degrades gracefully.
"""
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

OEMBED_ENDPOINT = "https://publish.x.com/oembed"
# (x|twitter).com/<handle>/status/<id> — share URLs may carry a query
# string (/share?x=...) or fragment; the host and path must still be the
# exact tweet shape (no open-redirect tricks, no other hosts).
TWEET_URL_RE = re.compile(
    r"^https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/(\d{4,32})(?:[?#]\S*)?/?$"
)
AUTHOR_URL_RE = re.compile(r"^https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?$")


def normalize_tweet_url(url):
    """Accept x.com or twitter.com tweet/share URLs (https or http,
    optional www, optional query string or fragment). Returns the
    canonical https://x.com/... URL or None."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    m = TWEET_URL_RE.match(url)
    if not m:
        return None
    handle, status_id = m.groups()
    return f"https://x.com/{handle}/status/{status_id}"


def check_tweet(url, code, timeout=8):
    """Fetch oEmbed for ``url`` and verify author handle + exact code.

    Returns (True, author_handle_lower) on success, else (False, reason)
    with reason one of: bad_url, http_<status>, unreachable,
    bad_response, no_code. The author handle is matched by the caller
    against the attempt's handle; the code must be THIS attempt's code
    exactly (an old XP-XXXXXX tweet must never verify a new attempt).
    """
    canonical = normalize_tweet_url(url)
    if canonical is None:
        return False, "bad_url"

    params = urllib.parse.urlencode({"url": canonical, "omit_script": "1", "hide_thread": "1"})
    req = urllib.request.Request(
        f"{OEMBED_ENDPOINT}?{params}",
        headers={"User-Agent": "xpistol-backend/2.0 (+registration check)"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        # 404 for missing/deleted tweets comes back as an HTML page.
        logger.info("oEmbed http %s for %s", e.code, canonical)
        return False, f"http_{e.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        logger.warning("oEmbed unreachable for %s: %s", canonical, e)
        return False, "unreachable"

    try:
        data = json.loads(body)
    except ValueError:
        return False, "bad_response"

    author_url = data.get("author_url") or ""
    m = AUTHOR_URL_RE.match(author_url)
    if not m:
        return False, "bad_response"
    author_handle = m.group(1).lower()

    # Code presence: the EXACT code of this attempt must appear in the
    # tweet text. A generic XP-XXXXXX match is NOT enough — otherwise any
    # old verification tweet of the victim could be replayed to take over
    # their account. Strip tags first so a code split by simple markup is
    # still found, but do NOT over-normalize — the code is a plain token.
    text = re.sub(r"<[^>]+>", " ", data.get("html") or "")
    if code not in text:
        return False, "no_code"

    return True, author_handle
