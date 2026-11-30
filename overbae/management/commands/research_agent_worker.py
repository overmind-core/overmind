import asyncio

from django.core.management.base import BaseCommand
from temporalio.worker import Worker

from agent_runtime.research_workflow import TASK_QUEUE, ResearchAgentWorkflow
from overbae.services import research_orchestration


class Command(BaseCommand):
    help = "Run research agents: each agent's turns execute as activities of its workflow."

    def handle(self, *args, **options):
        asyncio.run(self.serve())

    async def serve(self):
        async with Worker(
            await research_orchestration.connect(),
            task_queue=TASK_QUEUE,
            workflows=[ResearchAgentWorkflow],
            activities=[
                research_orchestration.advance_activity,
                research_orchestration.fence_activity,
            ],
            max_concurrent_activities=16,
        ):
            await asyncio.Event().wait()
