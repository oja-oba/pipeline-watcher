# Stage 6: one small Arm server in the default VPC, reachable only on 80 and 443, no SSH.

data "aws_caller_identity" "me" {}

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "zone" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "availability-zone"
    values = [var.availability_zone]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

# Canonical's current Ubuntu 24.04 LTS for Arm. It comes with the SSM agent, so Session Manager works.
data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
}

locals {
  name   = "pipeline-watcher"
  domain = "${replace(aws_eip.this.public_ip, ".", "-")}.sslip.io"
}

resource "aws_security_group" "web" {
  name        = "${local.name}-web"
  description = "HTTPS for webhooks and Lets Encrypt, nothing else in"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description      = "HTTP for the Lets Encrypt challenge and the redirect to HTTPS"
    from_port        = 80
    to_port          = 80
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }
  ingress {
    description      = "HTTPS for GitHub and GitLab webhooks"
    from_port        = 443
    to_port          = 443
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }
  egress {
    description      = "Out to GitHub GitLab Anthropic Telegram AWS and package mirrors"
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }
}

resource "aws_eip" "this" {
  domain = "vpc"
  tags   = { Name = local.name }
}

resource "aws_instance" "this" {
  ami                    = data.aws_ssm_parameter.ubuntu.value
  instance_type          = var.instance_type
  subnet_id              = data.aws_subnets.zone.ids[0]
  vpc_security_group_ids = [aws_security_group.web.id]
  iam_instance_profile   = aws_iam_instance_profile.host.name

  # IMDSv2 only, and a hop limit of 1: the host can fetch its role's credentials,
  # a container (one network hop further) cannot, so no container can read the secrets itself.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 16
    encrypted   = true
  }

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    region     = var.region
    bucket     = aws_s3_bucket.bundle.bucket
    ssm_prefix = var.ssm_prefix
    volume_id  = aws_ebs_volume.data.id
    domain     = local.domain
  })

  lifecycle {
    # A newer Ubuntu image or an edited boot script must not replace the server by surprise.
    # To pick them up on purpose: terraform apply -replace=aws_instance.this
    ignore_changes = [ami, user_data]
  }

  tags = { Name = local.name }
}

resource "aws_eip_association" "this" {
  instance_id   = aws_instance.this.id
  allocation_id = aws_eip.this.id
}

resource "aws_budgets_budget" "monthly" {
  name         = "${local.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}
