from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from flexgate.config import default_config_raw, get_default_config_path, load_config
from flexgate.profile import effective_config_path
from flexgate.server import create_app


class _FlexgateServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, config_path: str) -> None:
        super().__init__(config)
        self._config_path = config_path

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if self.started and os.environ.get("FLEXGATE_SERVICE") == "1":
            try:
                from flexgate.service import record_applied_state

                record_applied_state(self._config_path)
            except Exception:
                logging.getLogger("flexgate").exception(
                    "Failed to record applied service state"
                )


def bootstrap_config(base: str) -> tuple[str, str]:
    """Resolve the effective profile path, creating the default config on first start.

    An empty data directory must never stop the gateway: the system database, its
    master key and the default profile are created on the spot (same content as
    ``flexgate config init``). Returns ``(effective_path, profile_name)``.
    """
    from flexgate import db

    effective, profile_name = effective_config_path(base)
    if not db.exists(effective):
        db.save_raw(base, default_config_raw(), profile_name)
        logging.getLogger("flexgate").info(
            "No config found at %s — created the default one; open /config to set it up",
            base,
        )
    return effective, profile_name


def run_server(config_path: str, port: int | None, host: str | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    base = config_path or get_default_config_path()
    effective, profile_name = bootstrap_config(base)
    gateway_config = load_config(effective)
    port = port or gateway_config.server.port
    app = create_app(
        gateway_config,
        config_path=effective,
        base_config_path=base,
        profile=profile_name,
    )
    server_config = uvicorn.Config(
        app,
        host=host or gateway_config.server.host,
        port=port,
        log_level="info",
    )
    _FlexgateServer(server_config, base).run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default=None)
    args = parser.parse_args()
    run_server(args.config, args.port, args.host)
