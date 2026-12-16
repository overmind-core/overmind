from importlib import import_module

from django.db import migrations

from ._graph_history import install_sources

SOURCES = (
    (
        "ConnectorCredential",
        "connector",
        "project",
        "name connector_type is_active auto_sync_enabled sync_status last_synced_at",
    ),
    (
        "ConnectorSyncConfig",
        "connector_config",
        "credential__project",
        "version effective_from lookback_days",
    ),
    (
        "DatasetImport",
        "dataset_import",
        "dataset__project",
        "state queued_at started_at published_at failure_code",
    ),
    ("McpConnection", "mcp_connection", "project", "name connected_at"),
    ("SlackConnection", "slack_connection", "project", "enabled connected_at"),
)


def install(apps, editor):
    original = import_module("overbae.migrations.0120_platform_source_history").SOURCES
    install_sources(apps, editor, SOURCES, {row[0].lower() for row in (*original, *SOURCES)})


def uninstall(apps, editor):
    for model_name, _, _, _ in SOURCES:
        model = apps.get_model("overbae", model_name)
        editor.execute(f"DROP FUNCTION graph_change_{model._meta.model_name}() CASCADE")


class Migration(migrations.Migration):
    dependencies = [("overbae", "0121_graph_projection_queue")]
    operations = [migrations.RunPython(install, uninstall)]
