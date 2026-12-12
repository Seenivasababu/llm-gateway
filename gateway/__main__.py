"""Entry point: python -m gateway [--port 8080] [--host 127.0.0.1] [--db prism.db]"""
from __future__ import annotations

import argparse
import dataclasses
import threading

from .config import Settings
from .server import make_ipv6_loopback_twin, make_server


def main() -> None:
    parser = argparse.ArgumentParser(description="Prism LLM gateway")
    parser.add_argument("--host", help="bind address (env PRISM_HOST, default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="port (env PRISM_PORT, default 8080)")
    parser.add_argument("--db", help="SQLite path (env PRISM_DB_PATH, default ./prism.db)")
    parser.add_argument("--quiet", action="store_true", help="suppress per-request access logs")
    args = parser.parse_args()

    settings = Settings.from_env()
    overrides = {k: v for k, v in {"host": args.host, "port": args.port, "db_path": args.db}.items() if v}
    settings = dataclasses.replace(settings, **overrides)

    server = make_server(settings, quiet=args.quiet)
    twin = make_ipv6_loopback_twin(server)
    if twin is not None:
        threading.Thread(target=twin.serve_forever, daemon=True).start()
    gw = server.gateway
    base = f"http://{settings.host}:{settings.port}"
    print(f"Prism gateway listening on {base}")
    print(f"  data plane : POST {base}/v1/chat/completions")
    print(f"  console    : {base}/console   (admin token: {'<custom PRISM_ADMIN_TOKEN>' if settings.admin_token != Settings.admin_token else settings.admin_token})")
    print(f"  providers  : {', '.join(f'{p.name}={p.base_url}' for p in gw.config.providers.values())}")
    print(f"  aliases    : {', '.join(f'{a.name}->{list(a.chain)}' for a in gw.config.aliases.values())}"
          f", auto->{list(gw.config.auto_aliases)}")
    print(f"  tenants    : {len(gw.tenants)} keys loaded, db={settings.db_path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
