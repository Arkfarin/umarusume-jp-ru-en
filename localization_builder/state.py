from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


def source_fingerprint(manifests: list[tuple[str, dict[str, Any]]], mode: str) -> str:
    sources = []
    for name, manifest in sorted(manifests, key=lambda source: source[0]):
        entries = sorted((item["path"], item["hash"]) for item in manifest["files"])
        sources.append({"name": name, "files": entries})

    package_dir = Path(__file__).parent
    builder_files = sorted(package_dir.glob("*.py"))
    builder_files.append(package_dir.parent / "build_localization.py")
    builder_hash = hashlib.sha256()
    for path in builder_files:
        builder_hash.update(path.name.encode("utf-8"))
        builder_hash.update(path.read_bytes())

    encoded = json.dumps(
        {
            "mode": mode,
            "sources": sources,
            "builder_sha256": builder_hash.hexdigest(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_changed_output(changed: bool) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"changed={'true' if changed else 'false'}\n")


def should_skip(state_file: Path, fingerprint: str, force: bool) -> bool:
    if force:
        return False
    try:
        previous = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if isinstance(previous, dict) and previous.get("fingerprint") == fingerprint:
        print("No upstream changes detected; skipping build.")
        write_changed_output(False)
        return True
    return False


def save_state(state_file: Path, fingerprint: str) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"fingerprint": fingerprint}, indent=2) + "\n",
        encoding="utf-8",
    )
