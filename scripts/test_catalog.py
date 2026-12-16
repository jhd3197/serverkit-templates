"""Registry contract tests. Set SERVERKIT_CORE_TEMPLATES_DIR for panel parity."""

import json
import os
import unittest
from pathlib import Path

import jsonschema
import yaml

from generate_index import ROOT, TEMPLATES_DIR, build_index, check_revisions

CORE = os.environ.get("SERVERKIT_CORE_TEMPLATES_DIR")
SHARED_ENGINES = {"influxdb", "mariadb", "meilisearch", "mongodb", "mysql", "redis"}


def load(path):
    return yaml.safe_load(path.read_bytes())


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = json.loads((ROOT / "schema/index.schema.json").read_bytes())
        jsonschema.Draft202012Validator.check_schema(schema)
        cls.validator = jsonschema.Draft202012Validator(schema)
        cls.catalog = build_index()
        cls.entries = {e["id"]: e for e in cls.catalog["templates"]}

    def test_registry_schema(self):
        self.validator.validate(self.catalog)
        self.assertTrue(SHARED_ENGINES <= self.entries.keys())
        for tid, entry in self.entries.items():
            with self.subTest(template=tid):
                doc = load(TEMPLATES_DIR / f"{tid}.yaml")
                self.assertEqual(entry["kind"], "compose" if "compose" in doc else "repo")
                self.assertEqual(entry["revision"], doc.get("revision", 1))
                if one_shots := doc.get("one_shot_services"):
                    self.assertIsInstance(one_shots, list)
                    self.assertLess(set(one_shots), set(doc["compose"]["services"]))
                if endpoint := doc.get("endpoint"):
                    service = doc["compose"]["services"][endpoint["service"]]
                    self.assertIn(endpoint["protocol"], ("http", "https", "tcp"))
                    self.assertIn(endpoint["port_var"], [v["name"] for v in doc["variables"]])
                    self.assertIn("${" + endpoint["port_var"] + "}", str(service["ports"]))
                if tid in SHARED_ENGINES:
                    self.assertIn("engine", entry)
                    self.assertIn("1.0", entry["manual_upgrade_from"])
                versions = entry.get("manual_upgrade_from", [])
                self.assertNotIn(entry["version"], versions)

    def test_recipe_revision_must_advance(self):
        old = {"templates": [{"id": "app", "sha256": "before"}]}
        after = {"id": "app", "revision": 1, "sha256": "after"}
        current = {"templates": [after]}
        self.assertTrue(check_revisions(old, current))
        after["revision"] = 2
        self.assertEqual(check_revisions(old, current), [])
        self.assertEqual(check_revisions(current, current), [])

    def test_additive_schema(self):
        template = {"id": "old"}
        old = {"schema_version": 1, "name": "registry", "templates": [template]}
        self.validator.validate(old)
        self.validator.validate(dict(old, schema_version="1.0", generated_at="2026-12-16T00:00:00"))
        for bad in ({"installable": False}, {"revision": True}, {"kind": "x"},
                    {"engine": {}}, {"manual_upgrade_from": [1.0]}):
            with self.subTest(bad=bad):
                self.assertFalse(self.validator.is_valid(dict(old, templates=[dict(template, **bad)])))

    def test_paused_stacks(self):
        for tid in ("minio", "posthog"):
            self.assertIs(self.entries[tid]["installable"], False)
            self.assertTrue(self.entries[tid]["unavailable_reason"].strip())

    @unittest.skipUnless(CORE, "Set SERVERKIT_CORE_TEMPLATES_DIR for panel parity")
    def test_core_contract(self):
        core = Path(CORE)
        self.validator.validate(json.loads((core / "index.json").read_bytes()))
        self.assertTrue(SHARED_ENGINES <= {p.stem for p in core.glob("*.yaml")})
        for source in sorted(core.glob("*.yaml")):
            if source.stem not in self.entries:
                continue
            with self.subTest(template=source.stem):
                bundled = load(source)
                remote = load(TEMPLATES_DIR / source.name)
                if bundled.get("requirements"):
                    self.assertEqual(remote.get("requirements"), bundled["requirements"])
                if "engine" in bundled or "engine" in remote:
                    # Identity, generated credentials, bind addresses and volumes
                    # must survive sync. An index-only check misses dropped engines.
                    for field in ("engine", "variables", "compose", "ports", "version"):
                        self.assertEqual(remote.get(field), bundled.get(field), field)


if __name__ == "__main__":
    unittest.main()
