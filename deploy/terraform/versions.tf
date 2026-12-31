terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.40"
    }
  }
  # State stays in this folder (terraform.tfstate, git-ignored). It holds no secrets:
  # secret values live only in SSM Parameter Store, written by deploy/put-secrets.sh.
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project   = "pipeline-watcher"
      ManagedBy = "terraform"
    }
  }
}
