import json
import os
import unittest
from threading import Event
from unittest.mock import MagicMock, Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from function.common import version_policy


POLICY_DATA = {
    "latest_release_directory": "FAA-v3.10.0 2026-11-26 19-30-39",
    "minimum_supported_version": "v3.10.0",
}


class VersionPolicyTest(unittest.TestCase):
    def test_compares_only_three_version_numbers(self):
        policy = version_policy.VersionPolicy.parse(POLICY_DATA)
        for suffix in ("", "-GPU", "-beta.1", "-custom", "+build.2"):
            with self.subTest(suffix=suffix):
                self.assertTrue(policy.requires_update(f"v3.9.20{suffix}"))
                self.assertFalse(policy.requires_update(f"v3.10.0{suffix}"))
                self.assertFalse(policy.requires_update(f"v3.10.1{suffix}"))
        self.assertFalse(policy.requires_update("3.10.0"))

    def test_rejects_bad_or_impossible_policy_and_accepts_disabled_minimum(self):
        for overrides in (
            {"minimum_supported_version": "v3.10.1"},
            {"minimum_supported_version": "v3.10.0-rc.1"},
            {"minimum_supported_version": False},
            {"latest_release_directory": "../../thing"},
            {"latest_release_directory": "FAA-v3.10.0 2026-02-30 19-30-39"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                version_policy.VersionPolicy.parse(POLICY_DATA | overrides)
        with self.assertRaises(ValueError):
            version_policy.VersionPolicy.parse({"latest_release_directory": POLICY_DATA["latest_release_directory"]})
        with self.assertRaises(ValueError):
            version_policy.version_key("dev")
        disabled = version_policy.VersionPolicy.parse(POLICY_DATA | {"minimum_supported_version": None})
        self.assertFalse(disabled.requires_update("v1.0.0"))

    def test_recent_check_expires_at_24_hours_and_rejects_future_timestamps(self):
        expires_at = 100 + version_policy.CHECK_INTERVAL_SECONDS
        self.assertTrue(version_policy.check_is_recent(100, expires_at - 1))
        self.assertFalse(version_policy.check_is_recent(100, expires_at))
        self.assertFalse(version_policy.check_is_recent(100, 99))
        self.assertFalse(version_policy.check_is_recent(True, 100))


class DownloadVersionPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def download_response(self, content, status=200):
        owner = QtCore.QObject()
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = status
        response.iter_content.return_value = [content]
        result = Mock()
        with patch.object(version_policy.requests, "get", return_value=response) as get:
            version_policy.download_version_policy(owner, result)
            for _ in range(50):
                if result.called:
                    break
                QTest.qWait(20)
        self.assertTrue(get.call_args.args[0].startswith("https://"))
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        response.__exit__.assert_called_once()
        return result

    def test_reads_valid_https_response(self):
        result = self.download_response(json.dumps(POLICY_DATA).encode())
        result.assert_called_once_with(version_policy.VersionPolicy.parse(POLICY_DATA), None)

    def test_rejects_redirect_and_non_json(self):
        for status, content in ((302, b""), (200, b"not json")):
            with self.subTest(status=status):
                result = self.download_response(content, status)
                result.assert_called_once()
                self.assertIsNone(result.call_args.args[0])
                self.assertTrue(result.call_args.args[1])

    def test_cancels_oversized_body_and_calls_back_once(self):
        result = self.download_response(b" " * (version_policy.MAX_POLICY_BYTES + 1))
        result.assert_called_once_with(None, "版本规则超出大小限制")

    def test_total_deadline_cancels_even_without_a_response(self):
        owner = QtCore.QObject()
        result = Mock()
        release = Event()

        def late_error(*args, **kwargs):
            release.wait(1)
            raise version_policy.requests.exceptions.ConnectionError("迟到的结果")

        with patch.object(version_policy, "DOWNLOAD_TIMEOUT_MS", 20), \
                patch.object(version_policy.requests, "get", side_effect=late_error):
            version_policy.download_version_policy(owner, result)
            QTest.qWait(100)
            release.set()
            QTest.qWait(100)
        result.assert_called_once_with(None, "下载超过 10 秒")


if __name__ == "__main__":
    unittest.main()
