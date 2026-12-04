FROM python:3.13.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENHANDS_SUPPRESS_BANNER=1 TZ=UTC PYTHONSAFEPATH=1 \
    LITELLM_LOCAL_MODEL_COST_MAP=True
COPY docker/research/requirements.lock /opt/runtime/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /opt/runtime/requirements.lock \
    && useradd --uid 10001 --create-home runner \
    && mkdir /state /work \
    && chown runner:runner /state /work
COPY agent_runtime /opt/runtime/agent_runtime
COPY docker/research/OPENHANDS-LICENSE /opt/runtime/OPENHANDS-LICENSE
ENV PYTHONPATH=/opt/runtime HOME=/home/runner
USER 10001:10001
WORKDIR /opt/runtime
ENTRYPOINT ["python"]
