from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass

from django.conf import settings

from overbae.core.aws import boto3_client
from overbae.core.errors import InputValidationError
from overbae.sagemaker.instance_map import sagemaker_instance_type

# SageMaker adds an instance only when a new copy does not fit the GPUs already
# running. The ceiling is how many of this instance type the endpoint may launch.
_FLEET_MAX_INSTANCES = 8


@dataclass
class SageMakerDedicatedHandle:
    endpoint_name: str
    component_name: str
    gpu_type: str
    min_replicas: int
    max_replicas: int
    idle_seconds: int


def endpoint_name_for(deployment) -> str:
    return endpoint_name_for_gpu(getattr(deployment, "gpu_type", None) or "H100")


def endpoint_name_for_gpu(gpu_type: str) -> str:
    instance = sagemaker_instance_type(gpu_type or "H100", 1)
    slug = instance.removeprefix("ml.").replace(".", "-")
    return f"om-ded-{slug}"[:63]


def component_name_for(deployment, gpu_type: str | None = None) -> str:
    gpu = (gpu_type or deployment.gpu_type or "H100").replace("-", "").lower()
    return f"om-ic-{str(deployment.id).replace('-', '')[:16]}-{gpu}"[:63]


def serve_image_uri() -> str:
    return _image_uri("serve-vllm")


def decision_image_uri() -> str:
    from modal_shared.stacks import TRAIN_DECISION

    return _image_uri(f"train-{TRAIN_DECISION}")


def _image_uri(name: str) -> str:
    prefix = getattr(settings, "SAGEMAKER_ECR_REPOSITORY_PREFIX", "overmind")
    tag = getattr(settings, "SAGEMAKER_IMAGE_TAG", "latest")
    if ".dkr.ecr." in prefix:
        return f"{prefix}-{name}:{tag}"
    region = getattr(settings, "AWS_REGION", "eu-west-1")
    account_id = boto3_client("sts", region_name=region).get_caller_identity()["Account"]
    return f"{account_id}.dkr.ecr.{region}.amazonaws.com/{prefix}-{name}:{tag}"


def inference_container(deployment) -> dict:
    """Weights come from the checkpoint zip. LoRA also names the base snapshot."""
    from overbae.modal.model_registry import get_hf_base

    deployed = deployment.deployed_model
    job = deployed.finetuning_job
    wbucket = getattr(settings, "AWS_WEIGHTS_BUCKET_NAME", "")
    contract = "decision" if deployed.inference_contract == "decision" else "chat"
    image = decision_image_uri() if contract == "decision" else serve_image_uri()
    if job is None:
        return {
            "Image": image,
            "ArtifactUrl": f"s3://{wbucket}/{deployed.model_id}/",
            "Environment": {
                "SERVED_MODEL_ID": deployment.served_model_id,
                "MAX_MODEL_LEN": str(deployed.max_model_len or 8192),
            },
        }
    user_id = str(job.triggered_by_id) if job.triggered_by_id else "unknown"
    archive = getattr(settings, "AWS_BUCKET_NAME", "")
    environment = {
        "OVERMIND_CHECKPOINT_S3": f"s3://{archive}/{user_id}/{job.id}/checkpoints/checkpoint.zip",
        "OVERMIND_CONTRACT": contract,
        "OVERMIND_SERVED_NAME": deployment.served_model_id,
        "OVERMIND_BASE_MODEL": get_hf_base(deployed.base_model_id),
        "OVERMIND_MAX_MODEL_LEN": str(deployed.max_model_len or 2048),
        "OVERMIND_GPU_TYPE": deployment.gpu_type or "H100",
        "AWS_REGION": getattr(settings, "AWS_REGION", "eu-west-1"),
    }
    if deployed.is_lora or contract == "decision":
        slug = get_hf_base(deployed.base_model_id).replace("/", "--")
        environment["OVERMIND_WEIGHTS_BUCKET"] = wbucket
        environment["OVERMIND_BASE_PREFIX"] = f".base_models/{slug}"
    return {"Image": image, "Environment": environment}


def bind(deployment, *, minimum: int, maximum: int, idle_seconds: int) -> SageMakerDedicatedHandle:
    sm = boto3_client("sagemaker")
    aas = boto3_client("application-autoscaling")
    endpoint_name = endpoint_name_for(deployment)
    component_name = component_name_for(deployment)
    instance_type = sagemaker_instance_type(deployment.gpu_type, 1)
    role_arn = getattr(settings, "SAGEMAKER_EXECUTION_ROLE_ARN", "")
    config_name = f"{endpoint_name}-cfg"[:63]

    try:
        sm.describe_endpoint(EndpointName=endpoint_name)
    except Exception:  # noqa: BLE001
        with contextlib.suppress(Exception):
            sm.create_endpoint_config(
                EndpointConfigName=config_name,
                ExecutionRoleArn=role_arn,
                ProductionVariants=[
                    {
                        "VariantName": "AllTraffic",
                        "InstanceType": instance_type,
                        "InitialInstanceCount": 1,
                        # Without this, the endpoint stays Creating and never launches an instance.
                        # Min 0 lets the box go away once every component copy is gone.
                        "ManagedInstanceScaling": {
                            "Status": "ENABLED",
                            "MinInstanceCount": 0,
                            "MaxInstanceCount": _FLEET_MAX_INSTANCES,
                        },
                        "RoutingConfig": {"RoutingStrategy": "LEAST_OUTSTANDING_REQUESTS"},
                        # vLLM 0.33 is CUDA 13. The default inference AMI cannot start it,
                        # and the container exits with no logs.
                        "InferenceAmiVersion": "al2-ami-sagemaker-inference-gpu-3-1",
                    }
                ],
            )
        with contextlib.suppress(Exception):
            sm.create_endpoint(
                EndpointName=endpoint_name,
                EndpointConfigName=config_name,
            )

    desired = max(0, int(minimum))
    spec = {
        "Container": inference_container(deployment),
        "StartupParameters": {
            "ModelDataDownloadTimeoutInSeconds": 1800,
            "ContainerStartupHealthCheckTimeoutInSeconds": 1800,
        },
        "ComputeResourceRequirements": {
            "NumberOfAcceleratorDevicesRequired": 1.0,
            "NumberOfCpuCoresRequired": 4.0,
            # Reservation, not a cap. The schedulable pool is far below instance RAM;
            # 16384 is rejected on g5 even though the process can use the rest of the host.
            "MinMemoryRequiredInMb": 1024,
        },
    }
    runtime_cfg = {"CopyCount": max(desired, 1 if int(maximum) > 0 else 0)}
    if int(minimum) == 0 and int(idle_seconds) <= 2:
        runtime_cfg = {"CopyCount": 0}

    try:
        sm.describe_inference_component(InferenceComponentName=component_name)
        sm.update_inference_component(
            InferenceComponentName=component_name,
            Specification=spec,
            RuntimeConfig=runtime_cfg,
        )
    except Exception:  # noqa: BLE001
        sm.create_inference_component(
            InferenceComponentName=component_name,
            EndpointName=endpoint_name,
            VariantName="AllTraffic",
            Specification=spec,
            RuntimeConfig=runtime_cfg,
        )

    resource_id = f"inference-component/{component_name}"
    aas.register_scalable_target(
        ServiceNamespace="sagemaker",
        ResourceId=resource_id,
        ScalableDimension="sagemaker:inference-component:DesiredCopyCount",
        MinCapacity=max(0, int(minimum)),
        MaxCapacity=max(1, int(maximum)),
    )
    aas.put_scaling_policy(
        PolicyName=f"{component_name}-scaling",
        ServiceNamespace="sagemaker",
        ResourceId=resource_id,
        ScalableDimension="sagemaker:inference-component:DesiredCopyCount",
        PolicyType="TargetTrackingScaling",
        TargetTrackingScalingPolicyConfiguration={
            "TargetValue": 5.0,
            "PredefinedMetricSpecification": {
                "PredefinedMetricType": "SageMakerInferenceComponentInvocationsPerCopy"
            },
            "ScaleInCooldown": max(2, int(idle_seconds)),
            "ScaleOutCooldown": 30,
        },
    )

    return SageMakerDedicatedHandle(
        endpoint_name=endpoint_name,
        component_name=component_name,
        gpu_type=deployment.gpu_type,
        min_replicas=int(minimum),
        max_replicas=int(maximum),
        idle_seconds=int(idle_seconds),
    )


def release(deployment, gpu_type: str) -> None:
    sm = boto3_client("sagemaker")
    comp = component_name_for(deployment, gpu_type)
    with contextlib.suppress(Exception):
        sm.delete_inference_component(InferenceComponentName=comp)
    endpoint_name = endpoint_name_for_gpu(gpu_type)
    try:
        listed = sm.list_inference_components(EndpointNameEquals=endpoint_name)
    except Exception:  # noqa: BLE001
        return
    if listed.get("InferenceComponents"):
        return
    with contextlib.suppress(Exception):
        sm.delete_endpoint(EndpointName=endpoint_name)


def retire_previous_options(deployment) -> None:
    _ = deployment


def spawn_probe(instance: SageMakerDedicatedHandle, deployment) -> str:
    from overbae.sagemaker.s3_store import put_json, weights_bucket

    deployed = deployment.deployed_model
    kind = "decision" if deployed.inference_contract == "decision" else "chat"
    call_id = f"sm-probe:{deployment.id}"
    put_json(
        weights_bucket(),
        f".ops/{call_id}.json",
        {
            "endpoint_name": instance.endpoint_name,
            "component_name": instance.component_name,
            "kind": kind,
            "served_model_id": deployment.served_model_id,
        },
    )
    return call_id


def probe_state(call_id: str) -> str:
    from overbae.sagemaker.s3_store import get_json, weights_bucket

    if not call_id.startswith("sm-probe:"):
        return "failed"
    record = get_json(weights_bucket(), f".ops/{call_id}.json")
    if not isinstance(record, dict):
        return "failed"
    endpoint_name = record["endpoint_name"]
    component_name = record["component_name"]
    kind = record["kind"]
    served_model_id = record["served_model_id"]
    sm = boto3_client("sagemaker")
    try:
        ic = sm.describe_inference_component(InferenceComponentName=component_name)
        status = ic.get("InferenceComponentStatus", "InService")
        if status in ("Creating", "Updating"):
            return "pending"
        if status == "Failed":
            return "failed"
    except Exception:  # noqa: BLE001
        return "failed"

    body = (
        {
            "model": served_model_id,
            "state": "Serving readiness check.",
            "questions": {
                "ready": {
                    "type": "choice",
                    "instructions": "Select an option.",
                    "criteria": {"A": "A", "B": "B"},
                }
            },
        }
        if kind == "decision"
        else {
            "model": served_model_id,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
        }
    )
    try:
        boto3_client("sagemaker-runtime").invoke_endpoint(
            EndpointName=endpoint_name,
            InferenceComponentName=component_name,
            ContentType="application/json",
            Body=json.dumps(body).encode("utf-8"),
        )
    except Exception:  # noqa: BLE001
        return "failed"
    return "ok"


def runner_count(instance: SageMakerDedicatedHandle, *, decision: bool) -> int | None:
    del decision
    try:
        ic = boto3_client("sagemaker").describe_inference_component(
            InferenceComponentName=instance.component_name
        )
    except Exception:  # noqa: BLE001
        return None
    rt = ic.get("RuntimeConfig") or {}
    if "CurrentCopyCount" in rt:
        return int(rt["CurrentCopyCount"])
    if "DesiredCopyCount" in rt:
        return int(rt["DesiredCopyCount"])
    if "CopyCount" in rt:
        return int(rt["CopyCount"])
    return None


def invoke_chat(deployment, shaped_payload: bytes) -> tuple[int, bytes, str]:
    endpoint_name = endpoint_name_for(deployment)
    component_name = component_name_for(deployment)
    try:
        resp = boto3_client("sagemaker-runtime").invoke_endpoint(
            EndpointName=endpoint_name,
            InferenceComponentName=component_name,
            ContentType="application/json",
            Accept="application/json",
            Body=shaped_payload,
        )
    except Exception as exc:  # noqa: BLE001
        raise InputValidationError("Dedicated worker is not deployed.") from exc
    body_stream = resp.get("Body")
    raw = body_stream.read() if hasattr(body_stream, "read") else (body_stream or b"{}")
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return 200, raw, str(resp.get("ContentType") or "application/json")


def iter_chat_stream(deployment, shaped_payload: bytes):
    endpoint_name = endpoint_name_for(deployment)
    component_name = component_name_for(deployment)
    try:
        resp = boto3_client("sagemaker-runtime").invoke_endpoint_with_response_stream(
            EndpointName=endpoint_name,
            InferenceComponentName=component_name,
            ContentType="application/json",
            Accept="text/event-stream",
            Body=shaped_payload,
        )
    except Exception as exc:  # noqa: BLE001
        raise InputValidationError("Dedicated worker is not deployed.") from exc
    stream = resp.get("Body") or []
    for event in stream:
        chunk = (event.get("PayloadPart") or {}).get("Bytes") if isinstance(event, dict) else None
        if chunk:
            yield chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8")


def post_systemone(deployment, body: dict) -> dict:
    endpoint_name = endpoint_name_for(deployment)
    component_name = component_name_for(deployment)
    try:
        resp = boto3_client("sagemaker-runtime").invoke_endpoint(
            EndpointName=endpoint_name,
            InferenceComponentName=component_name,
            ContentType="application/json",
            Accept="application/json",
            Body=json.dumps(body).encode("utf-8"),
        )
    except Exception as exc:  # noqa: BLE001
        raise InputValidationError("Dedicated worker is not deployed.") from exc
    body_stream = resp.get("Body")
    raw = body_stream.read() if hasattr(body_stream, "read") else (body_stream or b"{}")
    return json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)


def spawn_inference_request(request) -> str:
    from overbae.sagemaker.s3_store import put_json, weights_bucket

    payload = request.payload
    model_id = payload["model_id"]
    endpoint_name = f"om-ep-{model_id}"[:63]
    started = time.monotonic()
    if payload.get("inference_contract") == "decision":
        decisions = payload.get("decisions") or []
        questions = {
            str(idx): {
                "type": "choice",
                "instructions": item["question"],
                "criteria": {opt: opt for opt in item["options"]},
            }
            for idx, item in enumerate(decisions)
        }
        req_body = {
            "model": model_id,
            "state": decisions[0]["state"] if decisions else "",
            "questions": questions,
        }
        resp = boto3_client("sagemaker-runtime").invoke_endpoint(
            EndpointName=endpoint_name,
            ContentType="application/json",
            Accept="application/json",
            Body=json.dumps(req_body).encode("utf-8"),
        )
        body_stream = resp.get("Body")
        raw = body_stream.read() if hasattr(body_stream, "read") else (body_stream or b"{}")
        parsed = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        answers = parsed.get("answers") or {}
        predictions = [
            {
                "options": item["options"],
                "probabilities": [
                    float((answers.get(str(idx)) or {}).get("probabilities", {}).get(opt) or 0.0)
                    for opt in item["options"]
                ],
            }
            for idx, item in enumerate(decisions)
        ]
        result = {
            "predictions": predictions,
            "usage": parsed.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0},
            "finish_reason": "stop",
            "latency_ms": (time.monotonic() - started) * 1000,
            "model_identity": payload.get("artifact_identity") or model_id,
        }
    else:
        req_body = {
            "model": model_id,
            "messages": payload["messages"],
            "temperature": payload.get("temperature", 1.0),
            "max_tokens": payload.get("max_tokens", 1024),
        }
        resp = boto3_client("sagemaker-runtime").invoke_endpoint(
            EndpointName=endpoint_name,
            ContentType="application/json",
            Accept="application/json",
            Body=json.dumps(req_body).encode("utf-8"),
        )
        body_stream = resp.get("Body")
        raw = body_stream.read() if hasattr(body_stream, "read") else (body_stream or b"{}")
        parsed = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        choice = (parsed.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        result = {
            "content": msg.get("content") or "",
            "usage": parsed.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0},
            "finish_reason": choice.get("finish_reason") or "stop",
            "latency_ms": (time.monotonic() - started) * 1000,
            "model_identity": model_id,
        }

    call_id = f"sm-infer:{request.pk}"
    put_json(weights_bucket(), f".ops/{call_id}.json", {"state": "complete", "result": result})
    return call_id
