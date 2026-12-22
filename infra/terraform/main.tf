resource "google_project_service" "apis" {
  for_each = toset([
    "artifactregistry.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "pubsub.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "sqladmin.googleapis.com",
    "sts.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "sca" {
  repository_id = "sca"
  location      = var.region
  format        = "DOCKER"
  description   = "Sales Context Agent images (app, web)"

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 20
    }
  }

  depends_on = [google_project_service.apis]
}

# ----------------------------------------------------------------------------- Cloud SQL

resource "random_password" "db" {
  length  = 32
  special = false # goes into a connection URL
}

resource "google_sql_database_instance" "pg" {
  name                = "sca-pg"
  database_version    = "POSTGRES_16" # pgvector: CREATE EXTENSION vector (done by the app)
  region              = var.region
  deletion_protection = var.deletion_protection

  settings {
    tier              = var.db_tier
    edition           = "ENTERPRISE"
    availability_type = "ZONAL"
    disk_autoresize   = true

    ip_configuration {
      # Public IP with no authorised networks: only the Cloud SQL connector (IAM-checked,
      # used by Cloud Run's /cloudsql mount) can connect.
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
    }

    insights_config {
      query_insights_enabled = true
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_sql_database" "sca" {
  name     = "sca"
  instance = google_sql_database_instance.pg.name
}

resource "google_sql_user" "sca" {
  name     = "sca"
  instance = google_sql_database_instance.pg.name
  password = random_password.db.result
}

locals {
  # psycopg connects over the Unix socket Cloud Run mounts at /cloudsql
  database_url = "postgresql://${google_sql_user.sca.name}:${random_password.db.result}@/${google_sql_database.sca.name}?host=/cloudsql/${google_sql_database_instance.pg.connection_name}"
}
