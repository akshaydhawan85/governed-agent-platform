variable "name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "gap"
}

variable "region" {
  description = "AWS Region with Bedrock AgentCore."
  type        = string
  default     = "us-west-2"
}

variable "image_tag" {
  description = "Tag of the image pushed to the ECR repository this stack creates."
  type        = string
}

# ------------------------------------------------------------------ identity
# Your organisation's OAuth server (Cognito, Okta, Entra ID, Keycloak...). It must
# support RFC 8693 token exchange and mint tokens for the audiences below.

variable "oidc_discovery_url" {
  description = "OpenID discovery URL; must end in /.well-known/openid-configuration."
  type        = string
}

variable "issuer" {
  description = "Token issuer (iss)."
  type        = string
}

variable "jwks_url" {
  description = "JWKS URL used by the services to verify tokens themselves."
  type        = string
}

variable "token_url" {
  description = "Token endpoint used for on-behalf-of exchanges."
  type        = string
}

variable "gateway_client_id" {
  description = "OAuth client the AgentCore Gateway uses for token exchange."
  type        = string
  default     = "agent-gateway"
}

variable "gateway_client_secret" {
  description = "Secret for gateway_client_id. Write-only: never stored in Terraform state."
  type        = string
  sensitive   = true
  ephemeral   = true
}

variable "gateway_client_secret_version" {
  description = "Bump to rotate gateway_client_secret."
  type        = number
  default     = 1
}

variable "audiences" {
  description = "Token audience for each hop. Each service accepts only its own."
  type = object({
    concierge     = string
    gateway       = string
    orders_mcp    = string
    refunds_mcp   = string
    refunds_agent = string
  })
  default = {
    concierge     = "support-concierge"
    gateway       = "agent-gateway"
    orders_mcp    = "orders-mcp"
    refunds_mcp   = "refunds-mcp"
    refunds_agent = "refunds-specialist"
  }
}

# --------------------------------------------------------------------- model

variable "model_provider" {
  description = "scripted (no model calls), bedrock, or anthropic."
  type        = string
  default     = "bedrock"
}

variable "model_id" {
  description = "Bedrock model or inference profile id for the agents. Empty uses the Strands default."
  type        = string
  default     = ""
}
