terraform {
  required_version = ">= 1.9"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.20"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # State in a GCS bucket you create once (see README, "Deploy to GCP"):
  #   terraform init -backend-config="bucket=<project>-tfstate"
  backend "gcs" {
    prefix = "sca"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

data "google_project" "this" {}

locals {
  # Cloud Run URLs are deterministic, which lets a service know its own URL (agent cards,
  # ID-token audiences) and the UI's origin without a dependency cycle.
  run_url = { for s in local.service_names : s => "https://sca-${s}-${data.google_project.this.number}.${var.region}.run.app" }

  service_names = ["api", "email-agent", "risk-agent", "worker", "mcp", "web"]

  registry  = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.sca.repository_id}"
  app_image = "${local.registry}/app:${var.image_tag}"
  web_image = "${local.registry}/web:${var.image_tag}"
}
