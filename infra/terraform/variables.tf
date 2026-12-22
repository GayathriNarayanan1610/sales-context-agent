variable "project_id" {
  description = "GCP project to deploy into."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run, Cloud SQL, Artifact Registry and Cloud Scheduler."
  type        = string
  default     = "europe-west1"
}

variable "image_tag" {
  description = "Image tag used when a service is first created. Later deploys change images with gcloud (infra/scripts/deploy.sh); Terraform ignores image changes."
  type        = string
  default     = "bootstrap"
}

variable "github_repo" {
  description = "owner/name of the GitHub repository allowed to deploy through Workload Identity Federation."
  type        = string
}

variable "db_tier" {
  description = "Cloud SQL machine tier. db-f1-micro is enough for a demo; use db-custom-1-3840 or larger for real load."
  type        = string
  default     = "db-f1-micro"
}

variable "deletion_protection" {
  description = "Protect Cloud SQL from terraform destroy. Turn off only to tear a demo down."
  type        = bool
  default     = true
}

variable "app_env" {
  description = "Plain (non-secret) SCA_* settings for every backend service, e.g. SCA_CRM_MODE, SCA_LLM_MODE, SCA_SF_DOMAIN, SCA_SELLER_DOMAIN, SCA_EMAIL_SOURCE, SCA_LANGFUSE_PUBLIC_KEY."
  type        = map(string)
  default = {
    SCA_CRM_MODE    = "mock"
    SCA_LLM_MODE    = "replay"
    SCA_ENVIRONMENT = "gcp"
  }
}

variable "google_client_id" {
  description = "OAuth web client ID for reviewer sign-in in the UI (public value)."
  type        = string
  default     = ""
}

variable "reviewer_emails" {
  description = "Reviewers allowed to approve CRM updates."
  type        = list(string)
  default     = []
}

variable "populated_secrets" {
  description = "Secrets (keys of local.secrets) that already have a value in Secret Manager. Only these are wired into services: Cloud Run refuses a secret with no version."
  type        = set(string)
  default     = []
}

variable "watch_salesforce" {
  description = "Schedule the Salesforce watcher job (needs SCA_CRM_MODE=salesforce settings and the sf-* secrets)."
  type        = bool
  default     = false
}

variable "watch_gmail" {
  description = "Schedule the Gmail watcher job (needs the gmail-token secret)."
  type        = bool
  default     = false
}

variable "watch_schedule" {
  description = "Cron schedule for the watcher job."
  type        = string
  default     = "*/5 * * * *"
}
