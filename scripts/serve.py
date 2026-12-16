#!/usr/bin/env python3
"""Run the portfolio-management HTTP service (single-process loopback + optional Lynx dual-socket)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Any, Optional, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def build_parser() -> argparse.ArgumentParser:
    from src import config

    parser = argparse.ArgumentParser(
        prog="portfolio-service",
        description="Run portfolio-management HTTP service",
    )
    parser.add_argument(
        "--host",
        default=config.get_service_host(),
        help="primary loopback bind host (default from config, 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=config.get_service_port(),
        help="primary bind port (default from config, 8765)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="legacy flag; non-loopback isolation for non-Lynx routes cannot be bypassed",
    )
    parser.add_argument(
        "--lynx-host",
        default=None,
        help="optional private/Tailscale bind host for /api/lynx/v1/* (overrides service.lynx_api.bind_host)",
    )
    parser.add_argument(
        "--lynx-port",
        type=int,
        default=None,
        help="optional bind port for /api/lynx/v1/* (overrides service.lynx_api.bind_port)",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="enable uvicorn reload (single-socket development mode only)",
    )
    return parser


def resolve_listen_endpoints(args: argparse.Namespace) -> list[tuple[str, int]]:
    """Resolve validated (host, port) sockets for primary loopback + optional Lynx listener."""
    from src import config
    from src.service.bind import parse_client_ip, validate_bind_host, validate_lynx_bind_host

    primary_host = str(args.host or "").strip()
    primary_port = int(args.port)
    validate_bind_host(primary_host, allow_remote=bool(args.allow_remote))
    if not (0 <= primary_port <= 65535):
        raise ValueError(f"invalid primary port: {primary_port}")

    endpoints: list[tuple[str, int]] = [(primary_host, primary_port)]

    lynx_enabled = bool(args.lynx_host) or config.get_lynx_api_enabled()
    if lynx_enabled:
        raw_lynx_host = (
            str(args.lynx_host).strip()
            if args.lynx_host is not None
            else (config.get_lynx_api_bind_host() or "")
        )
        if not raw_lynx_host:
            raise ValueError(
                "service.lynx_api.bind_host must be configured when service.lynx_api.enabled is true"
            )
        parsed_lynx_ip = validate_lynx_bind_host(raw_lynx_host)
        lynx_port = (
            int(args.lynx_port)
            if args.lynx_port is not None
            else config.get_lynx_api_bind_port()
        )
        if not (0 <= lynx_port <= 65535):
            raise ValueError(f"invalid Lynx bind port: {lynx_port}")

        primary_ip = parse_client_ip(primary_host)
        same_endpoint = (
            primary_ip is not None
            and primary_ip == parsed_lynx_ip
            and primary_port == lynx_port
            and primary_port != 0
        )
        if not same_endpoint:
            endpoints.append((str(parsed_lynx_ip), lynx_port))

    return endpoints


def bind_tcp_socket(host: str, port: int) -> socket.socket:
    """Bind one TCP socket suitable for uvicorn.Server.serve(sockets=[...])."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family=family, type=socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except Exception:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def build_uvicorn_config(
    app: Any = "src.service.http:app",
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    reload: bool = False,
):
    """Build Uvicorn Config with proxy_headers strictly disabled (v7 §5.2)."""
    import uvicorn

    return uvicorn.Config(
        app,
        host=host,
        port=port,
        reload=bool(reload),
        proxy_headers=False,
        forwarded_allow_ips=[],
    )


def serve_endpoints(
    endpoints: Sequence[tuple[str, int]],
    *,
    app: Any = "src.service.http:app",
    reload: bool = False,
) -> None:
    """Serve one or more sockets in a single Uvicorn process with proxy_headers=False."""
    import uvicorn

    if not endpoints:
        raise ValueError("at least one listen endpoint is required")
    if reload:
        if len(endpoints) > 1:
            raise ValueError("uvicorn --reload does not support dual-socket mode")
        primary_host, primary_port = endpoints[0]
        uvicorn.run(
            app,
            host=primary_host,
            port=primary_port,
            reload=True,
            proxy_headers=False,
            forwarded_allow_ips=[],
        )
        return

    if len(endpoints) == 1 and not (hasattr(uvicorn, "Config") and hasattr(uvicorn, "Server")):
        primary_host, primary_port = endpoints[0]
        uvicorn.run(
            app,
            host=primary_host,
            port=primary_port,
            reload=False,
        )
        return

    sockets: list[socket.socket] = []
    try:
        for host, port in endpoints:
            sock = bind_tcp_socket(host, port)
            sockets.append(sock)
            bound_host, bound_port = sock.getsockname()[:2]
            logging.getLogger(__name__).info(
                "portfolio-service bound listener %s:%s",
                bound_host,
                bound_port,
            )
        primary_host, primary_port = endpoints[0]
        uv_config = build_uvicorn_config(
            app,
            host=primary_host,
            port=primary_port,
            reload=False,
        )
        server = uvicorn.Server(uv_config)
        asyncio.run(server.serve(sockets=sockets))
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO)
    args = build_parser().parse_args(argv)

    from src.service.bind import ALLOW_REMOTE_ENV

    endpoints = resolve_listen_endpoints(args)
    previous_allow_remote = os.environ.get(ALLOW_REMOTE_ENV)
    if args.allow_remote:
        os.environ[ALLOW_REMOTE_ENV] = "1"

    try:
        serve_endpoints(endpoints, reload=bool(args.reload))
    finally:
        if args.allow_remote:
            if previous_allow_remote is None:
                os.environ.pop(ALLOW_REMOTE_ENV, None)
            else:
                os.environ[ALLOW_REMOTE_ENV] = previous_allow_remote
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
