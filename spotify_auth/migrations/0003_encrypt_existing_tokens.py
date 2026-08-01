from django.db import migrations


def encrypt_tokens(apps, schema_editor):
    SpotifyAccount = apps.get_model("spotify_auth", "SpotifyAccount")
    for account in SpotifyAccount.objects.iterator():
        account.save(update_fields=["access_token", "refresh_token"])


class Migration(migrations.Migration):
    dependencies = [("spotify_auth", "0002_alter_spotifyaccount_access_token_and_more")]
    operations = [migrations.RunPython(encrypt_tokens, migrations.RunPython.noop)]
