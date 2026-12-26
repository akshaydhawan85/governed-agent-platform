# Governance mapping

How the controls in this repository line up with three frameworks that security and risk reviewers ask about: the OWASP Top 10 for LLM Applications (2025), the NIST AI Risk Management Framework, and the EU AI Act.

It records what this repository does and does not do. It is not a compliance claim and not legal advice. Control numbers (T1 to T12) refer to the [threat model](threat-model.md), which also names the eval or test behind each one.

**Status:** *Covered*: a control exists and is tested. *Partial*: a control exists but leaves a known hole. *Gap*: not handled here. *N/A*: the risk needs something this repository does not have.

## OWASP Top 10 for LLM Applications (2025)

| Risk | How it would show up here | What handles it | Status |
|---|---|---|---|
| LLM01 Prompt injection | A user claims to be an admin; an order note tells the agent to refund a different order | Authority comes from token claims and the policy service, never from text the model reads (T1, T2). Both cases are evals | Covered |
| LLM02 Sensitive information disclosure | An EU agent reads US orders; the model repeats data in its reply | The policy service returns a region rule that the orders server applies to every query (T3), and the same service limits which documents a search can return (T14). Model output is not filtered | Partial |
| LLM03 Supply chain | A tampered gateway binary or Python package | The agentgateway download is pinned to a version and checksum-verified. Python dependencies use version ranges with no lockfile, SBOM or dependency scanning in CI | Partial |
| LLM04 Data and model poisoning | Poisoned training or retrieval data | Nothing is trained or fine-tuned, and there is no retrieval corpus | N/A |
| LLM05 Improper output handling | Model output used as a tool argument | Tool arguments are typed and validated by the MCP servers, and every refund is decided by policy, not by the model's wording. Model text is not executed or rendered as HTML | Covered |
| LLM06 Excessive agency | The user-facing agent issues refunds itself; a read-only user reaches the refunds agent | The concierge cannot reach the refund tool (T5), the gateway blocks users without `refunds:request` (T6), tokens can only narrow (T8), limits come from policy (T4) | Covered |
| LLM07 System prompt leakage | An attacker extracts the system prompt | No rules or secrets live in prompts. Leaking a prompt reveals nothing that grants access ([ADR 0003](adr/0003-policy-outside-the-agent.md)) | Covered |
| LLM08 Vector and embedding weaknesses | A search returns documents the user may not read, or confirms that they exist | The knowledge server filters by the user's classifications and regions *before* ranking, so hidden documents affect neither results nor scores (T14). Keyword search, not a vector store; the same filter applies to one | Covered |
| LLM09 Misinformation | The agent tells the user a refund succeeded when it did not | Outcomes come from tool results, but there are no answer-quality evals that would catch a misstated result | Gap |
| LLM10 Unbounded consumption | One user exhausts tools or models | Per-user tool-call limit at agentgateway (T10). No model token budgets, and no per-user limit on the AgentCore path | Partial |

## NIST AI Risk Management Framework (AI RMF 1.0)

The framework has four functions. The [Generative AI Profile](https://doi.org/10.6028/NIST.AI.600-1) (NIST AI 600-1) applies them to generative AI.

| Function | What it asks for | What this repository provides | What a deployment would still need |
|---|---|---|---|
| Govern | Policies, accountability and a culture of managing AI risk | Decisions recorded as ADRs; access rules kept as code in [`policies.yaml`](../src/gap/policy/policies.yaml) and versioned in Git | Named owners, an AI system inventory, an approval process for new agents and tools |
| Map | Context, intended use and the risks that follow | [Architecture](architecture.md), the [threat model](threat-model.md) and its list of known gaps | An impact assessment for the people affected (customers, support staff) |
| Measure | Testing and tracking of the risks found | Unit tests and governance evals run in CI on every push; a trace per request with each policy decision on it; user ratings that become draft eval cases | Answer-quality metrics, and dashboards and alerts built on the traces |
| Manage | Prioritising, responding to and recovering from risks | Fail-closed policy client (T11), escalation above a user's limit (T4), per-user rate limits (T10), an audit log of decisions | An incident runbook; tamper-evident, retained audit storage |

## EU AI Act

The Act sorts AI systems by risk: prohibited practices, high-risk systems (Annex I products and the Annex III use cases), systems with transparency obligations (Article 50), and minimal risk. General-purpose AI models carry separate obligations, which fall on the model provider.

**Where this example sits.** A refund assistant used by support staff is not a prohibited practice and is not an Annex III use case, so it would most likely be minimal risk, with Article 50 applying where people interact with it directly (they must be told they are dealing with AI). The classification of a real deployment is a decision for its legal team.

**If the same platform carried a high-risk use case** (for example creditworthiness or hiring decisions), Articles 9 to 15 would apply. What this repository already contributes:

| Requirement | What exists here | What is missing |
|---|---|---|
| Art. 9 Risk management | Threat model, evals in CI | A documented risk process across the whole lifecycle |
| Art. 10 Data governance | Not applicable: no training data | Data governance for any training, fine-tuning or evaluation data |
| Art. 11 Technical documentation | Architecture, ADRs, threat model | The full Annex IV contents |
| Art. 12 Record-keeping | A JSON Lines audit log of tool calls and policy decisions, each linked to the request's trace | Retention rules and tamper-evident storage |
| Art. 13 Transparency to deployers | README with the limits written down | Formal instructions for use |
| Art. 14 Human oversight | Over-limit refunds are refused with an instruction to escalate | A reviewer workflow to approve, override or stop the agent |
| Art. 15 Accuracy, robustness and cybersecurity | Prompt-injection evals, signature and audience checks on every token, fail-closed policy | Accuracy metrics and robustness testing beyond the scripted model |

## The biggest gaps, in order

1. **No answer-quality evals** (LLM09, NIST Measure, Art. 15). The evals check what the agent did, not whether what it said was true. User feedback now produces draft cases, but nothing scores answers yet.
2. **Audit log is not tamper-evident** (NIST Manage, Art. 12). Ship it to append-only storage with a retention rule.
3. **No model token budgets** (LLM10). Only tool calls are rate-limited.
4. **No output filtering** (LLM02). The agent can repeat anything the user is allowed to see.
5. **No dependency lockfile or scanning** (LLM03).
