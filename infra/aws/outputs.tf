output "vpc_id" {
  description = "Customer VPC ID"
  value       = module.networking.vpc_id
}

output "alb_dns_name" {
  description = "Application Load Balancer DNS name"
  value       = module.ecs.alb_dns_name
}

output "sft_bucket_name" {
  description = "S3 bucket for SageMaker training datasets and telemetry"
  value       = module.storage.sft_bucket_name
}

output "weights_bucket_name" {
  description = "S3 bucket for base and fine-tuned model weights"
  value       = module.storage.weights_bucket_name
}

output "archive_bucket_name" {
  description = "S3 bucket for checkpoint archives"
  value       = module.storage.archive_bucket_name
}

output "static_bucket_name" {
  description = "S3 bucket hosting the Console static website"
  value       = module.storage.static_bucket_name
}

output "static_cloudfront_id" {
  description = "CloudFront distribution ID for the Console static website"
  value       = module.storage.static_cloudfront_id
}

output "frontend_website_url" {
  description = "HTTPS URL for the Overmind Console UI (S3 static website via CloudFront)"
  value       = "https://${module.storage.static_website_endpoint}"
}

output "backend_https_url" {
  description = "HTTPS URL for the Overmind Backend API"
  value       = "https://${module.ecs.api_https_domain}"
}

output "sagemaker_execution_role_arn" {
  description = "IAM Role ARN used by SageMaker Training, Processing, and Endpoints"
  value       = module.sagemaker.execution_role_arn
}

output "batch_job_queue_prefix" {
  description = "Prefix for one AWS Batch queue per training instance type"
  value       = module.batch.queue_prefix
}

output "batch_job_role_arn" {
  description = "IAM role assumed by the training container on AWS Batch"
  value       = module.batch.job_role_arn
}

output "ecr_repositories" {
  description = "ECR repository URLs for Overmind images"
  value       = module.ecr.repository_urls
}

output "ecs_cluster_name" {
  description = "ECS Fargate cluster name"
  value       = module.ecs.cluster_name
}

output "backend_task_definition_arn" {
  description = "ECS backend task definition ARN"
  value       = module.ecs.backend_task_definition_arn
}

output "public_subnet_ids" {
  description = "Public subnet IDs"
  value       = module.networking.public_subnet_ids
}

output "private_subnet_ids" {
  description = "Private subnet IDs"
  value       = module.networking.private_subnet_ids
}

output "app_security_group_id" {
  description = "Application security group ID"
  value       = module.networking.app_security_group_id
}
