"""The Chrome policy runs on trusted main and posts its result on the PR commit."""

import unittest
from unittest.mock import patch

import check_chrome_policy as policy

REPO = "owner/repo"
HEAD = "a" * 40
BASE = "b" * 40
STATUS = {
    "context": "Dependency merge policy",
    "creator": {"id": 41898282},
    "state": "success",
    "target_url": "https://github.com/owner/repo/actions/runs/445",
}


class ChromePolicy(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "state": "open",
            "head": {
                "ref": "automation/chrome-stable",
                "sha": HEAD,
                "repo": {"full_name": REPO},
            },
            "base": {"sha": BASE, "ref": "main", "repo": {"full_name": REPO}},
        }
        self.run = {
            "head_branch": "main",
            "head_sha": BASE,
            "event": "workflow_run",
            "head_repository": {"full_name": REPO},
            "path": ".github/workflows/dependabot-auto-merge.yml",
            "status": "completed",
            "conclusion": "success",
        }
        self.statuses = [[STATUS, STATUS | {"state": "pending"}]]
        self.dispatches = []
        self.enterContext(patch.object(policy, "api", self.api))
        self.enterContext(patch.object(policy.time, "sleep"))

    def api(self, path, payload=None):
        if payload is not None:
            self.dispatches.append((path, payload))
        elif path == f"repos/{REPO}/pulls/188":
            return self.pr
        elif path == f"repos/{REPO}/commits/{HEAD}/statuses?per_page=100":
            return self.statuses.pop(0) if self.statuses else []
        elif path == f"repos/{REPO}/actions/runs/445":
            return self.run
        else:
            self.fail(path)

    def verify(self):
        policy.verify_policy(REPO, 188, HEAD, BASE)

    def test_reuses_the_success_on_the_candidate_from_main(self):
        self.verify()
        self.assertEqual(self.dispatches, [])

    def test_waits_for_status_after_run_completion_without_redispatch(self):
        self.statuses = [[STATUS | {"state": "pending"}, STATUS], [STATUS]]
        self.verify()
        self.assertFalse(self.statuses)
        self.assertFalse(self.dispatches)

    def test_dispatches_missing_policy_once_on_main_then_waits_for_exact_status(self):
        self.statuses = [[], [{"context": "Another status"}], [STATUS]]
        self.run["event"] = "workflow_dispatch"
        self.verify()
        self.assertEqual(
            self.dispatches,
            [
                (
                    f"repos/{REPO}/actions/workflows/dependabot-auto-merge.yml/dispatches",
                    {"ref": "main", "inputs": {"pull_request_number": "188"}},
                )
            ],
        )

    def test_missing_status_stops_after_one_dispatch(self):
        self.statuses = []
        with self.assertRaises(TimeoutError):
            self.verify()
        self.assertEqual(len(self.dispatches), 1)

    def test_rejects_stale_results_skipped_or_untrusted_policy(self):
        for changes in (
            {"head_branch": "automation/chrome-stable"},
            {"head_sha": HEAD},
            {"head_repository": {"full_name": "fork/repo"}},
            {"path": ".github/workflows/other.yml"},
            {"event": "push"},
            {"conclusion": "skipped"},
            {"conclusion": "failure"},
        ):
            self.statuses = [[STATUS]]
            with (
                self.subTest(changes=changes),
                patch.dict(self.run, changes),
                self.assertRaises((ValueError, RuntimeError)),
            ):
                self.verify()
        for changes in (
            {"state": "failure"},
            {"state": "error"},
            {"creator": {"id": 12}},
            {"target_url": "https://github.com/fork/repo/actions/runs/445"},
        ):
            self.statuses = [[STATUS | changes, STATUS]]
            with self.subTest(changes=changes), self.assertRaises((ValueError, RuntimeError)):
                self.verify()
        self.assertEqual(self.dispatches, [])

    def test_changed_pr_cannot_request_a_policy_for_another_candidate(self):
        for changes in (
            {"state": "closed"},
            {"base": self.pr["base"] | {"sha": "c" * 40}},
            {"head": self.pr["head"] | {"sha": "c" * 40}},
            {"head": self.pr["head"] | {"repo": {"full_name": "fork/repo"}}},
            {"head": self.pr["head"] | {"ref": "unrelated"}},
        ):
            with (
                self.subTest(changes=changes),
                patch.dict(self.pr, changes),
                self.assertRaises(ValueError),
            ):
                self.verify()
        self.assertEqual(self.dispatches, [])
