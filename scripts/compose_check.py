#!/usr/bin/env python3
"""Prove a template's compose stack is one Docker will accept, its images
exist, and (nightly, a rotating few) that it actually comes up.

    python3 scripts/compose_check.py                    # every template: render + compose config
    python3 scripts/compose_check.py --changed origin/main   # only templates a PR touched
    python3 scripts/compose_check.py --manifests        # also `docker manifest inspect` every image
    python3 scripts/compose_check.py --up 5             # also start 5 templates (rotates daily)
    python3 scripts/compose_check.py --ids ghost,gitea  # an explicit set

Layers, cheapest first, each one gating the next for a template:

1. render   - substitute every ${VAR} the way the panel's installer does
              (declared defaults, generated placeholders for password/random/
              uuid/port, ${APP_NAME}, ${SERVICE_*} magic). An unresolved token
              fails here; the panel would ship it to Docker verbatim.
2. config   - `docker compose config` on the rendered file. Catches YAML the
              panel's own validator cannot judge: unknown keys, bad port
              syntax, a volume used but never declared, a malformed healthcheck.
3. manifest - `docker manifest inspect <image>` for every image the stack
              references, without pulling. A retagged or deleted upstream image
              is the single most common way a working template silently dies.
              Counts against the registry's anonymous pull rate limit, so PRs
              run it for changed templates only and the nightly sweeps all.
4. up       - `compose up`, wait until every service reports running (or a
              declared one-shot exits 0), verify application readiness, then
              `compose down -v`. Templates that need hardware, host networking
              or elevated privileges are skipped; a CI runner has none of those.

Needs PyYAML and the docker CLI with the compose plugin. Exit 1 on any error.
Writes a Markdown summary to $GITHUB_STEP_SUMMARY when set.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import ssl
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT / "templates"
VAR_PATTERN = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
# Compose keys that mean "this needs the real machine", not a CI runner.
HOST_BOUND_KEYS = ("devices", "privileged", "network_mode", "cap_add", "pid", "ipc")
# Runner memory is ~7 GB; leave room for Docker and the runner itself.
UP_MEMORY_LIMIT_MB = 3072
UP_READY_SECONDS = 180


def sh(args, *, timeout=300, cwd=None, env=None, check=True):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()[-800:] or f"exit {result.returncode}")
    return result


# --------------------------------------------------------------------- render

def placeholder(name: str, var: dict, port_base: list[int]) -> str:
    kind = var.get("type", "string")
    default = var.get("default", "")
    if kind == "port" or (name == "DNS_PORT" and str(default) == "53"):
        # Keep DNS on a high port in CI so the runner's resolver can keep
        # port 53. This does not change the installed template's default.
        port_base[0] += 1
        return str(port_base[0])
    if kind == "password":
        length = int(var.get("length", 32) or 32)
        return ("Ci" + hashlib.sha256(name.encode()).hexdigest())[:max(8, length)]
    if kind == "random":
        length = int(var.get("length", 16) or 16)
        return hashlib.sha256(("r" + name).encode()).hexdigest()[:max(4, length)]
    if kind == "uuid":
        return "00000000-0000-4000-8000-" + hashlib.md5(name.encode()).hexdigest()[:12]
    return str(default) if default not in (None, "") else "ci"


def magic(name: str) -> str | None:
    if name.startswith("SERVICE_PASSWORD_"):
        return "CiMagicPassword" + hashlib.sha256(name.encode()).hexdigest()[:16]
    if name.startswith("SERVICE_USER_"):
        return "ciuser"
    if name.startswith("SERVICE_FQDN_"):
        return "ci.example.test"
    if name.startswith("SERVICE_URL_"):
        return "http://ci.example.test"
    if name.startswith("SERVICE_BASE64_"):
        return base64.b64encode(hashlib.sha256(name.encode()).digest()).decode()
    return None


def apply_files(compose: dict, template: dict, values: dict) -> list[tuple[str, str]]:
    """Mirror the panel: every `files:` entry with an absolute path is written
    beside the compose file and bind-mounted into every service, replacing a
    named volume whose target is that file's directory. Returns the files to
    write as (basename, content)."""
    written, mounts = [], []
    for spec in template.get("files") or []:
        if not isinstance(spec, dict) or not spec.get("path"):
            continue
        content = VAR_PATTERN.sub(lambda m: values.get(m.group(1), m.group(0)), str(spec.get("content", "")))
        name = os.path.basename(spec["path"])
        written.append((name, content))
        if str(spec["path"]).startswith("/"):
            mounts.append((f"./{name}", spec["path"], os.path.dirname(spec["path"]).rstrip("/")))
    if mounts:
        removed = set()
        for service in (compose.get("services") or {}).values():
            if not isinstance(service, dict):
                continue
            kept = []
            for volume in service.get("volumes") or []:
                parts = volume.split(":") if isinstance(volume, str) else []
                if len(parts) >= 2 and any(parts[1].rstrip("/") == d for _, _, d in mounts):
                    removed.add(parts[0])
                    continue
                kept.append(volume)
            kept += [f"{local}:{target}" for local, target, _ in mounts if f"{local}:{target}" not in kept]
            service["volumes"] = kept
        for name in removed:
            (compose.get("volumes") or {}).pop(name, None)
        if "volumes" in compose and not compose["volumes"]:
            del compose["volumes"]
    return written


def render(template: dict, app_name: str, port_base: list[int]) -> tuple[str, dict, list[tuple[str, str]]]:
    """The compose file as the panel would write it, the variables used, and
    the companion files to write next to it."""
    values = {"APP_NAME": app_name}
    raw_vars = template.get("variables") or []
    declared = raw_vars if isinstance(raw_vars, list) else [
        {"name": k, **(v if isinstance(v, dict) else {"default": v})} for k, v in raw_vars.items()]
    for var in declared:
        if isinstance(var, dict) and var.get("name"):
            values[var["name"]] = placeholder(var["name"], var, port_base)
    if template.get("id") == "authelia":
        # A single label like "ci" is rejected as a cookie domain by Authelia.
        values["DOMAIN"] = "ci.example.test"
    compose = json.loads(json.dumps(template["compose"]))  # a private copy to mutate
    unresolved = set()

    def sub(match):
        name = match.group(1)
        if name in values:
            return values[name]
        value = magic(name)
        if value is None:
            unresolved.add(name)
            return match.group(0)
        values[name] = value
        return value

    dump = lambda doc: yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, allow_unicode=True)
    text = VAR_PATTERN.sub(sub, dump(compose))
    if unresolved:
        raise RuntimeError("unresolved variable(s): " + ", ".join(sorted(unresolved)))
    # Files come after the variable pass so their bind mounts land in the same
    # document; every magic value they need is already in `values`.
    files = apply_files(compose, template, values)
    if files:
        text = VAR_PATTERN.sub(sub, dump(compose))
    return text, values, files


def host_bound(compose: dict) -> str | None:
    for service_name, service in (compose.get("services") or {}).items():
        if not isinstance(service, dict):
            continue
        for key in HOST_BOUND_KEYS:
            if key in service and service[key] not in (None, False, "bridge"):
                return f"{service_name} uses {key}"
        for volume in service.get("volumes") or []:
            source = (volume.get("source") or "") if isinstance(volume, dict) else volume.split(":")[0]
            if source.startswith(("/", "~", "..", "${")) or source.endswith(".sock"):
                return f"{service_name} mounts host path {source}"
    return None


def memory_mb(template: dict) -> int:
    raw = str((template.get("requirements") or {}).get("memory", "0")).strip().upper()
    match = re.match(r"(\d+(?:\.\d+)?)\s*([KMGT]?)B?", raw)
    if not match:
        return 0
    value, unit = float(match.group(1)), match.group(2)
    return int(value * {"": 1 / 1024 / 1024, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}[unit])


# --------------------------------------------------------------------- checks

class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, str, str]] = []  # id, layer, status, detail
        self.errors = 0

    def ok(self, tid, layer, detail=""):
        self.rows.append((tid, layer, "ok", detail))

    def skip(self, tid, layer, detail):
        self.rows.append((tid, layer, "skipped", detail))

    def fail(self, tid, layer, detail):
        self.errors += 1
        self.rows.append((tid, layer, "FAIL", detail))

    def markdown(self) -> str:
        lines = ["| template | layer | result | detail |", "|---|---|---|---|"]
        for tid, layer, status, detail in self.rows:
            if status == "ok" and layer in ("render", "config"):
                continue  # keep the summary readable; failures and skips matter
            detail = " ".join(detail.replace("|", "/").splitlines())[-800:]
            lines.append(f"| {tid} | {layer} | {status} | {detail} |")
        checked = len({r[0] for r in self.rows})
        return f"{checked} templates checked, {self.errors} error(s)\n\n" + "\n".join(lines) + "\n"


def compose_config(workdir: Path, project: str) -> list[str]:
    sh(["docker", "compose", "-p", project, "-f", str(workdir / "docker-compose.yml"), "config", "-q"], cwd=workdir)
    config = json.loads(sh(["docker", "compose", "-p", project, "-f", str(workdir / "docker-compose.yml"),
                            "config", "--format", "json"], cwd=workdir).stdout)
    # A service that builds its own image has nothing in a registry to look up.
    images = [s["image"] for s in config.get("services", {}).values() if s.get("image") and "build" not in s]
    return sorted(set(images))


_manifest_cache: dict[str, str | None] = {}


def manifest_exists(image: str) -> str | None:
    """None when the image resolves; otherwise the registry's complaint."""
    if image not in _manifest_cache:
        try:
            sh(["docker", "manifest", "inspect", image], timeout=120)
            _manifest_cache[image] = None
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            _manifest_cache[image] = str(exc).splitlines()[-1][:200] if str(exc) else "manifest inspect failed"
    return _manifest_cache[image]


def web_endpoint(template: dict, values: dict) -> tuple[str, int, str] | None:
    endpoint = template.get("endpoint") or {}
    protocol = endpoint.get("protocol")
    if protocol:
        if protocol not in ("http", "https"):
            return None
        return protocol, int(values[endpoint["port_var"]]), endpoint.get("path", "/")
    for entry in template.get("ports") or []:
        if isinstance(entry, dict) and entry.get("protocol") in ("http", "https"):
            port = str(entry.get("port", ""))
            token = VAR_PATTERN.fullmatch(port)
            if token:
                return entry["protocol"], int(values[token[1]]), "/"
            if port.isdigit():
                return entry["protocol"], int(values.get("HTTP_PORT", port)), "/"
    # Older templates declared a TCP port for a web interface.
    for service in template["compose"]["services"].values():
        if "${HTTP_PORT}:" in str(service.get("ports", [])):
            return "http", int(values["HTTP_PORT"]), "/"
    return None


def web_status(protocol: str, port: int, path: str, *, chroma=False) -> int:
    # Probe the disposable stack directly. Never follow a redirect or a proxy
    # off the runner. Local HTTPS services may generate self-signed certificates.
    if protocol == "https":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=context)
    else:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if chroma:
            if response.status != 200:
                raise http.client.HTTPException(f"heartbeat returned HTTP {response.status}")
            try:
                data = json.loads(response.read(4096))
            except ValueError as exc:
                raise http.client.HTTPException("invalid heartbeat JSON") from exc
            heartbeat = data.get("nanosecond heartbeat") if isinstance(data, dict) else None
            if type(heartbeat) is not int or heartbeat <= 0:
                raise http.client.HTTPException("missing Chroma heartbeat")
        return response.status
    finally:
        conn.close()


def engine_probe(template: dict, values: dict) -> list[str] | None:
    if not template.get("engine"):
        return None
    # Credentials here are synthetic CI placeholders. Do not log the command.
    tid = template["id"]
    if tid == "redis":
        return ["-e", "REDISCLI_AUTH=" + values["DB_PASSWORD"], "app", "redis-cli", "ping"]
    if tid == "mysql":
        return ["-e", "MYSQL_PWD=" + values["DB_PASSWORD"], "app", "mysql", "-uroot", "-e", "SELECT 1"]
    if tid == "mariadb":
        return ["app", "healthcheck.sh", "--connect", "--innodb_initialized"]
    if tid == "mongodb":
        return ["app", "mongosh", "--quiet", "--eval", "quit(db.adminCommand({ping:1}).ok ? 0 : 1)"]
    return None


def service_status(template: dict, rows: list[dict]) -> tuple[str, list[str]]:
    expected = set(template["compose"]["services"])
    jobs = set(template.get("one_shot_services", []))
    if not jobs < expected:
        raise RuntimeError("invalid one_shot_services or no long-running service")
    observed = {s["Service"] for s in rows}
    pending = [f"{s}=missing" for s in sorted(expected - observed)]
    states = []
    for row in rows:
        service, state = row["Service"], row.get("State")
        health = row.get("Health")
        item = f"{service}={state}/{health or '-'}"
        states.append(item)
        if state == "exited":
            if service not in jobs or row.get("ExitCode") != 0:
                raise RuntimeError(f"{service} unexpectedly exited {row.get('ExitCode')}")
        elif health == "unhealthy" or state in ("dead", "removing"):
            raise RuntimeError(item)
        elif service in jobs or state != "running" or health == "starting":
            pending.append(item)
    return ", ".join(states), pending


def ready_timeout(template: dict) -> int:
    timeout = (template.get("endpoint") or {}).get("timeout", UP_READY_SECONDS)
    if type(timeout) is not int or not 1 <= timeout <= 900:
        raise ValueError("endpoint timeout must be between 1 and 900 seconds")
    return timeout


def image_details(compose: list[str], workdir: Path) -> list[str]:
    """Record the pulled platform and digests without dumping inspect output or logs."""
    try:
        ids = sh(compose + ["images", "-q"], cwd=workdir, timeout=15).stdout.split()
        if ids:
            fmt = "{{.Os}}/{{.Architecture}} {{json .RepoDigests}} {{.Id}}"
            return sh(["docker", "image", "inspect", "--format", fmt, *sorted(set(ids))],
                      cwd=workdir, timeout=15).stdout.splitlines()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        pass
    return []


def bring_up(workdir: Path, project: str, template: dict, values: dict, *,
             remove_images=False, evidence=None) -> str:
    compose = ["docker", "compose", "-p", project, "-f", str(workdir / "docker-compose.yml")]
    try:
        sh(compose + ["up", "-d", "--quiet-pull"], timeout=900, cwd=workdir)
        web = web_endpoint(template, values)
        engine = engine_probe(template, values)
        timeout = ready_timeout(template)
        started = time.monotonic()
        deadline = started + timeout
        last = "no containers reported"
        while (now := time.monotonic()) < deadline:
            raw = sh(compose + ["ps", "-a", "--format", "json"], cwd=workdir).stdout
            rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
            states, pending = service_status(template, rows)
            if pending:
                last = ", ".join(pending)
            elif web:
                try:
                    code = web_status(*web, chroma=template.get("id") == "chroma")
                    last = f"{web[0].upper()} {code} on :{web[1]}{web[2]}"
                    if 200 <= code < 300 or code in (301, 302, 303, 307, 308):
                        return f"{states}, {last}, ready after {now - started:.1f}s"
                except (OSError, http.client.HTTPException) as exc:
                    last = str(exc)
            elif engine:
                result = sh(compose + ["exec", "-T", *engine], cwd=workdir, timeout=10, check=False)
                if not result.returncode and (template["id"] != "redis" or result.stdout.strip() == "PONG"):
                    return f"{states}, {template['id']} probe passed"
                last = f"{template['id']} probe failed"
            elif all(s.get("Health") == "healthy" for s in rows
                     if s["Service"] not in template.get("one_shot_services", [])):
                return f"{states}, container health checks passed"
            else:
                raise RuntimeError("no verified application readiness signal")
            time.sleep(3)
        raise RuntimeError(f"not ready after {timeout}s: {last}")
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        # Report states without exposing application logs or environment values.
        try:
            status = sh(compose + ["ps", "-a", "--format", "{{.Service}}={{.State}}/{{.Health}}"],
                        cwd=workdir, check=False, timeout=30).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            status = "status unavailable"
        raise RuntimeError(f"{status[:220]} | {str(exc)[-560:]}") from exc
    finally:
        if evidence is not None:
            evidence["images"] = image_details(compose, workdir)
        cleanup = ["down", "-v", "--remove-orphans", "--timeout", "20"]
        if remove_images:
            cleanup.extend(["--rmi", "all"])
        sh(compose + cleanup, timeout=300, cwd=workdir, check=False)


# ----------------------------------------------------------------------- main

def load(tid: str) -> dict:
    with (TEMPLATES_DIR / f"{tid}.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def changed_ids(base: str) -> list[str]:
    out = sh(["git", "diff", "--name-only", f"{base}...HEAD", "--", "templates/"], cwd=ROOT).stdout
    ids = []
    for line in out.splitlines():
        path = ROOT / line.strip()
        if path.suffix in (".yaml", ".yml") and path.exists():
            ids.append(path.stem)
    return sorted(set(ids))


def rotation(ids: list[str], count: int, seed: str | None, history=None, revisions=None) -> list[str]:
    """Check changed recipes and retry each failed probe once before normal rotation."""
    if not ids or count <= 0:
        return []
    if history is not None and not seed:
        def priority(tid):
            item = history.get(tid, {})
            attempt = item.get("attempt", 0)
            verified = item.get("verified", 0)
            changed = revisions and item and item.get("revision", 1) != revisions[tid]
            retry = attempt > verified and not item.get("retried")
            return (0 if changed else 1 if retry else 2), max(attempt, verified), verified, tid
        return sorted(ids, key=priority)[:count]
    # Cache-free mode walks consecutive slices, even when N does not divide the catalog.
    day = int(hashlib.sha256(seed.encode()).hexdigest(), 16) if seed else dt.date.today().toordinal()
    start = (day * count) % len(ids)
    return (ids[start:] + ids[:start])[:count]


def ineligible(template: dict, values: dict) -> str | None:
    reason = host_bound(template["compose"])
    if reason:
        return reason
    need = memory_mb(template)
    if need > UP_MEMORY_LIMIT_MB:
        return f"declares {need} MB of memory"
    if template.get("id") == "wordpress-external-db":
        return "requires a separately provisioned database"
    if not web_endpoint(template, values) and not engine_probe(template, values):
        services = template["compose"]["services"].values()
        if not any(s.get("healthcheck") for s in services):
            return "no application probe declared"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ids", help="comma-separated template ids")
    parser.add_argument("--changed", metavar="BASE", help="only templates changed since this git ref")
    parser.add_argument("--manifests", action="store_true", help="verify every referenced image exists")
    parser.add_argument("--up", type=int, default=0, metavar="N", help="bring N templates up (daily rotation)")
    parser.add_argument("--seed", help="rotation seed (default: today's date)")
    parser.add_argument("--history", type=Path, help="JSON file of last attempts and successful readiness checks")
    parser.add_argument("--keep-images", action="store_true", help="retain this project's images on hosted CI")
    args = parser.parse_args()

    if args.ids:
        ids = [i.strip() for i in args.ids.split(",") if i.strip()]
    elif args.changed:
        ids = changed_ids(args.changed)
    else:
        ids = sorted(p.stem for p in TEMPLATES_DIR.glob("*.yaml"))
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9-]*", tid) for tid in ids):
        parser.error("expected lowercase template ids")
    if args.up < 0:
        parser.error("--up must be nonnegative")
    report = Report()
    if not ids:
        print("no templates selected")
        return 0

    rendered: dict[str, tuple[Path, dict, dict]] = {}
    port_base = [18000]
    tmp = Path(tempfile.mkdtemp(prefix="sk-templates-"))
    try:
        for tid in ids:
            try:
                template = load(tid)
            except Exception as exc:  # noqa: BLE001 - reported per template
                report.fail(tid, "render", f"cannot parse: {exc}")
                continue
            if template.get("kind") == "repo" or "compose" not in template:
                report.skip(tid, "render", "repo template or no compose block")
                continue
            project = f"skci-{tid}"[:60]
            workdir = tmp / tid
            workdir.mkdir()
            try:
                text, values, files = render(template, project, port_base)
                (workdir / "docker-compose.yml").write_text(text, encoding="utf-8")
                for name, content in files:
                    (workdir / name).write_text(content, encoding="utf-8")
                report.ok(tid, "render")
            except Exception as exc:  # noqa: BLE001
                report.fail(tid, "render", str(exc))
                continue
            try:
                images = compose_config(workdir, project)
                report.ok(tid, "config", ", ".join(images))
            except Exception as exc:  # noqa: BLE001
                report.fail(tid, "config", str(exc))
                continue
            paused = template.get("installable") is False
            if paused:
                report.skip(tid, "install", template["unavailable_reason"])
            failed = False
            if args.manifests:
                # A build-only image still depends on its Dockerfile base images.
                for name, content in files:
                    if name.startswith("Dockerfile"):
                        images.extend(re.findall(r"^FROM\s+(\S+)", content, flags=re.MULTILINE | re.I))
                for image in images:
                    problem = manifest_exists(image)
                    if problem:
                        if paused:
                            report.skip(tid, "manifest", f"paused: {image}: {problem}")
                        else:
                            report.fail(tid, "manifest", f"{image}: {problem}")
                            failed = True
                    else:
                        report.ok(tid, "manifest", image)
            if not failed and not paused:
                rendered[tid] = (workdir, template, values)

        if args.up:
            history = {} if args.history else None
            if args.history and args.history.is_file():
                history = json.loads(args.history.read_text(encoding="utf-8"))
            eligible = []
            for tid, (_, template, values) in rendered.items():
                reason = ineligible(template, values)
                if reason:
                    report.skip(tid, "up", reason)
                else:
                    eligible.append(tid)
            revisions = {tid: rendered[tid][1].get("revision", 1) for tid in eligible}
            for tid in rotation(sorted(eligible), args.up, args.seed, history, revisions):
                workdir, template, values = rendered[tid]
                remove_images = os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted" and not args.keep_images
                entry = history.setdefault(tid, {}) if history is not None else {}
                entry["retried"] = (entry.get("revision", 1) == revisions[tid]
                                    and entry.get("attempt", 0) > entry.get("verified", 0))
                entry.update(attempt=int(time.time()), revision=revisions[tid], images=[])
                try:
                    detail = bring_up(workdir, f"skci-{tid}"[:60], template, values,
                                      remove_images=remove_images, evidence=entry)
                    entry["verified"] = int(time.time())
                    entry["verified_revision"] = revisions[tid]
                    report.ok(tid, "up", detail)
                except Exception as exc:  # noqa: BLE001
                    report.fail(tid, "up", str(exc))
                if entry["images"]:
                    for image in entry["images"]:
                        report.ok(tid, "image", image)
                else:
                    report.skip(tid, "image", "no resolved image metadata available")
                if args.history:
                    args.history.parent.mkdir(parents=True, exist_ok=True)
                    args.history.write_text(json.dumps(history, sort_keys=True) + "\n", encoding="utf-8")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    summary = report.markdown()
    print(summary)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write("## Template compose check\n\n" + summary)
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
