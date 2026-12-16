import json
import os
import subprocess
from pathlib import Path

import pytest
from test_sandbox_packages import COPY, run_package

from sandbox.packages import runtime_id
from workshop_runtime import environment

pytestmark = pytest.mark.covers("sandbox")


def container(image, code, interpreter="python"):
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--entrypoint",
            interpreter,
            image,
            "-c",
            code,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def test_cold_profile_matches_installed_code_and_offline_assets():
    report = container(
        os.environ.get("WORKSHOP_TEST_IMAGE", "overmind-workshop-runtime-test"),
        """import json, sys, tiktoken
from workshop_runtime.environment import doctor
report = doctor()
report['executable'] = sys.executable
report['encodings'] = {name: tiktoken.get_encoding(name).encode('offline')
                       for name in ('cl100k_base', 'o200k_base')}
print(json.dumps(report))
""",
        str(environment.PYTHON),
    )
    assert report["ready"], report
    assert report["executable"] == str(environment.PYTHON)
    assert all(report["encodings"].values())


@pytest.mark.covers("boot")
def test_application_and_worker_import_with_trimmed_dependencies():
    report = container(
        os.environ.get("SANDBOX_TEST_IMAGE", "overmind-dev"),
        """import os, json, importlib.util
for key in ('SANDBOX_TOKEN', 'OPENROUTER_API_KEY', 'MODAL_TOKEN_ID', 'MODAL_TOKEN_SECRET',
            'INFERENCE_API_KEY', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',
            'AWS_BUCKET_NAME', 'HF_TOKEN'):
    os.environ[key] = 'offline-test'
os.environ.update(SANDBOX_URL='http://127.0.0.1:1', INFERENCE_API_URL='http://127.0.0.1:1',
                  MODAL_ENVIRONMENT='test', DJANGO_SETTINGS_MODULE='overbae.settings')
import django
django.setup()
from overbae.asgi import application
from overbae.celery import app
assert application is not None and app is not None
assert importlib.util.find_spec('truss') is None
assert importlib.util.find_spec('langgraph') is None
print(json.dumps({'api':True, 'worker':True}))
""",
    )
    assert report == {"api": True, "worker": True}


def test_server_executes_packages_in_advertised_profile(sandbox_server):
    code = """import sys, importlib.util, subprocess
from workshop_runtime.environment import identity
assert sys.executable == '/opt/overmind-runtime/venv/bin/python', sys.executable
assert importlib.util.find_spec('django') is None
assert identity() == EXPECTED
child = subprocess.run(['python', '-c', 'import sys; print(sys.executable)'], capture_output=True, text=True, check=True)
assert child.stdout.strip() == sys.executable, child.stdout
""".replace("EXPECTED", repr(runtime_id()))
    status, result, _ = run_package(sandbox_server, code + COPY)
    assert status == 200 and result["ok"], result


def test_identity_uses_selected_profile_and_rejects_missing_manifest(tmp_path, monkeypatch):
    selected = environment.selected_manifest()
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(selected))
    monkeypatch.setenv("OVERMIND_RUNTIME_MANIFEST", str(path))
    original = runtime_id()
    (tmp_path / "uv.lock").write_text("unrelated API/test dependency change")
    assert runtime_id() == original
    selected["files"]["sandbox/package_child.py"] = "changed runner"
    path.write_text(json.dumps(selected))
    changed = runtime_id()
    assert changed != original
    selected["packages"]["pandas"] = "different dependency"
    path.write_text(json.dumps(selected))
    assert runtime_id() not in {original, changed}
    path.unlink()
    with pytest.raises(RuntimeError, match="unavailable"):
        runtime_id()


def test_modal_kernel_children_use_the_same_profile_with_a_base_image_path():
    result = container(
        os.environ.get("WORKSHOP_TEST_IMAGE", "overmind-workshop-runtime-test"),
        """import json, os, subprocess
from pathlib import Path
from workshop_runtime.environment import LIB, PYTHON
data = Path('/workspace/data')
data.mkdir()
code = "import sys, subprocess, json; print(json.dumps([sys.executable, subprocess.check_output(['python', '-c', 'import sys; print(sys.executable)'], text=True).strip()]))"
command = [str(PYTHON), '-I', '-S', str(LIB/'sandbox/kernel.py'), 'cell', '/workspace/work', str(data), json.dumps({'readable':[str(data)], 'rlimits':{}})]
result = subprocess.run(command, input=json.dumps({'code':code, 'timeout':20}), text=True, capture_output=True, env={**os.environ, 'PATH':'/usr/local/bin:/usr/bin:/bin'}, check=True)
reply = json.loads(result.stdout)['reply']
assert reply['ok'], reply
print(reply['output'].strip())
""",
        str(environment.PYTHON),
    )
    assert result == [str(environment.PYTHON)] * 2


@pytest.mark.covers("work-once")
def test_packaged_session_retains_execution_and_files_after_supervisor_restart():
    result = container(
        os.environ.get("WORKSHOP_TEST_IMAGE", "overmind-workshop-runtime-test"),
        """import json, os, signal, time
from pathlib import Path
from uuid import uuid4
from agent_runtime.session import ensure, request
root = Path('/workspace/test')
first = ensure(root)
execution = str(uuid4())
code = "import sys; assert sys.executable == '/opt/overmind-runtime/venv/bin/python'; open('kept.txt','w').write('retained'); print('done')"
request(root, {'operation':'submit', 'execution':execution, 'code':code, 'timeout':20})
def settle():
    end = time.monotonic() + 30
    while time.monotonic() < end:
        result = request(root, {'operation':'status', 'execution':execution})
        if result['state'] == 'completed': return result
        time.sleep(.05)
    raise AssertionError('execution did not settle')
completed = settle()
os.kill(first['supervisor_pid'], signal.SIGTERM)
end = time.monotonic() + 10
while time.monotonic() < end:
    try: os.kill(first['supervisor_pid'], 0)
    except ProcessLookupError: break
    time.sleep(.05)
second = ensure(root)
retained = request(root, {'operation':'status', 'execution':execution})
assert retained == completed, (retained, completed)
assert (root/'work/kept.txt').read_text() == 'retained'
request(root, {'operation':'close'})
print(json.dumps({'retained':retained['state'], 'restarted':first['supervisor_pid'] != second['supervisor_pid']}))
""",
        str(environment.PYTHON),
    )
    assert result == {"retained": "completed", "restarted": True}


def test_packaged_workspace_keeps_sources_and_supervisor_private_from_code():
    result = container(
        os.environ.get("WORKSHOP_TEST_IMAGE", "overmind-workshop-runtime-test"),
        """import base64, hashlib, json, os, time
from pathlib import Path
from uuid import uuid4
from agent_runtime.session import ensure, request, stage_input, file_request
root = Path('/workspace/confined')
os.environ['OPENROUTER_API_KEY'] = 'test-not-for-kernel'
ensure(root)
transfer = str(uuid4())
data = b'original'
(root/'.session'/('transfer-'+transfer)).write_bytes(data)
stage_input(root, {'path':'source.txt','transfer':transfer,'sha256':hashlib.sha256(data).hexdigest(),'bytes':len(data)})
execution = str(uuid4())
code = '''import os, socket
from pathlib import Path
assert 'OPENROUTER_API_KEY' not in os.environ
assert Path('data/source.txt').read_bytes() == b'original'
for attempt in (lambda: Path('data/source.txt').write_text('changed'), lambda: Path('../.session').iterdir().__next__()):
    try: attempt()
    except PermissionError: continue
    raise AssertionError('confinement escaped')
try: socket.create_connection(('203.0.113.1',443),timeout=.1)
except OSError: pass
else: raise AssertionError('external network reached')
Path('report.txt').write_text('checked')
print('verified')
'''
request(root, {'operation':'submit','execution':execution,'code':code,'timeout':20})
end = time.monotonic()+30
while time.monotonic()<end:
    status = request(root, {'operation':'status','execution':execution})
    if status['state']=='completed': break
    time.sleep(.05)
assert status['state']=='completed' and status['exit_code']==0, status
log = file_request(root, {'operation':'log','execution':execution})
assert b'verified' in base64.b64decode(log['base64'])
assert (root/'inputs/source.txt').read_bytes()==data
request(root, {'operation':'close'})
print(json.dumps({'confined':True,'log_retained':True}))
""",
        str(environment.PYTHON),
    )
    assert result == {"confined": True, "log_retained": True}


@pytest.mark.covers("recovery")
def test_research_image_dispatches_and_resumes_journal_across_processes():
    source = Path(__file__).with_name("runtime_research_probe.py").read_text()
    code = (
        "from pathlib import Path; import runpy; "
        f"Path('/tmp/probe.py').write_text({source!r}); "
        "runpy.run_path('/tmp/probe.py', run_name='__main__')"
    )
    assert container(
        os.environ.get("RESEARCH_TEST_IMAGE", "overmind-research-runtime-test"), code
    ) == {"passed": True, "dispatches": 2}


@pytest.mark.parametrize("corrupt, selected", [(False, False), (True, False), (False, True)])
def test_profile_diagnostics_never_download_or_repair_assets(corrupt, selected):
    code = """from pathlib import Path
import hashlib, json, os
from io import StringIO
for key in ('SANDBOX_TOKEN', 'OPENROUTER_API_KEY', 'MODAL_TOKEN_ID', 'MODAL_TOKEN_SECRET',
            'INFERENCE_API_KEY', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',
            'AWS_BUCKET_NAME', 'HF_TOKEN'):
    os.environ[key] = 'offline-test'
os.environ.update(SANDBOX_URL='http://127.0.0.1:1', INFERENCE_API_URL='http://127.0.0.1:1',
                  MODAL_ENVIRONMENT='test', DJANGO_SETTINGS_MODULE='overbae.settings')
import django
django.setup()
from django.core.management import call_command
from django.core.management.base import CommandError
from workshop_runtime.environment import selected_manifest
cache = Path('/opt/overmind-runtime/tokenizers')
files = list(cache.iterdir())
"""
    if corrupt:
        code += "files[0].write_bytes(b'corrupt asset')\n"
    if selected:
        code += """manifest = selected_manifest()
manifest['packages']['polars'] = 'unavailable'
path = Path('/tmp/selected-manifest.json')
path.write_text(json.dumps(manifest))
os.environ['OVERMIND_RUNTIME_MANIFEST'] = str(path)
"""
    code += """original = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
output = StringIO()
try:
    call_command('inspect_agent_runtime', verify_profile=True, stdout=output)
except CommandError:
    pass
report = json.loads(output.getvalue())
report['assets_unchanged'] = original == {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
print(json.dumps(report))
"""
    report = container(os.environ.get("SANDBOX_TEST_IMAGE", "overmind-dev"), code)
    assert report["assets_unchanged"]
    assert report["configuration_ready"] is (not corrupt and not selected), report
    assert report["installed_profile"]["ready"] is (not corrupt and not selected), report
    if not corrupt and not selected:
        assert report["installed_profile"]["identity"] == report["declared_profile"]
        assert report["installed_profile"]["offline_assets"]
