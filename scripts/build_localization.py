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
    request = urllib.request.Request(url, headers={"User-Agent": "umarusume-jp-ru-en-builder/1.0"})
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

    checked_files = []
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
                raise BuildError(f"Hash mismatch fetching {url}: expected {expected_hash}, got {actual_hash}")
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
        futures = {pool.submit(download_blob, url, digest): (digest, url) for digest, url in needed.items()}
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


def source_fingerprint(manifests: list[tuple[str, dict[str, Any]]]) -> str:
    sources = []
    for name, manifest in sorted(manifests, key=lambda source: source[0]):
        entries = sorted((item["path"], item["hash"]) for item in manifest["files"])
        sources.append({"name": name, "files": entries})
    script_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    encoded = json.dumps(
        {"sources": sources, "builder_sha256": script_hash},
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
    state_file.write_text(json.dumps({"fingerprint": fingerprint}, indent=2) + "\n", encoding="utf-8")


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


def normalized_key(value: str) -> str:
    return " ".join(value.split())


def collect_global_lookup(value: Any, lookup: dict[str, str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            if key_text.lower() in TECHNICAL_KEYS:
                continue
            if isinstance(child, str) and contains_cyrillic(child):
                lookup[key_text] = child
                lookup[normalized_key(key_text)] = child
            collect_global_lookup(child, lookup)
    elif isinstance(value, list):
        for child in value:
            collect_global_lookup(child, lookup)


def build_global_lookup(global_manifest: dict[str, Any] | None, cache_dir: Path) -> dict[str, str]:
    lookup: dict[str, str] = {}
    if global_manifest is None:
        return lookup
    files = [
        item
        for item in sorted(global_manifest["files"], key=lambda entry: entry["path"])
        if item["size"] > 2
        and item["path"].lower().endswith(".json")
        and Path(item["path"]).name.lower() != "desktop.ini"
    ]
    log(f"Indexing Russian strings from {len(files)} Global JSON files.")
    for completed, item in enumerate(files, start=1):
        value = valid_json_asset(read_blob(cache_dir, item["hash"]))
        if value is not None:
            collect_global_lookup(value, lookup)
        log_progress("Global string indexing", completed, len(files))
    log(f"Indexed {len(lookup)} exact and normalized lookup keys.")
    return lookup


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
                child if str(key).lower() in TECHNICAL_KEYS else replace_from_lookup(child, lookup, str(key))
            )
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [replace_from_lookup(child, lookup, parent_key) for child in value]
    if isinstance(value, str) and not contains_cyrillic(value):
        if value in lookup:
            return lookup[value]
        normalized = normalized_key(value)
        return lookup.get(normalized, value)
    return value


def overlay_global_port(
    localized_dir: Path,
    global_manifest: dict[str, Any] | None,
    cache_dir: Path,
    lookup: dict[str, str],
) -> None:
    global_json: dict[str, Any] = {}
    if global_manifest is not None:
        files = [
            item
            for item in global_manifest["files"]
            if item["size"] > 2
            and item["path"].lower().endswith(".json")
            and Path(item["path"]).name.lower() != "desktop.ini"
        ]
        log(f"Loading {len(files)} Global JSON files for path-based porting.")
        for completed, item in enumerate(files, start=1):
            value = valid_json_asset(read_blob(cache_dir, item["hash"]))
            if value is not None:
                global_json[item["path"]] = value
            log_progress("Global JSON loading", completed, len(files))

    targets = sorted(
        path for path in localized_dir.rglob("*") if path.is_file() and path.suffix.lower() == ".json"
    )
    log(f"Porting Global translations to {len(targets)} UmaTL JSON files.")
    for completed, target in enumerate(targets, start=1):
        relative_path = target.relative_to(localized_dir).as_posix()
        japanese_value = valid_json_asset(target.read_bytes())
        if japanese_value is not None and not is_empty_json_stub(japanese_value):
            if relative_path in global_json:
                japanese_value = port_global_value(global_json[relative_path], japanese_value)
            write_json(target, replace_from_lookup(japanese_value, lookup))
        log_progress("JP JSON porting", completed, len(targets))


def generate_index(localized_dir: Path, output_dir: Path, mode: str) -> None:
    repository = os.environ.get("GITHUB_REPOSITORY", "Lacki5891/umarusume-jp-ru-en")
    owner, repo = repository.split("/", 1)
    branch = "release" if mode == "jp" else "unpolished-release"
    paths = sorted(
        path for path in localized_dir.rglob("*") if path.is_file() and path.name.lower() != "desktop.ini"
    )
    log(f"Generating {mode} index for {len(paths)} localized files.")
    files = []
    for completed, path in enumerate(paths, start=1):
        data = path.read_bytes()
        files.append(
            {
                "path": path.relative_to(localized_dir).as_posix(),
                "hash": digest_bytes(data),
                "size": len(data),
            }
        )
        log_progress("Index generation", completed, len(paths))
    index = {
        "base_url": (f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/localized_data"),
        "zip_url": f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{branch}",
        "zip_dir": f"{repo}-{branch}/localized_data",
        "files": files,
    }
    write_json(output_dir / "index.json", index)


def skip_missing_jp(reason: str) -> int:
    log(f"Skipping JP channel: {reason}")
    write_changed_output(False)
    return 0


def run_build(args: argparse.Namespace) -> int:
    cache_dir = Path(args.cache_dir)
    output_dir = Path(args.output_dir)
    state_file = Path(args.state_file or f"{args.cache_dir}/state_{args.mode}.json")

    log(f"Starting {args.mode} localization build.")
    log("Fetching Umarusume metadata.")
    try:
        umarusume_metadata = fetch_json(UMARUSUME_META_URL)
    except BuildError as error:
        if args.mode == "jp":
            return skip_missing_jp(f"Umarusume metadata is unavailable or invalid ({error})")
        log(f"Umarusume metadata unavailable; building the UmaTL fallback ({error}).")
        umarusume_metadata = []
    if args.mode == "jp":
        jp_entry = get_umarusume_entry(umarusume_metadata, global_entry=False)
        if jp_entry is None:
            return skip_missing_jp("no JP Russian entry was found in met.json")
        jp_index_url = jp_entry.get("index")
        if not isinstance(jp_index_url, str) or not jp_index_url:
            return skip_missing_jp("the JP Russian entry has no index URL")
        try:
            log("Fetching JP Russian index.")
            jp_manifest = fetch_manifest(jp_index_url)
        except BuildError as error:
            return skip_missing_jp(f"JP index is unavailable or invalid ({error})")
        log(f"JP Russian index contains {len(jp_manifest['files'])} entries.")
    else:
        jp_manifest = None

    log("Fetching UmaTL metadata.")
    try:
        umatl_metadata = fetch_json(UMATL_META_URL)
    except BuildError:
        log("UmaTL metadata unavailable; using the configured JP English index.")
        umatl_index_url = UMATL_JP_INDEX_URL
    else:
        umatl_index_url = resolve_umatl_index(umatl_metadata)
    log("Fetching UmaTL JP English index.")
    english_manifest = fetch_manifest(umatl_index_url)
    log(f"UmaTL JP index contains {len(english_manifest['files'])} entries.")

    global_manifest = None
    if args.mode == "gl-port":
        global_entry = get_umarusume_entry(umarusume_metadata, global_entry=True)
        if global_entry is not None and isinstance(global_entry.get("index"), str):
            try:
                log("Fetching Global Russian index.")
                global_manifest = fetch_manifest(global_entry["index"])
            except BuildError as error:
                log(f"Global Russian index unavailable; continuing with UmaTL ({error}).")
            else:
                log(f"Global Russian index contains {len(global_manifest['files'])} entries.")
        else:
            log("Global Russian index not listed; continuing with UmaTL.")

    sources: list[tuple[str, dict[str, Any]]] = [("umatl-jp", english_manifest)]
    if args.mode == "jp" and jp_manifest is not None:
        sources.append(("umarusume-jp", jp_manifest))
    if global_manifest is not None:
        sources.append(("umarusume-global", global_manifest))
    fingerprint = source_fingerprint(sources)
    cannot_check_global = args.mode == "gl-port" and global_manifest is None
    if should_skip(state_file, fingerprint, args.force or cannot_check_global):
        return 0

    manifests = [manifest for _name, manifest in sources]
    log("Checking cached asset blobs.")
    ensure_blobs(manifests, cache_dir)

    localized_dir = output_dir / "localized_data"
    if localized_dir.exists():
        shutil.rmtree(localized_dir)
    localized_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "jp":
        assert jp_manifest is not None
        overlay_jp(english_manifest, jp_manifest, cache_dir, localized_dir)
    else:
        copy_manifest_files(english_manifest, cache_dir, localized_dir, "UmaTL JP base")
        lookup = build_global_lookup(global_manifest, cache_dir)
        overlay_global_port(localized_dir, global_manifest, cache_dir, lookup)

    log("All localization files are ready; generating output index.")
    generate_index(localized_dir, output_dir, args.mode)
    log("Saving successful build state.")
    save_state(state_file, fingerprint)
    write_changed_output(True)
    log(f"Built {args.mode} localization in {output_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("jp", "gl-port"))
    parser.add_argument("--output-dir", default="dist")
    parser.add_argument("--cache-dir", default=".cache")
    parser.add_argument("--state-file")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        return run_build(args)
    except (BuildError, OSError) as error:
        print(f"Build failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
