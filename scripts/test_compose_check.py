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
        history = {"b": {"attempt": 1, "verified": 2}, "a": {"attempt": 4}, "c": {"attempt": 3, "verified": 3}}
        self.assertEqual(["d", "b"], sweep.rotation(list("abcd"), 2, None, history))
        self.assertEqual([], sweep.rotation([], 2, None))
        report = sweep.Report()
        report.fail("app", "up", "x" * 900 + "\nlast failure | port in use")
        self.assertIn("last failure / port in use", report.markdown())


if __name__ == "__main__":
    unittest.main()
