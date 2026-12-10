# 时段利用统计（FR-UTIL-PERIOD）

按时间段统计服务器（单机 / 集群）的资源利用情况。在原有相对窗口 `minutes` 之上，增加绝对时间范围、P95、繁忙占比，以及多机汇总与 CSV 导出。

## 时间窗

| 方式 | 参数 | 说明 |
| --- | --- | --- |
| 相对（兼容） | `minutes` | 从当前时刻往前 N 分钟。预设：60 / 120 / 360 / 1440 / 10080（1h～7d）。省略时单机/集群时段接口默认 **120**。 |
| 绝对 | `from_ts` & `to_ts` | Unix 秒。必须成对出现，且 `from_ts < to_ts`。 |

规则：

1. 同时提供绝对范围与 `minutes` 时，**以 `from_ts`/`to_ts` 为准**。
2. 窗口会被裁剪到历史保留期（默认 `retention_days=7`）与当前时刻：过早的 `from_ts` 提到保留起点，未来的 `to_ts` 收到 `now`。`retention_days` 为 0 时不按天数裁剪，也不删除历史上报。
3. 裁剪后若区间为空（整段都在保留期之前），返回 400：`时间范围已超出历史保留期`。
4. 响应里的 `window` 是裁剪后的查询窗；顶层 `from_ts`/`to_ts`（单机）仍表示**实际有样本**的首末时间，便于对照。

## API

### 单机（增强，旧参数仍可用）

```
GET /api/v1/hosts/{id}/period-stats?minutes=120
GET /api/v1/hosts/{id}/period-stats?from_ts=1758000000&to_ts=1758007200
GET /api/v1/hosts/{id}/period-stats?minutes=120&busy_cpu=80&busy_accel=80
```

### 集群 / 多机

```
GET /api/v1/period-stats?minutes=120
GET /api/v1/period-stats?from_ts=...&to_ts=...
GET /api/v1/period-stats?minutes=1440&host_ids=gpu-01,app-01
```

`host_ids` 为可选逗号分隔过滤。响应包含：

- `hosts[]`：每台主机的聚合（含最新快照的 `accel_summary` / `accel_count` / `accel_inventory`，型号+数量，不参与 idle/busy）。每台另有 `offline`：`intervals[]`（`from_ts` / `to_ts` / `seconds` / `until_window_end`）、`interval_count`、`total_seconds`、`complete`
- `offline`：这一窗口的离线概览。`interval_count` / `total_seconds` 仍是「离线（无数据）」。`no_data` 与 `backfill` 分开给出段数、累计秒数和中文 `label`（就是「离线（无数据）」「断网（已补报）」）。`hosts[]` 按两种时长之和从长到短。`overflows.dropped` 是采集端报上来的丢弃条数。`incomplete` 为真表示有主机触达读取上限，末尾未判断
- `cluster.metrics`：集群汇总
- 顶层与 `cluster` 亦含集群盘点 `accel_summary` / `accel_inventory`
- `rollup`: `"sample_weighted"`

没有样本的空档不进入 avg / P95 / 繁忙占比，也不改变闲忙两极。补上的点和平时上报一样进入这些统计。一条上报（不论是否补报）覆盖其后 `offline_seconds` 秒（含）。只被补报盖住、实时点盖不住的那段是「断网（已补报）」；两边都盖不住的是「离线（无数据）」。主机第一次上报之前不算。

### 导出 CSV

```
GET /api/v1/export/period-stats.csv?minutes=120
```

行为与集群接口同一套查询参数。首行 `__cluster__` 为汇总，其后每台主机一行。表头是中文（例如 `CPU利用率平均（%）`、`磁盘读取速率平均（Mbps）`），格子里的数字不改。没有繁忙阈值的指标，繁忙占比列为空。字段含义见 `GET /api/v1/export/field-guide.txt`，或 `GET /api/v1/export/period-stats-fields.csv`（列是字段、含义、单位）。说明不插在数据表头下面，以免 Excel / pandas 把说明当成一行数据。文件仍是 UTF-8 带 BOM。

### 单机采集明细

汇总 CSV 每一台主机只有一行。要某一台机器在时间窗里的逐个采样点，用：

```
GET /api/v1/hosts/{host_id}/samples.csv?minutes=1440
GET /api/v1/hosts/{host_id}/samples.csv?from_ts=...&to_ts=...
```

每一行是 `metrics_history` 里的一个采样点，按采集时间从早到晚。只查这一台主机，不计算集群时段统计。时间窗参数与上面相同；不传时按 120 分钟，并同样裁到历史保留期。主机不存在返回 404。这一窗没有点时仍返回中文表头，数据行为空。

趋势接口 `/history` 最多 2000 点，而且是精简序列。明细导出不走那条上限（单次最多 25 万行，超出时响应头 `X-Sample-Export-Truncated: 1`）。列为库里实际写下的压缩字段：采集/入库的北京时间、补报（是/否）、CPU、内存、磁盘容量、各挂载、整机与每块盘的读写和 I/O、load1/5/15、网络、每张 GPU / NPU。没有入库的格子留空，不补 0，也不按已用/总量现算显存利用率。磁盘速率单位是 Mbps，不是 iostat 的 MB/s。字段说明：`GET /api/v1/export/host-samples-fields.csv`。文件是 UTF-8 带 BOM。

历史趋势（详情折线）也可带同一时间窗：

```
GET /api/v1/hosts/{id}/history?minutes=120&limit=240
GET /api/v1/hosts/{id}/history?from_ts=...&to_ts=...&limit=240
```

无 `minutes`/`from_ts` 时 history 仍默认 60 分钟。

## 指标与聚合

每个指标返回：

| 字段 | 含义 |
| --- | --- |
| `avg` / `min` / `max` | 算术平均、最低、最高（与旧接口兼容） |
| `p95` | 线性插值 95 分位，`rank = 0.95 * (n-1)` |
| `busy_ratio` | 样本中 **≥ 阈值** 的比例（0～1）；该指标无阈值则为 `null` |
| `sample_count` | 该指标有效样本数 |

统计字段：

- CPU / 内存 / 磁盘占用率、`load1`
- 磁盘读取 / 写入 Mbps，以及磁盘 I/O 利用率（设备忙闲百分比）。旧点没有这些字段时不计入该指标，也不写成 0。它们默认没有繁忙阈值
- 网络接收 / 发送 Mbps
- 加速卡平均利用率、时段内最高温度
- **相对额定**：`net_rx_percent` / `net_tx_percent`（实时吞吐 / `net_rated_mbps`）；历史压缩里会写入额定与占比。旧点只有 Mbps 时，用该机**最新快照**的 `net_rated_mbps` 回填后再算占比。

## 繁忙阈值

默认：`cpu_percent >= 80`、`accel_util_avg >= 80`。

- 配置：`config/center.json` 的 `period_util.busy_cpu_percent` / `busy_accel_percent`（可选 `busy_mem_percent`、`busy_disk_percent`）
- 查询覆盖：`busy_cpu`、`busy_accel`、`busy_mem`、`busy_disk`；负值表示该指标不算繁忙占比

## 集群汇总口径（样本加权）

**合并未隐藏主机在窗口内的原始样本后再算 avg / p95 / busy_ratio**；min/max 取全局最低/最高。已隐藏主机不进入 `GET /api/v1/period-stats`。单机 `period-stats` 仍可按 id 读取，包括已隐藏的。各主机行带手工 `owner` / `purpose`。页面列表把资源组、负责人和用途放在行提示里，不另开列。

因此上报更密、在线更久的主机权重大。若改成「先按机平均再对主机等权平均」，两台机（3 个 20% 点 vs 1 个 80% 点）会得到 50% 而不是 35%。本实现取 35%。

## UI

顶栏只有一排：**实时监控**、**时段统计**、**使用诊断**、运维、设置。时段统计不堆在实时主机列表同一页。

**实时监控**：今日关注（类别和台数）、判定计数、集群即时卡片、主机列表与实时详情。名词解释在对应标题、列名或状态词上悬停，移开就消失。主机表就在这一页，标题是「主机资源」。旧地址 `#hosts` 仍滚到这张表。

**时段统计**（`/#period`）：

1. 预设 1h/2h/6h/24h/7d，或自定义起止时间
2. 可调 CPU / 加速卡繁忙阈值
3. 汇总条是有样本主机、样本点和两种离线的段数、时长。左侧「集群与主机」只是列表，第一行是「集群」。点「集群」后右侧才是集群汇总表（平均 / P95 / 繁忙占比等）
4. 「导出 CSV」下载当前窗口的汇总报表（集群一行，每台主机一行），旁边的「字段说明」是中文列名、含义和单位。同一行的「采集明细」另选一台主机，按当前已经应用的时间窗下载逐个采样点；自定义起止要先点「应用」
5. 点选左侧主机查看该机时段指标；趋势在下方，悬停显示 Asia/Shanghai 时间和数值（用历史上报的 `ts`）。没补上的空档是横线，并写「离线（无数据）」；补上的点写「断网（已补报）」。这两句在「趋势」标题上悬停，不写在图旁边。点选只换右侧汇总和下方趋势：左侧列表保持滚动位置和当前选中行；快速连点时，过期的请求不会把上一台的内容写回来。定时刷新在时间窗没变时不重拉趋势
6. 点「集群」后，右侧离线概览分开「离线（无数据）」和「断网（已补报）」的段数、累计时长和起止。单机详情同样先给这两格数字，再写利用率。实时页在中断期间只显示「离线」，和 `offline_seconds`（默认 90 秒）是同一条线，不另加传感器，也不另做「网络中断」徽章。主机第一次上报之前不算。窗口末尾若因单机读取上限被截断，不把截断之后猜成离线。趋势悬停用历史上报的 `ts` 显示上海时间；没补上的空档数值是横线，并写「离线（无数据）」

## 在运行中的中心上核对

```bash
# 相对窗口（旧行为）
curl -s "http://127.0.0.1:8080/api/v1/hosts/<host_id>/period-stats?minutes=120" | python3 -m json.tool

# 绝对窗口
curl -s "http://127.0.0.1:8080/api/v1/period-stats?from_ts=$(date -d '2 hours ago' +%s)&to_ts=$(date +%s)"

# 集群 + 导出
curl -s "http://127.0.0.1:8080/api/v1/period-stats?minutes=60"
curl -s -o period-stats.csv "http://127.0.0.1:8080/api/v1/export/period-stats.csv?minutes=60"
curl -s -o host-samples.csv "http://127.0.0.1:8080/api/v1/hosts/<host_id>/samples.csv?minutes=60"

# 页面
# 打开 http://127.0.0.1:8080/ → 「时段统计」页签 → 切换预设/自定义 → 汇总条看两种离线的段数 → 点「集群」看汇总表 → 点选主机看单机趋势 → 「导出 CSV」仍是汇总 → 「采集明细」选一台主机后「导出明细」
```

只有可丢弃的本地库才可以灌演示点：`python3 scripts/demo_seed.py --url http://127.0.0.1:8080/api/v1/metrics`。不要对已经有主机的中心执行。

日/周/月使用诊断报告复用本节的样本加权与繁忙阈值。空闲线和高负荷线是另一组配置，默认平均 <5%、繁忙 <5%（`report.idle_busy_lt` 为 0.05）、繁忙占比 ≥0.40 或 P95 ≥85%，见 `docs/13-diagnostic-reports.md`。改本节的 `period_util` 不会改那两条报告线。诊断报告不改变本接口的默认查询上限。

CPU / 内存 / 磁盘 / 加速卡利用率若小于 0 或大于 100（或非有限数），不进入 avg / P95 / 繁忙占比。单机与集群响应带 `excluded_samples`（条数和分指标计数）。这不改变合法样本的口径。

## 存储

`metrics_history` 压缩字段在原有趋势键上**只增不删**：`net_rated_mbps`、`net_rx_percent`、`net_tx_percent`、`mem_total_mb`、`disk_total_gb`、`disk_read_mbps`、`disk_write_mbps`、`disk_io_util_percent`。有 `disk_io[]` 时最多留 16 条整盘读写。不写入网卡列表，避免撑库。未改 Agent 昇腾解析。没有新字段的旧点保持原样。

划分「离线（无数据）」和「断网（已补报）」之前，每台主机取三个边界：全历史最早的 `ts`、窗口起点之前最近一条、窗口起点之前最近一条非补报。`backfill` 为空或 0 算实时点，与 `COALESCE(backfill, 0) = 0` 相同。空主机三个值都为空。窗口起点上的点算在窗口内，不算窗口前。最早一条是该主机全部历史上报里的最小 `ts`，不限于本窗口。

这三次查找都走已有索引 `idx_metrics_host_ts (host_id, ts)`，读的时候持有存储锁：

```sql
SELECT MIN(ts) FROM metrics_history WHERE host_id=?
SELECT MAX(ts) FROM metrics_history WHERE host_id=? AND ts < ?
SELECT ts FROM metrics_history
WHERE host_id=? AND ts < ?
  AND (backfill IS NULL OR backfill = 0)
ORDER BY ts DESC
LIMIT 1
```

`MIN(ts)` 与 `MAX(ts)` 在覆盖索引上定位。非补报那条从窗口起点沿索引往前找，遇到第一条实时点即停。查询计划为 `SEARCH ... idx_metrics_host_ts`，后两条带 `ts<?`。不另建索引。保留天数、离线切分和 `PERIOD_MAX_ROWS` 不变。
