# Overmind AWS On-Prem / Customer VPC Stack

Turnkey Terraform stack for deploying Overmind inside a customer-owned AWS VPC with zero third-party model or compute dependencies:

- **`modules/networking`**: Multi-AZ VPC, public/private subnets, security groups, and AWS PrivateLink VPC Endpoints (`s3`, `ecr.api`, `ecr.dkr`, `logs`, `secretsmanager`, `sts`, `bedrock-runtime`, `sagemaker.api`, `sagemaker.runtime`).
- **`modules/storage`**: RDS PostgreSQL 16 (`pgvector`), ElastiCache Redis 7, EFS (`/data/media`), and encrypted S3 buckets (`sft`, `weights`, `checkpoints`, `static`).
- **`modules/ecr`**: Private ECR repositories (`overmind-app`, one `overmind-train-<stack>` per id in `modal_shared/stacks.py` `TRAIN_STACKS`, `overmind-serve-vllm`, `overmind-serve-sglang`).
- **`modules/sagemaker`**: SageMaker Execution IAM Role and KMS encryption key for Training Jobs, Processing Jobs, and Inference Components.
- **`modules/batch`**: One AWS Batch queue and compute environment per GPU instance type (`min_vcpus` 0). The on-prem API runs with `FINETUNING_BACKEND=batch`.
- **`modules/ecs`**: ECS Fargate cluster, ALB, and worker services matching `docker/worker-topology.json`, running with `FINETUNING_BACKEND=batch`, `AWS_BEDROCK_ENABLED=True`, and IAM Task Roles (no static AWS keys).

## Usage

### One-Command Deploy & Destroy (`setup.sh`)

```bash
# Deploy customer VPC, RDS, Redis, EFS, S3, CloudFront HTTPS endpoints, ECR image, migrations, and Console UI
./infra/aws/setup.sh deploy

# Tear down the stack
./infra/aws/setup.sh destroy
```

### Manual Terraform Usage

```bash
cd infra/aws
terraform init
terraform plan -var="aws_region=eu-west-1"
terraform apply -var="aws_region=eu-west-1"
```

## AWS Batch training

Fine-tuning in this stack runs on AWS Batch. `FINETUNING_BACKEND=batch` and `FINETUNING_BACKEND=sagemaker` both submit the training container to Batch. Dataset preparation stays on SageMaker Processing Jobs, and trained models stay on SageMaker endpoints. Modal is unchanged and remains the default outside this stack.

`terraform apply` creates one queue and one compute environment per instance type below. Each environment uses `min_vcpus` 0, so nothing is running until a job arrives. A job asks for a share of the box (GPU, vCPU, and memory). A later job for the same instance type is placed on free GPUs of a box that is already up. The instances sit in the public subnets with a public IP so they can pull the image and the base model. `max_vcpus` is two of that instance.

| GPU request | Queue suffix   | Instance                     | What one job reserves   |
| ----------- | -------------- | ---------------------------- | ----------------------- |
| 1×A10       | `g5-2xlarge`   | `g5.2xlarge` (1 GPU)         | the whole instance      |
| 1×L4        | `g6-2xlarge`   | `g6.2xlarge` (1 GPU)         | the whole instance      |
| 1×A100-40GB | `p4d-24xlarge` | `p4d.24xlarge` (8×A100 40GB) | 1 GPU, 12 vCPU, 144 GiB |

The queue name is `{project}-{environment}-train-{suffix}`. With the Terraform defaults that is `overmind-enterprise-train-p4d-24xlarge`. H100, H200, A100-80GB, and L40S are not in this module: Batch in this account rejects `p5`, `p5e`, `p4de`, and `g6e`. A job that selects one of those GPUs targets a queue this stack does not create and stays `RUNNABLE`.

`p4d.24xlarge` needs On-Demand P capacity of at least 96 vCPUs. `g5.2xlarge` and `g6.2xlarge` need G-instance capacity for one instance each.

### Training image

ECR repositories are created empty. Build the stack the model family uses (`u2026_10_7` for Qwen) and push `linux/amd64`:

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
REGION=eu-west-1
REGISTRY=$ACCOUNT.dkr.ecr.$REGION.amazonaws.com
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"
docker buildx build --platform linux/amd64 \
  -f docker/Dockerfile.train --build-arg STACK=u2026_10_7 --target runtime \
  -t "$REGISTRY/overmind-train-u2026_10_7:latest" --push .
```

Repository names are `{project_name}-train-{stack}`. The eight stacks are `u2026_7`, `u2026_8_tf510`, `u2026_8_tf515`, `u2026_8_gptoss`, `u2026_8_18`, `u2026_9_2`, `u2026_10_7`, and `u2026_10_3_decision`. The API builds the image URI as `{SAGEMAKER_ECR_REPOSITORY_PREFIX}-train-{stack}:{SAGEMAKER_IMAGE_TAG}`. Both default to `overmind` and `latest`, which matches `project_name=overmind`.

### Environment variables

`terraform apply` writes these onto the ECS API and worker tasks. Set the same values in `.env` when the API is not that task. The process refuses to start while a required one is empty.

| Variable                          | Required                              | Value                                                                                                                            |
| --------------------------------- | ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `FINETUNING_BACKEND`              | yes                                   | `batch`. `sagemaker` also launches training on Batch.                                                                            |
| `AWS_REGION`                      | yes                                   | The stack region. Batch, ECR, and S3 are regional.                                                                               |
| `AWS_BUCKET_NAME`                 | yes                                   | `terraform output -raw archive_bucket_name`                                                                                      |
| `AWS_SFT_BUCKET_NAME`             | yes                                   | `terraform output -raw sft_bucket_name`                                                                                          |
| `AWS_WEIGHTS_BUCKET_NAME`         | yes                                   | `terraform output -raw weights_bucket_name`                                                                                      |
| `BATCH_JOB_QUEUE_PREFIX`          | yes, unless `BATCH_JOB_QUEUE` is set  | `terraform output -raw batch_job_queue_prefix`                                                                                   |
| `BATCH_JOB_ROLE_ARN`              | yes for a real job                    | `terraform output -raw batch_job_role_arn`. This role trusts `ecs-tasks.amazonaws.com` and can read and write the three buckets. |
| `SAGEMAKER_EXECUTION_ROLE_ARN`    | yes                                   | `terraform output -raw sagemaker_execution_role_arn`. Preparation and endpoints use it. It is not the Batch job role.            |
| `HF_TOKEN`                        | yes                                   | Hugging Face token for the base model. Pass it as `hf_token` in `terraform.tfvars`.                                              |
| `SAGEMAKER_ECR_REPOSITORY_PREFIX` | when `project_name` is not `overmind` | The Terraform `project_name`.                                                                                                    |
| `SAGEMAKER_IMAGE_TAG`             | no                                    | Image tag. Default `latest`.                                                                                                     |
| `BATCH_JOB_QUEUE`                 | no                                    | One queue name for every GPU. Leave it unset so the prefix selects the queue for the instance type.                              |
| `SANDBOX_URL`, `SANDBOX_TOKEN`    | yes for the API                       | Workshop sandbox. Terraform sets the URL to `http://sandbox.overmind.local:8080` and the token from `sandbox_token`.             |

The task role on ECS supplies AWS credentials. Do not set `AWS_ACCESS_KEY_ID` or `AWS_SECRET_ACCESS_KEY` on this stack. `AWS_BEDROCK_ENABLED=True` replaces `OPENROUTER_API_KEY` for judges and embeddings.

## Dedicated inference

A dedicated deployment is one SageMaker inference component on a shared endpoint. The endpoint name is the instance type (`om-ded-p4d-24xlarge`), not the model. Every dedicated model of that GPU type in the account uses that endpoint. Each component asks for one GPU, its own container, and its own weights. The minimum copies, maximum copies, and idle timeout stay on the component.

SageMaker places a new copy on a free GPU of an instance already in the endpoint. It starts another instance of the same type only when the requested GPUs do not fit. The endpoint allows 0 to 8 instances. At 0 instances the box is gone once every copy has scaled in. Deleting the last component deletes the endpoint.

A dedicated deployment always asks for one GPU. The instance type is the one-GPU row below, including when that box has more GPUs than the model uses.

| GPU type        | Endpoint               | Instance           | GPUs on the box | What a second model does    |
| --------------- | ---------------------- | ------------------ | --------------- | --------------------------- |
| A10, A10G       | `om-ded-g5-2xlarge`    | `ml.g5.2xlarge`    | 1               | needs another instance      |
| L4              | `om-ded-g6-2xlarge`    | `ml.g6.2xlarge`    | 1               | needs another instance      |
| L40S            | `om-ded-g6e-2xlarge`   | `ml.g6e.2xlarge`   | 1               | needs another instance      |
| H100            | `om-ded-p5-4xlarge`    | `ml.p5.4xlarge`    | 1               | needs another instance      |
| A100-40GB       | `om-ded-p4d-24xlarge`  | `ml.p4d.24xlarge`  | 8               | uses a free GPU on this box |
| A100, A100-80GB | `om-ded-p4de-24xlarge` | `ml.p4de.24xlarge` | 8               | uses a free GPU on this box |
| H200            | `om-ded-p5e-48xlarge`  | `ml.p5e.48xlarge`  | 8               | uses a free GPU on this box |

The ninth 1×A100-40GB copy is the first one that starts a second `ml.p4d.24xlarge`. Eight copies stay on the first box.

### Before the first dedicated deployment

SageMaker counts `MaxInstanceCount` against the endpoint quota at create time. The endpoint sets that ceiling to 8, so the quota `ml.<instance> for endpoint usage` (Service Quotas, Amazon SageMaker) has to be at least 8 for that instance type. A quota of 1 rejects the endpoint with `ResourceLimitExceeded` before any instance starts. The same quota is what lets a full box grow to a second instance.

The serving ECR repository is created empty. Chat models use `docker/Dockerfile.serve` target `vllm`. Decision models use the decision training image from the Batch section, not this image.

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
REGION=eu-west-1
PROJECT=overmind
REGISTRY=$ACCOUNT.dkr.ecr.$REGION.amazonaws.com
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"
docker buildx build --platform linux/amd64 \
  -f docker/Dockerfile.serve --target vllm \
  -t "$REGISTRY/$PROJECT-serve-vllm:latest" --push .
```

The API builds that URI from `SAGEMAKER_ECR_REPOSITORY_PREFIX` and `SAGEMAKER_IMAGE_TAG` (`overmind` and `latest` unless set). The endpoint runs as `SAGEMAKER_EXECUTION_ROLE_ARN` and reads weights from `AWS_WEIGHTS_BUCKET_NAME` and `AWS_BUCKET_NAME`. Terraform sets those on the ECS tasks. The container is vLLM 0.33 (CUDA 13), so the endpoint config pins inference AMI `al2-ami-sagemaker-inference-gpu-3-1`.

Creating the dedicated deployment in the Console is the launch. The first model of a GPU type creates the endpoint. The next model of that type adds a component to the endpoint that already exists. The endpoint stays `Creating` until SageMaker has the instance. `InsufficientInstanceCapacity` fails it. Another instance type, or the same type once capacity exists, is what succeeds.
