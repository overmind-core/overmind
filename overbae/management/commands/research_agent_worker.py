import asyncio
import signal
from datetime import timedelta

from django.core.management.base import BaseCommand
from temporalio.worker import Worker

from overbae.core import temporal
from overbae.services import research_orchestration
from overbae.services.agents import delivery
from workflows.agents import AgentTaskWorkflow
from workflows.research import TASK_QUEUE, ResearchAgentWorkflow


class Command(BaseCommand):
    help = "Run research agents: each agent's bursts of turns are activities of its workflow."

    def handle(self, *args, **options):
        asyncio.run(self.serve())

    async def serve(self):
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stopping.set)
        async with Worker(
            await temporal.connect(),
            task_queue=TASK_QUEUE,
            workflows=[ResearchAgentWorkflow, AgentTaskWorkflow],
            activities=[
                delivery.advance_activity,
                research_orchestration.advance_activity,
                research_orchestration.fence_activity,
            ],
            max_concurrent_activities=16,
            graceful_shutdown_timeout=timedelta(minutes=6),
        ):
            await stopping.wait()
