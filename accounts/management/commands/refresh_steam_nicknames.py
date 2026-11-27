from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from accounts.steam_profile import get_steam_profile


class Command(BaseCommand):
    help = "Refresh searchable Steam nicknames for linked site accounts."

    def handle(self, *args, **options):
        steam_ids = get_user_model().objects.filter(is_active=True, steam_id__isnull=False).values_list(
            "steam_id", flat=True,
        )
        refreshed = 0
        unavailable = 0
        for steam_id in steam_ids.iterator():
            if get_steam_profile(steam_id, refresh=True).get("nickname"):
                refreshed += 1
            else:
                unavailable += 1
        self.stdout.write(f"Refreshed: {refreshed}. Nickname unavailable: {unavailable}.")
