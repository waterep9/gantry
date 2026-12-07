"""策略引擎：拒绝 / 审批 / 放行，以及规则优先级与作用域语义。"""

from __future__ import annotations

import pytest

from gantry.errors import Unprocessable


def test_default_rules_seeded(env):
    rules = env.deps.policy.list_rules()
    assert len(rules) == 3
    assert [r["priority"] for r in rules] == sorted(r["priority"] for r in rules)


def test_read_tool_allowed(env):
    decision = env.deps.policy.evaluate("orders.lookup", "read", env.agent)
    assert decision["effect"] == "allow"


def test_destructive_requires_approval(env):
    decision = env.deps.policy.evaluate("orders.purge", "destructive", env.agent)
    assert decision["effect"] == "require_approval"
    assert decision["approver_scope"] == "approvals:decide"


def test_breakglass_bypasses_approval(env):
    decision = env.deps.policy.evaluate(
        "orders.purge", "destructive", {"scopes": ["ops:breakglass"]})
    assert decision["effect"] == "allow"


def test_refund_denied_for_agent_but_finance_needs_approval(env):
    # 两层控制叠加：非财务主体被 deny 规则直接拒绝（不给申请审批的机会）；
    # 财务主体越过 deny 规则后，仍然落进「破坏性操作需审批」——大额资金出口
    # 保持双人复核，而不是有权限就能一键打款。
    assert env.deps.policy.evaluate("billing.refund", "destructive", env.agent)["effect"] == "deny"
    assert env.deps.policy.evaluate(
        "billing.refund", "destructive", env.finance)["effect"] == "require_approval"


def test_rule_priority_wins(env):
    env.deps.policy.create("tester", priority=1, name="测试拒绝", effect="deny",
                           tool_pattern="payments.*", side_effects=[], principal_scopes=[],
                           note="临时规则")
    assert env.deps.policy.evaluate("payments.charge", "write", env.agent)["effect"] == "deny"


def test_principal_scope_condition(env):
    env.deps.policy.create("tester", priority=5, name="仅限高级主体",
                           effect="deny", tool_pattern="reports.*",
                           principal_scopes=["tier:basic"])
    basic = {"scopes": ["tier:basic"]}
    advanced = {"scopes": ["tier:pro"]}
    assert env.deps.policy.evaluate("reports.sales", "read", basic)["effect"] == "deny"
    assert env.deps.policy.evaluate("reports.sales", "read", advanced)["effect"] == "allow"


def test_disabled_rule_is_skipped(env):
    rule = env.deps.policy.create("tester", priority=1, name="禁用规则", effect="deny",
                                  tool_pattern="*")
    env.deps.policy.update(rule["id"], "tester", enabled=False)
    assert env.deps.policy.evaluate("orders.lookup", "read", env.agent)["effect"] == "allow"


def test_update_and_delete_rule(env):
    rule = env.deps.policy.create("tester", priority=7, name="临时", effect="deny",
                                  tool_pattern="demo.*")
    updated = env.deps.policy.update(rule["id"], "tester", priority=3, name="改名")
    assert updated["priority"] == 3 and updated["name"] == "改名"
    env.deps.policy.delete(rule["id"], "tester")
    with pytest.raises(Exception):
        env.deps.policy.get(rule["id"])


def test_rule_validation(env):
    with pytest.raises(Unprocessable):
        env.deps.policy.create("t", effect="maybe", tool_pattern="*")
    with pytest.raises(Unprocessable):
        env.deps.policy.create("t", effect="require_approval", tool_pattern="*")
    with pytest.raises(Unprocessable):
        env.deps.policy.create("t", effect="deny", tool_pattern="", priority=1)
    with pytest.raises(Unprocessable):
        env.deps.policy.create("t", effect="deny", tool_pattern="*",
                               side_effects=["unknown"])


def test_simulate_returns_decision_context(env):
    result = env.deps.policy.simulate("orders.purge", "destructive", ["runs:invoke"])
    assert result["effect"] == "require_approval"
    assert result["tool"] == "orders.purge"


def test_admin_gets_breakglass_implicitly(env):
    decision = env.deps.policy.evaluate("orders.purge", "destructive", env.admin)
    assert decision["effect"] == "allow"
