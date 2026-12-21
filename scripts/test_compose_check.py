"""Offline tests of the actions runner. No live containers or network required."""

import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import compose_check as sweep


class SmokeTests(unittest.TestCase):
    def test_host_integrations_are_excluded(self):
        for mount in ("/var/run/docker.sock:/var/run/docker.sock:ro",
                      {"type": "bind", "source": "/run/docker.sock", "target": "/tmp/api"},
                      "/etc/passwd:/passwd", "/proc:/proc", "${ROOT_PATH}:/srv"):
            with self.subTest(mount=mount):
                self.assertTrue(sweep.host_bound({"services": {"app": {"volumes": [mount]}}}))
        self.assertIsNone(sweep.host_bound({"services": {"app": {"volumes": ["data:/data"]}}}))

    def test_http_targets_use_published_port_and_real_scheme(self):
        for tid, var, path in (("jaeger", "UI_PORT", "/"), ("jenkins", "HTTP_PORT", "/login"),
                               ("adguard-home", "HTTP_PORT", "/"), ("bookstack", "HTTP_PORT", "/"),
                               ("snipe-it", "HTTP_PORT", "/health"),
                               ("chroma", "HTTP_PORT", "/api/v2/heartbeat"),
                               ("documenso", "HTTP_PORT", "/api/health"),
                               ("baserow", "HTTP_PORT", "/"),
                               ("loki", "HTTP_PORT", "/ready"), ("registry", "HTTP_PORT", "/v2/"),
                               ("matrix-synapse", "HTTP_PORT", "/_matrix/client/versions")):
            with self.subTest(template=tid):
                template = sweep.load(tid)
                text, values, _ = sweep.render(template, "ci", [18000])
                self.assertEqual(("http", int(values[var]), path), sweep.web_endpoint(template, values))
                if tid == "adguard-home":
                    self.assertGreater(int(values["DNS_PORT"]), 1024)
                    for proto in ("tcp", "udp"):
                        self.assertIn(f"{values['DNS_PORT']}:53/{proto}", text)
        for tid in ("traefik", "otel-collector"):
            self.assertIsNone(sweep.web_endpoint(sweep.load(tid), {"HTTP_PORT": "18432"}))
        tls = {"ports": [{"protocol": "https", "port": "${UI_PORT}"}]}
        self.assertEqual(("https", 18231, "/"), sweep.web_endpoint(tls, {"UI_PORT": "18231"}))
        with patch.object(sweep.http.client, "HTTPSConnection") as connection:
            connection.return_value.getresponse.return_value.status = 302
            self.assertEqual(302, sweep.web_status("https", 18231, "/status"))
            self.assertEqual(("127.0.0.1", 18231), connection.call_args.args)
            connection.return_value.request.assert_called_once_with("GET", "/status")
            connection.return_value.close.assert_called_once()

    def test_authelia_cookie_domain_and_configuration_volume(self):
        text, values, files = sweep.render(sweep.load("authelia"), "ci", [18000])
        self.assertEqual("ci.example.test", values["DOMAIN"])
        self.assertIn("https://auth.ci.example.test", dict(files)["configuration.yml"])
        self.assertIn("authelia_config:/config", text)
        self.assertIn("./configuration.yml:/config/configuration.yml:ro", text)

    def test_documenso_readiness_uses_node_and_waits_for_postgres(self):
        service = sweep.load("documenso")["compose"]["services"]["documenso"]
        self.assertEqual("service_healthy", service["depends_on"]["db"]["condition"])
        self.assertEqual(["CMD", "node", "-e"], service["healthcheck"]["test"][:3])
        self.assertIn("/api/health", service["healthcheck"]["test"][3])

    def test_baserow_keeps_the_backend_check_and_accepts_the_panel_host(self):
        template = sweep.load("baserow")
        service = template["compose"]["services"]["baserow"]
        self.assertEqual({"start_period": "420s", "interval": "15s"}, service["healthcheck"])
        rendered, values, _ = sweep.render(template, "ci", [18000])
        self.assertIn("http://127.0.0.1:" + values["HTTP_PORT"], rendered)
        # The web frontend alone can return 302 before the backend is ready.
        status = {"Service": "baserow", "State": "running", "Health": "starting"}
        self.assertTrue(sweep.service_status(template, [status])[1])
        with self.assertRaisesRegex(RuntimeError, "unhealthy"):
            sweep.service_status(template, [dict(status, Health="unhealthy")])

    def test_cold_start_uses_recipe_timeout_and_reports_elapsed_seconds(self):
        template = sweep.load("baserow")
        self.assertEqual(480, sweep.ready_timeout(template))
        with self.assertRaises(ValueError):
            sweep.ready_timeout({"endpoint": {"timeout": 901}})
        row = json.dumps({"Service": "baserow", "State": "running", "Health": "healthy"})
        with patch.object(sweep, "sh", return_value=Mock(stdout=row)), \
                patch.object(sweep, "web_status", return_value=200), \
                patch.object(sweep.time, "monotonic", side_effect=[0, 365]):
            detail = sweep.bring_up(Path("."), "ci", template, {"HTTP_PORT": "18001"})
        self.assertIn("ready after 365.0s", detail)

    def test_chroma_checks_a_real_heartbeat(self):
        with patch.object(sweep.http.client, "HTTPConnection") as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"nanosecond heartbeat": 100}'
            args = ("http", 18000, "/api/v2/heartbeat")
            self.assertEqual(200, sweep.web_status(*args, chroma=True))
            for body in (b'{}', b'not json', b'{"nanosecond heartbeat": false}'):
                response.read.return_value = body
                with self.assertRaises(sweep.http.client.HTTPException):
                    sweep.web_status(*args, chroma=True)
            response.status = 302
            with self.assertRaises(sweep.http.client.HTTPException):
                sweep.web_status(*args, chroma=True)

    def test_image_metadata_is_best_effort(self):
        detail = 'linux/amd64 ["example@sha256:abcd"] sha256:123'
        with patch.object(sweep, "sh", side_effect=[Mock(stdout="abc"), Mock(stdout=detail)]) as run:
            self.assertEqual([detail], sweep.image_details(["docker", "compose"], Path(".")))
            self.assertIn("--format", run.call_args.args[0])
        with patch.object(sweep, "sh", side_effect=RuntimeError("inspect failed")):
            self.assertEqual([], sweep.image_details(["docker", "compose"], Path(".")))

    def test_only_declared_jobs_may_exit_zero(self):
        definition = {"compose": {"services": {"init": {}, "app": {}}}, "one_shot_services": ["init"]}
        init = {"Service": "init", "State": "exited", "ExitCode": 0}
        app = {"Service": "app", "State": "running", "Health": "healthy"}
        self.assertEqual([], sweep.service_status(definition, [init, app])[1])
        self.assertEqual(["app=missing"], sweep.service_status(definition, [init])[1])
        for rows in ([init, dict(app, State="exited", ExitCode=0)], [init, dict(app, Health="unhealthy")],
                     [dict(init, ExitCode=1), app]):
            with self.subTest(rows=rows), self.assertRaises(RuntimeError):
                sweep.service_status(definition, rows)

    def test_bad_responses_fail_and_cleanup_is_project_scoped(self):
        template = sweep.load("jenkins")
        values = {"HTTP_PORT": "18001"}
        row = json.dumps({"Service": "jenkins", "State": "running"})
        for status in (404, 500, 503):
            with self.subTest(status=status), patch.object(sweep, "sh", return_value=Mock(stdout=row)) as run, \
                    patch.object(sweep, "web_status", return_value=status), \
                    patch.object(sweep.time, "monotonic", side_effect=[0, 1, 999]), \
                    patch.object(sweep.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    sweep.bring_up(Path("."), "ci", template, values)
                self.assertIn("down", run.call_args.args[0])
                self.assertNotIn("--rmi", run.call_args.args[0])

    def test_protocol_probes_and_startup_eligibility(self):
        for tid in ("redis", "mysql", "mariadb", "mongodb"):
            template = sweep.load(tid)
            _, values, _ = sweep.render(template, "ci", [18000])
            self.assertTrue(sweep.engine_probe(template, values))
            self.assertIsNone(sweep.ineligible(template, values))
        for tid in ("immich", "watchtower", "traefik", "gitlab-runner"):
            template = sweep.load(tid)
            _, values, _ = sweep.render(template, "ci", [18000])
            self.assertTrue(sweep.ineligible(template, values))

    def test_history_prefers_unseen_and_older_checks(self):
        history = {"b": {"attempt": 1, "verified": 2}, "a": {"attempt": 4, "retried": True},
                   "c": {"attempt": 3, "verified": 3}}
        self.assertEqual(["d", "b"], sweep.rotation(list("abcd"), 2, None, history))
        history["a"]["retried"] = False
        self.assertEqual(["c", "a", "d"], sweep.rotation(
            list("abcd"), 3, None, history, dict(a=1, b=1, c=2, d=1)))
        self.assertEqual([], sweep.rotation([], 2, None))
        report = sweep.Report()
        report.fail("app", "up", "x" * 900 + "\nlast failure | port in use")
        self.assertIn("last failure / port in use", report.markdown())


if __name__ == "__main__":
    unittest.main()
