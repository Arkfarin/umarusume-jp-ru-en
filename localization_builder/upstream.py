from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import PurePosixPath
from typing import Any

from .common import BuildError, HTTPStatusError, log

UMARUSUME_META_URL = "https://raw.githubusercontent.com/Lacki5891/umarusume-meta/refs/heads/main/met.json"
UMATL_META_URL = "https://raw.githubusercontent.com/UmaTL/hachimi-meta/refs/heads/main/meta.json"
UMATL_JP_INDEX_URL = "https://raw.githubusercontent.com/UmaTL/hachimi-tl-en/release/index.json"
UMACHIMI_ID_JP_INDEX_URL = "https://raw.githubusercontent.com/Xmatography/umachimi-id/release/index.json"
UMACHIMI_ID_GL_INDEX_URL = "https://raw.githubusercontent.com/1kazuu/umachimi-id-glb/release/index.json"
REQUEST_TIMEOUT = 30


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
                    raise HTTPStatusError(response.status, url)
                return response.read()
        except HTTPStatusError:
            raise
        except urllib.error.HTTPError as error:
            if error.code == 404 or attempt + 1 == attempts:
                raise HTTPStatusError(error.code, url) from error
            last_error = error
            time.sleep(2**attempt)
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


def output_branch(mode: str) -> str:
    return "release" if mode == "jp" else "unpolished-release"


def published_index_url(mode: str) -> str:
    repository = os.environ.get("GITHUB_REPOSITORY", "Arkfarin/umarusume-jp-ru-en")
    return f"https://raw.githubusercontent.com/{repository}/{output_branch(mode)}/index.json"


def fetch_russian_manifests(
    russian_index: str,
    mode: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        return fetch_manifest(russian_index), None
    except HTTPStatusError as error:
        log(
            f"Russian index returned HTTP {error.status}; "
            f"preserving translations from the published {output_branch(mode)} branch."
        )

    try:
        return None, fetch_manifest(published_index_url(mode))
    except HTTPStatusError as error:
        if error.status != 404:
            raise
        log(f"No published {output_branch(mode)} branch is available; building without Russian overlays.")
        return None, None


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
