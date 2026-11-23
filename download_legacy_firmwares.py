#!/usr/bin/env python3
"""Discover and download older Godox firmware by walking version numbers down.

Strategy:
  1. Read the current online manifest (fallback: local mirror manifest).
  2. For every device, generate older version strings by decrementing the
     numeric components found in the current firmware filename and version.
  3. Probe the server (HEAD, then GET 1 byte if needed) and stop a device after
     N consecutive misses.
  4. Also seed from historical manifests under sources/ so irregular jumps
     (e.g. a rollback or a differently named file) are not missed.
  5. Reuse archives already present in firmwares/archives instead of redownloading.
  6. Save update-log text in manifest.json and official PDFs under docs/.

Output: ./firmwares/<device_id>/... plus ./firmwares/legacy_manifest.json

Stdlib only. Python 3.8+.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from download_firmwares import (
    MANIFEST_URL,
    SITE,
    USER_AGENT,
    atomic_write,
    build_url,
    download_file,
    download_one,
    fetch_json,
    log,
    pick_device,
    safe_device,
    sha256_file,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CURRENT = SCRIPT_DIR / "firmwares" / "manifest.json"
DEFAULT_SEEDS_DIR = SCRIPT_DIR / "sources"
DEFAULT_SEED = DEFAULT_SEEDS_DIR / "G3_firmware_20241219.json"
DEFAULT_OUT = SCRIPT_DIR / "firmwares"
VERSION_RE = re.compile(r"_V(\d+(?:\.\d+)*(?:_\d+)*)")
NUMBER_PARTS_RE = re.compile(r"\d+|[._]")
TRAILING_SPACE_RE = re.compile(r"\s+(\.[A-Za-z0-9]+)$")


def canonical_name(name: str) -> str:
    """Old manifests sometimes put a space before the extension."""
    return TRAILING_SPACE_RE.sub(r"\1", name.strip())


def fmt_component(value: int, raw: str) -> str:
    """Keep zero padding: 05 -> 04, 00 -> 19 (two digits)."""
    if len(raw) > 1 and raw.startswith("0"):
        return str(value).zfill(len(raw))
    return str(value)


def decrement_versions(token: str, per_component: int, total_cap: int) -> list[str]:
    """Return smaller version tokens, last numeric component first."""
    parts = NUMBER_PARTS_RE.findall(token)
    indexes = [i for i, part in enumerate(parts) if part.isdigit()]
    result: list[str] = []
    seen: set[str] = set()
    for index in reversed(indexes):
        current = int(parts[index])
        raw = parts[index]
        for value in range(current - 1, max(-1, current - per_component), -1):
            candidate = parts.copy()
            candidate[index] = fmt_component(value, raw)
            text = "".join(candidate)
            if text == token or text in seen:
                continue
            seen.add(text)
            result.append(text)
            if len(result) >= total_cap:
                return result
    return result


def load_json_source(source: str, timeout: int) -> dict[str, Any]:
    """Load manifest from a URL or a local path."""
    if urllib.parse.urlsplit(source).scheme in ("http", "https"):
        return fetch_json(source, timeout)
    with Path(source).open("r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"not a JSON object: {source}")
    return data


def firmware_list(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    items = manifest.get("Firmwares")
    if items is None:
        items = manifest.get("firmwares")
    if not isinstance(items, list):
        raise ValueError("manifest has no firmwares list")
    return [item for item in items if isinstance(item, dict) and item.get("firmware_url")]


def load_seeds(args: argparse.Namespace, timeout: int) -> tuple[list[dict[str, Any]], list[str]]:
    paths: list[Path] = []
    if args.seed:
        paths = [Path(p).expanduser() for p in args.seed]
    else:
        for path in sorted(DEFAULT_SEEDS_DIR.glob("*.json")):
            paths.append(path)
        if DEFAULT_SEED.exists() and DEFAULT_SEED not in paths:
            paths.append(DEFAULT_SEED)

    entries: list[dict[str, Any]] = []
    used: list[str] = []
    for path in paths:
        if not path.exists():
            log(f"WARN  seed not found: {path}")
            continue
        try:
            manifest = load_json_source(str(path), timeout)
            items = firmware_list(manifest)
        except Exception as exc:  # noqa: BLE001
            log(f"WARN  cannot read seed {path}: {exc}")
            continue
        for item in items:
            item = dict(item)
            item["_seed_file"] = path.name
            entries.append(item)
        used.append(path.name)
    return entries, used


def remote_exists(url: str, timeout: int) -> bool:
    """Probe with HEAD; fall back to a 1-byte GET range if HEAD is unsupported."""
    attempts = (
        ("HEAD", {}),
        ("GET", {"Range": "bytes=0-0"}),
    )
    for method, extra in attempts:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/zip,*/*", **extra}
        try:
            req = urllib.request.Request(url, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if method == "GET":
                    resp.read(4)
                length = resp.headers.get("Content-Length")
                ctype = resp.headers.get("Content-Type", "")
                if getattr(resp, "status", 200) != 200:
                    return False
                if length is not None and int(length) <= 0:
                    return False
                if ctype and "html" in ctype.lower():
                    return False
                return True
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                return False
            if exc.code in (405, 501):
                continue
            return False
        except Exception:  # noqa: BLE001 - network error counts as a miss
            return False
    return False


def candidate_names(entry: dict[str, Any], args: argparse.Namespace) -> list[str]:
    filename = str(entry["firmware_url"])
    match = VERSION_RE.search(filename)
    if not match:
        return []
    tokens: list[str] = []
    tokens += decrement_versions(match.group(1), args.max_steps, args.max_candidates)
    version = str(entry.get("version", "") or "")
    if version.upper().startswith("V"):
        tokens += decrement_versions(
            version[1:], args.max_steps, args.max_candidates
        )
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        name = filename[: match.start(1)] + token + filename[match.end(1) :]
        if name != filename and name not in seen:
            seen.add(name)
            result.append(name)
    return result[: args.max_candidates]


def search_device(
    entry: dict[str, Any],
    seeds_by_device: dict[str, set[str]],
    current_names: set[str],
    base_url: str,
    args: argparse.Namespace,
    device_archives: Path,
) -> tuple[list[str], dict[str, Any]]:
    device = str(entry.get("device_id", "") or "")
    seeds = sorted(seeds_by_device.get(device, set()))
    candidates = candidate_names(entry, args)
    found: list[str] = []
    tried = 0
    misses = 0
    available = set(seeds) | set(candidates)

    for name in list(dict.fromkeys(seeds + candidates)):
        if len(found) >= args.max_per_device or tried >= args.max_candidates:
            break
        if name in current_names and not args.include_current:
            continue
        tried += 1
        is_seed = name in seeds
        local = device_archives / name
        if local.exists() and local.stat().st_size > 0 and not args.force:
            found.append(name)
            misses = 0
            continue
        url = build_url(args.site, base_url, name)
        if remote_exists(url, args.timeout):
            found.append(name)
            misses = 0
        elif not is_seed:
            misses += 1
            if misses >= args.max_misses:
                break
        if args.delay:
            time.sleep(args.delay)

    report = {
        "device_id": device,
        "current_version": entry.get("version", ""),
        "current_file": entry.get("firmware_url", ""),
        "probes": tried,
        "found": len(found),
        "stopped_after_misses": misses,
        "candidates_available": len(available),
    }
    return found, report


def obtain_archive(
    name: str,
    url: str,
    device_archives: Path,
    args: argparse.Namespace,
) -> tuple[bool, str, str | None, str]:
    dest = device_archives / name
    if dest.exists() and dest.stat().st_size > 0 and not args.force:
        return True, "skip", sha256_file(dest), "existing"
    ok, message, digest = download_one(
        name, url, device_archives, args.retries, args.timeout, args.force
    )
    return ok, message, digest, "search" if ok else "failed"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--current",
        default=MANIFEST_URL,
        help="current manifest URL or local file (default: official online manifest)",
    )
    parser.add_argument(
        "--seed",
        nargs="*",
        help="historical manifest files; default: all *.json under sources/",
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--site", default=SITE)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--delay", type=float, default=0.25, help="seconds between probes")
    parser.add_argument("--max-steps", type=int, default=40, help="decrements per component")
    parser.add_argument("--max-candidates", type=int, default=80)
    parser.add_argument("--max-misses", type=int, default=5, help="stop after N consecutive misses")
    parser.add_argument("--max-per-device", type=int, default=30)
    parser.add_argument("--limit", type=int, help="only search the first N devices")
    parser.add_argument("--device", action="append", help="only search this device_id (repeatable)")
    parser.add_argument("--include-current", action="store_true", help="also download current versions")
    parser.add_argument("--no-docs", action="store_true", help="skip update-log PDFs")
    parser.add_argument("--force", action="store_true", help="redownload existing archives")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.out_dir.resolve()

    try:
        current_manifest = load_json_source(args.current, args.timeout)
        current_items = firmware_list(current_manifest)
    except Exception as exc:  # noqa: BLE001
        log(f"Cannot read current manifest {args.current}: {exc}")
        log(f"Falling back to {DEFAULT_CURRENT}")
        try:
            current_manifest = load_json_source(str(DEFAULT_CURRENT), args.timeout)
            current_items = firmware_list(current_manifest)
        except Exception as exc2:  # noqa: BLE001
            log(f"Fallback failed: {exc2}")
            return 1

    base_url = current_manifest.get("base_url") or "/Downloads/G3_V2.0_bins"
    known_devices = [
        safe_device(item.get("device_id"))
        for item in current_items
        if item.get("device_id")
    ]

    def device_for(item: dict[str, Any], name: str) -> str:
        return pick_device(item, canonical_name(name), known_devices)

    seed_items, seed_sources = load_seeds(args, args.timeout)

    seeds_by_device: dict[str, set[str]] = {}
    seed_entries: dict[str, dict[str, Any]] = {}
    for item in seed_items:
        name = canonical_name(str(item["firmware_url"]))
        device = str(item.get("device_id", "") or "")
        seeds_by_device.setdefault(device, set()).add(name)
        seed_entries.setdefault(name, item)

    current_names = {canonical_name(str(item["firmware_url"])) for item in current_items}
    devices = current_items[: max(0, args.limit)] if args.limit is not None else current_items
    if args.device:
        wanted = set(args.device)
        devices = [item for item in devices if str(item.get("device_id", "")) in wanted]
    log(
        f"Current: {len(current_items)} devices | seeds: {len(seed_entries)} files "
        f"from {seed_sources or 'none'} | base_url: {base_url}"
    )

    for item in devices:
        device = device_for(item, str(item.get("firmware_url", "")))
        (out_dir / device / "archives").mkdir(parents=True, exist_ok=True)

    found_by_device: list[tuple[dict[str, Any], list[str]]] = []
    reports: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(
                search_device,
                item,
                seeds_by_device,
                current_names,
                base_url,
                args,
                out_dir / device_for(item, str(item.get("firmware_url", ""))) / "archives",
            ): index
            for index, item in enumerate(devices)
        }
        results: dict[int, tuple[list[str], dict[str, Any]]] = {}
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:  # noqa: BLE001
                results[index] = ([], {"error": str(exc)})
            log(f"[{done}/{len(devices)}] probed {results[index][1].get('device_id')}")
    found_by_device = [(devices[i], results[i][0]) for i in sorted(results)]
    reports = [results[i][1] for i in sorted(results)]

    # Seeds for selected devices (or devices absent from the current manifest)
    # are still worth downloading even if version walking did not rediscover them.
    covered = {name for _, names in found_by_device for name in names}
    selected_ids = {str(item.get("device_id", "")) for item in devices}
    all_current_ids = {str(item.get("device_id", "")) for item in current_items}
    orphan_candidates = {
        name
        for name, item in seed_entries.items()
        if str(item.get("device_id", "")) in selected_ids
        or (str(item.get("device_id", "")) not in all_current_ids and not args.device)
    }
    orphan_seeds = sorted(orphan_candidates - covered - (set() if args.include_current else current_names))

    targets: dict[str, dict[str, Any]] = {}
    for item, names in found_by_device:
        for name in names:
            info = dict(seed_entries.get(name, item))
            info["device_id"] = info.get("device_id") or item.get("device_id", "")
            targets.setdefault(name, info)
    for name in orphan_seeds:
        targets.setdefault(name, seed_entries[name])

    target_devices = {
        name: device_for(item, name) for name, item in sorted(targets.items())
    }
    for device in set(target_devices.values()):
        (out_dir / device / "archives").mkdir(parents=True, exist_ok=True)

    log(f"\nDiscovered {len(targets)} candidate archives. Downloading...")
    downloads: dict[str, tuple[bool, str, str | None, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(
                obtain_archive,
                name,
                build_url(args.site, base_url, name),
                out_dir / target_devices[name] / "archives",
                args,
            ): name
            for name in sorted(targets)
        }
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            name = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001
                result = (False, str(exc), None, "failed")
            downloads[name] = result
            log(f"[{done}/{len(targets)}] {result[1]}")

    # Update logs: embedded text in manifest; PDF copied into each using device.
    doc_devices: dict[str, list[str]] = {}
    for name, item in sorted(targets.items()):
        doc = canonical_name(str(item.get("update_contents_url", "")))
        if doc:
            devs = doc_devices.setdefault(doc, [])
            if target_devices[name] not in devs:
                devs.append(target_devices[name])
    doc_owner = {doc: devs[0] for doc, devs in doc_devices.items()}
    for doc, device in doc_owner.items():
        (out_dir / device / "docs").mkdir(parents=True, exist_ok=True)

    doc_results: dict[str, tuple[bool, str, str | None, str]] = {}
    if doc_devices and not args.no_docs:
        log(f"Update logs: {len(doc_devices)} PDF(s)")
        reuse: dict[str, tuple[str, Path]] = {}
        for doc, devs in doc_devices.items():
            for dev in devs:
                existing = out_dir / dev / "docs" / doc
                if existing.is_file() and existing.stat().st_size > 0 and not args.force:
                    reuse[doc] = (dev, existing)
                    break
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {
                pool.submit(
                    download_file,
                    doc,
                    build_url(args.site, base_url, doc),
                    out_dir / doc_owner[doc] / "docs",
                    args.retries,
                    args.timeout,
                    args.force,
                ): doc
                for doc in doc_devices
                if doc not in reuse
            }
            for doc, (source_dev, source_path) in reuse.items():
                doc_results[doc] = (True, f"reuse {source_dev}", sha256_file(source_path), "mirror")
                log(doc_results[doc][1])
            for future in concurrent.futures.as_completed(futures):
                doc = futures[future]
                try:
                    ok, message, digest = future.result()
                    doc_results[doc] = (ok, message, digest, "download")
                except Exception as exc:  # noqa: BLE001
                    doc_results[doc] = (False, str(exc), None, "failed")
                log(doc_results[doc][1])
        for doc, devs in doc_devices.items():
            if not doc_results.get(doc, (False,))[0]:
                continue
            source_dev, source_path = reuse.get(doc, (doc_owner[doc], out_dir / doc_owner[doc] / "docs" / doc))
            for other in devs:
                if other == source_dev:
                    continue
                dst_dir = out_dir / other / "docs"
                dst_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_path, dst_dir / doc)
        doc_failed = [doc for doc in doc_devices if not doc_results.get(doc, (False,))[0]]
        if doc_failed:
            log(f"WARN  {len(doc_failed)} update-log PDF(s) failed: {', '.join(doc_failed)}")

    failed = sorted(name for name, result in downloads.items() if not result[0])
    entries: list[dict[str, Any]] = []
    for name in sorted(targets):
        if name in failed:
            continue
        item = targets[name]
        device = target_devices[name]
        archive = out_dir / device / "archives" / name
        doc_name = canonical_name(str(item.get("update_contents_url", "") or ""))
        doc_ok = bool(not args.no_docs and doc_name in doc_results and doc_results[doc_name][0])
        entries.append(
            {
                "device_id": item.get("device_id", ""),
                "version": item.get("version", ""),
                "release_date": item.get("release_date", ""),
                "firmware_url": name,
                "url": build_url(args.site, base_url, name),
                "archive": archive.relative_to(out_dir).as_posix(),
                "sha256": downloads[name][2],
                "size": archive.stat().st_size,
                "source": downloads[name][3],
                "seed_file": item.get("_seed_file", ""),
                "update_contents": item.get("update_contents", {}),
                "update_contents_url": str(item.get("update_contents_url", "") or ""),
                "doc": f"{device}/docs/{doc_name}" if doc_ok else "",
                "doc_sha256": doc_results[doc_name][2] if doc_ok else "",
            }
        )

    fingerprint = json.dumps(
        [[e["firmware_url"], e["sha256"], e["size"]] for e in entries],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    manifest = {
        "source": args.current,
        "base_url": base_url,
        "seed_sources": seed_sources,
        "count": len(entries),
        "docs_count": sum(1 for entry in entries if entry["doc"]),
        "layout": "device",
        "content_sha256": hashlib.sha256(fingerprint).hexdigest(),
        "search_report": reports,
        "firmwares": entries,
    }
    atomic_write(
        out_dir / "legacy_manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )

    log(f"\nSaved {len(entries)} legacy archives to {out_dir}")
    log(f"Content fingerprint: {manifest['content_sha256'][:12]}")
    if failed:
        log(f"Failed ({len(failed)}): {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
