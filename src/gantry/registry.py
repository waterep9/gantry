"""工具目录与版本。

核心不变量
----------
1. **草稿可改、发布不可变**：``published`` / ``deprecated`` 的 spec 一经写入
   不再修改；任何改动都必须开新版本。agent 依赖的契约不能在某天悄悄变形。
2. **单活版本**：发布新版本时旧版本自动转 ``deprecated``，``head`` 指向新版本。
   运行实例仍然钉住自己启动时的版本（显式指定 deprecated 版本仍可解析），
   所以「升级」与「在途运行」互不影响。
3. 发布即校验：Schema 自校验、连接器字段、secret 声明、出站白名单，
   任何一条不过就拒绝发布 —— 坏契约不进目录。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from . import jsonschema, netguard, templating
from .config import Settings
from .errors import Conflict, NotFound, SchemaInvalid, Unprocessable
from .ids import new_id
from .store import Store, dumps, loads

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}(\.[a-z][a-z0-9_-]{0,31}){1,2}$")
SCOPE_RE = re.compile(r"^[a-z][a-z0-9:_-]{1,63}$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
SIDE_EFFECTS = {"read", "write", "destructive"}
DEFAULT_INPUT_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


@dataclass(frozen=True)
class ToolRef:
    name: str
    version: int
    status: str
    spec: dict[str, Any]
    digest: str

    @property
    def side_effect(self) -> str:
        return self.spec["side_effect"]

    @property
    def cost(self) -> int:
        return int(self.spec["cost"])

    def summary(self) -> dict[str, Any]:
        return {
            "tool": self.name, "version": self.version, "status": self.status,
            "digest": self.digest[:16], "side_effect": self.side_effect,
            "cost": self.cost, "description": self.spec["description"],
        }


def canonical(spec: dict[str, Any]) -> str:
    return json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_spec(raw: dict[str, Any], settings: Settings) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SchemaInvalid("工具 spec 必须是对象")
    desc = str(raw.get("description") or "").strip()
    if not desc:
        raise SchemaInvalid("工具 spec 必须包含 description（这是给模型看的调用说明）")

    input_schema = raw.get("input_schema") or DEFAULT_INPUT_SCHEMA
    output_schema = raw.get("output_schema")
    for label, schema in (("input_schema", input_schema), ("output_schema", output_schema)):
        if schema is None:
            continue
        try:
            jsonschema.check_schema(schema, f"$.{label}")
        except jsonschema.SchemaError as exc:
            raise SchemaInvalid(str(exc), details={"field": label}) from exc
    if not isinstance(input_schema, dict) or input_schema.get("type") != "object":
        raise SchemaInvalid("input_schema 顶层必须是 object（工具入参约定为对象）")

    side_effect = str(raw.get("side_effect") or "read")
    if side_effect not in SIDE_EFFECTS:
        raise SchemaInvalid(f"side_effect 必须是 {sorted(SIDE_EFFECTS)} 之一")

    connector = raw.get("connector")
    if not isinstance(connector, dict):
        raise SchemaInvalid("缺少 connector 定义")
    if str(connector.get("type") or "http") != "http":
        raise SchemaInvalid("当前只支持 http 连接器")
    method = str(connector.get("method") or "POST").upper()
    if method not in METHODS:
        raise SchemaInvalid(f"不支持的 HTTP 方法 {method}")
    url = netguard.check_url(connector.get("url"), settings)

    headers = connector.get("headers") or {}
    query = connector.get("query") or {}
    if not isinstance(headers, dict) or not isinstance(query, dict):
        raise SchemaInvalid("headers / query 必须是对象")
    body_mode = str(connector.get("body_mode") or ("none" if method == "GET" else "json"))
    if body_mode not in {"none", "json", "form", "raw"}:
        raise SchemaInvalid("body_mode 必须是 none/json/form/raw")
    body = connector.get("body")
    if body_mode in {"json", "form"} and body is not None and not isinstance(body, dict):
        raise SchemaInvalid("json/form 模式下 body 必须是对象")
    if body_mode == "raw" and not isinstance(body, str):
        raise SchemaInvalid("raw 模式下 body 必须是字符串模板")

    timeout_ms = int(connector.get("timeout_ms") or settings.default_timeout_ms)
    if not 50 <= timeout_ms <= 30_000:
        raise SchemaInvalid("timeout_ms 必须在 50..30000")
    max_bytes = int(connector.get("max_response_bytes") or settings.max_response_bytes)
    if not 1024 <= max_bytes <= 8 * 1024 * 1024:
        raise SchemaInvalid("max_response_bytes 必须在 1KiB..8MiB")

    success = connector.get("success_status")
    if success is None:
        success = [200, 201, 202, 204]
    if not isinstance(success, list) or not success or not all(
        isinstance(x, int) and 100 <= x <= 599 for x in success
    ):
        raise SchemaInvalid("success_status 必须是 100..599 的整数数组")

    response_map = connector.get("response_map") or {}
    if not isinstance(response_map, dict):
        raise SchemaInvalid("response_map 必须是对象")
    for key, path in response_map.items():
        if not isinstance(path, str) or not re.match(r"^(body|status|headers)(\.|$)", path):
            raise SchemaInvalid(f"response_map.{key} 必须以 body./status./headers. 开头")

    cost = int(raw.get("cost", 1))
    if not 0 <= cost <= 1000:
        raise SchemaInvalid("cost 必须在 0..1000")
    max_attempts = int(raw.get("max_attempts", 3 if side_effect == "read" else 1))
    if not 1 <= max_attempts <= 5:
        raise SchemaInvalid("max_attempts 必须在 1..5")
    retry_safe = bool(raw.get("retry_safe", side_effect == "read"))
    if retry_safe and side_effect == "destructive":
        raise SchemaInvalid("破坏性工具不允许 retry_safe（可能造成重复副作用）")

    scopes = raw.get("scopes") or []
    if not isinstance(scopes, list) or not all(
        isinstance(s, str) and SCOPE_RE.match(s) for s in scopes
    ):
        raise SchemaInvalid("scopes 必须是形如 payments:charge 的字符串数组")

    rate = raw.get("rate_limit") or {}
    burst = int(rate.get("burst", 20))
    per_sec = float(rate.get("per_sec", 10.0))
    if not 1 <= burst <= 10_000 or not 0 <= per_sec <= 10_000:
        raise SchemaInvalid("rate_limit 非法（burst>=1, per_sec>=0）")

    secret_refs = raw.get("secret_refs") or []
    if not isinstance(secret_refs, list) or not all(
        isinstance(s, str) and ENV_RE.match(s) for s in secret_refs
    ):
        raise SchemaInvalid("secret_refs 必须是环境变量名数组")

    # 模板里只能引用已声明的根；env.* 必须在 secret_refs 里声明
    names = templating.placeholder_names(
        {"headers": headers, "query": query, "body": body, "url": url}
    )
    unknown_roots = names - {"input", "run", "step", "tool", "env"}
    if unknown_roots:
        raise SchemaInvalid(f"模板引用了未知根：{sorted(unknown_roots)}")
    if "env" in names:
        used = set()
        for node in (headers, query, body, url):
            for expr in _env_expressions(node):
                used.add(expr)
        undeclared = used - set(secret_refs)
        if undeclared:
            raise SchemaInvalid(f"模板引用了未声明的环境变量：{sorted(undeclared)}")

    tags = raw.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise SchemaInvalid("tags 必须是字符串数组")

    return {
        "description": desc,
        "input_schema": input_schema,
        "output_schema": output_schema,
        "side_effect": side_effect,
        "connector": {
            "type": "http",
            "method": method,
            "url": url,
            "headers": {str(k): str(v) for k, v in headers.items()},
            "query": {str(k): v for k, v in query.items()},
            "body_mode": body_mode,
            "body": body,
            "timeout_ms": timeout_ms,
            "max_response_bytes": max_bytes,
            "success_status": success,
            "response_map": response_map,
        },
        "cost": cost,
        "max_attempts": max_attempts,
        "retry_safe": retry_safe,
        "scopes": scopes,
        "rate_limit": {"burst": burst, "per_sec": per_sec},
        "secret_refs": secret_refs,
        "tags": tags,
    }


def _env_expressions(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, str):
        for match in re.finditer(r"\{\{\s*(env\.[A-Z0-9_]+)\s*\}\}", node):
            found.append(match.group(1)[4:])
    elif isinstance(node, list):
        for item in node:
            found.extend(_env_expressions(item))
    elif isinstance(node, dict):
        for value in node.values():
            found.extend(_env_expressions(value))
    return found


class Registry:
    def __init__(self, store: Store, settings: Settings, audit=None):
        self.store = store
        self.settings = settings
        self.audit = audit

    # ---------------- 读 ----------------

    def list(self, query: str = "", status: str | None = None) -> list[dict[str, Any]]:
        rows = self.store.all("SELECT * FROM tools ORDER BY updated_at DESC")
        out = []
        for row in rows:
            if query and query.lower() not in (row["name"] + row["title"] + row["category"]).lower():
                continue
            head = None
            if row["head_version"] is not None:
                head = self.store.one(
                    "SELECT version, status, digest FROM tool_versions WHERE tool=? AND version=?",
                    (row["name"], row["head_version"]),
                )
            if status == "published" and (head is None or head["status"] != "published"):
                continue
            if status == "draft" and head is not None and head["status"] == "published":
                continue
            count = self.store.scalar(
                "SELECT COUNT(*) FROM tool_versions WHERE tool=?", (row["name"],), 0)
            out.append({
                "name": row["name"], "title": row["title"], "category": row["category"],
                "owner": row["owner"], "description": row["description"],
                "head_version": row["head_version"],
                "head_status": head["status"] if head else None,
                "versions": count, "updated_at": row["updated_at"],
            })
        return out

    def exists(self, name: str) -> bool:
        return self.store.one("SELECT 1 FROM tools WHERE name=?", (name,)) is not None

    def detail(self, name: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM tools WHERE name=?", (name,))
        if row is None:
            raise NotFound(f"工具不存在：{name}")
        versions = self.store.all(
            "SELECT version, status, digest, note, created_at, published_at, published_by, spec "
            "FROM tool_versions WHERE tool=? ORDER BY version DESC",
            (name,),
        )
        return {
            "name": row["name"], "title": row["title"], "category": row["category"],
            "owner": row["owner"], "description": row["description"],
            "head_version": row["head_version"], "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "versions": [
                {"version": v["version"], "status": v["status"], "digest": v["digest"],
                 "note": v["note"], "created_at": v["created_at"],
                 "published_at": v["published_at"], "published_by": v["published_by"],
                 "spec": loads(v["spec"], {})}
                for v in versions
            ],
        }

    def resolve(self, name: str, version: int | None = None,
                for_invoke: bool = False) -> ToolRef:
        tool = self.store.one("SELECT * FROM tools WHERE name=?", (name,))
        if tool is None:
            raise NotFound(f"工具不存在：{name}")
        target = version if version is not None else tool["head_version"]
        if target is None:
            if self.store.scalar("SELECT COUNT(*) FROM tool_versions WHERE tool=?",
                                 (name,), 0):
                raise Conflict(f"工具 {name} 还没有已发布版本，只有草稿")
            raise NotFound(f"工具 {name} 还没有任何版本")
        row = self.store.one(
            "SELECT * FROM tool_versions WHERE tool=? AND version=?", (name, target))
        if row is None:
            raise NotFound(f"工具 {name} 不存在版本 v{target}")
        if for_invoke and row["status"] == "draft":
            raise Conflict(f"工具 {name} v{target} 仍是草稿，不能调用")
        if for_invoke and version is None and row["status"] != "published":
            raise Conflict(f"工具 {name} 当前头部版本不可调用（状态 {row['status']}）")
        return ToolRef(name=name, version=row["version"], status=row["status"],
                       spec=loads(row["spec"], {}), digest=row["digest"])

    # ---------------- 写 ----------------

    def create(self, name: str, title: str, description: str, category: str,
               owner: str, spec: dict[str, Any], actor: str) -> dict[str, Any]:
        if not NAME_RE.match(name or ""):
            raise Unprocessable(
                "工具名需形如 payments.charge（小写字母开头，允许点分层，最长三段）",
                details={"field": "name"})
        if self.exists(name):
            raise Conflict(f"工具已存在：{name}")
        normalized = normalize_spec(spec, self.settings)
        now = time.time()
        digest = hashlib.sha256(canonical(normalized).encode("utf-8")).hexdigest()
        with self.store.write() as c:
            c.execute(
                "INSERT INTO tools(name, title, description, category, owner, head_version,"
                " created_at, updated_at) VALUES (?,?,?,?,?,NULL,?,?)",
                (name, title or name, description, category or "general", owner, now, now),
            )
            c.execute(
                "INSERT INTO tool_versions(tool, version, status, spec, digest, note, created_at)"
                " VALUES (?,1,'draft',?,?,?,?)",
                (name, dumps(normalized), digest, "初始草稿", now),
            )
        if self.audit:
            self.audit.append(actor, "tool.created", f"tool:{name}", {"version": 1})
        return self.detail(name)

    def update_draft(self, name: str, version: int, spec: dict[str, Any], actor: str) -> dict:
        row = self.store.one(
            "SELECT * FROM tool_versions WHERE tool=? AND version=?", (name, version))
        if row is None:
            raise NotFound(f"工具 {name} 不存在版本 v{version}")
        if row["status"] != "draft":
            raise Conflict(f"v{version} 已发布，不可修改；请新建草稿版本")
        normalized = normalize_spec(spec, self.settings)
        digest = hashlib.sha256(canonical(normalized).encode("utf-8")).hexdigest()
        with self.store.write() as c:
            c.execute("UPDATE tool_versions SET spec=?, digest=? WHERE tool=? AND version=?",
                      (dumps(normalized), digest, name, version))
            c.execute("UPDATE tools SET updated_at=? WHERE name=?", (time.time(), name))
        if self.audit:
            self.audit.append(actor, "tool.draft_updated", f"tool:{name}",
                              {"version": version, "digest": digest[:16]})
        return self.detail(name)

    def new_draft(self, name: str, actor: str) -> dict:
        head_row = self.store.one(
            "SELECT spec FROM tool_versions WHERE tool=? ORDER BY version DESC LIMIT 1", (name,))
        if head_row is None:
            raise NotFound(f"工具不存在：{name}")
        latest = self.store.scalar(
            "SELECT MAX(version) FROM tool_versions WHERE tool=?", (name,), 0)
        with self.store.write() as c:
            pending = c.execute(
                "SELECT version FROM tool_versions WHERE tool=? AND status='draft'", (name,)
            ).fetchone()
            if pending:
                raise Conflict(f"已存在草稿 v{pending['version']}，请先发布或复用")
            c.execute(
                "INSERT INTO tool_versions(tool, version, status, spec, digest, note, created_at)"
                " VALUES (?,?,'draft',?,?,?,?)",
                (name, latest + 1, head_row["spec"],
                 hashlib.sha256(head_row["spec"].encode()).hexdigest(), "从最新版本复制",
                 time.time()),
            )
            c.execute("UPDATE tools SET updated_at=? WHERE name=?", (time.time(), name))
        if self.audit:
            self.audit.append(actor, "tool.draft_created", f"tool:{name}",
                              {"version": latest + 1})
        return self.detail(name)

    def publish(self, name: str, version: int, actor: str, note: str = "") -> dict:
        row = self.store.one(
            "SELECT * FROM tool_versions WHERE tool=? AND version=?", (name, version))
        if row is None:
            raise NotFound(f"工具 {name} 不存在版本 v{version}")
        if row["status"] == "published":
            raise Conflict(f"v{version} 已是发布状态")
        if row["status"] == "deprecated":
            raise Conflict("已废弃版本不能重新发布，请开新版本")
        # 重新规范化一次：settings 可能变了（白名单收紧），旧草稿不能绕过新边界
        normalized = normalize_spec(loads(row["spec"], {}), self.settings)
        digest = hashlib.sha256(canonical(normalized).encode("utf-8")).hexdigest()
        now = time.time()
        with self.store.write() as c:
            c.execute(
                "UPDATE tool_versions SET status='published', spec=?, digest=?, note=?,"
                " published_at=?, published_by=? WHERE tool=? AND version=?",
                (dumps(normalized), digest, note, now, actor, name, version),
            )
            c.execute(
                "UPDATE tool_versions SET status='deprecated' WHERE tool=? AND status='published'"
                " AND version<>?", (name, version))
            c.execute("UPDATE tools SET head_version=?, updated_at=? WHERE name=?",
                      (version, now, name))
        if self.audit:
            self.audit.append(actor, "tool.published", f"tool:{name}",
                              {"version": version, "digest": digest[:16]})
        return self.detail(name)

    def deprecate(self, name: str, version: int, actor: str) -> dict:
        row = self.store.one(
            "SELECT status FROM tool_versions WHERE tool=? AND version=?", (name, version))
        if row is None:
            raise NotFound(f"工具 {name} 不存在版本 v{version}")
        if row["status"] != "published":
            raise Conflict("只有已发布版本可以废弃")
        with self.store.write() as c:
            c.execute("UPDATE tool_versions SET status='deprecated' WHERE tool=? AND version=?",
                      (name, version))
            c.execute("UPDATE tools SET head_version=NULL, updated_at=? WHERE name=? AND head_version=?",
                      (time.time(), name, version))
        if self.audit:
            self.audit.append(actor, "tool.deprecated", f"tool:{name}", {"version": version})
        return self.detail(name)

    # ---------------- 对外清单 ----------------

    def manifest(self, fmt: str = "openai", principal: dict | None = None,
                 policy=None) -> dict[str, Any]:
        tools = []
        for item in self.list(status="published"):
            ref = self.resolve(item["name"], for_invoke=True)
            if principal is not None and policy is not None:
                decision = policy.evaluate(ref.name, ref.side_effect, principal)
                if decision["effect"] == "deny":
                    continue
            fn_name = ref.name.replace(".", "__")
            entry = {
                "name": fn_name,
                "description": ref.spec["description"],
                "input_schema": ref.spec["input_schema"],
                "x-gantry": {
                    "tool": ref.name, "version": ref.version,
                    "side_effect": ref.side_effect, "cost": ref.cost,
                    "scopes": ref.spec["scopes"],
                },
            }
            if fmt == "anthropic":
                entry = {"name": fn_name, "description": entry["description"],
                         "input_schema": entry["input_schema"], "x-gantry": entry["x-gantry"]}
            else:
                entry = {"type": "function",
                         "function": {"name": fn_name, "description": entry["description"],
                                      "parameters": entry["input_schema"]},
                         "x-gantry": entry["x-gantry"]}
            tools.append(entry)
        return {"format": fmt, "count": len(tools), "tools": tools,
                "generated_at": time.time()}


def new_tool_id() -> str:
    return new_id("tool")
