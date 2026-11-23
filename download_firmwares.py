#!/usr/bin/env python3
"""Download every Godox G3 firmware listed in the official manifest.

URL rule: https://www.godox.com + base_url + "/" + firmware_url

Outputs (under --out-dir, default: ./firmwares):
  <device_id>/archives/*.zip   original zip archives
  <device_id>/docs/*.pdf       official update-log PDFs
  source_manifest.json         raw official manifest (pretty printed)
  manifest.json                deterministic mirror manifest with sha256 sums and update logs

Stdlib only. Python 3.8+.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SITE = "https://www.godox.com"
MANIFEST_URL = f"{SITE}/Downloads/G3_firmwares.json"
USER_AGENT = "godox-firmware-mirror/1.0 (+https://github.com)"
ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
PDF_MAGIC = b"%PDF"
CHUNK = 1 << 20


def log(msg: str) -> None:
    print(msg, flush=True)


DEVICE_UNSAFE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_device(name: Any) -> str:
    text = DEVICE_UNSAFE_RE.sub("_", str(name or "").strip())
    return text if text not in ("", ".", "..") else "unknown"


def pick_device(item: dict[str, Any], filename: str, known: list[str]) -> str:
    device = safe_device(item.get("device_id"))
    if device != "unknown":
        return device
    for candidate in sorted(known, key=len, reverse=True):
        if filename.startswith(candidate):
            return candidate
    return "unknown"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with tmp.open("wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def fetch_json(url: str, timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,*/*"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read().decode("utf-8-sig")
    parsed = json.loads(data)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("Firmwares"), list):
        raise ValueError("manifest has no 'Firmwares' list")
    if not isinstance(parsed.get("base_url"), str) or not parsed["base_url"]:
        raise ValueError("manifest has no 'base_url'")
    return parsed


def build_url(site: str, base_url: str, filename: str) -> str:
    """Join site + base_url + quoted firmware filename safely."""
    if (
        not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or Path(filename).is_absolute()
    ):
        raise ValueError(f"unsafe firmware filename: {filename!r}")
    base = base_url.strip()
    if base.startswith("//"):
        raise ValueError(f"unsafe base_url: {base!r}")
    if base.startswith("/"):
        base = site.rstrip("/") + base
    elif not urllib.parse.urlsplit(base).scheme:
        base = site.rstrip("/") + "/" + base
    return base.rstrip("/") + "/" + urllib.parse.quote(filename, safe="")


def download_one(
    name: str,
    url: str,
    archives_dir: Path,
    retries: int,
    timeout: int,
    force: bool,
) -> tuple[bool, str, str | None]:
    dest = archives_dir / name
    if dest.exists() and dest.stat().st_size > 0 and not force:
        return True, f"skip  {name}", sha256_file(dest)

    tmp = dest.with_name(dest.name + ".part")
    last_error = "unknown error"
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/zip,application/octet-stream,*/*",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status >= 400:
                    raise RuntimeError(f"HTTP {status}")
                expected = resp.headers.get("Content-Length")
                received = 0
                with tmp.open("wb") as fh:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        received += len(chunk)
            if expected is not None and received != int(expected):
                raise RuntimeError(f"size mismatch: {received} != {expected}")
            with tmp.open("rb") as fh:
                if fh.read(4) not in ZIP_MAGIC:
                    raise RuntimeError("response is not a zip archive")
            os.replace(tmp, dest)
            return True, f"ok    {name} ({received} bytes)", sha256_file(dest)
        except Exception as exc:  # noqa: BLE001 - report and retry any network/parse error
            last_error = f"{type(exc).__name__}: {exc}"
            tmp.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(min(2 * attempt, 6))
    return False, f"FAIL  {name}: {last_error}", None


def download_file(
    name: str,
    url: str,
    dest_dir: Path,
    retries: int,
    timeout: int,
    force: bool,
    magic: bytes = PDF_MAGIC,
) -> tuple[bool, str, str | None]:
    """Download a non-zip file (PDF release notes) with magic-byte validation."""
    dest = dest_dir / name
    if dest.exists() and dest.stat().st_size > 0 and not force:
        return True, f"skip  {name}", sha256_file(dest)
    tmp = dest.with_name(dest.name + ".part")
    last_error = "unknown error"
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT, "Accept": "application/pdf,*/*"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) >= 400:
                    raise RuntimeError(f"HTTP {resp.status}")
                expected = resp.headers.get("Content-Length")
                received = 0
                with tmp.open("wb") as fh:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        received += len(chunk)
            if expected is not None and received != int(expected):
                raise RuntimeError(f"size mismatch: {received} != {expected}")
            with tmp.open("rb") as fh:
                if fh.read(len(magic)) != magic:
                    raise RuntimeError("response is not a PDF")
            os.replace(tmp, dest)
            return True, f"ok    {name} ({received} bytes)", sha256_file(dest)
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
            tmp.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(min(2 * attempt, 6))
    return False, f"FAIL  {name}: {last_error}", None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "firmwares",
        help="output directory (default: <script dir>/firmwares)",
    )
    parser.add_argument("--manifest-url", default=MANIFEST_URL)
    parser.add_argument("--site", default=SITE)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=60, help="per-request seconds")
    parser.add_argument("--limit", type=int, help="only process the first N firmwares")
    parser.add_argument("--force", action="store_true", help="redownload existing files")
    parser.add_argument("--no-docs", action="store_true", help="skip update-log PDFs")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.out_dir.resolve()

    try:
        source = fetch_json(args.manifest_url, args.timeout)
    except Exception as exc:  # noqa: BLE001
        log(f"Cannot read manifest: {type(exc).__name__}: {exc}")
        return 1

    # Deduplicate by firmware_url; keep the first record.
    items: dict[str, dict[str, Any]] = {}
    for item in source["Firmwares"]:
        if not isinstance(item, dict) or "firmware_url" not in item:
            continue
        name = str(item["firmware_url"]).strip()
        try:
            build_url(args.site, source["base_url"], name)
        except ValueError as exc:
            log(f"Skipping unsafe entry: {exc}")
            continue
        items.setdefault(name, item)
    names = list(items)
    if args.limit is not None:
        names = names[: max(0, args.limit)]
    total = len(names)
    if total == 0:
        log("No firmware entries found.")
        return 1

    known_devices = [
        safe_device(item.get("device_id"))
        for item in source["Firmwares"]
        if isinstance(item, dict) and item.get("device_id")
    ]
    devices = {name: pick_device(items[name], name, known_devices) for name in names}
    for name in names:
        (out_dir / devices[name] / "archives").mkdir(parents=True, exist_ok=True)

    log(f"Manifest: {args.manifest_url}")
    log(f"Firmwares: {total} across {len(set(devices.values()))} devices -> {out_dir}")
    results: dict[str, tuple[bool, str, str | None]] = {}
    workers = max(1, args.workers)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                download_one,
                name,
                build_url(args.site, source["base_url"], name),
                out_dir / devices[name] / "archives",
                args.retries,
                args.timeout,
                args.force,
            ): name
            for name in names
        }
        for index, future in enumerate(concurrent.futures.as_completed(futures), 1):
            name = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001
                result = (False, f"FAIL  {name}: {exc}", None)
            results[name] = result
            log(f"[{index}/{total}] {result[1]}")

    failed = [name for name in names if not results[name][0]]
    if failed:
        log(f"\n{len(failed)} download(s) failed: {', '.join(failed)}")
        return 1

    # Update logs: embedded text in manifest + one PDF per device that uses it.
    doc_devices: dict[str, list[str]] = {}
    for name in names:
        doc = str(items[name].get("update_contents_url", "") or "").strip()
        if doc:
            doc_devices.setdefault(doc, []).append(devices[name])
    doc_owner = {doc: devs[0] for doc, devs in doc_devices.items()}
    for doc, device in doc_owner.items():
        (out_dir / device / "docs").mkdir(parents=True, exist_ok=True)

    doc_results: dict[str, tuple[bool, str, str | None]] = {}
    if doc_devices and not args.no_docs:
        log(f"Update logs: {len(doc_devices)} PDF(s)")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    download_file,
                    doc,
                    build_url(args.site, source["base_url"], doc),
                    out_dir / doc_owner[doc] / "docs",
                    args.retries,
                    args.timeout,
                    args.force,
                ): doc
                for doc in doc_devices
            }
            for future in concurrent.futures.as_completed(futures):
                doc = futures[future]
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    result = (False, f"FAIL  {doc}: {exc}", None)
                doc_results[doc] = result
                log(result[1])
        doc_failed = [doc for doc, result in doc_results.items() if not result[0]]
        if doc_failed:
            log(f"WARN  {len(doc_failed)} update-log PDF(s) failed: {', '.join(doc_failed)}")
        for doc, devs in doc_devices.items():
            if not doc_results.get(doc, (False,))[0]:
                continue
            src = out_dir / doc_owner[doc] / "docs" / doc
            for device in devs[1:]:
                dst_dir = out_dir / device / "docs"
                dst_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst_dir / doc)

    entries: list[dict[str, Any]] = []
    for name in names:
        item = items[name]
        device = devices[name]
        archive = out_dir / device / "archives" / name
        doc = str(item.get("update_contents_url", "") or "").strip()
        doc_ok = bool(not args.no_docs and doc in doc_results and doc_results[doc][0])
        entries.append(
            {
                "device_id": item.get("device_id", ""),
                "version": item.get("version", ""),
                "release_date": item.get("release_date", ""),
                "firmware_url": name,
                "url": build_url(args.site, source["base_url"], name),
                "archive": archive.relative_to(out_dir).as_posix(),
                "sha256": results[name][2],
                "size": archive.stat().st_size,
                "update_contents": item.get("update_contents", {}),
                "update_contents_url": str(item.get("update_contents_url", "") or ""),
                "doc": f"{device}/docs/{doc}" if doc_ok else "",
                "doc_sha256": doc_results[doc][2] if doc_ok else "",
            }
        )
    entries.sort(key=lambda entry: entry["firmware_url"])

    fingerprint_data = json.dumps(
        [[e["firmware_url"], e["sha256"], e["size"]] for e in entries],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    manifest = {
        "source": args.manifest_url,
        "base_url": source["base_url"],
        "count": len(entries),
        "docs_count": sum(1 for entry in entries if entry["doc"]),
        "layout": "device",
        "content_sha256": hashlib.sha256(fingerprint_data).hexdigest(),
        "firmwares": entries,
    }
    atomic_write(
        out_dir / "source_manifest.json",
        (json.dumps(source, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
    )
    atomic_write(
        out_dir / "manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
    )
    log(f"\nDone. {len(entries)} firmwares, tag: firmware-{manifest['content_sha256'][:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
