output "api_url" {
  description = "REST API (VITE_API_URL for the UI build, SCA_API_URL for the CLI)."
  value       = local.run_url["api"]
}

output "web_url" {
  description = "Review UI. Add it to the OAuth client's authorised JavaScript origins."
  value       = local.run_url["web"]
}

output "mcp_url" {
  description = "MCP server (IAM-protected): `gcloud run services proxy sca-mcp --region <region>`."
  value       = "${local.run_url["mcp"]}/mcp"
}

output "registry" {
  description = "Artifact Registry path for the app and web images."
  value       = local.registry
}

output "region" {
  value = var.region
}

output "workload_identity_provider" {
  description = "GitHub repo variable GCP_WIF_PROVIDER."
  value       = google_iam_workload_identity_pool_provider.github.name
}

output "deployer_service_account" {
  description = "GitHub repo variable GCP_DEPLOYER_SA."
  value       = google_service_account.deployer.email
}

output "watcher_job" {
  value = length(google_cloud_run_v2_job.watcher) > 0 ? google_cloud_run_v2_job.watcher[0].name : ""
}

output "secrets_to_populate" {
  description = "Secrets you fill with `gcloud secrets versions add`, then list in populated_secrets."
  value       = [for k, v in local.secrets : "sca-${k}" if !v.managed]
}
