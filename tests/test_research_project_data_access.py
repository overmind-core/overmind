import uuid

import pytest
from factories import make_project, make_user

from overbae.core.errors import InputValidationError
from overbae.models import Cell, DataExploration, DataPartitionPlan, Dataset, DatasetPipelineRun
from overbae.services import research, research_acceptance, research_evidence, research_tools
from overbae.services.datasets import land, partition_plans

pytestmark = [pytest.mark.django_db, pytest.mark.covers("privacy")]


def case(index, answer="yes"):
    return {
        "input": f"case {index}",
        "expected_output": answer,
        "messages": [
            {"role": "user", "content": f"case {index}"},
            {"role": "assistant", "content": answer},
        ],
    }


def source_dataset():
    user = make_user()
    dataset = Dataset.objects.create(project=make_project(member=user), name="Research input")
    land.land_rows(dataset, [case(i) for i in range(40)])
    dataset.refresh_from_db()
    return user, dataset


def setup_research():
    user, dataset = source_dataset()
    assignment = research.create(
        dataset.project,
        user=user,
        request_key="inspect",
        objective="Inspect the selected data",
        task={"deliverable": "Source evidence"},
        context_roots=[f"cell:{dataset.active_cell.pk}"],
        budget={},
    )
    return assignment, dataset


@pytest.mark.parametrize("reference", ["action", "typed_mandate"])
@pytest.mark.parametrize("lineage", ["pipeline", "derivation"])
def test_completion_partitions_follow_exact_inputs_without_collecting_sibling_experiments(
    reference, lineage
):
    assignment, dataset = setup_research()
    plans = []
    for seed in (12, 13, 14):
        plan = partition_plans.request_plan(
            assignment.project,
            name=f"Split {seed}",
            request_key=f"scope-{seed}",
            source_cell=dataset.active_cell,
            recipe={"seed": seed, "fractions": {"train": 0.8, "development": 0.2}},
        )
        partition_plans.build(plan.pk)
        plans.append(plan)
    selected = plans[0].members.select_related("cell").get(role="train").cell
    derived = Dataset.objects.create(
        project=assignment.project,
        name="Derived",
    )
    land.land_rows(derived, [case(20), case(21)])
    derived.refresh_from_db()
    pipeline = DatasetPipelineRun.objects.create(
        dataset=derived,
        source=selected,
        source_fingerprint=selected.fingerprint,
        output=derived.active_cell,
        request_key="derived-scope",
        fingerprint="c" * 64,
        state="completed",
        mode="publish",
        result={
            "steps": [
                {
                    "output_cell": str(derived.active_cell.pk),
                    "output_fingerprint": derived.active_cell.fingerprint,
                    "inputs": [{"cell": str(selected.pk), "fingerprint": selected.fingerprint}],
                }
            ]
        },
    )
    output = derived.active_cell
    output.review = {"run": str(pipeline.pk)}
    output.save(update_fields=["review"])
    if lineage == "derivation":
        pipeline.delete()
        DataExploration.objects.create(
            project=assignment.project,
            name="Derived source",
            request_key="derived-scope",
            kind="derive",
            source_cell=selected,
            source_fingerprint=selected.fingerprint,
            output_dataset=derived,
            state="completed",
            report={
                "output": {
                    "id": str(derived.active_cell.pk),
                    "fingerprint": derived.active_cell.fingerprint,
                }
            },
        )
    lead = assignment.agents.get(parent__isnull=True)
    attempted = research.claim(
        lead,
        "explicit-alternative",
        "inspect_source",
        {"cell": str(derived.active_cell.pk), "partition": str(plans[1].pk)},
    )
    research.complete(attempted, {"error": "Unavailable alternative"}, state="failed", cost=0)
    _, foreign = source_dataset()
    alien = partition_plans.request_plan(
        foreign.project,
        name="Other project",
        request_key="foreign-scope",
        source_cell=foreign.active_cell,
        recipe={"seed": 12, "fractions": {"train": 0.8, "development": 0.2}},
    )
    attempted.arguments["partition_id"] = str(alien.pk)
    attempted.save(update_fields=["arguments"])
    if reference == "typed_mandate":
        attempted.arguments = {}
        attempted.save(update_fields=["arguments"])
        assignment.execution_mandate = {
            "sources": [
                {"kind": "cell", "id": str(derived.active_cell.pk)},
                {"kind": "partition", "id": str(plans[1].pk)},
                {"kind": "partition", "id": str(alien.pk)},
            ]
        }
        assignment.save(update_fields=["execution_mandate"])
    reviewed = research_acceptance.acceptance_partitions(assignment)
    assert {item["partition"] for item in reviewed} == {str(plan.pk) for plan in plans[:2]}
    assert {item["partition"] for item in research_tools.input_partitions(assignment)} == {
        str(plan.pk) for plan in plans
    }


def inspect(run, cell):
    action = research.claim(
        run.agents.get(parent__isnull=True),
        str(uuid.uuid4()),
        "inspect_source",
        {"cell": str(cell.pk), "limit": 2},
    )
    result = research_tools.invoke(action)
    research.complete(action, result, cost=0)
    action.refresh_from_db()
    return research_evidence.action_result(run, action)


@pytest.mark.parametrize("partition", [False, True])
def test_completion_preserves_explicit_incomplete_lineage_beyond_inspection_limit(partition):
    assignment, dataset = setup_research()
    parent = dataset.active_cell.fingerprint
    chain = []
    for position in range(1, 202):
        fingerprint = f"{position:064x}"
        chain.append(
            Cell(
                dataset=dataset,
                position=position,
                state="ok",
                fingerprint=fingerprint,
                input_fingerprint=parent,
                review={"kind": "attachment"},
            )
        )
        parent = fingerprint
    Cell.objects.bulk_create(chain)
    assignment.execution_mandate = {"sources": [{"kind": "cell", "id": str(chain[-1].pk)}]}
    if partition:
        plan = DataPartitionPlan.objects.create(
            project=assignment.project,
            source_cell=chain[-1],
            source_fingerprint=chain[-1].fingerprint,
            name="Deep source split",
            request_key="deep-split",
            state="completed",
        )
        assignment.execution_mandate = {"sources": [{"kind": "partition", "id": str(plan.pk)}]}
    assignment.save(update_fields=["execution_mandate"])
    records = research_acceptance.acceptance_partitions(assignment)
    diagnostic = next(item for item in records if item.get("cell") == str(chain[-1].pk))
    assert diagnostic["lineage"] == "incomplete"
    assert diagnostic["error"]
    if partition:
        assert any(item.get("partition") == str(plan.pk) for item in records)


def test_project_data_stays_readable_after_partitioning_except_the_final_holdout():
    run, dataset = setup_research()
    plan = partition_plans.request_plan(
        run.project,
        name="Evaluation roles",
        request_key="roles",
        source_cell=dataset.active_cell,
        recipe={"seed": 12, "fractions": {"train": 0.6, "development": 0.2, "final": 0.2}},
    )
    partition_plans.build(plan.pk)
    original = dataset.active_cell
    original.review = {"run": str(uuid.uuid4())}
    original.save(update_fields=["review"])
    run.specification["sealed_cells"] = [str(plan.members.get(role="final").cell_id)]
    run.save(update_fields=["specification"])
    final = plan.members.get(role="final").cell
    with pytest.raises(partition_plans.SealedHoldoutError):
        inspect(run, final)
    for cell in [original, *(m.cell for m in plan.members.exclude(role="final"))]:
        result = inspect(run, cell)
        assert result["access"] == "readable"
        assert len(result["rows"]) == 2
    packet = research_tools.approved_inputs(run)
    assert packet[0]["cell"] == str(original.pk)
    assert packet[0]["access"] == "readable"
    final_identity = research_tools.cell_identity(plan.members.get(role="final").cell)
    assert final_identity["lineage"]["stage"] == "partition_member"
    assert final_identity["lineage"]["parents"][0]["cell"] == str(original.pk)
    assert final_identity["lineage"]["status"] == "incomplete"
    assert final_identity["lineage"]["source_cells"] == []
    partitions = research_tools.input_partitions(run)
    assert {member["role"]: member["access"] for member in partitions[0]["members"]} == {
        "train": "readable",
        "development": "readable",
        "final": "metadata_only",
    }


def test_unattached_project_data_is_readable_but_another_project_is_not():
    run, _ = setup_research()
    extra = Dataset.objects.create(
        project=run.project,
        name="Other project input",
    )
    land.land_rows(extra, [case(100), case(101)])
    extra.refresh_from_db()
    assert inspect(run, extra.active_cell)["rows"][0]["input"] == "case 100"
    _, foreign = source_dataset()
    with pytest.raises(InputValidationError, match="unavailable in this project"):
        inspect(run, foreign.active_cell)


@pytest.mark.parametrize("availability", ["published", "pending", "foreign"])
def test_dataset_identity_mistakes_direct_reads_to_exact_project_cells(availability):
    run, _ = setup_research()
    project = run.project
    if availability == "foreign":
        _, foreign = source_dataset()
        project = foreign.project
    dataset = Dataset.objects.create(project=project, name="hermes-function-calling.json")
    if availability != "pending":
        land.land_rows(dataset, [case(200), case(201)])
        dataset.refresh_from_db()
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "dataset-id-mistake",
        "inspect_source",
        {"cell": str(dataset.pk)},
    )
    with pytest.raises(InputValidationError) as failure:
        research_tools.invoke(action)
    message = str(failure.value)
    if availability == "published":
        assert f"inspect_source(cell='{dataset.active_cell.pk}')" in message
        assert inspect(run, dataset.active_cell)["rows"][0]["input"] == "case 200"
    elif availability == "pending":
        assert "dataset has no published cell" in message
    else:
        assert "unavailable in this project" in message
        assert str(dataset.active_cell.pk) not in message
        assert dataset.name not in message


def test_final_result_payload_is_not_redacted_by_evaluation_role():
    run, _ = setup_research()
    payload = {"phase": "final", "access": "final_data", "rows": [{"answer": 42}]}
    assert research_evidence.visible(run, payload) == payload


def test_old_sealed_inspection_replays_as_a_readable_source():
    run, dataset = setup_research()
    cell = dataset.active_cell
    action = research.claim(
        run.agents.get(parent__isnull=True),
        "old-inspection",
        "inspect_source",
        {"cell": str(cell.pk)},
    )
    research.complete(action, {"access": "sealed", "cell": str(cell.pk)}, cost=0)
    action.refresh_from_db()
    projected = research_evidence.action_result(run, action)
    assert projected["access"] == "readable"
    assert projected["read"]["cell"] == str(cell.pk)


@pytest.mark.covers("lineage")
@pytest.mark.parametrize("broken_parent", ["foreign", "cycle", "unknown_receipt"])
def test_source_identity_uses_retained_parents_and_marks_missing_inputs_incomplete(broken_parent):
    _, dataset = source_dataset()
    source = dataset.active_cell
    other = Dataset.objects.create(
        project=dataset.project,
        name="Second input",
    )
    land.land_rows(other, [case(99)])
    other.refresh_from_db()
    unrelated = Cell.objects.create(
        dataset=dataset, position=1, title="Unrelated version", state="ok", fingerprint="a" * 64
    )
    output = Cell.objects.create(
        dataset=dataset, position=2, title="Joined preparation", state="ok", fingerprint="b" * 64
    )
    run = DatasetPipelineRun.objects.create(
        dataset=dataset,
        source=source,
        source_fingerprint=source.fingerprint,
        output=output,
        request_key="retained-lineage",
        fingerprint="c" * 64,
        state="completed",
        result={
            "steps": [
                {
                    "output_cell": str(output.pk),
                    "output_fingerprint": output.fingerprint,
                    "inputs": [
                        {"cell": str(cell.pk), "fingerprint": cell.fingerprint}
                        for cell in [source, other.active_cell]
                    ],
                }
            ]
        },
    )
    output.review = {"run": str(run.pk)}
    output.save(update_fields=["review"])
    lineage = research_tools.cell_identity(output)["lineage"]
    assert {parent["cell"] for parent in lineage["parents"]} == {
        str(source.pk),
        str(other.active_cell.pk),
    }
    assert str(unrelated.pk) not in str(lineage)
    assert {root["cell"] for root in lineage["source_cells"]} == {
        str(source.pk),
        str(other.active_cell.pk),
    }
    _, foreign = source_dataset()
    if broken_parent == "unknown_receipt":
        unknown = other.active_cell
        unknown.review = {"kind": "unrecognized_transform", "receipt": "missing"}
        unknown.save(update_fields=["review"])
    else:
        parent = output if broken_parent == "cycle" else foreign.active_cell
        run.result["steps"][0]["inputs"][1] = {
            "cell": str(parent.pk),
            "fingerprint": parent.fingerprint,
        }
        run.save(update_fields=["result"])
    incomplete = research_tools.cell_identity(output)["lineage"]
    assert incomplete["status"] == "incomplete"
    assert str(foreign.active_cell.pk) not in str(incomplete)
    assert {root["cell"] for root in incomplete["source_cells"]} == {str(source.pk)}
