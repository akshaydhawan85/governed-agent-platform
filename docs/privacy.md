# Privacy: consent, data-subject requests and retention

This page covers what the platform keeps about a person, for how long, what they agreed to,
and how they can see it or have it erased.

Code: `src/gap/privacy/`. Endpoints: on the policy service (`src/gap/policy/service.py`).
Tests: `tests/test_consent.py`.

## Consent by purpose

A purpose says what the assistant may do with a person's data. Each tool in `policies.yaml`
names the purpose it serves, and authorization layer L2 checks it on every call (see
[identity and authorization](identity-and-authz.md)).

| Purpose | Basis | Default | Used by |
|---|---|---|---|
| `order-history` | contract | on | `orders.list_orders`, `orders.get_order` |
| `refund-processing` | contract | on | `refunds.request_refund` |
| `conversation-memory` | consent | **off** | the conversation memory store |
| `third-party-sharing` | consent | **off** | no tool yet; reserved for carrier and partner integrations |

A *contract* purpose is needed to give the service the person asked for. It is on unless the
person objects, and an objection is recorded as a revoke. A *consent* purpose is optional, and
it is off until the person opts in.

### How fast a revoke takes effect

On the next call.

- **Same machine.** `ConsentRegistry` keeps choices in one JSON file (`GAP_CONSENT_STORE`,
  default `.local/consent.json`, mode 600). Writers take a lock and replace the file atomically.
  Readers check the file's modification time on every call and reload when it has changed.
  A revoke made through the API is seen by the next tool call in every local process.
- **Another host.** `ConsentClient` asks `GET /v1/consent/check` and caches only "yes" answers,
  for `GAP_CONSENT_CACHE_TTL` seconds (default **2**). So a revoke reaches it within 2 seconds,
  and a grant reaches it at once. Any error counts as "no".
- **Mid-session.** A session that started with consent loses it on the next call after the
  revoke. `test_consent_revoked_mid_session_stops_the_next_tool_call` checks this.
- Revoking `conversation-memory` also deletes the memory already kept for that person.

### Endpoints

All of them need a token with audience `privacy-api`. The support console can sign in to it
by passing `resource=privacy-api`. A caller acts on their own data. Acting on someone
else's (`subject=`) needs the `privacy_officer` role.

| Method and path | What it does |
|---|---|
| `GET /v1/privacy/consent` | every purpose, with its basis and current state |
| `PUT /v1/privacy/consent/{purpose}` | grant (404 for an unknown purpose) |
| `DELETE /v1/privacy/consent/{purpose}` | revoke |
| `POST /v1/privacy/export` | everything the stores hold about the person, content included |
| `POST /v1/privacy/erase` | erase across every store; needs `{"confirm": true}` |
| `GET /v1/consent/check?purpose=&subject=` | the yes/no answer `ConsentClient` caches (service to service) |

## Data-subject requests

**Export** returns, for each store, the records about the person, along with their consent
choices. The export goes to the person (or a privacy officer). The audit record of the export,
`dsr.export`, holds counts only.

**Erase** applies the store's erasure action:

- **delete**: the person's records are removed.
- **pseudonymise**: the records stay, but the person's id is replaced by `erased-<random>`.
  The token is made from a random key that is thrown away, so it cannot be linked back to the
  person, or to the same person in another store. Counts and timings survive.
- **retain**: decision records stay as they are. They hold ids and outcomes, no content, and
  they are the evidence of what the platform did. They expire with their retention period.

Stores are rewritten in place under the same lock that appenders take (`gap.privacy.audit.locked`),
so a line appended during an erasure is not lost (`test_a_rewrite_never_loses_an_append_made_while_it_runs`).
The audit record of the erasure, `dsr.erase`, holds counts per store.

## Retention

`gap.privacy.dsr.RETENTION` is the one table the code follows. `python -m gap.privacy.dsr table`
prints it, and `python -m gap.privacy.dsr purge` applies it (run it daily).

| Store | Holds | Kept | On erase |
|---|---|---|---|
| feedback (`.local/feedback.jsonl`) | rated turns: the message, the reply, the comment | 30 days | delete |
| conversation memory (`.local/memory.jsonl`) | turns kept with consent for later sessions | 30 days | delete |
| access log (the audit log's `orders.list`, `orders.get`, `docs.search` events) | who listed or read which orders and documents (ids only) | 90 days | pseudonymise |
| decision audit (every other audit event: `refunds.request`, `idp.token_exchange`, `consent.*`, `dsr.*`, `llm.budget`, `guardrails.escalation`) | decisions and their reasons (ids only) | 400 days | retain |
| traces (`GAP_TRACE_FILE`, default `.local/traces.jsonl`) | spans: user id, roles, agent chain, decisions; no message text | 14 days | pseudonymise `user.id` |

Consent choices (`.local/consent.json`) are not in the table. They are kept while the person
uses the service, and an erasure deletes them.

### The audit log holds no content

Every audit record goes through `gap.privacy.audit.write`. The writer accepts only an
allow-list of fields (ids, outcomes, reasons, counts, actor chains), and it refuses long
strings, so a record cannot carry a prompt, a reply or a document. That is what makes it safe
to *retain* decision records after an erasure.

## Limits

- **Local files.** The stores are JSON and JSONL files on one machine. A deployment would
  use a database with row-level deletion and the same retention table.
- **Two writers append without the lock:** the concierge's feedback log and the trace file
  exporter. An erasure that runs while they write could miss a line written at the same moment.
  The next purge or erasure catches it.
- **The concierge's in-memory buffer of recent turns** (kept for feedback) is not reachable by
  an erasure. It is bounded, and it is lost when the process restarts.
- **Backups and shipped logs** are outside this code. Whatever copies the stores must apply the
  same retention.
- **The privacy endpoints live on the policy service.** They are not a separate service with
  their own deployment and access controls.
