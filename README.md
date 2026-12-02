# 有线云台交班核对 API

交班时有线云台的数显只给**方位**（累计角除以 360 的非负余数），而摄影员需要知道：
在不知道真实累计角的情况下，**顺转、逆转各还能安全转多少度**（对所有可能的累计角都不越
累计角上下限）。

本服务用 FastAPI + SQLite 实现核对台账：录入累计角上下限与交班方位 → 逐笔登记
"停下时方位 + 本次转角估计范围" → 按整串记录推算当前所有可能累计角 → 给出顺/逆最大
安全转角。更正旧记录和追加新读数都在**同一个 SQLite 写事务**内按
**本次实际入账时的整串台账**从头复核；整串无解时返回 `409` 并指出**最早对不上的那笔**，
本次修改回滚、不落库。每个成功回包都由该事务写入后读回的台账生成，因此两人接连
更正同一笔时，先入账的请求不会再拿到后一次更正的结果；提交后 SQLite 短暂不可读
也不会把已生效的更正报成 500。等写锁超时未能入账时返回 `503`
（`detail.error="database_lock_timeout"`、`detail.retryable=true`），明确提示可重试。

## 业务规则

- 累计角 `c` 为整数；方位 `heading = c mod 360`（Python 取模，结果恒为 `0..359`）。
- 累计角有录入的上下限 `[lower_limit, upper_limit]`（含端点，整数度）。
- 每笔记录：停下时方位 `heading ∈ [0,359]`，以及本次转角的**估计范围**
  `[delta_min, delta_max]`（整数）。
- 每次只朝一个方向转：范围必须整体 `≥ 0`（顺转，正）或整体 `≤ 0`（逆转，负），
  不允许横跨 0；`delta_min ≤ delta_max`。
- 推算时范围内每个整数转角都视为可能（估计范围是闭区间）。
- 安全余量（对所有当前可能累计角都成立）：
  - 顺转最大转角 `max_clockwise = upper_limit − max(可能累计角)`
  - 逆转最大转角 `max_counterclockwise = min(可能累计角) − lower_limit`

## 推算与冲突判定

交班时刻可能集合：

```
S0 = { h0 + 360k | k ∈ Z, lower ≤ h0 + 360k ≤ upper }
```

第 i 笔把集合推进一步（先把每个 c 的可达整数区间 `[c+δmin, c+δmax]` 合并，
再与 `[lower, upper]` 取交、按 `heading_i mod 360` 筛同余值）：

```
Si = { c' | c ∈ S(i-1), d ∈ [δmin_i, δmax_i] ∩ Z,
       lower ≤ c' ≤ upper, c' ≡ heading_i (mod 360) }
```

逐笔重放，第一个使 `Si` 为空的序号就是 `earliest_failing_seq`（最早对不上的那笔）。
追加前、更正后都先构造"入账后的整串"跑同一套复核，**通过才写 SQLite**，因此失败操作
不会污染台账。

## 并发更正、回包一致性与锁超时

所有写操作（建账 / 追加 / 更正）都在 `app/db.py::write_transaction()` 中执行：

1. 打开连接并 `BEGIN IMMEDIATE`，立即拿到 SQLite 写锁（RESERVED），把同一台账上的
   其他写请求串行化；等锁时长由环境变量 `DB_LOCK_TIMEOUT`（秒，默认 `5`，`0` 表示不等）
   控制，同时设置连接的 `busy_timeout`。
2. 在**同一事务、同一连接**内读取当前已提交台账（此时它就是"本次请求实际入账时"的
   台账），替换/追加出候选整串并跑 `solver.evaluate` 完整复核。
3. 无解：抛出 409，事务回滚——本次修改不写入，**此前已入账的记录全部保留**。
4. 通过：执行 UPDATE/INSERT，再用同一连接 `SELECT ... ORDER BY seq` 读回入账后的
   整本台账，直接据此构造 `SessionState`（整本记录、`possible_cumulative_angles`、
   `max_clockwise` / `max_counterclockwise`）；随后事务提交。

由此保证：

- **回包属于本次入账**：成功响应里的台账是本事务写入后读回的视图，提交后不再另开
  连接重读。两人接连更正同一笔时，即使后一次更正的响应先被客户端收到，先入账请求的
  回包也仍是它自己那版台账，不会串成后一次的结果（旧实现"写库后另连接重读组装回包"
  的竞态已消除）。
- **提交后读故障不影响成功回包**：回包数据在提交前已在事务内备好，SQLite 在提交后
  短暂不可读不会把已生效的更正报成 500。
- **等锁超时可重试**：`BEGIN IMMEDIATE` 等锁超时（`stage="acquire"`）或 `COMMIT`
  升级锁时冲突超时（`stage="commit"`）都会把事务回滚并返回
  `503 {"detail": {"error": "database_lock_timeout", "retryable": true,
  "stage": "...", "message": "…SQLite 锁等待超时（…阶段），本次操作未能完成，台账保持原样；请稍后重试。"}}`；
  此时修改确定未入账，客户端原样重试即可。GET 等只读路径遇到锁占用也由统一处理器返回同样的 503。
- 追加的 `seq` 在写锁内按 `len(现有记录)+1` 分配，并发追加不会再撞
  `UNIQUE(session_id, seq)`。

并发与锁的回归测试在 `tests/test_concurrency.py`（5 项）：4 线程 × 30 轮交错更正
同一笔并逐条核对回包与本次请求一致且整串自洽；10 个并发零转角追加的序号唯一；
真实 SQLite 锁持有者分别制造"入账前抢锁超时"和"提交时锁超时"，断言 503 可重试、
回滚保账、释放后重试成功；以及"提交后独立重读失败时更正仍 200"。
`scripts/smoke_test.py` 末尾也含 5 轮 × 4 线程的交错更正 HTTP 检查。

## 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由、/docs（本地 Swagger 资源）、错误响应
│   ├── solver.py      # 纯推算：可能集合、整串复核、安全余量（无 IO，易测）
│   ├── db.py          # SQLite 层（stdlib sqlite3，路径由 DATABASE_PATH 控制）
│   ├── schemas.py     # Pydantic 入参/出参与业务校验
│   └── static/swagger-ui/  # 本地 vendored Swagger UI，/docs 不依赖 CDN
├── tests/             # pytest：solver 固定数值用例 + API 端到端 + 并发/锁超时回归（32 项）
│   ├── test_solver.py        # 纯推算 13 项
│   ├── test_api.py           # API 端到端 14 项（含 409 不入账、更正连锁、持久化）
│   └── test_concurrency.py   # 交错更正回包一致性、并发追加序号、两阶段锁超时 5 项
├── scripts/smoke_test.py   # 部署后零依赖走查/冒烟脚本（24 项断言，含并发交错更正）
├── requirements.txt / requirements-dev.txt
├── Dockerfile
├── docker-compose.yml
└── README.md
```

## 用 Docker Compose 启动（交付环境）

前置：安装 Docker Engine 与 Docker Compose v2。

```bash
docker compose up --build -d
```

启动后：

- Swagger 文档（可直接在页面上 Try it out 走完全流程）：<http://localhost:8000/docs>
- OpenAPI 描述：<http://localhost:8000/openapi.json>
- 健康检查：compose 内置 healthcheck 访问 `/docs`；也可 `curl http://localhost:8000/api/sessions`
- SQLite 数据保存在命名卷 `pantilt-data`（容器内 `/data/pantilt.db`），
  `docker compose down` 不删卷；如需清账：`docker compose down -v`

> 端口可在 `docker-compose.yml` 的 `ports` 改宿主映射。

## 在 /docs 走通操作（推荐剧情，数值已手工核算）

下面用一个完整剧情演示；也可以直接在 `/docs` 里按同样的请求体逐个 Try it out。
设服务地址 `B=http://localhost:8000`（本地裸跑或 `docker compose` 映射后相同）。

**① 录入累计角上下限与交班方位**（`POST /api/sessions`）

```bash
curl -X POST $B/api/sessions -H 'Content-Type: application/json' \
  -d '{"lower_limit": -900, "upper_limit": 900, "handover_heading": 45}'
```

返回 `201`，初始可能累计角 `[-675,-315,45,405,765]`，余量 `顺135 / 逆225`。

**② 登记第 1 笔**：顺转估计 100~130°，停下方位 160（`POST /api/sessions/{id}/records`）

```bash
curl -X POST $B/api/sessions/1/records -H 'Content-Type: application/json' \
  -d '{"heading": 160, "delta_min": 100, "delta_max": 130}'
```

可能角收窄为 `[-560,-200,160,520,880]`，余量变为 `顺20 / 逆340`。

**③ 登记第 2 笔**：逆转估计 −120~−100°，停下方位 60

```bash
curl -X POST $B/api/sessions/1/records -H 'Content-Type: application/json' \
  -d '{"heading": 60, "delta_min": -120, "delta_max": -100}'
```

可能角 `[-660,-300,60,420,780]`，余量 `顺120 / 逆240`。

**④ 登记一笔对不上的读数**：方位 10、逆转 −30~−10

```bash
curl -i -X POST $B/api/sessions/1/records -H 'Content-Type: application/json' \
  -d '{"heading": 10, "delta_min": -30, "delta_max": -10}'
```

返回 `409`，体里 `earliest_failing_seq: 3`，并附该笔之前的可能角
`[-660,-300,60,420,780]`；再 `GET /api/sessions/1` 可见台账仍只有 2 笔——**本次修改未入账**。

**⑤ 更正旧记录**（`PUT /api/sessions/1/records/{seq}`）：把第 1 笔改成方位 150

```bash
curl -i -X PUT $B/api/sessions/1/records/1 -H 'Content-Type: application/json' \
  -d '{"heading": 150, "delta_min": 100, "delta_max": 130}'
```

整串复核发现**第 2 笔**最早对不上（`earliest_failing_seq: 2`，409），原第 1 笔保持
方位 160 不变。

**⑥ 改成自洽的更正值**：第 1 笔改为方位 170、转角 90~130

```bash
curl -X PUT $B/api/sessions/1/records/1 -H 'Content-Type: application/json' \
  -d '{"heading": 170, "delta_min": 90, "delta_max": 130}'
```

返回 `200`，整串重新自洽，可能角回到 `[-660,-300,60,420,780]`（`updated_at` 记录更正时间）。

**⑦ 更正后继续追加新读数**：第 3 笔顺转 240~270、方位 300

```bash
curl -X POST $B/api/sessions/1/records -H 'Content-Type: application/json' \
  -d '{"heading": 300, "delta_min": 240, "delta_max": 270}'
```

最终可能角 `[-420,-60,300,660]`，**顺转最大余量 240°、逆转最大余量 480°**。

**⑧ 查看台账与列表**

```bash
curl $B/api/sessions/1     # 整串记录 + 当前可能角 + 余量
curl $B/api/sessions       # 全部台账摘要
```

一键冒烟（等价于上面的断言流程，可在部署后跑）：

```bash
python3 scripts/smoke_test.py http://localhost:8000
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/sessions` | 录入 `lower_limit`、`upper_limit`、`handover_heading` 建台账（201） |
| `GET` | `/api/sessions` | 台账列表（含每本笔数） |
| `GET` | `/api/sessions/{id}` | 台账详情：整串记录、当前可能累计角、顺/逆余量 |
| `POST` | `/api/sessions/{id}/records` | 追加一笔登记；整串复核失败返回 409 且不写入 |
| `PUT` | `/api/sessions/{id}/records/{seq}` | 更正第 `seq` 笔；按整串复核，失败返回 409 且不改原记录 |
| `GET` | `/docs` | 本地资源版 Swagger UI |
| `GET` | `/openapi.json` | OpenAPI 描述 |

状态码约定：`201` 创建/追加成功；`200` 更正/查询成功（成功回包体均为该次入账时的
整本 `SessionState`：`records` + `possible_cumulative_angles` + 顺/逆余量）；
`404` 台账或笔号不存在；`422` 入参不合法（方位越界、上下限颠倒、转角区间颠倒或横跨 0、
交班方位与上下限无同余角）；`409` 整串无解，`detail` 含 `error="no_solution"`、
`earliest_failing_seq`、`failing_record`、`possible_cumulative_angles_before`，
本次修改已回滚；`503` 等待 SQLite 写锁超时/提交锁冲突，`detail` 含
`error="database_lock_timeout"`、`retryable=true`、`stage="acquire|commit|read"`，
本次修改未入账，可原样重试。

## 本地开发与自测

```bash
python3 -m pip install -r requirements.txt -r requirements-dev.txt
export DATABASE_PATH=./pantilt.db   # 可选，默认就是 ./pantilt.db
python3 -m uvicorn app.main:app --reload --port 8000

# 测试（在仓库根目录）
python3 -m pytest tests/ -q
```

测试覆盖：solver 的手工核算固定数值、边界同余、冲突笔定位、更正连锁；API 的建账、
追加、409 不入账、更正成功/失败、更正后追加、404/422、/docs、以及跨"进程重启"的
SQLite 持久化；`test_concurrency.py` 另覆盖交错更正回包一致性、并发追加序号唯一、
入账前/提交时两阶段锁超时的 503 可重试与回滚保账、以及提交后重读失败不影响成功回包。

## 数据与配置

- 所有数据在单个 SQLite 文件中，两张表：`sessions`（上下限、交班方位）与
  `records`（`session_id` + `seq` 唯一，按 `seq` 排序即入账顺序）。
- 环境变量 `DATABASE_PATH` 控制数据库文件路径；目录不存在会自动创建。
- 环境变量 `DB_LOCK_TIMEOUT` 控制 SQLite 等锁时长（秒，浮点，默认 `5`；设 `0`
  表示不等待）。并发写在 `BEGIN IMMEDIATE` 写事务内串行化；超时返回 503 可重试。
  容器内仍使用 `DATABASE_PATH=/data/pantilt.db` 与命名卷 `pantilt-data`，
  卷与成功响应格式均未改动。
- 更正为原地更新该行并写 `updated_at`；不保留历史版本（如需审计留痕可后续加
  `record_revisions` 表）。

## 实际验证情况（本次修复）

- `python3 -m pytest tests/ -q`：**32 项全部通过**（solver 13 + API 14 + 并发/锁 5）。
  新增的 5 项并发测试在**修复前的原始代码**上全部失败，且失败现象正是本任务描述的缺陷
  （交错回包串号、并发追加撞 `UNIQUE(session_id, seq)`、锁冲突裸抛
  `sqlite3.OperationalError` → 500），在修复后全部通过。
- **缺陷复现（修复前基线）**：对原始代码起真实 uvicorn，8 线程 × 25 轮并发把同一笔
  更正成 5 个不同自洽值，200 个回包中 **17 个与本请求不符**（如发出 (160,100,130)
  却回 (165,95,125)）；另用"武装后让写库后的台账重读抛 `database is locked`"
  确定性复现：更正已落库而 `PUT` 返回 **500 Internal Server Error**。
- **修复后同样的重压脚本**：200/200 回包全部与本次入账一致，0 串号、0 非 200；
  上述"提交后重读失败"场景下 `PUT` 返回 **200** 且回包就是本次更正值（PUT 路径对
  独立重读函数的调用次数为 0，台账在事务内读回）。
- 真实 uvicorn（与 Dockerfile 相同的 `uvicorn app.main:app --host 0.0.0.0 --port 8000`
  启动方式，`DATABASE_PATH` 指向独立 DB）上跑 `python3 scripts/smoke_test.py`：
  **24 项断言全部通过**，含新增的 5 轮 × 4 线程交错更正检查（20 个并发回包逐一核对
  与本次请求一致）。
- **锁超时两阶段实测（真实 SQLite 文件锁 + HTTP）**：外部连接持有 `BEGIN IMMEDIATE`
  写锁时，`PUT` 在等锁 5s（`DB_LOCK_TIMEOUT=5`）后返回
  `503 database_lock_timeout / retryable=true / stage=acquire`，台账未变，释放锁后
  重试 0.02s 返回 200；外部连接持有 SHARED 读事务时，更正走完写入、在 `COMMIT`
  升级锁时超时，返回 `503 ... stage=commit` 且事务回滚（第 1 笔仍是原值），释放后
  重试同样 200。pytest 中以 `DB_LOCK_TIMEOUT=0.4` 对两阶段做了确定性断言。
- 用 curl 完整走了 /docs 推荐的 8 步剧情并额外核对：成功更正 `200` 回包含整本
  `records`（带 `updated_at`）、`possible_cumulative_angles=[-660,-300,60,420,780]`、
  余量 `顺120/逆240`；矛盾更正 `409` 的 `earliest_failing_seq=2`、
  `failing_record` 为第 2 笔、`possible_cumulative_angles_before` 与候选串复核一致；
  随后 `GET /api/sessions/{id}` 显示好更正已入账、坏更正未入账。
- `/docs` 及其引用的 Swagger UI JS/CSS/图标均由本服务本地提供（HTTP 200），
  无 CDN 依赖；`/openapi.json` 含全部业务路径，PUT/POST 的 responses 已声明
  `409` 与 `503` 契约。`python3 -m compileall app tests scripts` 通过。
- Docker Compose：`docker-compose.yml` 经官方 Compose v2.32.4 二进制
  `docker compose config` 渲染校验**退出码 0**（服务、`8000:8000` 端口、
  `pantilt-data` 命名卷 → `/data`、`DATABASE_PATH=/data/pantilt.db`、healthcheck
  均与原来一致）；YAML 解析通过。

## 待补 / 环境限制

- 本交付所在的沙箱**没有 Docker/Compose 守护进程、没有 docker 二进制、没有
  `/var/run/docker.sock`，当前用户也无 sudo**（仅有 node 镜像自带的 entrypoint 脚本），
  因此 `docker compose up --build` 的实际镜像构建与容器启动**未能在本机执行**；
  根less 容器所需的 `newuidmap`/`rootlesskit`/`slirp4netns`/`runc` 等也均缺失。
  已用与 Dockerfile 完全相同的 uvicorn 启动命令在本机 Python 3.11 + 安装
  `requirements.txt`/`requirements-dev.txt` 后完成全部功能、并发与锁验证
  （镜像基址 `python:3.12-slim` 与本机 3.11 仅小版本差异，依赖均为纯 Python/
  标准库 sqlite3）。请在装有 Docker 的环境执行：

  ```bash
  docker compose up --build -d
  # 浏览器打开 http://localhost:8000/docs 走更正/查账；随后：
  python3 scripts/smoke_test.py http://localhost:8000
  ```

  SQLite 数据仍在命名卷 `pantilt-data`（容器内 `/data/pantilt.db`），
  `docker compose down` 不删卷，`docker compose down -v` 才清账。
- 未做鉴权；定位仍是单班组、单机核对工具。本次已补齐**写串行化与锁超时重试契约**，
  但多实例/多机部署（多个 uvicorn 进程共享同一网络文件系统上的 SQLite）不在支持
  范围内——SQLite 单文件 + 本地卷正是本部署形态。
- 更正旧记录目前是原地覆盖，未保留更正前的历史版本；任务要求的"按实际入账复核、
  无解 409 且保留已入账记录、成功回包给本次台账"已满足，审计留痕可作为后续增强
  （如新增 `record_revisions` 表）。
