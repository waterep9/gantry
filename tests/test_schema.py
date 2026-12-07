"""JSON Schema 子集的校验语义。"""

from __future__ import annotations

import pytest

from gantry import jsonschema


def errors(value, schema):
    return jsonschema.validate(value, schema)


def test_object_required_and_additional():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": ["a"],
        "additionalProperties": False,
    }
    assert errors({"a": "x"}, schema) == []
    assert any("必填" in e for e in errors({}, schema))
    assert any("额外字段" in e for e in errors({"a": "x", "b": 1}, schema))


def test_bool_is_not_integer():
    schema = {"type": "integer"}
    assert errors(1, schema) == []
    assert errors(True, schema) != []


def test_number_accepts_integer():
    assert errors(3, {"type": "number"}) == []


def test_type_union():
    schema = {"type": ["string", "null"]}
    assert errors(None, schema) == []
    assert errors("x", schema) == []
    assert errors(1, schema) != []


def test_numeric_bounds_and_multiple():
    schema = {"type": "integer", "minimum": 2, "maximum": 10, "multipleOf": 2}
    assert errors(4, schema) == []
    assert errors(1, schema)
    assert errors(12, schema)
    assert errors(5, schema)


def test_exclusive_bounds():
    schema = {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1}
    assert errors(0.5, schema) == []
    assert errors(0, schema) != []
    assert errors(1, schema) != []


def test_string_length_pattern_format():
    schema = {"type": "string", "minLength": 2, "maxLength": 4, "pattern": "^[a-z]+$"}
    assert errors("ab", schema) == []
    assert errors("a", schema) != []
    assert errors("abcde", schema) != []
    assert errors("AB", schema) != []
    assert errors("not-an-email", {"type": "string", "format": "email"}) != []
    assert errors("2026-12-07", {"type": "string", "format": "date"}) == []


def test_enum_and_const():
    assert errors("CNY", {"enum": ["CNY", "USD"]}) == []
    assert errors("EUR", {"enum": ["CNY", "USD"]}) != []
    assert errors("x", {"const": "x"}) == []
    assert errors("y", {"const": "x"}) != []


def test_array_items_bounds_unique():
    schema = {"type": "array", "items": {"type": "integer"},
              "minItems": 1, "maxItems": 2, "uniqueItems": True}
    assert errors([1], schema) == []
    assert errors([], schema) != []
    assert errors([1, 2, 3], schema) != []
    assert errors([1, 1], schema) != []
    assert errors([1, "x"], schema) != []


def test_object_property_count():
    schema = {"type": "object", "minProperties": 1, "maxProperties": 2}
    assert errors({}, schema) != []
    assert errors({"a": 1}, schema) == []
    assert errors({"a": 1, "b": 2, "c": 3}, schema) != []


def test_nested_path_in_message():
    schema = {"type": "object", "properties": {
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "sku": {"type": "string"}}, "required": ["sku"]}}}}
    messages = errors({"items": [{"sku": "A"}, {}]}, schema)
    assert any("$.items[1].sku" in m for m in messages)


def test_additional_properties_schema():
    schema = {"type": "object", "additionalProperties": {"type": "integer"}}
    assert errors({"a": 1}, schema) == []
    assert errors({"a": "x"}, schema) != []


def test_any_of_and_one_of():
    any_schema = {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    assert errors("x", any_schema) == []
    assert errors(1, any_schema) == []
    assert errors(1.5, any_schema) != []

    one_schema = {"oneOf": [{"type": "number"}, {"type": "integer"}]}
    assert errors(1, one_schema) != []   # integer 同时满足 number
    assert errors(1.5, one_schema) == []


def test_all_of():
    schema = {"allOf": [{"type": "object", "required": ["a"]},
                        {"type": "object", "required": ["b"]}]}
    assert errors({"a": 1, "b": 2}, schema) == []
    assert errors({"a": 1}, schema) != []


def test_check_schema_rejects_unknown_keyword():
    with pytest.raises(jsonschema.SchemaError):
        jsonschema.check_schema({"type": "object", "props": {}})


def test_check_schema_rejects_bad_type_and_regex():
    with pytest.raises(jsonschema.SchemaError):
        jsonschema.check_schema({"type": "date"})
    with pytest.raises(jsonschema.SchemaError):
        jsonschema.check_schema({"type": "string", "pattern": "([a-z"})


def test_check_schema_rejects_unknown_format():
    with pytest.raises(jsonschema.SchemaError):
        jsonschema.check_schema({"type": "string", "format": "credit-card"})


def test_check_schema_nested_properties():
    with pytest.raises(jsonschema.SchemaError):
        jsonschema.check_schema({"type": "object",
                                 "properties": {"a": {"type": "object", "zzz": 1}}})


def test_type_mismatch_short_circuits():
    schema = {"type": "string", "minLength": 100}
    assert len(errors(1, schema)) == 1
