# 0003. Keep every authorization decision outside the model

**Status:** accepted

## Context

A language model follows instructions in whatever it reads: the user's message, a tool result, or a note in a customer record. Prompt injection cannot be fully prevented by the prompt. If the model decides whether a refund is allowed, a well-worded order note can decide it instead.

## Decision

The model chooses *what to try*. Code it cannot influence decides *what is allowed*:

1. **The gateway:** which tools a caller may see and call, from token claims only (scope, actor, audience).
2. **The tool server:** checks the scope and the actor chain again, then asks the policy service.
3. **The policy service:** data-aware rules in `policies.yaml`, such as region, refundable status and per-role limits. It denies anything not listed, and the client denies whenever the service cannot answer.

The tools take no "approved" or "admin" arguments, and nothing the model writes reaches a decision except the order id and amount, which policy checks against the data.

## Consequences

- The evals use a scripted model that **obeys injected instructions on purpose**. The injection scenarios pass because policy refuses the action, not because the model resisted it. A better model makes the system nicer to use, not safer.
- Policy lives in one reviewed file, with unit tests, and the same rules apply to every agent.
- Denials come back as plain reasons ("exceeds your limit of 100.00; escalate to a supervisor"), so the agent can explain them and a person can act on them.
- What the model may *say* is not controlled here. It can repeat any data the user is allowed to see.

## Alternatives considered

- **Guardrail prompts and input classifiers.** Useful as a first filter, but probabilistic, and they say nothing about which rows a user may touch.
- **Authorization inside each tool's code.** Puts the rules in many places. Here, tools check only their scope and any actor rule specific to them, and leave the rest to the policy service.
- **A general policy engine (OPA, Cedar).** The right choice at scale. A small YAML engine keeps this repo readable, and `gap.policy.client` is the single seam where a real engine would plug in.
