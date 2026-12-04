from copy import deepcopy
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from pydantic import ValidationError
from test_research_experiments import setup_experiment
from test_research_triggers import settings_for

from overbae.models import ResearchExperimentTrigger
from overbae.services import integration_triggers, research_experiments, research_triggers
from overbae.services.integration_triggers import IntegrationRule

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def catalogue(fake_llm, *ids):
    fake_llm.catalog_payload = [
        {
            "id": name,
            "name": name,
            "context_length": 32000,
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            "supported_parameters": ["tools"],
        }
        for name in ids
    ]
    cache.clear()


def setup_trigger(fake_llm, *, include_existing=False):
    experiment, user, _ = setup_experiment()
    revision = experiment.revisions.get(number=experiment.version)
    document = deepcopy(revision.document)
    document["parameters"] = {"candidate": {"type": "string"}}
    # A declared parameter is sufficient here; flow execution is covered by its journey.
    research_experiments.revise(
        experiment,
        document=document,
        expected_version=experiment.version,
        request_key="parameter",
        note="",
    )
    experiment.refresh_from_db()
    settings = settings_for(experiment, kind="integration", target="run", authority="act")
    settings["every_hours"] = 1
    settings["configuration"].update(
        revision=experiment.version,
        event_parameters={"candidate": "model"},
        integration={
            "partner": "openrouter",
            "event": "model_added",
            "include_existing": include_existing,
            "conditions": [{"field": "provider", "operator": "is", "value": "qwen"}],
        },
    )
    response = research_triggers.create(experiment, user, request_key="catalogue-watch", **settings)
    return ResearchExperimentTrigger.objects.get(pk=response["id"]), experiment, user, settings


def due(trigger):
    ResearchExperimentTrigger.objects.filter(pk=trigger.pk).update(
        next_at=timezone.now() - timedelta(seconds=1)
    )
    return research_triggers.match_source(trigger.pk)


def test_catalogue_baseline_new_models_and_reappearance_do_not_duplicate(fake_llm):
    catalogue(fake_llm, "qwen/old")
    trigger, experiment, user, settings = setup_trigger(fake_llm)
    assert due(trigger) == 0
    catalogue(fake_llm, "qwen/old", "qwen/new", "other/new")
    assert due(trigger) == 1
    fire = trigger.fires.get()
    assert fire.evidence["bindings"] == {"model": {"kind": "value", "value": "qwen/new"}}
    assert fire.evidence["discovery"] == "catalogue_addition"
    assert due(trigger) == 0
    catalogue(fake_llm, "qwen/old")
    assert due(trigger) == 0
    catalogue(fake_llm, "qwen/old", "qwen/new")
    assert due(trigger) == 0
    settings["configuration"]["integration"]["conditions"] = []
    research_triggers.update(
        experiment,
        user,
        trigger.pk,
        request_key="change-rule",
        expected_version=trigger.version,
        **settings,
    )
    assert due(trigger) == 0
    assert trigger.fires.count() == 1


def test_backfill_pages_and_provider_outage_preserve_discovery(fake_llm):
    catalogue(fake_llm, "qwen/a", "qwen/b")
    trigger, _, _, _ = setup_trigger(fake_llm, include_existing=True)
    assert research_triggers.match_source(trigger.pk, limit=1) == 1
    assert research_triggers.match_source(trigger.pk, limit=1) == 1
    assert set(trigger.fires.values_list("evidence__discovery", flat=True)) == {"backfill"}
    catalogue(fake_llm)
    with pytest.raises(RuntimeError):
        due(trigger)
    catalogue(fake_llm, "qwen/a", "qwen/b", "qwen/c")
    assert due(trigger) == 1
    assert trigger.fires.count() == 3


@pytest.mark.parametrize(
    "condition",
    [
        {"field": "unknown", "operator": "is", "value": "x"},
        {"field": "provider", "operator": "at_most", "value": 1},
        {"field": "context_length", "operator": "at_least", "value": -1},
        {"field": "family", "operator": "starts_with", "value": ""},
    ],
)
def test_invalid_partner_conditions_are_rejected(condition):
    with pytest.raises(ValidationError):
        IntegrationRule(partner="openrouter", event="model_added", conditions=[condition])


def test_partner_conditions_and_preview_use_actual_catalogue(fake_llm):
    catalogue(fake_llm, "qwen/qwen3-small", "qwen/qwen2-large", "other/model")
    rule = IntegrationRule(
        partner="openrouter",
        event="model_added",
        conditions=[
            {"field": "family", "operator": "starts_with", "value": "qwen3"},
            {"field": "context_length", "operator": "at_least", "value": 32000},
            {"field": "prompt_price", "operator": "at_most", "value": 1},
            {"field": "supported_parameters", "operator": "includes", "value": "tools"},
        ],
    )
    result = integration_triggers.preview(rule)
    assert result["matched"] == 1
    assert result["models"][0]["id"] == "qwen/qwen3-small"


def test_condition_choices_follow_catalogue_and_keep_family_provider(fake_llm):
    catalogue(fake_llm, "qwen/qwen3-4b", "qwen/qwen3-8b", "anthropic/claude-sonnet-4")
    fields = integration_triggers.catalogue()[0]["events"][0]["fields"]
    assert fields["provider"]["options"] == [
        {"value": "anthropic", "label": "anthropic"},
        {"value": "qwen", "label": "qwen"},
    ]
    assert fields["family"]["options"] == [
        {"value": "claude", "label": "claude", "provider": "anthropic"},
        {"value": "qwen", "label": "qwen", "provider": "qwen"},
    ]
    catalogue(fake_llm, "deepseek/deepseek-r1")
    refreshed = integration_triggers.catalogue()[0]["events"][0]["fields"]
    assert refreshed["provider"]["options"] == [{"value": "deepseek", "label": "deepseek"}]
    assert "options" not in integration_triggers.FIELDS["provider"]
