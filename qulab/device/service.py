"""Local configuration and lifecycle shared by both device command lines."""

from __future__ import annotations

import math
import signal
import ssl
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Event

from .loader import plugin
from .remote import DeviceServer, RemoteDevices, _check_endpoint

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def _only(table, allowed, section):
    if not isinstance(table, dict) or table.keys() - set(allowed):
        raise ValueError(f"Invalid table or unknown option in {section}")


def _read(config):
    path = Path(config).expanduser().resolve()
    with path.open("rb") as stream:
        doc = tomllib.load(stream)
    _only(doc, ("name", "chassis", "server", "client"), "config")
    if not isinstance(doc.get("name"), str) or not doc["name"].strip():
        raise ValueError("Missing manager name")
    return doc, path.parent


def _tls(settings, root, server):
    if settings is None:
        return None
    _only(settings, ("cert", "key", "ca"), "tls")
    if not all(isinstance(settings.get(k), str) and settings[k] for k in ("cert", "key", "ca")):
        raise ValueError("TLS requires cert, key and ca")
    mode = ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT
    context = ssl.SSLContext(mode)
    context.load_verify_locations(cafile=str(root / settings["ca"]))
    context.load_cert_chain(root / settings["cert"], root / settings["key"])
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _endpoint(doc, root, server):
    section = "server" if server else "client"
    settings = doc.get(section)
    if settings is None and not server and "tls" not in doc.get("server", {}):
        settings = doc.get("server")
    _only(settings, ("host", "port", "timeout", "tls"), section)
    host = settings.get("host", "127.0.0.1")
    port = settings.get("port", 7641)
    timeout = settings.get("timeout", 120 if server else 10)
    if not isinstance(host, str) or not host.strip():
        raise ValueError("Invalid host")
    if (
        isinstance(port, bool)
        or not isinstance(port, int)
        or not (0 if server else 1) <= port <= 65535
    ):
        raise ValueError("Invalid port")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Expected a finite positive timeout")
    tls = _tls(settings.get("tls"), root, server)
    _check_endpoint(host, tls)
    return {"host": host, "port": port, "timeout": timeout, "tls": tls}


def assemble(config):
    """Validate the server configuration and construct unopened local drivers."""
    doc, root = _read(config)
    endpoint = _endpoint(doc, root, True)
    if "client" in doc:
        _endpoint(doc, root, False)
    options = doc.get("chassis")
    if not isinstance(options, dict) or not isinstance(options.get("provider"), str):
        raise ValueError("Expected chassis.provider")
    factory = plugin("chassis", options.pop("provider"))
    manager = factory(doc["name"], options, root)
    if not manager.devices:
        raise ValueError("Empty chassis")
    return manager, endpoint


def check(config):
    """Validate server settings without starting a listener or opening hardware."""
    manager, endpoint = assemble(config)
    return {
        "name": manager.name,
        "devices": manager.devices,
        "actions": len(manager.describe()["actions"]),
        "host": endpoint["host"],
        "port": endpoint["port"],
        "tls": endpoint["tls"] is not None,
        "topology": manager.topology,
    }


def client(config):
    """Construct an unopened peer from its local client or loopback TOML."""
    doc, root = _read(config)
    return RemoteDevices(**_endpoint(doc, root, False), name=doc["name"])


def query(config, *, detail=False):
    """Fetch a read-only snapshot from the running service without taking a lease."""
    with client(config) as peer:
        # The connection handshake already fetched this snapshot.
        info = peer.initial_info
    if detail:
        return info
    return {
        k: info[k] for k in ("name", "resource_id", "devices", "run_id", "recovery_required")
    }


@contextmanager
def running(config):
    """Reserve the port before opening boards. Stop sessions before closing hardware."""
    manager, endpoint = assemble(config)
    server = DeviceServer(manager, **endpoint)
    try:
        with manager, server:
            host, port = server.server_address
            yield {
                "state": "ready",
                "name": manager.name,
                "host": host,
                "port": port,
                "resource_id": manager.resource_id,
                "devices": manager.devices,
            }
    except BaseException:
        # Binding succeeded but hardware or the service thread might not have opened.
        server.server_close()
        raise


def serve(config, ready):
    """Foreground service. Termination drains outstanding calls and closes all boards."""
    stop = Event()
    previous = {}
    try:
        for number in (signal.SIGTERM, signal.SIGINT):
            previous[number] = signal.signal(number, lambda *_: stop.set())
        with running(config) as info:
            ready(info)
            stop.wait()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
