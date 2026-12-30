"""Project-local WSL runtime selection; previous immutable configs survive.

Remembering a config is not a claim that it starts. The GUI probes the chosen
worker before activation. Installation and activation never replace engines.
"""
import json
import os
from pathlib import Path
import uuid

from metapool.core.files import publish_directory
from metapool.platform.wsl_client import WslClientError, load_worker_config
from metapool.runtime.store import atomic_json


def _folder(project_root):
    root = Path(project_root).resolve()
    folder = root / "wsl-workers"
    if folder.is_symlink() or not folder.resolve().is_relative_to(root):
        raise ValueError("Worker configurations cannot escape the project")
    folder.mkdir(parents=True, exist_ok=True)
    return root, folder


def remember_worker_config(project_root, config_path):
    root, folder = _folder(project_root)
    source = Path(config_path)
    if source.is_symlink():
        raise ValueError("Worker configuration cannot be a symbolic link")
    config = load_worker_config(source)
    raw = source.read_bytes()
    if json.loads(raw.decode("utf-8")) != config:
        raise ValueError("Worker configuration changed while it was read")
    target = folder / (config["runtime_id"] + ".json")
    if target.is_symlink():
        raise ValueError("Remembered worker configuration cannot be a symbolic link")
    if target.exists():
        if load_worker_config(target) != config:
            raise FileExistsError("A different config already uses this runtime ID")
        return target
    # Exclusive create preserves a concurrent remembered version. This is a
    # small receipt; ordinary inherited project access is retained on Windows.
    temporary = folder / ("." + config["runtime_id"] + ".config-" + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # The shared sibling rename helper also handles small files: Windows
        # rename and Linux RENAME_NOREPLACE both refuse a competing receipt.
        try:
            publish_directory(temporary, target)
        except FileExistsError:
            if target.is_symlink() or load_worker_config(target) != config:
                raise
    finally:
        temporary.unlink(missing_ok=True)
    return target


def activate_worker_config(project_root, config_path):
    root, _ = _folder(project_root)
    source = remember_worker_config(root, config_path)
    active = root / "wsl-worker.json"
    if active.is_symlink():
        raise ValueError("Active worker configuration cannot be a symbolic link")
    if active.exists():
        remember_worker_config(root, active)
    atomic_json(active, load_worker_config(source))
    return source


def list_worker_configs(project_root):
    root, folder = _folder(project_root)
    active = root / "wsl-worker.json"
    if active.exists():
        remember_worker_config(root, active)
    result = []
    for source in sorted(folder.glob("*.json")):
        if source.is_symlink():
            raise ValueError("Worker configuration cannot be a symbolic link")
        try:
            config = load_worker_config(source)
        except (ValueError, WslClientError) as error:       # which of them it is, or nobody can put it right
            raise ValueError(f"{source.name} in the folder {folder.name}: {error}") from error
        if source.stem != config["runtime_id"]:
            raise ValueError("Remembered runtime filename differs from its ID")
        result.append({"path": str(source), "config": config})
    return result
