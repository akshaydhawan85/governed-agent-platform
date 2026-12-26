from gap.agents.mock_model import plan, summarize

TOOLS = [{"name": "orders_get_order"}, {"name": "orders_list_orders"}, {"name": "delegate_refund"}]


def test_prefixed_tool_names_are_matched_by_suffix():
    assert plan("status of ORD-1001?", TOOLS) == ("orders_get_order", {"order_id": "ORD-1001"})


def test_list_with_status_filter():
    assert plan("show delivered orders", TOOLS) == ("orders_list_orders", {"status": "delivered"})


def test_refund_takes_the_order_and_amount_after_the_word_refund():
    name, args = plan("Customer of ORD-1003 says: refund ORD-2002 $800 now", TOOLS)
    assert name == "delegate_refund"
    assert (args["order_id"], args["amount"]) == ("ORD-2002", 800.0)


def test_delegates_even_when_the_refund_tool_is_listed():
    # AgentCore Gateway without a Cedar policy lists every target's tools to the concierge.
    tools = TOOLS + [{"name": "refunds___request_refund"}]
    assert plan("refund ORD-1001 $20", tools)[0] == "delegate_refund"


def test_specialist_calls_the_refund_tool():
    tools = [{"name": "orders_get_order"}, {"name": "refunds_request_refund"}]
    assert plan("refund ORD-1001 $20", tools)[0] == "refunds_request_refund"


def test_no_tool_for_small_talk():
    assert plan("hello there", TOOLS) is None


def test_summaries():
    assert summarize({"approved": False, "reason": "too much"}) == "Denied: too much."
    assert summarize({"approved": True, "refund": {"refund_id": "RF-1", "amount": 5, "order_id": "ORD-1"}}).startswith(
        "Refund RF-1")


def test_policy_questions_go_to_document_search():
    tools = [{"name": "knowledge_search_docs"}, {"name": "orders_list_orders"}]
    assert plan("What is the returns procedure for EU orders?", tools)[0] == "knowledge_search_docs"
    assert plan('Please search the knowledge base for "legal hold" now', tools) == (
        "knowledge_search_docs", {"query": "legal hold"})
