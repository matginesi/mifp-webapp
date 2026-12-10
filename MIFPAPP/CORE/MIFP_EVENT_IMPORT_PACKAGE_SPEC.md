# MIFP event import package specification

This is the operator and producer contract for **Dashboard → Conference sites → Import conference site**. The dashboard validates every package again immediately before import. An error blocks the operation; a warning requires explicit acknowledgement.

WEBSITE and INFO are independent operations:

- `*_WEBSITE.zip` publishes validated conference files through the configured `EventSitePublisher`; it does **not** create an Event record.
- `*_INFO.zip` creates or updates the canonical MIFP Event; it does **not** publish conference files.
- Either package may be imported alone, or both may be supplied in one wizard run.

## 1. Package names

Use `<EVENT>_WEBSITE.zip` and `<EVENT>_INFO.zip`, for example `PLMCN-2027_WEBSITE.zip` and `PLMCN-2027_INFO.zip`. Names help operators, but the importer detects package roles from their contents. WEBSITE-only and INFO-only imports are both valid.

## 2. WEBSITE structure

The archive must contain exactly one safe top-level event directory:

```text
PLMCN-2027/
├── index.html
├── conference.yaml
├── conference.version.json       # optional
├── assets/…                       # optional
├── data/…                         # optional
└── regform/*.php                  # optional; execution managed by host
```

`conference.yaml` and one static root `index.html` or `index.htm` are
required. Other public static files are optional. The root is the default public path. When INFO is supplied in the same run, the importer cross-checks the root and event identity, but WEBSITE remains the sole source of filesystem publication.

## 3. INFO structure (`mifp-content` v1)

INFO uses the existing MIFP portability format; there is no event-specific
replacement format:

```text
manifest.json
records.jsonl
assets/…                           # when declared
```

`manifest.json` must declare `format: "mifp-content"`, `format_version: 1`,
and either `scope: "events"` or `scope: "all"`. The latter is accepted for
Conference Editor/MIFP exports only because this importer still requires
`records.jsonl` to contain exactly one `event` record.

## 4. Required and optional metadata

The event record requires a stable `data.uid`, lowercase hyphenated `data.slug`,
and the normal required event fields of the MIFP portability contract. Dates,
description, `remote_url`, links, assets, editor metadata, and structured people
use that existing contract. UID and slug must be reused on updates.

## 5. Manifest integrity

`records_sha256` must be the lowercase SHA-256 of the exact `records.jsonl`
bytes. Record counts, type counts, scope, and all declared asset entries must
match archive contents. Undeclared asset files are rejected.

## 6. `records.jsonl`

Use UTF-8 JSON Lines, one object per line. This import accepts one line whose
`type` is `event`. Unknown fields, malformed JSON, invalid dates/enums, and a
missing stable identity are errors. Existing MIFP import validation remains the
authoritative field contract.

## 7. Assets and SHA-256

Every packaged asset must appear below `assets/`, be declared in the manifest,
exist at the declared path, have the declared byte size, and match its SHA-256.
Conference Editor may mark an embedded record asset with `storage_status: "packaged"`;
the importer treats that as a transport state and normalizes it to local storage
after the asset is installed.
Missing, unexpected, or mismatched assets are errors.

## 8. `conference.yaml`

`conference.yaml` is the intentionally public runtime configuration consumed by
the Conference Editor website in the browser. The events virtual host serves
this exact canonical filename while continuing to deny other YAML configuration
files such as `regform/settings.yaml`.


The file must be UTF-8 YAML containing a mapping and be at most 2 MiB. Producers
should include `site.title`, `site.short_name`, `site.base_url`, and
`conference.full_name`, `conference.acronym`, `conference.start_date`, and
`conference.end_date`. If present, `conference.version.json` must be valid UTF-8
JSON containing an object; its `version` is shown by the dashboard.

## 9. URL and path rules

The public host always comes from `EVENTS_PUBLIC_BASE_URL`; a package cannot choose a
deployment backend. A destination is a relative path of at most four
segments. Each segment starts with an ASCII letter/digit and then uses only
letters, digits, `.`, `_`, `~`, or `-`. Absolute paths, drive paths, empty and
dot segments, and traversal are rejected. The canonical preview is
`<EVENTS_PUBLIC_BASE_URL>/<path>/`.

An INFO `remote_url` for `events.mifp.eu` is metadata, not an instruction to
bypass the configured environment host. Thus the same package works on a
`.home.arpa` pseudo-VPS.

## 10. PHP and `regform/`

PHP source may be packaged, but publication never enables execution. With the
Phase-1 `local-vps` backend, Caddy denies every PHP-like file except lowercase
`.php` below an explicitly approved `<public_path>/regform` prefix. After code
review, an operator may run:

```bash
sudo mifpctl events-php-enable PLMCN-2027/regform
```

Private submissions must live in `/srv/mifp-events-private/registrations`,
never in WEBSITE. Persistent uploads use the sibling private `uploads/` tree;
sessions/tmp are also outside the public root.
Runtime registration records under `regform/registrations/` are rejected. The
validator permits only a tiny public guard scaffold used by Conference Editor
(`.gitignore`, deny-only `.htaccess`, a 404-only `index.php`, and empty
`.gitkeep`/`.keep` placeholders). CSV/DB/proof/submission files and arbitrary
PHP below that directory remain hard errors.

The host owns the allow-list. Enabling validates an existing non-symlink
regform, generates a candidate Caddy include, validates it, and reloads Caddy
before committing the approval. PHTML/PHAR and PHP outside the approved prefix
remain denied. Remote mode delegates runtime support to the remote host and
does not use VPS Caddy/PHP-FPM.

Approved directory entry URLs (`/<public_path>/regform/`) are rewritten only
to that module's `index.php`; the bare directory URL receives a 308 redirect
with its query preserved. Direct `.php` URLs remain restricted to the approved
prefix, with `try_files {path} =404` so missing scripts never fall back to a
site-root front controller. Private path/dotfile checks run before any rewrite.
After revocation, both directory and direct PHP entry URLs are inaccessible.

The VPS pool retains `upload_max_filesize=10M` and `post_max_size=12M`.
Packages must not promise a larger upload. PLMCN-2027 clamps its displayed and
validated limit to its configured cap, PHP's file cap, and PHP's POST cap minus
one MiB for multipart overhead. Oversized POST requests receive an explicit
size error rather than a misleading expired-session error. The module is
initially closed with `submit_enabled: false` pending confirmation of fees and
conditions. See [the VPS microsite runbook](../../docs/deployment/conference-microsites.md).

The dashboard reports PHP execution as unknown: it cannot inspect the live
host routing or PHP-FPM status. File counts describe the imported package only.

For `local-vps`, publication and retained-version restore are blocked whenever
the destination overlaps an approved PHP prefix, even if the new package is
static or identical. To update an approved site:

```bash
sudo mifpctl events-php-disable PLMCN-2027/regform
# Publish/restore the website through the dashboard, then review the code.
sudo mifpctl events-php-enable PLMCN-2027/regform
```

The host maintains a dedicated `events-publication-policy` directory under
`/opt/mifp`, mounted read-only at `/run/mifp-events-policy`. It contains only a
stable lock and protected publication prefixes; no credentials, private
registration data, or canonical host allow-list are mounted. Host approval
changes and publication hold the same exclusive lock. Prefixes are protected
before Caddy reload and released only after a successful revocation reload.
Failed reloads retain conservative blocks. A missing/unreadable/invalid policy
blocks publication and restore; it is never interpreted as an empty allow-list.

For an existing VPS, refresh the versioned host tools and production Compose
bundle with `refresh-host-tools.sh` before deploying this image. The normal
`mifpctl deploy`/`update` prepares the policy from existing approvals before
starting the container. Recreate the container with the updated Compose mount.
No database migration or PHP reapproval is needed for unchanged sites. After
snapshot recovery, revoke restored approvals before `events-republish-all`,
then review and explicitly reapprove each rebuilt regform.


## 11. Prohibited files

Packages must not contain `.env` files, repositories such as `.git`/`.svn`,
databases or journals, SQL dumps, backups, private keys/certificates, credential
or token files, password files, or private registration/submission data.

## 12. ZIP security

Members must be regular files/directories with relative POSIX paths. Symlinks,
hardlink/special-device encodings, sockets, FIFOs, absolute/drive paths,
traversal, NULs, and duplicate normalized paths are errors. File count,
unpacked size, upload size, and per-entry compression ratio are bounded by the
server configuration. CRC/integrity is checked before extraction.

## 13. Update and replace

“Reject if exists” is the default. “Replace/update atomically” affects only the
selected event directory; it never deletes sibling conference directories.
Existing INFO records offer two independent metadata operations:

- **Enrich existing event** (default): use the shared enrichment importer. Fill
  missing/placeholder fields, preserve populated text and add/reuse asset links.
  Existing title-expansion and primary-link normalization rules still apply.
- **Update existing event**: explicitly replace supplied, non-empty `title`,
  `location`, `description`, `start_date`, `end_date`, `date_text`,
  `date_precision`, `remote_url` and `event_type`. Omitted, null and empty values
  preserve stored data. Identity, relationships, ordering, series metadata and
  other manually managed fields remain unchanged. The existing publication and
  Forthcoming controls still apply; package versions never authorize overwrites.

Preview and apply resolve exact UID first, then an unambiguous exact slug.
Conflicting UID/slug records or a slug owned by a different non-empty UID are
rejected. Only enrichment may fall back to shared provenance/series matching;
these inferred matches cannot authorize replacement. New events use the existing
creation flow. Apply revalidates the package and identity under the write lock.
If the displayed metadata comparison changed, validate the package again.

The review shows current/incoming changed fields and the result for the selected
mode. Update requires at most one incoming image cover. It imports/reuses that
asset, makes it the primary cover and removes superseded `cover` associations
from this event only. Gallery, logo, document and attachment links remain;
underlying old/shared asset records and files are never deleted. No incoming
cover means preserve the current cover. Repeating the same update is idempotent.
Enrichment retains its additive cover behavior, including existing primary
selection rules. Metadata mode never authorizes WEBSITE replacement.

WEBSITE-only imports never create an Event record. INFO-only imports never create
or replace a conference directory.

When INFO is imported, the wizard explicitly asks whether the Event should be featured in the homepage **Forthcoming** section. That operator choice sets `events.is_featured`; the wizard publishes the Event independently of its transport-time review status, and only `published` Events are publicly visible.

## 14. Atomic import and rollback

The server uploads to private staging and validates first. WEBSITE publication delegates the selected conference directory to `EventSitePublisher`; the local backend uses a same-filesystem atomic swap. INFO import runs inside the database transaction and installs only its declared assets. Metadata and asset associations commit together; validation/persistence errors before that commit roll them back and undo newly installed asset files. With both packages, metadata commits before WEBSITE publication. A later publisher failure does not roll back committed Event/INFO metadata; the publisher retains/restores its previous public tree according to the existing backend guarantees. A retained rollback copy is scoped to that conference.

The dashboard records the current WEBSITE package version/hash and one bounded previous package snapshot. When the rollback directory is still available, **Conference sites → Restore previous** atomically swaps the current and previous WEBSITE versions; Event/INFO metadata is not rolled back.

## 15. PLMCN-2027 example

`PLMCN-2027_WEBSITE.zip` has root `PLMCN-2027/` and may be imported by itself to publish the conference site. `PLMCN-2027_INFO.zip` may be imported by itself to create/update the Event and choose whether it appears in Forthcoming. When both are supplied, its INFO record uses slug `plmcn-2027`; this case-only difference is valid. With
`EVENTS_PUBLIC_BASE_URL=https://events.vpsbox.home.arpa`, its preview is
`https://events.vpsbox.home.arpa/PLMCN-2027/`, regardless of an older
`events.mifp.eu` URL stored in INFO.

## 16. Compatibility and versioning

WEBSITE layout is versioned by optional `conference.version.json`; when absent, the dashboard falls back to a short immutable package SHA-256 label. INFO version
support is defined by the shared portability constants (`mifp-content` v1).
Unsupported versions fail closed. Add a new supported version to the shared
parser before producing it; do not silently reinterpret an existing version.

## 17. PASS, WARNING, and ERROR

- **PASS:** structural, integrity, identity, and security checks succeeded.
- **WARNING:** safe but reviewable differences, such as title/URL-path drift or
  PHP source requiring host-side review and approval.
- **ERROR:** unsafe ZIP/path/object, prohibited/private material, bad YAML/JSON,
  integrity failure, missing asset, invalid UID/slug, multiple event records,
  identity/date mismatch, invalid destination, or an existing destination when
  replacement was not explicitly selected.

The executable limits, supported INFO version, and validation behavior live in
`mifp_app.services.event_import`, `data_portability`, and
`portability_contract`; this document describes those validators rather than
defining an independent schema.
