# Cloud Run services. All backend roles run the same `app` image with a different command,
# as in docker-compose.yml. Terraform owns configuration; deploys swap images with gcloud
# (infra/scripts/deploy.sh), so image changes are ignored here.

locals {
  common_env = merge(var.app_env, {
    SCA_GCP_PROJECT = var.project_id
    SCA_A2A_AUTH    = "google"
  })

  agent_urls = {
    SCA_EMAIL_AGENT_URL = local.run_url["email-agent"]
    SCA_RISK_AGENT_URL  = local.run_url["risk-agent"]
  }

  supervisor_env = merge(local.common_env, local.agent_urls, {
    SCA_UI_ORIGINS      = local.run_url["web"]
    SCA_GOOGLE_CLIENT_ID = var.google_client_id
    SCA_REVIEWER_EMAILS = join(",", var.reviewer_emails)
  })

  # filtered `for` rather than `cond ? {...} : {}`: object types must match in a conditional
  gmail_env = { for k, v in { SCA_GMAIL_TOKEN_FILE = "/secrets/gmail/token.json" } : k => v if local.gmail_mounted }

  backend = {
    api = {
      sa          = "supervisor"
      command     = ["uvicorn", "--factory", "sca.api.app:app", "--host", "0.0.0.0", "--port", "8080"]
      env         = local.supervisor_env
      secrets     = local.secret_env["supervisor"]
      healthz     = true
      sql         = true
      gmail       = false
      concurrency = 20
      max         = 3
      memory      = "1Gi"
      # POST /v1/runs answers 202 and finishes the run in the background: keep CPU allocated
      cpu_idle = false
    }
    worker = {
      sa      = "supervisor"
      command = ["uvicorn", "--factory", "sca.events.push:app", "--host", "0.0.0.0", "--port", "8080"]
      env = merge(local.supervisor_env, {
        SCA_PUBSUB_PUSH_AUDIENCE = local.run_url["worker"]
        SCA_PUBSUB_PUSH_CALLERS  = local.sa_email["pubsub-push"]
      })
      secrets = local.secret_env["supervisor"]
      healthz     = true
      sql     = true
      gmail   = false
      # One event at a time, like the pull worker: the debounce rules rely on it
      concurrency = 1
      max         = 1
      memory      = "1Gi"
      cpu_idle    = true
    }
    email-agent = {
      sa      = "agent"
      command = ["uvicorn", "--factory", "sca.services.agents:email_app", "--host", "0.0.0.0", "--port", "8080"]
      env = merge(local.common_env, local.gmail_env, {
        SCA_EMAIL_AGENT_URL     = local.run_url["email-agent"] # its own URL: agent card + audience
        SCA_A2A_ALLOWED_CALLERS = local.sa_email["supervisor"]
      })
      secrets     = local.secret_env["agent"]
      healthz     = true
      sql         = true # thread memory (pgvector) when SCA_MEMORY_ENABLED=true
      gmail       = local.gmail_mounted
      concurrency = 4
      max         = 3
      memory      = "2Gi" # room for the optional ONNX injection classifier
      cpu_idle    = true
    }
    risk-agent = {
      sa      = "agent"
      command = ["uvicorn", "--factory", "sca.services.agents:risk_app", "--host", "0.0.0.0", "--port", "8080"]
      env = merge(local.common_env, {
        SCA_RISK_AGENT_URL      = local.run_url["risk-agent"]
        SCA_A2A_ALLOWED_CALLERS = local.sa_email["supervisor"]
      })
      secrets     = local.secret_env["agent"]
      healthz     = true
      sql         = false
      gmail       = false
      concurrency = 8
      max         = 3
      memory      = "1Gi"
      cpu_idle    = true
    }
    mcp = {
      sa          = "mcp"
      command     = ["python", "-m", "sca.mcp_server.server", "--http"]
      env         = merge(local.common_env, { SCA_API_URL = local.run_url["api"] })
      secrets     = local.secret_env["mcp"]
      healthz     = false # MCP serves /mcp only: default TCP startup probe
      sql         = false
      gmail       = false
      concurrency = 20
      max         = 2
      memory      = "512Mi"
      cpu_idle    = true
    }
  }
}

resource "google_cloud_run_v2_service" "backend" {
  for_each            = local.backend
  name                = "sca-${each.key}"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false

  template {
    service_account                  = local.sa_email[each.value.sa]
    timeout                          = "900s"
    max_instance_request_concurrency = each.value.concurrency

    scaling {
      min_instance_count = 0
      max_instance_count = each.value.max
    }

    dynamic "volumes" {
      for_each = each.value.sql ? [1] : []
      content {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.pg.connection_name]
        }
      }
    }

    dynamic "volumes" {
      for_each = each.value.gmail ? [1] : []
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
      command = each.value.command

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = each.value.memory
        }
        cpu_idle          = each.value.cpu_idle
        startup_cpu_boost = true
      }

      dynamic "env" {
        for_each = each.value.env
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = each.value.secrets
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

      dynamic "volume_mounts" {
        for_each = each.value.sql ? [1] : []
        content {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }

      dynamic "volume_mounts" {
        for_each = each.value.gmail ? [1] : []
        content {
          name       = "gmail"
          mount_path = "/secrets/gmail"
        }
      }

      dynamic "startup_probe" {
        for_each = each.value.healthz ? [1] : []
        content {
          http_get {
            path = "/healthz"
          }
          period_seconds    = 5
          failure_threshold = 24
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, client, client_version]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.access,
    google_secret_manager_secret_version.database_url,
    google_secret_manager_secret_version.api_key,
    google_secret_manager_secret_version.api_keys,
    google_project_iam_member.sql_client,
  ]
}

# Review UI: nginx with the static build. VITE_API_URL and the OAuth client ID are baked in
# at build time (deploy.sh passes the API URL from `terraform output`).
resource "google_cloud_run_v2_service" "web" {
  name                = "sca-web"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false

  template {
    service_account = local.sa_email["web"]

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = local.web_image
      ports {
        container_port = 80
      }
      resources {
        limits = {
          cpu    = "1"
          memory = "256Mi"
        }
        cpu_idle = true
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, client, client_version]
  }
}
