# Every secret lives in Secret Manager. Terraform fills the ones it can generate (database URL,
# API key). You add the others once with `gcloud secrets versions add` (see README), then list
# them in var.populated_secrets so the services get them. Values never pass through Terraform
# variables or tfvars.
#
# consumers: which runtime identities may read the secret and get it as an env var.
#   supervisor = API + event worker, agent = email/risk agents, mcp, watcher

locals {
  secrets = {
    "database-url"        = { env = "SCA_DATABASE_URL", consumers = ["supervisor", "agent", "watcher"], managed = true }
    "api-key"             = { env = "SCA_API_KEY", consumers = ["mcp"], managed = true }
    "api-keys"            = { env = "SCA_API_KEYS", consumers = ["supervisor"], managed = true }
    "anthropic-api-key"   = { env = "SCA_ANTHROPIC_API_KEY", consumers = ["supervisor", "agent"], managed = false }
    "azure-api-key"       = { env = "SCA_AZURE_API_KEY", consumers = ["supervisor", "agent"], managed = false }
    "alt-api-key"         = { env = "SCA_ALT_API_KEY", consumers = ["supervisor", "agent"], managed = false }
    "embedding-api-key"   = { env = "SCA_EMBEDDING_API_KEY", consumers = ["agent"], managed = false }
    "sf-client-id"        = { env = "SCA_SF_CLIENT_ID", consumers = ["supervisor", "watcher"], managed = false }
    "sf-client-secret"    = { env = "SCA_SF_CLIENT_SECRET", consumers = ["supervisor", "watcher"], managed = false }
    "langfuse-secret-key" = { env = "SCA_LANGFUSE_SECRET_KEY", consumers = ["supervisor", "agent"], managed = false }
    # Mounted as a file (authorized-user JSON from `sca gmail-auth`), not an env var
    "gmail-token" = { env = "", consumers = ["agent", "watcher"], managed = false }
  }

  # A secret is wired in when Terraform manages its value or you have added one
  live_secrets = {
    for k, v in local.secrets : k => v if v.managed || contains(var.populated_secrets, k)
  }

  # Env-var secrets per consumer: { supervisor = { "database-url" = "SCA_DATABASE_URL", ... } }
  secret_env = {
    for c in ["supervisor", "agent", "mcp", "watcher"] : c => {
      for k, v in local.live_secrets : k => v.env if v.env != "" && contains(v.consumers, c)
    }
  }

  gmail_mounted = contains(keys(local.live_secrets), "gmail-token")
}

resource "google_secret_manager_secret" "s" {
  for_each  = local.secrets
  secret_id = "sca-${each.key}"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "random_password" "api_key" {
  length  = 40
  special = false
}

resource "google_secret_manager_secret_version" "database_url" {
  secret      = google_secret_manager_secret.s["database-url"].id
  secret_data = local.database_url
}

resource "google_secret_manager_secret_version" "api_key" {
  secret      = google_secret_manager_secret.s["api-key"].id
  secret_data = random_password.api_key.result
}

resource "google_secret_manager_secret_version" "api_keys" {
  secret      = google_secret_manager_secret.s["api-keys"].id
  secret_data = random_password.api_key.result
}
