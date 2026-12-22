# Change-triggered runs on GCP:
#   watcher job (Cloud Scheduler, every few minutes) -> Pub/Sub topic -> push -> worker service
# Failed events are retried with backoff and dead-lettered after 5 attempts.

locals {
  pubsub_agent = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
  # --gmail only once the token secret has a value: a secret mount with no version fails
  watch_gmail = var.watch_gmail && local.gmail_mounted
  watch_args  = concat(var.watch_salesforce ? ["--salesforce"] : [], local.watch_gmail ? ["--gmail"] : [])
}

resource "google_pubsub_topic" "events" {
  name                       = "account-events"
  message_retention_duration = "86400s"
  depends_on                 = [google_project_service.apis]
}

resource "google_pubsub_topic" "dead_letter" {
  name                       = "account-events-dead-letter"
  message_retention_duration = "604800s"
  depends_on                 = [google_project_service.apis]
}

resource "google_pubsub_subscription" "worker_push" {
  name  = "account-events-worker"
  topic = google_pubsub_topic.events.id

  ack_deadline_seconds = 600 # a run can take minutes; the HTTP response is the ack

  push_config {
    push_endpoint = "${local.run_url["worker"]}/pubsub/push"
    oidc_token {
      service_account_email = local.sa_email["pubsub-push"]
      audience              = local.run_url["worker"]
    }
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.dead_letter.id
    max_delivery_attempts = 5
  }

  depends_on = [google_cloud_run_v2_service_iam_member.worker_invoker]
}

# Keep dead letters for inspection: `gcloud pubsub subscriptions pull account-events-dead-letter`
resource "google_pubsub_subscription" "dead_letter" {
  name                       = "account-events-dead-letter"
  topic                      = google_pubsub_topic.dead_letter.id
  message_retention_duration = "604800s"
}

# Pub/Sub's own service agent forwards failed messages to the dead-letter topic
resource "google_pubsub_topic_iam_member" "dlq_publisher" {
  topic  = google_pubsub_topic.dead_letter.id
  role   = "roles/pubsub.publisher"
  member = local.pubsub_agent
}

resource "google_pubsub_subscription_iam_member" "dlq_subscriber" {
  subscription = google_pubsub_subscription.worker_push.id
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_agent
}

# ...and mints the OIDC tokens it pushes with
resource "google_service_account_iam_member" "push_token_creator" {
  service_account_id = google_service_account.sa["pubsub-push"].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.pubsub_agent
}

resource "google_pubsub_topic_iam_member" "watcher_publisher" {
  topic  = google_pubsub_topic.events.id
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${local.sa_email["watcher"]}"
}

# ------------------------------------------------------------------------- watcher job

resource "google_cloud_run_v2_job" "watcher" {
  count               = length(local.watch_args) > 0 ? 1 : 0
  name                = "sca-watcher"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = local.sa_email["watcher"]
      timeout         = "300s"
      max_retries     = 1

      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.pg.connection_name]
        }
      }

      dynamic "volumes" {
        for_each = local.watch_gmail ? [1] : []
        content {
          name = "gmail"
          secret {
            secret = google_secret_manager_secret.s["gmail-token"].secret_id
            items {
              version = "latest"
              path    = "token.json"
            }
          }
        }
      }

      containers {
        image   = local.app_image
        command = concat(["sca", "watch", "--once"], local.watch_args)

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = merge(local.common_env, { for k, v in local.gmail_env : k => v if local.watch_gmail }, { SCA_EVENT_BUS = "pubsub" })
          content {
            name  = env.key
            value = env.value
          }
        }

        dynamic "env" {
          for_each = local.secret_env["watcher"]
          content {
            name = env.value
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.s[env.key].secret_id
                version = "latest"
              }
            }
          }
        }

        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }

        dynamic "volume_mounts" {
          for_each = local.watch_gmail ? [1] : []
          content {
            name       = "gmail"
            mount_path = "/secrets/gmail"
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version]
  }

  depends_on = [google_secret_manager_secret_iam_member.access, google_project_iam_member.sql_client]
}

resource "google_cloud_run_v2_job_iam_member" "scheduler_runs_watcher" {
  count    = length(google_cloud_run_v2_job.watcher)
  name     = google_cloud_run_v2_job.watcher[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.sa_email["scheduler"]}"
}

resource "google_cloud_scheduler_job" "watch" {
  count     = length(google_cloud_run_v2_job.watcher)
  name      = "sca-watch"
  region    = var.region
  schedule  = var.watch_schedule
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.watcher[0].name}:run"
    oauth_token {
      service_account_email = local.sa_email["scheduler"]
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.scheduler_runs_watcher]
}
