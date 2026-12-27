import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from overbae.services.datasets import store
from sandbox import execute, packages
from sandbox.protocol import HeaderReader, header_bytes

pytestmark = pytest.mark.covers("sandbox")

# Every pinned library, used the way a step uses it: a library that cannot reach a file it
# needs under the step's confinement may abort the whole process, not raise.
LIBRARY_USE = """\
import multiprocessing, subprocess, sys, tempfile
import bs4, datasketch, dateutil.parser, duckdb, emoji, ftfy, jellyfish, jsonschema
import langcodes, langdetect, Levenshtein, lxml.etree, markdownify, matplotlib, numpy, pandas
import PIL.Image, pyarrow.parquet, pytz, rapidfuzz.fuzz, regex, scipy.stats, simhash
import sklearn.ensemble, unidecode, wordfreq, yaml
matplotlib.use("Agg")
import matplotlib.pyplot as plt

frame = pandas.DataFrame({"x": numpy.arange(200) % 7, "y": numpy.arange(200) % 2})
frame.to_parquet("check.parquet")
assert len(pandas.read_parquet("check.parquet")) == pyarrow.parquet.read_table("check.parquet").num_rows
database = duckdb.connect("check.duckdb")
database.register("frame", frame)
database.execute("create table kept as select * from frame order by x")
assert database.execute("select count(*) from kept").fetchone()[0] == 200
database.close()
sklearn.ensemble.RandomForestClassifier(n_estimators=8, n_jobs=2).fit(frame[["x"]], frame["y"])
scipy.stats.pearsonr(frame["x"], frame["y"])
plt.plot(frame["x"])
plt.title("check")
plt.savefig("check.png")
PIL.Image.open("check.png").verify()
assert markdownify.markdownify(str(bs4.BeautifulSoup("<b>x</b>", "lxml")))
lxml.etree.fromstring("<a><b/></a>")
yaml.safe_load("a: 1")
regex.findall(r"\\p{L}+", "wörld")
rapidfuzz.fuzz.ratio("ab", "ac"), jellyfish.jaro_similarity("ab", "ac"), Levenshtein.distance("ab", "ac")
ftfy.fix_text("wÃ¶rld"), unidecode.unidecode("wörld"), emoji.demojize("\\U0001F44D")
langcodes.standardize_tag("en-us"), langdetect.detect("This is an English sentence.")
wordfreq.word_frequency("the", "en"), simhash.Simhash("some text").value
datasketch.MinHash().update(b"a")
jsonschema.validate({"a": 1}, {"type": "object"})
dateutil.parser.parse("2026-01-02"), pytz.timezone("Europe/London")
with multiprocessing.Pool(2) as pool:
    assert pool.map(abs, [-1, -2]) == [1, 2]
child = subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, text=True)
assert child.stdout == "1\\n", child
tempfile.NamedTemporaryFile().close()
"""


def run_package(
    sandbox_server, code, *, limits=None, runtime=None, files=None, rows=None, batch_rows=None
):
    url, token = sandbox_server
    package = json.dumps(files or {"step.py": code}).encode()
    rows = rows or [{"source_row": 0, "value": 9007199254740993}]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "input.parquet"
        store.write_rows(path, rows)
        source = path.read_bytes()
    header = {
        "mode": "package",
        "runtime": runtime or packages.runtime_id(),
        "entrypoint": "step.py",
        "parameters": {},
        "package_bytes": len(package),
        "input_bytes": len(source),
        "rows": len(rows),
        "limits": limits or {"seconds": 20},
        **({"batch_rows": batch_rows} if batch_rows else {}),
    }
    response = httpx.post(
        url + "/v1/run",
        content=header_bytes(header) + package + source,
        headers={"Authorization": f"Bearer {token}"},
        timeout=180,
    )
    if response.status_code != 200:
        return response.status_code, response.json(), b""
    reader = HeaderReader()
    payload = reader.feed(response.content)
    while reader.header and "progress" in reader.header:
        reader = HeaderReader()
        payload = reader.feed(payload)
    return response.status_code, reader.finish(), payload


isolated = pytest.mark.skipif(
    sys.platform != "darwin" and os.environ.get("SANDBOX_CONTAINER_TESTS") != "1",
    reason="Requires the root sandbox container on an internal network",
)


COPY = "import pathlib,sys\npathlib.Path(sys.argv[2]).write_bytes(pathlib.Path(sys.argv[1]).read_bytes())\n"


def test_package_runs_on_isolated_service_with_exact_rows_and_nested_modules(sandbox_server):
    code = "from nested.helper import copy\ncopy()\n"
    helper = "def copy():\n " + COPY.replace("\n", "\n ").rstrip() + "\n"
    status, result, payload = run_package(
        sandbox_server, code, files={"step.py": code, "nested/helper.py": helper}
    )
    assert status == 200 and result["ok"], result
    assert result["exit_code"] == 0
    assert json.loads(payload)["value"] == 9007199254740993


@pytest.mark.parametrize("fail_last", [False, True])
def test_batches_run_one_after_another_in_fresh_processes_and_keep_order(sandbox_server, fail_last):
    code = """import json, pathlib, sys
rows = [json.loads(line) for line in open(sys.argv[1])]
if FAIL and rows[0]["source_row"] == 8:
    raise SystemExit(1)
seen = pathlib.Path("seen").exists()
pathlib.Path("seen").write_text("x")
# No final newline: each batch's last row must not join the next batch's first.
with open(sys.argv[2], "w") as output:
    output.write("\\n".join(json.dumps({**r, "batch": len(rows), "seen": seen}) for r in rows))
""".replace("FAIL", str(fail_last))
    status, result, payload = run_package(
        sandbox_server, code, rows=[{"source_row": i} for i in range(11)], batch_rows=4
    )
    assert status == 200
    if fail_last:
        assert not result["ok"] and payload == b""
        return
    assert result["ok"], result
    rows = [json.loads(line) for line in payload.splitlines()]
    assert [row["source_row"] for row in rows] == list(range(11))
    assert [row["batch"] for row in rows] == [4] * 8 + [3] * 3
    assert not any(row["seen"] for row in rows)


def test_a_package_sees_no_other_process_and_opens_no_network_socket(sandbox_server):
    code = """import os, socket
for attempt in (lambda: os.listdir('/proc'), lambda: open('/proc/1/cmdline'), socket.socket):
    try:
        attempt()
    except PermissionError:
        continue
    raise AssertionError('allowed')
"""
    _, result, _ = run_package(sandbox_server, code + COPY)
    assert result["ok"], result


def test_runtime_mismatch_never_executes(sandbox_server):
    status, result, _ = run_package(
        sandbox_server, "raise Exception('executed')", runtime="sha256:" + "0" * 64
    )
    assert status == 400
    assert "pinned sandbox runtime" in result["error"]


@isolated
def test_restored_libraries_and_tokenizers_work_without_network(sandbox_server):
    code = (
        LIBRARY_USE
        + """
import tiktoken
assert tiktoken.get_encoding('cl100k_base').encode('Offline tokenization')
assert tiktoken.get_encoding('o200k_base').encode('Offline tokenization')
"""
    )
    _, result, _ = run_package(sandbox_server, code + COPY, limits={"seconds": 120})
    assert result["ok"], result


def test_nonzero_exit_cannot_claim_success_in_a_status_file(sandbox_server):
    status, result, payload = run_package(
        sandbox_server,
        COPY + "import json\nopen('status.json','w').write('{\"ok\":true}')\nraise SystemExit(7)\n",
    )
    assert status == 200 and not result["ok"]
    assert result["exit_code"] == 7
    assert payload == b""


@pytest.mark.parametrize(
    "make",
    [
        "os.symlink('/etc/passwd', sys.argv[2])",
        "os.mkfifo(sys.argv[2])",
        "pathlib.Path('other').write_text('x'); os.link('other', sys.argv[2])",
    ],
)
def test_unsafe_output_is_rejected_without_blocking(sandbox_server, make):
    _, result, payload = run_package(sandbox_server, "import os,sys,pathlib\n" + make)
    assert not result["ok"]
    assert "readable regular" in result["error"]
    assert payload == b""


@isolated
def test_child_has_no_credentials_or_capabilities(sandbox_server):
    code = """import os,pathlib
assert not any(k in os.environ for k in ('SANDBOX_TOKEN','DATABASE_URL','AWS_SECRET_ACCESS_KEY','OPENROUTER_API_KEY'))
assert not pathlib.Path('/var/run/docker.sock').exists()
assert not pathlib.Path('/data/media').exists()
for line in pathlib.Path('/proc/self/status').read_text().splitlines():
    if line.startswith(('CapEff:', 'CapPrm:', 'CapAmb:')):
        assert int(line.split()[1], 16) == 0
for path in ('/proc/1/environ', '/tmp/sandbox/ledger.json'):
    try:
        pathlib.Path(path).read_bytes()
    except PermissionError:
        pass
    else:
        raise AssertionError(path)
"""
    _, result, _ = run_package(sandbox_server, code + COPY)
    assert result["ok"], result


@isolated
def test_concurrent_runs_have_distinct_uids_and_private_scratch(sandbox_server):
    code = """import os,pathlib,time
try:
    list(pathlib.Path('/tmp/sandbox').iterdir())
except PermissionError:
    pass
else:
    raise AssertionError('Another run is visible')
print(os.getuid())
time.sleep(1)
"""
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: run_package(sandbox_server, code + COPY), range(2)))
    assert all(result[1]["ok"] for result in results), results
    assert len({result[1]["stdout"] for result in results}) == 2


@isolated
def test_detached_children_are_killed_before_completion(sandbox_server):
    # A survivor would leave its mark in the one folder every run can write.
    script = """import os,time
if os.fork() == 0:
    os.setsid()
    time.sleep(1.5)
    open('/dev/shm/survived', 'w').close()
    os._exit(0)
time.sleep(.3)
"""
    _, result, _ = run_package(sandbox_server, script + COPY)
    assert result["ok"], result
    probe = "import os,time\ntime.sleep(2.5)\nassert not os.path.exists('/dev/shm/survived')\n"
    _, result, _ = run_package(sandbox_server, probe + COPY)
    assert result["ok"], result


@pytest.mark.parametrize(
    "opening",
    [
        "fd=os.memfd_create('held'); write=lambda b: os.write(fd,b)",
        "f=open('held','wb'); os.unlink('held'); write=f.write",
    ],
)
@isolated
def test_unlinked_scratch_is_included_in_memory_accounting(sandbox_server, opening):
    code = (
        "import os,time\n"
        + opening
        + "\nblock=b'x'*(64*1024**2)\nfor i in range(32):\n write(block)\n time.sleep(.1)\ntime.sleep(3)\n"
    )
    _, result, _ = run_package(sandbox_server, code, limits={"seconds": 20, "memory_mb": 1024})
    assert not result["ok"], result
    assert "memory and scratch" in result["error"]


def test_resource_admission_retains_measured_expansion_and_rejects_small_caps():
    header = {
        "mode": "package",
        "input_bytes": 300 * 1024**2,
        "package_bytes": 1000,
        "limits": {"memory_mb": 512},
    }
    need = execute.need_for(header)
    assert need == int(header["input_bytes"] * 5.5) + 256 * 1024**2 + 1000
    assert "increase memory_mb" in execute.refusal(header, need, 8 * 1024**3)
