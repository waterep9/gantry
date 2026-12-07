"""工具目录：版本不可变、单活版本、发布期校验。"""

from __future__ import annotations

import pytest

from gantry.errors import Conflict, NotFound, SchemaInvalid, Unprocessable
from helpers import tool_spec


def _create(env, name="demo.echo", **over):
    return env.deps.registry.create(name, "回显", "回显请求体", "测试", "tester",
                                    tool_spec(env.base_url, **over), "tester")


def test_create_tool_starts_as_draft(env):
    detail = _create(env)
    assert detail["head_version"] is None
    assert detail["versions"][0]["status"] == "draft"
    assert detail["versions"][0]["spec"]["connector"]["method"] == "POST"


def test_publish_sets_head_and_is_immutable(env):
    _create(env)
    detail = env.deps.registry.publish("demo.echo", 1, "tester", "首发")
    assert detail["head_version"] == 1
    assert detail["versions"][0]["status"] == "published"
    with pytest.raises(Conflict):
        env.deps.registry.update_draft("demo.echo", 1, tool_spec(env.base_url), "tester")
    with pytest.raises(Conflict):
        env.deps.registry.publish("demo.echo", 1, "tester")


def test_new_version_deprecates_previous(env):
    _create(env)
    env.deps.registry.publish("demo.echo", 1, "tester")
    env.deps.registry.new_draft("demo.echo", "tester")
    env.deps.registry.publish("demo.echo", 2, "tester")
    detail = env.deps.registry.detail("demo.echo")
    statuses = {v["version"]: v["status"] for v in detail["versions"]}
    assert statuses == {1: "deprecated", 2: "published"}
    assert detail["head_version"] == 2


def test_new_draft_rejected_when_pending_draft_exists(env):
    _create(env)
    env.deps.registry.publish("demo.echo", 1, "tester")
    env.deps.registry.new_draft("demo.echo", "tester")
    with pytest.raises(Conflict):
        env.deps.registry.new_draft("demo.echo", "tester")


def test_draft_cannot_be_invoked_but_old_version_can(env):
    _create(env)
    with pytest.raises(Conflict):
        env.deps.registry.resolve("demo.echo", for_invoke=True)
    env.deps.registry.publish("demo.echo", 1, "tester")
    env.deps.registry.new_draft("demo.echo", "tester")
    env.deps.registry.publish("demo.echo", 2, "tester")
    # head 是 v2；显式钉 v1（已 deprecated）仍可解析
    pinned = env.deps.registry.resolve("demo.echo", 1, for_invoke=True)
    assert pinned.version == 1
    assert pinned.status == "deprecated"


def test_deprecate_head_clears_head(env):
    _create(env)
    env.deps.registry.publish("demo.echo", 1, "tester")
    detail = env.deps.registry.deprecate("demo.echo", 1, "tester")
    assert detail["head_version"] is None
    with pytest.raises(Conflict):
        env.deps.registry.publish("demo.echo", 1, "tester")


def test_unknown_tool_and_version(env):
    with pytest.raises(NotFound):
        env.deps.registry.detail("nope.none")
    _create(env)
    with pytest.raises(NotFound):
        env.deps.registry.resolve("demo.echo", 9)


@pytest.mark.parametrize("name", ["Demo", "demo", "demo.echo.extra.more", "_x.y", "a" * 40])
def test_invalid_tool_names(env, name):
    with pytest.raises(Unprocessable):
        env.deps.registry.create(name, "t", "d", "c", "o", tool_spec(env.base_url), "t")


def test_duplicate_tool_rejected(env):
    _create(env)
    with pytest.raises(Conflict):
        _create(env)


@pytest.mark.parametrize("over,message", [
    ({"description": ""}, "description"),
    ({"side_effect": "sideways"}, "side_effect"),
    ({"cost": -1}, "cost"),
    ({"max_attempts": 9}, "max_attempts"),
    ({"retry_safe": True, "side_effect": "destructive"}, "retry_safe"),
    ({"input_schema": {"type": "array"}}, "object"),
    ({"connector": {"success_status": [0]}}, "success_status"),
    ({"connector": {"response_map": {"x": "payload.id"}}}, "response_map"),
])
def test_spec_validation_rejections(env, over, message):
    with pytest.raises(SchemaInvalid) as exc:
        _create(env, **over)
    assert message in exc.value.message


def test_off_allowlist_host_rejected(env):
    with pytest.raises(Exception) as exc:
        _create(env, connector={"url": "http://169.254.169.254/latest/meta-data"})
    assert "白名单" in str(exc.value)


def test_undeclared_env_secret_rejected(env):
    with pytest.raises(SchemaInvalid):
        _create(env, connector={"headers": {"Authorization": "Bearer {{env.PAY_TOKEN}}"}})


def test_declared_env_secret_accepted(env):
    detail = _create(env, secret_refs=["PAY_TOKEN"],
                     connector={"headers": {"Authorization": "Bearer {{env.PAY_TOKEN}}"}})
    assert detail["versions"][0]["spec"]["secret_refs"] == ["PAY_TOKEN"]


def test_unknown_schema_keyword_rejected_at_publish(env):
    spec = tool_spec(env.base_url)
    spec["input_schema"]["props"] = {}
    with pytest.raises(SchemaInvalid):
        env.deps.registry.create("demo.echo", "t", "d", "c", "o", spec, "t")


def test_manifest_openai_shape(env):
    manifest = env.deps.registry.manifest("openai", env.agent, env.deps.policy)
    names = {item["function"]["name"] for item in manifest["tools"]}
    assert "orders__lookup" in names
    lookup = next(i for i in manifest["tools"] if i["function"]["name"] == "orders__lookup")
    assert lookup["type"] == "function"
    assert lookup["x-gantry"]["tool"] == "orders.lookup"
    assert lookup["function"]["parameters"]["required"] == ["order_id"]


def test_manifest_anthropic_and_policy_filter(env):
    manifest = env.deps.registry.manifest("anthropic", env.agent, env.deps.policy)
    names = {item["name"] for item in manifest["tools"]}
    assert "billing__refund" not in names  # 策略拒绝的工具不给模型看
    assert all("input_schema" in item for item in manifest["tools"])


def test_list_and_search(env):
    found = env.deps.registry.list("订单")
    assert len(found) >= 3
    assert env.deps.registry.list(status="published")
