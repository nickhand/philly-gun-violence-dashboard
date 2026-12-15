"""Exercise bounded scraper build retries without weakening build failures."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

MODULE_PATH = Path(__file__).with_name("build_scraper_image.py")
spec = importlib.util.spec_from_file_location("build_scraper_image", MODULE_PATH)
assert spec is not None and spec.loader is not None
BUILD = importlib.util.module_from_spec(spec)
spec.loader.exec_module(BUILD)

TRANSIENT_DIGEST = (
    "#11 ERROR: digest mismatch sha256:"
    f"{BUILD.CANONICAL_503_SHA256}: sha256:{'a' * 64}\n"
    "ERROR: failed to build: failed to solve: digest mismatch sha256:"
    f"{BUILD.CANONICAL_503_SHA256}: sha256:{'a' * 64}\n"
)


class BootstrapMirrorTests(unittest.TestCase):
    lock = (MODULE_PATH.parents[2] / BUILD.UBUNTU_LOCK).read_bytes()

    def test_archive_requires_both_signed_package_paths(self) -> None:
        with patch.object(BUILD, "urlopen") as fetch:
            fetch.return_value.__enter__.return_value.status = 200
            self.assertEqual(
                BUILD.bootstrap_args(self.lock),
                ("--build-arg", "UBUNTU_BOOTSTRAP_BASE=archive.ubuntu.com/ubuntu"),
            )
        requests = [call.args[0] for call in fetch.call_args_list]
        self.assertEqual([req.get_method() for req in requests], ["HEAD", "HEAD"])
        packages = json.loads(self.lock)["packages"]
        self.assertEqual(
            [req.full_url for req in requests],
            [
                f"https://archive.ubuntu.com/ubuntu/{packages[name]['filename']}"
                for name in ("openssl", "ca-certificates")
            ],
        )

    def test_unavailable_package_leaves_the_snapshot_default_in_place(self) -> None:
        for failure in (HTTPError("url", 404, "retired", {}, None), TimeoutError()):
            with self.subTest(failure=failure), patch.object(BUILD, "urlopen") as fetch:
                available = io.BytesIO()
                available.status = 200
                fetch.side_effect = [available, failure]
                self.assertEqual(BUILD.bootstrap_args(self.lock), ())
                self.assertEqual(fetch.call_count, 2)

    def test_a_lock_cannot_redirect_the_archive_check_to_another_host(self) -> None:
        lock = json.loads(self.lock)
        lock["packages"]["openssl"]["filename"] = "https://example.test/openssl.deb"
        with patch.object(BUILD, "urlopen") as fetch, self.assertRaises(ValueError):
            BUILD.bootstrap_args(json.dumps(lock).encode())
        fetch.assert_not_called()


class ScraperBuildRetryTests(unittest.TestCase):
    def run_attempts(self, *results: tuple[int, str]) -> tuple[int, Mock, Mock]:
        runner = Mock(
            side_effect=[subprocess.CompletedProcess([], code, output) for code, output in results]
        )
        sleeper = Mock()
        with contextlib.redirect_stderr(io.StringIO()):
            code = BUILD.build_with_retry(runner=runner, sleeper=sleeper)
        return code, runner, sleeper

    def test_success_needs_only_one_attempt(self) -> None:
        code, runner, sleeper = self.run_attempts((0, "done"))
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_count, 1)
        sleeper.assert_not_called()

    def test_known_canonical_503_body_is_retried_then_must_build_successfully(self) -> None:
        code, runner, sleeper = self.run_attempts((1, TRANSIENT_DIGEST), (0, "done"))
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_count, 2)
        sleeper.assert_called_once_with(20)

    def test_signal_termination_is_not_retried_even_after_transient_output(self) -> None:
        for status in (-15, 130, 137, 143):
            with self.subTest(status=status):
                code, runner, sleeper = self.run_attempts((status, TRANSIENT_DIGEST))
                self.assertEqual(code, status)
                self.assertEqual(runner.call_count, 1)
                sleeper.assert_not_called()

    def test_exhaustion_preserves_docker_failure_status(self) -> None:
        code, runner, sleeper = self.run_attempts(*[(17, TRANSIENT_DIGEST)] * 3)
        self.assertEqual(code, 17)
        self.assertEqual(runner.call_count, 3)
        self.assertEqual([call.args[0] for call in sleeper.call_args_list], [20, 40])

    def test_other_digest_mismatches_and_assertions_are_not_retried(self) -> None:
        for output in (
            TRANSIENT_DIGEST.replace(BUILD.CANONICAL_503_SHA256, "b" * 64),
            "AssertionError\nERROR: process python assertion "
            "did not complete successfully: exit code: 1",
            "ERROR: failed to fetch https://example.test/package: 404 Not Found",
            "ERROR: failed to fetch https://example.test/package: 401 Unauthorized",
            "ERROR: failed to build: context canceled",
            "ERROR: process apt-get failed with exit code 100",
            "ERROR: process test 'https://example.test HTTP 503' "
            "did not complete successfully: exit code: 1",
            TRANSIENT_DIGEST + "ERROR: process python assertion failed\n",
            TRANSIENT_DIGEST + f"ERROR: digest mismatch sha256:{'b' * 64}: sha256:{'a' * 64}\n",
        ):
            with self.subTest(output=output):
                code, runner, sleeper = self.run_attempts((7, output))
                self.assertEqual(code, 7)
                self.assertEqual(runner.call_count, 1)
                sleeper.assert_not_called()

    def test_nontransient_failure_after_a_retry_stops_immediately(self) -> None:
        code, runner, sleeper = self.run_attempts(
            (1, TRANSIENT_DIGEST), (9, "ERROR: image assertion failed")
        )
        self.assertEqual(code, 9)
        self.assertEqual(runner.call_count, 2)
        sleeper.assert_called_once_with(20)

    def test_explicit_upstream_http_errors_are_retryable(self) -> None:
        for status in ("502 Bad Gateway", "503 Service Unavailable", "504 Gateway Timeout"):
            with self.subTest(status=status):
                output = (
                    "ERROR: failed to solve: unexpected status code "
                    f"https://snapshot.ubuntu.com/a: {status}"
                )
                self.assertTrue(BUILD.transient_download_failure(output))
                apt_output = (
                    f"#16 1.0 E: Failed to fetch https://snapshot.ubuntu.com/a {status}\n"
                    "#16 1.0 E: Some index files failed to download.\n"
                    '#16 ERROR: process "/bin/sh -c apt-get update" '
                    "did not complete successfully: exit code: 100\n"
                )
                self.assertTrue(BUILD.transient_download_failure(apt_output))

    def test_real_apt_503_spacing_retries_the_failed_download(self) -> None:
        # Captured from the failed Ubuntu image update's APT/BuildKit output.
        output = (
            "#16 482.8 E: Failed to fetch "
            "https://snapshot.ubuntu.com/ubuntu/20261001T180000Z/"
            "dists/resolute-security/InRelease  503  Service Unavailable "
            "[IP: 185.125.189.37 443]\n"
            "#16 482.8 E: Some index files failed to download. "
            "They have been ignored, or old ones used instead.\n"
            '#16 ERROR: process "/bin/sh -c apt-get --error-on=any update" '
            "did not complete successfully: exit code: 100\n"
            "ERROR: failed to build: failed to solve: process "
            '"/bin/sh -c apt-get --error-on=any update" '
            "did not complete successfully: exit code: 100\n"
        )
        code, runner, sleeper = self.run_attempts((1, output), (0, "done"))
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_count, 2)
        sleeper.assert_called_once_with(20)
        self.assertFalse(
            BUILD.transient_download_failure(
                output + "E: Failed to fetch https://snapshot.ubuntu.com/other 404 Not Found\n"
            )
        )

    def test_mirror_list_archive_503_is_retried_but_mixed_errors_are_not(self) -> None:
        output = (
            "#19 117.8 E: Failed to fetch mirror+file:/etc/apt/ubuntu-20261204T000000Z.mirrors/"
            "pool/main/g/glibc/libc6-dev_2.43-2ubuntu2.7_amd64.deb  503  Service Unavailable "
            "[IP: 185.125.189.36 443]\n"
            "#19 117.8 E: Unable to fetch some archives, maybe run apt update?\n"
            '#19 ERROR: process "/bin/sh -c apt-get install build-essential" '
            "did not complete successfully: exit code: 100\n"
        )
        code, runner, sleeper = self.run_attempts((1, output), (0, "done"))
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_count, 2)
        sleeper.assert_called_once_with(20)
        self.assertFalse(BUILD.transient_download_failure(output + "E: Hash Sum mismatch\n"))
        self.assertFalse(
            BUILD.transient_download_failure(
                output.replace("503  Service Unavailable", "404 Not Found")
            )
        )

    def test_ecr_manifest_rate_limit_is_retried_without_changing_the_image(self) -> None:
        # The two error lines emitted by the October 16 security workflow.
        detail = (
            "failed to copy: httpReadSeeker: failed open: unexpected status code "
            "https://public.ecr.aws/v2/ubuntu/ubuntu/manifests/sha256:"
            + "a" * 64
            + ": 429 Too Many Requests - Server message: toomanyrequests: Data limit exceeded"
        )
        output = (
            f"#2 ERROR: {detail}\n"
            "ERROR: failed to build: failed to solve: public.ecr.aws/ubuntu/ubuntu:26.04: "
            f"failed to resolve source metadata: {detail}\n"
        )
        code, runner, sleeper = self.run_attempts((1, output), (0, "done"))
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_count, 2)
        sleeper.assert_called_once_with(20)
        self.assertFalse(
            BUILD.transient_download_failure(
                output.replace("429 Too Many Requests", "403 Forbidden")
            )
        )
        self.assertFalse(
            BUILD.transient_download_failure(output + "ERROR: image assertion failed\n")
        )

    def test_an_http_status_in_ordinary_build_output_does_not_trigger_retry(self) -> None:
        self.assertFalse(BUILD.transient_download_failure("test fixture HTTP 503"))
        self.assertFalse(
            BUILD.transient_download_failure("HTTP 503\nERROR: image assertion failed")
        )

    def test_run_build_streams_output_and_preserves_process_status(self) -> None:
        output = io.StringIO()
        command = [sys.executable, "-c", "import sys; print('build output'); sys.exit(23)"]
        with patch.object(BUILD, "BUILD_COMMAND", command), contextlib.redirect_stdout(output):
            result = BUILD.run_build()
        self.assertEqual(result.returncode, 23)
        self.assertEqual(result.stdout, "build output\n")
        self.assertEqual(output.getvalue(), "build output\n")


if __name__ == "__main__":
    unittest.main()
