"""连接器请求模板：把「工具入参」编译成「一次具体的 HTTP 调用」。

为什么不用 Jinja2 之类的通用模板：这里只需要**取路径**这一种能力，不需要
表达式、过滤器、循环。能力越少，工具作者能越界的地方越少；整个求值器
30 行就能审计完，而一个通用模板引擎在工具定义里等于给了一个任意执行面。

支持的写法（``{{ ... }}`` 内）：
- ``input.order.id`` / ``input.items[0].sku``
- ``run.id`` / ``run.owner`` / ``step.id`` / ``tool.name``
- ``env.PAYMENTS_TOKEN`` —— 只能读取工具 spec 里 ``secret_refs`` 显式声明的变量
- 表达式末尾加 ``?`` 表示「可选」：路径不存在时渲染为 null，而不是报错
  （JSON 请求体会把 null 字段整个删掉，正好对应可选参数语义）

严格模式：路径不存在直接报错，而不是渲染成空串。工具把 ``amount`` 渲染成
空串打到上游，比直接失败危险得多。
"""

from __future__ import annotations

import re
from typing import Any

from .errors import TemplateError

_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_PATH_PART = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)((?:\[\d+\])*)$")
_INDEX = re.compile(r"\[(\d+)\]")

_ALLOWED_ROOTS = {"input", "run", "step", "tool", "env"}


class Context:
    __slots__ = ("data", "secrets")

    def __init__(self, input_: Any, run: dict, step: dict, tool: dict, secrets: dict[str, str]):
        self.data = {"input": input_, "run": run, "step": step, "tool": tool}
        self.secrets = secrets


def _walk(node: Any, parts: list[str], expr: str) -> Any:
    current = node
    for part in parts:
        match = _PATH_PART.match(part)
        if not match:
            raise TemplateError(f"表达式非法：{expr}", details={"expression": expr})
        name, indexes = match.groups()
        if isinstance(current, dict):
            if name not in current:
                raise TemplateError(f"路径不存在：{expr}（缺 {name}）",
                                    details={"expression": expr})
            current = current[name]
        else:
            raise TemplateError(f"路径不存在：{expr}（{name} 不可取子字段）",
                                details={"expression": expr})
        for raw_index in _INDEX.findall(indexes):
            index = int(raw_index)
            if not isinstance(current, list) or index >= len(current):
                raise TemplateError(f"下标越界：{expr}[{index}]",
                                    details={"expression": expr})
            current = current[index]
    return current


def evaluate(expr: str, ctx: Context) -> Any:
    optional = expr.endswith("?")
    if optional:
        expr = expr[:-1].strip()
    try:
        return _evaluate(expr, ctx)
    except TemplateError:
        if optional:
            return None
        raise


def _evaluate(expr: str, ctx: Context) -> Any:
    if expr.startswith("env."):
        name = expr[4:]
        if name not in ctx.secrets:
            raise TemplateError(
                f"未声明的环境变量：{name}（需在工具版本 secret_refs 中声明）",
                details={"expression": expr},
            )
        return ctx.secrets[name]
    parts = expr.split(".")
    root = parts[0]
    if root not in _ALLOWED_ROOTS:
        raise TemplateError(f"未知的取值根：{root}", details={"expression": expr})
    return _walk(ctx.data[root], parts[1:], expr)


def render_string(text: str, ctx: Context) -> Any:
    matches = list(_PLACEHOLDER.finditer(text))
    if not matches:
        return text
    # 整个字符串就是一个占位符时保留原始类型（数字仍是数字，对象仍是对象）
    if len(matches) == 1 and matches[0].span() == (0, len(text)):
        return evaluate(matches[0].group(1), ctx)
    out = []
    cursor = 0
    for match in matches:
        out.append(text[cursor:match.start()])
        value = evaluate(match.group(1), ctx)
        if isinstance(value, (dict, list)):
            raise TemplateError("对象/数组不能拼接进字符串",
                                details={"expression": match.group(1)})
        out.append("" if value is None else str(value))
        cursor = match.end()
    out.append(text[cursor:])
    return "".join(out)


def render(node: Any, ctx: Context) -> Any:
    if isinstance(node, str):
        return render_string(node, ctx)
    if isinstance(node, list):
        return [render(item, ctx) for item in node]
    if isinstance(node, dict):
        return {key: render(value, ctx) for key, value in node.items()}
    return node


def placeholder_names(node: Any) -> set[str]:
    """静态收集模板引用的根，用于发布期做「引用了未声明的 secret」这类检查。"""
    names: set[str] = set()
    if isinstance(node, str):
        for match in _PLACEHOLDER.finditer(node):
            names.add(match.group(1).split(".")[0])
    elif isinstance(node, list):
        for item in node:
            names |= placeholder_names(item)
    elif isinstance(node, dict):
        for value in node.values():
            names |= placeholder_names(value)
    return names
