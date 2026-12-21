# Releasing

There is no build and no release artifact. Panels read `index.json` and
`templates/*.yaml` **straight from the default branch**, so *merging to `main`
is publishing*. A bad merge reaches every connected panel on its next catalog
load.

## Checklist

Publish the compatible ServerKit panel **before** publishing the catalog.
Confirm that supported panels honor engine identity, `manual_upgrade_from`
and `installable: false`. Older clients may ignore those fields. Keep
incompatible definitions off a feed consumed by such clients until they
can upgrade or the release is isolated on a separate compatible feed.

Run these from the checkout. Set `SERVERKIT_CORE_TEMPLATES_DIR` to the
panel's `backend/templates` directory to include the cross-catalog tests.

```bash
python3 -m pip install pyyaml jsonschema
python3 scripts/generate_index.py
python3 scripts/generate_readme.py
python3 scripts/validate.py
python3 scripts/generate_index.py --check --base origin/main
python3 -m unittest discover -s scripts -p 'test_*.py'
python3 scripts/compose_check.py
git diff --check
```

On a disposable host, run `python3 scripts/compose_check.py --ids <id>
--manifests --up 1` and read the summary. A skip leaves startup unverified.
Test host integrations, large stacks and external dependencies on isolated
runners with their prerequisites. Check supported architectures and record
the resolved image digests with the release evidence. A manifest lookup
does not establish that the app boots or that a migration works.

CI verifies generated files, index hashes, schema compatibility, shared
engines, resource requirements, WordPress runtime parity and Compose
rendering. The nightly workflow checks manifests, including paused images,
and starts eligible stacks. Changed revisions run first, followed by one
retry for each failed probe, then the least recently tested stacks. The
history records attempt and successful verification times, recipe revisions
and available image digests and architectures. A scheduled run reports the status of each probe, including
paused stacks. Review any skipped probes before declaring a release ready.

## Catalog contract

Keep the application `version` independent from the recipe `revision`.
The first revision defaults to 1. Every changed YAML file must advance its
revision, including changes to ports, resource estimates or image pins.
`kind` distinguishes `repo` and `compose` cards. Published indexes use
integer schema version 1. The schema also accepts the older panel exporter
with `"1.0"` and `generated_at`. Preserve each YAML file's exact bytes when
publishing. Existing templates have mixed line endings.

Use `endpoint` with `service`, `protocol`, `port_var`, `path` and `timeout`
when a web endpoint needs an explicit choice. Name initialization jobs in
`one_shot_services`. A long-running service exiting with code 0 fails the
smoke test. Local HTTPS probes use the declared scheme, accept a disposable
self-signed certificate and inspect the response without following redirects.
A successful web probe requires a 2xx status or a standard redirect.
The runner uses the recipe's timeout (1 to 900 seconds) or 180 seconds
when absent. It records elapsed web readiness time after Compose starts.
Chroma additionally requires a positive nanosecond heartbeat. The Documenso
health route can succeed with a signing certificate warning. Verify a real
signature and email delivery separately before using it for documents.

## Deployment and recovery gates

Retain each installation's original Compose file, companion files, image
digests, persisted configuration and protected backups. Rehearse restore
on disposable copies. Validate login, reads, writes, storage and reconnects
before cutover. Keep the original stopped and intact until the owner accepts
the result. Restoring an old Compose file cannot undo a changed data format.

| Definition | Required checks before updating existing installs |
|---|---|
| InfluxDB, MariaDB, Meilisearch, MongoDB, MySQL, Redis | Version 1.0 was a standalone app recipe. Record the actual running version, bindings, credential names, volumes and consumers. Restore into an isolated compatible engine and verify data and clients. Never mount a MongoDB 8 volume on 7 or infer the engine version from `1.0`. |
| Jenkins 2.426 | Rehearse the [Jenkins LTS upgrades](https://www.jenkins.io/doc/upgrade-guide/) on a copied home. Check Java 21, plugins, ownership, agents and builds. The new controller runs as the image user without a host Docker socket. |
| Snipe-IT 1.0 | Follow the [upstream Docker guidance](https://snipe-it.readme.io/docs/docker). Preserve the encryption key and a matched copy of the database and uploads. Map the legacy `/config` data into the upstream `/var/lib/snipeit` layout on a copy. Verify encrypted fields, attachments and login at the configured public URL. |
| Authentik, BookStack, GitLab Runner, Mattermost, Outline, WG-Easy, n8n, Home Assistant | Rehearse each application's supported intermediate versions, immutable keys, worker or client compatibility and a restore. The listed legacy versions require a manual migration. |
| MinIO and PostHog | New installs are paused. Preserve running services and original images. Restore the database, object data and metadata together. Before re-enabling installs, verify anonymous image access on each supported platform, startup, write/read, restart and recovery. PostHog additionally needs a review of its full dependency set. |
| AdGuard Home | Check the setup wizard and test both TCP and UDP DNS on an isolated host. CI allocates a high test port. Production still defaults to port 53, which must be available. |
| Authelia 4.39 | Earlier renders could drop the named volume when mounting the configuration file. Preserve the existing /config contents, including user records and SQLite data, and compare the generated configuration with operator changes. Test a copy in the new named volume, verify login and restart persistence before switching traffic. |

Keep unsupported major upgrades in a separate review. This includes moving
the MySQL services in Joomla, Kimai and Monica, PostgreSQL in Rallly, and
the coordinated data stores in PostHog. Confirm the application's supported
database releases and any intermediate upgrade requirements on restored
copies. A newer tag by itself cannot authorize an in-place storage change.

## Caching

Panels fetch this repo over the network on catalog load. If it is proxied
through `serverkit.ai`, that proxy caches with a TTL and serves the last-good
copy when upstream fails — so a merge can take a few minutes to appear
everywhere. Raw `raw.githubusercontent.com` URLs have their own CDN caching with
similar delay. Neither is instant; do not treat a merge as immediately live.

## Rollback

Restore the previous YAML in a new change, advance its recipe revision and
regenerate the index and README. A catalog rollback changes future installs.
Recover an existing deployment from its verified release and data backups.

## Breaking the contract

`index.json`'s shape is fixed by the panel's
`TemplateService.fetch_remote_templates()` / `get_template()`, which build
`<repo_url>/index.json` and `<repo_url>/templates/<id>.yaml`. Older panels will
keep reading this branch forever, so:

- **Additive only.** New optional fields are fine; unknown fields are ignored.
- Renaming or removing a field, or changing `schema_version`, strands every
  panel that has not upgraded. Ship a parallel path instead.
