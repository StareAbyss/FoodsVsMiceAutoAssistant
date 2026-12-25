"""轨道强化上传的协议与队列回归。所有 HTTP 请求均为 mock。"""

import ast
import builtins
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import UUID

import requests

from function.card_enhancer.runtime import statistics_upload as upload
from function.card_enhancer.ui.enhancement_statistics import CardSnapshot, EnhancementRecord


NOW = 1798000000123
TEST_BASE = "https://card.example.org"


def example_event(**changes):
    event = EnhancementRecord(
        main=CardSnapshot("示例主卡-0", 7, False, "good"),
        subs=(CardSnapshot("示例副卡-0", 6, True, "medium"), None,
              CardSnapshot("示例副卡-0", 6, True, "medium")),
        result=False, clover_name="3级四叶草", clover_bound=True,
        original_success_rate=32.5, extra_success_rate=3.25,
    )
    return replace(event, **changes)


class CardEnhancerUploadTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sender = upload.UploadQueue(TEST_BASE, "test-only", self.root)
        self.sender.directory.mkdir(parents=True)
        self.send = self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send"))
        self.sleep = self.enterContext(patch.object(upload.time, "sleep"))
        self.warn = self.enterContext(patch.object(upload, "_warn"))

    def response(self, status, **body):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode("utf8")
        return response

    def pending(self, sender=None):
        sender = sender or self.sender
        with upload.RunUploads(sender) as run:
            run.append(example_event(), NOW)
        return sender._jobs.get_nowait()

    def test_fields_and_optional_validation(self):
        for name, bound, grade in (("3级四叶草", True, 3), ("3级四叶草", False, 3), ("未知", True, None)):
            with self.subTest(name=name, bound=bound):
                record = upload.upload_record(example_event(clover_name=name, clover_bound=bound), NOW)
                self.assertEqual(record["时间戳"], NOW)
                self.assertEqual(record["主卡"], {"名称": "示例主卡", "星级": 7, "卡质": 2, "绑定": 0})
                self.assertEqual(record["副卡"], [{"名称": "示例副卡", "星级": 6, "卡质": 1, "绑定": 1}]*2)
                self.assertEqual(record["四叶草"], grade)
                self.assertEqual(record["四叶草绑定"], int(bound))
                self.assertIs(type(record["四叶草绑定"]), int)
                self.assertEqual((record["成功率"], record["额外成功率"], record["成功"]), (32.5, 3.25, 0))
                self.assertTrue(upload._valid_record(record))
        unused = upload.upload_record(example_event(clover_name=None, clover_bound=None), NOW)
        self.assertNotIn("四叶草绑定", unused)
        self.assertEqual(unused["四叶草"], 0)
        self.assertTrue(upload._valid_record(unused))
        unknown = SimpleNamespace(**vars(example_event()))
        unknown.clover_bound = None
        self.assertIsNone(upload.upload_record(unknown, NOW)["四叶草绑定"])
        row = upload.upload_record(example_event(), NOW)
        for value in (True, False, "1", 2, -1, 1.0):
            self.assertFalse(upload._valid_record(dict(row, 四叶草绑定=value)))
        for value in (0, 1):
            self.assertFalse(upload._valid_record(dict(row, 四叶草=0, 四叶草绑定=value)))
        self.assertTrue(upload._valid_record(dict(row, 四叶草=0, 四叶草绑定=None)))
        row.pop("四叶草绑定")
        row.pop("额外成功率")
        self.assertTrue(upload._valid_record(row))
        self.assertFalse(upload._valid_record(dict(row, 成功率=None, 额外成功率=2)))
        self.assertFalse(upload._valid_record(dict(row, 账号="不属于接口")))
        self.assertIsNone(upload.upload_record(example_event(result=None), NOW))

    def test_batches_preserve_order_and_flush_only_confirmed_records(self):
        with upload.RunUploads(self.sender):
            pass
        self.assertTrue(self.sender._jobs.empty())
        with self.assertRaises(InterruptedError):
            with upload.RunUploads(self.sender) as run:
                for i in range(2350):
                    run.append(example_event(), NOW+i)
                run.append(example_event(result=None), NOW+2350)
                self.assertEqual(self.sender._jobs.qsize(), 2)
                raise InterruptedError()
        batches = [json.loads(self.sender._jobs.get_nowait().read_bytes()) for _ in range(3)]
        self.assertEqual([len(b["记录"]) for b in batches], [1000, 1000, 350])
        self.assertEqual([row["时间戳"] for b in batches for row in b["记录"]], list(range(NOW, NOW+2350)))
        self.assertEqual(len({b["批次ID"] for b in batches}), 3)
        self.assertTrue(all(UUID(b["批次ID"]).version == 4 and b["版本号"] == upload.EXTRA.VERSION for b in batches))

    def test_legacy_batch_retries_original_bytes_until_matching_ack(self):
        path = self.pending()
        batch = json.loads(path.read_bytes())
        batch["记录"][0].pop("四叶草绑定")
        payload = json.dumps(batch, ensure_ascii=False, indent=2).encode("utf8")
        path.write_bytes(payload)
        limited = self.response(429)
        limited.headers["Retry-After"] = "11"
        self.send.side_effect = [limited, requests.Timeout(), self.response(503),
                                 self.response(200, success=1, batch_id=path.stem, processed=1, duplicate=1)]
        self.sender._send(path)
        self.assertFalse(path.exists())
        self.assertEqual(self.sleep.call_args_list, [call(11), call(15), call(60)])
        for args, kwargs in self.send.call_args_list:
            request = args[0]
            self.assertEqual(request.body, payload)
            self.assertTrue(request.headers.get("X-FAA-Key") == "test-only")
            self.assertEqual(kwargs["timeout"], (5, 30))
            self.assertNotIn("四叶草绑定", json.loads(request.body)["记录"][0])

    def test_failure_and_rejected_cache_remain_original(self):
        path = self.pending()
        original = path.read_bytes()
        self.send.side_effect = [
            self.response(200, success=True, batch_id=path.stem, processed=1),
            self.response(200, success=1, batch_id=path.stem, processed=True),
            self.response(200, success=1, batch_id="wrong", processed=1),
            self.response(200, success=1, batch_id=path.stem, processed=2),
        ]
        self.sender._send(path)
        self.assertEqual(path.read_bytes(), original)
        self.send.side_effect = None
        self.send.return_value = self.response(422, success=0, field="记录[0].四叶草绑定")
        self.sender._send(path)
        self.assertEqual(path.with_suffix(".422.rejected").read_bytes(), original)
        self.assertFalse(path.exists())
        path = self.pending()
        original = path.read_bytes()
        self.send.return_value = self.response(403)
        self.sender._send(path)
        self.assertTrue(self.sender.paused)
        self.assertEqual(path.read_bytes(), original)

    def test_configured_requests_use_header_only(self):
        with patch.dict(os.environ, FAA_BASE_URL=TEST_BASE, FAA_UPLOAD_KEY="test-only-config"), \
                patch.object(upload, "_sender", None), \
                patch.object(upload, "enhancer_data_dir", return_value=self.root), \
                patch.object(upload.threading.Thread, "start") as start:
            sender = upload.start_uploads()
            self.assertIsNotNone(sender)
            self.assertEqual(sender.url, TEST_BASE + "/api/faa/data")
            self.assertEqual(start.call_count, 1)
            self.assertIs(upload.start_uploads(), sender)
            path = self.pending(sender)
            self.send.return_value = self.response(200, success=1, batch_id=path.stem, processed=1)
            sender._send(path)
            self.assertFalse(path.exists())
            self.assertEqual(self.send.call_count, 1)
            request = self.send.call_args.args[0]
            self.assertEqual(request.headers.get("X-FAA-Key"), "test-only-config")
            self.assertNotIn(b"test-only-config", request.body)
            self.assertNotIn(TEST_BASE.encode(), request.body)

    def test_default_config_environment_override_and_explicit_disable(self):
        with patch.object(upload, "enhancer_data_dir", return_value=self.root), \
                patch.object(upload.threading.Thread, "start") as start:
            with patch.dict(os.environ), patch.object(upload, "_sender", None):
                os.environ.pop("FAA_BASE_URL", None)
                os.environ.pop("FAA_UPLOAD_KEY", None)
                sender = upload.start_uploads()
                self.assertIsNotNone(sender)
                self.assertTrue(sender.url == upload.DEFAULT_BASE_URL.rstrip("/") + "/api/faa/data",
                                "默认地址不匹配")
                self.assertTrue(sender._key == upload.DEFAULT_UPLOAD_KEY and bool(sender._key),
                                "默认客户端标识不匹配")
            with patch.dict(os.environ, FAA_BASE_URL=TEST_BASE, FAA_UPLOAD_KEY="test-override"), \
                    patch.object(upload, "_sender", None):
                sender = upload.start_uploads()
                self.assertIsNotNone(sender)
                self.assertEqual(sender.url, TEST_BASE + "/api/faa/data")
                self.assertTrue(sender._key == "test-override")
            with patch.dict(os.environ), patch.object(upload, "_sender", None):
                os.environ.pop("FAA_BASE_URL", None)
                os.environ["FAA_UPLOAD_KEY"] = "test-key-only"
                sender = upload.start_uploads()
                self.assertIsNotNone(sender)
                self.assertTrue(sender.url == upload.DEFAULT_BASE_URL.rstrip("/") + "/api/faa/data",
                                "仅覆盖标识时默认地址丢失")
                self.assertTrue(sender._key == "test-key-only")
            with patch.dict(os.environ, FAA_BASE_URL=TEST_BASE), patch.object(upload, "_sender", None):
                os.environ.pop("FAA_UPLOAD_KEY", None)
                self.assertIsNone(upload.start_uploads(), "自定义站点不应继承正式默认标识")
            with patch.dict(os.environ, FAA_UPLOAD_KEY=""), patch.object(upload, "_sender", None):
                os.environ.pop("FAA_BASE_URL", None)
                self.assertIsNone(upload.start_uploads(), "显式清空标识应禁用上传")
            with patch.dict(os.environ, FAA_BASE_URL="", FAA_UPLOAD_KEY=""), \
                    patch.object(upload, "_sender", None):
                self.assertIsNone(upload.start_uploads())
            with patch.dict(os.environ, FAA_BASE_URL="http://card.example.org", FAA_UPLOAD_KEY="test-invalid"), \
                    patch.object(upload, "_sender", None):
                self.assertIsNone(upload.start_uploads())
            self.assertEqual(start.call_count, 3)
            self.assertEqual(self.send.call_count, 0)
            self.assertTrue(all(upload.DEFAULT_UPLOAD_KEY not in str(c) for c in self.warn.call_args_list),
                            "错误日志不应包含客户端标识")

    def test_actual_startup_schedules_upload_initialization_without_env(self):
        source = Path(__file__).resolve().parents[1] / "function/faa_main.py"
        tree = ast.parse(source.read_bytes())
        controller = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "StartupController")
        method = next(n for n in controller.body if isinstance(n, ast.FunctionDef) and n.name == "start")
        method.decorator_list = []
        scheduled, actual_main = Mock(), Mock()
        modules = {
            "function.globals.g_resources": SimpleNamespace(),
            "function.core.qmw_3_service": SimpleNamespace(faa_start_main=actual_main),
            "function.common.update_state": SimpleNamespace(detect_local_state=Mock()),
            "function.globals.get_paths": SimpleNamespace(PATHS={"root": str(self.root)}),
            "function.card_enhancer.paths": SimpleNamespace(enhancer_plan_dir=Mock()),
            "function.card_enhancer.runtime.statistics_upload": SimpleNamespace(start_uploads=upload.start_uploads),
        }

        def fake_import(name, *args, **kwargs):
            return modules[name]

        ns = {"__builtins__": dict(vars(builtins), __import__=fake_import),
              "Path": Path, "os": os, "QtCore": SimpleNamespace(QTimer=SimpleNamespace(singleShot=scheduled)),
              "QMessageBox": Mock(), "traceback": Mock()}
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), ns)
        fake = SimpleNamespace(_begin_stage=Mock(), app=Mock(), loading=Mock())
        with patch.dict(os.environ):
            os.environ.pop("FAA_BASE_URL", None)
            os.environ.pop("FAA_UPLOAD_KEY", None)
            ns["start"](fake)
        actual_main.assert_called_once()
        fake.app.quit.assert_not_called()
        scheduled.assert_called_once_with(0, upload.start_uploads)


if __name__ == "__main__":
    unittest.main()
