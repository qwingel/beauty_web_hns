import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .mix_monitor import MAX_SAMPLE_AGE
from .models import MixMonitorSnapshot


@override_settings(MIX_MONITOR_TOKEN="test-monitor", AC_MATCH_DATABASE_URL="")
class MixMonitorTests(TestCase):
    def setUp(self):
        self.sample = {
            "sampled_at": int(timezone.now().timestamp()),
            "map": "rayish_brick-world",
            "online": 3,
            "max_players": 32,
            "mode": "match",
            "style": "skill",
            "draft": "none",
            "match_state": "live",
            "spectators": [{"name": "Watcher", "steam_id": "STEAM_0:1:567"}],
            "match": {
                "started_at": int(timezone.now().timestamp()) - 60,
                "rules": "mr",
                "teams": [
                    {
                        "name": "team_Egor",
                        "side": "tt",
                        "captain": {"name": "Egor", "steam_id": "STEAM_0:1:123"},
                        "tt_seconds": 83.5,
                        "tt_rounds": 2,
                        "players": [{"name": "Egor", "steam_id": "STEAM_0:1:123", "status": "left"}],
                    },
                    {"name": "Team B", "side": "ct", "captain": None, "tt_seconds": 0, "tt_rounds": 0, "players": []},
                ],
            },
        }

    def post_snapshot(self, sample, authorization="Bearer test-monitor"):
        return self.client.post(
            reverse("mix-monitor"), json.dumps(sample), content_type="application/json",
            headers={"Authorization": authorization},
        )

    def test_private_ingest_public_views_and_idle_reset(self):
        self.assertEqual(self.post_snapshot(self.sample, "Bearer wrong").status_code, 401)
        self.assertFalse(MixMonitorSnapshot.objects.exists())
        self.assertEqual(self.post_snapshot(self.sample).status_code, 204)
        url = reverse("current-match")
        for page in ("home", "matches"):
            page_response = self.client.get(reverse(page))
            self.assertContains(page_response, f'href="{url}"')
            self.assertContains(page_response, "community/rayish_brick-world.jpg")
        home = self.client.get(reverse("home"))
        self.assertContains(
            home, '<meter id="server-occupancy" min="0" max="32" value="3" style="--occupancy-angle: 11"></meter>',
            html=True,
        )
        detail = self.client.get(url)
        self.assertContains(detail, "community/rayish_brick-world.jpg")
        for value in ("team_Egor", "Team B", "01:24", "Капитан", "Вышел", "Watcher"):
            self.assertContains(detail, value)
        self.assertIn("no-store", detail.headers["Cache-Control"])

        idle = {**self.sample, "match_state": "none", "match": None, "mode": "public"}
        self.assertEqual(self.post_snapshot(idle).status_code, 204)
        self.assertEqual(self.post_snapshot({**self.sample, "sampled_at": idle["sampled_at"] - 1}).status_code, 204)
        fragment = self.client.get(url, {"fragment": "1"})
        self.assertContains(fragment, "Микс не идёт")
        self.assertNotContains(fragment, "team_Egor")
        self.assertNotContains(fragment, "<html")
        self.assertNotContains(self.client.get(reverse("home")), f'href="{url}"')

    def test_stale_and_malformed_snapshots(self):
        self.assertEqual(self.post_snapshot({**self.sample, "match": None}).status_code, 400)
        self.assertEqual(self.post_snapshot({**self.sample, "sampled_at": self.sample["sampled_at"] + 3600}).status_code, 400)
        self.assertFalse(MixMonitorSnapshot.objects.exists())

        self.sample["sampled_at"] -= MAX_SAMPLE_AGE + 1
        self.sample["match"]["started_at"] = None
        self.sample.pop("spectators")
        self.assertEqual(self.post_snapshot(self.sample).status_code, 204)
        self.assertContains(self.client.get(reverse("current-match")), "Нет свежих данных")
        home = self.client.get(reverse("home"))
        self.assertNotContains(home, 'href="/matches/current/"')
        self.assertNotContains(home, 'id="server-occupancy"')

    @override_settings(AC_MATCH_DATABASE_URL="mysql://test/matches")
    def test_uses_site_profile_live_and_preserves_completed_result(self):
        steam64 = "76561197960265975"
        get_user_model().objects.create_user(username="egor", steam_id=steam64)
        avatar = "https://avatars.steamstatic.com/egor.jpg"
        profile = {"nickname": "Site Egor", "avatar_url": avatar}
        stats = {"player": {"steamid": "STEAM_1:1:123", "name": "Game Egor", "profile_id": steam64}}
        roster_player = {**stats["player"], "tt": "01:24", "captain": True, "pts": None, "stabs": 4}
        match = {
            "id": 21, "map": self.sample["map"], "mode": "Skill", "duration": "02:30",
            "date": timezone.localdate(), "time": "01:15", "winner": "Egor", "mvp": roster_player,
            "teams": [
                {"captain": "Egor", "won": True, "score": "01:24", "roster": [roster_player]},
                {"captain": "B", "won": False, "score": "00:00", "roster": []},
            ],
        }
        url = reverse("current-match")
        profile_url = reverse("player-profile", args=[steam64])
        self.addCleanup(cache.delete, "mix-monitor:finished-match")
        cache.delete("mix-monitor:finished-match")
        with (
            patch("community.player_profiles.get_steam_profile", return_value=profile),
            patch("community.views.player_stats", return_value=stats),
            patch("community.mix_monitor.match_details", return_value=match) as details,
        ):
            self.assertEqual(self.post_snapshot(self.sample).status_code, 204)
            live = self.client.get(url)
            self.assertContains(live, "Site Egor")
            self.assertContains(live, avatar)
            self.assertContains(live, profile_url)
            details.assert_not_called()

            self.assertEqual(self.post_snapshot({**self.sample, "match_state": "none", "match": None}).status_code, 204)
            completed = self.client.get(url, {"fragment": "1"})
            for value in ("Завершён", "Составы и статистика", "Site Egor", avatar, reverse("match", args=[21])):
                self.assertContains(completed, value)
            with patch("community.views.match_details", return_value=match):
                historical = self.client.get(reverse("match", args=[21]))
            self.assertContains(historical, avatar)
            public_profile = self.client.get(profile_url)
            self.assertContains(public_profile, "Site Egor")
            self.assertContains(public_profile, avatar)
            self.assertNotContains(public_profile, "Game Egor")

    def test_registered_player_without_match_history_has_profile(self):
        steam64 = "76561197960265975"
        get_user_model().objects.create_user(username="egor", steam_id=steam64)
        with (
            patch("community.player_profiles.get_steam_profile", return_value={"nickname": "Site Egor"}),
            patch("community.views.player_stats", return_value={}),
        ):
            self.assertContains(self.client.get(reverse("player-profile", args=[steam64])), "Site Egor")

    def test_server_only_profile_shows_join_names_and_playtime(self):
        cursor = MagicMock()
        cursor.__enter__.return_value.fetchall.return_value = [{
            "player_steamid": "STEAM_0:1:123", "player_first_name": "First Nick",
            "player_last_name": "Disconnect Nick", "player_last_join_name": "Join Nick",
            "player_first_join_at": 1700000000, "player_last_join_at": 1700003600, "online": 366300,
        }]
        with (
            patch("community.player_profiles.stats_cursor", return_value=cursor),
            patch("community.views.player_stats", return_value={}),
        ):
            response = self.client.get(reverse("player-profile", args=["76561197960265975"]))
        self.assertContains(response, "First Nick")
        self.assertContains(response, "Disconnect Nick")
        self.assertNotContains(response, "Join Nick")
        self.assertContains(response, "15.11.2023 01:13")
        self.assertContains(response, "15.11.2023 02:13")
        self.assertContains(response, "101 ч 45 мин")
        query_params = cursor.__enter__.return_value.execute.call_args.args[1]
        self.assertIn("STEAM_0:1:123", query_params[0])

    def test_legacy_player_keeps_recorded_names_without_dates(self):
        cursor = MagicMock()
        cursor.__enter__.return_value.fetchall.return_value = [{
            "player_steamid": "STEAM_0:1:123", "player_first_name": "First Nick",
            "player_last_name": "Last Nick", "online": 0,
        }]
        with (
            patch("community.player_profiles.stats_cursor", return_value=cursor),
            patch("community.views.player_stats", return_value={}),
        ):
            response = self.client.get(reverse("player-profile", args=["76561197960265975"]))
        self.assertContains(response, "First Nick")
        self.assertContains(response, "Last Nick")
        self.assertContains(response, "Дата не записана", count=2)
        self.assertContains(response, "0 ч 0 мин")
