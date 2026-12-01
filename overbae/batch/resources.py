"""GPU, vCPU and memory a training job asks AWS Batch to reserve.

The share is an even slice of the only EC2 box that can hold the request.
Eight 1×H200 jobs each ask for 1/8 of a p5e.48xlarge, so Batch can place a
later job on free GPUs of a box that is already up. A 1×H100 job asks for a
whole p5.4xlarge, which has one GPU.
"""

from overbae.sagemaker.instance_map import gpu_from_instance_type, sagemaker_instance_type

# vCPU and MiB published for the EC2 type. SageMaker ml.* names drop the prefix.
_CAPACITY: dict[str, tuple[int, int]] = {
    "g5.2xlarge": (8, 32 * 1024),
    "g6.2xlarge": (8, 32 * 1024),
    "g6e.2xlarge": (8, 64 * 1024),
    "p4d.24xlarge": (96, 1152 * 1024),
    "p4de.24xlarge": (96, 1152 * 1024),
    "p5.4xlarge": (16, 256 * 1024),
    "p5.48xlarge": (192, 2048 * 1024),
    "p5e.48xlarge": (192, 2048 * 1024),
}


def training_resources(gpu_type: str, gpu_count: int) -> dict[str, int | str]:
    instance = sagemaker_instance_type(gpu_type, gpu_count).removeprefix("ml.")
    _kind, present = gpu_from_instance_type(f"ml.{instance}")
    vcpu, memory_mib = _CAPACITY[instance]
    requested = min(max(1, int(gpu_count or 1)), present)
    # ponytail: exact fractions fill the box. An ECS agent reservation on the
    # compute environment can leave the last share unschedulable.
    return {
        "instance_type": instance,
        "gpu": requested,
        "vcpu": max(1, vcpu * requested // present),
        "memory_mib": max(1024, memory_mib * requested // present),
    }
