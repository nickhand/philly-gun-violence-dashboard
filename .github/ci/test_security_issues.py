"""Test issue reconciliation and the provenance of deployed scan coverage."""

import copy
import importlib.util
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "security_issues", Path(__file__).with_name("security_issues.py")
)
assert SPEC and SPEC.loader
MONITOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MONITOR)
NOW = datetime(2026, 11, 5, 16, tzinfo=UTC)


def observation():
    finding = {
        "component": "image",
        "package": "patched-package",
        "version": "1.2",
        "advisory": "CVE-2026-0001",
        "severity": "High",
        "fixed_versions": ["1.3"],
    }
    return {
        "schema_version": 1,
        "source_sha": "1" * 40,
        "image": "registry/repo@sha256:" + "2" * 64,
        "image_id": "sha256:" + "3" * 64,
        "observed_at": NOW.isoformat(),
        "findings": [
            finding,
            finding | {"component": "chrome", "advisory": "CVE-2026-0002"},
            finding,
        ],
    }


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.issues = []
        self.writes = []
        self.comments = []
        self.enterContext(patch.dict(os.environ, SECURITY_MAINTAINER="maintainer"))
        self.enterContext(patch.object(MONITOR, "github", self.github))
        self.enterContext(
            patch.object(MONITOR, "run_url", return_value="https://example.com/run/1")
        )

    def github(self, path, *, method="GET", body=None, pages=False):
        if path.startswith("issues?"):
            self.assertTrue(pages)
            return [[], copy.deepcopy(self.issues)]
        if "/comments?" in path:
            self.assertTrue(pages)
            return [[], copy.deepcopy(self.comments)]
        self.writes.append((method, path))
        if "assignees" in body:
            body = body | {"assignees": [{"login": name} for name in body["assignees"]]}
        if method == "POST":
            if path.endswith("/comments"):
                self.comments.append(body | {"user": {"id": MONITOR.BOT_ID}})
                return self.comments[-1]
            self.assertEqual(path, "issues")
            self.issues.append(
                dict(
                    body,
                    number=len(self.issues) + 1,
                    state="open",
                    user={"login": MONITOR.BOT, "id": MONITOR.BOT_ID},
                )
            )
            return self.issues[-1]
        else:
            self.assertEqual(method, "PATCH")
            number = int(path.split("/")[1])
            self.issues[number - 1].update(body)

    def scan(self, data):
        return MONITOR.reconcile(
            "deployed", MONITOR.deployed_reports(data, NOW), close_missing=True
        )

    def test_one_issue_per_image_stays_quiet_updates_closes_and_reopens(self):
        data = observation()
        data["findings"][1]["severity"] = "Critical"
        data["findings"].append(data["findings"][0] | {"package": "also-affected"})
        reports = MONITOR.deployed_reports(data, NOW)
        self.assertEqual(len(reports), 1)
        MONITOR.reconcile("deployed", reports, close_missing=True)
        issue = self.issues[0]
        self.assertIn("2 advisories across 2 packages (1 critical, 1 high)", issue["body"])
        self.assertIn("also-affected", issue["body"])
        self.assertIn("patched-package", issue["body"])
        self.assertLess(issue["body"].index("CVE-2026-0002"), issue["body"].index("CVE-2026-0001"))
        self.assertEqual(issue["body"].count("CVE-2026-0001"), 1)
        self.assertIn("CVE-2026-0002", issue["body"])
        self.assertEqual(issue["assignees"], [{"login": "maintainer"}])
        data["findings"].reverse()
        with patch.object(MONITOR, "run_url", return_value="https://example.com/run/2"):
            MONITOR.reconcile("deployed", MONITOR.deployed_reports(data, NOW), close_missing=True)
        self.assertEqual(self.writes, [("POST", "issues")])
        data["findings"][1]["fixed_versions"] = ["1.4"]
        MONITOR.reconcile("deployed", MONITOR.deployed_reports(data, NOW), close_missing=True)
        self.assertIn("1.4", issue["body"])
        MONITOR.reconcile("deployed", {}, close_missing=True)
        self.assertEqual(issue["state"], "closed")
        issue["assignees"] = [{"login": "another-reviewer"}]
        MONITOR.reconcile("deployed", reports, close_missing=True)
        self.assertEqual(
            issue["assignees"], [{"login": "another-reviewer"}, {"login": "maintainer"}]
        )
        self.assertEqual(issue["state"], "open")
        self.assertEqual(len(self.issues), 1)
        self.assertFalse(self.comments)

    def test_high_only_stays_unassigned_until_first_urgent_finding(self):
        data = observation()
        self.assertEqual(self.scan(data), [1])
        self.assertNotIn("assignees", self.issues[0])
        self.issues[0]["assignees"] = [{"login": "other"}]
        data["findings"][0]["severity"] = "Critical"
        self.scan(data)
        self.assertEqual(self.issues[0]["assignees"], [{"login": "maintainer"}, {"login": "other"}])
        self.assertEqual(self.writes, [("POST", "issues"), ("PATCH", "issues/1")])
        self.assertFalse(self.comments)
        self.scan(data)
        self.assertEqual(len(self.writes), 2)

    def test_one_mention_for_new_critical_advisories_even_after_a_failed_patch(self):
        data = observation()
        data["findings"][0]["severity"] = "Unknown"
        self.scan(data)
        self.assertEqual(self.issues[0]["assignees"], [{"login": "maintainer"}])
        data["findings"][0]["severity"] = "Critical"
        data["findings"][1]["severity"] = "Critical"

        def fail_update(path, **kwargs):
            if kwargs.get("method") == "PATCH":
                raise RuntimeError("write failed after notification")
            return self.github(path, **kwargs)

        with patch.object(MONITOR, "github", fail_update), self.assertRaises(RuntimeError):
            self.scan(data)
        self.scan(data)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("@maintainer", self.comments[0]["body"])
        self.assertIn("CVE-2026-0001", self.comments[0]["body"])
        self.assertIn("CVE-2026-0002", self.comments[0]["body"])
        data["findings"].append(data["findings"][0] | {"package": "second-package"})
        data["findings"][1]["fixed_versions"] = ["1.4"]
        self.scan(data)
        self.assertIn("second-package", self.issues[0]["body"])
        self.assertIn("1.4", self.issues[0]["body"])
        self.scan(data | {"findings": data["findings"][:1]})
        self.assertEqual(len(self.comments), 1)

    def test_rollover_publishes_before_retiring_old_package_and_release_issues(self):
        data = observation()
        self.scan(data)
        # A legacy per-package key sorts before the new release key.
        self.issues[0]["body"] = "<!-- philly-security:v1:deployed:0000 -->\nOld package finding"
        self.writes.clear()
        self.assertEqual(self.scan(data), [2])
        self.assertEqual(self.writes, [("POST", "issues"), ("PATCH", "issues/1")])
        changed = data | {"image": "registry/repo@sha256:" + "4" * 64}
        self.assertEqual(self.scan(changed), [3])
        self.assertEqual([i["state"] for i in self.issues], ["closed", "closed", "open"])
        self.assertEqual(self.scan(changed | {"findings": []}), [])
        self.assertEqual([i["state"] for i in self.issues], ["closed"] * 3)

    def test_failure_to_publish_replacement_preserves_the_old_report(self):
        self.scan(observation())

        def refuse_create(path, **kwargs):
            if path == "issues" and kwargs.get("method") == "POST":
                raise RuntimeError("creation failed")
            return self.github(path, **kwargs)

        with patch.object(MONITOR, "github", refuse_create), self.assertRaises(RuntimeError):
            self.scan(observation() | {"image": "registry/repo@sha256:" + "5" * 64})
        self.assertEqual(self.writes, [("POST", "issues")])
        self.assertEqual(self.issues[0]["state"], "open")

    def test_oversized_report_retains_critical_signal_and_evidence(self):
        data = observation()
        finding = data["findings"][0] | {"severity": "Critical", "package": "x" * 60_000}
        self.scan(data | {"findings": [finding]})
        self.assertLess(len(self.issues[0]["body"]), 65_536)
        self.assertIn("scan artifact", self.issues[0]["body"])
        self.assertIn("Run evidence", self.issues[0]["body"])
        self.assertEqual(self.issues[0]["assignees"], [{"login": "maintainer"}])
        self.scan(data | {"findings": [finding]})
        self.assertFalse(self.comments)

    def test_missing_scan_coverage_still_assigns_immediately(self):
        MONITOR.reconcile("coverage", {"active": ("Overdue", "Scan missing")})
        self.assertEqual(self.issues[0]["assignees"], [{"login": "maintainer"}])
        MONITOR.reconcile("coverage", {"active": None})
        self.assertEqual(self.issues[0]["state"], "closed")

    def test_registry_findings_share_advisory_and_show_scan_date(self):
        data = observation()
        data["ecr"] = {"scan_completed_at": (NOW - timedelta(days=2)).isoformat()}
        data["findings"].append(data["findings"][0] | {"component": "ecr"})
        reports = MONITOR.deployed_reports(data, NOW)
        self.assertEqual(len(reports), 1)
        self.assertIn("ECR scan of 2026-11-03", next(iter(reports.values()))[1])
        self.assertEqual(next(iter(reports.values()))[1].count("CVE-2026-0001"), 1)
        data["ecr"]["scan_completed_at"] = (NOW + timedelta(days=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "ECR scan time"):
            MONITOR.deployed_reports(data, NOW)

    def test_ignores_human_authors_forged_bot_names_and_prs(self):
        reports = MONITOR.weekly_reports({"api": "failure"})
        MONITOR.reconcile("weekly", reports)
        base = self.issues[0]
        self.assertNotIn("assignees", base)
        for number, changes in enumerate(
            [
                {"user": {"login": "maintainer", "id": 1}},
                {"user": {"login": MONITOR.BOT, "id": 1234}},
                {"pull_request": {}},
            ],
            2,
        ):
            self.issues.append(base | changes | {"number": number})
        # Skips, missing results and other report namespaces cannot close active tickets.
        MONITOR.reconcile("weekly", MONITOR.weekly_reports({"api": "cancelled", "etl": "skipped"}))
        MONITOR.reconcile("deployed", {}, close_missing=True)
        self.assertEqual([issue["state"] for issue in self.issues], ["open"] * 4)
        MONITOR.reconcile("weekly", MONITOR.weekly_reports({"api": "success"}))
        self.assertEqual(
            [issue["state"] for issue in self.issues], ["closed", "open", "open", "open"]
        )

    def test_incomplete_and_stale_observations_cannot_touch_issues(self):
        for changes in (
            {"findings": None},
            {"image": "a:latest"},
            {"schema_version": True},
            {"observed_at": (NOW - timedelta(hours=2, seconds=1)).isoformat()},
            {"observed_at": (NOW + timedelta(seconds=1)).isoformat()},
            {"findings": [{"component": "image"}]},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaises((ValueError, KeyError, TypeError)),
            ):
                MONITOR.deployed_reports(observation() | changes, NOW)
        self.assertFalse(self.writes)

    def test_cli_validates_observation_before_listing_or_writing_issues(self):
        env = {
            "GH_TOKEN": "test",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env):
            path = Path(directory) / "observation.json"
            path.write_text(json.dumps(observation() | {"findings": None}))
            with (
                patch("sys.argv", ["monitor", "deployed", str(path)]),
                patch.object(MONITOR, "github") as api,
            ):
                with self.assertRaises(ValueError):
                    MONITOR.main()
                api.assert_not_called()


class Coverage(unittest.TestCase):
    def setUp(self):
        self.origin = {
            "id": 10,
            "repository_id": 1,
            "head_repository_id": 1,
            "head_branch": "main",
            "head_sha": "a" * 40,
        }
        self.artifact = {
            "name": "verified-deployed-scraper-10-2",
            "expired": False,
            "expires_at": (NOW + timedelta(days=7)).isoformat(),
            "size_in_bytes": 100,
            "created_at": (NOW - timedelta(hours=1)).isoformat(),
            "workflow_run": self.origin,
        }
        self.run = {
            "id": 10,
            "run_attempt": 2,
            "workflow_id": 20,
            "event": "workflow_dispatch",
            "repository": {"id": 1},
            "head_repository": {"id": 1},
            "head_branch": "main",
            "head_sha": "a" * 40,
            "created_at": (NOW - timedelta(days=10)).isoformat(),
            "run_started_at": (NOW - timedelta(hours=2)).isoformat(),
            "conclusion": "failure",
        }
        self.artifacts = [self.artifact]
        self.responses = {
            "": {"default_branch": "main", "id": 1},
            "actions/workflows/security-quality.yml": {"id": 20},
            "actions/artifacts?per_page=100&page=1": {"artifacts": [{"name": "other"}] * 100},
            "actions/artifacts?per_page=100&page=2": {"artifacts": self.artifacts},
            "actions/runs/10": self.run,
        }
        self.enterContext(
            patch.object(MONITOR, "github", side_effect=lambda path, **kwargs: self.responses[path])
        )

    def test_new_observation_on_old_rerun_counts_despite_sibling_failure(self):
        self.assertEqual(MONITOR.coverage_reports(NOW), {"active": None})
        self.responses["actions/runs/10/attempts/2"] = self.run | {
            "updated_at": (NOW - timedelta(minutes=45)).isoformat()
        }
        self.run.update(run_attempt=3, run_started_at=NOW.isoformat())
        self.assertEqual(MONITOR.coverage_reports(NOW), {"active": None})

    def test_untrusted_run_empty_expired_stale_or_missing_artifacts_are_overdue(self):
        for target, changes in (
            (self.artifact, {"created_at": (NOW - timedelta(hours=49)).isoformat()}),
            (self.artifact, {"created_at": (NOW + timedelta(minutes=1)).isoformat()}),
            (self.artifact, {"expired": True}),
            (self.artifact, {"expires_at": (NOW - timedelta(minutes=1)).isoformat()}),
            (self.artifact, {"size_in_bytes": 0}),
            (self.artifact, {"name": "deployed-scraper-evidence-10-2"}),
            (self.artifact, {"name": "verified-deployed-scraper-10-3"}),
            (self.artifact, {"workflow_run": None}),
            (self.origin, {"repository_id": 2}),
            (self.origin, {"head_repository_id": 2}),
            (self.origin, {"head_sha": "b" * 40}),
            (self.origin, {"id": 11}),
            (self.run, {"event": "pull_request"}),
            (self.run, {"workflow_id": 21}),
            (self.run, {"head_branch": "my-pr"}),
            (self.run, {"head_repository": {"id": 2}}),
            (self.run, {"run_started_at": NOW.isoformat()}),
        ):
            with self.subTest(changes=changes), patch.dict(target, changes):
                self.assertIsNotNone(MONITOR.coverage_reports(NOW)["active"])
        self.artifacts.clear()
        self.assertIsNotNone(MONITOR.coverage_reports(NOW)["active"])


if __name__ == "__main__":
    unittest.main()
