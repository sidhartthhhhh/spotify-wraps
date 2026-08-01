import json
from datetime import datetime
from hashlib import sha1
from pathlib import Path
from zipfile import ZipFile

from django.core.management.base import BaseCommand, CommandError

from listening.models import Album, Artist, ListeningHistory, Track
from spotify_auth.models import SpotifyAccount
from analytics.services import invalidate_analytics


def export_id(prefix, value):
    return f"export-{prefix}-{sha1(value.encode()).hexdigest()[:20]}"


class Command(BaseCommand):
    help = "Import Spotify Extended Streaming History from its ZIP export"

    def add_arguments(self, parser):
        parser.add_argument("zip_path", type=Path)
        parser.add_argument("--account-id", type=int)

    def handle(self, *args, **options):
        accounts = SpotifyAccount.objects.all()
        if options["account_id"]:
            accounts = accounts.filter(pk=options["account_id"])
        if accounts.count() != 1:
            raise CommandError("Pass --account-id when there is not exactly one connected account.")
        account = accounts.get()
        path = options["zip_path"]
        if not path.is_file():
            raise CommandError(f"File not found: {path}")

        before = ListeningHistory.objects.filter(spotify_account=account).count()
        artists, albums, tracks, plays = {}, {}, {}, []

        with ZipFile(path) as archive:
            files = [name for name in archive.namelist() if "Streaming_History_Audio_" in name and name.endswith(".json")]
            if not files:
                raise CommandError("No extended audio history JSON files found in the ZIP.")
            for name in files:
                for row in json.load(archive.open(name)):
                    uri, track_name = row.get("spotify_track_uri"), row.get("master_metadata_track_name")
                    artist_name = row.get("master_metadata_album_artist_name")
                    if not uri or not track_name or not artist_name or not row.get("ts"):
                        continue
                    artist = artists.get(artist_name)
                    if not artist:
                        artist, _ = Artist.objects.get_or_create(
                            spotify_artist_id=export_id("artist", artist_name), defaults={"name": artist_name}
                        )
                        artists[artist_name] = artist
                    album_name = row.get("master_metadata_album_album_name") or "Unknown album"
                    album_key = f"{artist_name}\0{album_name}"
                    album = albums.get(album_key)
                    if not album:
                        album, _ = Album.objects.get_or_create(
                            spotify_album_id=export_id("album", album_key), defaults={"name": album_name}
                        )
                        albums[album_key] = album
                    track_id = uri.rsplit(":", 1)[-1]
                    track = tracks.get(track_id)
                    if not track:
                        track, _ = Track.objects.get_or_create(
                            spotify_track_id=track_id,
                            defaults={"name": track_name, "album": album, "duration_ms": row.get("ms_played") or 0},
                        )
                        track.artists.add(artist)
                        tracks[track_id] = track
                    plays.append(ListeningHistory(
                        spotify_account=account,
                        track=track,
                        played_at=datetime.fromisoformat(row["ts"].replace("Z", "+00:00")),
                        ms_played=max(row.get("ms_played") or 0, 0),
                    ))
                    if len(plays) == 1000:
                        ListeningHistory.objects.bulk_create(plays, ignore_conflicts=True)
                        plays.clear()
                self.stdout.write(f"Read {name}")
        ListeningHistory.objects.bulk_create(plays, ignore_conflicts=True)
        created = ListeningHistory.objects.filter(spotify_account=account).count() - before
        if created:
            invalidate_analytics(account.pk)
        self.stdout.write(self.style.SUCCESS(f"Imported {created} new playback events for {account}"))
