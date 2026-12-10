from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import zipfile
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

from mifp_app.services.assets import resolve_db_asset_path
from mifp_app.services.event_import import (
    apply_import,
    detect_package,
    destination_url,
    inspect_packages,
    inspect_website,
    normalize_destination,
)
from mifp_app.services.event_site_publisher import LocalEventSitePublisher, PublicationError
from mifp_app.config import Config


def _website(*, root: str = "PLMCN-2027", yaml_text: str | None = None,
             extra: dict[str, bytes] | None = None, version: str = "0.4.2") -> bytes:
    yaml_text = yaml_text or """\
template:
  version: {version}
site:
  title: PLMCN 2027
  short_name: PLMCN-2027
  base_url: https://events.mifp.eu/PLMCN-2027/
conference:
  full_name: PLMCN 2027
  acronym: PLMCN
  start_date: '2027-09-20'
  end_date: '2027-09-24'
"""
    yaml_text = yaml_text.format(version=version)
    prefix = f"{root}/" if root else ""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{prefix}index.html", "<!doctype html><title>PLMCN</title>")
        archive.writestr(f"{prefix}conference.yaml", yaml_text)
        archive.writestr(f"{prefix}conference.version.json", json.dumps({"version": version}))
        archive.writestr(f"{prefix}regform/index.php", "<?php echo 'ok';")
        for name, payload in (extra or {}).items():
            archive.writestr(name, payload)
    return output.getvalue()


def _info(*, slug: str = "plmcn-2027", uid: str = "event_plmcn_2027",
          start: str = "2027-09-20", asset: bool = True,
          bad_hash: bool = False, omit_asset: bool = False) -> bytes:
    asset_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><path d="M0 0h1v1z"/></svg>'
    assets = [{
        "path": "image/logo.svg", "role": "logo", "kind": "image",
        "storage_status": "packaged",
    }] if asset else []
    record = {
        "type": "event",
        "data": {
            "uid": uid, "slug": slug, "title": "PLMCN 2027",
            "start_date": start, "end_date": "2027-09-24",
            "review_status": "review", "event_type": "conference",
            "remote_url": "https://events.mifp.eu/PLMCN-2027/",
        },
        "links": [{"url": "https://events.mifp.eu/PLMCN-2027/", "role": "primary", "is_primary": True}],
        "assets": assets,
    }
    records = (json.dumps(record, separators=(",", ":")) + "\n").encode()
    files = []
    if asset:
        files.append({
            "archive_path": "assets/image/logo.svg", "size": len(asset_bytes),
            "sha256": "0" * 64 if bad_hash else hashlib.sha256(asset_bytes).hexdigest(),
        })
    manifest = {
        "format": "mifp-content", "format_version": 1, "scope": "all",
        "records": 1, "counts": {"event": 1},
        "records_sha256": hashlib.sha256(records).hexdigest(), "files": files,
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("records.jsonl", records)
        if asset and not omit_asset:
            archive.writestr("assets/image/logo.svg", asset_bytes)
    return output.getvalue()


def test_invalid_open_zip_is_closed_when_member_validation_fails(tmp_path, monkeypatch):
    class UnsafeArchive:
        closed = False

        def infolist(self):
            return [zipfile.ZipInfo("../escape")]

        def close(self):
            self.closed = True

    archive = UnsafeArchive()
    monkeypatch.setattr(
        "mifp_app.services.event_import.zipfile.ZipFile", lambda _path: archive
    )

    with pytest.raises(ValueError, match="Unsafe ZIP member"):
        detect_package(tmp_path / "unsafe.zip")

    assert archive.closed is True


@pytest.fixture
def app(tmp_path: Path):
    os.environ.update({
        "TESTING": "1", "DATABASE_PATH": str(tmp_path / "mifp.db"),
        "ASSETS_DIR": str(tmp_path / "assets"), "EXPORT_DIR": str(tmp_path / "exports"),
        "CONFERENCES_DIR": str(tmp_path / "conferences"), "EVENTS_LOCAL_ROOT": str(tmp_path / "events"),
        "TMPDIR": str(tmp_path / "tmp"), "LOG_DIR": str(tmp_path / "logs"),
        "EVENTS_PUBLISH_BACKEND": "local",
        "EVENTS_PUBLIC_BASE_URL": "https://events.vpsbox.home.arpa",
        "SECRET_KEY": "event-import-test-secret",
        "LOG_ACCESS_ENABLED": "0",
    })
    from mifp_app import create_app
    from mifp_app.db.manage import init_database

    app = create_app()
    app.config.update(
        TESTING=True, WTF_CSRF_ENABLED=False, DATABASE_PATH=tmp_path / "mifp.db",
        ASSETS_DIR=tmp_path / "assets", EXPORT_DIR=tmp_path / "exports",
        CONFERENCES_DIR=tmp_path / "conferences", EVENTS_LOCAL_ROOT=tmp_path / "events",
        TMP_DIR=tmp_path / "tmp", LOG_DIR=tmp_path / "logs",
        EVENTS_PUBLISH_BACKEND="local",
        EVENTS_PUBLIC_BASE_URL="https://events.vpsbox.home.arpa", ADMIN_USERNAME="admin",
        ADMIN_PASSWORD_HASH=generate_password_hash("secret123"),
    )
    for key in ("ASSETS_DIR", "EXPORT_DIR", "CONFERENCES_DIR", "EVENTS_LOCAL_ROOT", "TMP_DIR", "LOG_DIR"):
        Path(app.config[key]).mkdir(parents=True, exist_ok=True)
    init_database(Path(app.config["DATABASE_PATH"]))
    return app


@pytest.fixture
def client(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin_logged_in"] = True
        session["admin_username"] = "admin"
        session["_csrf_token"] = "event-import-csrf"
    return client


def _conn(app):
    conn = sqlite3.connect(app.config["DATABASE_PATH"])
    conn.row_factory = sqlite3.Row
    return conn


def test_plmcn_reference_packages_validate_and_combined_import(app, client):
    response = client.post(
        "/dashboard/conferences/import/validate",
        data={
            # Intentionally swapped: role detection must use content.
            "website_package": (io.BytesIO(_info()), "PLMCN-2027_INFO.zip"),
            "info_package": (io.BytesIO(_website()), "PLMCN-2027_WEBSITE.zip"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "SHA-256 verified" in body
    assert "PHP files detected: 1" in body
    assert "events.vpsbox.home.arpa/PLMCN-2027/" in body
    assert "Add this Event to the homepage Forthcoming section?" in body
    token = body.split('name="token" value="', 1)[1].split('"', 1)[0]

    imported = client.post(
        "/dashboard/conferences/import/apply",
        data={
            "token": token, "destination": "PLMCN-2027",
            "existing_mode": "reject", "keep_rollback": "1",
            "forthcoming": "1", "accept_warnings": "1",
        },
    )
    assert imported.status_code == 302
    assert (Path(app.config["EVENTS_LOCAL_ROOT"]) / "PLMCN-2027/index.html").is_file()
    assert not (Path(app.config["EVENTS_LOCAL_ROOT"]) / "OTHER/index.html").exists()
    with _conn(app) as conn:
        event = conn.execute("SELECT * FROM events WHERE uid='event_plmcn_2027'").fetchone()
        assert event is not None
        assert event["is_featured"] == 1
        assert event["review_status"] == "published"
        site = conn.execute("SELECT * FROM conference_sites").fetchone()
        assert site["public_path"] == "PLMCN-2027"
        assert json.loads(site["package_manifest_json"])["php_execution"] == "unknown"
        # INFO supplied an explicit URL, so publication must not overwrite it.
        assert event["remote_url"] == "https://events.mifp.eu/PLMCN-2027/"
        retained = Path(app.config["CONFERENCES_DIR"]) / site["slug"] / "packages" / f"{site['package_sha256']}.zip"
        assert retained.is_file()
        assert hashlib.sha256(retained.read_bytes()).hexdigest() == site["package_sha256"]
    events_page = client.get("/dashboard/events")
    assert events_page.status_code == 200
    assert "PLMCN 2027" in events_page.get_data(as_text=True)
    public_events = client.get("/events")
    assert public_events.status_code == 200
    assert "PLMCN 2027" in public_events.get_data(as_text=True)
    home = client.get("/")
    assert home.status_code == 200
    assert "PLMCN 2027" in home.get_data(as_text=True)
    # Portable INFO packages may use legacy package paths such as image/logo.svg.
    # Normal import intentionally stores local assets using the existing
    # content-addressed naming convention. Verify the DB-tracked path, the
    # physical file, and the dashboard URL instead of assuming the ZIP name is
    # retained verbatim.
    with _conn(app) as conn:
        asset = conn.execute(
            """SELECT a.path FROM assets a
               JOIN asset_links al ON al.asset_id=a.id
               WHERE al.entity_type='event' AND al.entity_id=?
               ORDER BY al.id LIMIT 1""",
            (event["id"],),
        ).fetchone()
    assert asset is not None
    asset_file = resolve_db_asset_path(Path(app.config["ASSETS_DIR"]), asset["path"])
    assert asset_file.is_file()
    asset_preview_path = asset_file.relative_to(Path(app.config["ASSETS_DIR"]).resolve()).as_posix()
    dashboard_asset_url = f"/dashboard/assets/{asset_preview_path}"
    dashboard_events_body = events_page.get_data(as_text=True)
    assert dashboard_asset_url in dashboard_events_body
    assert client.get(dashboard_asset_url).status_code == 200

    conference_page = client.get("/dashboard/conferences").get_data(as_text=True)
    assert "Website published" in conference_page
    assert "Open" in conference_page
    assert "1 PHP file" in conference_page
    assert "PHP execution not verified" in conference_page
    assert "PHP 1 / disabled" not in conference_page
    assert "hosted separately from the MIFP VPS" not in conference_page
    previous_backend = app.config["EVENTS_PUBLISH_BACKEND"]
    app.config["EVENTS_PUBLISH_BACKEND"] = "local-vps"
    vps_page = client.get("/dashboard/conferences").get_data(as_text=True)
    assert "Caddy on the same VPS" in vps_page
    assert "Local development publisher" not in vps_page
    assert "1 PHP file" in vps_page
    app.config["EVENTS_PUBLISH_BACKEND"] = previous_backend
    assert "sudo mifpctl events-php-enable PLMCN-2027/regform" in conference_page
    assert "Import WEBSITE / INFO" in conference_page

    # Same UID/slug updates instead of duplicating; existing path needs replace.
    response = client.post(
        "/dashboard/conferences/import/validate",
        data={"website_package": (io.BytesIO(_website(version="0.5.0")), "web.zip"), "info_package": (io.BytesIO(_info()), "info.zip")},
        content_type="multipart/form-data",
    )
    token = response.get_data(as_text=True).split('name="token" value="', 1)[1].split('"', 1)[0]
    client.post("/dashboard/conferences/import/apply", data={
        "token": token, "destination": "PLMCN-2027",
        "existing_mode": "replace", "keep_rollback": "1",
        "forthcoming": "0", "accept_warnings": "1",
    })
    with _conn(app) as conn:
        row = conn.execute("SELECT * FROM events WHERE uid='event_plmcn_2027'").fetchone()
        assert row is not None
        assert row["is_featured"] == 0
        site = conn.execute("SELECT * FROM conference_sites WHERE public_path='PLMCN-2027'").fetchone()
        assert site["source_version"] == "0.5.0"
        assert site["package_schema_version"] == 1
        versioning = json.loads(site["package_manifest_json"])["versioning"]
        assert versioning["current"]["label"] == "0.5.0"
        assert versioning["previous"]["label"] == "0.4.2"

    conference_page = client.get("/dashboard/conferences").get_data(as_text=True)
    assert "current <strong>0.5.0</strong>" in conference_page
    assert "Restore 0.4.2" in conference_page

    restored = client.post("/dashboard/conferences/1/restore-previous")
    assert restored.status_code == 302
    with _conn(app) as conn:
        site = conn.execute("SELECT * FROM conference_sites WHERE public_path='PLMCN-2027'").fetchone()
        assert site["source_version"] == "0.4.2"
        versioning = json.loads(site["package_manifest_json"])["versioning"]
        assert versioning["previous"]["label"] == "0.5.0"


def test_website_publish_does_not_treat_staged_editor_source_as_published_rollback(app, client):
    with _conn(app) as conn:
        conn.execute(
            """INSERT INTO conference_sites(
                   slug,title,public_path,source_format,deploy_status,package_sha256,
                   package_manifest_json)
               VALUES('plmcn-2027','Editor source','PLMCN-2027','conference-editor',
                      'staged',?, '{}')""",
            ("a" * 64,),
        )
        conn.commit()

    validated = client.post(
        "/dashboard/conferences/import/validate",
        data={"website_package": (io.BytesIO(_website()), "PLMCN-2027_WEBSITE.zip")},
        content_type="multipart/form-data",
    )
    token = validated.get_data(as_text=True).split('name="token" value="', 1)[1].split('"', 1)[0]
    published = client.post(
        "/dashboard/conferences/import/apply",
        data={
            "token": token,
            "destination": "PLMCN-2027",
            "existing_mode": "replace",
            "keep_rollback": "1",
            "accept_warnings": "1",
        },
    )

    assert published.status_code == 302
    with _conn(app) as conn:
        site = conn.execute(
            "SELECT * FROM conference_sites WHERE public_path='PLMCN-2027'"
        ).fetchone()
    assert site["source_format"] == "legacy-static"
    assert site["deploy_status"] == "published"
    assert "previous" not in json.loads(site["package_manifest_json"])["versioning"]


def test_republish_all_recovers_from_retained_packages_and_continues_after_failure(app, client):
    validated = client.post(
        "/dashboard/conferences/import/validate",
        data={"website_package": (io.BytesIO(_website()), "PLMCN-2027_WEBSITE.zip")},
        content_type="multipart/form-data",
    )
    token = validated.get_data(as_text=True).split('name="token" value="', 1)[1].split('"', 1)[0]
    imported = client.post(
        "/dashboard/conferences/import/apply",
        data={
            "token": token,
            "destination": "PLMCN-2027",
            "existing_mode": "reject",
            "keep_rollback": "1",
            "accept_warnings": "1",
        },
    )
    assert imported.status_code == 302
    published_root = Path(app.config["EVENTS_LOCAL_ROOT"])
    with _conn(app) as conn:
        retained = conn.execute(
            "SELECT slug,package_sha256 FROM conference_sites WHERE public_path='PLMCN-2027'"
        ).fetchone()
        conn.execute(
            """INSERT INTO conference_sites(
                   slug,title,public_path,source_format,deploy_status,package_sha256)
               VALUES('missing-source','Missing source','Missing-Source',
                      'legacy-static','published',NULL)"""
        )
        conn.commit()
    retained_zip = (
        Path(app.config["CONFERENCES_DIR"])
        / retained["slug"]
        / "packages"
        / f"{retained['package_sha256']}.zip"
    )
    assert retained_zip.is_file()
    shutil.rmtree(published_root / "PLMCN-2027")

    result = app.test_cli_runner().invoke(args=["events-republish-all"])

    assert result.exit_code == 1
    assert "OK PLMCN-2027: published" in result.output
    assert "FAILED Missing-Source: Retained WEBSITE package checksum is invalid." in result.output
    assert "1 succeeded, 1 failed, 2 total" in result.output
    assert (published_root / "PLMCN-2027/index.html").is_file()
    assert retained_zip.is_file()
    with _conn(app) as conn:
        recovered = conn.execute(
            "SELECT deploy_status,publication_error FROM conference_sites WHERE public_path='PLMCN-2027'"
        ).fetchone()
        failed = conn.execute(
            "SELECT deploy_status,publication_error FROM conference_sites WHERE public_path='Missing-Source'"
        ).fetchone()
    assert tuple(recovered) == ("published", None)
    assert failed["deploy_status"] == "failed"
    assert "checksum is invalid" in failed["publication_error"]


@pytest.mark.parametrize("payload,message", [
    (lambda: _info(bad_hash=True), "integrity"),
    (lambda: _info(omit_asset=True), "missing"),
])
def test_info_integrity_errors_are_rejected(app, tmp_path, payload, message):
    path = tmp_path / "info.zip"
    path.write_bytes(payload())
    with _conn(app) as conn, pytest.raises(ValueError, match=message):
        inspect_packages(conn, None, path)


@pytest.mark.parametrize("extra,match", [
    ({"../escape": b"x"}, "Unsafe ZIP member"),
    ({"PLMCN-2027/.env": b"SECRET=x"}, "prohibited"),
    ({"PLMCN-2027/regform/registrations/person.csv": b"private"}, "registration"),
])
def test_website_rejects_unsafe_and_private_paths(tmp_path, extra, match):
    path = tmp_path / "web.zip"
    path.write_bytes(_website(extra=extra))
    with pytest.raises(ValueError, match=match):
        inspect_website(path, path.name)


def test_website_rejects_symlink_and_malformed_yaml(tmp_path):
    link_zip = tmp_path / "link.zip"
    with zipfile.ZipFile(link_zip, "w") as archive:
        archive.writestr("PLMCN-2027/index.html", "ok")
        archive.writestr("PLMCN-2027/conference.yaml", "site: {}")
        link = zipfile.ZipInfo("PLMCN-2027/link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "target")
    with pytest.raises(ValueError, match="link or special"):
        inspect_website(link_zip, link_zip.name)

    malformed = tmp_path / "bad-yaml.zip"
    malformed.write_bytes(_website(yaml_text="site: ["))
    with pytest.raises(ValueError, match="not valid"):
        inspect_website(malformed, malformed.name)


def test_website_accepts_files_at_archive_root(tmp_path):
    path = tmp_path / "root-layout.zip"
    path.write_bytes(_website(root=""))
    package = inspect_website(path, path.name)
    assert package.root == ""
    assert package.slug == "PLMCN-2027"


def test_cross_mismatch_destination_and_configured_domains(app, tmp_path):
    website = tmp_path / "web.zip"
    info = tmp_path / "info.zip"
    website.write_bytes(_website())
    info.write_bytes(_info(slug="other-2027", start="2027-09-21"))
    with _conn(app) as conn:
        inspection = inspect_packages(conn, website, info)
    assert any(check.level == "ERROR" for check in inspection.checks)
    with pytest.raises(ValueError):
        normalize_destination("../outside")
    assert destination_url("events.mifp.eu", "PLMCN-2027") == "https://events.mifp.eu/PLMCN-2027/"
    assert destination_url("events.vpsbox.home.arpa", "PLMCN-2027") == "https://events.vpsbox.home.arpa/PLMCN-2027/"


def test_website_limits_detect_oversize_and_compression_bomb(tmp_path, monkeypatch):
    archive = tmp_path / "large.zip"
    archive.write_bytes(_website(extra={"PLMCN-2027/assets/repeated.txt": b"x" * 32_000}))
    monkeypatch.setattr(Config, "EVENT_IMPORT_MAX_UNPACKED_BYTES", 1_000)
    with pytest.raises(ValueError, match="expands beyond"):
        inspect_website(archive, archive.name)

    monkeypatch.setattr(Config, "EVENT_IMPORT_MAX_UNPACKED_BYTES", 100_000)
    monkeypatch.setattr(Config, "EVENT_IMPORT_MAX_COMPRESSION_RATIO", 2)
    with pytest.raises(ValueError, match="compression ratio"):
        inspect_website(archive, archive.name)


def test_existing_destination_rejected_without_replace(app, tmp_path):
    website = tmp_path / "web.zip"
    info = tmp_path / "info.zip"
    website.write_bytes(_website())
    info.write_bytes(_info(asset=False))
    destination = Path(app.config["EVENTS_LOCAL_ROOT"]) / "PLMCN-2027"
    destination.mkdir()
    (destination / "old.txt").write_text("old")
    with _conn(app) as conn:
        inspection = inspect_packages(conn, website, info, assets_dir=app.config["ASSETS_DIR"])
        with pytest.raises(PublicationError, match="already exists"):
            apply_import(
                conn, inspection, website, info,
                publisher=LocalEventSitePublisher(app.config["EVENTS_LOCAL_ROOT"]),
                conferences_root=app.config["CONFERENCES_DIR"],
                assets_dir=app.config["ASSETS_DIR"], destination="PLMCN-2027",
                publish_website=True, import_metadata=True, replace=False,
                keep_rollback=True, public_base_url="https://events.vpsbox.home.arpa",
            )
    assert (destination / "old.txt").read_text() == "old"


def test_atomic_replace_rolls_back_and_preserves_siblings(app, tmp_path):
    website = tmp_path / "web.zip"
    info = tmp_path / "info.zip"
    website.write_bytes(_website())
    info.write_bytes(_info(asset=False))
    root = Path(app.config["EVENTS_LOCAL_ROOT"])
    (root / "PLMCN-2027").mkdir()
    (root / "PLMCN-2027/old.txt").write_text("old")
    (root / "OTHER").mkdir()
    (root / "OTHER/index.html").write_text("other")
    with _conn(app) as raw:
        inspection = inspect_packages(raw, website, info, assets_dir=app.config["ASSETS_DIR"])

        class FailingCommit:
            def __getattr__(self, name):
                return getattr(raw, name)

            def commit(self):
                raise sqlite3.OperationalError("forced commit failure")

        with pytest.raises(sqlite3.OperationalError, match="forced"):
            apply_import(
                FailingCommit(), inspection, website, info,
                publisher=LocalEventSitePublisher(root),
                conferences_root=app.config["CONFERENCES_DIR"], assets_dir=app.config["ASSETS_DIR"],
                destination="PLMCN-2027", publish_website=True,
                import_metadata=True, replace=True, keep_rollback=True,
                public_base_url="https://events.vpsbox.home.arpa",
            )
    assert (root / "PLMCN-2027/old.txt").read_text() == "old"
    assert (root / "OTHER/index.html").read_text() == "other"
    with _conn(app) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_website_allows_registration_guard_scaffold_but_not_runtime_data(tmp_path):
    safe = {
        "PLMCN-2027/regform/registrations/.gitignore": b"registrations.csv\n.secret.php\n",
        "PLMCN-2027/regform/registrations/.htaccess": (
            b"# deny direct access\n<IfModule mod_rewrite.c>\n"
            b"RewriteEngine On\nRewriteRule ^ - [F,L]\n</IfModule>\n"
        ),
        "PLMCN-2027/regform/registrations/index.php": (
            b"<?php\nhttp_response_code(404);\nexit;\n"
        ),
    }
    path = tmp_path / "safe-scaffold.zip"
    path.write_bytes(_website(extra=safe))
    package = inspect_website(path, path.name)
    assert package.root == "PLMCN-2027"

    bad = tmp_path / "runtime-data.zip"
    bad.write_bytes(_website(extra={
        "PLMCN-2027/regform/registrations/registrations.csv": b"name,email\nA,a@example.test\n"
    }))
    with pytest.raises(ValueError, match="private registration data"):
        inspect_website(bad, bad.name)


def test_info_only_creates_event_without_publishing_files_and_asks_forthcoming(app, client):
    response = client.post(
        "/dashboard/conferences/import/validate",
        data={"info_package": (io.BytesIO(_info()), "PLMCN-2027_INFO.zip")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "No website files in this import" in body
    assert "Add this Event to the homepage Forthcoming section?" in body
    assert 'name="publish_website"' not in body
    assert 'name="import_metadata"' not in body
    token = body.split('name="token" value="', 1)[1].split('"', 1)[0]

    imported = client.post(
        "/dashboard/conferences/import/apply",
        data={"token": token, "destination": "plmcn-2027", "forthcoming": "1"},
    )
    assert imported.status_code == 302
    assert imported.headers["Location"].endswith("/dashboard/events")
    assert not (Path(app.config["EVENTS_LOCAL_ROOT"]) / "plmcn-2027").exists()
    with _conn(app) as conn:
        event = conn.execute("SELECT * FROM events WHERE uid='event_plmcn_2027'").fetchone()
        assert event is not None
        assert event["is_featured"] == 1
        assert event["review_status"] == "published"
        assert conn.execute("SELECT COUNT(*) FROM conference_sites").fetchone()[0] == 0
    dashboard_events = client.get("/dashboard/events")
    assert dashboard_events.status_code == 200
    assert "PLMCN 2027" in dashboard_events.get_data(as_text=True)
    assert "PLMCN 2027" in client.get("/events").get_data(as_text=True)
    assert "PLMCN 2027" in client.get("/").get_data(as_text=True)


def test_info_import_requires_explicit_forthcoming_choice(app, client):
    response = client.post(
        "/dashboard/conferences/import/validate",
        data={"info_package": (io.BytesIO(_info()), "PLMCN-2027_INFO.zip")},
        content_type="multipart/form-data",
    )
    token = response.get_data(as_text=True).split('name="token" value="', 1)[1].split('"', 1)[0]
    imported = client.post(
        "/dashboard/conferences/import/apply",
        data={"token": token, "destination": "plmcn-2027"},
    )
    assert imported.status_code == 302
    with _conn(app) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_website_only_import_is_visible_in_conference_sites(app, client):
    response = client.post(
        "/dashboard/conferences/import/validate",
        data={"website_package": (io.BytesIO(_website()), "PLMCN-2027_WEBSITE.zip")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    token = body.split('name="token" value="', 1)[1].split('"', 1)[0]
    imported = client.post(
        "/dashboard/conferences/import/apply",
        data={
            "token": token, "destination": "PLMCN-2027",
            "existing_mode": "reject", "keep_rollback": "1", "accept_warnings": "1",
        },
    )
    assert imported.status_code == 302
    with _conn(app) as conn:
        site = conn.execute("SELECT * FROM conference_sites WHERE public_path='PLMCN-2027'").fetchone()
        assert site is not None
        assert site["event_id"] is None
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    page = client.get("/dashboard/conferences").get_data(as_text=True)
    assert "Website published" in page
    assert "Not linked" in page


def test_event_import_route_enables_maintenance_during_apply_and_restores_after(app, client, monkeypatch):
    response = client.post(
        "/dashboard/conferences/import/validate",
        data={"info_package": (io.BytesIO(_info()), "PLMCN-2027_INFO.zip")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    token = body.split('name="token" value="', 1)[1].split('"', 1)[0]

    import mifp_app.routes.dashboard_event_import as route_module

    original_apply_import = route_module.apply_import
    observed: list[str] = []

    def guarded_apply_import(*args, **kwargs):
        with sqlite3.connect(app.config["DATABASE_PATH"]) as conn:
            enabled = conn.execute(
                "SELECT value FROM settings WHERE key='maintenance_enabled'"
            ).fetchone()
            count = conn.execute(
                "SELECT value FROM settings WHERE key='maintenance_operation_count'"
            ).fetchone()
        observed.append(enabled[0] if enabled else "0")
        assert count is not None and int(count[0]) >= 1
        assert app.test_client().get("/").status_code == 503
        return original_apply_import(*args, **kwargs)

    monkeypatch.setattr(route_module, "apply_import", guarded_apply_import)

    imported = client.post(
        "/dashboard/conferences/import/apply",
        data={
            "token": token,
            "destination": "plmcn-2027",
            "forthcoming": "0",
            "accept_warnings": "1",
        },
        follow_redirects=False,
    )
    assert imported.status_code == 302
    assert observed == ["1"]
    assert app.test_client().get("/").status_code == 200
    with sqlite3.connect(app.config["DATABASE_PATH"]) as conn:
        assert conn.execute(
            "SELECT value FROM settings WHERE key='maintenance_enabled'"
        ).fetchone()[0] == "0"
        assert conn.execute(
            "SELECT 1 FROM settings WHERE key='maintenance_operation_count'"
        ).fetchone() is None


def test_import_cannot_replace_php_with_existing_host_approval(app, tmp_path):
    website = tmp_path / "web.zip"
    website.write_bytes(_website())
    root = Path(app.config["EVENTS_LOCAL_ROOT"])
    regform = root / "PLMCN-2027/regform"
    regform.mkdir(parents=True)
    (regform / "index.php").write_text("<?php echo 'approved old version';")
    policy = tmp_path / "policy"
    policy.mkdir()
    (policy / "lock").touch()
    (policy / "protected-paths").write_text("PLMCN-2027/regform\n")
    publisher = LocalEventSitePublisher(root, backend="local-vps", policy_root=policy)
    with _conn(app) as conn:
        inspection = inspect_packages(conn, website, None, assets_dir=app.config["ASSETS_DIR"])
        with pytest.raises(PublicationError, match="events-php-disable"):
            apply_import(conn, inspection, website, None, publisher=publisher,
                         conferences_root=app.config["CONFERENCES_DIR"], assets_dir=app.config["ASSETS_DIR"],
                         destination="PLMCN-2027", publish_website=True, import_metadata=False,
                         replace=True, keep_rollback=True, public_base_url="https://events.test")
        site = conn.execute("SELECT deploy_status, publication_error FROM conference_sites").fetchone()
        assert site["deploy_status"] == "failed"
        assert "events-php-disable" in site["publication_error"]
    assert (regform / "index.php").read_text() == "<?php echo 'approved old version';"
    assert (policy / "protected-paths").read_text() == "PLMCN-2027/regform\n"


@pytest.mark.parametrize('failure', ['reject', 'copy', 'switch'])
def test_failed_attempt_preserves_last_successful_package_and_rollback(app, tmp_path, monkeypatch, failure):
    website = tmp_path/'web.zip'
    publisher = LocalEventSitePublisher(Path(app.config['EVENTS_LOCAL_ROOT']))
    with _conn(app) as conn:
        def publish(version, replace):
            website.write_bytes(_website(version=version))
            inspection = inspect_packages(conn, website, None, assets_dir=app.config['ASSETS_DIR'])
            return apply_import(conn, inspection, website, None, publisher=publisher,
                                conferences_root=app.config['CONFERENCES_DIR'], assets_dir=app.config['ASSETS_DIR'],
                                destination='PLMCN-2027', publish_website=True, import_metadata=False,
                                replace=replace, keep_rollback=True, public_base_url='https://events.test')
        publish('1.0.0', False)
        publish('1.0.1', True)
        before = dict(conn.execute('SELECT * FROM conference_sites').fetchone())
        if failure == 'copy':
            def fail(*args, **kwargs):
                raise OSError('synthetic private detail')
            monkeypatch.setattr('mifp_app.services.event_site_publisher.shutil.copytree', fail)
        if failure == 'switch':
            rename = Path.rename
            def fail(path, target):
                if '.stage-' in path.name:
                    raise OSError('synthetic private detail')
                return rename(path, target)
            monkeypatch.setattr(Path, 'rename', fail)
        with pytest.raises(PublicationError):
            publish('1.0.2', failure != 'reject')
        after = dict(conn.execute('SELECT * FROM conference_sites').fetchone())
        for key in before.keys() - {'publication_error', 'updated_at'}:
            assert before[key] == after[key], key
        assert 'last published website retained' in after['publication_error']
        assert 'synthetic private detail' not in after['publication_error']
        assert publisher.destination_exists('PLMCN-2027') is True
        assert (publisher.root/'PLMCN-2027/conference.version.json').read_text().find('1.0.1') >= 0
        assert (publisher.root/'.PLMCN-2027.rollback/conference.version.json').read_text().find('1.0.0') >= 0


def test_wizard_detects_host_only_destination(app, client):
    root = Path(app.config['EVENTS_LOCAL_ROOT'])/'PLMCN-2027'
    root.mkdir(parents=True)
    (root/'index.html').write_text('existing public website')
    response = client.post('/dashboard/conferences/import/validate', data={
        'website_package': (io.BytesIO(_website()), 'website.zip'),
    }, content_type='multipart/form-data')
    assert response.status_code == 200
    assert 'data-existing-destinations=\'["PLMCN-2027"]\'' in response.text
    assert 'Deleting a dashboard entry does not delete' in response.text
    assert 'Atomic replace/update' in response.text
    assert (root/'index.html').read_text() == 'existing public website'


# Synthetic relocation fixtures: no production conference identifiers or data.
def _relocation_info(*, data=None, covers=1, invalid_cover=False, cover_metadata=None):
    record = {
        "type": "event",
        "data": {
            "uid": "event_example_2099", "slug": "example-2099", "title": "Example conference",
            "location": "New venue, New city", "description": "Updated conference description.",
            "start_date": "2099-06-10", "end_date": "2099-06-14",
            "date_text": "10–14 June 2099", "date_precision": "range",
            "remote_url": "https://conference.example/new/", "event_type": "conference",
        } if data is None else data,
        "assets": [{"path": f"image/new-{i}.svg", "role": "cover", "kind": "image",
                    "is_primary": True, "sort_order": 1} for i in range(covers)],
    }
    if cover_metadata:
        record["assets"][0].update(cover_metadata)
    records = (json.dumps(record) + "\n").encode()
    files = {
        "assets/" + record["assets"][i]["path"].removeprefix("assets/"): (b"not an image" if invalid_cover else
            f'<svg xmlns="http://www.w3.org/2000/svg"><title>New cover {i}</title></svg>'.encode())
        for i in range(covers)
    }
    manifest = {
        "format": "mifp-content", "format_version": 1, "scope": "events", "records": 1,
        "counts": {"event": 1}, "records_sha256": hashlib.sha256(records).hexdigest(),
        "files": [{"archive_path": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
                  for name, content in files.items()],
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("records.jsonl", records)
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()


@pytest.fixture
def relocation(app, monkeypatch):
    from mifp_app.services.assets import store_asset

    monkeypatch.setattr(Config, "ASSETS_DIR", Path(app.config["ASSETS_DIR"]))
    with _conn(app) as conn:
        other = conn.execute(
            "INSERT INTO events(uid,slug,title,review_status) VALUES('other','other','Other event','published')"
        ).lastrowid
        event = conn.execute(
            """INSERT INTO events(uid,slug,title,location,description,start_date,end_date,date_text,
               date_precision,remote_url,event_type,series_key,parent_event_id,sort_order,review_status,is_featured)
               VALUES('event_example_2099','example-2099','Example conference','Old venue, Old city',
               'Original conference description.','2099-05-01','2099-05-03','1–3 May 2099','range',
               'https://conference.example/old/','conference','manual-series',?,17,'published',1)""", (other,)
        ).lastrowid
        ids = {}
        for role in ("cover", "gallery", "logo", "document"):
            path = Path(app.config["TMP_DIR"]) / f"old-{role}.svg"
            path.write_text(f'<svg xmlns="http://www.w3.org/2000/svg"><title>{role}</title></svg>')
            asset = store_asset(conn, path, app.config["ASSETS_DIR"], kind="image", commit=False)
            ids[role] = asset
            conn.execute(
                "INSERT INTO asset_links(asset_id,entity_type,entity_id,role,is_primary,sort_order) VALUES(?,'event',?,?,1,1)",
                (asset, event, role),
            )
        conn.execute(
            "INSERT INTO asset_links(asset_id,entity_type,entity_id,role,is_primary) VALUES(?,'event',?,'cover',1)",
            (ids["cover"], other),
        )
        conn.commit()
    return event, other, ids


def _validate_relocation(client, bundle=None, website=None):
    files = {"info_package": (io.BytesIO(bundle or _relocation_info()), "example_INFO.zip")}
    if website:
        files["website_package"] = (io.BytesIO(website), "example_WEBSITE.zip")
    response = client.post("/dashboard/conferences/import/validate", data=files, content_type="multipart/form-data")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    return body.split('name="token" value="', 1)[1].split('"', 1)[0], body


def _apply_relocation(client, token, **extra):
    return client.post("/dashboard/conferences/import/apply", data={
        "token": token, "destination": "example-2099", "forthcoming": "1", **extra,
    })


def test_event_authoritative_relocation_is_scoped_idempotent_and_public(app, client, relocation):
    event, other, ids = relocation
    with _conn(app) as conn:
        old_asset = dict(conn.execute("SELECT * FROM assets WHERE id=?", (ids["cover"],)).fetchone())
        original_other = dict(conn.execute("SELECT * FROM events WHERE id=?", (other,)).fetchone())
        original_unrelated = [tuple(row) for row in conn.execute(
            "SELECT * FROM asset_links WHERE entity_id=? AND role<>'cover' ORDER BY id", (event,)
        )]
    for _ in range(2):
        token, preview = _validate_relocation(client)
        assert "Enrich existing event (default)" in preview
        assert "Update existing event" in preview
        assert "&lt;built-in" not in preview
        if _ == 0:
            assert 'data-metadata-preview-mode="update" hidden>Apply</span>' in preview
        if _ == 0:
            assert "Old venue, Old city" in preview and "New venue, New city" in preview
        else:
            assert "No changed editable metadata." in preview
        assert _apply_relocation(client, token, metadata_mode="update").status_code == 302
    with _conn(app) as conn:
        row = dict(conn.execute("SELECT * FROM events WHERE id=?", (event,)).fetchone())
        assert (row["id"], row["uid"], row["slug"]) == (event, "event_example_2099", "example-2099")
        assert row["location"] == "New venue, New city"
        assert row["description"] == "Updated conference description."
        assert (row["start_date"], row["end_date"], row["date_text"], row["date_precision"]) == (
            "2099-06-10", "2099-06-14", "10–14 June 2099", "range")
        assert row["remote_url"] == "https://conference.example/new/"
        assert (row["series_key"], row["parent_event_id"], row["sort_order"]) == ("manual-series", other, 17)
        cover = conn.execute(
            "SELECT a.*,al.is_primary FROM asset_links al JOIN assets a ON a.id=al.asset_id "
            "WHERE al.entity_type='event' AND al.entity_id=? AND al.role='cover'", (event,)
        ).fetchall()
        assert len(cover) == 1 and cover[0]["is_primary"] == 1
        assert cover[0]["id"] != ids["cover"]
        assert conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM import_records WHERE entity_id=?", (event,)).fetchone()[0] == 2
        assert dict(conn.execute("SELECT * FROM assets WHERE id=?", (ids["cover"],)).fetchone()) == old_asset
        assert resolve_db_asset_path(app.config["ASSETS_DIR"], old_asset["path"]).is_file()
        assert dict(conn.execute("SELECT * FROM events WHERE id=?", (other,)).fetchone()) == original_other
        assert conn.execute("SELECT asset_id FROM asset_links WHERE entity_id=?", (other,)).fetchone()[0] == ids["cover"]
        assert [tuple(r) for r in conn.execute(
            "SELECT * FROM asset_links WHERE entity_id=? AND role<>'cover' ORDER BY id", (event,)
        )] == original_unrelated
        cover_filename = Path(cover[0]["path"]).name
    for url in ("/", "/events", "/events/example-2099"):
        page = client.get(url).get_data(as_text=True)
        assert "New venue, New city" in page
        assert cover_filename in page
        assert "Old venue, Old city" not in page
    assert "Updated conference description." in client.get("/events/example-2099").text


def test_event_enrichment_remains_default_and_preserves_conflicts(app, client, relocation):
    event, _, ids = relocation
    token, preview = _validate_relocation(client)
    assert "ENRICH" in preview and "Preserve current" in preview
    _apply_relocation(client, token, existing_mode="replace")  # Website option cannot authorize metadata replacement.
    with _conn(app) as conn:
        row = conn.execute("SELECT * FROM events WHERE id=?", (event,)).fetchone()
        assert row["location"] == "Old venue, Old city"
        assert row["description"] == "Original conference description."
        assert conn.execute("SELECT COUNT(*) FROM asset_links WHERE entity_id=? AND role='cover'", (event,)).fetchone()[0] == 2
        primary = conn.execute("SELECT asset_id FROM asset_links WHERE entity_id=? AND role='cover' AND is_primary=1", (event,)).fetchone()[0]
        assert primary == ids["cover"]


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_authoritative_omitted_and_empty_values_and_absent_cover_preserve_data(app, client, relocation, empty):
    event, _, ids = relocation
    data = {"uid": "event_example_2099", "slug": "example-2099", "title": "New conference title",
            "location": empty, "description": empty, "remote_url": empty, "end_date": empty}
    token, _ = _validate_relocation(client, _relocation_info(data=data, covers=0))
    _apply_relocation(client, token, metadata_mode="update", forthcoming="0")
    with _conn(app) as conn:
        row = conn.execute("SELECT * FROM events WHERE id=?", (event,)).fetchone()
        assert row["title"] == "New conference title"
        assert row["location"] == "Old venue, Old city"
        assert row["description"] == "Original conference description."
        assert row["remote_url"] == "https://conference.example/old/"
        assert row["end_date"] == "2099-05-03"
        assert row["start_date"] == "2099-05-01"
        assert row["is_featured"] == 0 and row["review_status"] == "published"
        assert conn.execute("SELECT asset_id FROM asset_links WHERE entity_id=? AND role='cover'", (event,)).fetchone()[0] == ids["cover"]


@pytest.mark.parametrize("stage", ["preview", "apply"])
def test_event_conflicting_uid_slug_is_rejected_without_writes(app, client, relocation, stage):
    event, other, _ = relocation
    if stage == "apply":
        token, _ = _validate_relocation(client)
    with _conn(app) as conn:
        conn.execute("UPDATE events SET slug='moved-alias' WHERE id=?", (event,))
        conn.execute("UPDATE events SET slug='example-2099' WHERE id=?", (other,))
        conn.commit()
        before = [tuple(r) for r in conn.execute("SELECT * FROM events ORDER BY id")]
    if stage == "preview":
        response = client.post("/dashboard/conferences/import/validate", data={
            "info_package": (io.BytesIO(_relocation_info()), "example.zip")}, content_type="multipart/form-data")
    else:
        response = _apply_relocation(client, token, metadata_mode="update")
    assert response.status_code == 302
    with _conn(app) as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM events ORDER BY id")] == before
        assert conn.execute("SELECT COUNT(*) FROM import_runs").fetchone()[0] == 0


@pytest.mark.parametrize("identity", ["uid", "slug", "inferred", "wrong-uid"])
def test_authoritative_matching_preserves_identity_and_refuses_inferred_matches(app, client, relocation, identity):
    from mifp_app.services.importers import _import_identity

    event, _, _ = relocation
    data = {"uid": "event_example_2099", "slug": "example-2099", "title": "Updated conference",
            "location": "New city"}
    with _conn(app) as conn:
        if identity == "uid":
            data["slug"] = "new-alias"
        elif identity == "slug":
            conn.execute("UPDATE events SET uid=NULL WHERE id=?", (event,))
        elif identity == "wrong-uid":
            data["uid"] = "different_uid"
        else:
            data.update(uid="unmatched", slug="unmatched")
            # Provenance provides a shared enrichment match, but no overwrite authority.
            conn.execute("INSERT INTO import_runs(id,name,source_kind,status) VALUES(99,'old','jsonl-v2','completed')")
            conn.execute("INSERT INTO import_records(import_run_id,entity_type,entity_id,content_hash) VALUES(99,'event',?,?)", (
                event, _import_identity(data)[1]))
        conn.commit()
        original = dict(conn.execute("SELECT * FROM events WHERE id=?", (event,)).fetchone())
    bundle = _relocation_info(data=data, covers=0)
    if identity == "wrong-uid":
        response = client.post("/dashboard/conferences/import/validate", data={
            "info_package": (io.BytesIO(bundle), "example.zip")}, content_type="multipart/form-data")
        assert response.status_code == 302
    else:
        token, preview = _validate_relocation(client, bundle)
        if identity == "inferred":
            assert 'value="update" disabled' in preview
        _apply_relocation(client, token, metadata_mode="update")
    with _conn(app) as conn:
        row = dict(conn.execute("SELECT * FROM events WHERE id=?", (event,)).fetchone())
        assert (row["id"], row["uid"], row["slug"]) == (original["id"], original["uid"], original["slug"])
        assert row["location"] == ("New city" if identity in {"uid", "slug"} else original["location"])


@pytest.mark.parametrize("failure", ["ambiguous-cover", "invalid-cover", "persistence", "dates"])
def test_authoritative_update_rolls_back_metadata_assets_and_provenance(app, client, relocation, monkeypatch, failure):
    event, _, _ = relocation
    import mifp_app.services.event_import as service
    bundle = _relocation_info(covers=2 if failure == "ambiguous-cover" else 1, invalid_cover=failure == "invalid-cover")
    if failure == "dates":
        bundle = _relocation_info(data={"uid": "event_example_2099", "slug": "example-2099", "title": "Changed",
                                         "start_date": "2099-06-01"}, covers=0)
    token, preview = _validate_relocation(client, bundle)
    if failure in {"ambiguous-cover", "dates"}:
        assert 'value="update" disabled' in preview
    if failure == "persistence":
        original_apply = service._apply_authoritative_event
        def fail(*args, **kwargs):
            original_apply(*args, **kwargs)
            raise sqlite3.OperationalError("synthetic persistence failure")
        monkeypatch.setattr(service, "_apply_authoritative_event", fail)
    with _conn(app) as conn:
        before = {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
                  for table in ("events", "assets", "asset_links", "import_runs", "import_records")}
    files = {path.relative_to(app.config["ASSETS_DIR"]): path.read_bytes()
             for path in Path(app.config["ASSETS_DIR"]).rglob("*") if path.is_file()}
    _apply_relocation(client, token, metadata_mode="update")
    with _conn(app) as conn:
        assert {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")] for table in before} == before
    assert {path.relative_to(app.config["ASSETS_DIR"]): path.read_bytes()
            for path in Path(app.config["ASSETS_DIR"]).rglob("*") if path.is_file()} == files


def test_event_changed_after_preview_requires_revalidation(app, client, relocation):
    event, _, _ = relocation
    token, _ = _validate_relocation(client)
    with _conn(app) as conn:
        conn.execute("UPDATE events SET location='Concurrent edit' WHERE id=?", (event,))
        conn.commit()
    _apply_relocation(client, token, metadata_mode="update")
    with _conn(app) as conn:
        assert conn.execute("SELECT location FROM events WHERE id=?", (event,)).fetchone()[0] == "Concurrent edit"
        assert conn.execute("SELECT COUNT(*) FROM import_runs").fetchone()[0] == 0


@pytest.mark.parametrize("mode,website_mode", [("enrich", "replace"), ("update", "reject")])
def test_website_and_metadata_replacement_are_independent(app, client, relocation, mode, website_mode):
    event, _, _ = relocation
    website = _website(root="example-2099", yaml_text="""\
template:
  version: 1.0.0
site:
  title: Example conference
conference:
  full_name: Example conference
  acronym: Example
  start_date: '2099-06-10'
  end_date: '2099-06-14'
""")
    if website_mode == "replace":
        destination = Path(app.config["EVENTS_LOCAL_ROOT"]) / "example-2099"
        destination.mkdir()
        (destination / "index.html").write_text("Previous website")
    token, _ = _validate_relocation(client, website=website)
    response = _apply_relocation(client, token, metadata_mode=mode, existing_mode=website_mode, accept_warnings="1")
    assert response.headers["Location"].endswith("/dashboard/conferences")
    with _conn(app) as conn:
        location = conn.execute("SELECT location FROM events WHERE id=?", (event,)).fetchone()[0]
        assert location == ("New venue, New city" if mode == "update" else "Old venue, Old city")
    assert (Path(app.config["EVENTS_LOCAL_ROOT"]) / "example-2099/index.html").is_file()


def test_authoritative_preserves_unrelated_metadata_even_when_package_supplies_it(app, client, relocation):
    event, other, _ = relocation
    data = {"uid": "event_example_2099", "slug": "example-2099", "title": "Updated conference",
            "series_key": "incoming-series", "sort_order": 99, "parent_event_id": None,
            "speakers": ["Incoming speaker"]}
    token, _ = _validate_relocation(client, _relocation_info(data=data, covers=0))
    _apply_relocation(client, token, metadata_mode="update")
    with _conn(app) as conn:
        row = conn.execute("SELECT * FROM events WHERE id=?", (event,)).fetchone()
        assert row["title"] == "Updated conference"
        assert (row["series_key"], row["sort_order"], row["parent_event_id"], row["speakers_json"]) == ("manual-series", 17, other, "[]")


def test_authoritative_cover_uses_packaged_bytes_even_when_asset_identity_is_reused(app, client, relocation):
    event, other, ids = relocation
    with _conn(app) as conn:
        conn.execute("UPDATE assets SET uid='stable-cover',source_url='https://conference.example/cover.svg' WHERE id=?", (ids["cover"],))
        conn.commit()
        original = dict(conn.execute("SELECT * FROM assets WHERE id=?", (ids["cover"],)).fetchone())
    bundle = _relocation_info(cover_metadata={
        "uid": "stable-cover", "path": original["path"], "url": original["source_url"],
        "checksum": hashlib.sha256(b'<svg xmlns="http://www.w3.org/2000/svg"><title>New cover 0</title></svg>').hexdigest(),
    })
    for _ in range(2):
        token, _ = _validate_relocation(client, bundle)
        _apply_relocation(client, token, metadata_mode="update")
    with _conn(app) as conn:
        selected = conn.execute("SELECT asset_id FROM asset_links WHERE entity_type='event' AND entity_id=? AND role='cover'", (event,)).fetchall()
        assert len(selected) == 1 and selected[0][0] != ids["cover"]
        assert conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 5
        assert dict(conn.execute("SELECT * FROM assets WHERE id=?", (ids["cover"],)).fetchone()) == original
        assert conn.execute("SELECT asset_id FROM asset_links WHERE entity_id=?", (other,)).fetchone()[0] == ids["cover"]
    assert b'<title>cover</title>' in resolve_db_asset_path(app.config["ASSETS_DIR"], original["path"]).read_bytes()
    with _conn(app) as conn:
        incoming_path = conn.execute("SELECT path FROM assets WHERE id=?", (selected[0][0],)).fetchone()[0]
    filename = incoming_path.removeprefix("assets/")
    assert filename in client.get("/events/example-2099").text
    assert "New cover 0" in client.get("/media/" + filename).text


@pytest.mark.parametrize("supplied_url", [None, "https://events.vpsbox.home.arpa/custom/"])
def test_authoritative_url_is_independent_of_website_destination(app, client, relocation, supplied_url):
    event, _, _ = relocation
    previous_url = "https://events.vpsbox.home.arpa/original/"
    with _conn(app) as conn:
        conn.execute("UPDATE events SET remote_url=? WHERE id=?", (previous_url, event))
        conn.commit()
    data = {"uid": "event_example_2099", "slug": "example-2099", "title": "Example conference"}
    if supplied_url is not None:
        data["remote_url"] = supplied_url
    website = _website(root="example-2099", yaml_text="""\
template:
  version: 1.0.0
site:
  title: Example conference
conference:
  full_name: Example conference
  acronym: Example
""")
    token, _ = _validate_relocation(client, _relocation_info(data=data, covers=0), website=website)
    response = _apply_relocation(client, token, metadata_mode="update", existing_mode="reject", accept_warnings="1")
    assert response.headers["Location"].endswith("/dashboard/conferences")
    with _conn(app) as conn:
        assert conn.execute("SELECT remote_url FROM events WHERE id=?", (event,)).fetchone()[0] == (supplied_url or previous_url)
