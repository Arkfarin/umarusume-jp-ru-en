from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .cache import read_blob
from .common import log, log_progress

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


def valid_json_asset(data: bytes) -> Any | None:
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def is_empty_json_stub(value: Any) -> bool:
    return isinstance(value, (dict, list)) and not value


def contains_cyrillic(value: Any) -> bool:
    return isinstance(value, str) and bool(CYRILLIC_RE.search(value))


def merge_translations(english: Any, russian: Any, *, russian_only: bool = False) -> Any:
    if isinstance(english, dict) and isinstance(russian, dict):
        result = dict(english)
        for key, value in russian.items():
            if key in result:
                result[key] = merge_translations(result[key], value, russian_only=russian_only)
            elif not russian_only and not (isinstance(value, str) and not value.strip()):
                result[key] = value
        return result
    if isinstance(english, list) and isinstance(russian, list):
        result = list(english)
        for index, value in enumerate(russian):
            if index < len(result):
                result[index] = merge_translations(result[index], value, russian_only=russian_only)
            elif not russian_only and not (isinstance(value, str) and not value.strip()):
                result.append(value)
        return result
    if russian_only:
        return russian if isinstance(english, str) and contains_cyrillic(russian) else english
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


def overlay_published_russian(
    umatl_manifest: dict[str, Any],
    released_manifest: dict[str, Any] | None,
    cache_dir: Path,
    localized_dir: Path,
) -> None:
    copy_manifest_files(umatl_manifest, cache_dir, localized_dir, "UmaTL JP base")
    if released_manifest is None:
        return

    files = [
        item
        for item in sorted(released_manifest["files"], key=lambda entry: entry["path"])
        if item["size"] > 2
        and item["path"].lower().endswith(".json")
        and Path(item["path"]).name.lower() != "desktop.ini"
    ]
    log(f"Preserving Russian text from the previous release: {len(files)} JSON files.")
    for completed, item in enumerate(files, start=1):
        target = localized_dir / item["path"]
        if target.is_file():
            released_value = valid_json_asset(read_blob(cache_dir, item["hash"]))
            umatl_value = valid_json_asset(target.read_bytes())
            if (
                released_value is not None
                and not is_empty_json_stub(released_value)
                and umatl_value is not None
            ):
                write_json(
                    target,
                    merge_translations(umatl_value, released_value, russian_only=True),
                )
        log_progress("Previous release overlay", completed, len(files))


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
        pair_id_to_russian(id_jp_json[path], global_json[path], id_to_ru)
        log_progress("Umachimi-ID GL pairing", completed, len(shared_gl_paths))

    id_gl_files = sorted(id_gl_json.items(), key=lambda entry: entry[0])
    for completed, (_path, value) in enumerate(id_gl_files, start=1):
        extract_id_key_pairs(value, id_to_ru, key_to_ru)
        log_progress("Umachimi-ID GL key extraction", completed, len(id_gl_files))

    bridge_lookup = dict(id_to_ru)
    for key, value in key_to_ru.items():
        bridge_lookup.setdefault(key, value)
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
