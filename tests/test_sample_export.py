#!/usr/bin/env python3
"""单机采集明细：一行一个采样点，不受趋势接口 2000 条上限限制。"""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import urlopen

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from center import api as api_mod
from center.export_labels import field_guide_text
from center.sample_export import download_filename, format_beijing
from center.server import make_handler
from center.storage import SAMPLE_EXPORT_MAX_ROWS, Storage
from http.server import ThreadingHTTPServer


def _post(storage: Storage, body: dict) -> None:
    code, payload = api_mod.handle_metrics_post(
        storage, json.dumps(body).encode("utf-8")
    )
    if code != 200:
        raise AssertionError((code, payload))


def _rows(text: str):
    return list(csv.reader(io.StringIO(text)))


class HostSampleExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(
            os.path.join(self.tmp.name, "t.db"),
            offline_seconds=90,
            retention_days=7,
        )
        self.now = int(time.time())
        self.host = "192.168.198.106"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _sample(self, ts: int, cpu: float, backfill: bool = False, **extra) -> dict:
        system = {
            "cpu_percent": cpu,
            "cpu_count": 48,
            "cpu_freq_mhz": 1270.9,
            "cpu_freq_max_mhz": 2200.0,
            "mem_percent": 4.08,
            "mem_used_mb": 5256.0,
            "mem_total_mb": 128782.3,
            "disk_percent": 91.5,
            "disk_used_gb": 4739.35,
            "disk_total_gb": 7332.4,
            "disk_read_mbps": 0.0,
            "disk_write_mbps": 2.287,
            "disk_io_util_percent": 11.73,
            "load1": 0.21,
            "load5": 0.2,
            "load15": 0.25,
            "net_rx_mbps": 0.058,
            "net_tx_mbps": 0.0,
            "net_rated_mbps": 1000,
            "net_link_mbps": 1000,
            "net_rx_percent": 0.01,
            "net_tx_percent": 0.0,
            "primary_ip": "192.168.198.106",
            "disks": [
                {
                    "mount": "/",
                    "percent": 91.5,
                    "used_gb": 3354.46,
                    "total_gb": 3665.96,
                    "device": "UNIQUEDEV",
                    "fstype": "ext4",
                },
                {
                    "mount": "/mnt/bak",
                    "percent": 37.77,
                    "used_gb": 1384.88,
                    "total_gb": 3666.45,
                },
            ],
            "disk_io": [
                {
                    "name": "sda",
                    "read_mbps": 0.0,
                    "write_mbps": 0.672,
                    "util_percent": 1.98,
                    "await": 9,
                },
                {
                    "name": "sdb",
                    "read_mbps": 0.0,
                    "write_mbps": 1.615,
                    "util_percent": 11.73,
                },
            ],
        }
        system.update(extra.get("system") or {})
        body = {
            "host_id": extra.get("host_id", self.host),
            "hostname": extra.get("hostname", "gpu106"),
            "host_type": "gpu",
            "timestamp": ts,
            "system": system,
            "gpus": extra.get(
                "gpus",
                [
                    {
                        "index": 0,
                        "uuid": "GPU-UUID-SHOULD-NOT-EXPORT",
                        "util_percent": 0.0,
                        "temp_c": 41.0,
                        "mem_used_mb": 18.0,
                        "mem_total_mb": 24576.0,
                        "power_w": 23.93,
                        "power_limit_w": 350.0,
                    },
                    {
                        "index": 1,
                        "util_percent": 0.0,
                        "temp_c": 45.0,
                        "mem_percent": 0.07,
                        "mem_used_mb": 18.0,
                        "mem_total_mb": 24576.0,
                        "power_w": 23.6,
                        "power_limit_w": 350.0,
                    },
                ],
            ),
            "npus": extra.get(
                "npus",
                [
                    {
                        "index": 0,
                        "name": "SHOULD-NOT-BE-A-COLUMN-NAME",
                        "util_percent": 3.5,
                        "temp_c": 40,
                        "mem_percent": 13.5,
                        "mem_used_mb": 100,
                        "mem_total_mb": 800,
                        "power_w": 12,
                        "health": "OK",
                    }
                ],
            ),
        }
        if backfill:
            body["backfill"] = True
        return body

    def test_window_exports_each_sample_with_stored_fields(self) -> None:
        ts0 = self.now - 180
        ts1 = self.now - 165
        ts_null = self.now - 150
        outside = self.now - 4000
        _post(self.storage, self._sample(ts0, 0.1, backfill=False))
        _post(self.storage, self._sample(ts1, 0.0, backfill=True))
        _post(self.storage, self._sample(ts_null, 1.5, backfill=False))
        _post(self.storage, self._sample(outside, 66.6))
        _post(
            self.storage,
            self._sample(ts0 + 5, 77.7, host_id="other-host", hostname="other"),
        )
        received = ts0 + 30
        conn = sqlite3.connect(self.storage.db_path)
        try:
            conn.execute(
                "UPDATE metrics_history SET received_at=? WHERE host_id=? AND ts=?",
                (received, self.host, ts0),
            )
            conn.execute(
                """
                UPDATE metrics_history
                SET backfill=NULL, received_at=NULL
                WHERE host_id=? AND ts=?
                """,
                (self.host, ts_null),
            )
            conn.commit()
        finally:
            conn.close()

        code, payload = api_mod.handle_export_host_samples_csv(
            self.storage,
            self.host,
            "from_ts=%s&to_ts=%s" % (ts0, ts_null),
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["count"], 3)
        self.assertFalse(payload["truncated"])
        self.assertEqual(payload["filename"], "host-samples-192.168.198.106.csv")
        rows = _rows(payload["csv"])
        self.assertEqual(len(rows), 4)
        header = rows[0]
        index = {name: pos for pos, name in enumerate(header)}

        def cell(row, name):
            return row[index[name]]

        self.assertLess(index["主机标识"], index["采集时间（北京时间）"])
        self.assertLess(index["磁盘总量（GB）"], index["挂载 / 占用率（%）"])
        self.assertLess(index["挂载 / 总量（GB）"], index["挂载 /mnt/bak 占用率（%）"])
        self.assertLess(index["挂载 /mnt/bak 总量（GB）"], index["磁盘读取速率（Mbps）"])
        self.assertLess(index["磁盘I/O利用率（%）"], index["sda 读取速率（Mbps）"])
        self.assertLess(index["sdb I/O利用率（%）"], index["1分钟负载"])
        self.assertLess(index["15分钟负载"], index["网络接收速率（Mbps）"])
        self.assertLess(index["网络发送占额定（%）"], index["GPU0 利用率（%）"])
        self.assertLess(index["GPU0 功耗上限（W）"], index["GPU1 利用率（%）"])
        self.assertLess(index["GPU1 功耗上限（W）"], index["NPU0 利用率（%）"])
        self.assertIn("NPU0 健康状态", index)
        self.assertIn("5分钟负载", index)
        self.assertIn("网络链路带宽（Mbps）", index)
        joined = ",".join(header)
        for banned in (
            "UNIQUEDEV",
            "GPU-UUID",
            "primary_ip",
            "await",
            "SHOULD-NOT-BE-A-COLUMN-NAME",
            "集群汇总",
            "P95",
            "繁忙占比",
            "fstype",
        ):
            self.assertNotIn(banned, joined)

        first, second, third = rows[1], rows[2], rows[3]
        self.assertEqual(cell(first, "主机标识"), self.host)
        self.assertEqual(cell(first, "主机名"), "gpu106")
        self.assertEqual(cell(first, "采集时间（北京时间）"), format_beijing(ts0))
        self.assertNotEqual(
            cell(first, "采集时间（北京时间）"),
            datetime.fromtimestamp(ts0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.assertEqual(cell(first, "入库时间（北京时间）"), format_beijing(received))
        self.assertEqual(cell(first, "补报"), "否")
        self.assertEqual(cell(second, "补报"), "是")
        self.assertEqual(cell(second, "采集时间（北京时间）"), format_beijing(ts1))
        self.assertEqual(cell(third, "补报"), "否")
        self.assertEqual(cell(third, "入库时间（北京时间）"), "")
        self.assertEqual(cell(first, "CPU利用率（%）"), "0.1")
        self.assertEqual(cell(second, "CPU利用率（%）"), "0.0")
        self.assertEqual(cell(third, "CPU利用率（%）"), "1.5")
        self.assertEqual(cell(first, "CPU核数"), "48")
        self.assertEqual(cell(first, "CPU频率（MHz）"), "1270.9")
        self.assertEqual(cell(first, "磁盘读取速率（Mbps）"), "0.0")
        self.assertEqual(cell(first, "挂载 / 占用率（%）"), "91.5")
        self.assertEqual(cell(first, "挂载 /mnt/bak 已用（GB）"), "1384.88")
        self.assertEqual(cell(first, "sda 写入速率（Mbps）"), "0.672")
        self.assertEqual(cell(first, "sdb I/O利用率（%）"), "11.73")
        self.assertEqual(cell(first, "load1") if "load1" in index else cell(first, "1分钟负载"), "0.21")
        self.assertEqual(cell(first, "网络额定带宽（Mbps）"), "1000")
        self.assertEqual(cell(first, "GPU0 显存已用（MB）"), "18.0")
        self.assertEqual(cell(first, "GPU0 显存总量（MB）"), "24576.0")
        self.assertEqual(cell(first, "GPU0 显存利用率（%）"), "")
        self.assertEqual(cell(first, "GPU0 功耗（W）"), "23.93")
        self.assertEqual(cell(first, "GPU1 显存利用率（%）"), "0.07")
        self.assertEqual(cell(first, "GPU1 功耗上限（W）"), "350.0")
        self.assertEqual(cell(first, "NPU0 健康状态"), "OK")
        self.assertEqual(cell(first, "NPU0 显存利用率（%）"), "13.5")
        flat = "\n".join(",".join(row) for row in rows)
        self.assertNotIn("66.6", flat)
        self.assertNotIn("77.7", flat)
        self.assertNotIn("other-host", flat)

    def test_more_than_2000_points_are_not_truncated(self) -> None:
        host = "bulk-host"
        _post(
            self.storage,
            {
                "host_id": host,
                "hostname": "bulk",
                "host_type": "cpu",
                "timestamp": self.now,
                "system": {"cpu_percent": 99, "load1": -1, "mem_used_mb": -1},
            },
        )
        base = self.now - 200000
        step = 15
        count = 2001
        conn = sqlite3.connect(self.storage.db_path)
        try:
            conn.executemany(
                """
                INSERT INTO metrics_history
                    (host_id, ts, payload, received_at, backfill)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        host,
                        base + i * step,
                        json.dumps(
                            {
                                "system": {
                                    "cpu_percent": 12,
                                    "load1": i,
                                    "mem_used_mb": i,
                                },
                                "gpus": [],
                                "npus": [],
                            }
                        ),
                        base + i * step,
                        1 if i == 5 else 0,
                    )
                    for i in range(count)
                ],
            )
            conn.commit()
        finally:
            conn.close()
        from_ts = base
        to_ts = base + (count - 1) * step
        query = "from_ts=%s&to_ts=%s&limit=5000" % (from_ts, to_ts)
        hist_code, hist = api_mod.handle_host_history(self.storage, host, query)
        self.assertEqual(hist_code, 200)
        self.assertEqual(len(hist["points"]), 2000)
        self.assertNotIn("mem_used_mb", hist["points"][0])
        self.assertEqual(hist["points"][0]["load1"], 1)
        self.assertEqual(hist["points"][-1]["load1"], count - 1)

        code, payload = api_mod.handle_export_host_samples_csv(
            self.storage, host, query
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["count"], count)
        self.assertFalse(payload["truncated"])
        self.assertLess(count, SAMPLE_EXPORT_MAX_ROWS)
        rows = _rows(payload["csv"])
        self.assertEqual(len(rows), count + 1)
        header = rows[0]
        load_at = header.index("1分钟负载")
        mem_at = header.index("内存已用（MB）")
        flag_at = header.index("补报")
        self.assertEqual(rows[1][load_at], "0")
        self.assertEqual(rows[1][mem_at], "0")
        self.assertEqual(rows[-1][load_at], str(count - 1))
        self.assertEqual(rows[-1][mem_at], str(count - 1))
        self.assertEqual(rows[1][flag_at], "否")
        self.assertEqual(rows[6][flag_at], "是")
        self.assertNotIn("99", rows[1])

    def test_empty_window_is_header_only_and_missing_host_is_404(self) -> None:
        _post(self.storage, self._sample(self.now - 10, 3))
        code, payload = api_mod.handle_export_host_samples_csv(
            self.storage,
            self.host,
            "from_ts=%s&to_ts=%s" % (self.now - 5000, self.now - 4000),
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["count"], 0)
        rows = _rows(payload["csv"])
        self.assertEqual(len(rows), 1)
        self.assertIn("采集时间（北京时间）", rows[0])
        self.assertIn("补报", rows[0])
        self.assertNotIn("挂载 / 占用率（%）", rows[0])

        code, missing = api_mod.handle_export_host_samples_csv(
            self.storage, "missing-host", "minutes=60"
        )
        self.assertEqual(code, 404)
        self.assertEqual(missing["error"], "主机不存在")

        code, bad = api_mod.handle_export_host_samples_csv(
            self.storage, self.host, "from_ts=%s" % (self.now - 100,)
        )
        self.assertEqual(code, 400)

    def test_export_does_not_compute_period_stats(self) -> None:
        _post(self.storage, self._sample(self.now - 20, 4))

        def boom(*_args, **_kwargs):
            raise AssertionError("明细导出不应计算时段统计或走趋势接口")

        self.storage.cluster_period_stats = boom
        self.storage.host_period_stats = boom
        self.storage.host_history = boom
        code, payload = api_mod.handle_export_host_samples_csv(
            self.storage, self.host, "minutes=60"
        )
        self.assertEqual(code, 200)
        self.assertEqual(payload["count"], 1)
        self.assertIn("4", payload["csv"])

    def test_summary_and_snapshot_exports_stay(self) -> None:
        _post(self.storage, self._sample(self.now - 20, 4))
        code, text = api_mod.handle_export_period_csv(self.storage, "minutes=60")
        self.assertEqual(code, 200)
        self.assertIn("集群汇总", text)
        self.assertIn("范围", text.splitlines()[0])
        code, hosts = api_mod.handle_export_csv(self.storage)
        self.assertEqual(code, 200)
        self.assertIn("主机标识", hosts.splitlines()[0])
        guide = field_guide_text()
        self.assertIn("/api/v1/hosts/{host_id}/samples.csv", guide)
        self.assertIn("2000", guide)
        code, fields = api_mod.handle_export_host_samples_fields_csv()
        self.assertEqual(code, 200)
        self.assertIn("采集时间（北京时间）", fields)
        self.assertIn("挂载 {路径} 占用率（%）", fields)
        self.assertEqual(download_filename("中文 主机/名"), "host-samples.csv")

    def test_http_download_is_utf8_bom(self) -> None:
        _post(self.storage, self._sample(self.now - 30, 5))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.storage, ""))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base = "http://127.0.0.1:%s" % httpd.server_address[1]
            path = "/api/v1/hosts/%s/samples.csv?minutes=60" % self.host
            with urlopen(base + path, timeout=10) as resp:
                body = resp.read()
                disposition = resp.headers.get("Content-Disposition") or ""
            self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
            text = body.decode("utf-8-sig")
            self.assertIn("采集时间（北京时间）", text)
            self.assertIn("5", text)
            self.assertIn("host-samples-192.168.198.106.csv", disposition)
            with urlopen(base + "/api/v1/export/host-samples-fields.csv", timeout=5) as resp:
                fields = resp.read()
            self.assertTrue(fields.startswith(b"\xef\xbb\xbf"))
            with urlopen(base + "/api/v1/export/period-stats.csv?minutes=60", timeout=5) as resp:
                summary = resp.read()
            self.assertTrue(summary.startswith(b"\xef\xbb\xbf"))
            self.assertIn("集群汇总", summary.decode("utf-8-sig"))
            with urlopen(base + "/api/v1/export/hosts.csv", timeout=5) as resp:
                snapshot = resp.read()
            self.assertTrue(snapshot.startswith(b"\xef\xbb\xbf"))
            try:
                urlopen(base + "/api/v1/hosts/missing-host/samples.csv?minutes=60", timeout=5)
            except HTTPError as exc:
                self.assertEqual(exc.code, 404)
            else:
                self.fail("missing host should 404")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_page_keeps_summary_export_and_adds_sample_export(self) -> None:
        with open(os.path.join(ROOT, "center/static/index.html"), encoding="utf-8") as fh:
            page = fh.read()
        with open(os.path.join(ROOT, "center/static/app.js"), encoding="utf-8") as fh:
            app_js = fh.read()
        with open(os.path.join(ROOT, "center/static/ux.js"), encoding="utf-8") as fh:
            ux_js = fh.read()
        self.assertIn('href="/api/v1/export/hosts.csv"', page)
        self.assertIn('id="periodExport"', app_js)
        self.assertIn("/api/v1/export/period-stats.csv?", app_js)
        self.assertIn(">导出 CSV</a>", app_js)
        self.assertIn('id="sampleHost"', app_js)
        self.assertIn('id="sampleExport"', app_js)
        self.assertIn(">导出明细</a>", app_js)
        self.assertIn("/samples.csv?", app_js)
        self.assertIn("采集明细", app_js)
        self.assertIn("sample-export", ux_js)
        self.assertNotIn("period-stats", app_js.split('id="sampleExport"', 1)[1][:400])


if __name__ == "__main__":
    unittest.main()
