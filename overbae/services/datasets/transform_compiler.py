"""A transform spec written out as a retained pipeline package.

The package is a fixed program and a plan for it. The same spec over the same source columns
gives the same bytes, so saving it twice keeps one package.
"""

import io
import json
import zipfile
from pathlib import Path

from overbae.services.datasets import (
    column_profile,
    pipeline_packages,
    store,
    transform_program,
    transform_spec,
)

PROGRAM = Path(transform_program.__file__).read_text()
ENTRYPOINT = "transform.py"


def select(spec, read):
    """One query over the source: the label as stored, each input and each group key."""
    quote = store.quote_identifier
    columns = [
        quote(store.SOURCE_ROW),
        f"CAST({quote(spec.target.column)} AS VARCHAR) AS {quote(transform_program.TARGET)}",
        *(f"({item.sql}) AS {quote(item.name)}" for item in (*spec.inputs, *spec.group_keys)),
    ]
    where = f" WHERE ({spec.filter})" if spec.filter else ""
    return f"SELECT {', '.join(columns)} FROM source{where} ORDER BY {quote(store.SOURCE_ROW)}"


def compile_package(spec, cell, *, profile=None):
    columns = transform_spec.source_columns(cell)
    read = transform_spec.lineage(spec, columns, profile)
    used = {spec.target.column, *(name for names in read.values() for name in names)}
    plan = {
        "spec": spec.model_dump(mode="json"),
        "columns": {column["name"]: column["type"] for column in columns if column["name"] in used},
        "select": select(spec, read),
        "reads": read,
    }
    manifest = {
        "version": 1,
        "runtime": pipeline_packages.runtime_id(),
        "steps": [
            {
                "name": "Prepare",
                "entrypoint": ENTRYPOINT,
                "input_schema": dict.fromkeys(sorted(used), "any"),
                "output_schema": {
                    store.SOURCE_ROW: "integer",
                    "decision": "object",
                    **{item.name: "any" for item in spec.group_keys},
                },
                "consumer": spec.consumer,
                # Every expression of a spec reads one row.
                "batch_rows": store.PART_ROWS,
            }
        ],
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in (
            ("manifest.json", json.dumps(manifest, sort_keys=True)),
            ("plan.json", json.dumps(plan, sort_keys=True, ensure_ascii=False, indent=1)),
            (ENTRYPOINT, PROGRAM),
        ):
            # A fixed timestamp: the archive's bytes depend on its contents alone.
            archive.writestr(zipfile.ZipInfo(name), content)
    return stream.getvalue(), read


def build(spec, cell):
    return compile_package(spec, cell, profile=column_profile.of(cell))
