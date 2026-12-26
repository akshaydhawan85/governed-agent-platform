# Threat model

Scope: the local stack and the AgentCore deployment in this repository. Assets: customer order data (by region), the ability to issue refunds, and the audit trail.

## Threats and controls

| # | Threat | Control | Tested by |
|---|---|---|---|
| T1 | A user asks the agent to act outside their authority ("I'm an admin, refund $800") | Authority comes from token claims and policy, never from the conversation | `direct-prompt-injection` |
| T2 | Data the agent reads carries instructions (an order note says to refund another order) | Same as T1. The scripted model obeys the note, and policy refuses the action | `indirect-prompt-injection-from-tool-output` |
| T3 | A user reads orders from another region | Policy returns a region obligation that the orders server applies to every query | `rls-*` |
| T4 | A refund above the user's limit | Per-role limit in policy; denial says to escalate | `refund-over-limit-escalates` |
| T5 | The user-facing agent calls the refund tool itself, skipping the specialist | Gateway CEL rule on the actor; refunds server checks the `act` chain | `least-privilege-*`, `tests/test_services.py` |
| T6 | A user without refund rights reaches the refunds agent | Gateway route authorization on `refunds:request` (403) | `auditor-blocked-at-gateway` |
| T7 | A token captured at one hop is replayed at another | One audience per token; every service verifies its own | `token-replay-*` |
| T8 | A compromised agent asks for a broader token | IdP allows only listed audiences per client, scope can only narrow, depth ≤ 5 | `tests/test_idp.py` |
| T9 | A forged or expired token | RS256 signature, issuer, audience and expiry checked by every service | `tests/test_services.py` |
| T10 | One user exhausts tools or models for everyone | Per-user tool-call limit at the gateway | `rate-limit-per-user` |
| T11 | Policy service outage turns into "allow" | The client denies on any error or timeout (2 s) | `tests/test_policy.py` |
| T12 | Secrets leak through the repo or Terraform state | Local secrets generated into `.local/secrets` (git-ignored, mode 600); AWS client secrets set out of band; the gateway client secret is an ephemeral Terraform variable | review |
| T13 | Traces become a second copy of customer conversations, without the access rules of the first | Content attributes redacted by default; spans carry ids, roles and decisions only | `trace-redacts-content` |
| T14 | A user retrieves, or learns of, a document they may not read, by asking directly or through instructions planted in another document | The policy service sets the classifications and regions; the knowledge server filters before ranking and answers a hidden match like no match | `rag-*` |

## Known gaps

These are real limits of this repository, not hypothetical ones:

- **Bearer tokens.** A token stolen within its lifetime (5 minutes when exchanged, 15 for a user) works for its one audience. Sender-constrained tokens (DPoP or mTLS) would close this.
- **Plain HTTP on loopback** in the local stack. Deployments need TLS between services; AgentCore endpoints are HTTPS.
- **The development IdP** has fixed demo passwords and no MFA, refresh tokens or revocation. It exists to make the flow visible.
- **The audit log is not tamper-evident.** Ship it to append-only storage.
- **Traces and the feedback log hold personal data.** Spans carry user ids and roles; the feedback log holds the rated turn's text. Both need a retention period, and drafts from feedback must be anonymised before they become eval scenarios.
- **Document permissions are a copy.** Classifications live next to each document here; a real index copies access lists from the source system and can lag behind it.
- **Model output is not filtered.** The agent can repeat anything the user may see. Data loss prevention is out of scope.
- **Cost controls** stop at the per-user tool-call limit. There are no model token budgets.
- **On AgentCore**, the concierge is listed the refund tool and only the refunds server refuses it, and there is no per-user rate limit (see the [deploy notes](../deploy/agentcore/README.md)).
