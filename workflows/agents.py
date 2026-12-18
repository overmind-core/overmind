from contextlib import suppress
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy


@workflow.defn
class AgentTaskWorkflow:
    def __init__(self):
        self.woken = False

    @workflow.signal
    def wake(self):
        self.woken = True

    @workflow.run
    async def run(self, task: str) -> dict:
        while True:
            self.woken = False
            result = await workflow.execute_activity(
                "agent_task_advance",
                task,
                start_to_close_timeout=timedelta(minutes=6),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=5), maximum_interval=timedelta(seconds=30)
                ),
            )
            if result["terminal"]:
                return result
            if result["wait"]:
                deadline = result.get("wake_deadline")
                # Only lease contention needs a short retry. External work signals this workflow.
                timeout = max(0, deadline - workflow.now().timestamp()) if deadline else 30
                with suppress(TimeoutError):
                    await workflow.wait_condition(
                        lambda: self.woken, timeout=timedelta(seconds=timeout)
                    )
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(task)
