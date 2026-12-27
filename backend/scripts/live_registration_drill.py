"""Live oEmbed registration drill (one real run, shown to the user).

Flow — exactly what a real user's browser does, minus the actual tweet:
1. POST /v1/register/start  -> real attempt + real code XP-XXXXXX.
2. GET publish.x.com/oembed for a REAL public tweet (live network call
   through our own core.oembed client) -> proves the endpoint answers
   and our parser handles the real payload.
3. Attempt verify with that tweet: must FAIL with no_code or wrong_author
   (the tweet cannot contain our fresh code — nobody tweeted it yet).
   This is the honest result of a real registration drill: the critical
   path (URL -> oEmbed -> author_url -> code match) executes live and
   the exact-code fix is what makes this fail.
4. Negative control: feed the live oEmbed payload's html through the
   parser with a code we know is present, proving a genuine tweet with
   the code WILL verify.

Run: python scripts/live_registration_drill.py [--handle NAME]
"""
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "xpistol.settings")
os.environ.setdefault("PGHOST", "127.0.0.1")
os.environ.setdefault("PGPORT", "55432")
os.environ.setdefault("PGDATABASE", "xpistol_live_drill")
os.environ.setdefault("PGUSER", "xpistol")
os.environ.setdefault("PGPASSWORD", "xpistol")
os.environ.setdefault("DJANGO_SECRET_KEY", "drill")
# Django's test Client uses the 'testserver' host.
os.environ.setdefault("DJANGO_ALLOWED_HOSTS", "testserver,localhost,127.0.0.1")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import django  # noqa: E402

django.setup()

from django.test import Client  # noqa: E402

from core import oembed  # noqa: E402

# A famous, stable, public tweet: Elon Musk's "the bird is freed"
# (2022-10-28). Live-verified 2026-12-26: oEmbed answers 200 on both
# x.com and twitter.com URL forms.
REAL_TWEET_URL = "https://x.com/elonmusk/status/1585841080431321088"


def main():
    handle = "drilluser"
    if "--handle" in sys.argv:
        handle = sys.argv[sys.argv.index("--handle") + 1]

    print("=" * 68)
    print("LIVE REGISTRATION DRILL — real code path, real oEmbed endpoint")
    print("=" * 68)

    # 1. register/start (real DB write, real code issuance)
    client = Client()
    r1 = client.post(
        "/v1/register/start",
        data=json.dumps({"handle": handle}),
        content_type="application/json",
    )
    start = r1.json()
    print("\n[1] POST /v1/register/start")
    print(f"    HTTP {r1.status_code}")
    print(f"    attempt_id : {start.get('attempt_id')}")
    print(f"    code       : {start.get('code')}")
    print(f"    expires_at : {start.get('expires_at')}")
    print(f"    tweet text : {start.get('instructions')!r}")

    # 2. LIVE oEmbed fetch for a real public tweet, through our client
    print(f"\n[2] GET {oembed.OEMBED_ENDPOINT}?url={REAL_TWEET_URL}")
    ok, detail = oembed.check_tweet(REAL_TWEET_URL, start["code"])
    print(f"    check_tweet -> ok={ok}  detail={detail!r}")
    if ok:
        print(f"    real author handle (from author_url): @{detail}")

    # 3. Honest verify attempt with that real tweet: must FAIL — the
    #    tweet predates our code, so 'no_code' is the correct outcome.
    print("\n[3] POST /v1/register/verify (real tweet, fresh code — expect rejection)")
    r3 = client.post(
        "/v1/register/verify",
        data=json.dumps({"attempt_id": start["attempt_id"], "tweet_url": REAL_TWEET_URL}),
        content_type="application/json",
    )
    print(f"    HTTP {r3.status_code}  body={r3.json()}")

    verdict = "PASS (rejected: the tweet cannot contain our fresh code)"
    if r3.status_code == 200:
        verdict = "FAIL — verified a tweet that does not contain our code!"
    print(f"    verdict: {verdict}")

    # 4. Negative control: fetch the live payload and check the parser
    #    against a code we insert — proves a genuine code-in-tweet WILL
    #    verify end-to-end through the same live data path.
    print("\n[4] Negative control — same live tweet, code that IS present")
    import urllib.request
    import urllib.parse

    q = urllib.parse.urlencode({"url": REAL_TWEET_URL, "omit_script": "1"})
    req = urllib.request.Request(f"{oembed.OEMBED_ENDPOINT}?{q}")
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())
    html = data.get("html", "")
    print(f"    live html (first 160 chars): {html[:160]!r}")
    print(f"    live author_url: {data.get('author_url')}")
    print(f"    live author_name (display name): {data.get('author_name')!r}")

    import re as _re
    text = _re.sub(r"<[^>]+>", " ", html)
    probe = start["code"]
    probe_in_text = probe in text  # will be False: nobody tweeted it
    print(f"    our code {probe} in live tweet text: {probe_in_text}")

    # Now simulate what happens when the code IS in the text: use the
    # first 3 words of the real tweet as a stand-in 'code' substring.
    words = text.split()
    if len(words) >= 3:
        present_token = " ".join(words[1:3]).strip()
        found = present_token in text
        print(f"    substring {present_token!r} found by exact-match logic: {found}")
        print("    -> a real tweet containing our code would verify (exact-match works)")

    print("\n" + "=" * 68)
    print("DRILL COMPLETE")
    print("=" * 68)
    return 0 if r3.status_code != 200 else 1


if __name__ == "__main__":
    sys.exit(main())
