"""模板求值语义：路径、可选参数、secret 声明边界。"""

from __future__ import annotations

import pytest

from gantry.errors import TemplateError
from gantry.templating import Context, placeholder_names, render, render_string


def ctx(**over):
    data = {
        "input": {"order": {"id": "O-1", "items": [{"sku": "A"}, {"sku": "B"}]},
                  "amount": 100, "flag": True, "tags": ["x"]},
        "run": {"id": "run_1", "owner": "agent"},
        "step": {"id": "stp_1"},
        "tool": {"name": "orders.lookup", "version": 2},
    }
    secrets = {"PAY_TOKEN": "s3cret"}
    data.update(over.pop("data", {}))
    secrets.update(over.pop("secrets", {}))
    return Context(data["input"], data["run"], data["step"], data["tool"], secrets)


def test_nested_and_index_paths():
    assert render_string("{{input.order.id}}", ctx()) == "O-1"
    assert render_string("{{input.order.items[1].sku}}", ctx()) == "B"
    assert render_string("{{input.order.items[0]}}", ctx()) == {"sku": "A"}


def test_whole_placeholder_keeps_type():
    assert render_string("{{input.amount}}", ctx()) == 100
    assert render_string("{{input.flag}}", ctx()) is True
    assert render_string("{{input.tags}}", ctx()) == ["x"]


def test_concatenation_stringifies():
    assert render_string("order={{input.order.id}}&amt={{input.amount}}", ctx()) == \
        "order=O-1&amt=100"


def test_object_in_concatenation_rejected():
    with pytest.raises(TemplateError):
        render_string("x={{input.order}}", ctx())


def test_missing_path_is_strict():
    with pytest.raises(TemplateError) as exc:
        render_string("{{input.missing}}", ctx())
    assert exc.value.code == "template_error"


def test_optional_missing_is_none():
    assert render_string("{{input.missing?}}", ctx()) is None
    assert render_string("{{input.amount?}}", ctx()) == 100


def test_unknown_root_rejected():
    with pytest.raises(TemplateError):
        render_string("{{secret.token}}", ctx())


def test_env_secret_declared_and_undeclared():
    assert render_string("Bearer {{env.PAY_TOKEN}}", ctx()) == "Bearer s3cret"
    with pytest.raises(TemplateError):
        render_string("{{env.OTHER_TOKEN}}", ctx())


def test_render_recursive_structure():
    node = {"a": "{{input.order.id}}", "b": ["{{input.amount}}", "x{{input.flag}}"],
            "c": {"d": "{{run.id}}"}}
    assert render(node, ctx()) == {"a": "O-1", "b": [100, "xTrue"], "c": {"d": "run_1"}}


def test_placeholder_names_collects_roots():
    node = {"a": "{{input.x}}", "b": ["{{run.id}}", "{{env.TOKEN}}"]}
    assert placeholder_names(node) == {"input", "run", "env"}


def test_bad_index_raises():
    with pytest.raises(TemplateError):
        render_string("{{input.order.items[9]}}", ctx())


def test_non_dict_traversal_raises():
    with pytest.raises(TemplateError):
        render_string("{{input.amount.value}}", ctx())
