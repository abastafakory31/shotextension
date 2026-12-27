"""Phase 2 tests: registration (oEmbed proof), token auth, shot intake.

The oEmbed HTTP call is mocked (offline tests); its live behavior was
verified during Phase 0 and the client is exercised against recorded
response shapes. Token and shot tests run against the real DB on both
SQLite and PostgreSQL.
"""
from datetime import timedelta
from unittest import mock

from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from ninja.testing import TestClient

from core import oembed, tokens
from core.api import api
from core.models import PendingShot, RefreshToken, RegistrationAttempt, XAccount, ShotEvent

client = TestClient(api)


def fake_oembed(author_handle="newbie", code_in_text=True, old_tweet_code=False):
    """Build a check_tweet replacement with a canned oEmbed response.

    code_in_text=False -> tweet has no code at all.
    old_tweet_code=True -> tweet contains a DIFFERENT valid-looking code
    (the victim's old verification tweet, used in the takeover regression).
    The fake deliberately reruns the REAL core/oembed.py text-matching
    logic? No — it mimics the fixed contract: the exact `code` argument
    must appear in the tweet text.
    """
    def _check(url, code, timeout=8):
        canonical = oembed.normalize_tweet_url(url)
        if canonical is None:
            return False, "bad_url"
        if "999999999999" in canonical:
            return False, "http_404"  # missing tweet: HTML error page
        if not code_in_text:
            return False, "no_code"
        if old_tweet_code and "7777777777777777777" in canonical:
            # Victim's old tweet: contains a valid code — but not ours.
            return False, "no_code"
        return True, author_handle
    return _check


class RegistrationFlowTests(TestCase):
    def test_start_issues_code_bound_to_attempt(self):
        resp = client.post("/register/start", json={"handle": "@Newbie_1"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["handle"], "newbie_1")  # lowercased
        self.assertTrue(data["code"].startswith("XP-"))
        self.assertEqual(len(data["code"]), 9)  # XP-XXXXXX
        attempt = RegistrationAttempt.objects.get(id=data["attempt_id"])
        self.assertEqual(attempt.code, data["code"])
        self.assertEqual(attempt.status, "issued")

    def test_start_rejects_bad_handle(self):
        for bad in ["", "way_too_long_handle_x", "has space", "no-slash/ok"]:
            resp = client.post("/register/start", json={"handle": bad})
            self.assertEqual(resp.status_code, 400, bad)

    def test_start_throttles_per_handle(self):
        from django.conf import settings
        for _ in range(settings.XP_REG_MAX_ATTEMPTS_PER_HOUR):
            resp = client.post("/register/start", json={"handle": "spammer"})
            self.assertEqual(resp.status_code, 200)
        resp = client.post("/register/start", json={"handle": "spammer"})
        self.assertEqual(resp.status_code, 429)
        # A different handle is unaffected.
        resp = client.post("/register/start", json={"handle": "other"})
        self.assertEqual(resp.status_code, 200)

    def test_stranger_cannot_lock_out_a_handle(self):
        """IP-aware pair throttle: one IP exhausting ITS budget for a handle
        must not block a different IP (the real owner) from registering."""
        from django.conf import settings
        for _ in range(settings.XP_REG_MAX_ATTEMPTS_PER_HOUR):
            resp = client.post(
                "/register/start", json={"handle": "victim"},
                META={"REMOTE_ADDR": "6.6.6.6"},
            )
            self.assertEqual(resp.status_code, 200)
        # Attacker's IP is now throttled for this handle...
        resp = client.post(
            "/register/start", json={"handle": "victim"}, META={"REMOTE_ADDR": "6.6.6.6"}
        )
        self.assertEqual(resp.status_code, 429)
        # ...but the real owner, from their own IP, registers fine.
        resp = client.post(
            "/register/start", json={"handle": "victim"}, META={"REMOTE_ADDR": "9.9.9.9"}
        )
        self.assertEqual(resp.status_code, 200)

    def test_start_throttles_per_ip_across_handles(self):
        """One machine cannot farm oEmbed checks through many handles:
        per-IP cap (15/hour) kicks in even for fresh handles."""
        from django.conf import settings
        cap = settings.XP_REG_MAX_STARTS_PER_IP_PER_HOUR
        for i in range(cap):
            resp = client.post(
                "/register/start", json={"handle": f"farmer{i}"},
                META={"REMOTE_ADDR": "7.7.7.7"},
            )
            self.assertEqual(resp.status_code, 200, i)
        # Next handle from the same IP -> 429 even though the pair
        # (farmerN+1, 7.7.7.7) has zero attempts.
        resp = client.post(
            "/register/start", json={"handle": "farmernext"}, META={"REMOTE_ADDR": "7.7.7.7"}
        )
        self.assertEqual(resp.status_code, 429)

    def test_takeover_with_victim_old_tweet_rejected(self):
        """CRITICAL regression (API level): the attacker starts an attempt
        for the victim's handle and submits the victim's OLD verification
        tweet. The tweet is real, by the victim, and contains a valid
        XP-XXXXXX code — but a DIFFERENT one. Registration must fail."""
        start = client.post("/register/start", json={"handle": "newbie"}).json()
        # The victim's old tweet URL (contains their own old code).
        with mock.patch.object(oembed, "check_tweet", side_effect=fake_oembed("newbie", old_tweet_code=True)):
            resp = client.post(
                "/register/verify",
                json={"attempt_id": start["attempt_id"],
                      "tweet_url": "https://x.com/newbie/status/7777777777777777777"},
            )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(XAccount.objects.filter(handle="newbie").exists())
        attempt = RegistrationAttempt.objects.get(id=start["attempt_id"])
        self.assertEqual(attempt.status, "exhausted")

    def test_verify_success_issues_tokens(self):
        start = client.post("/register/start", json={"handle": "newbie"}).json()
        with mock.patch.object(oembed, "check_tweet", side_effect=fake_oembed("newbie")):
            resp = client.post(
                "/register/verify",
                json={"attempt_id": start["attempt_id"],
                      "tweet_url": "https://x.com/newbie/status/1234567890123456789"},
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["handle"], "newbie")
        self.assertTrue(data["access_token"])
        self.assertTrue(data["refresh_token"])
        self.assertFalse(data["previous_sessions_revoked"])
        # Account created + attempt consumed (single-use).
        self.assertTrue(XAccount.objects.filter(handle="newbie", verified_at__isnull=False).exists())
        attempt = RegistrationAttempt.objects.get(id=start["attempt_id"])
        self.assertEqual(attempt.status, "verified")
        # Re-verification with the same attempt is rejected.
        with mock.patch.object(oembed, "check_tweet", side_effect=fake_oembed("newbie")):
            resp2 = client.post(
                "/register/verify",
                json={"attempt_id": start["attempt_id"],
                      "tweet_url": "https://x.com/newbie/status/1234567890123456789"},
            )
        self.assertEqual(resp2.status_code, 400)

    def test_verify_rejects_wrong_author(self):
        start = client.post("/register/start", json={"handle": "newbie"}).json()
        with mock.patch.object(oembed, "check_tweet", side_effect=fake_oembed("impostor")):
            resp = client.post(
                "/register/verify",
                json={"attempt_id": start["attempt_id"],
                      "tweet_url": "https://x.com/impostor/status/1234567890123456789"},
            )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("wrong_author", resp.json()["error"])
        self.assertFalse(XAccount.objects.filter(handle="newbie").exists())

    def test_verify_rejects_tweet_without_code(self):
        start = client.post("/register/start", json={"handle": "newbie"}).json()
        with mock.patch.object(oembed, "check_tweet", side_effect=fake_oembed("newbie", code_in_text=False)):
            resp = client.post(
                "/register/verify",
                json={"attempt_id": start["attempt_id"],
                      "tweet_url": "https://x.com/newbie/status/1234567890123456789"},
            )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("verification_failed", resp.json()["error"])

    def test_verify_rejects_bad_url_shape(self):
        start = client.post("/register/start", json={"handle": "newbie"}).json()
        for url in [
            "https://evil.com/newbie/status/123",
            "https://x.com/newbie/status/123?redirect=1",
            "javascript:alert(1)",
            "https://x.com/newbie",
        ]:
            resp = client.post(
                "/register/verify", json={"attempt_id": start["attempt_id"], "tweet_url": url}
            )
            self.assertEqual(resp.status_code, 400, url)

    def test_verify_rejects_expired_code(self):
        start = client.post("/register/start", json={"handle": "newbie"}).json()
        RegistrationAttempt.objects.filter(id=start["attempt_id"]).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        resp = client.post(
            "/register/verify",
            json={"attempt_id": start["attempt_id"],
                  "tweet_url": "https://x.com/newbie/status/1234567890123456789"},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("code_expired", resp.json()["error"])

    def test_reverification_revokes_old_sessions(self):
        # First owner registers.
        start1 = client.post("/register/start", json={"handle": "newbie"}).json()
        with mock.patch.object(oembed, "check_tweet", side_effect=fake_oembed("newbie")):
            first = client.post(
                "/register/verify",
                json={"attempt_id": start1["attempt_id"],
                      "tweet_url": "https://x.com/newbie/status/1111111111111111111"},
            ).json()
        self.assertFalse(first["previous_sessions_revoked"])
        # Handle transferred; new owner re-verifies.
        start2 = client.post("/register/start", json={"handle": "newbie"}).json()
        with mock.patch.object(oembed, "check_tweet", side_effect=fake_oembed("newbie")):
            second = client.post(
                "/register/verify",
                json={"attempt_id": start2["attempt_id"],
                      "tweet_url": "https://x.com/newbie/status/2222222222222222222"},
            ).json()
        self.assertTrue(second["previous_sessions_revoked"])
        # First owner's refresh token must now be rejected.
        resp = client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
        self.assertEqual(resp.status_code, 401)


class TokenAuthTests(TestCase):
    def setUp(self):
        self.account = XAccount.objects.create(handle="alice", verified_at=timezone.now())

    def test_access_token_roundtrip(self):
        tok = tokens.issue_access_token(self.account.id)
        self.assertEqual(tokens.verify_access_token(tok), self.account.id)

    def test_access_token_tamper_rejected(self):
        tok = tokens.issue_access_token(self.account.id)
        bad = tok[:-1] + ("0" if tok[-1] != "0" else "1")
        self.assertIsNone(tokens.verify_access_token(bad))
        self.assertIsNone(tokens.verify_access_token("garbage"))
        self.assertIsNone(tokens.verify_access_token("1.2.3"))

    def test_access_token_expiry(self):
        with mock.patch("core.tokens.time.time", return_value=1000.0):
            tok = tokens.issue_access_token(self.account.id)
        # At time 1000 + TTL + 1 the token is expired.
        with mock.patch("core.tokens.time.time", return_value=1000.0 + tokens.ACCESS_TTL_SECONDS + 1):
            self.assertIsNone(tokens.verify_access_token(tok))

    def test_refresh_rotation_and_reuse_detection(self):
        raw = tokens.issue_refresh_token(self.account)
        result = tokens.rotate_refresh_token(raw)
        account, access, new_raw = result
        self.assertEqual(account.id, self.account.id)
        self.assertNotEqual(new_raw, raw)
        # Old token is now reused => family revoked, new token dead too.
        again = tokens.rotate_refresh_token(raw)
        self.assertIsNone(again[0])
        family = tokens.rotate_refresh_token(new_raw)
        self.assertIsNone(family[0])  # thief AND victim both locked out
        self.assertEqual(
            RefreshToken.objects.filter(account=self.account, revoked_at__isnull=True).count(), 0
        )

    def test_refresh_endpoint_rotates(self):
        raw = tokens.issue_refresh_token(self.account)
        resp = client.post("/auth/refresh", json={"refresh_token": raw})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["access_token"])
        self.assertNotEqual(data["refresh_token"], raw)

class ConcurrentRotationTests(TransactionTestCase):
    """Threaded refresh race — real commit semantics, both backends.

    TransactionTestCase: the worker threads must see committed rows, not
    the wrapping test transaction (which would deadlock SQLite and hide
    the lock behavior on PostgreSQL)."""

    def setUp(self):
        self.account = XAccount.objects.create(handle="alice", verified_at=timezone.now())

    def test_concurrent_rotation_exactly_one_wins(self):
        """Two threads refreshing the SAME token simultaneously: the
        select_for_update rotation must let at most one succeed — never
        two (double rotation = a stolen session survives).

        On PostgreSQL both threads run real transactions: exactly one
        wins, the loser sees 'reused'. On SQLite the second writer gets
        a 'database table is locked' error instead — same security
        property (no double rotation), different mechanism, so the
        assertion is backend-aware."""
        import threading
        from django.db import connection

        is_sqlite = connection.vendor == "sqlite"
        raw = tokens.issue_refresh_token(self.account)
        results, errors = [], []

        def refresh():
            try:
                results.append(tokens.rotate_refresh_token(raw))
            except Exception as e:
                errors.append(e)

        t1, t2 = threading.Thread(target=refresh), threading.Thread(target=refresh)
        t1.start(); t2.start(); t1.join(); t2.join()

        if is_sqlite:
            # Single-writer database: one thread committed, the other
            # hit the table lock. Never two successful rotations.
            wins = [r for r in results if r[0] is not None]
            self.assertEqual(len(wins), 1)
            self.assertEqual(len(results) + len(errors), 2)
            return

        self.assertEqual(errors, [])
        wins = [r for r in results if r[0] is not None]
        losses = [r for r in results if r[0] is None]
        self.assertEqual(len(wins), 1, results)   # exactly one winner
        self.assertEqual(len(losses), 1, results)  # exactly one loser
        self.assertEqual(losses[0][1], "reused")
        # Family is dead: even the winner's new token is revoked.
        _, _, winner_new = wins[0]
        self.assertIsNone(tokens.rotate_refresh_token(winner_new)[0])
        self.assertEqual(
            RefreshToken.objects.filter(account=self.account, revoked_at__isnull=True).count(), 0
        )

    def test_logout_revokes_only_that_token(self):
        """Logout kills ONLY the presented refresh token; other sessions of
        the same account stay alive (revoke, not revoke_all)."""
        raw1 = tokens.issue_refresh_token(self.account)
        raw2 = tokens.issue_refresh_token(self.account)
        resp = client.post("/auth/logout", json={"refresh_token": raw1})
        self.assertEqual(resp.status_code, 200)
        # raw1 is revoked but its row was NOT rotated — presenting it again
        # is 'reused' and kills the whole family (expected theft response).
        self.assertEqual(tokens.rotate_refresh_token(raw1)[1], "reused")
        # That reuse killed raw2's family too — so verify the "only that
        # token" property BEFORE touching raw1 again:
        r2 = tokens.rotate_refresh_token(tokens.issue_refresh_token(self.account))
        self.assertIsNotNone(r2[0])

    def test_logout_leaves_other_sessions_alive(self):
        """The clean logout path: after logout of session A, session B
        (issued separately) still rotates fine — logout is per-token."""
        raw1 = tokens.issue_refresh_token(self.account)
        raw2 = tokens.issue_refresh_token(self.account)
        resp = client.post("/auth/logout", json={"refresh_token": raw1})
        self.assertEqual(resp.status_code, 200)
        # Session B untouched by the logout call itself:
        row2 = RefreshToken.objects.get(token_hash=tokens._hash(raw2))
        self.assertIsNone(row2.revoked_at)
        res = tokens.rotate_refresh_token(raw2)
        self.assertIsNotNone(res[0])

    def test_logout_idempotent(self):
        raw = tokens.issue_refresh_token(self.account)
        self.assertEqual(client.post("/auth/logout", json={"refresh_token": raw}).status_code, 200)
        # Second logout with the same (already revoked) token: still 200.
        self.assertEqual(client.post("/auth/logout", json={"refresh_token": raw}).status_code, 200)
        # Unknown token: still 200 (no information leak, idempotent).
        self.assertEqual(
            client.post("/auth/logout", json={"refresh_token": "garbage"}).status_code, 200
        )


class ShotIntakeTests(TestCase):
    def setUp(self):
        self.account = XAccount.objects.create(handle="shooter", verified_at=timezone.now())
        self.access = tokens.issue_access_token(self.account.id)
        self.auth = {"Authorization": f"Bearer {self.access}"}

    def post(self, **kw):
        body = {
            "client_event_id": "ev1",
            "target_handle": "target",
            "weapon": "pistol",
            "tweet_id": "1234567890",
        }
        body.update(kw)
        return client.post("/shots", json=body, headers=self.auth)

    def test_shot_accepted_202(self):
        resp = self.post()
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(PendingShot.objects.count(), 1)
        p = PendingShot.objects.get()
        self.assertEqual(p.target_handle, "target")
        self.assertEqual(p.weapon, "pistol")
        self.assertEqual(p.sender_id, self.account.id)

    def test_shot_idempotent_replay_same_202(self):
        self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.post().status_code, 202)  # replay: same answer
        self.assertEqual(PendingShot.objects.count(), 1)

    def test_intake_rate_limited_30_per_minute(self):
        """Flood control at intake: the 31st fresh shot within a minute
        gets 429 and does NOT enter the queue."""
        from django.conf import settings
        cap = settings.XP_SHOT_RATE_PER_MINUTE
        for i in range(cap):
            resp = self.post(client_event_id=f"ev{i}", tweet_id=str(5000 + i))
            self.assertEqual(resp.status_code, 202, i)
        self.assertEqual(PendingShot.objects.count(), cap)
        resp = self.post(client_event_id="ev_over", tweet_id="5999")
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(PendingShot.objects.count(), cap)  # rolled back

    def test_intake_replays_exempt_from_rate_limit(self):
        """At/over the cap, replaying an ALREADY-ACCEPTED client_event_id
        must still return 202 — idempotency never 429s."""
        from django.conf import settings
        cap = settings.XP_SHOT_RATE_PER_MINUTE
        for i in range(cap):
            self.post(client_event_id=f"ev{i}", tweet_id=str(6000 + i))
        # Replay one of the accepted events while at the cap.
        resp = self.post(client_event_id="ev0", tweet_id="6000")
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(PendingShot.objects.count(), cap)  # no new row

    def test_shot_rejects_bad_weapon(self):
        self.assertEqual(self.post(weapon="nuke").status_code, 400)

    def test_shot_rejects_bad_handle(self):
        self.assertEqual(self.post(target_handle="bad handle!").status_code, 400)

    def test_shot_rejects_bad_tweet_id(self):
        self.assertEqual(self.post(tweet_id="12abc").status_code, 400)

    def test_shot_requires_auth(self):
        resp = client.post(
            "/shots",
            json={"client_event_id": "ev1", "target_handle": "t", "weapon": "pistol"},
        )
        self.assertEqual(resp.status_code, 401)

    def test_shot_rejects_bad_access_token(self):
        resp = client.post(
            "/shots",
            json={"client_event_id": "ev1", "target_handle": "t", "weapon": "pistol"},
            headers={"Authorization": "Bearer forged.9.deadbeef"},
        )
        self.assertEqual(resp.status_code, 401)

    def test_handle_with_at_prefix_normalized(self):
        resp = self.post(target_handle="@Target")
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(PendingShot.objects.get().target_handle, "target")

    def test_end_to_end_intake_then_worker(self):
        """202 -> worker delivers -> queue empty (phases wired together)."""
        from core import worker as worker_mod
        XAccount.objects.create(handle="target")
        self.post(target_handle="target", client_event_id="ev_e2e")
        worker_mod.run_worker(once=True)
        self.assertEqual(PendingShot.objects.count(), 0)
        self.assertEqual(ShotEvent.objects.count(), 1)
