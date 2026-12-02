"""The `catalog` snapshot: what the plugin knows of each provider (K10).

P8 publishes the provider capabilities the runtime has already probed and cached (Fast among them); it never
probes a provider CLI itself. The model list, model→provider map, fallback table, account usage, provider switch
state and execution defaults of the contract are added by P11 as optional fields.
"""
from __future__ import annotations

from typing import Any

from screen import store
from storage import paths as runtime_paths

CAPABILITY_CACHE = ("cache", "native-capabilities")


def build(location: store.Location) -> tuple[dict[str, Any], bool]:
    providers: dict[str, Any] = {}
    folder = location.home.joinpath(*CAPABILITY_CACHE)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
        try:
            cached = runtime_paths.read(path)
        except (OSError, ValueError):
            continue
        capabilities = cached.get("capabilities") if isinstance(cached, dict) else None
        if isinstance(capabilities, dict):
            providers[path.stem] = {"capabilities": capabilities, "probedAt": cached.get("created")}
    return {"providers": providers}, True


def publish(location: store.Location, *, expected_revision: int | None = None) -> dict[str, Any]:
    return store.write(location, "catalog", location.path("catalog"), lambda: build(location),
                       expected_revision=expected_revision)
