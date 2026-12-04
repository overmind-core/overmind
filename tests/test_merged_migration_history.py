import pytest
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


class PriorBranchLoader(MigrationLoader):
    def load_disk(self):
        super().load_disk()
        self.disk_migrations = {
            key: migration
            for key, migration in self.disk_migrations.items()
            if key[0] != "overbae" or int(key[1][:4]) < 109
        }


@pytest.mark.parametrize("origin", ["empty", "main", "main_late", "native", "partial", "branch"])
def test_merge_preserves_conversations_and_scoring_evidence(django_db_blocker, origin):
    starts = {
        "main": "0072_experiment_request_fingerprint",
        "main_late": "0074_eval_judge_context_and_one_score_per_row",
        "native": "0082_research_observation_identity",
        "partial": "0059_data_plane_rebuild",
        "branch": "0108_slack_run_subscription",
    }
    with scratch_database(django_db_blocker) as database:
        saved = None
        if origin != "empty":
            before = [("overbae", starts[origin])]
            executor = MigrationExecutor(database)
            executor.loader = (
                PriorBranchLoader(database)
                if origin == "branch"
                else MigrationLoader(database, replace_migrations=False)
            )
            if origin != "branch":
                executor.loader.replacements = {}
            if origin == "native":
                before.append(("overbae", "0057_assistant"))
            executor.migrate(before)
            apps = executor.loader.project_state(before).apps
            user = apps.get_model("overbae", "User").objects.create(email="merge@example.test")
            project = apps.get_model("overbae", "Project").objects.create(
                name="Merge", slug="merge"
            )
            dataset = apps.get_model("overbae", "Dataset").objects.create(
                project=project, created_by=user, name="Retained data"
            )
            cell = apps.get_model("overbae", "Cell").objects.create(
                dataset=dataset, position=0, state="ok", fingerprint="retained", rows=3
            )
            thread = apps.get_model("overbae", "AssistantThread").objects.create(
                project=project, dataset=dataset
            )
            message = apps.get_model("overbae", "AssistantInput").objects.create(
                thread=thread,
                created_by=user,
                text="Keep this evidence",
                position=1,
                request_key="kept",
            )
            run = apps.get_model("overbae", "EvalRun").objects.create(
                project=project, dataset=dataset, name="Retained", mode="provided"
            )
            scores = apps.get_model("overbae", "EvalScore").objects
            score = scores.create(
                project=project, run=run, source_type="dataset_row", source_id="row", score=0.4
            )
            ids = [score.pk]
            if origin not in {"main", "main_late"}:
                ids.append(
                    scores.create(
                        project=project,
                        run=run,
                        source_type="dataset_row",
                        source_id="row",
                        score=0.7,
                    ).pk
                )
            row = (
                apps.get_model("overbae", "EvalRunRow").objects.create(
                    run=run,
                    row_index=0,
                    score_error="retained scoring error",
                    error="scoring failed: another retained failure",
                )
                if "score_error"
                in {field.name for field in apps.get_model("overbae", "EvalRunRow")._meta.fields}
                else None
            )
            suite_fields = {
                field.name for field in apps.get_model("overbae", "EvalSet")._meta.fields
            }
            criteria = [{"name": "retained rubric", "expectation": "preserve this"}]
            suite = apps.get_model("overbae", "EvalSet").objects.create(
                project=project,
                name="Retained rubric",
                **({"criteria": criteria} if "criteria" in suite_fields else {}),
            )
            saved = (
                thread.pk,
                dataset.pk,
                cell.pk,
                message.pk,
                run.pk,
                ids,
                row.pk if row else None,
            )
            if origin in {"main", "main_late"}:
                executor = MigrationExecutor(database)
                executor.loader = MigrationLoader(database, replace_migrations=False)
                executor.loader.replacements = {}
                executor.migrate([("overbae", "0080_trigger_cap_credits")])
        executor = MigrationExecutor(database)
        after = executor.loader.graph.leaf_nodes()
        executor.migrate(after)
        apps = executor.loader.project_state(after).apps
        if saved:
            thread_id, dataset_id, cell_id, message_id, run_id, score_ids, row_id = saved
            thread = apps.get_model("overbae", "AssistantThread").objects.get(pk=thread_id)
            if origin in {"main", "main_late"}:
                assert thread.dataset_id is None
                assert thread.experiment.revisions.get().document["nodes"][0]["settings"][
                    "cell"
                ] == str(cell_id)
            else:
                assert thread.dataset_id == dataset_id and thread.experiment_id is None
            assert (
                apps.get_model("overbae", "AssistantInput").objects.get(pk=message_id).text
                == "Keep this evidence"
            )
            assert apps.get_model("overbae", "Cell").objects.get(pk=cell_id).rows == 3
            next_dataset = apps.get_model("overbae", "Dataset").objects.create(
                project_id=thread.project_id, name="New conversation"
            )
            new_thread = apps.get_model("overbae", "AssistantThread").objects.create(
                project_id=thread.project_id, dataset=next_dataset
            )
            assert new_thread.experiment_id is None

            assert apps.get_model("overbae", "EvalRun").objects.get(pk=run_id).mode == "provided"
            assert set(
                apps.get_model("overbae", "EvalScore")
                .objects.filter(run_id=run_id)
                .values_list("pk", flat=True)
            ) == set(score_ids)
            suite_after = apps.get_model("overbae", "EvalSet").objects.get(pk=suite.pk)
            assert suite_after.criteria == (criteria if "criteria" in suite_fields else None)
            if row_id:
                assert (
                    apps.get_model("overbae", "EvalRunRow").objects.get(pk=row_id).error
                    == "scoring failed: another retained failure"
                )
                assert (
                    apps.get_model("overbae", "EvalRunRow").objects.get(pk=row_id).score_error
                    == "retained scoring error"
                )
        with database.cursor() as cursor:
            columns = {
                col.name
                for col in database.introspection.get_table_description(
                    cursor, "overbae_assistantthread"
                )
            }
            assert {"dataset_id", "experiment_id"} <= columns
