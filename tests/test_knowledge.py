"""Permission-aware retrieval: the user's rights decide which documents are searched at all."""

from __future__ import annotations

import pytest
from test_services import call, tool_token

from gap.policy.engine import PolicyEngine
from gap.tools.knowledge import Document, load_documents, readable, search

DOCS = load_documents()
USERS = {"alice": {"roles": ["support_agent"], "region": "EU"},
         "bob": {"roles": ["supervisor"], "region": "US"},
         "carol": {"roles": ["auditor"], "region": "ALL"}}


def visible(user: str, docs: list[Document] = DOCS) -> list[Document]:
    obligations = PolicyEngine().decide(USERS[user], "docs.read").obligations
    return readable(docs, obligations["classifications"], obligations["regions"])


@pytest.mark.parametrize("user, expected", [
    ("alice", ["KB-101", "KB-102", "KB-104"]),                      # public and internal, EU
    ("bob", ["KB-101", "KB-103", "KB-104", "KB-201", "KB-202"]),    # adds confidential, US
    ("carol", ["KB-101", "KB-102", "KB-103", "KB-104", "KB-301"]),  # audit, every region
])
def test_each_role_reads_only_its_documents(user, expected):
    assert [d.id for d in visible(user)] == expected


def test_restricted_documents_are_readable_by_no_demo_role():
    assert all("KB-401" not in [d.id for d in visible(u)] for u in USERS)


def test_missing_obligations_mean_nothing_is_readable():
    assert readable(DOCS, [], ["*"]) == [] and readable(DOCS, ["public"], []) == [
        d for d in DOCS if d.classification == "public" and d.region == "ALL"]


def test_a_role_without_the_grant_is_denied():
    assert PolicyEngine().decide({"roles": ["guest"], "region": "EU"}, "docs.read").allowed is False


def test_filtering_after_ranking_would_lose_results():
    """Why the filter runs first. Two hidden documents rank above alice's for this query."""
    query = "refund over 500"
    post_filtered = [d.id for d in search(DOCS, query) if d in visible("alice")]
    assert post_filtered == ["KB-101"]                                       # hidden ones took the top slots
    assert [d.id for d in search(visible("alice"), query)] == ["KB-101", "KB-104", "KB-102"]


@pytest.mark.parametrize("query", ["refund over 500", "goodwill credit playbook", "legal hold", "returns procedure",
                                   "fraud escalation runbook", "customer account"])
def test_hidden_documents_change_nothing_about_a_search(query):
    """Results and their order are what they would be if the hidden documents were never loaded."""
    without_hidden = [d for d in DOCS if d in visible("alice")]
    assert search(visible("alice"), query) == search(visible("alice", without_hidden), query)


async def test_the_server_searches_with_the_users_rights(stack):
    query = {"query": "Goodwill credit playbook"}
    alice = await call(9203, tool_token("alice", "knowledge-mcp"), "search_docs", **query)
    bob = await call(9203, tool_token("bob", "knowledge-mcp"), "search_docs", **query)
    assert alice == {"allowed": True, "results": []}                   # same shape as "no match"
    assert [d["id"] for d in bob["results"]] == ["KB-201"]
    assert bob["results"][0]["source"] == "kb://KB-201"                # every hit can be cited
