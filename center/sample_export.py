"""单机采集明细 CSV：一行一个采样点，不是时段汇总。

列来自 metrics_history 里已经写下的压缩字段。没有入库的指标留空，
不按已用/总量现算，也不把别的主机或集群时段统计掺进来。
"""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence, Tuple

from center.export_labels import ExportColumn
from center.storage import SAMPLE_EXPORT_MAX_ROWS


# Asia/Shanghai 无夏令时，固定 UTC+8。与诊断报告同一口径。
SHANGHAI = timezone(timedelta(hours=8))

_GPU_FIELDS = (
    ("util_percent", "利用率（%）"),
    ("temp_c", "温度（°C）"),
    ("mem_percent", "显存利用率（%）"),
    ("mem_used_mb", "显存已用（MB）"),
    ("mem_total_mb", "显存总量（MB）"),
    ("power_w", "功耗（W）"),
    ("power_limit_w", "功耗上限（W）"),
)

_NPU_FIELDS = (
    ("util_percent", "利用率（%）"),
    ("temp_c", "温度（°C）"),
    ("mem_percent", "显存利用率（%）"),
    ("mem_used_mb", "显存已用（MB）"),
    ("mem_total_mb", "显存总量（MB）"),
    ("power_w", "功耗（W）"),
    ("health", "健康状态"),
)


def format_beijing(ts: Any) -> str:
    """Unix 秒写成北京时间 YYYY-MM-DD HH:MM:SS。空值或非法时间返回空串。"""
    if ts is None or ts == "" or isinstance(ts, bool):
        return ""
    try:
        moment = datetime.fromtimestamp(int(ts), tz=SHANGHAI)
    except (OverflowError, OSError, ValueError, TypeError):
        return ""
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def download_filename(host_id: str) -> str:
    """附件名只用 ASCII，避免 Content-Disposition 被主机名里的引号或空格打断。"""
    kept: List[str] = []
    for ch in str(host_id or ""):
        if ("0" <= ch <= "9") or ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ch in ".-_":
            kept.append(ch)
        else:
            kept.append("-")
    stem = "".join(kept).strip(".-_")
    if not stem:
        return "host-samples.csv"
    if len(stem) > 80:
        stem = stem[:80].strip(".-_") or "host"
    return "host-samples-%s.csv" % stem


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        return json.dumps(value)
    if isinstance(value, int):
        return str(value)
    return str(value)


def _load_payload(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _system(payload: Dict[str, Any]) -> Dict[str, Any]:
    system = payload.get("system")
    if isinstance(system, dict):
        return system
    return {}


def _named_rows(raw: Any, key_field: str) -> List[Tuple[str, Dict[str, Any]]]:
    if not isinstance(raw, list):
        return []
    out: List[Tuple[str, Dict[str, Any]]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get(key_field)
        label = "" if name is None else str(name)
        out.append((label, item))
    return out


def _card_rows(raw: Any) -> List[Tuple[str, Dict[str, Any]]]:
    if not isinstance(raw, list):
        return []
    out: List[Tuple[str, Dict[str, Any]]] = []
    for pos, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if index is None or index == "":
            label = "u%d" % pos
        else:
            label = str(index)
        out.append((label, item))
    return out


def _index_sort_key(label: str) -> Tuple[int, int, str]:
    try:
        return (0, int(str(label), 10), str(label))
    except (TypeError, ValueError):
        return (1, 0, str(label))


def _label_or_unnamed(label: str) -> str:
    text = str(label or "").strip()
    return text if text else "（未命名）"


def fixed_columns() -> List[ExportColumn]:
    """每份明细都有的列。挂载、整盘和加速卡列按数据展开，不在这里。"""
    return [
        ExportColumn("host_id", "主机标识", "这一份文件对应的主机编号", "无"),
        ExportColumn("hostname", "主机名", "导出时主机表里的主机名。历史行本身不重复存主机名", "无"),
        ExportColumn(
            "collected_at",
            "采集时间（北京时间）",
            "采样点的采集时间，北京时间（UTC+8）。对应 metrics_history.ts",
            "无",
        ),
        ExportColumn(
            "received_at",
            "入库时间（北京时间）",
            "中心写入这一行的时间，北京时间（UTC+8）。旧行没有 received_at 时留空",
            "无",
        ),
        ExportColumn(
            "backfill",
            "补报",
            "是：断网期间采集端留在本机、恢复后按原采集时间补上。否：当时直接上报。空的 backfill 视为否",
            "无",
        ),
        ExportColumn("cpu_percent", "CPU利用率（%）", "该采样点的 CPU 利用率", "%"),
        ExportColumn("cpu_count", "CPU核数", "逻辑核数", "核"),
        ExportColumn("cpu_freq_mhz", "CPU频率（MHz）", "当前 CPU 频率。读不到为空", "MHz"),
        ExportColumn("cpu_freq_max_mhz", "CPU最高频率（MHz）", "CPU 最高频率。读不到为空", "MHz"),
        ExportColumn("mem_percent", "内存利用率（%）", "内存已用占总量的百分比", "%"),
        ExportColumn("mem_used_mb", "内存已用（MB）", "内存已用", "MB"),
        ExportColumn("mem_total_mb", "内存总量（MB）", "内存总量", "MB"),
        ExportColumn(
            "disk_percent",
            "磁盘占用率（%）",
            "各挂载容量占用率的最大值。这是空间，不是读写忙闲",
            "%",
        ),
        ExportColumn("disk_used_gb", "磁盘已用（GB）", "纳入统计的挂载已用容量之和", "GB"),
        ExportColumn("disk_total_gb", "磁盘总量（GB）", "纳入统计的挂载总容量之和", "GB"),
        ExportColumn(
            "disk_read_mbps",
            "磁盘读取速率（Mbps）",
            "整机整盘读取速率之和，兆比特每秒。不是 iostat 的 MB/s。刚启动尚无上一笔时为空",
            "Mbps",
        ),
        ExportColumn(
            "disk_write_mbps",
            "磁盘写入速率（Mbps）",
            "整机整盘写入速率之和，兆比特每秒。不是 iostat 的 MB/s",
            "Mbps",
        ),
        ExportColumn(
            "disk_io_util_percent",
            "磁盘I/O利用率（%）",
            "纳入整盘里最忙一块的设备忙闲百分比，类似 iostat 的 %util",
            "%",
        ),
        ExportColumn("load1", "1分钟负载", "操作系统 1 分钟负载。读不到为空", "无"),
        ExportColumn("load5", "5分钟负载", "操作系统 5 分钟负载。读不到为空", "无"),
        ExportColumn("load15", "15分钟负载", "操作系统 15 分钟负载。读不到为空", "无"),
        ExportColumn("net_rx_mbps", "网络接收速率（Mbps）", "非回环网卡接收速率合计", "Mbps"),
        ExportColumn("net_tx_mbps", "网络发送速率（Mbps）", "非回环网卡发送速率合计", "Mbps"),
        ExportColumn("net_rated_mbps", "网络额定带宽（Mbps）", "链路额定速率合计。这一笔没有额定时留空", "Mbps"),
        ExportColumn("net_link_mbps", "网络链路带宽（Mbps）", "链路协商速率合计。没有时留空", "Mbps"),
        ExportColumn(
            "net_rx_percent",
            "网络接收占额定（%）",
            "这一笔历史上报里写下的接收占额定。没有这个字段时留空，不用别的快照回填",
            "%",
        ),
        ExportColumn(
            "net_tx_percent",
            "网络发送占额定（%）",
            "这一笔历史上报里写下的发送占额定。没有这个字段时留空",
            "%",
        ),
    ]


def pattern_columns() -> List[ExportColumn]:
    """字段说明里的可变列。真实 CSV 用数据里的路径、盘名和序号替换花括号。"""
    rows = [
        (
            "mount_percent",
            "挂载 {路径} 占用率（%）",
            "该挂载的容量占用率。只列出这一时间窗里出现过的挂载",
            "%",
        ),
        (
            "mount_used",
            "挂载 {路径} 已用（GB）",
            "该挂载已用容量",
            "GB",
        ),
        (
            "mount_total",
            "挂载 {路径} 总量（GB）",
            "该挂载总容量",
            "GB",
        ),
        (
            "disk_read",
            "{磁盘名} 读取速率（Mbps）",
            "这一块整盘的读取速率。最多保留入库时留下的 16 块盘",
            "Mbps",
        ),
        (
            "disk_write",
            "{磁盘名} 写入速率（Mbps）",
            "这一块整盘的写入速率",
            "Mbps",
        ),
        (
            "disk_util",
            "{磁盘名} I/O利用率（%）",
            "这一块整盘的设备忙闲百分比",
            "%",
        ),
    ]
    for key, label in _GPU_FIELDS:
        rows.append(
            (
                "gpu_%s" % key,
                "GPU{序号} %s" % label,
                "gpus 数组里这张卡在该采样点的%s。序号是上报的 index。显存利用率只在库里存了 mem_percent 时有数字" % label,
                label[label.rfind("（") + 1 : -1] if "（" in label else "无",
            )
        )
    for key, label in _NPU_FIELDS:
        rows.append(
            (
                "npu_%s" % key,
                "NPU{序号} %s" % label,
                "npus 数组里这张卡在该采样点的%s。序号是上报的 index。健康状态是入库时的原文" % label,
                label[label.rfind("（") + 1 : -1] if "（" in label else "无",
            )
        )
    return [ExportColumn(*row) for row in rows]


def sample_field_columns() -> List[ExportColumn]:
    return fixed_columns() + pattern_columns()


def guide_lines() -> List[str]:
    lines = [
        "四、单机采集明细 host-samples CSV",
        "",
        "某一台主机、一个时间窗里的逐个采样点。每一行是一次采集，不是平均、P95 或繁忙占比。",
        "接口：GET /api/v1/hosts/{host_id}/samples.csv",
        "时间窗与时段统计相同：minutes，或同时给出 from_ts 与 to_ts（Unix 秒）。不传时按 120 分钟。窗口同样裁到历史保留期。",
        "只读这一台主机的 metrics_history，不计算集群时段汇总，也不走趋势接口。趋势接口 /history 最多 2000 点，且不含每张卡的显存和每个挂载；这份明细不受那条 2000 上限限制。",
        "补报列写「是」或「否」。时间为北京时间（UTC+8）。读不到的格子留空，不写成 0，也不用最新快照回填额定带宽。",
        "挂载、每块磁盘、每张 GPU、每张 NPU 的列按这一窗里实际出现过的名字展开。没有出现的不列。",
        "磁盘读取、写入的单位是 Mbps，与时段统计一致，不是 iostat 的 MB/s。",
        "显存利用率只导出历史上报里已经写下的 mem_percent。没有这个字段时格子留空，不按已用除以总量现算。",
        "单次最多 %d 行。超出时响应头 X-Sample-Export-Truncated 为 1，文件里是按采集时间从早到晚的前 %d 行。"
        % (SAMPLE_EXPORT_MAX_ROWS, SAMPLE_EXPORT_MAX_ROWS),
        "没有采样点时仍返回表头，数据行是空的。主机不存在时返回 404，不是一份空 CSV。",
        "",
    ]
    for col in fixed_columns():
        lines.append("- %s：%s。单位：%s。" % (col.header, col.meaning, col.unit or "无"))
    lines.append("- 挂载 {路径} 占用率（%）、已用（GB）、总量（GB）：该挂载的容量。device / fstype 不入库，因此不导出。")
    lines.append("- {磁盘名} 读取速率（Mbps）、写入速率（Mbps）、I/O利用率（%）：一块整盘。没有 disk_io 的旧点不出现这些列。")
    lines.append("- GPU{序号} / NPU{序号}：每张卡的利用率、温度、显存、功耗。GPU 另有功耗上限；NPU 另有健康状态。卡的型号、UUID、总线号不在历史压缩字段里，不导出。")
    lines.append("")
    return lines


def _flatten_sample(
    sample: Dict[str, Any],
    host_id: str,
    hostname: str,
) -> Tuple[Dict[str, str], Dict[str, set]]:
    payload = _load_payload(sample.get("payload"))
    system = _system(payload)
    row: Dict[str, str] = {
        "host_id": host_id,
        "hostname": hostname or "",
        "collected_at": format_beijing(sample.get("ts")),
        "received_at": format_beijing(sample.get("received_at")),
        "backfill": "是" if _is_backfill(sample.get("backfill")) else "否",
    }
    for key in (
        "cpu_percent",
        "cpu_count",
        "cpu_freq_mhz",
        "cpu_freq_max_mhz",
        "mem_percent",
        "mem_used_mb",
        "mem_total_mb",
        "disk_percent",
        "disk_used_gb",
        "disk_total_gb",
        "disk_read_mbps",
        "disk_write_mbps",
        "disk_io_util_percent",
        "load1",
        "load5",
        "load15",
        "net_rx_mbps",
        "net_tx_mbps",
        "net_rated_mbps",
        "net_link_mbps",
        "net_rx_percent",
        "net_tx_percent",
    ):
        if key in system:
            row[key] = _cell(system.get(key))
        else:
            row[key] = ""

    found: Dict[str, set] = {
        "mounts": set(),
        "disks": set(),
        "gpus": set(),
        "npus": set(),
    }
    for label, item in _named_rows(system.get("disks"), "mount"):
        found["mounts"].add(label)
        prefix = "mount\0%s\0" % label
        row[prefix + "percent"] = _cell(item.get("percent"))
        row[prefix + "used_gb"] = _cell(item.get("used_gb"))
        row[prefix + "total_gb"] = _cell(item.get("total_gb"))
    for label, item in _named_rows(system.get("disk_io"), "name"):
        found["disks"].add(label)
        prefix = "dio\0%s\0" % label
        row[prefix + "read_mbps"] = _cell(item.get("read_mbps"))
        row[prefix + "write_mbps"] = _cell(item.get("write_mbps"))
        row[prefix + "util_percent"] = _cell(item.get("util_percent"))
    for label, item in _card_rows(payload.get("gpus")):
        found["gpus"].add(label)
        prefix = "gpu\0%s\0" % label
        for key, _title in _GPU_FIELDS:
            row[prefix + key] = _cell(item.get(key)) if key in item else ""
    for label, item in _card_rows(payload.get("npus")):
        found["npus"].add(label)
        prefix = "npu\0%s\0" % label
        for key, _title in _NPU_FIELDS:
            row[prefix + key] = _cell(item.get(key)) if key in item else ""
    return row, found


def _is_backfill(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "是")
    return False


def _columns_for(found: Dict[str, set]) -> List[Tuple[str, str]]:
    columns = [(col.key, col.header) for col in fixed_columns()]
    # 整机磁盘读写插在各挂载之后、各盘明细之前，和页面上「先容量、再速率」一致。
    head = []
    tail_start = None
    for idx, (key, header) in enumerate(columns):
        if key == "disk_read_mbps":
            tail_start = idx
            break
        head.append((key, header))
    tail = columns[tail_start:] if tail_start is not None else []

    mount_cols: List[Tuple[str, str]] = []
    for label in sorted(found["mounts"]):
        title = _label_or_unnamed(label)
        prefix = "mount\0%s\0" % label
        mount_cols.append((prefix + "percent", "挂载 " + title + " 占用率（%）"))
        mount_cols.append((prefix + "used_gb", "挂载 " + title + " 已用（GB）"))
        mount_cols.append((prefix + "total_gb", "挂载 " + title + " 总量（GB）"))

    disk_cols: List[Tuple[str, str]] = []
    for label in sorted(found["disks"]):
        title = _label_or_unnamed(label)
        prefix = "dio\0%s\0" % label
        disk_cols.append((prefix + "read_mbps", title + " 读取速率（Mbps）"))
        disk_cols.append((prefix + "write_mbps", title + " 写入速率（Mbps）"))
        disk_cols.append((prefix + "util_percent", title + " I/O利用率（%）"))

    # 整机读写三列之后才是每块盘。tail 以 disk_read_mbps 开头。
    rate_keys = {"disk_read_mbps", "disk_write_mbps", "disk_io_util_percent"}
    rate_cols = [item for item in tail if item[0] in rate_keys]
    after_rates = [item for item in tail if item[0] not in rate_keys]

    card_cols: List[Tuple[str, str]] = []
    for label in sorted(found["gpus"], key=_index_sort_key):
        title = "GPU" + _label_or_unnamed(label)
        prefix = "gpu\0%s\0" % label
        for key, header in _GPU_FIELDS:
            card_cols.append((prefix + key, title + " " + header))
    for label in sorted(found["npus"], key=_index_sort_key):
        title = "NPU" + _label_or_unnamed(label)
        prefix = "npu\0%s\0" % label
        for key, header in _NPU_FIELDS:
            card_cols.append((prefix + key, title + " " + header))

    return head + mount_cols + rate_cols + disk_cols + after_rates + card_cols


def samples_to_csv(
    host_id: str,
    hostname: str,
    samples: Sequence[Dict[str, Any]],
) -> str:
    """把一台主机的原始历史上报写成 CSV 文本。不含 BOM，由下载接口补上。"""
    parsed: List[Dict[str, str]] = []
    found: Dict[str, set] = {
        "mounts": set(),
        "disks": set(),
        "gpus": set(),
        "npus": set(),
    }
    for sample in samples:
        row, piece = _flatten_sample(sample or {}, host_id, hostname)
        parsed.append(row)
        for key in found:
            found[key].update(piece[key])
    columns = _columns_for(found)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([header for _key, header in columns])
    for row in parsed:
        writer.writerow([row.get(key, "") for key, _header in columns])
    return buf.getvalue()
