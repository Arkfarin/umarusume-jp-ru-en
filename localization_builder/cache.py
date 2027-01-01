from __future__ import annotations

import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from blake3 import blake3

from .common import BuildError, log, log_progress
from .upstream import asset_url, fetch_bytes

MAX_WORKERS = 16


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


def ensure_blobs(manifests: list[dict], cache_dir: Path) -> None:
    assets: dict[str, str] = {}
    for manifest in manifests:
        for item in manifest["files"]:
            if Path(item["path"]).name.lower() != "desktop.ini":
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
