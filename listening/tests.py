from datetime import datetime, timedelta, timezone as datetime_timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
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
from spotify_auth.services import SpotifyAPIError
from .models import Album, Artist, ListeningHistory, Playlist, SavedTrack, Track
from .services import upsert_artist, upsert_track
from .services import sync_playlists, sync_recent, sync_saved_tracks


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

    def test_api_rejects_invalid_dates(self):
        api = APIClient()
        api.force_authenticate(self.user)
        for path, field in [
            ("analytics/monthly/?month=13", "month"), ("analytics/monthly/?month=0", "month"),
            ("analytics/monthly/?year=abc", "year"), ("analytics/yearly/?year=0", "year"),
            ("analytics/summary/?start=2026-02-30", "start"), ("analytics/summary/?end=soon", "end"),
            ("recently-played/?start=2026-02-30", "start"),
        ]:
            with self.subTest(path=path):
                response = api.get(f"/api/{path}")
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())
        for path in ["analytics/monthly/?year=2026&month=12", "analytics/yearly/", "analytics/summary/?start=&end=2026-12-31"]:
            with self.subTest(path=path):
                self.assertEqual(api.get(f"/api/{path}").status_code, 200)

    def test_different_songs_with_the_same_name_are_counted_separately(self):
        for number in (1, 2):
            track = upsert_track(spotify_track(f"track-{number}"))
            for minute in range(number):
                ListeningHistory.objects.create(spotify_account=self.account, track=track, played_at=timezone.now() - timedelta(minutes=minute))
        data = summary(self.account)
        self.assertEqual([row["count"] for row in data["top_tracks"]], [2, 1])
        self.assertEqual(data["most_played_track"]["count"], 2)

    def test_dashboard_peak_hour(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/dashboard/"), "<b>—</b><small>my peak hour</small>")
        cache.clear()
        midnight = datetime(2026, 5, 5, 0, 10, tzinfo=datetime_timezone.utc)
        ListeningHistory.objects.create(spotify_account=self.account, track=upsert_track(spotify_track()), played_at=midnight)
        with timezone.override("UTC"):
            self.assertContains(self.client.get("/dashboard/"), "<b>0:00</b><small>my peak hour</small>")

    def test_playlist_sync_accepts_missing_description(self):
        page = {"items": [{"id": "p", "name": "Mix", "description": None}], "next": None}
        with patch("listening.services.SpotifyAPIService.get_user_playlists", return_value=page):
            self.assertEqual(sync_playlists(self.account), 1)
        self.assertEqual(Playlist.objects.get().description, "")

    def test_saved_sync_skips_unavailable_and_removes_unsaved_tracks(self):
        def item(track):
            return {"track": track, "added_at": "2026-01-01T00:00:00Z"}

        other = SpotifyAccount.objects.create(
            user=get_user_model().objects.create_user("other"), spotify_user_id="other",
            access_token="x", token_expiry=timezone.now(),
        )
        SavedTrack.objects.create(spotify_account=other, track=upsert_track(spotify_track("track-2")), added_at=timezone.now())
        pages = [
            {"items": [item(spotify_track("track-1")), item(None)], "next": "more"},
            {"items": [item(spotify_track("track-2"))], "next": None},
        ]
        mine = SavedTrack.objects.filter(spotify_account=self.account)
        with patch("listening.services.SpotifyAPIService.get_saved_tracks") as get:
            get.side_effect = pages
            self.assertEqual(sync_saved_tracks(self.account), 2)
            get.side_effect = [pages[0], SpotifyAPIError("page two failed")]
            with self.assertRaises(SpotifyAPIError):
                sync_saved_tracks(self.account)
            self.assertEqual(mine.count(), 2)
            get.side_effect = [{"items": [item(spotify_track("track-1"))], "next": None}]
            sync_saved_tracks(self.account)
        self.assertEqual(mine.get().track.spotify_track_id, "track-1")
        self.assertEqual(SavedTrack.objects.filter(spotify_account=other).count(), 1)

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
