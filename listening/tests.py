from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.core.management import call_command
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from analytics.services import summary
from spotify_auth.models import SpotifyAccount
from .models import Album, Artist, ListeningHistory, Track
from .services import upsert_artist, upsert_track
from .services import sync_recent


def spotify_track(track_id="track-1"):
    return {
        "id": track_id, "name": "A Track", "duration_ms": 180000, "explicit": False,
        "popularity": 50, "external_urls": {"spotify": "https://example.com/track"},
        "artists": [{"id": "artist-1", "name": "An Artist", "external_urls": {}}],
        "album": {"id": "album-1", "name": "An Album", "images": [], "external_urls": {}},
    }


class DataTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("one")
        self.account = SpotifyAccount.objects.create(
            user=self.user, spotify_user_id="one", access_token="x",
            token_expiry=timezone.now() + timedelta(hours=1),
        )

    def test_track_creation_and_duplicate_history_protection(self):
        track = upsert_track(spotify_track())
        self.assertEqual(track.artists.get().name, "An Artist")
        played_at = timezone.now()
        ListeningHistory.objects.create(spotify_account=self.account, track=track, played_at=played_at)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ListeningHistory.objects.create(spotify_account=self.account, track=track, played_at=played_at)

    def test_partial_artist_payload_preserves_photo(self):
        artist = upsert_artist({"id": "artist", "name": "Artist", "images": [{"url": "https://example.com/photo.jpg"}]})
        upsert_artist({"id": "artist", "name": "Artist"})
        artist.refresh_from_db()
        self.assertEqual(artist.image_url, "https://example.com/photo.jpg")

    def test_analytics_summary(self):
        track = upsert_track(spotify_track())
        ListeningHistory.objects.create(spotify_account=self.account, track=track, played_at=timezone.now())
        data = summary(self.account)
        self.assertEqual(data["estimated_minutes"], 3)
        self.assertEqual(data["most_played_track"]["track__name"], "A Track")

    def test_analytics_summary_is_cached_and_invalidated(self):
        from analytics.services import invalidate_analytics
        from unittest.mock import patch

        with patch("analytics.services.calculate_summary", wraps=__import__("analytics.services", fromlist=["calculate_summary"]).calculate_summary) as calculate:
            summary(self.account)
            summary(self.account)
            self.assertEqual(calculate.call_count, 1)
            invalidate_analytics(self.account.pk)
            summary(self.account)
            self.assertEqual(calculate.call_count, 2)

    def test_api_requires_auth_and_isolates_users(self):
        other = get_user_model().objects.create_user("other")
        other_account = SpotifyAccount.objects.create(
            user=other, spotify_user_id="other", access_token="x",
            token_expiry=timezone.now() + timedelta(hours=1),
        )
        ListeningHistory.objects.create(spotify_account=other_account, track=upsert_track(spotify_track()), played_at=timezone.now())
        api = APIClient()
        self.assertIn(api.get("/api/recently-played/").status_code, (401, 403))
        api.force_authenticate(self.user)
        self.assertEqual(api.get("/api/recently-played/").json(), [])

    def test_dashboard_without_spotify_account_redirects_home(self):
        user = get_user_model().objects.create_user("unconnected")
        self.client.force_login(user)
        self.assertRedirects(self.client.get("/dashboard/"), "/")

    def test_recent_sync_skips_unavailable_tracks(self):
        from unittest.mock import patch

        with patch("listening.services.SpotifyAPIService.get_recently_played", return_value={"items": [{"track": None}], "cursors": None, "next": None}):
            self.assertEqual(sync_recent(self.account), 0)

    def test_extended_history_import_is_idempotent(self):
        rows = [{
            "ts": "2020-01-02T03:04:05Z", "ms_played": 123000,
            "master_metadata_track_name": "Old Song",
            "master_metadata_album_artist_name": "Old Artist",
            "master_metadata_album_album_name": "Old Album",
            "spotify_track_uri": "spotify:track:old-track",
        }]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "history.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr("Spotify Extended Streaming History/Streaming_History_Audio_2020.json", json.dumps(rows))
            call_command("import_spotify_history", path, account_id=self.account.pk)
            call_command("import_spotify_history", path, account_id=self.account.pk)
        play = ListeningHistory.objects.get(track__spotify_track_id="old-track")
        self.assertEqual(play.ms_played, 123000)
