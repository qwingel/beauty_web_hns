import io
import os
from datetime import timedelta
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from .archives import load_validator
from .models import Archive, Player, Segment, Server, SessionComment
from community.ban_access import BanAccess

from .worker import Worker


class WebTests(TransactionTestCase):
    def setUp(self):
        scratch = Path.home() / ".codex/scratchpad"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        tools = os.getenv("AC_PRODUCER_TOOLS", str(Path(__file__).resolve().parents[2] / "beauty-server/tools"))
        self.validator = load_validator(tools)
        spool = self.root / "spool"
        spool.mkdir()
        data = [{"t": "archive", "schema": 1, "started": 1700000000, "nonce": 123, "map": "hns_test"},
                {"t": "start", "s": 1, "steamid": "STEAM_0:1:123", "name": "<script>nick</script>", "at": 1700000000},
                {"t": "gstrafe", "s": 1, "c": 16, "fog": 2, "ideal": 0},
                {"t": "bhop", "s": 1, "c": 17, "anchor": 16, "fog": 0, "ideal": 1}]
        for kind in (0, 1):
            first, last = (1, 31) if kind == 0 else (14, 18)
            data.append({"t": "window", "s": 1, "w": 32 + kind, "kind": kind, "first": first, "last": last})
            for command in range(first, last + 1):
                values = [command] + [0] * (len(self.validator.COMMAND_FIELDS) - 1)
                values[2] = {14: 2, 15: 4}.get(command, 6)
                values[13] = 250.25
                data.append({"t": "cmd", "s": 1, "w": 32 + kind, "v": values})
            data.append({"t": "stats", "s": 1, "kind": kind, "scope": 1,
                         "v": [0] * len((self.validator.BHOP_FIELDS, self.validator.GSTRAFE_FIELDS)[kind])})
        data.extend([{"t": "decision", "s": 1, "c": 16, "kind": 0, "phase": 2, "reason": 3, "detect": 1},
                     {"t": "end", "s": 1, "at": 1700000100,
                      "knifebot": {"attempts": 4, "hits": 3, "distance_sum": 90, "distance_max": 35,
                                   "timed_hits": 2, "reaction_sum_ms": 20, "fast_hits": 1, "fast_ms": 15},
                      "strafe_helper": {"aligned": {"pairs": 4, "same_cmd": 2, "delay_sum_ms": -12,
                                                    "abs_delay_sum_ms": 20},
                                        "opposed": {"pairs": 0, "same_cmd": 0, "delay_sum_ms": 0,
                                                    "abs_delay_sum_ms": 0}}},
                     {"t": "archive_end"}])
        (spool / "sample.ready").write_bytes(b"".join(self.validator.encode({"q": i, "data": row}) + b"\n"
                                                     for i, row in enumerate(data, 1)))
        server = Server.objects.create(name="Test server")
        Worker(self.validator, server.id, spool, self.root / "archives").run_once()
        self.segment = Segment.objects.get()
        self.player = self.segment.player
        self.user = get_user_model().objects.create_user(
            username="reviewer", password="example-password", steam_id="76561197960265975",
        )
        access = patch("community.ban_access.lookup_access", side_effect=lambda user: (
            BanAccess(1, "админ") if getattr(user, "steam_id", None) else None
        ))
        access.start()
        self.addCleanup(access.stop)
        self.urls = [reverse("anticheat:index"), reverse("anticheat:player", args=[self.player.id]),
                     reverse("anticheat:segment", args=[self.segment.id]), reverse("anticheat:windows", args=[self.segment.id]),
                     reverse("anticheat:match", args=[1042]), reverse("anticheat:segment", args=[self.segment.id]) + "?tab=patterns",
                     reverse("anticheat:window", args=[self.segment.id, 32])]

    def test_anonymous_cannot_read_any_private_page(self):
        for url in self.urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.url.startswith("/anticheat/login/"))

    def test_input_statistics_use_totals_from_processed_journal(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("anticheat:segment", args=[self.segment.id]))
        self.assertContains(response, "Knifebot")
        self.assertContains(response, "Strafe Helper")
        stats = response.context["input_stats"]
        self.assertEqual(stats["knife"]["accuracy"], 75)
        self.assertEqual(stats["knife"]["distance_avg"], 30)
        self.assertEqual(stats["knife"]["reaction_avg"], 10)
        self.assertEqual(stats["strafe"][0]["same_percent"], 50)
        self.assertEqual(stats["strafe"][0]["delay_avg"], -3)
        self.assertEqual(stats["strafe"][0]["abs_delay_avg"], 5)
        self.assertIsNone(stats["strafe"][1]["delay_avg"])

    def test_legacy_session_has_no_input_statistics(self):
        self.segment.metadata["end"] = {"at": 1700000100}
        self.segment.save(update_fields=["metadata"])
        self.client.force_login(self.user)
        response = self.client.get(reverse("anticheat:segment", args=[self.segment.id]))
        self.assertContains(response, "Удары ножом не записаны.")
        self.assertContains(response, "Пары нажатий и поворотов не записаны.")

    def test_users_without_beauty_bans_access_are_forbidden(self):
        other = get_user_model().objects.create_user(username="other", is_staff=True)
        self.client.force_login(other)
        for url in self.urls:
            self.assertEqual(self.client.get(url).status_code, 403)
        self.user.steam_id = None
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.urls[0]).status_code, 403)

    def test_all_pages_render_and_are_not_cacheable(self):
        self.client.force_login(self.user)
        match = {
            "id": 1042, "map": self.segment.journal.map_name, "mode": "Skill",
            "started_at": self.segment.started_at, "ended_at": self.segment.ended_at,
            "participants": [{"name": self.segment.name, "steamid": self.player.steamid}],
        }
        with patch("anticheat.views.match_by_id", return_value=match):
            for url in self.urls:
                with self.subTest(url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("no-store", response["Cache-Control"])
                    self.assertNotContains(response, "<script>nick</script>")

    def test_search_by_steamid_and_name(self):
        self.client.force_login(self.user)
        for query in ("STEAM_0:1:123", "nick"):
            self.assertContains(self.client.get(self.urls[0], {"q": query}), "STEAM_0:1:123")
        self.assertContains(self.client.get(self.urls[0], {"q": "unknown"}), "Ничего не найдено")

    def test_search_by_linked_profile_nickname(self):
        self.client.force_login(self.user)
        self.addCleanup(cache.delete, f"steam-profile:{self.user.steam_id}")
        avatar_url = "https://avatars.steamstatic.com/player.jpg"
        with patch("accounts.steam_profile.fetch_steam_profile", return_value={"nickname": "Rizza", "avatar_url": avatar_url}):
            call_command("refresh_steam_nicknames", stdout=io.StringIO())
        for query in ("rIZZA", "izz", "nick"):
            with self.subTest(query=query):
                response = self.client.get(self.urls[0], {"q": query})
                self.assertContains(response, f'<img class="avatar" src="{avatar_url}" alt="" referrerpolicy="no-referrer">', html=True)
                player, = response.context["players"]
                self.assertEqual(player.id, self.player.id)
                self.assertEqual(player.card["name"], "Rizza")

    def test_historical_nickname_search_keeps_full_connection_count(self):
        from uuid import uuid4
        Segment.objects.create(id=uuid4(), journal=self.segment.journal, segment_number=2, player=self.player,
                               name="Other nickname", started_at=self.segment.started_at + timedelta(seconds=1), metadata={})
        self.client.force_login(self.user)
        response = self.client.get(self.urls[0], {"q": "<script>nick"})
        self.assertEqual(response.context["players"][0].connections, 2)

    def test_exact_latest_nickname_takes_priority_over_an_old_alias(self):
        from uuid import uuid4

        other = Player.objects.create(id=uuid4(), steamid="STEAM_0:1:456")
        later = self.segment.started_at + timedelta(seconds=1)
        for number, player, name in ((2, self.player, "shiver"), (3, other, self.segment.name)):
            Segment.objects.create(
                id=uuid4(), journal=self.segment.journal, segment_number=number, player=player,
                name=name, started_at=later, metadata={},
            )
        self.client.force_login(self.user)
        response = self.client.get(self.urls[0], {"q": self.segment.name})
        self.assertEqual([result.id for result in response.context["players"]], [other.id])

    def test_partial_window_and_recorded_buttons_are_visible(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("anticheat:window", args=[self.segment.id, 33]))
        self.assertContains(response, "Неполное окно")
        self.assertContains(response, "JUMP + DUCK")
        self.assertEqual(len(response.context["commands"]), 5)
        self.assertEqual(response.context["commands"][2]["offset"], 0)
        self.assertEqual(response.context["commands"][0]["speed"], 250.25)

    def test_window_filters_and_invalid_selection(self):
        self.client.force_login(self.user)
        response = self.client.get(self.urls[3], {"kind": "1"})
        self.assertEqual(len(response.context["windows"]), 1)
        self.assertEqual(response.context["windows"][0]["kind"], 1)
        self.assertEqual(self.client.get(reverse("anticheat:window", args=[self.segment.id, 999])).status_code, 404)
        self.assertEqual(self.client.get(self.urls[3], {"kind": "invalid"}).status_code, 404)

    def test_session_statistics_split_detectors_and_use_archive_outcomes(self):
        summary = self.segment.summaries.get(kind=0)
        summary.counters.update(bhops=1, ideal=1, ideal_streak_max=1, ideal_distrib=1, jumpcmd_all=2, fast_scroll=0)
        summary.save(update_fields=["counters"])
        self.client.force_login(self.user)
        response = self.client.get(self.urls[2])
        self.assertContains(response, "Avg Scrolls")
        self.assertContains(response, "FOG2")
        bhop = response.context["summary"]
        response = self.client.get(self.urls[2], {"stats": "gstrafe", "match": "1042", "detected": "1"})
        self.assertNotContains(response, "Avg Scrolls")
        self.assertContains(response, 'stats=bhop&amp;match=1042&amp;detected=1')
        gstrafe = response.context["summary"]
        fragment = self.client.get(self.urls[2], {"stats": "gstrafe"}, headers={"X-Session-Statistics": "fragment"})
        self.assertContains(fragment, 'aria-label="Статистика Gstrafe"')
        self.assertNotContains(fragment, 'id="session-comments"')
        self.assertIn("no-store", fragment["Cache-Control"])
        self.assertEqual((bhop["kind"], gstrafe["kind"]), ("Bhop", "Gstrafe"))
        bhop_rows = {row["label"]: row for row in bhop["rows"]}
        gstrafe_rows = {row["label"]: row for row in gstrafe["rows"]}
        self.assertEqual(bhop_rows["Total"]["extra"], (100, 2, 0))
        self.assertEqual(bhop_rows["Ideal"]["streak"], 1)
        self.assertEqual(gstrafe_rows["Fail"]["count"], 1)
        self.assertEqual(gstrafe_rows["FOG2"]["ideal"], 0)

    def test_patterns_render_inline_and_keep_missing_commands_visible(self):
        self.client.force_login(self.user)
        response = self.client.get(self.urls[2], {"tab": "patterns"})
        self.assertContains(response, "cell-anchor")
        self.assertContains(response, "cell-missing")
        bhop, gstrafe = response.context["patterns"]
        self.assertEqual(len(gstrafe["cells"]), 31)
        self.assertEqual([cell["state"] for cell in bhop["cells"][13:15]], ["command", "idle"])
        self.assertEqual([cell["state"] for cell in gstrafe["cells"][13:15]], ["idle", "command"])
        self.assertEqual(bhop["cells"][15], {"offset": 0, "state": "perfect", "fog": 0})
        self.assertEqual(gstrafe["cells"][15], {"offset": 0, "state": "fail", "fog": 2})

    def test_comment_write_requires_permission_and_csrf(self):
        url = self.urls[2]
        self.client.force_login(get_user_model().objects.create_user(username="other"))
        self.assertEqual(self.client.post(url, {"body": "Not allowed"}).status_code, 403)
        strict_client = Client(enforce_csrf_checks=True)
        strict_client.force_login(self.user)
        self.assertEqual(strict_client.post(url, {"body": "Missing token"}).status_code, 403)
        self.assertFalse(SessionComment.objects.exists())

    def test_comment_write_persists_author_and_escapes_body(self):
        self.client.force_login(self.user)
        url = self.urls[2] + "?tab=patterns&match=1042"
        self.assertEqual(self.client.post(url, {"body": "  "}).status_code, 400)
        self.assertEqual(self.client.post(url, {"body": "x" * 2001}).status_code, 400)
        response = self.client.post(url, {"body": "  <script>comment</script>  "})
        self.assertRedirects(response, url + "#session-comments")
        comment = SessionComment.objects.get()
        self.assertEqual((comment.segment_id, comment.author_id, comment.body),
                         (self.segment.id, self.user.id, "<script>comment</script>"))
        response = self.client.get(url)
        self.assertContains(response, "&lt;script&gt;comment&lt;/script&gt;")
        self.assertContains(response, self.user.username)

    def test_match_sessions_require_steamid_server_map_and_time(self):
        from uuid import uuid4

        self.client.force_login(self.user)
        match = {
            "id": 1042, "map": self.segment.journal.map_name, "mode": "Skill",
            "started_at": self.segment.started_at + timedelta(seconds=1), "ended_at": self.segment.ended_at,
            "participants": [{"name": "Same player with a different nickname", "steamid": self.player.steamid}],
        }
        unrelated = Segment.objects.create(
            id=uuid4(), journal=self.segment.journal, segment_number=2, name=self.segment.name,
            steamid="STEAM_0:1:456", started_at=self.segment.started_at,
            ended_at=self.segment.ended_at, metadata={},
        )
        old = Segment.objects.create(
            id=uuid4(), journal=self.segment.journal, segment_number=3, steamid=self.player.steamid,
            started_at=self.segment.started_at - timedelta(minutes=10), ended_at=self.segment.started_at, metadata={},
        )
        with patch("anticheat.views.match_by_id", return_value=match):
            with override_settings(AC_MATCH_SERVER_ID=str(self.segment.journal.server_id)):
                response = self.client.get(reverse("anticheat:match", args=[1042]))
                self.assertContains(response, self.urls[2] + "?match=1042")
                self.assertNotContains(response, str(unrelated.id))
                self.assertNotContains(response, str(old.id))
                with patch.dict(match, map="other_map"):
                    self.assertNotContains(self.client.get(reverse("anticheat:match", args=[1042])), self.urls[2])
            with override_settings(AC_MATCH_SERVER_ID=str(uuid4())):
                self.assertNotContains(self.client.get(reverse("anticheat:match", args=[1042])), self.urls[2])

    def test_latest_detection_only_shows_an_unambiguous_match(self):
        self.client.force_login(self.user)
        with override_settings(AC_MATCH_SERVER_ID=str(self.segment.journal.server_id), AC_MATCH_DATABASE_URL="mysql://localhost/stats"):
            with patch("anticheat.views.history", return_value=([], None, None)), patch("anticheat.match_history.stats_cursor") as source:
                cursor = source.return_value.__enter__.return_value
                cursor.fetchall.return_value = [{"id": 1042}]
                response = self.client.get(self.urls[0])
                self.assertContains(response, 'detected=1&amp;match=1042')
                self.assertContains(response, 'class="avatar"')
                self.assertEqual(cursor.execute.call_args.args[1][0], self.player.steamid)
                cursor.fetchall.return_value = [{"id": 1042}, {"id": 1043}]
                self.assertContains(self.client.get(self.urls[0]), "Матч —")

    def test_corrupt_archive_is_rejected_without_exposing_path(self):
        self.client.force_login(self.user)
        path = Path(self.segment.archive.local_path)
        path.write_bytes(b"corrupt")
        with self.assertLogs("anticheat.views", level="ERROR"):
            response = self.client.get(self.urls[3])
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, str(path), status_code=503)

    def test_verified_s3_fallback_when_local_file_is_missing(self):
        import boto3
        from moto import mock_aws
        from .storage import S3Storage
        from .uploader import Uploader

        self.client.force_login(self.user)
        with mock_aws():
            client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
            client.create_bucket(Bucket="web-test")
            storage = S3Storage(client, "web-test")
            Uploader(storage).run_once()
            Path(self.segment.archive.local_path).unlink()
            with patch("anticheat.viewer.S3Storage.from_settings", return_value=storage):
                self.assertEqual(self.client.get(self.urls[-1]).status_code, 200)

    def test_login_redirect_cannot_leave_site_and_logout_requires_post(self):
        response = self.client.post(reverse("login"), {"username": "reviewer", "password": "example-password", "next": "https://example.com"})
        self.assertRedirects(response, self.urls[0])
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        self.assertEqual(self.client.post(reverse("logout")).status_code, 302)

    def test_viewer_limit_is_enforced(self):
        self.client.force_login(self.user)
        with override_settings(AC_VIEWER_MAX_ARCHIVE_BYTES=1), self.assertLogs("anticheat.views", level="ERROR"):
            self.assertEqual(self.client.get(self.urls[3]).status_code, 503)
