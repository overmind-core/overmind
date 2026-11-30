import json
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Print the Slack app manifest for the configured HTTPS OAuth callback."

    def add_arguments(self, parser):
        parser.add_argument("--redirect-uri", default=settings.SLACK_REDIRECT_URI)

    def handle(self, *args, **options):
        uri = options["redirect_uri"]
        parsed = urlsplit(uri)
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
            raise CommandError("Provide the registered HTTPS callback with --redirect-uri.")
        self.stdout.write(
            json.dumps(
                {
                    "display_information": {
                        "name": "Overmind",
                        "description": "Project notifications from Overmind",
                    },
                    "features": {"bot_user": {"display_name": "Overmind", "always_online": False}},
                    "oauth_config": {
                        "redirect_urls": [uri],
                        "scopes": {"bot": ["incoming-webhook"]},
                    },
                    "settings": {
                        "org_deploy_enabled": False,
                        "socket_mode_enabled": False,
                        "token_rotation_enabled": False,
                    },
                },
                indent=2,
            )
        )
