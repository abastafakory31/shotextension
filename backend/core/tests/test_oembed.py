"""oEmbed client unit tests: URL normalization + response parsing.

The HTTP layer is mocked with recorded response shapes from the live
test in the Phase 0 report (2026-12-26): author_url carries the real
handle, author_name is a display name, errors come back as HTML pages.
"""
from unittest import mock

from django.test import SimpleTestCase

from core import oembed


class TweetUrlNormalizationTests(SimpleTestCase):
    def test_valid_urls(self):
        for url, expected in [
            ("https://x.com/newbie/status/1234567890123456789",
             "https://x.com/newbie/status/1234567890123456789"),
            ("https://www.x.com/newbie/status/1234567890123456789/",
             "https://x.com/newbie/status/1234567890123456789"),
            ("http://x.com/newbie/status/998877665544", "https://x.com/newbie/status/998877665544"),
            # twitter.com links (old domain, still shared everywhere)
            ("https://twitter.com/newbie/status/1234567890123456789",
             "https://x.com/newbie/status/1234567890123456789"),
            ("https://www.twitter.com/newbie/status/1234567890123456789",
             "https://x.com/newbie/status/1234567890123456789"),
            # share URLs carry query strings / fragments
            ("https://x.com/newbie/status/1234567890123456789?s=20",
             "https://x.com/newbie/status/1234567890123456789"),
            ("https://twitter.com/newbie/status/1234567890123456789?t=abc&s=09",
             "https://x.com/newbie/status/1234567890123456789"),
            ("https://x.com/newbie/status/1234567890123456789#m",
             "https://x.com/newbie/status/1234567890123456789"),
        ]:
            self.assertEqual(oembed.normalize_tweet_url(url), expected, url)

    def test_rejected_urls(self):
        for url in [
            "https://evil.com/x.com/newbie/status/1234567890123456789",         # foreign host
            "https://x.com/newbie/status/1234567890123456789/../../evil",       # traversal
            "https://x.com/newbie",                             # no status
            "https://x.com/status/1234567890123456789",                         # no handle
            "https://x.com/newbie/status/abc?t=1",            # non-digits
            "ftp://x.com/newbie/status/1234567890123456789",   # wrong scheme
            "", None, 123,
        ]:
            self.assertIsNone(oembed.normalize_tweet_url(url), repr(url))


def oembed_response(author_url="https://x.com/newbie", html="verifying my XP Pistol account: XP-ABC123"):
    import json
    return json.dumps({
        "author_name": "Display Name Inc.",  # display name, NOT the handle
        "author_url": author_url,
        "html": f'<blockquote>{html}</blockquote>',
        "url": "https://x.com/newbie/status/1234567890123456789",
    })


class CheckTweetTests(SimpleTestCase):
    def _fetch(self, body, status=200):
        class Resp:
            def __init__(self, b):
                self._b = b.encode() if isinstance(b, str) else b
            def read(self):
                return self._b
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        if status == 200:
            return Resp(body)
        import urllib.error
        raise urllib.error.HTTPError("url", status, "err", {}, None)  # type: ignore[arg-type]

    def test_success_returns_author_handle(self):
        body = oembed_response()
        with mock.patch.object(oembed.urllib.request, "urlopen", return_value=self._fetch(body)):
            ok, author = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertTrue(ok)
        self.assertEqual(author, "newbie")

    def test_missing_code_rejected(self):
        body = oembed_response(html="just saying hello")
        with mock.patch.object(oembed.urllib.request, "urlopen", return_value=self._fetch(body)):
            ok, reason = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertFalse(ok)
        self.assertEqual(reason, "no_code")

    def test_different_code_rejected(self):
        """REGRESSION (critical takeover bug): a tweet containing SOME valid
        XP-XXXXXX code that is not THIS attempt's code must be rejected.

        Attack shape this guards: attacker starts a registration attempt
        for a victim handle and submits the victim's OLD verification
        tweet — it contains a real code, but a different one. Before the
        fix, any XP-XXXXXX match verified the attempt and the attacker
        took over the account."""
        body = oembed_response(html="verifying my XP Pistol account: XP-ZZZ999")
        with mock.patch.object(oembed.urllib.request, "urlopen", return_value=self._fetch(body)):
            ok, reason = oembed.check_tweet(
                "https://x.com/newbie/status/1234567890123456789", "XP-ABC123"
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "no_code")

    def test_author_url_on_twitter_domain_accepted(self):
        # author_url may point at either domain; handle is what matters.
        body = oembed_response(author_url="https://twitter.com/newbie")
        with mock.patch.object(oembed.urllib.request, "urlopen", return_value=self._fetch(body)):
            ok, author = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertTrue(ok)
        self.assertEqual(author, "newbie")

    def test_code_split_by_markup_still_found(self):
        # oEmbed html wraps text in markup; stripping tags must let the
        # exact code be found even across simple inline tags.
        body = oembed_response(html="verifying my account <b>XP-ABC123</b> done")
        with mock.patch.object(oembed.urllib.request, "urlopen", return_value=self._fetch(body)):
            ok, _ = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertTrue(ok)

    def test_html_error_page_rejected(self):
        # 404 from oEmbed is an HTML page, not JSON.
        with mock.patch.object(
            oembed.urllib.request, "urlopen",
            side_effect=lambda *a, **k: self._fetch("<html>not found</html>", status=404),
        ):
            ok, reason = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertFalse(ok)
        self.assertEqual(reason, "http_404")

    def test_unreachable_rejected(self):
        import urllib.error
        with mock.patch.object(
            oembed.urllib.request, "urlopen",
            side_effect=urllib.error.URLError("connection reset"),
        ):
            ok, reason = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertFalse(ok)
        self.assertEqual(reason, "unreachable")

    def test_bad_json_rejected(self):
        with mock.patch.object(
            oembed.urllib.request, "urlopen", return_value=self._fetch("<html>gateway</html>")
        ):
            ok, reason = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertFalse(ok)
        self.assertEqual(reason, "bad_response")

    def test_author_url_without_handle_rejected(self):
        body = oembed_response(author_url="https://x.com/")
        with mock.patch.object(oembed.urllib.request, "urlopen", return_value=self._fetch(body)):
            ok, reason = oembed.check_tweet("https://x.com/newbie/status/1234567890123456789", "XP-ABC123")
        self.assertFalse(ok)
        self.assertEqual(reason, "bad_response")
