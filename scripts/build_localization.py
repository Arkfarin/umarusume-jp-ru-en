#!/usr/bin/env python3
"""Build Hachimi translation packs with English fallback and Russian text."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath
from typing import Any

from blake3 import blake3

UMARUSUME_META_URL = "https://raw.githubusercontent.com/Lacki5891/umarusume-meta/refs/heads/main/met.json"
UMATL_META_URL = "https://raw.githubusercontent.com/UmaTL/hachimi-meta/refs/heads/main/meta.json"
UMATL_JP_INDEX_URL = "https://raw.githubusercontent.com/UmaTL/hachimi-tl-en/release/index.json"
UMACHIMI_ID_JP_INDEX_URL = "https://raw.githubusercontent.com/Xmatography/umachimi-id/release/index.json"
UMACHIMI_ID_GL_INDEX_URL = "https://raw.githubusercontent.com/1kazuu/umachimi-id-glb/release/index.json"

CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
TECHNICAL_KEYS = {
    "name",
    "clip_name",
    "voice",
    "motion",
    "effect",
    "se",
    "bgm",
    "cue_name",
    "cue_sheet",
    "asset_name",
    "prefab",
    "path",
    "id",
}
MAX_WORKERS = 16
REQUEST_TIMEOUT = 30


class BuildError(Exception):
    """An upstream response or local build input is invalid."""


def fetch_bytes(url: str, attempts: int = 3) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "umarusume-jp-ru-en-builder/1.0"},
    )
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                if response.status != 200:
                    raise BuildError(f"HTTP {response.status} fetching {url}")
                return response.read()
        except (urllib.error.URLError, TimeoutError, BuildError) as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(2**attempt)
    raise BuildError(f"Unable to fetch {url}: {last_error}")


def fetch_json(url: str) -> Any:
    try:
        return json.loads(fetch_bytes(url).decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BuildError(f"Invalid JSON from {url}: {error}") from error


def fetch_manifest(url: str) -> dict[str, Any]:
    data = fetch_json(url)
    if not isinstance(data, dict):
        raise BuildError(f"Index is not a JSON object: {url}")
    base_url = data.get("base_url")
    files = data.get("files")
    if not isinstance(base_url, str) or not isinstance(files, list):
        raise BuildError(f"Index has no valid base_url/files: {url}")

    checked_files: list[dict[str, Any]] = []
    for item in files:
        if not isinstance(item, dict):
            raise BuildError(f"Invalid file entry in index: {url}")
        path = item.get("path")
        digest = item.get("hash")
        size = item.get("size")
        if (
            not isinstance(path, str)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(size, int)
            or size < 0
        ):
            raise BuildError(f"Invalid file entry in index: {url}")
        safe_path = PurePosixPath(path)
        if (
            safe_path.is_absolute()
            or not safe_path.parts
            or any(part in ("", ".", "..") for part in safe_path.parts)
            or "\\" in path
        ):
            raise BuildError(f"Unsafe path in index: {path!r}")
        checked_files.append({"path": safe_path.as_posix(), "hash": digest, "size": size})

    return {"base_url": base_url.rstrip("/"), "files": checked_files}


def get_umarusume_entry(metadata: Any, *, global_entry: bool) -> dict[str, Any] | None:
    if not isinstance(metadata, list):
        raise BuildError("Umarusume metadata is not a JSON array")
    for item in metadata:
        if not isinstance(item, dict) or item.get("language") != "ru":
            continue
        if global_entry:
            if item.get("region") == "Global":
                return item
        elif item.get("region") in (None, ""):
            return item
    return None


def resolve_umatl_index(metadata: Any) -> str:
    if isinstance(metadata, list):
        for item in metadata:
            if (
                isinstance(item, dict)
                and item.get("name") == "English (UmaTL)"
                and "region" not in item
                and "sd" not in str(item.get("name", "")).lower()
                and isinstance(item.get("index"), str)
            ):
                return item["index"]
        for item in metadata:
            if (
                isinstance(item, dict)
                and item.get("language") == "en"
                and "region" not in item
                and "sd" not in str(item.get("name", "")).lower()
                and isinstance(item.get("index"), str)
            ):
                return item["index"]
    return UMATL_JP_INDEX_URL


def resolve_umachimi_indexes(metadata: Any) -> tuple[str, str]:
    jp_url = UMACHIMI_ID_JP_INDEX_URL
    gl_url = UMACHIMI_ID_GL_INDEX_URL
    if isinstance(metadata, list):
        for item in metadata:
            if not isinstance(item, dict) or item.get("language") != "id":
                continue
            index_url = item.get("index")
            if not isinstance(index_url, str) or not index_url:
                continue
            if item.get("region") == "Global":
                gl_url = index_url
            elif item.get("region") in (None, ""):
                jp_url = index_url
    return jp_url, gl_url


def asset_url(manifest: dict[str, Any], path: str) -> str:
    quoted_path = urllib.parse.quote(path, safe="/")
    return f"{manifest['base_url']}/{quoted_path}"


def blob_path(cache_dir: Path, digest: str) -> Path:
    return cache_dir / "blobs" / digest[:2] / digest


def digest_bytes(data: bytes) -> str:
    return blake3(data).hexdigest()


def download_blob(url: str, expected_hash: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            data = fetch_bytes(url, attempts=1)
            actual_hash = digest_bytes(data)
            if actual_hash != expected_hash:
                raise BuildError(
                    f"Hash mismatch fetching {url}: expected {expected_hash}, got {actual_hash}"
                )
            return data
        except BuildError as error:
            last_error = error
            if attempt + 1 < 3:
                time.sleep(2**attempt)
    raise BuildError(str(last_error))


def log(message: str) -> None:
    print(message, flush=True)


def log_progress(stage: str, completed: int, total: int) -> None:
    interval = max(1, (total + 19) // 20)
    if completed == total or completed % interval == 0:
        log(f"{stage}: {completed}/{total}")


def ensure_blobs(manifests: list[dict[str, Any]], cache_dir: Path) -> None:
    assets: dict[str, str] = {}
    for manifest in manifests:
        for item in manifest["files"]:
            if Path(item["path"]).name.lower() == "desktop.ini":
                continue
            assets.setdefault(item["hash"], asset_url(manifest, item["path"]))

    needed: dict[str, str] = {}
    for digest, url in assets.items():
        target = blob_path(cache_dir, digest)
        if target.is_file():
            try:
                if digest_bytes(target.read_bytes()) == digest:
                    continue
            except OSError:
                pass
        needed[digest] = url

    log(f"Blob cache: {len(assets) - len(needed)}/{len(assets)} verified; {len(needed)} to download.")

    if not needed:
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    log(f"Downloading {len(needed)} unique asset blobs with up to {MAX_WORKERS} workers.")
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(needed))) as pool:
        futures = {
            pool.submit(download_blob, url, digest): (digest, url)
            for digest, url in needed.items()
        }
        for completed, future in enumerate(as_completed(futures), start=1):
            digest, _url = futures[future]
            data = future.result()
            target = blob_path(cache_dir, digest)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
                temp.write(data)
                temp_path = Path(temp.name)
            temp_path.replace(target)
            log_progress("Asset downloads", completed, len(needed))


def read_blob(cache_dir: Path, digest: str) -> bytes:
    path = blob_path(cache_dir, digest)
    data = path.read_bytes()
    if digest_bytes(data) != digest:
        raise BuildError(f"Cached blob failed verification: {path}")
    return data


def source_fingerprint(
    manifests: list[tuple[str, dict[str, Any]]],
    mode: str,
) -> str:
    sources = []
    for name, manifest in sorted(manifests, key=lambda source: source[0]):
        entries = sorted((item["path"], item["hash"]) for item in manifest["files"])
        sources.append({"name": name, "files": entries})
    script_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    encoded = json.dumps(
        {"mode": mode, "sources": sources, "builder_sha256": script_hash},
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


def valid_json_asset(data: bytes) -> Any | None:
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def is_empty_json_stub(value: Any) -> bool:
    return isinstance(value, (dict, list)) and not value


def merge_translations(english: Any, russian: Any) -> Any:
    if isinstance(english, dict) and isinstance(russian, dict):
        result = dict(english)
        for key, value in russian.items():
            if key in result:
                result[key] = merge_translations(result[key], value)
            elif not (isinstance(value, str) and not value.strip()):
                result[key] = value
        return result
    if isinstance(english, list) and isinstance(russian, list):
        result = list(english)
        for index, value in enumerate(russian):
            if index < len(result):
                result[index] = merge_translations(result[index], value)
            elif not (isinstance(value, str) and not value.strip()):
                result.append(value)
        return result
    if isinstance(russian, str):
        return russian if russian.strip() else english
    return russian


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def copy_manifest_files(
    manifest: dict[str, Any],
    cache_dir: Path,
    localized_dir: Path,
    description: str,
) -> None:
    files = [item for item in manifest["files"] if Path(item["path"]).name.lower() != "desktop.ini"]
    log(f"{description}: copying {len(files)} files.")
    for completed, item in enumerate(files, start=1):
        target = localized_dir / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(read_blob(cache_dir, item["hash"]))
        log_progress(f"{description} copy", completed, len(files))


def overlay_jp(
    english_manifest: dict[str, Any],
    russian_manifest: dict[str, Any],
    cache_dir: Path,
    localized_dir: Path,
) -> None:
    copy_manifest_files(english_manifest, cache_dir, localized_dir, "UmaTL JP base")
    files = sorted(russian_manifest["files"], key=lambda entry: entry["path"])
    log(f"Applying JP Russian overlay: {len(files)} manifest entries.")
    for completed, item in enumerate(files, start=1):
        if item["size"] > 2 and Path(item["path"]).name.lower() != "desktop.ini":
            russian_bytes = read_blob(cache_dir, item["hash"])
            is_json = item["path"].lower().endswith(".json")
            russian_value = valid_json_asset(russian_bytes) if is_json else None
            if not is_json or (russian_value is not None and not is_empty_json_stub(russian_value)):
                target = localized_dir / item["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                if is_json and target.is_file():
                    english_value = valid_json_asset(target.read_bytes())
                    if english_value is not None:
                        write_json(target, merge_translations(english_value, russian_value))
                    else:
                        target.write_bytes(russian_bytes)
                else:
                    target.write_bytes(russian_bytes)
        log_progress("JP overlay", completed, len(files))


def contains_cyrillic(value: Any) -> bool:
    return isinstance(value, str) and bool(CYRILLIC_RE.search(value))


def is_meaningful_text(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if len(stripped) < 2:
        return False
    if stripped.startswith(("assets/", "http://", "https://", "prefab_", "utx_", "pf_")):
        return False
    return True


def normalized_key(value: str) -> str:
    return " ".join(value.split())


def load_manifest_json_map(
    manifest: dict[str, Any] | None,
    cache_dir: Path,
    stage: str,
) -> dict[str, Any]:
    loaded: dict[str, Any] = {}
    if manifest is None:
        return loaded
    files = [
        item
        for item in sorted(manifest["files"], key=lambda entry: entry["path"])
        if item["size"] > 2
        and item["path"].lower().endswith(".json")
        and Path(item["path"]).name.lower() != "desktop.ini"
    ]
    log(f"{stage}: loading {len(files)} JSON files.")
    for completed, item in enumerate(files, start=1):
        value = valid_json_asset(read_blob(cache_dir, item["hash"]))
        if value is not None and not is_empty_json_stub(value):
            loaded[item["path"]] = value
        log_progress(stage, completed, len(files))
    return loaded


def collect_global_lookup(value: Any, lookup: dict[str, str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            if key_text.lower() in TECHNICAL_KEYS:
                continue
            if isinstance(child, str) and contains_cyrillic(child):
                lookup.setdefault(key_text, child)
                lookup.setdefault(normalized_key(key_text), child)
            collect_global_lookup(child, lookup)
    elif isinstance(value, list):
        for child in value:
            collect_global_lookup(child, lookup)


def pair_id_to_russian(id_value: Any, ru_value: Any, id_to_ru: dict[str, str]) -> None:
    if isinstance(id_value, dict) and isinstance(ru_value, dict):
        for key in id_value.keys() & ru_value.keys():
            key_text = str(key)
            if key_text.lower() not in TECHNICAL_KEYS:
                pair_id_to_russian(id_value[key], ru_value[key], id_to_ru)
        return
    if isinstance(id_value, list) and isinstance(ru_value, list):
        for index in range(min(len(id_value), len(ru_value))):
            pair_id_to_russian(id_value[index], ru_value[index], id_to_ru)
        return
    if is_meaningful_text(id_value) and not contains_cyrillic(id_value) and contains_cyrillic(ru_value):
        id_to_ru.setdefault(id_value, ru_value)
        id_to_ru.setdefault(normalized_key(id_value), ru_value)


def extract_id_key_pairs(
    value: Any,
    id_to_ru: dict[str, str],
    key_to_ru: dict[str, str],
) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            if key_text.lower() in TECHNICAL_KEYS:
                continue
            if is_meaningful_text(child) and not contains_cyrillic(child):
                mapped = id_to_ru.get(child) or id_to_ru.get(normalized_key(child))
                if mapped is not None:
                    key_to_ru.setdefault(key_text, mapped)
                    key_to_ru.setdefault(normalized_key(key_text), mapped)
            extract_id_key_pairs(child, id_to_ru, key_to_ru)
    elif isinstance(value, list):
        for child in value:
            extract_id_key_pairs(child, id_to_ru, key_to_ru)


def apply_id_bridge_to_jp(
    id_jp_value: Any,
    jp_value: Any,
    bridge_lookup: dict[str, str],
) -> Any:
    if isinstance(id_jp_value, dict) and isinstance(jp_value, dict):
        result = dict(jp_value)
        for key in jp_value.keys() & id_jp_value.keys():
            if str(key).lower() not in TECHNICAL_KEYS:
                result[key] = apply_id_bridge_to_jp(id_jp_value[key], jp_value[key], bridge_lookup)
        return result
    if isinstance(id_jp_value, list) and isinstance(jp_value, list):
        result = list(jp_value)
        for index in range(min(len(id_jp_value), len(jp_value))):
            result[index] = apply_id_bridge_to_jp(id_jp_value[index], jp_value[index], bridge_lookup)
        return result
    if (
        is_meaningful_text(id_jp_value)
        and isinstance(jp_value, str)
        and not contains_cyrillic(jp_value)
    ):
        mapped = bridge_lookup.get(id_jp_value) or bridge_lookup.get(normalized_key(id_jp_value))
        if mapped is not None:
            return mapped
    return jp_value


def build_global_lookup(global_json: dict[str, Any]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    files = sorted(global_json.items(), key=lambda entry: entry[0])
    log(f"Indexing Russian strings from {len(files)} Global JSON files.")
    for completed, (_path, value) in enumerate(files, start=1):
        collect_global_lookup(value, lookup)
        log_progress("Global string indexing", completed, len(files))
    log(f"Indexed {len(lookup)} exact and normalized lookup keys.")
    return lookup


def build_id_bridge_lookup(
    global_json: dict[str, Any],
    id_gl_json: dict[str, Any],
    id_jp_json: dict[str, Any],
) -> dict[str, str]:
    id_to_ru: dict[str, str] = {}
    key_to_ru: dict[str, str] = {}
    if not global_json or not id_gl_json or not id_jp_json:
        return id_to_ru

    shared_gl_paths = sorted(global_json.keys() & id_gl_json.keys())
    log(f"Building Umachimi-ID bridge across {len(shared_gl_paths)} shared Global files.")
    for completed, path in enumerate(shared_gl_paths, start=1):
        pair_id_to_russian(id_gl_json[path], global_json[path], id_to_ru)
        log_progress("Umachimi-ID GL pairing", completed, len(shared_gl_paths))

    id_gl_files = sorted(id_gl_json.items(), key=lambda entry: entry[0])
    for completed, (_path, value) in enumerate(id_gl_files, start=1):
        extract_id_key_pairs(value, id_to_ru, key_to_ru)
        log_progress("Umachimi-ID GL key extraction", completed, len(id_gl_files))

    bridge_lookup = dict(id_to_ru)
    for k, v in key_to_ru.items():
        bridge_lookup.setdefault(k, v)
    log(f"Umachimi-ID bridge mapped {len(bridge_lookup)} Indonesian strings/keys to Russian.")
    return bridge_lookup


def port_global_value(global_value: Any, japanese_value: Any) -> Any:
    if isinstance(global_value, dict) and isinstance(japanese_value, dict):
        result = dict(japanese_value)
        for key in japanese_value.keys() & global_value.keys():
            if str(key).lower() not in TECHNICAL_KEYS:
                result[key] = port_global_value(global_value[key], japanese_value[key])
        return result
    if isinstance(global_value, list) and isinstance(japanese_value, list):
        result = list(japanese_value)
        for index in range(min(len(global_value), len(japanese_value))):
            result[index] = port_global_value(global_value[index], japanese_value[index])
        return result
    if contains_cyrillic(global_value):
        return global_value
    return japanese_value


def replace_from_lookup(value: Any, lookup: dict[str, str], parent_key: str = "") -> Any:
    if isinstance(value, dict):
        return {
            key: (
                child
                if str(key).lower() in TECHNICAL_KEYS
                else replace_from_lookup(child, lookup, str(key))
            )
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [replace_from_lookup(child, lookup, parent_key) for child in value]
    if isinstance(value, str) and not contains_cyrillic(value) and parent_key.lower() not in TECHNICAL_KEYS:
        return lookup.get(value) or lookup.get(normalized_key(value)) or value
    return value


def port_global_to_jp(
    english_manifest: dict[str, Any],
    global_manifest: dict[str, Any],
    cache_dir: Path,
    localized_dir: Path,
    id_jp_manifest: dict[str, Any] | None = None,
    id_gl_manifest: dict[str, Any] | None = None,
) -> None:
    copy_manifest_files(english_manifest, cache_dir, localized_dir, "UmaTL JP base")

    global_json = load_manifest_json_map(global_manifest, cache_dir, "Global RU JSON")
    lookup = build_global_lookup(global_json)

    id_gl_json = load_manifest_json_map(id_gl_manifest, cache_dir, "Umachimi-ID GL JSON")
    id_jp_json = load_manifest_json_map(id_jp_manifest, cache_dir, "Umachimi-ID JP JSON")
    bridge_lookup = build_id_bridge_lookup(global_json, id_gl_json, id_jp_json)

    jp_files = [
        item
        for item in sorted(english_manifest["files"], key=lambda entry: entry["path"])
        if item["size"] > 2
        and item["path"].lower().endswith(".json")
        and Path(item["path"]).name.lower() != "desktop.ini"
    ]
    log(f"Porting Global Russian text into {len(jp_files)} JP JSON files.")
    for completed, item in enumerate(jp_files, start=1):
        rel_path = item["path"]
        target = localized_dir / rel_path
        if not target.is_file():
            continue
        jp_value = valid_json_asset(target.read_bytes())
        if jp_value is None:
            continue

        updated = jp_value
        if rel_path in global_json:
            updated = port_global_value(global_json[rel_path], updated)
        if bridge_lookup and rel_path in id_jp_json:
            updated = apply_id_bridge_to_jp(id_jp_json[rel_path], updated, bridge_lookup)
        if lookup:
            updated = replace_from_lookup(updated, lookup)

        if updated != jp_value:
            write_json(target, updated)
        log_progress("GL port", completed, len(jp_files))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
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
    branch = "release" if mode == "jp" else "unpolished-release"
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
        "base_url": (
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/localized_data"
        ),
        "zip_url": f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{branch}",
        "zip_dir": f"{repo}-{branch}/localized_data",
        "files": files,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "index.json", index)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    umarusume_meta = fetch_json(UMARUSUME_META_URL)

    jp_ru_manifest: dict[str, Any] | None = None
    gl_ru_manifest: dict[str, Any] | None = None
    id_jp_manifest: dict[str, Any] | None = None
    id_gl_manifest: dict[str, Any] | None = None

    if args.mode == "jp":
        jp_ru_entry = get_umarusume_entry(umarusume_meta, global_entry=False)
        if jp_ru_entry is None or not isinstance(jp_ru_entry.get("index"), str):
            log("Skipping JP build: missing JP Russian entry in Umarusume metadata.")
            write_changed_output(False)
            return 0
        try:
            jp_ru_manifest = fetch_manifest(jp_ru_entry["index"])
        except BuildError as error:
            log(f"Skipping JP build: unable to fetch JP Russian index: {error}")
            write_changed_output(False)
            return 0

    umatl_meta = fetch_json(UMATL_META_URL)
    umatl_jp_manifest = fetch_manifest(resolve_umatl_index(umatl_meta))
    manifests_to_cache: list[tuple[str, dict[str, Any]]] = [
        ("umatl_jp", umatl_jp_manifest),
    ]
    if jp_ru_manifest is not None:
        manifests_to_cache.append(("umarusume_jp", jp_ru_manifest))

    if args.mode == "gl-port":
        gl_ru_entry = get_umarusume_entry(umarusume_meta, global_entry=True)
        if gl_ru_entry is None or not isinstance(gl_ru_entry.get("index"), str):
            raise BuildError("Missing Global Russian entry in Umarusume metadata")
        gl_ru_manifest = fetch_manifest(gl_ru_entry["index"])
        manifests_to_cache.append(("umarusume_gl", gl_ru_manifest))

        id_jp_url, id_gl_url = resolve_umachimi_indexes(umatl_meta)
        try:
            id_gl_manifest = fetch_manifest(id_gl_url)
            id_jp_manifest = fetch_manifest(id_jp_url)
            manifests_to_cache.append(("umachimi_id_gl", id_gl_manifest))
            manifests_to_cache.append(("umachimi_id_jp", id_jp_manifest))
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

    if args.mode == "jp":
        assert jp_ru_manifest is not None
        overlay_jp(umatl_jp_manifest, jp_ru_manifest, args.cache_dir, localized_dir)
    else:
        assert gl_ru_manifest is not None
        port_global_to_jp(
            umatl_jp_manifest,
            gl_ru_manifest,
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


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
