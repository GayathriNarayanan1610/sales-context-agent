# One service account per role, each with only what that role needs. No keys are created:
# Cloud Run, Pub/Sub, Cloud Scheduler and GitHub Actions all get short-lived tokens.

locals {
  runtime_sas = {
    supervisor  = "API and event worker: runs the graph, calls the agents, writes approved CRM updates"
    agent       = "Email extraction and risk agents"
    mcp         = "MCP server: reads and starts runs through the API"
    watcher     = "Gmail / Salesforce watcher job: publishes account events"
    web         = "Review UI (static files, no permissions)"
    pubsub-push = "Identity Pub/Sub uses to push events to the worker"
    scheduler   = "Identity Cloud Scheduler uses to start the watcher job"
  }
}

resource "google_service_account" "sa" {
  for_each     = local.runtime_sas
  account_id   = "sca-${each.key}"
  display_name = "SCA ${each.key}"
  description  = each.value
}

locals {
  sa_email = { for k, v in google_service_account.sa : k => v.email }
}

# --- Secrets: each consumer reads only its own --------------------------------------------

resource "google_secret_manager_secret_iam_member" "access" {
  for_each = merge([
    for k, v in local.secrets : {
      for c in v.consumers : "${k}/${c}" => { secret = k, consumer = c }
    }
  ]...)
  secret_id = google_secret_manager_secret.s[each.value.secret].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${local.sa_email[each.value.consumer]}"
}

# --- Cloud SQL connector ----------------------------------------------------------------

resource "google_project_iam_member" "sql_client" {
  for_each = toset(["supervisor", "agent", "watcher"])
  project  = var.project_id
  role     = "roles/cloudsql.client"
  member   = "serviceAccount:${local.sa_email[each.value]}"
}

# --- Service-to-service invocation (Cloud Run IAM is the signature check) ----------------

resource "google_cloud_run_v2_service_iam_member" "agents_invoker" {
  for_each = toset(["email-agent", "risk-agent"])
  name     = google_cloud_run_v2_service.backend[each.value].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.sa_email["supervisor"]}"
}

resource "google_cloud_run_v2_service_iam_member" "worker_invoker" {
  name     = google_cloud_run_v2_service.backend["worker"].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.sa_email["pubsub-push"]}"
}

# The API and the UI are public at the IAM level: browsers cannot attach Google ID tokens to
# a Cloud Run front end. The API authenticates every request itself (Google sign-in for
# reviewers on an allowlist, X-API-Key for services); the UI is static files.
resource "google_cloud_run_v2_service_iam_member" "public" {
  for_each = { api = google_cloud_run_v2_service.backend["api"].name, web = google_cloud_run_v2_service.web.name }
  name     = each.value
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# MCP clients reach the MCP server with their own Google identity, e.g. through
# `gcloud run services proxy sca-mcp`. Grant invokers explicitly:
#   gcloud run services add-iam-policy-binding sca-mcp --member=user:you@x.com --role=roles/run.invoker
