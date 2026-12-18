# Deploying to Amazon Bedrock AgentCore

This deploys the same image and token rules as the local stack, with AgentCore Runtime hosting the agents and the MCP servers and AgentCore Gateway in place of agentgateway.

```
user ──(aud support-concierge)──▶ Runtime: concierge (HTTP)
   concierge ──(aud agent-gateway)──▶ AgentCore Gateway (MCP) ──(aud orders-mcp)──▶ Runtime: orders MCP
   concierge ──(aud refunds-specialist)──▶ Runtime: refunds agent (A2A)
      refunds agent ──(aud agent-gateway)──▶ AgentCore Gateway ──(aud refunds-mcp)──▶ Runtime: refunds MCP
```

> **Status:** `terraform validate` passes against AWS provider 6.75, and each entrypoint has been run locally. This stack has **not been applied to an AWS account**. Read it before you apply it, and expect to adjust it.

## What your identity provider must do

The local stack uses a development IdP that does all of this. In AWS you bring your own, and it has to support the following, or the tools fail closed:

1. **User tokens** for audience `support-concierge`, carrying `sub`, `roles`, `region` and `scope` (`orders:read`, `refunds:request`). The policy reads `roles` and `region`. Without them, every request is denied.
2. **RFC 8693 token exchange** that keeps `sub`, `roles` and `region`, lets the caller narrow `scope`, and **nests an `act` claim** naming the client that exchanged. The refunds server issues a refund only when `refunds-specialist` appears in that chain.
3. **These clients and exchanges, and no others:**

   | Client | May exchange a token it received for |
   |---|---|
   | `support-concierge` | `agent-gateway`, `refunds-specialist` |
   | `refunds-specialist` | `agent-gateway` |
   | `agent-gateway` (used by the AgentCore credential provider) | `orders-mcp`, `refunds-mcp` |

4. An OIDC discovery URL, which every runtime's JWT authorizer and the gateway use.

Check each point against your IdP's documentation. Support for token exchange, and especially for nested `act` claims, varies.

## Steps

```bash
cd deploy/agentcore/terraform
cp terraform.tfvars.example terraform.tfvars   # fill in your IdP's URLs
export TF_VAR_gateway_client_secret=...         # the agent-gateway client's secret; never written to state
terraform init
terraform apply -target=aws_ecr_repository.gap  # the runtimes need the image to exist
```

Build the arm64 image and push it with the tag from `image_tag`:

```bash
REPO=$(terraform output -raw ecr_repository_url)
aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
docker buildx build --platform linux/arm64 -f ../Dockerfile -t "$REPO:v0.1.0" --push ../../..
terraform apply
```

Store the two agents' client secrets. Terraform creates the secrets empty so the values never reach its state:

```bash
terraform output -json client_secret_arns
aws secretsmanager put-secret-value --secret-id <support-concierge arn> --secret-string '<secret>'
aws secretsmanager put-secret-value --secret-id <refunds-specialist arn> --secret-string '<secret>'
```

Call the concierge with a user token for audience `support-concierge`:

```bash
curl -s -X POST "$(terraform output -raw concierge_invoke_url)" \
  -H "Authorization: Bearer $USER_TOKEN" -H "Content-Type: application/json" \
  -d '{"prompt": "Refund $50 on ORD-1001, it arrived damaged"}'
```

To rotate the gateway client's secret, set the new value in `TF_VAR_gateway_client_secret`, increase `gateway_client_secret_version`, and apply.

## How this differs from the self-hosted stack

| | agentgateway (local) | AgentCore (here) |
|---|---|---|
| Concierge → refunds agent | through the gateway's A2A route, with a scope check and a rate limit | direct to the runtime; its JWT authorizer accepts only `refunds-specialist` tokens |
| "Only the specialist may call refund tools" | gateway CEL rule on `jwt.act.sub` hides the tool from the concierge, and the refunds server checks again | the gateway lists the refund tool to the concierge too; the refunds server's check is what refuses it. To hide it, add an AgentCore Policy (Cedar) rule or give each agent its own gateway (not done here) |
| Users without `refunds:request` | refused at the gateway's A2A route (HTTP 403) | the gateway target asks for `refunds:request`; the IdP should refuse to mint it, and the refunds server checks the scope again |
| Per-user rate limit | gateway `localRateLimit` | not configured |
| Tool names | `refunds_request_refund` | `refunds___request_refund` (the agents match on the suffix, so both work) |
| Audit | `.local/audit.jsonl` | one JSON line per decision on stdout, in CloudWatch Logs |

## Costs and cleanup

Runtimes, gateway calls, Bedrock model calls and CloudWatch Logs are billed. To run with no model calls, set `model_provider = "scripted"`. Remove everything with `terraform destroy`. The ECR repository is immutable, so delete its images first.
