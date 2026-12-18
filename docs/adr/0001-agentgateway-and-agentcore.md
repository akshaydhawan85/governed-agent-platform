# 0001. Run the same agents behind agentgateway and AgentCore

**Status:** accepted

## Context

Teams pick a gateway for agent traffic for reasons that have little to do with the agents: where they already run workloads, who operates what, and whether they may depend on one cloud. An agent platform that works only one way forces that choice on every agent team.

## Decision

Build the agents and tool servers once, against open protocols (MCP for tools, A2A between agents, OAuth 2.0 token exchange for identity), and ship two deployments:

- **Self-hosted:** [agentgateway](https://agentgateway.dev), configured in `gateway/config.yaml`.
- **Managed:** Amazon Bedrock AgentCore Runtime and AgentCore Gateway, in `deploy/agentcore/terraform`.

Neither the agents nor the tool servers know which gateway is in front of them. They read their URLs and audiences from the environment and verify every token themselves.

## Consequences

- One image, one set of token rules and one policy file serve both paths. The evals run against the self-hosted path in CI.
- The paths are not identical, and the differences are written down rather than hidden ([deploy notes](../../deploy/agentcore/README.md)):
  - agentgateway can hide a tool based on any token claim (CEL). AgentCore Gateway's equivalent is AgentCore Policy (Cedar), which this repo does not configure, so on AgentCore the refunds server's own check is what stops the concierge.
  - agentgateway also fronts the A2A call and rate-limits per user. On AgentCore the concierge calls the refunds agent's runtime directly, and that runtime's JWT authorizer accepts only `refunds-specialist` tokens.
- Because the tool servers enforce the rules that matter, a gap in either gateway weakens defence in depth but does not open a hole.

## Alternatives considered

- **AgentCore only.** Simplest to operate on AWS, but rules out teams that cannot depend on one cloud, and there is no local stack to run the evals against.
- **agentgateway only.** Portable, but leaves AWS teams to run and patch a gateway themselves.
- **A gateway written for this repo.** The author's [mcp-gateway](https://github.com/akshaydhawan85/mcp-gateway) shows the mechanics. A production platform should use a maintained gateway.
