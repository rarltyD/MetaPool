"""Explicit offline engine installation; an installed version is never overwritten."""

import json
from pathlib import Path
import shutil
from metapool.core.files import staging_directory

from .adapter import KaijuAdapter
from .registry import EngineRegistry, EngineError, contained_path, sha256_file


def import_engine(source: str | Path, catalog_root: str | Path, check_cli: bool = True) -> Path:
    source = Path(source).resolve()
    manifest = json.loads((source / "engine.json").read_text(encoding="utf-8"))
    build_id = manifest["build_id"]
    # Registry pins packages by folder name. Enforce portable folder naming too.
    if source.name != build_id:
        raise EngineError("Engine folder name must equal its build_id")
    pin = EngineRegistry(source.parent).pin(build_id)
    catalog_root = Path(catalog_root).resolve()
    if check_cli:
        KaijuAdapter(pin).inspect_engine()
    catalog_root.mkdir(parents=True, exist_ok=True)
    destination = contained_path(catalog_root, build_id)
    if source == destination:
        return destination
    if destination.exists():
        raise FileExistsError("This engine version is already installed; choose it without replacing it")
    staging_parent = staging_directory(catalog_root, f".{build_id}.installing-")
    staging = staging_parent / build_id
    staging.mkdir()
    originals = list(pin.artifacts.values()) + [source / "engine.json"]
    for optional in ("LICENSE", "LICENSE.txt", "NOTICE", "build_commands.json"):
        path = contained_path(source, optional)
        if path.is_file():
            originals.append(path)
    for original in originals:
        relative = original.relative_to(source)
        target = contained_path(staging, str(relative))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)
        if sha256_file(original) != sha256_file(target):
            raise EngineError(f"Copied engine artifact differs: {relative}")
    pin.verify()
    copied = EngineRegistry(staging_parent).pin(build_id)
    if check_cli:
        try:
            KaijuAdapter(copied).inspect_engine()
        except OSError as error:
            raise EngineError(f"The operating system could not start the copied engine: {error}. "
                              f"Previous versions remain available. Incomplete package: {staging_parent}") from error
    staging.rename(destination)
    staging_parent.rmdir()
    return destination
