#!/usr/bin/env python3
"""Regenerate index.json from templates/*.yaml.

    python3 scripts/generate_index.py            # write index.json
    python3 scripts/generate_index.py --check    # exit 1 if index.json is stale

The output shape is fixed by the panel, not by this script: ServerKit's
``TemplateService.fetch_remote_templates()`` fetches ``<repo_url>/index.json``
and reads ``index["templates"]``, then resolves each template on demand from
``<repo_url>/templates/<id>.yaml``. That is the entire contract — a template
repo is just those files on any static host.

Requires PyYAML (``pip install pyyaml``). scripts/validate.py is dependency-free
so contributors can check a PR without installing anything; only regenerating
needs to parse the YAML.
"""
import argparse
import hashlib
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - contributor ergonomics
    sys.exit("PyYAML is required to regenerate the index: pip install pyyaml")

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT / "templates"
INDEX = ROOT / "index.json"

SCHEMA_VERSION = 1
REPO_NAME = "serverkit-official"

# Fields copied verbatim from each template into its index entry. The panel
# renders the catalog straight from the index and only downloads the full YAML
# when someone opens or installs a template, so everything the card needs must
# be here — but nothing more, to keep the index small.
CARD_FIELDS = ("name", "version", "description", "icon", "categories", "featured",
               "installable", "unavailable_reason", "manual_upgrade_from")


def engine_metadata(doc: dict) -> dict:
    """Match TemplateService.engine_metadata. The panel independently checks this in CI."""
    engine = doc["engine"]
    if not isinstance(engine, dict):
        raise ValueError(f"{doc['id']}: invalid engine definition")
    versions = engine.get("versions")
    if not isinstance(versions, list) or not versions:
        versions = [doc["version"]] if doc.get("version") else []
    return {
        "family": engine.get("family"),
        "protocol": engine.get("protocol") or "none",
        "default_port": engine.get("default_port"),
        "admin_user": engine.get("admin_user"),
        "admin_password_var": engine.get("admin_password_var"),
        "database_var": engine.get("database_var"),
        "port_var": engine.get("port_var") or "PORT",
        "bind_var": engine.get("bind_var") or "BIND_ADDRESS",
        "unit": engine.get("unit"),
        "client": engine.get("client"),
        "data_path": engine.get("data_path"),
        "supports_extensions": engine.get("extensions") is True,
        "versions": [str(v) for v in versions],
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_index() -> dict:
    entries = []
    for path in sorted(TEMPLATES_DIR.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        template_id = doc.get("id")
        if not template_id:
            sys.exit(f"{path.name}: template has no 'id'")
        if template_id != path.stem:
            sys.exit(f"{path.name}: id {template_id!r} does not match the filename")

        entry = {"id": template_id}
        for field in CARD_FIELDS:
            value = doc.get(field)
            if value is not None:
                entry[field] = value

        # Older YAML has an implicit first recipe revision.
        entry["kind"] = doc.get("kind", "compose")
        entry["revision"] = doc.get("revision", 1)
        if "engine" in doc:
            entry["engine"] = engine_metadata(doc)

        # Hash the exact bytes the panel downloads.
        entry["sha256"] = _sha256(path)
        entries.append(entry)

    return {
        "name": REPO_NAME,
        "schema_version": SCHEMA_VERSION,
        "updated": date.today().isoformat(),
        "count": len(entries),
        "templates": entries,
    }


def _comparable(index: dict) -> str:
    """Index minus the date stamp, so --check does not fail merely because a
    day passed without any template changing."""
    return json.dumps({k: v for k, v in index.items() if k != "updated"}, sort_keys=True)


def check_revisions(previous: dict, current: dict) -> list[str]:
    """Prevent a republished recipe from borrowing its predecessor's revision."""
    old = {entry["id"]: entry for entry in previous["templates"]}
    failures = []
    for entry in current["templates"]:
        prior = old.get(entry["id"])
        if prior:
            minimum = prior.get("revision", 1) + int(prior.get("sha256") != entry["sha256"])
            if entry["revision"] < minimum:
                failures.append(f"{entry['id']} requires revision >= {minimum}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="verify index.json matches templates/ without writing")
    parser.add_argument("--base", help="also compare revisions with this git ref when checking")
    args = parser.parse_args()

    fresh = build_index()

    if args.check:
        if not INDEX.exists():
            print("index.json is missing — run: python3 scripts/generate_index.py")
            return 1
        current = json.loads(INDEX.read_text(encoding="utf-8"))
        if _comparable(current) != _comparable(fresh):
            print("index.json is stale — run: python3 scripts/generate_index.py")
            return 1
        if args.base:
            old = json.loads(subprocess.check_output(
                ["git", "show", f"{args.base}:index.json"], cwd=ROOT))
            failures = check_revisions(old, fresh)
            if failures:
                print("\n".join(failures))
                return 1
        print(f"index.json is up to date ({fresh['count']} templates)")
        return 0

    INDEX.write_text(json.dumps(fresh, indent=2) + "\n", encoding="utf-8", newline="\r\n")
    print(f"wrote {INDEX.relative_to(ROOT)} ({fresh['count']} templates)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
