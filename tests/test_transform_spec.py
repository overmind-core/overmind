import json
from unittest.mock import patch

import pytest
from factories import make_member, make_project
from mcp_fixtures import call_tool, mcp_context

from overbae.core.errors import DatasetError
from overbae.models import Dataset, DatasetPipelinePackage, User
from overbae.services.datasets import (
    land,
    paths,
    pipeline_runner,
    prepare,
    store,
    transform_checks,
    transform_compiler,
    workbench,
)
from overbae.services.datasets.transform_spec import TransformSpec, columns_read

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("sandbox")]

PASSENGERS = [
    {
        "PassengerId": 100 + index,
        "Survived": index % 2,
        "Pclass": 1 + index % 3,
        "Sex": "female" if index % 2 else "male",
        "Age": str(20 + index) if index % 5 else "",
        "SibSp": index % 3,
        "Parch": index % 2,
        "Ticket": f"T{index // 2}",
        "Outcome": "lived" if index % 2 else "died",
    }
    for index in range(40)
]
SPEC = {
    "target": {
        "column": "Survived",
        "question": "Did this passenger survive?",
        "options": [
            {"value": "0", "label": "Did not survive", "meaning": "Survived = 0"},
            {"value": "1", "label": "Survived", "meaning": "Survived = 1"},
        ],
    },
    "inputs": [
        {"name": "passenger_class", "sql": '"Pclass"'},
        {"name": "age_years", "sql": "TRY_CAST(NULLIF(TRIM(\"Age\"), '') AS DOUBLE)"},
        {"name": "family_size", "sql": '"SibSp" + "Parch" + 1'},
    ],
    "excluded": [
        {"column": "PassengerId", "reason": "identifier"},
        {"column": "Sex", "reason": "unusable"},
        {"column": "Outcome", "reason": "outcome"},
    ],
    "group_keys": [{"name": "ticket_group", "sql": '"Ticket"'}],
}


def source(rows=PASSENGERS):
    project = make_project()
    user = User.objects.create_user(email=f"{project.slug}@example.test")
    make_member(user, project)
    dataset = Dataset.objects.create(project=project, name="Passengers")
    land.land_rows(dataset, rows, user=user)
    dataset.refresh_from_db()
    return dataset, user


def run(dataset, user, spec, key="first", **options):
    with patch("overbae.tasks.datasets.execute_pipeline.delay"):
        submitted = prepare.prepare(
            dataset, user, source_cell=dataset.source.pk, spec=spec, request_key=key, **options
        )
    workbench.execute(submitted.pk, script_executor=pipeline_runner.execute_script)
    submitted.refresh_from_db()
    return submitted


def changed(**fields):
    return json.loads(json.dumps({**SPEC, **fields}))


def test_a_spec_publishes_decisions_whose_labels_and_inputs_come_from_the_source():
    dataset, user = source()
    completed = run(dataset, user, SPEC)
    assert completed.state == "completed", completed.error
    produced = {
        row["source_row"]: row
        for row in store.iter_rows(paths.cell_path(dataset.pk, completed.output_id))
    }
    original = {
        row["source_row"]: row
        for row in store.iter_rows(paths.cell_path(dataset.pk, dataset.source.pk))
    }
    assert produced.keys() == original.keys()
    for identity, row in produced.items():
        stored, decision = original[identity], row["decision"]
        assert decision["options"][decision["target_probabilities"].index(1)] == (
            "Survived" if stored["Survived"] else "Did not survive"
        )
        assert json.loads(decision["state"]) == {
            "passenger_class": stored["Pclass"],
            "age_years": float(stored["Age"]) if stored["Age"] else None,
            "family_size": stored["SibSp"] + stored["Parch"] + 1,
        }
        assert row["ticket_group"] == stored["Ticket"]
    checks = prepare.describe(completed)["checks"]
    assert checks["failed"] == [] and checks["labels"] == {"Did not survive": 20, "Survived": 20}
    completed.output.refresh_from_db()
    assert completed.output.intent_report["train"]["format"] == "decision"


@pytest.mark.covers("work-once")
def test_the_same_spec_is_one_package_and_one_run_and_a_changed_spec_conflicts():
    dataset, user = source()
    first = run(dataset, user, SPEC)
    again = run(dataset, user, SPEC)
    assert again.pk == first.pk
    assert DatasetPipelinePackage.objects.filter(project=dataset.project).count() == 1
    with pytest.raises(DatasetError) as conflict:
        run(dataset, user, changed(filter='"Pclass" = 1'))
    assert conflict.value.code == "conflict"


@pytest.mark.parametrize(
    ("fields", "path"),
    [
        ({"inputs": [*SPEC["inputs"], {"name": "leak", "sql": '"Survived" + 0'}]}, "inputs.leak"),
        ({"inputs": [*SPEC["inputs"], {"name": "leak", "sql": '"Outcome"'}]}, "inputs.leak"),
        ({"excluded": SPEC["excluded"][:2]}, "excluded"),
        ({"group_keys": [{"name": "k", "sql": '"Survived"'}]}, "group_keys.k"),
        ({"filter": "(SELECT 1) = 1"}, "filter"),
        # It parses, and no function trims a number: found before anything runs.
        (
            {"inputs": [*SPEC["inputs"][1:], {"name": "class", "sql": 'TRIM("Pclass")'}]},
            "inputs[2].sql",
        ),
        ({"excluded": [*SPEC["excluded"], {"column": "source_row", "reason": "identifier"}]}, None),
    ],
)
def test_a_spec_is_checked_against_its_source_before_anything_runs(fields, path):
    dataset, user = source()
    spec = changed(**fields)
    if fields.get("group_keys"):
        spec["excluded"].append({"column": "Ticket", "reason": "identifier"})
    if path is None:
        transform_compiler.build(TransformSpec.model_validate(spec), dataset.source)
        return
    with pytest.raises(DatasetError) as refused:
        transform_compiler.build(TransformSpec.model_validate(spec), dataset.source)
    assert path in {issue["path"] for issue in refused.value.issues}


@pytest.mark.parametrize(
    "sql",
    [
        "count(*) OVER ()",
        'sum("a")',
        '(SELECT max("a") FROM source)',
        "1) AS value FROM read_csv('/etc/passwd') --",
        "read_text('/etc/passwd')",
        "getenv('HOME')",
        "random()",
        "now()",
        '"a"; DROP TABLE source',
        "list_transform([1], x -> x)",
        '"a"::BLOB',
        '"missing"',
    ],
)
def test_an_expression_is_one_deterministic_scalar_over_existing_columns(sql):
    with pytest.raises(ValueError):
        columns_read(sql, {"a"})


def test_the_target_listed_as_excluded_is_the_same_spec():
    listed = {**SPEC, "excluded": [*SPEC["excluded"], {"column": "Survived", "reason": "target"}]}
    assert TransformSpec.model_validate(listed) == TransformSpec.model_validate(SPEC)


def test_an_input_that_names_the_rows_own_label_is_found_and_shared_words_are_not():
    spec = TransformSpec.model_validate(
        {
            "target": {
                "column": "queue",
                "question": "Which queue handles this request?",
                "options": [
                    {"value": "payments", "label": "Payments queue"},
                    {"value": "account", "label": "Account queue"},
                ],
            },
            "inputs": [
                {"name": "note", "sql": '"note"'},
                {"name": "subject", "sql": '"subject"'},
                {"name": "length", "sql": 'length("note")'},
            ],
        }
    )
    rows = [
        {
            "queue": queue,
            "note": f"{index} routed to {queue} team",
            # "queue" is in both labels, so it tells nothing apart.
            "subject": f"request {index} in a queue",
        }
        for index in range(60)
        for queue in ("payments", "account")
    ]
    assert transform_checks.label_named(spec, rows) == [
        {"input": "note", "rows": 120, "share": 1.0}
    ]
    # Too few rows to judge.
    assert transform_checks.label_named(spec, rows[:20]) == []


def test_a_target_value_no_option_names_is_refused_before_anything_runs():
    dataset, user = source([*PASSENGERS, {**PASSENGERS[0], "PassengerId": 999, "Survived": 2}])
    with pytest.raises(DatasetError, match=r'\["2"\]'):
        run(dataset, user, SPEC)
    assert not dataset.pipeline_runs.exists()


def test_a_filtered_run_that_meets_a_target_value_no_option_names_publishes_nothing():
    dataset, user = source([*PASSENGERS, {**PASSENGERS[0], "PassengerId": 999, "Survived": 2}])
    # A filter may remove the unnamed values, so they are only met when the rows are read.
    failed = run(dataset, user, changed(filter='"Pclass" > 0'))
    assert failed.state == "failed" and failed.output_id is None
    assert '{"value": "2", "rows": 1}' in failed.error


def test_an_input_that_gives_the_label_away_is_flagged():
    dataset, user = source()
    spec = changed(
        inputs=[*SPEC["inputs"], {"name": "sex", "sql": '"Sex"'}],
        excluded=[item for item in SPEC["excluded"] if item["column"] != "Sex"],
    )
    completed = run(dataset, user, spec)
    assert completed.state == "completed", completed.error
    flagged = prepare.describe(completed)["checks"]["flagged"]
    assert [(item["check"], item["input"], item["reads"]) for item in flagged] == [
        ("input_determines_label", "sex", ["Sex"])
    ]


def test_a_filter_and_a_seeded_sample_keep_the_same_rows_every_time():
    dataset, user = source()
    spec = changed(filter='"Pclass" < 3', sample={"fraction": 0.5, "seed": 7})
    first = run(dataset, user, spec, key="one")
    second = run(dataset, user, spec, key="two")
    assert first.state == second.state == "completed", (first.error, second.error)
    kept = [
        [row["source_row"] for row in store.iter_rows(paths.cell_path(dataset.pk, item.output_id))]
        for item in (first, second)
    ]
    assert kept[0] == kept[1] and 0 < len(kept[0]) < 27


def test_a_landed_version_carries_the_profile_an_agent_chooses_from():
    dataset, _ = source([*PASSENGERS, PASSENGERS[0]])
    profile = dataset.source.stats["profile"]
    assert profile["rows"] == profile["rows_measured"] == 41 and profile["duplicate_rows"] == 1
    columns = profile["columns"]
    assert "source_row" not in columns
    assert columns["Survived"]["values"] == [{"value": "0", "rows": 21}, {"value": "1", "rows": 20}]
    assert columns["Age"]["blank"] == 9 and columns["Age"]["null"] == 0
    assert columns["Pclass"]["min"] == 1 and columns["Pclass"]["max"] == 3
    assert not columns["PassengerId"]["unique"] and columns["PassengerId"]["distinct"] == 40
    assert columns["PassengerId"]["rows_sharing_a_value"] == 2


def test_a_group_key_may_repeat_the_name_of_an_input():
    spec = changed(
        inputs=[*SPEC["inputs"], {"name": "ticket", "sql": '"Ticket"'}],
        group_keys=[{"name": "ticket", "sql": '"Ticket"'}],
    )
    assert TransformSpec.model_validate(spec).group_keys[0].name == "ticket"
    with pytest.raises(ValueError, match="distinct"):
        TransformSpec.model_validate(changed(inputs=[SPEC["inputs"][0], SPEC["inputs"][0]]))


def over_mcp(spec=SPEC, **changes):
    grant = mcp_context(["read", "write"])
    dataset = Dataset.objects.create(project=grant.project, name="Passengers")
    land.land_rows(dataset, PASSENGERS, user=grant.user)
    dataset.refresh_from_db()
    arguments = {
        "dataset": str(dataset.pk),
        "source_cell": str(dataset.source.pk),
        "source_fingerprint": dataset.source.fingerprint,
        "request_key": "prepare",
        "spec": spec,
        **changes,
    }
    return grant, dataset, arguments


@pytest.mark.covers("mcp-surface")
def test_an_external_agent_prepares_from_a_spec_and_reads_what_was_checked():
    grant, dataset, arguments = over_mcp()
    with patch("overbae.tasks.datasets.execute_pipeline.delay"):
        started = call_tool("prepare_dataset", arguments, grant)
    assert not started.isError, started
    receipt = started.structuredContent
    assert receipt["job"]["kind"] == "dataset_pipeline" and receipt["run"]["state"] == "queued"
    workbench.execute(receipt["run"]["id"], script_executor=pipeline_runner.execute_script)
    # The same request reads the same run: nothing is prepared twice.
    with patch("overbae.tasks.datasets.execute_pipeline.delay"):
        again = call_tool("prepare_dataset", arguments, grant).structuredContent
    assert again["run"]["id"] == receipt["run"]["id"] and again["run"]["state"] == "completed"
    checks = again["run"]["result"]["steps"][-1]["preparation"]
    assert checks["failed"] == [] and checks["rows"] == 40
    assert dataset.pipeline_runs.count() == 1


@pytest.mark.covers("mcp-surface")
def test_a_spec_that_misfits_its_source_is_refused_over_mcp_with_each_part_named():
    spec = changed(inputs=[*SPEC["inputs"], {"name": "leak", "sql": '"Outcome"'}])
    grant, dataset, arguments = over_mcp(spec)
    refused = call_tool("prepare_dataset", arguments, grant)
    assert refused.isError
    assert "inputs.leak" in refused.structuredContent["error"]["fields"]
    assert not dataset.pipeline_runs.exists()


@pytest.mark.covers("tenancy")
@pytest.mark.parametrize("fault", ["another project", "changed source"])
def test_prepare_over_mcp_is_bound_to_its_project_and_the_inspected_source(fault):
    grant, dataset, arguments = over_mcp()
    if fault == "another project":
        grant = mcp_context(["read", "write"])
    else:
        arguments["source_fingerprint"] = "0" * 64
    assert call_tool("prepare_dataset", arguments, grant).isError
    assert not dataset.pipeline_runs.exists()
