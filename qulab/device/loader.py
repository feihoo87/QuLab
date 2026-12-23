"""Resolve local driver names without importing any hardware SDK at startup."""

import sys
from importlib import import_module
from importlib.metadata import entry_points
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from .driver import Driver

# Explicitly configured, trusted local driver packages take precedence.
path: dict[str, str | Path] = {}


class PluginError(RuntimeError):
    """A local driver package is missing or registered more than once."""


def plugin(group: str, name: str):
    """Load only a locally installed entry point, refusing ambiguous registrations."""
    matches = tuple(entry_points(group=f"qulab.device.{group}", name=name))
    if not matches:
        raise PluginError(f"Cannot find {group} plugin {name!r}. Install its driver package.")
    if len(matches) != 1:
        raise PluginError(f"Multiple {group} plugins registered for {name!r}")
    return matches[0].load()


def _make_device(module, args, kwds) -> Driver:
    factory = getattr(module, "device", None)
    if factory is None:
        factory = module.Device
    return factory(*args, **kwds)


def create_device_from_file(filepath: str | Path, package_name: str, args, kwds) -> Driver:
    """Load a trusted driver file under its package name, then call its factory."""
    filepath = Path(filepath).resolve()
    if not filepath.is_file():
        raise RuntimeError(f"File {filepath} does not exist")
    name = f"{package_name}.{filepath.stem}"
    module = sys.modules.get(name)
    if module is not None:
        if getattr(module, "__file__", None) != str(filepath):
            raise ImportError(f"Driver module {name!r} already loaded from another path")
    else:
        spec = spec_from_file_location(name, filepath)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load driver from {filepath}")
        module = module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[name]
            raise
    return _make_device(module, args, kwds)


def create_device_from_module(module_name: str, args, kwds) -> Driver:
    """Instantiate a driver from an importable module, keeping class identity stable."""
    return _make_device(import_module(module_name), args, kwds)


def create_device(driver_name: str, *args, **kwds) -> Driver:
    """Resolve a registered file or an installed driver by its short name."""
    if not driver_name.isidentifier():
        raise ValueError(f"Invalid driver name {driver_name!r}")
    for package_name, directory in path.items():
        filepath = Path(directory) / f"{driver_name}.py"
        if filepath.is_file():
            return create_device_from_file(filepath, package_name, args, kwds)

    return plugin("drivers", driver_name)(*args, **kwds)
