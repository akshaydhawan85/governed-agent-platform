output "ecr_repository_url" {
  description = "Push the image here, tagged with var.image_tag."
  value       = aws_ecr_repository.gap.repository_url
}

output "concierge_runtime_arn" {
  description = "Invoke with a user token for the concierge audience."
  value       = aws_bedrockagentcore_agent_runtime.concierge.agent_runtime_arn
}

output "concierge_invoke_url" {
  value = "${local.invoke_base}/${urlencode(aws_bedrockagentcore_agent_runtime.concierge.agent_runtime_arn)}/invocations?qualifier=DEFAULT"
}

output "tools_gateway_url" {
  description = "AgentCore Gateway MCP endpoint (tokens for the gateway audience)."
  value       = aws_bedrockagentcore_gateway.tools.gateway_url
}

output "client_secret_arns" {
  description = "Set these values out of band with aws secretsmanager put-secret-value."
  value       = { for k, s in aws_secretsmanager_secret.client : k => s.arn }
}
