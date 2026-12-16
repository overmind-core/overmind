import json
import os
import subprocess

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from overbae.core.utils import fingerprint
from overbae.services.platform_operations import OPERATIONS
from workflows.research import TASK_QUEUE as RESEARCH_QUEUE
from workflows.workshop import TASK_QUEUE as WORKSHOP_QUEUE
from workshop_runtime import environment

VERIFY = """
import json, os, sys
sys.dont_write_bytecode = True
def guard(event, args):
    if event.startswith(('socket.', 'urllib.')):
        raise PermissionError('Offline profile inspection forbids network access')
    if event in {'os.remove', 'os.rename', 'os.mkdir', 'os.rmdir', 'os.chmod', 'os.chown', 'os.truncate'}:
        raise PermissionError('Offline profile inspection forbids filesystem mutation')
    if event == 'open':
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in 'wax+')) or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            raise PermissionError('Offline profile inspection forbids file writes')
sys.addaudithook(guard)
from workshop_runtime.environment import doctor
report = doctor()
report['offline_assets'] = False
if report['ready']:
    try:
        import tiktoken
        report['offline_assets'] = all(tiktoken.get_encoding(name).encode('offline') for name in ('cl100k_base', 'o200k_base'))
    except Exception as error:
        report['ready'] = False
        report['mismatches']['offline_assets'] = {'error': type(error).__name__}
print(json.dumps(report))
"""


class Command(BaseCommand):
    help = "Inspect declared agent runtime contracts and optional installed offline profile. Starts no work."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--verify-profile", action="store_true")

    def handle(self, *args, **options):
        report = {
            "schema_version": 1,
            "configuration_ready": False,
            "worker_liveness": "unknown",
            "workflows": {
                "AgentTaskWorkflow": RESEARCH_QUEUE,
                "ResearchAgentWorkflow": RESEARCH_QUEUE,
                "WorkshopTaskWorkflow": WORKSHOP_QUEUE,
            },
            "research_image": settings.RESEARCH_DOCKER_IMAGE,
            "operations": {
                name: {"fingerprint": fingerprint(op.contract()), "execution": op.execution}
                for name, op in sorted(OPERATIONS.items())
            },
            "installed_profile": None,
        }
        try:
            report["declared_profile"] = environment.identity()
            report["configuration_ready"] = True
            if options["verify_profile"]:
                child = subprocess.run(
                    [str(environment.PYTHON), "-I", "-c", VERIFY],
                    env={
                        "PATH": str(environment.PYTHON.parent) + os.pathsep + os.defpath,
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "TIKTOKEN_CACHE_DIR": str(environment.ROOT / "tokenizers"),
                        "OVERMIND_RUNTIME_MANIFEST": os.environ.get(
                            "OVERMIND_RUNTIME_MANIFEST", str(environment.ROOT / "manifest.json")
                        ),
                        "MPLCONFIGDIR": str(environment.ROOT / "matplotlib"),
                    },
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if child.returncode:
                    raise RuntimeError("Installed profile verification failed")
                installed = json.loads(child.stdout.splitlines()[-1])
                if not isinstance(installed, dict):
                    raise ValueError("Installed profile verification returned an invalid report")
                report["installed_profile"] = installed
                report["configuration_ready"] = (
                    installed.get("ready") is True
                    and installed.get("identity") == report["declared_profile"]
                )
        except (OSError, RuntimeError, ValueError, IndexError, subprocess.TimeoutExpired) as error:
            report["configuration_ready"] = False
            report["error"] = type(error).__name__
        self.stdout.write(json.dumps(report, sort_keys=True))
        if not report["configuration_ready"]:
            raise CommandError("Agent runtime inspection failed")
