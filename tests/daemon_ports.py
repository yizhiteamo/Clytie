"""Allocate loopback API ports for real daemon tests, one range per xdist worker."""

import os
import socket
from itertools import count

import yaml

_port_offsets = count()


def configure_test_api_port(home):
    worker = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
    first = 20_000 + int(worker.removeprefix("gw")) * 100
    for offset in _port_offsets:
        if offset >= 100:
            raise RuntimeError(
                f"{worker}: no test API ports left in {first}–{first + 99} "
                "(each port was allocated or could not bind to 127.0.0.1)"
            )
        port = first + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        path = home / "clytie.local.yaml"
        config = yaml.safe_load(path.read_bytes()) if path.exists() else {}
        config.setdefault("api", {})["port"] = port
        path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        return port
