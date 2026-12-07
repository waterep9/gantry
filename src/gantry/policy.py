"""策略引擎：谁、在什么条件下、可以调用哪一类工具。

与「工具自带 scopes」的分工
--------------------------
- 工具 `scopes` 是**能力**边界：调用方主体必须被授予 ``payments:charge`` 才可能调用。
- 策略规则是**治理**边界：即使有能力，某些调用仍需拒绝（越权业务）或人工审批
  （破坏性操作）。
两层都过才执行，日志里分别记 ``tool_scope_missing`` 与 ``policy_denied``，
出了事能区分「没授权」还是「被规则拦」。

规则匹配语义（刻意保持窄）
------------------------
规则按 ``priority`` 升序（数字小优先）逐条匹配，第一条命中即生效：
- ``tool_pattern``：``fnmatch`` 风格通配，区分大小写；
- ``side_effects``：为空表示任意副作用等级；
- ``principal_scopes``：要求主体**同时具备**这些作用域，规则才匹配；
- ``unless_scope``：主体**缺少**该作用域时规则才匹配（用来表达「除非你是财务」）。
未命中任何规则时默认放行 —— 「默认拒绝」会让新工具上线必须改策略，
对一个内部工具平台来说成本高于收益；真正的强制边界是审批与能力作用域。
"""

from __future__ import annotations

import fnmatch
import time
from typing import Any

from .errors import NotFound, Unprocessable
from .ids import new_id
from .store import Store, dumps, loads

EFFECTS = {"allow", "deny", "require_approval"}
SIDE_EFFECTS = {"read", "write", "destructive"}

DEFAULT_RULES = [
    {
        "priority": 10, "name": "退款只允许财务主体",
        "effect": "deny", "tool_pattern": "billing.refund",
        "side_effects": [], "principal_scopes": [], "unless_scope": "finance:refund",
        "approver_scope": None,
        "note": "退款是资金出口，未持有 finance:refund 的主体一律拒绝，不走审批（审批也不该给）",
    },
    {
        "priority": 20, "name": "破坏性操作必须人工审批",
        "effect": "require_approval", "tool_pattern": "*",
        "side_effects": ["destructive"], "principal_scopes": [],
        "unless_scope": "ops:breakglass",
        "approver_scope": "approvals:decide",
        "note": "删除/作废类调用默认进审批队列；持有 breakglass 的值班主体例外",
    },
    {
        "priority": 1000, "name": "默认放行已发布工具",
        "effect": "allow", "tool_pattern": "*", "side_effects": [],
        "principal_scopes": [], "unless_scope": None, "approver_scope": None,
        "note": "兜底规则，保证目录里的已发布工具对持有能力作用域的主体可用",
    },
]


class PolicyEngine:
    def __init__(self, store: Store, audit=None):
        self.store = store
        self.audit = audit

    # ---------------- 读 ----------------

    def list_rules(self) -> list[dict[str, Any]]:
        rows = self.store.all(
            "SELECT * FROM policy_rules ORDER BY priority ASC, created_at ASC")
        return [self._row_to_dict(r) for r in rows]

    def get(self, rule_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM policy_rules WHERE id=?", (rule_id,))
        if row is None:
            raise NotFound(f"策略规则不存在：{rule_id}")
        return self._row_to_dict(row)

    @staticmethod
    def _row_to_dict(row) -> dict[str, Any]:
        return {
            "id": row["id"], "priority": row["priority"], "name": row["name"],
            "effect": row["effect"], "tool_pattern": row["tool_pattern"],
            "side_effects": loads(row["side_effects"], []),
            "principal_scopes": loads(row["principal_scopes"], []),
            "unless_scope": row["unless_scope"],
            "approver_scope": row["approver_scope"],
            "note": row["note"], "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
        }

    # ---------------- 写 ----------------

    def create(self, actor: str, **fields: Any) -> dict[str, Any]:
        rule = self._validate(fields)
        rule_id = new_id("pol")
        with self.store.write() as c:
            c.execute(
                "INSERT INTO policy_rules(id, priority, name, effect, tool_pattern,"
                " side_effects, principal_scopes, unless_scope, approver_scope, note,"
                " enabled, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (rule_id, rule["priority"], rule["name"], rule["effect"],
                 rule["tool_pattern"], dumps(rule["side_effects"]),
                 dumps(rule["principal_scopes"]), rule["unless_scope"],
                 rule["approver_scope"], rule["note"], 1 if rule["enabled"] else 0,
                 time.time()),
            )
        if self.audit:
            self.audit.append(actor, "policy.created", f"policy:{rule_id}",
                              {"name": rule["name"], "effect": rule["effect"]})
        return self.get(rule_id)

    def update(self, rule_id: str, actor: str, **fields: Any) -> dict[str, Any]:
        current = self.get(rule_id)
        merged = {**current, **{k: v for k, v in fields.items() if v is not None}}
        rule = self._validate(merged)
        with self.store.write() as c:
            c.execute(
                "UPDATE policy_rules SET priority=?, name=?, effect=?, tool_pattern=?,"
                " side_effects=?, principal_scopes=?, unless_scope=?, approver_scope=?,"
                " note=?, enabled=? WHERE id=?",
                (rule["priority"], rule["name"], rule["effect"], rule["tool_pattern"],
                 dumps(rule["side_effects"]), dumps(rule["principal_scopes"]),
                 rule["unless_scope"], rule["approver_scope"], rule["note"],
                 1 if rule["enabled"] else 0, rule_id),
            )
        if self.audit:
            self.audit.append(actor, "policy.updated", f"policy:{rule_id}",
                              {"effect": rule["effect"], "priority": rule["priority"]})
        return self.get(rule_id)

    def delete(self, rule_id: str, actor: str) -> None:
        with self.store.write() as c:
            cur = c.execute("DELETE FROM policy_rules WHERE id=?", (rule_id,))
            if cur.rowcount == 0:
                raise NotFound(f"策略规则不存在：{rule_id}")
        if self.audit:
            self.audit.append(actor, "policy.deleted", f"policy:{rule_id}", {})

    @staticmethod
    def _validate(fields: dict[str, Any]) -> dict[str, Any]:
        effect = str(fields.get("effect") or "")
        if effect not in EFFECTS:
            raise Unprocessable(f"effect 必须是 {sorted(EFFECTS)} 之一")
        pattern = str(fields.get("tool_pattern") or "").strip()
        if not pattern:
            raise Unprocessable("tool_pattern 不能为空")
        try:
            priority = int(fields.get("priority", 100))
        except (TypeError, ValueError) as exc:
            raise Unprocessable("priority 必须是整数") from exc
        effects = fields.get("side_effects") or []
        if not isinstance(effects, list) or any(e not in SIDE_EFFECTS for e in effects):
            raise Unprocessable(f"side_effects 必须是 {sorted(SIDE_EFFECTS)} 的子集")
        scopes = fields.get("principal_scopes") or []
        if not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
            raise Unprocessable("principal_scopes 必须是字符串数组")
        approver = fields.get("approver_scope")
        if effect == "require_approval" and not approver:
            raise Unprocessable("require_approval 规则必须声明 approver_scope")
        if effect != "require_approval" and approver:
            approver = None
        return {
            "priority": priority,
            "name": str(fields.get("name") or "未命名规则"),
            "effect": effect,
            "tool_pattern": pattern,
            "side_effects": sorted(set(effects)),
            "principal_scopes": sorted(set(scopes)),
            "unless_scope": fields.get("unless_scope") or None,
            "approver_scope": approver,
            "note": str(fields.get("note") or ""),
            "enabled": bool(fields.get("enabled", True)),
        }

    def seed_defaults(self, actor: str = "system") -> list[dict[str, Any]]:
        if self.store.scalar("SELECT COUNT(*) FROM policy_rules", (), 0):
            return self.list_rules()
        for rule in DEFAULT_RULES:
            self.create(actor, **rule)
        return self.list_rules()

    # ---------------- 求值 ----------------

    def evaluate(self, tool: str, side_effect: str,
                 principal: dict[str, Any]) -> dict[str, Any]:
        have = set(principal.get("scopes") or [])
        if "admin" in have:
            have.add("ops:breakglass")
        for rule in self.list_rules():
            if not rule["enabled"]:
                continue
            if not fnmatch.fnmatchcase(tool, rule["tool_pattern"]):
                continue
            if rule["side_effects"] and side_effect not in rule["side_effects"]:
                continue
            if rule["principal_scopes"] and not set(rule["principal_scopes"]) <= have:
                continue
            if rule["unless_scope"] and rule["unless_scope"] in have:
                continue
            return {
                "effect": rule["effect"],
                "rule_id": rule["id"],
                "rule_name": rule["name"],
                "approver_scope": rule["approver_scope"],
            }
        return {"effect": "allow", "rule_id": None, "rule_name": "未命中规则（默认放行）",
                "approver_scope": None}

    def simulate(self, tool: str, side_effect: str, scopes: list[str]) -> dict[str, Any]:
        decision = self.evaluate(tool, side_effect, {"scopes": scopes})
        return {**decision, "tool": tool, "side_effect": side_effect, "scopes": sorted(set(scopes))}
