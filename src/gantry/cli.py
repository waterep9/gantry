"""命令行入口。

``gantry demo`` 一条命令拉起「演示上游 + 平台 + 预置数据」，是为了让评审者
在 10 秒内看到真实链路；``gantry serve`` 才是生产形态（上游是你自己的业务
系统，令牌由密钥管理下发）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .config import Settings


def _apply_common(args: argparse.Namespace) -> Settings:
    if getattr(args, "data", None):
        os.environ["GANTRY_DATA_DIR"] = args.data
        os.environ["GANTRY_DB_PATH"] = str(Path(args.data) / "gantry.db")
    if getattr(args, "demo_url", None):
        os.environ["GANTRY_DEMO_BASE_URL"] = args.demo_url.rstrip("/")
    if getattr(args, "allowed_hosts", None):
        os.environ["GANTRY_ALLOWED_HOSTS"] = args.allowed_hosts
    return Settings.from_env()


def _seed(settings: Settings, base_url: str | None, with_example: bool = True):
    from .demo import seed, write_token_file
    from .app import build_deps

    deps = build_deps(settings)
    result = seed(deps.store, settings, deps.registry, deps.policy, deps.keys,
                  deps.audit, with_example=with_example, base_url=base_url)
    path = write_token_file(settings, result["tokens"])
    return deps, result, path


def cmd_seed(args: argparse.Namespace) -> int:
    settings = _apply_common(args)
    deps, result, path = _seed(settings, args.demo_url, with_example=not args.no_example)
    print(f"[gantry] 数据目录：{settings.data_dir}")
    print(f"[gantry] 新建工具：{result['tools'] or '（已存在，跳过）'}")
    if result["tokens"]:
        print("[gantry] 新建主体令牌（仅此一次显示明文）：")
        for name, token in sorted(result["tokens"].items()):
            print(f"  {name:9s} {token}")
    else:
        print("[gantry] 主体已存在，未重建令牌")
    if path:
        print(f"[gantry] 令牌文件：{path}")
    if result["example_run"]:
        print(f"[gantry] 演示运行：{result['example_run']['run_id']}")
    deps.store.close()
    return 0


def cmd_keys(args: argparse.Namespace) -> int:
    settings = _apply_common(args)
    from .app import build_deps

    deps = build_deps(settings)
    for key in deps.keys.list():
        flag = "已吊销" if key["revoked"] else "有效"
        print(f"{key['id']:24s} {key['name']:10s} {flag:6s} {','.join(key['scopes'])}")
    deps.store.close()
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    settings = _apply_common(args)
    from .app import build_deps

    deps = build_deps(settings)
    audit = deps.audit.verify()
    budget = deps.runs.verify_budget()
    print(json.dumps({"audit": audit, "budget": budget}, ensure_ascii=False, indent=2))
    deps.store.close()
    return 0 if audit["valid"] and budget["ok"] else 1


def cmd_serve(args: argparse.Namespace) -> int:
    settings = _apply_common(args)
    import uvicorn

    from .app import create_app

    app = create_app(settings)
    print(f"[gantry] 平台启动于 http://{args.host}:{args.port}（API 文档 /docs）")
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def cmd_upstream(args: argparse.Namespace) -> int:
    import uvicorn

    from .demo_upstream import create_demo_app

    print(f"[gantry] 演示上游启动于 http://127.0.0.1:{args.port}")
    uvicorn.run(create_demo_app(), host="127.0.0.1", port=args.port,
                log_level=args.log_level)
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    settings = _apply_common(args)
    from .demo_upstream import serve_in_thread

    base_url, server, thread = serve_in_thread(args.upstream_port)
    print(f"[gantry] 演示上游：{base_url}")
    os.environ["GANTRY_DEMO_BASE_URL"] = base_url
    settings = Settings.from_env()
    deps, result, path = _seed(settings, base_url, with_example=True)
    print(f"[gantry] 已写入演示工具 {len(result['tools'])} 个，策略规则 "
          f"{len(deps.policy.list_rules())} 条")
    if result["tokens"]:
        print("[gantry] 主体令牌（仅此一次显示明文）：")
        for name, token in sorted(result["tokens"].items()):
            print(f"  {name:9s} {token}")
    if path:
        print(f"[gantry] 令牌文件：{path}")

    import uvicorn

    from .app import create_app

    app = create_app(settings, deps)
    print(f"[gantry] 平台启动于 http://{args.host}:{args.port}")
    print("[gantry] 控制台：浏览器打开上面的地址，粘贴任一令牌（建议 operator 用于审批面板）")
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    finally:
        server.should_exit = True
        deps.jobs.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gantry", description="AI Agent 工具执行平台")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--data", help="数据目录（默认 data/）")
        p.add_argument("--demo-url", help="演示上游地址（默认 http://127.0.0.1:8099）")
        p.add_argument("--allowed-hosts", help="出站白名单（逗号分隔）")
        p.add_argument("--log-level", default="info")

    p_seed = sub.add_parser("seed", help="写入演示工具、主体与示例运行")
    common(p_seed)
    p_seed.add_argument("--no-example", action="store_true", help="不跑示例运行")
    p_seed.set_defaults(func=cmd_seed)

    p_serve = sub.add_parser("serve", help="启动平台（需要已有数据）")
    common(p_serve)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)
    p_serve.set_defaults(func=cmd_serve)

    p_up = sub.add_parser("upstream", help="只启动演示上游")
    p_up.add_argument("--port", type=int, default=8099)
    p_up.add_argument("--log-level", default="info")
    p_up.set_defaults(func=cmd_upstream)

    p_demo = sub.add_parser("demo", help="上游 + 平台 + 预置数据，一条命令跑通")
    common(p_demo)
    p_demo.add_argument("--host", default="127.0.0.1")
    p_demo.add_argument("--port", type=int, default=8080)
    p_demo.add_argument("--upstream-port", type=int, default=8099)
    p_demo.set_defaults(func=cmd_demo)

    p_keys = sub.add_parser("keys", help="列出主体（不含明文令牌）")
    common(p_keys)
    p_keys.set_defaults(func=cmd_keys)

    p_verify = sub.add_parser("verify", help="校验审计哈希链与预算台账")
    common(p_verify)
    p_verify.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
