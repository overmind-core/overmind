from uuid import UUID

from procrastinate import RetryStrategy

from overbae.jobs import task

AT_PROVIDER = RetryStrategy(max_attempts=10, linear_wait=60)


@task("interactive", recheck=120, about="AssistantThread.project")
def run_turn(thread_id):
    # Lazy: the turn reaches the MCP catalog, which imports the serializers that import tasks.
    from overbae.services.assistant import turn

    return turn.run(thread_id)


@task("interactive", about="Project.id")
def stop_kernel(project_id, thread_id, turn):
    """End the kernel of the turn that was stopped, also during a cell: that turn gets its
    answer and sees the stop. A later turn's kernel is left alone."""
    from overbae.models import AssistantThread
    from overbae.services import workspaces

    if AssistantThread.objects.filter(pk=thread_id, turn=turn, state="running").exists():
        workspaces.provider().stop(project_id, UUID(thread_id).hex)


@task("background", retry=AT_PROVIDER, about="Project.id")
def forget_workspace_data(project_id, data, conversations):
    """A deleted dataset's copies leave its project's workspace, also at a hosted provider."""
    from overbae.services import workspaces

    workspaces.provider().forget(project_id, data, conversations)


@task("background", retry=AT_PROVIDER, about="Project.id")
def remove_workspace(project_id):
    """A deleted project's workspace goes with it, also at a hosted provider."""
    from overbae.services import workspaces

    workspaces.provider().remove(project_id)
