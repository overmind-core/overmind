variable "project_name" { type = string }
variable "environment" { type = string }
variable "vpc_id" { type = string }
variable "subnet_ids" { type = list(string) }
variable "sft_bucket_arn" { type = string }
variable "weights_bucket_arn" { type = string }
variable "archive_bucket_arn" { type = string }

# vCPU counts must match overbae/batch/resources.py. One queue holds one
# instance type. max_vcpus is two of that box. min_vcpus is 0.
# Batch in this account rejects p5, p5e, p4de, and g6e, so those queues
# are not created. H100 and H200 jobs have no Batch queue here.
locals {
  instance_vcpus = {
    "g5.2xlarge"   = 8
    "g6.2xlarge"   = 8
    "p4d.24xlarge" = 96
  }
  prefix = "${var.project_name}-${var.environment}-train"
}

resource "aws_security_group" "batch" {
  name        = "${local.prefix}-sg"
  description = "AWS Batch training instances"
  vpc_id      = var.vpc_id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_launch_template" "batch" {
  name = local.prefix
  network_interfaces {
    associate_public_ip_address = true
    security_groups             = [aws_security_group.batch.id]
  }
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "instance" {
  name               = "${local.prefix}-instance"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "instance" {
  role       = aws_iam_role.instance.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonEC2ContainerServiceforEC2Role"
}

resource "aws_iam_instance_profile" "batch" {
  name = "${local.prefix}-instance"
  role = aws_iam_role.instance.name
}

data "aws_iam_policy_document" "job_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "job" {
  name               = "${local.prefix}-job"
  assume_role_policy = data.aws_iam_policy_document.job_assume.json
}

data "aws_iam_policy_document" "job" {
  statement {
    sid = "S3Access"
    actions = [
      "s3:GetObject",
      "s3:PutObject",
      "s3:DeleteObject",
      "s3:ListBucket",
    ]
    resources = [
      var.sft_bucket_arn,
      "${var.sft_bucket_arn}/*",
      var.weights_bucket_arn,
      "${var.weights_bucket_arn}/*",
      var.archive_bucket_arn,
      "${var.archive_bucket_arn}/*",
    ]
  }
}

resource "aws_iam_role_policy" "job" {
  name   = "${local.prefix}-job"
  role   = aws_iam_role.job.id
  policy = data.aws_iam_policy_document.job.json
}

resource "aws_batch_compute_environment" "train" {
  for_each                 = local.instance_vcpus
  compute_environment_name = "${local.prefix}-${replace(each.key, ".", "-")}"
  type                     = "MANAGED"
  state                    = "ENABLED"

  compute_resources {
    type                = "EC2"
    allocation_strategy = "BEST_FIT_PROGRESSIVE"
    min_vcpus           = 0
    max_vcpus           = each.value * 2
    desired_vcpus       = 0
    instance_type       = [each.key]
    instance_role       = aws_iam_instance_profile.batch.arn
    subnets             = var.subnet_ids
    launch_template {
      launch_template_id = aws_launch_template.batch.id
      version            = aws_launch_template.batch.latest_version
    }
    ec2_configuration {
      image_type = "ECS_AL2023_NVIDIA"
    }
  }

  lifecycle {
    ignore_changes = [compute_resources[0].desired_vcpus]
  }

  depends_on = [aws_iam_role_policy_attachment.instance]
}

resource "aws_batch_job_queue" "train" {
  for_each = local.instance_vcpus
  name     = "${local.prefix}-${replace(each.key, ".", "-")}"
  state    = "ENABLED"
  priority = 1

  compute_environment_order {
    order               = 1
    compute_environment = aws_batch_compute_environment.train[each.key].arn
  }
}

output "queue_prefix" {
  value = local.prefix
}

output "job_role_arn" {
  value = aws_iam_role.job.arn
}

output "queue_names" {
  value = { for key, queue in aws_batch_job_queue.train : key => queue.name }
}
