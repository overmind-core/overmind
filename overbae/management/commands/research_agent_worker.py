import asyncio

from django.core.management.base import BaseCommand
from temporalio.worker import Worker

from overbae.core import temporal
from overbae.services import research_orchestration
from workflows.research import TASK_QUEUE, ResearchAgentWorkflow


class Command(BaseCommand):
    help = "Run research agents: each agent's bursts of turns are activities of its workflow."

    def handle(self, *args, **options):
        asyncio.run(self.serve())

    async def serve(self):
        async with Worker(
            await temporal.connect(),
            task_queue=TASK_QUEUE,
            workflows=[ResearchAgentWorkflow],
            activities=[
                research_orchestration.advance_activity,
                research_orchestration.fence_activity,
            ],
            max_concurrent_activities=16,
        ):
            await asyncio.Event().wait()
