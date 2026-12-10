"""Validation and atomic installation of one public event website.

The website archive and the existing ``mifp-content`` metadata archive remain
separate contracts.  This module coordinates them; it deliberately delegates
INFO parsing/importing to :mod:`data_portability` instead of inventing a second
metadata format.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sqlite3
import tempfile
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from ..config import Config
from .assets import AssetWriteSession, db_asset_file_is_valid, resolve_db_asset_path
from .data_portability import _extract_zip_assets, import_zip_payload, parse_zip_payload
from .importers import _find_existing_entity, _materialize_asset, _merge_assets, _merge_fields, _validate_record
from .event_site_publisher import EventSitePublisher, PublicationError
from .portability_contract import CONTENT_FORMAT, CONTENT_FORMAT_VERSION
from .registration_safety import is_registration_path, is_safe_public_registration_scaffold
from .versioning import (
    EVENT_WEBSITE_FORMAT_VERSION,
    conference_snapshot,
    versioned_manifest,
)

WEBSITE_REQUIRED = {"conference.yaml"}
WEBSITE_INDEXES = {"index.html", "index.htm"}
PHP_SUFFIXES = {".php", ".phtml", ".phar", ".php3", ".php4", ".php5", ".php7", ".php8"}
SENSITIVE_DIRS = {".git", ".svn"}
SENSITIVE_NAMES = {
    ".env", ".htpasswd", ".netrc", ".npmrc", ".pgpass", ".s3cfg",
    "credentials.json", "credential.json", "creds.json", "secrets.json",
    "secret.json", "tokens.json", "token.json", "shadow",
}
SENSITIVE_SUFFIXES = {
    ".bak", ".cer", ".crt", ".db", ".key", ".old", ".orig", ".p12",
    ".pem", ".pfx", ".sql", ".sqlite", ".sqlite3",
}
SAFE_PATH_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,99}")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")
UID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}")
WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass
class Check:
    level: str
    message: str


@dataclass
class PackageInfo:
    kind: str
    filename: str
    zip_bytes: int
    sha256: str
    files: int
    unpacked_bytes: int
    event: str = ""
    version: str = ""
    root: str = ""
    uid: str = ""
    slug: str = ""
    title: str = ""
    start_date: str = ""
    end_date: str = ""
    url: str = ""
    primary_link: str = ""
    php_files: int = 0
    regform_php_files: int = 0
    assets: int = 0
    manifest_status: str = "not applicable"
    scope: str = ""
    record: dict[str, Any] = field(default_factory=dict, repr=False)

    def public_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("record", None)
        return value


@dataclass
class Inspection:
    website: PackageInfo | None
    info: PackageInfo | None
    checks: list[Check]
    destination: str
    events_host: str
    db_action: str
    metadata_preview: dict[str, Any] = field(default_factory=dict)

    @property
    def errors(self) -> list[Check]:
        return [item for item in self.checks if item.level == "ERROR"]

    @property
    def warnings(self) -> list[Check]:
        return [item for item in self.checks if item.level == "WARNING"]

    def public_dict(self) -> dict[str, Any]:
        return {
            "website": self.website.public_dict() if self.website else None,
            "info": self.info.public_dict() if self.info else None,
            "checks": [asdict(item) for item in self.checks],
            "destination": self.destination,
            "events_host": self.events_host,
            "db_action": self.db_action,
            "metadata_preview": self.metadata_preview,
        }


def _human_event(data: dict[str, Any], fallback: str = "") -> str:
    return str(data.get("acronym") or data.get("short_name") or data.get("title") or fallback).strip()


def normalize_destination(value: str) -> str:
    raw = str(value or "").strip().replace("\\", "/").strip("/")
    if not raw or raw.startswith(".") or WINDOWS_DRIVE_RE.match(raw):
        raise ValueError("Destination path must be a non-empty relative event path.")
    parts = raw.split("/")
    if len(parts) > 4 or any(not SAFE_PATH_PART.fullmatch(part) or part in {".", ".."} for part in parts):
        raise ValueError("Destination path contains unsupported characters or segments.")
    return "/".join(parts)


def events_origin(value: str) -> str:
    configured = str(value or "").strip().rstrip("/")
    if "://" not in configured:
        configured = f"{'http' if configured.endswith('.localhost') else 'https'}://{configured}"
    parsed = urlsplit(configured)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.path not in {"", "/"}:
        raise ValueError("EVENTS_PUBLIC_BASE_URL is invalid.")
    return f"{parsed.scheme}://{parsed.netloc}"


def destination_url(domain: str, destination: str) -> str:
    return f"{events_origin(domain)}/{normalize_destination(destination)}/"


def _normalized_member(name: str) -> str:
    value = name.replace("\\", "/")
    if not value or "\x00" in value or value.startswith("/") or WINDOWS_DRIVE_RE.match(value):
        raise ValueError(f"Unsafe ZIP member path: {name!r}")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"Unsafe ZIP member path: {name!r}")
    return path.as_posix().rstrip("/")


def _sensitive_reason(relative: PurePosixPath) -> str | None:
    parts = [part.casefold() for part in relative.parts]
    if any(part in SENSITIVE_DIRS for part in parts):
        return "repository metadata"
    name = relative.name.casefold()
    if name in SENSITIVE_NAMES or name.startswith(".env."):
        return "secret/config file"
    if name.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")):
        return "SSH key material"
    if name.endswith((".db-wal", ".db-shm", ".sqlite-wal", ".sqlite-shm", ".sqlite3-wal", ".sqlite3-shm")):
        return "database payload"
    if relative.suffix.casefold() in SENSITIVE_SUFFIXES:
        return "database/backup/key payload"
    if "regform" in parts and "registrations" in parts:
        return "private registration data"
    return None


def _zip_entries(zf: zipfile.ZipFile) -> tuple[list[tuple[zipfile.ZipInfo, str]], int]:
    infos = zf.infolist()
    if len(infos) > Config.EVENT_IMPORT_MAX_FILES:
        raise ValueError(f"ZIP exceeds the {Config.EVENT_IMPORT_MAX_FILES} member limit.")
    entries: list[tuple[zipfile.ZipInfo, str]] = []
    seen: set[str] = set()
    unpacked = 0
    for info in infos:
        normalized = _normalized_member(info.filename)
        key = normalized.casefold()
        if key in seen:
            raise ValueError(f"ZIP has a duplicate normalized path: {normalized}")
        seen.add(key)
        mode = (info.external_attr >> 16) & 0xFFFF
        kind = stat.S_IFMT(mode)
        if kind and kind not in {stat.S_IFREG, stat.S_IFDIR}:
            raise ValueError(f"ZIP member is a link or special file: {normalized}")
        if info.is_dir():
            continue
        if info.file_size > Config.EVENT_IMPORT_MAX_FILE_BYTES:
            raise ValueError(f"ZIP member exceeds the configured per-file limit: {normalized}")
        unpacked += info.file_size
        if unpacked > Config.EVENT_IMPORT_MAX_UNPACKED_BYTES:
            raise ValueError("ZIP expands beyond the configured event import limit.")
        if info.file_size and info.compress_size == 0:
            raise ValueError(f"ZIP member has an invalid compression ratio: {normalized}")
        if info.compress_size and info.file_size / info.compress_size > Config.EVENT_IMPORT_MAX_COMPRESSION_RATIO:
            raise ValueError(f"ZIP member has an unsafe compression ratio: {normalized}")
        entries.append((info, normalized))
    if not entries:
        raise ValueError("ZIP contains no files.")
    return entries, unpacked


def _load_zip(path: Path) -> tuple[zipfile.ZipFile, list[tuple[zipfile.ZipInfo, str]], int]:
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ValueError("Uploaded file is not a valid ZIP archive.") from exc
    try:
        entries, unpacked = _zip_entries(zf)
        bad = zf.testzip()
        if bad:
            raise ValueError(f"ZIP integrity check failed at {bad}.")
        return zf, entries, unpacked
    except Exception:
        zf.close()
        raise


def detect_package(path: Path) -> str:
    zf, entries, _ = _load_zip(path)
    with zf:
        names = {name.casefold() for _, name in entries}
        if {"manifest.json", "records.jsonl"} <= names:
            return "info"
        yaml_paths = [name for _, name in entries if PurePosixPath(name).name.casefold() == "conference.yaml"]
        if len(yaml_paths) == 1:
            return "website"
    raise ValueError("Package type could not be detected from its contents.")


def inspect_website(path: Path, filename: str) -> PackageInfo:
    zf, entries, unpacked = _load_zip(path)
    with zf:
        files = [name for _, name in entries]
        yaml_paths = [name for name in files if PurePosixPath(name).name.casefold() == "conference.yaml"]
        if len(yaml_paths) != 1:
            raise ValueError("WEBSITE must contain exactly one conference.yaml.")
        yaml_path = PurePosixPath(yaml_paths[0])
        if len(yaml_path.parts) == 1:
            root = ""
            prefix = ""
        elif len(yaml_path.parts) == 2:
            root = yaml_path.parts[0]
            if not SAFE_PATH_PART.fullmatch(root):
                raise ValueError("WEBSITE top-level directory is not a safe event path.")
            prefix = root + "/"
            if any(not name.startswith(prefix) for name in files):
                raise ValueError("WEBSITE must have exactly one top-level conference directory.")
        else:
            raise ValueError("WEBSITE conference.yaml must be at archive root or inside one wrapper directory.")
        relative_names = {name[len(prefix):] for name in files}
        if not WEBSITE_REQUIRED <= {name.casefold() for name in relative_names}:
            raise ValueError("WEBSITE is missing conference.yaml.")
        if not WEBSITE_INDEXES & {name.casefold() for name in relative_names}:
            raise ValueError("WEBSITE root is missing the required static index.html or index.htm.")
        entry_by_name = {name: info for info, name in entries}
        for name in files:
            relative = PurePosixPath(name[len(prefix):])
            if is_registration_path(relative):
                info = entry_by_name[name]
                payload = zf.read(info)
                if is_safe_public_registration_scaffold(relative, payload):
                    continue
                raise ValueError(
                    f"WEBSITE contains prohibited private registration data: {relative.as_posix()}"
                )
            reason = _sensitive_reason(relative)
            if reason:
                raise ValueError(f"WEBSITE contains prohibited {reason}: {relative.as_posix()}")
        yaml_info = zf.getinfo(yaml_paths[0])
        if yaml_info.file_size > 2 * 1024 * 1024:
            raise ValueError("conference.yaml exceeds 2 MB.")
        try:
            config = yaml.safe_load(zf.read(yaml_info).decode("utf-8-sig"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ValueError("conference.yaml is not valid UTF-8 YAML.") from exc
        if not isinstance(config, dict):
            raise ValueError("conference.yaml must contain a mapping.")
        conference = config.get("conference") if isinstance(config.get("conference"), dict) else {}
        site = config.get("site") if isinstance(config.get("site"), dict) else {}
        template = config.get("template") if isinstance(config.get("template"), dict) else {}
        version = str(template.get("version") or "").strip()
        version_paths = [name for name in files if PurePosixPath(name).name.casefold() == "conference.version.json"]
        if len(version_paths) > 1:
            raise ValueError("WEBSITE contains multiple conference.version.json files.")
        if version_paths:
            try:
                version_doc = json.loads(zf.read(version_paths[0]).decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("conference.version.json is invalid.") from exc
            if not isinstance(version_doc, dict):
                raise ValueError("conference.version.json must contain an object.")
            version = str(version_doc.get("version") or version).strip()
        php_files = sum(PurePosixPath(name).suffix.casefold() in PHP_SUFFIXES for name in files)
        regform_php_files = sum(
            PurePosixPath(name[len(prefix):]).suffix.casefold() == ".php"
            and "regform" in {
                part.casefold() for part in PurePosixPath(name[len(prefix):]).parts[:-1]
            }
            for name in files
        )
        return PackageInfo(
            kind="website", filename=filename, zip_bytes=path.stat().st_size,
            sha256=_sha256(path), files=len(files), unpacked_bytes=unpacked,
            event=_human_event(conference, root), version=version, root=root,
            slug=str(site.get("slug") or site.get("short_name") or "").strip(),
            title=str(conference.get("full_name") or site.get("title") or "").strip(),
            start_date=str(conference.get("start_date") or "").strip(),
            end_date=str(conference.get("end_date") or "").strip(),
            url=str(site.get("base_url") or site.get("canonical_url") or "").strip(),
            php_files=php_files, regform_php_files=regform_php_files,
        )


def inspect_info(path: Path, filename: str) -> PackageInfo:
    package = parse_zip_payload(path)
    manifest = package["manifest"]
    if manifest.get("format") != CONTENT_FORMAT or manifest.get("format_version") != CONTENT_FORMAT_VERSION:
        raise ValueError(f"INFO must use {CONTENT_FORMAT} version {CONTENT_FORMAT_VERSION}.")
    manifest_scope = str(manifest.get("scope") or "").strip()
    if manifest_scope not in {"events", "all"}:
        raise ValueError("INFO manifest scope must be events or all.")
    if package.get("missing_assets"):
        raise ValueError("INFO is missing declared asset files.")
    records = [json.loads(line) for line in package["records_jsonl"].splitlines() if line.strip()]
    if len(records) != 1 or records[0].get("type") != "event":
        raise ValueError("INFO must contain exactly one event record.")
    record = records[0]
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    uid = str(data.get("uid") or "").strip()
    slug = str(data.get("slug") or "").strip()
    if not UID_RE.fullmatch(uid):
        raise ValueError("INFO event UID is missing or invalid.")
    if not SLUG_RE.fullmatch(slug):
        raise ValueError("INFO event slug is missing or invalid.")
    links = record.get("links") if isinstance(record.get("links"), list) else []
    primary = next((str(link.get("url") or "") for link in links if isinstance(link, dict) and link.get("is_primary")), "")
    return PackageInfo(
        kind="info", filename=filename, zip_bytes=path.stat().st_size,
        sha256=_sha256(path), files=2 + len(package["asset_files"]),
        unpacked_bytes=0, event=_human_event(data, slug),
        version=str(manifest.get("format_version")), uid=uid, slug=slug,
        title=str(data.get("title") or "").strip(),
        start_date=str(data.get("start_date") or "").strip(),
        end_date=str(data.get("end_date") or "").strip(),
        url=str(data.get("remote_url") or "").strip(), primary_link=primary,
        assets=len(package["asset_files"]), manifest_status="SHA-256 verified",
        scope=manifest_scope, record=record,
    )


# Deliberately excludes identity, relationships, provenance, publication and
# manually managed ordering/series fields. Only explicitly supplied values count.
EVENT_UPDATE_FIELDS = (
    "title", "location", "description", "start_date", "end_date",
    "date_text", "date_precision", "remote_url", "event_type",
)


def _resolve_info_event(conn, info: PackageInfo, *, authoritative: bool = False):
    """Resolve exact identity consistently, without inferred overwrite authority."""
    rows = conn.execute(
        "SELECT * FROM events WHERE uid=? OR slug=? ORDER BY id", (info.uid, info.slug)
    ).fetchall()
    if len(rows) > 1:
        raise ValueError("INFO UID and slug identify different events; import rejected.")
    if rows:
        row = rows[0]
        if row["uid"] and row["uid"] != info.uid:
            raise ValueError("INFO slug belongs to an event with a different UID; import rejected.")
        return row
    if authoritative:
        raise ValueError("Update existing event requires an exact UID or unambiguous slug match.")
    # Keep ordinary enrichment's provenance/series matching, including its
    # portable-export slug-only convention. Never use these to authorize update.
    _, data, links, _, meta = _validate_record(info.record, 1)
    if meta.get("exported_from_id"):
        return None
    inferred = _find_existing_entity(conn, "event", data, links)
    return conn.execute("SELECT * FROM events WHERE id=?", (inferred["id"],)).fetchone() if inferred else None


def _event_update_values(info: PackageInfo, current: dict) -> dict:
    _, data, _, assets, _ = _validate_record(info.record, 1)
    raw = info.record["data"]
    updates = {
        key: data[key] for key in EVENT_UPDATE_FIELDS
        if key in raw and str(raw[key] or "").strip() and data.get(key) not in (None, "")
    }
    effective = {**current, **updates}
    if effective.get("start_date") and effective.get("end_date") and effective["end_date"] < effective["start_date"]:
        raise ValueError("Event end date cannot be before its start date.")
    covers = [asset for asset in assets if asset["role"] == "cover"]
    if len(covers) > 1:
        raise ValueError("Authoritative update requires at most one incoming cover.")
    if covers and covers[0].get("kind") not in (None, "image"):
        raise ValueError("The incoming cover must be an image.")
    return updates


def _metadata_preview(conn, info: PackageInfo, existing) -> dict:
    if existing is None:
        return {}
    current = dict(existing)
    _, data, _, assets, _ = _validate_record(info.record, 1)
    # Exercise the actual enrichment policy on an isolated in-memory row. This
    # keeps the preview exact without writing to the installation's database or
    # maintaining a second implementation of the shared merge rules.
    with sqlite3.connect(":memory:") as preview_conn:
        preview_conn.row_factory = sqlite3.Row
        columns = list(current)
        preview_conn.execute("CREATE TABLE events (" + ",".join(f'"{key}"' for key in columns) + ")")
        preview_conn.execute("INSERT INTO events VALUES (" + ",".join("?" for _ in columns) + ")", tuple(current.values()))
        _merge_fields(preview_conn, "events", current["id"], {k: v for k, v in data.items() if k != "slug"})
        enriched = dict(preview_conn.execute("SELECT * FROM events").fetchone())
    update_error = ""
    updates = {}
    try:
        _resolve_info_event(conn, info, authoritative=True)
        updates = _event_update_values(info, current)
    except ValueError as exc:
        update_error = str(exc)
    changes = []
    for key in EVENT_UPDATE_FIELDS:
        if key in info.record["data"] and data.get(key) not in (None, "") and data[key] != current.get(key):
            changes.append({
                "field": key, "current": current.get(key), "incoming": data[key],
                "enrich": "Apply" if enriched.get(key) != current.get(key) else "Preserve current",
                "update": "Apply" if key in updates else "Preserve current",
            })
    covers = [dict(row) for row in conn.execute(
        """SELECT a.filename, a.path, al.is_primary, al.sort_order FROM asset_links al
           JOIN assets a ON a.id=al.asset_id
           WHERE al.entity_type='event' AND al.entity_id=? AND al.role='cover'
           ORDER BY al.is_primary DESC, al.sort_order, al.id""", (current["id"],)
    )]
    return {
        "event_id": current["id"], "uid": current["uid"], "slug": current["slug"],
        "changes": changes, "update_error": update_error,
        "current_covers": covers,
        "incoming_covers": [asset.get("path") or asset.get("url") for asset in assets if asset["role"] == "cover"],
    }


def _apply_authoritative_event(conn, info: PackageInfo, original: dict, info_path: Path,
                               assets_dir: Path, asset_session: AssetWriteSession) -> int:
    updates = _event_update_values(info, original)
    # Shared ingestion retains its normal asset/provenance handling. Restore
    # non-editable event values from the locked snapshot so enrichment defaults
    # cannot alter canonical identity or unrelated metadata in update mode.
    values = {key: value for key, value in original.items() if key not in {"id", "created_at", "updated_at"}}
    values.update(updates)
    conn.execute(
        "UPDATE events SET " + ",".join(f'"{key}"=?' for key in values) + ",updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (*values.values(), original["id"]),
    )
    _, _, _, assets, _ = _validate_record(info.record, 1)
    # Import assets once through the shared machinery, with packaged cover
    # identity based on its bytes. An old UID/URL/path must not resolve new cover
    # content to the previous (possibly shared) asset record.
    with tempfile.TemporaryDirectory(prefix="mifp-event-assets-") as tmp:
        source = Path(tmp) / "assets"
        _extract_zip_assets(info_path, source)
        for spec in assets:
            if spec["role"] == "cover" and spec.get("path") and resolve_db_asset_path(source, spec["path"]).is_file():
                for key in ("uid", "checksum", "content_sha256"):
                    spec.pop(key, None)
        linked = _merge_assets(conn, "event", original["id"], assets, assets_dir=assets_dir,
                      asset_source_dir=source, file_session=asset_session)
        cover = next((asset for asset in assets if asset["role"] == "cover"), None)
        if cover is None:
            return linked
        asset_id = _materialize_asset(conn, cover, assets_dir, asset_source_dir=source, file_session=asset_session)
    asset = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    if not asset or asset["kind"] != "image" or not (
        db_asset_file_is_valid(assets_dir, asset["path"], kind="image", mime_type=asset["mime_type"], filename=asset["filename"])
        or (asset["is_external"] and asset["source_url"])
    ):
        raise ValueError("The incoming cover is not a usable public image.")
    # Singleton cover assignment, scoped to this event. Unlike a manual cover
    # change, an authoritative bundle removes superseded cover associations;
    # existing gallery/logo/document associations and shared assets stay intact.
    conn.execute(
        "DELETE FROM asset_links WHERE entity_type='event' AND entity_id=? AND role='cover' AND asset_id<>?",
        (original["id"], asset_id),
    )
    conn.execute(
        "UPDATE asset_links SET is_primary=1 WHERE entity_type='event' AND entity_id=? AND role='cover' AND asset_id=?",
        (original["id"], asset_id),
    )
    return linked


def _identity(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def inspect_packages(conn, website_path: Path | None, info_path: Path | None,
                     website_name: str = "", info_name: str = "", *,
                     assets_dir: Path | None = None, events_domain: str | None = None) -> Inspection:
    checks: list[Check] = []
    website = inspect_website(website_path, website_name) if website_path else None
    info = inspect_info(info_path, info_name) if info_path else None
    if not website and not info:
        raise ValueError("Choose at least one WEBSITE or INFO package.")
    checks.append(Check("PASS", f"{('WEBSITE + INFO' if website and info else (website or info).kind.upper())} package contract validated."))
    if website:
        checks.append(Check("PASS", "WEBSITE paths, object types, limits, sensitive-file rules, YAML, and ZIP integrity passed."))
        if website.php_files:
            checks.append(Check("WARNING", f"PHP files detected: {website.php_files}. Execution status is managed by the hosting operator and is unavailable here."))
    if info:
        # Exercise the canonical record validator without writing to the DB.
        summary = import_zip_payload(
            conn, info_path, info.scope or "events", assets_dir or Config.ASSETS_DIR,
            dry_run=True, commit=False,
        )
        if summary.get("errors") or summary.get("asset_errors"):
            errors = summary.get("errors") or summary.get("asset_errors")
            raise ValueError(f"INFO record validation failed: {errors[0].get('error', 'invalid record')}")
        checks.append(Check("PASS", "INFO manifest, records hash, JSONL record, and declared assets passed."))
    if website and info:
        website_identity = website.root or website.slug
        if _identity(website_identity) != _identity(info.slug):
            checks.append(Check("ERROR", "WEBSITE root and INFO slug identify different events."))
        else:
            checks.append(Check("PASS", "WEBSITE root and INFO slug match case-insensitively."))
        web_acronym = re.sub(r"\d+$", "", _identity(website.event))
        info_identities = tuple(
            value for value in (_identity(info.slug), _identity(info.title), _identity(info.event)) if value
        )
        if web_acronym and info_identities and not any(
            value.startswith(web_acronym) for value in info_identities
        ):
            checks.append(Check("ERROR", "WEBSITE and INFO event identities do not match."))
        elif web_acronym:
            checks.append(Check("PASS", "WEBSITE acronym is consistent with INFO identity."))
        for label, left, right in (("start date", website.start_date, info.start_date), ("end date", website.end_date, info.end_date)):
            if left and right and left != right:
                checks.append(Check("ERROR", f"WEBSITE and INFO {label} differ ({left} vs {right})."))
        if website.title and info.title and _identity(website.title) != _identity(info.title):
            checks.append(Check("WARNING", "WEBSITE and INFO titles differ; review the canonical metadata title."))
        for label, url in (("WEBSITE base URL", website.url), ("INFO remote_url", info.url), ("INFO primary link", info.primary_link)):
            if url:
                try:
                    parsed = urlsplit(url)
                    host = parsed.netloc
                except ValueError:
                    parsed = None
                    host = ""
                if parsed is None or parsed.scheme not in {"http", "https"} or not host:
                    checks.append(Check("ERROR", f"{label} is not a valid public HTTP(S) URL."))
                elif parsed.path.strip("/") and _identity(parsed.path.strip("/").split("/")[0]) != _identity(website.root):
                    checks.append(Check("WARNING", f"{label} uses a path different from the WEBSITE root."))
    destination = (website.root or website.slug) if website else (info.slug if info else "")
    destination = normalize_destination(destination)
    existing = None
    if info:
        existing = _resolve_info_event(conn, info)
    db_action = "ENRICH" if existing else ("CREATE" if info else "SKIP")
    return Inspection(
        website, info, checks, destination,
        events_origin(events_domain or Config.EVENTS_PUBLIC_BASE_URL), db_action,
        _metadata_preview(conn, info, existing) if info else {},
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def save_upload(stream: BinaryIO, target: Path, limit: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with target.open("xb") as output:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError(f"ZIP exceeds the {limit} byte upload limit.")
            output.write(chunk)
    if total == 0:
        target.unlink(missing_ok=True)
        raise ValueError("Uploaded ZIP is empty.")


def staging_root(tmp_dir: Path) -> Path:
    return Path(tmp_dir) / "event-imports"


def cleanup_staging(tmp_dir: Path, ttl: int) -> None:
    root = staging_root(tmp_dir)
    if not root.is_dir():
        return
    cutoff = time.time() - ttl
    for child in root.iterdir():
        try:
            if child.is_dir() and not child.is_symlink() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child)
        except OSError:
            continue


def create_staging(tmp_dir: Path) -> tuple[str, Path]:
    token = uuid4().hex
    path = staging_root(tmp_dir) / token
    path.mkdir(parents=True, mode=0o700)
    return token, path


def resolve_staging(tmp_dir: Path, token: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise ValueError("Import staging token is invalid.")
    root = staging_root(tmp_dir).resolve()
    path = (root / token).resolve()
    if path.parent != root or not path.is_dir() or path.is_symlink():
        raise ValueError("Import staging has expired; validate the packages again.")
    return path


def extract_website(path: Path, target: Path, expected_root: str) -> None:
    zf, entries, _ = _load_zip(path)
    prefix = expected_root + "/" if expected_root else ""
    target.mkdir(parents=True, mode=0o755, exist_ok=True)
    os.chmod(target, 0o755)
    with zf:
        for info, name in entries:
            if not name.startswith(prefix):
                raise ValueError("WEBSITE root changed during import validation.")
            relative = name[len(prefix):]
            if not relative:
                continue
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as source, destination.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            os.chmod(destination, 0o644)
    for directory in sorted((item for item in target.rglob("*") if item.is_dir()), reverse=True):
        os.chmod(directory, 0o755)


def _store_source_package(path: Path, conferences_root: Path, slug: str, sha256: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("Website package checksum is invalid.")
    safe_slug = re.sub(r"[^a-z0-9-]+", "-", slug.casefold()).strip("-")[:100]
    if not safe_slug:
        raise ValueError("Website package workspace is invalid.")
    root = Path(conferences_root).resolve()
    package_dir = (root / safe_slug / "packages").resolve()
    package_dir.relative_to(root)
    package_dir.mkdir(parents=True, mode=0o750, exist_ok=True)
    target = package_dir / f"{sha256}.zip"
    if target.exists():
        if target.is_symlink() or not target.is_file() or _sha256(target) != sha256:
            raise ValueError("Stored website package failed checksum verification.")
        return target
    temporary = package_dir / f".{sha256}.{uuid4().hex}.tmp"
    try:
        shutil.copyfile(path, temporary)
        os.chmod(temporary, 0o640)
        if _sha256(temporary) != sha256:
            raise ValueError("Website package changed while being retained.")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def retained_website_package_path(
    conferences_root: Path, slug: str, sha256: str
) -> Path:
    """Resolve and verify one immutable WEBSITE source package."""
    if not re.fullmatch(r"[0-9a-f]{64}", str(sha256 or "")):
        raise ValueError("Retained WEBSITE package checksum is invalid.")
    safe_slug = re.sub(r"[^a-z0-9-]+", "-", str(slug or "").casefold()).strip("-")[:100]
    if not safe_slug:
        raise ValueError("Retained WEBSITE package workspace is invalid.")
    root = Path(conferences_root).resolve()
    package = (root / safe_slug / "packages" / f"{sha256}.zip").resolve()
    try:
        package.relative_to(root)
    except ValueError as exc:  # pragma: no cover - defense in depth
        raise ValueError("Retained WEBSITE package path is unsafe.") from exc
    if not package.is_file() or package.is_symlink():
        raise ValueError("Retained WEBSITE package is missing.")
    if _sha256(package) != sha256:
        raise ValueError("Retained WEBSITE package failed checksum verification.")
    return package


def _use_generated_event_url(current: str, public_base_url: str) -> bool:
    current = str(current or "").strip()
    if not current:
        return True
    try:
        return urlsplit(current).netloc.casefold() == urlsplit(events_origin(public_base_url)).netloc.casefold()
    except ValueError:
        return False


def apply_import(conn, inspection: Inspection, website_path: Path | None, info_path: Path | None,
                 *, publisher: EventSitePublisher, conferences_root: Path,
                 assets_dir: Path, destination: str,
                 publish_website: bool, import_metadata: bool,
                 forthcoming: bool | None = None,
                 metadata_mode: str = "enrich",
                 replace: bool, keep_rollback: bool,
                 public_base_url: str | None = None) -> dict[str, Any]:
    if metadata_mode not in {"enrich", "update"}:
        raise ValueError("Invalid event metadata mode.")
    destination = normalize_destination(destination)
    if publish_website and not website_path:
        raise ValueError("Publish website requires a validated WEBSITE package.")
    if import_metadata and not info_path:
        raise ValueError("Metadata import requires a validated INFO package.")
    stage: Path | None = None
    asset_session = AssetWriteSession(Path(assets_dir))
    summary: dict[str, Any] = {"website": "skipped", "metadata": "skipped", "destination": destination}
    site_id: int | None = None
    committed = False
    previous_site = None
    try:
        if publish_website:
            stage = Path(tempfile.mkdtemp(prefix="mifp-event-site-"))
            extract_website(website_path, stage, inspection.website.root)
        conn.execute("BEGIN IMMEDIATE")
        event_id = None
        metadata_summary = None
        if import_metadata:
            # Re-read the staged INFO and resolve identity under the write lock.
            inspection.info = inspect_info(info_path, inspection.info.filename)
            original = _resolve_info_event(conn, inspection.info, authoritative=metadata_mode == "update")
            if metadata_mode == "update":
                _event_update_values(inspection.info, dict(original))
            metadata_summary = import_zip_payload(
                conn, info_path, inspection.info.scope or "events", Path(assets_dir), dry_run=False,
                commit=False, file_session=asset_session,
                skip_assets=metadata_mode == "update",
                source_name=inspection.info.filename,
            )
            if metadata_summary.get("errors") or metadata_summary.get("asset_errors"):
                raise ValueError("INFO import reported record or asset errors.")
            row = _resolve_info_event(conn, inspection.info)
            if not row:
                raise ValueError("Imported event record could not be resolved.")
            event_id = int(row["id"])
            if original is not None and event_id != original["id"]:
                raise ValueError("Imported event identity changed; import rejected.")
            if metadata_mode == "update":
                metadata_summary["linked_assets"] = _apply_authoritative_event(
                    conn, inspection.info, dict(original), info_path, Path(assets_dir), asset_session
                )
                # Asset processing was deferred to the event-specific update;
                # keep the normal import run's recorded counters accurate.
                conn.execute(
                    """UPDATE import_runs SET stats_json=? WHERE id=(
                       SELECT import_run_id FROM import_records
                       WHERE entity_type='event' AND entity_id=? ORDER BY id DESC LIMIT 1)""",
                    (json.dumps(metadata_summary, ensure_ascii=False), event_id),
                )
            if forthcoming is not None:
                # INFO imported from this wizard is an editorial publication
                # action: the Event must be visible on the public Events page.
                # The separate Forthcoming choice only controls homepage
                # featuring.  Do not inherit a transport-time review status that
                # would make the newly-created Event disappear from the site.
                conn.execute(
                    """UPDATE events
                       SET review_status='published', is_featured=?,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (1 if forthcoming else 0, event_id),
                )

        if inspection.info:
            existing_event = _resolve_info_event(conn, inspection.info)
            event_id = event_id or (int(existing_event["id"]) if existing_event else None)
        base_url = public_base_url or Config.EVENTS_PUBLIC_BASE_URL
        if import_metadata and event_id:
            current_url = conn.execute("SELECT remote_url FROM events WHERE id=?", (event_id,)).fetchone()[0]
            if publish_website and metadata_mode == "enrich" and _use_generated_event_url(current_url, base_url):
                conn.execute(
                    "UPDATE events SET remote_url=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (destination_url(base_url, destination), event_id),
                )
        if publish_website or inspection.website:
            base_manifest = {
                "event_import": EVENT_WEBSITE_FORMAT_VERSION,
                "website_sha256": inspection.website.sha256 if inspection.website else None,
                "website_files": inspection.website.files if inspection.website else 0,
                "website_bytes": inspection.website.unpacked_bytes if inspection.website else 0,
                "php_files": inspection.website.php_files if inspection.website else 0,
                "regform_php_files": inspection.website.regform_php_files if inspection.website else 0,
                "php_execution": "unknown",
                "validation": "passed",
            }
            slug = inspection.info.slug if inspection.info else destination.casefold()
            title = inspection.info.title if inspection.info else inspection.website.title or inspection.website.event
            existing_site = conn.execute(
                "SELECT * FROM conference_sites WHERE event_id=? OR slug=? ORDER BY event_id IS NULL, id LIMIT 1",
                (event_id, slug),
            ).fetchone()
            if existing_site and existing_site["deploy_status"] == "published" and existing_site["public_path"] == destination:
                previous_site = dict(existing_site)
            source_version = inspection.website.version if inspection.website else inspection.info.version
            package_sha256 = inspection.website.sha256 if inspection.website else inspection.info.sha256
            # Only a successfully published WEBSITE has a matching publisher
            # rollback tree. Conference Editor imports are retained/staged but
            # never become a recoverable published version in this workflow.
            previous_snapshot = (
                conference_snapshot(existing_site)
                if existing_site
                and existing_site["source_format"] == "legacy-static"
                and existing_site["deploy_status"] == "published"
                else None
            )
            manifest = versioned_manifest(
                base_manifest,
                source_version=source_version,
                package_sha256=package_sha256,
                previous=previous_snapshot,
            )
            # ``staged`` is the durable pre-publication state. It is committed
            # before remote I/O, then becomes published or failed.
            deploy_status = "staged"
            common_values = (
                title, inspection.website.event if inspection.website else inspection.info.event,
                inspection.info.start_date if inspection.info else inspection.website.start_date,
                inspection.info.end_date if inspection.info else inspection.website.end_date,
                destination_url(base_url, destination), f"/{destination}/", event_id, destination,
                source_version, EVENT_WEBSITE_FORMAT_VERSION, package_sha256,
                json.dumps(manifest, ensure_ascii=False, sort_keys=True), deploy_status,
            )
            if existing_site:
                conn.execute(
                    """UPDATE conference_sites SET title=?,acronym=?,start_date=?,end_date=?,
                           canonical_url=?,deploy_base_path=?,event_id=?,public_path=?,
                           source_format='legacy-static',source_version=?,package_schema_version=?,
                           package_sha256=?,package_manifest_json=?,deploy_status=?,publication_error=NULL,
                           imported_at=CURRENT_TIMESTAMP,
                           published_at=CASE WHEN ?='published' THEN CURRENT_TIMESTAMP ELSE published_at END,
                           updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (*common_values, deploy_status, int(existing_site["id"])),
                )
            else:
                conn.execute(
                    """INSERT INTO conference_sites(
                       slug,title,acronym,start_date,end_date,canonical_url,deploy_base_path,
                       event_id,public_path,source_format,source_version,package_schema_version,
                       package_sha256,package_manifest_json,deploy_status,imported_at,published_at)
                       VALUES(?,?,?,?,?,?,?,?,?,'legacy-static',?,?,?,?,?,CURRENT_TIMESTAMP,
                              CASE WHEN ?='published' THEN CURRENT_TIMESTAMP ELSE NULL END)""",
                    (slug, *common_values, deploy_status),
                )
            site_row = conn.execute(
                "SELECT id,slug FROM conference_sites WHERE public_path=?", (destination,)
            ).fetchone()
            site_id = int(site_row["id"])
            if publish_website:
                _store_source_package(
                    website_path, Path(conferences_root), str(site_row["slug"]), inspection.website.sha256
                )
        conn.commit()
        committed = True
        summary["metadata"] = (("UPDATE" if metadata_mode == "update" else "ENRICH") if original is not None else "CREATE") if import_metadata else "skipped"
        summary["metadata_mode"] = metadata_mode if import_metadata else None
        summary["forthcoming"] = forthcoming if import_metadata else None
        if publish_website:
            assert stage is not None and site_id is not None
            try:
                publisher.publish(stage, destination, replace=replace, keep_rollback=keep_rollback)
            except Exception as exc:
                safe_error = str(exc) if isinstance(exc, PublicationError) else f"Publication failed ({type(exc).__name__})."
                if previous_site and isinstance(exc, PublicationError) and exc.unchanged:
                    # Keep the last successful package and its rollback manifest.
                    # INFO is a separate operation and was already committed.
                    columns = [key for key in previous_site if key not in {"id", "updated_at", "publication_error"}]
                    conn.execute(
                        "UPDATE conference_sites SET " + ",".join(f"{key}=?" for key in columns)
                        + ",publication_error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (*[previous_site[key] for key in columns],
                         ("Latest attempt failed; last published website retained. " + safe_error)[:500], site_id),
                    )
                else:
                    conn.execute(
                        "UPDATE conference_sites SET deploy_status='failed',publication_error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (safe_error[:500], site_id),
                    )
                conn.commit()
                raise PublicationError(safe_error) from None
            conn.execute(
                """UPDATE conference_sites SET deploy_status='published',publication_error=NULL,
                   published_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (site_id,),
            )
            conn.commit()
            summary["website"] = "published"
            summary["url"] = destination_url(base_url, destination)
        return summary
    except Exception:
        if not committed:
            conn.rollback()
            asset_session.rollback()
        raise
    finally:
        if stage and stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
