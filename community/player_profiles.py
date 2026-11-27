from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from django.contrib.auth import get_user_model

from accounts.steam_profile import get_steam_profile

from .ban_access import player_roles
from .match_source import MatchSourceUnavailable, stats_cursor
from .mix_stats import MOSCOW
from .steam import steam_id_variants


def server_profile(steam_id):
    variants = steam_id_variants(steam_id)
    if not variants:
        return None
    query = """
        SELECT player_steamid, player_first_name, player_last_name, online {join_fields}
        FROM beauty_player_info WHERE player_steamid IN %s
    """
    try:
        with stats_cursor() as cursor:
            cursor.execute(query.format(join_fields=", player_first_join_at, player_last_join_at"), (variants,))
            rows = cursor.fetchall()
    except MatchSourceUnavailable as error:
        if getattr(error.__cause__, "args", ())[:1] != (1054,):
            raise
        with stats_cursor() as cursor:
            cursor.execute(query.format(join_fields=""), (variants,))
            rows = cursor.fetchall()
    if not rows:
        return None

    last = max(rows, key=lambda row: (row.get("player_last_join_at") or 0, row["online"] or 0))
    first = min((row for row in rows if row.get("player_first_join_at")), default=last,
                key=lambda row: row["player_first_join_at"])
    hours, minutes = divmod(sum(row["online"] or 0 for row in rows) // 60, 60)
    first_at = first.get("player_first_join_at")
    last_at = last.get("player_last_join_at")
    return {
        "steamid": last["player_steamid"],
        "first_at": datetime.fromtimestamp(first_at, MOSCOW) if first_at else None,
        "first_name": first["player_first_name"],
        "last_at": datetime.fromtimestamp(last_at, MOSCOW) if last_at else None,
        "last_name": last["player_last_name"],
        "name": last["player_last_name"] or first["player_first_name"],
        "hours": hours,
        "minutes": minutes,
    }


def site_profiles(steam_ids):
    ids = list(get_user_model().objects.filter(
        steam_id__in=steam_ids, is_active=True,
    ).values_list("steam_id", flat=True))
    if len(ids) <= 1:
        return {steam_id: get_steam_profile(steam_id) for steam_id in ids}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(ids, pool.map(get_steam_profile, ids)))


def attach_player_profiles(players, *, linked_only=False, show_roles=False, steam_key="steamid"):
    steam_ids = [player.get(steam_key) or "" for player in players]
    variants = [steam_id_variants(steam_id) for steam_id in steam_ids]
    ids = [values[-1] if values else "" for values in variants]
    profiles = site_profiles({steam_id for steam_id in ids if steam_id})
    roles = player_roles(steam_ids) if show_roles else {}
    for player, raw_id, steam_id in zip(players, steam_ids, ids):
        profile = profiles.get(steam_id, {})
        player["profile_id"] = steam_id if not linked_only or steam_id in profiles else ""
        player["name"] = profile.get("nickname") or player["name"]
        player["avatar_url"] = profile.get("avatar_url", "")
        player["role"] = roles.get(raw_id)


def attach_result_profiles(match):
    players = [player for team in match["teams"] for player in team["roster"]]
    attach_player_profiles(players, show_roles=True)
    for team in match["teams"]:
        if captain := next((player for player in team["roster"] if player["captain"]), None):
            team["captain"] = captain["name"]
        if team["won"]:
            match["winner"] = team["captain"]
