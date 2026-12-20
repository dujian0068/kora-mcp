"""Start and maintain a kora-mcp gateway using one command-line interface."""

import argparse
import asyncio
import hashlib
import os
import sys
from pathlib import Path

from kora_mcp.core import numbers
from kora_mcp.core.config import read_config_file, validate_source_bindings
from kora_mcp.core.errors import GatewayError
from kora_mcp_store.deployment import ROLE, init_db, provision_runtime
from kora_mcp_store.registration import Registration
from kora_mcp_store.store import Store

from . import connect, upstream


def _dsn() -> str:
    dsn = os.getenv("MCP_DATABASE_URL", "").strip()
    if not dsn:
        raise GatewayError(400, "MISSING_DSN", "请设置 MCP_DATABASE_URL。")
    return dsn


async def run(args) -> dict:
    if args.command in ("connect", "upstream"):
        return await connect.connect(args)
    if args.command in ("audit-mcp", "rekey-mcp"):
        from kora_mcp_store.upstreams import maintenance

        return await maintenance.run(Store(_dsn()), args)
    if args.command == "init-db":
        dsn = _dsn()
        result = await init_db(dsn)
        if args.provision_runtime:
            await provision_runtime(dsn)
            result["runtime_role"] = ROLE
        return result

    with Registration(args.command, dry_run=args.dry_run, cli=True) as audit:
        return await _register(args, _dsn(), audit)


async def _register(args, dsn: str, audit: Registration) -> dict:
    from kora_mcp.local import load_modules

    load_modules()
    validate_source_bindings()
    store = Store(dsn)
    await store.open()
    try:
        if args.command == "discover":
            from kora_mcp.local import discover

            data = discover()
            audit.inputs(data)
            return audit.complete(await store.discover(data, dry_run=args.dry_run))
        data, raw = read_config_file(args.file)
        audit.inputs(data)
        if args.update and not args.dry_run and not args.preview_token:
            raise GatewayError(428, "PREVIEW_REQUIRED", "先执行 --update --dry-run，再用 --preview-token 确认。")
        result = await store.import_config(
            data, update=args.update, dry_run=args.dry_run,
            preview_key=hashlib.sha256(b"cli/import/" + dsn.encode()).digest() if args.update else None,
            preview_token=args.preview_token, preview_body=raw,
        )
        return audit.complete(result)
    finally:
        await store.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="kora-mcp", description="运行、检查和维护 kora-mcp 网关。")
    commands = parser.add_subparsers(dest="command", required=True)
    connect.add_command(commands)
    upstream.add_command(commands)
    commands.add_parser("serve", help="启动网关")
    checker = commands.add_parser("check", help="检查 MCP 连接和已选工具")
    checker.add_argument("url", nargs="?", default=os.getenv("MCP_URL", "http://127.0.0.1:8765/mcp"))
    checker.add_argument("--ids", nargs="+", metavar="UUID", help="按 UUID 批查工具")
    init = commands.add_parser("init-db", help="在空库中创建核心表，保留已有数据")
    init.add_argument("--provision-runtime", action="store_true", help="设置独立的受限运行账户")
    audit = commands.add_parser("audit-mcp", help="升级前只读盘点存量 MCP 来源与受影响工具")
    audit.add_argument("--after", default="", help="从上一页的 next_after 之后继续")
    rekey = commands.add_parser("rekey-mcp", help="用当前库外密钥重新加密一批凭据")
    for command in audit, rekey:
        command.add_argument("--limit", type=int, default=50, help="每批 1 至 200 项")
    importer = commands.add_parser("import", help="按名称批量登记配置，不删除未列出的记录")
    importer.add_argument("file", type=Path, metavar="FILE")
    importer.add_argument("--update", action="store_true", help="允许更新已登记且内容不同的项")
    importer.add_argument("--preview-token", help="确认上次 --update --dry-run 的结果")
    scanner = commands.add_parser("discover", help="登记可信本地工具，新增项停用，已有项跳过")
    for command in importer, scanner:
        command.add_argument("--dry-run", action="store_true", help="执行完整校验并回滚，预览变更")
    args = parser.parse_args(argv)
    if args.command == "serve":
        from kora_mcp_server.app import main as serve

        serve()
        return 0
    if args.command == "check":
        from .check import check

        asyncio.run(check(args.url, ids=args.ids))
        return 0
    try:
        result = asyncio.run(run(args))
    except GatewayError as exc:
        print(f"{exc.code}  {exc.message}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError):
        print("无法读取文件，请检查路径、权限和 UTF-8 编码。", file=sys.stderr)
        return 1
    print(numbers.dumps(result))
    return 0
