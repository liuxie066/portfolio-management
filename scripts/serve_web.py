#!/usr/bin/env python3
"""Run the standalone read-only Mino Web server (single worker, proxy_headers=False)."""
from __future__ import annotations

import argparse
import logging
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="portfolio-web",
        description="Run the standalone Mino Web read-only server",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="path to config.yaml (defaults to PORTFOLIO_CONFIG_FILE or repo config.yaml)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="override numeric listen IP (overrides web.listen_host and PM_WEB_LISTEN_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="override listen port (overrides web.port and PM_WEB_PORT)",
    )
    return parser


def build_uvicorn_kwargs(settings: Any) -> dict[str, Any]:
    """Return hardened single-worker Uvicorn runtime kwargs."""
    return {
        "host": settings.network.listen_host,
        "port": settings.port,
        "proxy_headers": False,
        "forwarded_allow_ips": [],
        "access_log": False,
        "limit_concurrency": 32,
        "backlog": 64,
        "workers": 1,
    }


def load_runtime(
    *,
    config_path: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    environ: Mapping[str, str] | None = None,
):
    """Load validated WebSettings, open AuthStore, and create FastAPI app."""
    import os

    from src.web.app import create_app
    from src.web.auth import AuthStore
    from src.web.config import load_web_settings

    merged_env = dict(os.environ if environ is None else environ)
    if host is not None:
        merged_env["PM_WEB_LISTEN_HOST"] = host
    if port is not None:
        merged_env["PM_WEB_PORT"] = str(port)

    settings = load_web_settings(config_path, environ=merged_env, repo_root=REPO_ROOT)
    auth = AuthStore(settings.auth_db_path, session_ttl_seconds=settings.session_ttl_seconds)
    app = create_app(settings, auth)
    return settings, app


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO)
    args = build_parser().parse_args(argv)

    import uvicorn

    settings, app = load_runtime(
        config_path=args.config,
        host=args.host,
        port=args.port,
    )
    uvicorn_kwargs = build_uvicorn_kwargs(settings)
    logging.getLogger(__name__).info(
        "portfolio-web starting on %s:%s",
        uvicorn_kwargs["host"],
        uvicorn_kwargs["port"],
    )
    uvicorn.run(app, **uvicorn_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
