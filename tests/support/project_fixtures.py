"""Register a test project's runtime before a loop fixture dispatches its workers."""
from pathlib import Path


def register(project_root):
    from storage import paths as runtime_paths
    return Path(runtime_paths.resolve(Path(project_root), create=True)["runtimeRoot"])
