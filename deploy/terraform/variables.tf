variable "region" {
  description = "AWS region for the watcher."
  type        = string
  default     = "eu-west-3" # Paris
}

variable "availability_zone" {
  description = "Zone for the server and its data volume (they must match)."
  type        = string
  default     = "eu-west-3a"
}

variable "instance_type" {
  description = "Arm instance size. t4g.small = 2 vCPU, 2 GB."
  type        = string
  default     = "t4g.small"
}

variable "data_volume_gb" {
  description = "Size of the EBS volume for watcher.db, data/ and memory/."
  type        = number
  default     = 10
}

variable "snapshot_days" {
  description = "How many daily snapshots of the data volume to keep."
  type        = number
  default     = 14
}

variable "budget_usd" {
  description = "Monthly AWS Budgets alert, in USD."
  type        = number
  default     = 25
}

variable "alert_email" {
  description = "Where the budget alert is emailed."
  type        = string
}

variable "ssm_prefix" {
  description = "Parameter Store path for the secrets (app/ and ci/ under it)."
  type        = string
  default     = "/pipeline-watcher"
}
