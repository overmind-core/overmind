from django.conf import settings

# SageMaker owns preparation, checkpoints and serving. Batch owns only the GPU
# allocation for a training container.
AWS_BACKENDS = frozenset({"sagemaker", "batch"})


def is_aws(backend: str | None = None) -> bool:
    if backend is None:
        backend = getattr(settings, "FINETUNING_BACKEND", "modal")
    return backend in AWS_BACKENDS
