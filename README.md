# 复赛检录服务

初赛答案勘误后，为复赛选手提供**资格查询**与**检录**的 FastAPI + SQLite 服务。
交互式文档在 `/docs`。

## 快速开始

### Docker Compose

```bash
docker compose up --build
# 打开 http://127.0.0.1:8000/docs
```

数据保存在命名卷 `checkin-data` 的 `/data/checkin.db`，容器重启后自动继续。
`docker compose down` 停止服务但保留数据；`docker compose down -v` 会删除数据卷。

### 本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DB_PATH=data/checkin.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 测试

```bash
pip install pytest httpx
python -m pytest -q
```

## 业务规则

- 录入：一次请求最多 **8192** 名选手，每人 `regno`（1～8192，唯一）、三题作答
  `answer1/2/3`（`A`～`D`）和其余题总分 `rest_score`（0～100 整数）。
- 标准答案每题答对加 1 分，总分 = 答对题数 + `rest_score`（0～103）。
- 未检录者按 **总分降序、报名号升序** 排名，排名 ≤ **剩余席位数** 即有资格。
- 剩余席位数 = 设置的席位数 − 已检录人数。
- 检录以**入账瞬间的资格**为准；已检录者重试返回原席位，不会多占席。
- 勘误（更正标准答案）或检录失败时，原答案与占席记录保持不变；重启后可继续办理。

## API

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/settings` | 读取标准答案、席位、已检录人数 |
| `PUT` | `/settings` | 勘误标准答案 / 调整席位数（只改要改的字段） |
| `POST` | `/contestants/bulk` | 批量录入（≤8192 条，原子提交） |
| `GET` | `/contestants/{regno}/eligibility` | 查资格 |
| `POST` | `/contestants/{regno}/checkin` | 办检录 |
| `GET` | `/health` | 健康检查 |

### 录入示例

```bash
curl -X POST 'http://127.0.0.1:8000/contestants/bulk' \
  -H 'Content-Type: application/json' \
  -d '{"contestants":[
        {"regno":1,"answer1":"A","answer2":"B","answer3":"C","rest_score":70},
        {"regno":2,"answer1":"B","answer2":"B","answer3":"C","rest_score":65}
      ]}'
```

重复提交完全相同的数据视为幂等重试（`unchanged` 计数）。已检录者的成绩不可覆盖；
覆盖未检录者需 `?replace_existing=true`。任一条冲突则整批回滚。

### 勘误示例

```bash
# 只改第三题标准答案，席位数不动
curl -X PUT 'http://127.0.0.1:8000/settings' \
  -H 'Content-Type: application/json' -d '{"answer3":"D"}'
```

### 查资格 / 检录

```bash
curl 'http://127.0.0.1:8000/contestants/1/eligibility'
curl -X POST 'http://127.0.0.1:8000/contestants/1/checkin'
```

两个响应都带 `counters_read`：本次实际读取的汇总计数项数（上限 1536）。

## 设计要点

### 为什么勘误是 O(1)

选手提交的三题作答以 **原始答案码**（每题 2 bit，共 6 bit）保存，**不**保存派生总分；
人数汇总表也按 `(答案码, rest_score)` 建，而不是按总分。标准答案只存在
`settings` 单行里，所以勘误就是一次 `UPDATE settings`。查询时才用当前标准答案把
答案码换算成答对题数。

因此勘误不读取、不写入任何选手行或检录行——测试用 SQLite 的 authorizer 回调验证：
勘误期间访问的表只有 `settings`。

### 资格查询只读「设置 + 本人 + 人数汇总」

排名需要知道「有多少人排在我前面」，这拆成两段，全部由预先保存的汇总回答：

- **总分高于我**：对每个答案码，用 Fenwick 树（按 `rest_score` 建）求 `rest > 阈值`
  的人数，再加总。答案码只有 64 个。
- **总分相同且报名号更小**：对每个答案码，在 `(答案码, 该 rest)` 这一小格上再用
  Fenwick 树（按 `regno` 建）求 `regno < 我的报名号` 的人数。

每次查询最多读取
`64（每个答案码的人数）+ 64 × (7（rest 树前缀）+ 13（regno 树前缀）) = 1344`
项计数，低于 1536 上限；实测最大 **461** 项。汇总在录入 / 检录时随事务增量维护，
查询从不扫描选手表或检录表。

> 注意：`code_totals` 的 64 行也计入读取数，即使其中一些为 0。

### 并发与持久

- 检录用 `BEGIN IMMEDIATE` 先拿写锁再读设置，多个请求抢最后一个席位时只有一个成功
  （测试中 40 个并发请求恰好 1 个 200、39 个 409）。
- 检录「插占席 + 设置计数 +1 + 从汇总扣除」在同一事务里，崩溃或失败整体回滚。
- 启动时 `reconcile_state` 用聚合 SQL 校对 `checked_in_count` 与汇总，发现不一致就
  一次性重建；正常运行下永不触发，且不在查询路径上。

### 席位数调整的边界

调大席位数时，已检录者仍占席，剩余席位随之增加。调小到低于已检录人数时，
`remaining_seats` 取 0，不会出现负席位；已有席位不会被收回。

## 实测结果

完整测试套件 42 项全部通过（`python -m pytest -q`）：

- 核心逻辑 24 项，含 **40 组随机差分测试**：把服务排名与独立暴力实现逐个比对，
  期间随机穿插检录与勘误。
- HTTP API 12 项；并发 6 项（含 40 线程抢最后 1 席、并发部分勘误、重试不占席、
  全量计数预算）。

规模与性能（8192 人全覆盖）：

| 操作 | 实测 |
| --- | --- |
| 批量录入 8192 人 | 0.36 s |
| 单次资格查询 | ~1.3 ms，最多读 461 个计数 |
| 勘误（改标准答案） | ~5 ms，仅访问 `settings` 一行 |
| 40 并发抢最后 1 席 | 1 成功 / 39 拒绝 |

`scripts/exercise.py` 可对运行中的服务做勘误与检录交错的端到端演练：

```bash
python3 scripts/exercise.py --base-url http://127.0.0.1:8000 --people 300
```

输出示例：100 个席位坐满、600 次重试均返回原席位、240 次未达资格被 409 拒绝、
6 次勘误后全部已检录者席位不变、最大读取 201 项，`ALL INVARIANTS HELD`。

## 目录结构

```
app/db.py        SQLite schema 与连接
app/core.py      排名、汇总维护、勘误、检录、启动校对
app/main.py      FastAPI 路由与请求/响应模型
tests/           核心、API、并发测试
scripts/exercise.py  勘误/检录交错端到端演练
Dockerfile, docker-compose.yml
```

## 已知取舍（余项）

- `GET /contestants/{regno}/eligibility` 中若该选手**已检录**，直接返回其占席信息且
  `counters_read = 0`（不再计算名次）；这是「已检录以入账时资格为准」的体现。
- 席位数按「第 k 个剩余席位」发放，不保留退回席位（本服务不提供取消检录）。
- 批量录入单请求上限 8192 条；更大规模需拆成多次请求。
- 单进程 SQLite（WAL）；Dockerfile 固定 `--workers 1`。多副本需改用共享数据库。
