# Managed deployment on Amazon Bedrock AgentCore.
#
#   user --JWT(aud concierge)--> Runtime: concierge (HTTP)
#        concierge --OBO JWT(aud gateway)--> AgentCore Gateway (MCP, JWT authorizer)
#             Gateway --RFC 8693 exchange per target--> Runtime: orders MCP / refunds MCP
#        concierge --OBO JWT(aud refunds-specialist)--> Runtime: refunds agent (A2A)
#             refunds agent --OBO JWT(aud gateway)--> AgentCore Gateway --> refunds MCP
#
# Same code and the same token rules as the self-hosted stack in gateway/config.yaml.

data "aws_caller_identity" "current" {}

locals {
  prefix = replace(var.name, "-", "_") # runtime names allow letters, digits and underscores
  image  = "${aws_ecr_repository.gap.repository_url}:${var.image_tag}"

  identity_env = {
    IDP_ISSUER = var.issuer
    JWKS_URL   = var.jwks_url
    TOKEN_URL  = var.token_url
    AUDIT_LOG  = "-" # one JSON line per decision, to CloudWatch Logs
    POLICY_URL = "embedded"
  }

  model_env = merge(
    { GAP_MODEL = var.model_provider },
    var.model_id == "" ? {} : { GAP_MODEL_ID = var.model_id },
  )

  tool_servers = {
    orders  = { service = "orders-mcp", audience = var.audiences.orders_mcp, scope = "orders:read" }
    refunds = { service = "refunds-mcp", audience = var.audiences.refunds_mcp, scope = "refunds:request" }
  }

  # Runtimes are invoked at a URL that embeds their URL-encoded ARN.
  invoke_base = "https://bedrock-agentcore.${var.region}.amazonaws.com/runtimes"
}

# --------------------------------------------------------------------- image

resource "aws_ecr_repository" "gap" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

# ---------------------------------------------------------------------- IAM

data "aws_iam_policy_document" "agentcore_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "runtime" {
  name               = "${var.name}-agentcore-runtime"
  assume_role_policy = data.aws_iam_policy_document.agentcore_assume.json
}

data "aws_iam_policy_document" "runtime" {
  statement {
    sid       = "PullImage"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [aws_ecr_repository.gap.arn]
  }
  statement {
    sid       = "EcrToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
    resources = ["arn:aws:logs:${var.region}:${data.aws_caller_identity.current.account_id}:log-group:/aws/bedrock-agentcore/runtimes/*"]
  }
  statement {
    sid       = "Traces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "cloudwatch:PutMetricData"]
    resources = ["*"]
  }
  statement {
    sid       = "InvokeModel"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = ["arn:aws:bedrock:*::foundation-model/*", "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/*"]
  }
  statement {
    sid       = "ClientSecrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [for s in aws_secretsmanager_secret.client : s.arn]
  }
}

resource "aws_iam_role_policy" "runtime" {
  role   = aws_iam_role.runtime.id
  policy = data.aws_iam_policy_document.runtime.json
}

resource "aws_iam_role" "gateway" {
  name               = "${var.name}-agentcore-gateway"
  assume_role_policy = data.aws_iam_policy_document.agentcore_assume.json
}

# ------------------------------------------------------------ client secrets
# The agents exchange tokens on the user's behalf with their own OAuth client.
# Terraform creates empty secrets; set the values out of band so they never
# appear in state:  aws secretsmanager put-secret-value --secret-id <arn> --secret-string ...

resource "aws_secretsmanager_secret" "client" {
  for_each = toset(["support-concierge", "refunds-specialist"])
  name     = "${var.name}/oauth/${each.key}"
}

# ---------------------------------------------------- MCP tool server runtimes

resource "aws_bedrockagentcore_agent_runtime" "tool" {
  for_each = local.tool_servers

  agent_runtime_name = "${local.prefix}_${each.key}_mcp"
  description        = "${each.key} MCP server; accepts only tokens for audience ${each.value.audience}"
  role_arn           = aws_iam_role.runtime.arn

  agent_runtime_artifact {
    container_configuration {
      container_uri = local.image
    }
  }

  environment_variables = merge(local.identity_env, { GAP_SERVICE = each.value.service })

  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url    = var.oidc_discovery_url
      allowed_audience = [each.value.audience]
    }
  }

  # The MCP server verifies the token again and reads the user's claims from it.
  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  protocol_configuration {
    server_protocol = "MCP"
  }
}

# -------------------------------------------------------- AgentCore Gateway

resource "aws_bedrockagentcore_gateway" "tools" {
  name     = "${var.name}-tools"
  role_arn = aws_iam_role.gateway.arn

  authorizer_type = "CUSTOM_JWT"
  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url    = var.oidc_discovery_url
      allowed_audience = [var.audiences.gateway]
    }
  }

  protocol_type = "MCP"
}

# What the gateway needs to fetch exchanged tokens from AgentCore Identity: its
# own credential provider and that provider's client secret, nothing else.
# (Mirrors the role that AWS's bedrock-agentcore-starter-toolkit creates.)
data "aws_iam_policy_document" "gateway" {
  statement {
    sid       = "GetGateway"
    actions   = ["bedrock-agentcore:GetGateway"]
    resources = [aws_bedrockagentcore_gateway.tools.gateway_arn]
  }
  statement {
    sid     = "ExchangedTokens"
    actions = ["bedrock-agentcore:GetResourceOauth2Token"]
    resources = [
      "arn:aws:bedrock-agentcore:${var.region}:${data.aws_caller_identity.current.account_id}:token-vault/default",
      aws_bedrockagentcore_oauth2_credential_provider.gateway_obo.credential_provider_arn,
    ]
  }
  statement {
    sid       = "ProviderClientSecret"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_bedrockagentcore_oauth2_credential_provider.gateway_obo.client_secret_arn[0].secret_arn]
  }
}

resource "aws_iam_role_policy" "gateway" {
  role   = aws_iam_role.gateway.id
  policy = data.aws_iam_policy_document.gateway.json
}

# The gateway's own OAuth client, used to swap the caller's token for one minted
# for each tool server (RFC 8693). The user stays the subject; the gateway is the actor.
resource "aws_bedrockagentcore_oauth2_credential_provider" "gateway_obo" {
  name                       = "${var.name}-gateway-obo"
  credential_provider_vendor = "CustomOauth2"

  oauth2_provider_config {
    custom_oauth2_provider_config {
      client_id_wo                  = var.gateway_client_id
      client_secret_wo              = var.gateway_client_secret
      client_credentials_wo_version = var.gateway_client_secret_version
      client_authentication_method  = "CLIENT_SECRET_BASIC"

      oauth_discovery {
        discovery_url = var.oidc_discovery_url
      }

      on_behalf_of_token_exchange_config {
        grant_type = "TOKEN_EXCHANGE"
        token_exchange_grant_type_config {
          actor_token_content = "NONE"
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "tool" {
  for_each   = local.tool_servers
  depends_on = [aws_iam_role_policy.gateway]

  name               = each.key # tools appear to agents as <target>___<tool>
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    oauth {
      provider_arn = aws_bedrockagentcore_oauth2_credential_provider.gateway_obo.credential_provider_arn
      grant_type   = "TOKEN_EXCHANGE"
      # Narrow the exchanged token to what this tool server needs. A user who lacks
      # the scope (an auditor asking for a refund) gets no token for that server.
      scopes            = [each.value.scope]
      custom_parameters = { audience = each.value.audience }
    }
  }

  target_configuration {
    mcp {
      mcp_server {
        endpoint = "${local.invoke_base}/${urlencode(aws_bedrockagentcore_agent_runtime.tool[each.key].agent_runtime_arn)}/invocations?qualifier=DEFAULT"
      }
    }
  }
}

# -------------------------------------------------------------- agent runtimes

resource "aws_bedrockagentcore_agent_runtime" "refunds_agent" {
  agent_runtime_name = "${local.prefix}_refunds_agent"
  description        = "Refunds specialist (A2A); accepts only tokens for audience ${var.audiences.refunds_agent}"
  role_arn           = aws_iam_role.runtime.arn

  agent_runtime_artifact {
    container_configuration {
      container_uri = local.image
    }
  }

  environment_variables = merge(local.identity_env, local.model_env, {
    GAP_SERVICE                   = "refunds-agent"
    TOOLS_MCP_URL                 = aws_bedrockagentcore_gateway.tools.gateway_url
    REFUNDS_SPECIALIST_SECRET_ARN = aws_secretsmanager_secret.client["refunds-specialist"].arn
  })

  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url    = var.oidc_discovery_url
      allowed_audience = [var.audiences.refunds_agent]
    }
  }

  # The agent re-verifies the caller's token and exchanges it, so it needs the header.
  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  protocol_configuration {
    server_protocol = "A2A"
  }
}

resource "aws_bedrockagentcore_agent_runtime" "concierge" {
  agent_runtime_name = "${local.prefix}_concierge"
  description        = "User-facing support concierge; accepts only tokens for audience ${var.audiences.concierge}"
  role_arn           = aws_iam_role.runtime.arn

  agent_runtime_artifact {
    container_configuration {
      container_uri = local.image
    }
  }

  environment_variables = merge(local.identity_env, local.model_env, {
    GAP_SERVICE                  = "concierge"
    TOOLS_MCP_URL                = aws_bedrockagentcore_gateway.tools.gateway_url
    REFUNDS_AGENT_URL            = "${local.invoke_base}/${urlencode(aws_bedrockagentcore_agent_runtime.refunds_agent.agent_runtime_arn)}/invocations?qualifier=DEFAULT"
    REFUNDS_AGENT_AUDIENCE       = var.audiences.refunds_agent
    SUPPORT_CONCIERGE_SECRET_ARN = aws_secretsmanager_secret.client["support-concierge"].arn
  })

  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url    = var.oidc_discovery_url
      allowed_audience = [var.audiences.concierge]
    }
  }

  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  protocol_configuration {
    server_protocol = "HTTP"
  }
}
