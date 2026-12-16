import pytest
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from migration_replay import scratch_database

pytestmark = pytest.mark.covers("migrations")


def test_chat_tasks_retain_authority_and_messages_when_moved_to_events(django_db_blocker):
    before = [("overbae", "0102_agent_automation_invocations")]
    after = [("overbae", "0103_agent_event_ingress")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        state = executor.loader.project_state(before).apps
        user = state.get_model("overbae", "User").objects.create(email="agent@example.com")
        project = state.get_model("overbae", "Project").objects.create(name="P", slug="p")
        chats = state.get_model("overbae", "AgentChat").objects
        old_tasks = state.get_model("overbae", "AgentTask").objects
        messages = state.get_model("overbae", "AgentChatMessage").objects
        identifiers = []
        for key in ["one", "two"]:
            chat = chats.create(project=project, created_by=user, request_key=key)
            task = old_tasks.create(
                chat=chat,
                request_key="same-key",
                fingerprint="a" * 64,
                objective="Inspect",
                instructions="Inspect",
                deadline=timezone.now(),
            )
            messages.create(
                chat=chat,
                task=task,
                request_key="same-message",
                fingerprint="b" * 64,
                role="user",
                text="Inspect",
            )
            identifiers.append(task.pk)
        executor = MigrationExecutor(database)
        executor.migrate(after)
        state = executor.loader.project_state(after).apps
        rows = list(
            state.get_model("overbae", "AgentTask")
            .objects.filter(pk__in=identifiers)
            .select_related("event")
        )
        assert len(rows) == 2
        for task in rows:
            assert task.project_id == project.pk
            assert task.created_by_id == user.pk
            assert task.event.project_id == project.pk
            assert task.event.payload == {"objective": "Inspect"}
            assert task.messages.get().text == "Inspect"
        assert rows[0].request_key != rows[1].request_key


def test_pending_agent_questions_survive_decision_migration(django_db_blocker):
    from datetime import timedelta

    before = [("overbae", "0103_agent_event_ingress")]
    after = [("overbae", "0104_agent_task_decisions")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        user = apps.get_model("overbae", "User").objects.create(email="pending@example.com")
        project = apps.get_model("overbae", "Project").objects.create(name="P", slug="p")
        event = apps.get_model("overbae", "AgentEvent").objects.create(
            project=project,
            created_by=user,
            source="signal",
            source_id="event",
            fingerprint="a" * 64,
            payload={},
        )
        task = apps.get_model("overbae", "AgentTask").objects.create(
            project=project,
            created_by=user,
            event=event,
            request_key="task",
            fingerprint="a" * 64,
            objective="Inspect",
            instructions="Inspect",
            state="waiting",
            result={"waiting": "input", "question": "Which workload?"},
            deadline=timezone.now() + timedelta(hours=1),
        )
        run = apps.get_model("overbae", "AgentRun").objects.create(
            task=task, step=1, lease_until=timezone.now(), state="accepted"
        )
        action = apps.get_model("overbae", "AgentAction").objects.create(
            run=run, operation="ask", arguments={"text": "Which workload?"}, state="succeeded"
        )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        apps = executor.loader.project_state(after).apps
        decision = apps.get_model("overbae", "AgentDecisionRequest").objects.get(task_id=task.pk)
        assert decision.action_id == action.pk
        assert decision.state == "pending"
        assert decision.questions[0]["question"] == "Which workload?"


def test_trigger_owner_backfill_requires_existing_project_membership(django_db_blocker):
    before = [("overbae", "0106_agent_trigger_subscriptions")]
    after = [("overbae", "0107_agent_trigger_owner_membership")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        project = apps.get_model("overbae", "Project").objects.create(name="P", slug="p")
        member, former = [
            apps.get_model("overbae", "User").objects.create(email=email)
            for email in ("member@example.com", "former@example.com")
        ]
        membership = apps.get_model("overbae", "ProjectMembership").objects.create(
            project=project, user=member
        )
        for user in [member, former]:
            apps.get_model("overbae", "AgentSubscription").objects.create(
                project=project,
                created_by=user,
                request_key=str(user.pk),
                source="schedule",
                objective="Inspect",
            )
        executor = MigrationExecutor(database)
        executor.migrate(after)
        rows = (
            executor.loader.project_state(after)
            .apps.get_model("overbae", "AgentSubscription")
            .objects
        )
        assert dict(rows.values_list("created_by_id", "owner_membership_id")) == {
            member.pk: membership.pk,
            former.pk: None,
        }


def test_retired_mandate_stops_its_task_tree_and_keeps_independent_roles(django_db_blocker):
    before = [("overbae", "0111_retire_experiment_admission")]
    after = [("overbae", "0112_retire_workflow_task_grants")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        user = apps.get_model("overbae", "User").objects.create(email="owner@example.com")
        project = apps.get_model("overbae", "Project").objects.create(name="P", slug="p")
        event = apps.get_model("overbae", "AgentEvent").objects.create(
            project=project,
            created_by=user,
            source="request",
            source_id="request",
        )
        tasks = apps.get_model("overbae", "AgentTask").objects

        def admit(key, **fields):
            return tasks.create(
                project=project,
                created_by=user,
                event=event,
                request_key=key,
                deadline=timezone.now(),
                **fields,
            )

        lead = admit("lead")
        child = admit("child", root=lead, parent=lead, grant={"requested_automation": "binding"})
        finished = admit(
            "finished", root=lead, parent=lead, state="succeeded", result={"evidence": ["retained"]}
        )
        other = admit("other", grant={"requested_automation": None})
        executor = MigrationExecutor(database)
        executor.migrate(after)
        for task in (lead, child, finished, other):
            task.refresh_from_db()
        assert (
            lead.state == child.state == "cancelled"
            and child.result["reason"] == "automation_retired"
        )
        assert finished.state == "succeeded" and finished.result == {"evidence": ["retained"]}
        assert other.state == "queued"


def test_retiring_interactive_waits_preserves_receipts_without_dispatch(django_db_blocker):
    before = [("overbae", "0112_retire_workflow_task_grants")]
    after = [("overbae", "0113_close_interactive_waits")]
    with scratch_database(django_db_blocker) as database:
        executor = MigrationExecutor(database)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        project = apps.get_model("overbae", "Project").objects.create(name="P", slug="p")
        user = apps.get_model("overbae", "User").objects.create(email="owner@example.com")
        event = apps.get_model("overbae", "AgentEvent").objects.create(
            project=project, created_by=user, source="signal", source_id="event"
        )
        rows = []
        for state in ["pending", "answered"]:
            task = apps.get_model("overbae", "AgentTask").objects.create(
                project=project,
                created_by=user,
                event=event,
                request_key=state,
                deadline=timezone.now(),
                state="waiting",
            )
            run = apps.get_model("overbae", "AgentRun").objects.create(
                task=task, step=1, lease_until=timezone.now(), state="accepted"
            )
            action = apps.get_model("overbae", "AgentAction").objects.create(
                run=run, operation="capture_selection", state="succeeded"
            )
            decision = apps.get_model("overbae", "AgentDecisionRequest").objects.create(
                task=task, action=action, state=state, kind="approval"
            )
            task.result = (
                {"decision": str(decision.pk)} if state == "pending" else {"waiting": "capture"}
            )
            task.save()
            rows.append((task, decision))
        MigrationExecutor(database).migrate(after)
        for task, decision in rows:
            task.refresh_from_db()
            decision.refresh_from_db()
        pending, answered = rows
        assert pending[0].state == "failed" and pending[0].result["reason"] == "unmet_prerequisite"
        assert pending[1].state == "cancelled"
        assert answered[0].result == {"waiting": "capture"} and answered[1].state == "answered"
        assert not apps.get_model("overbae", "AgentWake").objects.exists()


def test_retired_preparation_releases_prelaunch_leases_and_preserves_launched_runs(
    django_db_blocker,
):
    before = [("overbae", "0114_remove_dataset_intent")]
    after = [("overbae", "0115_retire_prelaunch_training_experiments")]
    with scratch_database(django_db_blocker) as db:
        executor = MigrationExecutor(db)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        project = apps.get_model("overbae", "Project").objects.create(
            name="Archive", slug="archive"
        )
        groups = apps.get_model("overbae", "TrainingExperiment").objects
        for state in (
            "draft",
            "preparing",
            "prepared",
            "preparation_failed",
            "training",
            "completed",
        ):
            groups.create(
                project=project,
                state=state,
                name=state,
                request_key=state,
                lease_until=timezone.now(),
                protocol={"source": "retained"},
            )
        MigrationExecutor(db).migrate(after)
        assert set(
            groups.filter(state="retired", lease_until=None).values_list("name", flat=True)
        ) == {"draft", "preparing", "prepared", "preparation_failed"}
        assert set(groups.exclude(state="retired").values_list("state", flat=True)) == {
            "training",
            "completed",
        }
        assert groups.filter(protocol={"source": "retained"}).count() == 6
