output "instance_id" {
  value = aws_instance.this.id
}

output "public_ip" {
  value = aws_eip.this.public_ip
}

output "domain" {
  value = local.domain
}

output "github_webhook_url" {
  value = "https://${local.domain}/webhooks/github"
}

output "gitlab_webhook_url" {
  value = "https://${local.domain}/webhooks/gitlab"
}

output "bundle_bucket" {
  value = aws_s3_bucket.bundle.bucket
}

output "shell" {
  description = "A shell on the server, without SSH."
  value       = "aws ssm start-session --region ${var.region} --target ${aws_instance.this.id}"
}

output "region" {
  value = var.region
}
