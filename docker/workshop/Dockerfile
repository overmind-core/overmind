FROM python:3.13.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    TIKTOKEN_CACHE_DIR=/opt/overmind-runtime/tokenizers
COPY docker/workshop/requirements.txt docker/workshop/requirements.lock docker/workshop/build.sh /opt/overmind-runtime/
COPY agent_runtime/__init__.py agent_runtime/session.py /opt/overmind-runtime/lib/agent_runtime/
COPY sandbox/__init__.py sandbox/package_child.py sandbox/kernel.py sandbox/script_io.py /opt/overmind-runtime/lib/sandbox/
COPY workshop_runtime/__init__.py workshop_runtime/environment.py /opt/overmind-runtime/lib/workshop_runtime/
COPY overbae/__init__.py /opt/overmind-runtime/lib/overbae/
COPY overbae/core/__init__.py overbae/core/errors.py /opt/overmind-runtime/lib/overbae/core/
COPY overbae/services/__init__.py /opt/overmind-runtime/lib/overbae/services/
COPY overbae/services/datasets/__init__.py overbae/services/datasets/package_contract.py overbae/services/datasets/pipeline_graph.py /opt/overmind-runtime/lib/overbae/services/datasets/
COPY modal_shared/__init__.py modal_shared/decisions.py /opt/overmind-runtime/lib/modal_shared/
RUN /bin/sh /opt/overmind-runtime/build.sh
WORKDIR /workspace
