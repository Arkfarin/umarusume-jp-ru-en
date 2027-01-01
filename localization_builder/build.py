from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path
from typing import Any

from blake3 import blake3

from .cache import ensure_blobs
from .common import BuildError, log
from .state import save_state, should_skip, source_fingerprint, write_changed_output
from .translations import (
    overlay_jp,
    overlay_published_russian,
    port_global_to_jp,
    write_json,
)
from .upstream import (
    UMARUSUME_META_URL,
    UMATL_META_URL,
    fetch_json,
    fetch_manifest,
    fetch_russian_manifests,
    get_umarusume_entry,
    output_branch,
    resolve_umachimi_indexes,
    resolve_umatl_index,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build Hachimi localization packs.")
    parser.add_argument("--mode", choices=("jp", "gl-port"), default="jp")
    parser.add_argument("--cache-dir", type=Path, default=Path(".cache"))
    parser.add_argument(
        "--output-dir",
        "--out-dir",
        dest="output_dir",
        type=Path,
        default=Path("dist"),
    )
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.state_file is None:
        args.state_file = args.cache_dir / f"state_{args.mode}.json"
    return args


def generate_index(localized_dir: Path, output_dir: Path, mode: str) -> None:
    repository = os.environ.get("GITHUB_REPOSITORY", "Arkfarin/umarusume-jp-ru-en")
    owner, repo = repository.split("/", 1)
    branch = output_branch(mode)
    files = []
    paths = sorted(
        localized_dir.rglob("*"),
        key=lambda path: path.relative_to(localized_dir).as_posix(),
    )
    for path in paths:
        if not path.is_file() or path.name.lower() == "desktop.ini":
            continue
        digest = blake3()
        size = 0
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        files.append(
            {
                "path": path.relative_to(localized_dir).as_posix(),
                "hash": digest.hexdigest(),
                "size": size,
            }
        )
    index = {
        "base_url": f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/localized_data",
        "zip_url": f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{branch}",
        "zip_dir": f"{repo}-{branch}/localized_data",
        "files": files,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "index.json", index)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    umarusume_meta = fetch_json(UMARUSUME_META_URL)

    russian_manifest: dict[str, Any] | None = None
    released_manifest: dict[str, Any] | None = None
    id_jp_manifest: dict[str, Any] | None = None
    id_gl_manifest: dict[str, Any] | None = None

    russian_entry = get_umarusume_entry(umarusume_meta, global_entry=args.mode == "gl-port")
    if russian_entry is None or not isinstance(russian_entry.get("index"), str):
        if args.mode == "jp":
            log("Skipping JP build: missing JP Russian entry in Umarusume metadata.")
            write_changed_output(False)
            return 0
        raise BuildError("Missing Global Russian entry in Umarusume metadata")

    try:
        russian_manifest, released_manifest = fetch_russian_manifests(
            russian_entry["index"],
            args.mode,
        )
    except BuildError as error:
        if args.mode != "jp":
            raise
        log(f"Skipping JP build: unable to fetch required localization index: {error}")
        write_changed_output(False)
        return 0

    umatl_meta = fetch_json(UMATL_META_URL)
    umatl_jp_manifest = fetch_manifest(resolve_umatl_index(umatl_meta))
    manifests_to_cache: list[tuple[str, dict[str, Any]]] = [
        ("umatl_jp", umatl_jp_manifest),
    ]
    if russian_manifest is not None:
        source_name = "umarusume_jp" if args.mode == "jp" else "umarusume_gl"
        manifests_to_cache.append((source_name, russian_manifest))
    if released_manifest is not None:
        manifests_to_cache.append(("published_russian", released_manifest))

    if args.mode == "gl-port" and russian_manifest is not None:
        id_jp_url, id_gl_url = resolve_umachimi_indexes(umatl_meta)
        try:
            id_gl_manifest = fetch_manifest(id_gl_url)
            id_jp_manifest = fetch_manifest(id_jp_url)
            manifests_to_cache.extend(
                (("umachimi_id_gl", id_gl_manifest), ("umachimi_id_jp", id_jp_manifest))
            )
        except BuildError as error:
            log(f"Warning: Umachimi-ID bridge unavailable, falling back to direct GL lookup: {error}")
            id_gl_manifest = None
            id_jp_manifest = None

    fingerprint = source_fingerprint(manifests_to_cache, args.mode)
    if should_skip(args.state_file, fingerprint, args.force):
        return 0

    ensure_blobs([manifest for _name, manifest in manifests_to_cache], args.cache_dir)

    localized_dir = args.output_dir / "localized_data"
    if localized_dir.exists():
        shutil.rmtree(localized_dir)

    if russian_manifest is None:
        overlay_published_russian(
            umatl_jp_manifest,
            released_manifest,
            args.cache_dir,
            localized_dir,
        )
    elif args.mode == "jp":
        overlay_jp(umatl_jp_manifest, russian_manifest, args.cache_dir, localized_dir)
    else:
        port_global_to_jp(
            umatl_jp_manifest,
            russian_manifest,
            args.cache_dir,
            localized_dir,
            id_jp_manifest=id_jp_manifest,
            id_gl_manifest=id_gl_manifest,
        )

    generate_index(localized_dir, args.output_dir, args.mode)
    save_state(args.state_file, fingerprint)
    write_changed_output(True)
    log(f"Build completed ({args.mode}) -> {args.output_dir}")
    return 0
