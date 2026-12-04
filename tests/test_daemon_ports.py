from itertools import count

import pytest
import yaml

from . import daemon_ports


@pytest.mark.parametrize(("worker", "first"), [(None, 20_000), ("gw0", 20_000), ("gw3", 20_300)])
def test_daemon_ports_advance_and_exhaust_only_the_current_range(
    tmp_path, monkeypatch, worker, first
):
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    monkeypatch.setattr(daemon_ports, "_port_offsets", count())
    attempts, closed = [], []

    class Probe:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            closed.append(self.address)

        def bind(self, address):
            self.address = address
            attempts.append(address)
            if address[1] not in (first + 1, first + 2):
                raise OSError("fictional occupied port")

    monkeypatch.setattr(daemon_ports.socket, "socket", lambda *args: Probe())
    path = tmp_path / "clytie.local.yaml"
    path.write_text("api: {reauth_minutes: 3}\n", encoding="utf-8")
    for port in (first + 1, first + 2):
        assert daemon_ports.configure_test_api_port(tmp_path) == port
        assert yaml.safe_load(path.read_bytes()) == {"api": {"port": port, "reauth_minutes": 3}}
        assert closed == attempts
    with pytest.raises(RuntimeError, match=f"{first}.*{first + 99}"):
        daemon_ports.configure_test_api_port(tmp_path)
    assert attempts == closed == [("127.0.0.1", p) for p in range(first, first + 100)]
    assert yaml.safe_load(path.read_bytes())["api"]["port"] == first + 2
