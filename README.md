# 风机轴承早期失效在运统计与量具比对服务

按轴承序列号维护出厂批次、首装日、首次失效日和一段段在运记录，按「批次 × 日龄」给出**在险台日**与**失效件数**，供质检比较不同批次的早期失效。

另提供**留样轴承复测的量具比对**：登记两台量具对同一轴承的复测读数差，判断两台量具的偏差能否合并分析（详见[量具比对](#量具比对)）。

- FastAPI 供数服务，SQLite 存台账
- `docker compose up --build` 即可启动
- 日龄以首装日为第 0 天，查询区间为闭区间
- 在运区间含首尾；同一件同一天只算一次；首次失效日之后停计；失效当天必须有在运记录才计入失效件数
- 台账与批次统计在同一事务内生效，失败时二者保持原样
- 查询只读已保存的批次统计；订正只读取该轴承的明细；核算与存储都不逐日展开单件区间
- 量具比对把每张复测单看成两条整数差分约束，用最短路求最紧上下界；核查结果连同所用单据一并留档


## 启动

```bash
docker compose up --build
# http://localhost:8000/docs
```

本地不用 Docker：

```bash
pip install -r requirements.txt
DB_PATH=data/bearings.db uvicorn app.main:app --port 8000
```

测试：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## 数据模型

| 表 | 含义 |
| --- | --- |
| `bearings` | 序列号 → 出厂批次、首装日、首次失效日（可空）。批次与首装日登记后不可改，避免历史日龄整体漂移。 |
| `operation_intervals` | `(序列号, 记录号)` → 在运起止日。按记录号登记或订正。 |
| `batch_exposure_segments` | 批次统计：`[age_start, age_end]` 段内每个日龄的在险台数（游程编码，不逐日落行）。 |
| `batch_failure_counts` | 批次统计：`(批次, 日龄)` → 失效件数。 |
| `gauge_measurements` | 复测单：`单号 → 序列号、复测日期、前/后量具编号、读数差、允差`。单号全局唯一，重复提交即订正。 |
| `gauge_checks` | 量具核查留档：条件、结论、最紧上下界，以及**当时所用全部单据的完整内容**（JSON 快照）。 |

### 口径

- **在险台日**：某日龄上处于在运的轴承台数之和。一件轴承在同一日龄即使有多条重叠在运记录也只算 1 台日。
- **停计**：首装日到首次失效日（含当天）为止；失效日之后不再产生在险台日。
- **失效件数**：首次失效日的日龄落在某条在运记录内才计 1 件；否则不计。首次失效日可补报、订正或清除，统计随之增量调整。
- **日龄**：`first_failure_date - first_install_date` 的天数，首装日为 0。早于首装日的在运记录从第 0 天起截断。
- **重叠与空档**：多条记录重叠取并集，中间的日期空档不计在险。

### 不逐日展开

在运区间先按轴承合并为若干日龄闭区间，再以区间加/减的方式折叠进批次的游程段（`app/stats.py::_add_range`）。单件区间和批次统计的行数都与**天数无关**，只与区间端点数量有关；查询直接对段做区间交集求和，订正只读取该序列号自己的记录。

## 接口

所有路径同时挂载在 `/`、`/api`、`/api/v1` 三个前缀下。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 |
| `POST` | `/bearings` | 登记轴承：`{"serial_number","batch","first_install_date"}`。重复登记相同内容返回 200 且 `created=false`；批次或首装日不同返回 409。 |
| `GET` | `/bearings` | 列出全部轴承及明细 |
| `GET` | `/bearings/{serial_number}` | 该轴承台账明细 |
| `PUT`/`POST` | `/bearings/{serial_number}/failure` | 补报/订正/清除首次失效日：`{"first_failure_date": "YYYY-MM-DD"}`，传 `null` 清除 |
| `PUT` | `/bearings/{serial_number}/intervals/{record_id}` | 按记录号登记或订正在运区间：`{"start_date","end_date"}` |
| `POST` | `/bearings/{serial_number}/intervals` | 同上，记录号放在请求体（新增返回 201） |
| `DELETE` | `/bearings/{serial_number}/intervals/{record_id}` | 删除一条在运记录 |
| `GET` | `/exposure?batch=&age_start=&age_end=` | **唯一查询口径**，读已保存的批次统计 |
| `GET` | `/batches/{batch}/exposure?age_start=&age_end=` | 同上，批次放在路径 |
| `GET` | `/batches/{batch}/exposure/points` | 可选：按日龄逐点列出，仅由已保存的段在响应中展开，不落库、不重算单件区间（不在 OpenAPI 文档中展示） |
| `PUT` | `/gauge-measurements/{ticket_no}` | 按单号登记或订正复测单（单号也接受放在请求体） |
| `POST` | `/gauge-measurements` | 同上，单号在请求体（新增返回 201，订正返回 200） |
| `GET` | `/gauge-measurements?serial_number=` | 列出复测单，可按序列号过滤 |
| `GET` | `/gauge-measurements/{ticket_no}` | 单张复测单 |
| `DELETE` | `/gauge-measurements/{ticket_no}` | 删除一张复测单（返回 204）；已保存的历史核查仍保留其快照 |
| `POST` | `/gauge-checks` | 发起并保存一次量具核查，返回结论与所用的单据内容 |
| `GET` | `/gauge-checks/{check_id}` | 凭核查号回查当时的结论和所用单据内容 |
| `POST` | `/batches/{batch}/gauge-checks` | 同上，批次放在路径 |

`/exposure` 返回：

```json
{
  "batch": "B9",
  "age_start": 0,
  "age_end": 100,
  "at_risk_bearing_days": 15,
  "failure_count": 1
}
```

`age_end` 省略时等于 `age_start`；`age_end < age_start` 返回 400，负数日龄返回 422。

请求体字段同时接受若干常见别名（如 `sn`/`serial`、`batch_no`、`installed_on`、`record_no`、`from_date`/`to_date`），日期接受 `YYYY-MM-DD` 或 ISO 时间戳。

## 量具比对

### 复测单

留样轴承复测时，每张单记录：单号、轴承序列号、复测日期、**前一台**量具编号、**后一台**量具编号、**后一台减前一台**的读数差、非负允差。读数差与允差都是**整数微米**，不引入浮点误差。

```bash
curl -X PUT localhost:8000/gauge-measurements/T1 -H 'content-type: application/json' -d '{
  "ticket_no":"T1","serial_number":"S1","measured_on":"2024-05-01",
  "first_gauge":"G1","second_gauge":"G2","reading_diff":10,"tolerance":2
}'
```

- 单号全局唯一；以同一单号再次提交即**订正**该单，不需要先删除。
- 两台量具编号不能相同，允差不能为负，读数差可为负（表示后一台读数更低）。
- 单可以先录、后补轴承台账；只有轴承已登记时，该单才因能确定批次和首次失效日而进入核查。
- 也可按轴承嵌套登记：`POST /bearings/{serial_number}/gauge-measurements`。

### 核查

指定批次、起止日（**含两端**）、前后两台量具、以及容许的偏差绝对值上限：

```bash
curl -X POST localhost:8000/gauge-checks -H 'content-type: application/json' -d '{
  "batch":"B1","start_date":"2024-01-01","end_date":"2024-12-31",
  "first_gauge":"G1","second_gauge":"G3","max_abs_deviation":20
}'
```

**取数范围**：只使用该批次、复测日期落在窗口内、且**早于**该轴承首次失效日的复测单。未报失效的轴承照常可用；复测日期恰为首次失效日的不算（要求严格早于）。`end_date` 省略时等于 `start_date`（单日核查）。

**约束模型**：把每台量具在核查日期内的偏差记作一个固定整数 `d[g]`。一张「前 A、后 B、读数差 r、允差 t」的单据要求

```
r - t  ≤  d[B] - d[A]  ≤  r + t
```

即两条差分约束。所有有效单构成一张差分约束图，边权为整数微米。

**连通性**：若两台量具之间没有任何有效单（直接或经其它量具串联）相连，无法比较，返回 `status = "insufficient_evidence"`（证据不足），此时不给上下界。

**最紧上下界**：连通时，使用**整个连通分量**的全部有效单（不只用两台量具之间的直接单），
上界 = A→B 的最短路径，下界 = −(B→A 的最短路径)。两端都落在 `[-上限, +上限]` 内才判 `mergeable = true`；只满足一端不算可合并。

**冲突**：若约束无解（存在负环），返回 `status = "conflict"`，并在 `conflict` 中列出构成冲突闭环的量具顺序（首尾相同）、闭环上的单号及每条约束的权重。其它连通分量内的冲突不影响本对量具。

**一致性与留档**：

- 每次核查在开始时取同一份**已提交快照**，核查期间仍可继续录单或订正台账；在途写入不会混入本次结果，下一次核查才会看到。
- 结论连同**所用单据的完整内容**写入 `gauge_checks` 后才返回；保存失败则不生成核查记录。
- 凭 `check_id` 回查得到的是**当时**的结论与单据内容，之后订正或删除单据都不会改变历史核查。

返回示例：

```json
{
  "check_id": "70ab…",
  "batch": "B1",
  "start_date": "2024-01-01",
  "end_date": "2024-12-31",
  "first_gauge": "G1",
  "second_gauge": "G3",
  "max_abs_deviation": 20,
  "status": "mergeable",
  "evidence_sufficient": true,
  "message": "…",
  "mergeable": true,
  "can_merge": true,
  "lower_bound": 12,
  "upper_bound": 14,
  "min_diff": 12,
  "max_diff": 14,
  "gauges": ["G1", "G2", "G3"],
  "tickets": [{"ticket_no": "T1", "serial_number": "S1", "measured_on": "2024-05-01",
               "first_gauge": "G1", "second_gauge": "G2", "reading_diff": 10, "tolerance": 2}],
  "conflict": null
}
```

`status` 取值：`mergeable`（可合并）、`not_mergeable`（两端未全在允许范围内）、`insufficient_evidence`（证据不足）、`conflict`（约束无解）。


## 示例

```bash
curl -X POST localhost:8000/bearings -H 'content-type: application/json' \
  -d '{"serial_number":"S1","batch":"B1","first_install_date":"2024-01-01"}'
curl -X PUT localhost:8000/bearings/S1/intervals/R1 -H 'content-type: application/json' \
  -d '{"start_date":"2024-01-01","end_date":"2024-01-31"}'
curl -X PUT localhost:8000/bearings/S1/failure -H 'content-type: application/json' \
  -d '{"first_failure_date":"2024-01-11"}'
curl 'localhost:8000/exposure?batch=B1&age_start=0&age_end=30'
# {"batch":"B1","age_start":0,"age_end":30,"at_risk_bearing_days":11,"failure_count":1}
```

## 一致性

- 每次写入用 `BEGIN IMMEDIATE` 串行化，读旧状态、算增量、写台账与统计在同一事务提交；任一步异常整体回滚。
- 批次统计只存增量结果，不缓存单件状态；`service.rebuild_statistics()` 可从台账全量重建用于校验（测试 `test_rebuild_matches_incremental_statistics`）。
- 量具核查用 `snapshot_reader()` 开一个只读事务，块内所有查询看到同一个 WAL 快照，且不阻塞写入；核查记录只在该快照的结论算出后单独提交，与快照读取解耦。
- 量具约束的求解（最短路上下界、负环提取）是纯函数（`app/gauge_math.py`），测试里另有暴力枚举对照。
- SQLite 以 WAL 模式运行，卷挂载在 `/data`。
