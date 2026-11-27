import json
from datetime import datetime

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_safe

from .match_source import MatchSourceUnavailable
from .mix_stats import MOSCOW, clock_time, match_details
from .models import MixMonitorSnapshot
from .player_profiles import attach_player_profiles, attach_result_profiles

SNAPSHOT_ID = 1
MAX_BODY_BYTES = 32 * 1024
MAX_SAMPLE_AGE = 150
CLOCK_SKEW = 30
MODE_LABELS = {"training": "Тренировка", "public": "Паблик", "dm": "DM", "match": "Микс", "knife": "Ножи"}
DRAFT_LABELS = {
    "none": "", "captains_knife": "Ножевой раунд за капитанов", "pick": "Набор команд",
    "team_knife": "Ножевой раунд между командами", "map_pick": "Выбор карты",
}


def snapshot_text(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or "\x00" in value:
        raise ValueError
    value.encode("utf-8")
    return value


def snapshot_int(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError
    return value


def snapshot_choice(value, choices):
    if value not in choices:
        raise ValueError
    return value


def snapshot_player(value):
    steam_id = value.get("steam_id")
    return {
        "name": snapshot_text(value["name"]),
        "steam_id": snapshot_text(steam_id) if steam_id is not None else None,
    }


def snapshot_list(value, maximum, parse_item):
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError
    return [parse_item(item) for item in value]


def snapshot_roster_player(value):
    return {
        **snapshot_player(value),
        "status": snapshot_choice(value["status"], ("active", "left")),
    }


def snapshot_team(value):
    score = value["tt_seconds"]
    if type(score) not in (int, float) or not 0 <= score <= 2147483647:
        raise ValueError
    captain = value["captain"]
    return {
        "name": snapshot_text(value["name"]),
        "side": snapshot_choice(value["side"], ("tt", "ct")),
        "captain": snapshot_player(captain) if captain is not None else None,
        "tt_seconds": score,
        "tt_rounds": snapshot_int(value["tt_rounds"], 0, 2147483647),
        "players": snapshot_list(value["players"], 128, snapshot_roster_player),
    }


def parse_snapshot(value, now):
    sampled_at = snapshot_int(value["sampled_at"], 1, now + CLOCK_SKEW)
    max_players = snapshot_int(value["max_players"], 1, 128)
    state = snapshot_choice(value["match_state"], ("none", "live", "paused"))
    match = value["match"]
    if (match is None) != (state == "none"):
        raise ValueError
    if match is not None:
        teams = snapshot_list(match["teams"], 2, snapshot_team)
        if {team["side"] for team in teams} != {"tt", "ct"}:
            raise ValueError
        started_at = match["started_at"]
        match = {
            "started_at": snapshot_int(started_at, 1, sampled_at) if started_at is not None else None,
            "rules": snapshot_choice(match["rules"], ("mr", "wintime")),
            "teams": teams,
        }
    spectators = value.get("spectators")
    return {
        "sampled_at": sampled_at,
        "map": snapshot_text(value["map"]),
        "online": snapshot_int(value["online"], 0, max_players),
        "max_players": max_players,
        "mode": snapshot_choice(value["mode"], MODE_LABELS),
        "style": snapshot_choice(value["style"], ("skill", "boost")),
        "draft": snapshot_choice(value["draft"], DRAFT_LABELS),
        "match_state": state,
        "match": match,
        "spectators": snapshot_list(spectators, max_players, snapshot_player) if spectators is not None else None,
    }


@csrf_exempt
@require_POST
def receive_snapshot(request):
    token = settings.MIX_MONITOR_TOKEN
    scheme, _, credentials = request.headers.get("Authorization", "").partition(" ")
    if not token or scheme.lower() != "bearer" or not constant_time_compare(credentials, token):
        return JsonResponse({"error": "Unauthorized"}, status=401, headers={"WWW-Authenticate": "Bearer"})
    if request.content_type != "application/json":
        return JsonResponse({"error": "Expected application/json"}, status=415)
    try:
        body = request.read(MAX_BODY_BYTES + 1)
    except RequestDataTooBig:
        return JsonResponse({"error": "Snapshot too large"}, status=413)
    if len(body) > MAX_BODY_BYTES:
        return JsonResponse({"error": "Snapshot too large"}, status=413)
    try:
        snapshot = parse_snapshot(json.loads(body), int(timezone.now().timestamp()))
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return JsonResponse({"error": "Invalid snapshot"}, status=400)

    sampled_at = snapshot["sampled_at"]
    _, created = MixMonitorSnapshot.objects.get_or_create(
        pk=SNAPSHOT_ID, defaults={"sampled_at": sampled_at, "payload": snapshot},
    )
    if not created:
        MixMonitorSnapshot.objects.filter(pk=SNAPSHOT_ID, sampled_at__lte=sampled_at).update(
            sampled_at=sampled_at, payload=snapshot,
        )
    return HttpResponse(status=204)


def live_snapshot():
    if not settings.MIX_MONITOR_TOKEN:
        return None
    oldest = int(timezone.now().timestamp()) - MAX_SAMPLE_AGE
    snapshot = MixMonitorSnapshot.objects.filter(pk=SNAPSHOT_ID, sampled_at__gte=oldest).values_list(
        "payload", flat=True,
    ).first()
    if snapshot is None:
        return None
    snapshot["sample_time"] = datetime.fromtimestamp(snapshot["sampled_at"], MOSCOW)
    snapshot["mode_label"] = MODE_LABELS[snapshot["mode"]]
    snapshot["draft_label"] = DRAFT_LABELS[snapshot["draft"]]
    if match := snapshot["match"]:
        if match["started_at"] is not None:
            match["start_time"] = datetime.fromtimestamp(match["started_at"], MOSCOW)
        for team in match["teams"]:
            team["score"] = clock_time(team["tt_seconds"])
            captain = team["captain"]
            for player in team["players"]:
                player["is_captain"] = bool(captain and captain["steam_id"] and captain["steam_id"] == player["steam_id"])
    return snapshot


@never_cache
@require_safe
def current_match(request):
    template = "community/current_match.html"
    if request.GET.get("fragment") == "1":
        template = "community/current_match_content.html"
    server = live_snapshot()
    finished_match = None
    players = list(server["spectators"] or ()) if server else []
    if server and server["match"]:
        for team in server["match"]["teams"]:
            players.extend(team["players"])
            if team["captain"]:
                players.append(team["captain"])
    elif settings.AC_MATCH_DATABASE_URL:
        try:
            finished_match = cache.get_or_set("mix-monitor:finished-match", match_details, timeout=5)
        except MatchSourceUnavailable:
            finished_match = None
    if finished_match:
        attach_result_profiles(finished_match)
    elif players:
        attach_player_profiles(players, linked_only=True, steam_key="steam_id")
    return render(request, template, {
        "server": server,
        "finished_match": finished_match,
        "server_address": settings.GAME_SERVER_ADDRESS,
    })
