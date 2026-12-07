# Slack project notifications

The Integrations Slack card connects one channel per Overmind project. Slack's OAuth consent screen selects the workspace and channel. Only `incoming-webhook` is requested: the app cannot read Slack messages. The existing internal feedback webhook is separate.

## App setup

1. Choose an HTTPS callback ending in `/api/slack/callback/`. For local development, use an approved HTTPS proxy that forwards only this path to `http://localhost:8000/api/slack/callback/`; keep the API and Console local. Do not expose the complete development API. Slack requires an HTTPS redirect URL.
1. Generate the app manifest: `uv run python manage.py slack_app_manifest --redirect-uri https://YOUR-CALLBACK-HOST/api/slack/callback/`.
1. At https://api.slack.com/apps, create an app from this manifest in your development workspace. App creation, installation and requested permissions require the workspace owner's approval.
1. Configure `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET` and `SLACK_REDIRECT_URI` on the API. Keep the client secret in the secret store, not source control or chat. The local compose stack reads `.env.runtime.local` and `.env.compose.local`; environment changes need the API container recreated. The webhook uses the existing `FIELD_ENCRYPTION_KEY` encryption mechanism.
1. Apply migrations and run the existing `io` worker and beat. In Integrations, choose Slack → Connect → Continue to Slack, approve the chosen channel, and return to the Console.
1. Use **Send test message** to explicitly queue a test. Check **Last sent** or the delivery error. Disconnect removes the local connection and pending deliveries; remove the app in Slack as well to revoke the provider grant.

For customer workspaces beyond the development workspace, enable Slack app distribution and configure the hosted callback only when deploying that environment. This implementation does not deploy or switch the local environment.

## Notifications and delivery

New terminal task activity (`completed` or `failed`, with a task kind) after connection is eligible. Each recorded activity produces at most one delivery record. The popup can pause delivery or filter completion/failure notifications. Messages contain a status and project link; prompts, trace payloads, member identities and secrets are excluded. The public HTTPS Console URL must be configured for links useful outside local development.

Beat (or the local Slack-only dispatcher) scans every 30 seconds; the existing `io` queue handles delivery. Explicit rate limits and connection failures retry up to five attempts. Unknown acknowledgements are retained as `unknown` and never resent automatically. Disconnect prevents queued sends; a request already in flight may finish. Reconnecting clears old pending messages so they cannot arrive in a new channel.

## Agent access

MCP classification: **CLI-guided** setup because Slack OAuth consent and server credentials need a human. `overmind://slack?project_id=ID` exposes connection status, channel, delivery health and the Console setup URL without credentials. Sending arbitrary Slack messages through MCP is outside this notification-only scope.
