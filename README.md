# 灌溉支线漏损筛查

柳汀市园林节水小组的纯后端工作流。结合停灌末端压差、夜间基流和表龄，将稀少的核实漏损工单用于支线核查排序。向养护班下发阀区优先序及漏损预测的召回和精确率。

## 目录结构

```text
├── backend/                   构建 FastAPI 服务和后台计算进程
│   ├── migrations/            PostgreSQL 建表脚本，定义用户、数据集、计算任务和审核记录
│   ├── scripts/               装载演示账号和样本数据
│   │   └── seed_demo.py       创建演示用户并导入本项目的样本批次
│   ├── src/                   API 和后台任务共用的 Python 源码
│   │   ├── app.py             FastAPI 应用入口，挂载路由和中间件
│   │   ├── worker.py          后台进程入口，领取并执行队列中的计算任务
│   │   ├── domain/            灌溉支线漏损筛查的输入约束、算法和样本生成逻辑
│   │   │   ├── contract.py    定义观测字段、取值范围和计算参数
│   │   │   ├── algorithm.py   实现直方图梯度提升
│   │   │   ├── trial.py       试关单编码排单、盲测成数校准、报反译码与禁关重排
│   │   │   └── fixture.py     生成演示用的合成观测数据
│   │   ├── models/            读写 PostgreSQL 中的用户、数据集、任务、审计和试关单记录
│   │   ├── routes/            提供登录、数据集导入、任务查询、结果审核和试关单接口
│   │   ├── schemas/           校验数据集、计算任务和试关单的请求字段
│   │   └── services/          处理数据导入、执行计算、导出和试关单并发编排
│   ├── tests/                 试关单域算法与 HTTP/事务集成测试（pytest）
│   ├── Dockerfile             构建 API 和后台进程共用的镜像
│   └── requirements.txt       后端 Python 依赖
├── gateway/                   Nginx 入口配置，将 HTTP 请求转发至后端 API
└── docker-compose.yml         配置网关、API、后台进程、PostgreSQL 和 Redis
```

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18241/healthz
curl --fail http://127.0.0.1:18241/api/workflow
```

直接访问 API 使用端口 19241，通过网关使用 18241，PostgreSQL 映射至 17741。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `greenway-valves-w32.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-irrigation-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/valve-zones` 定位 `greenway-valves-w32.csv`。自有批次通过 `POST /api/valve-zones` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/valve-zones/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 直方图梯度提升 指标 `average_precision`。门槛为 ≥ 0.6，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18241/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-irrigation-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 试关单交接（八根同读数支线、只漏一根）

针对 `greenway-valves-w32` 的八根同读数支线 `GV-01..GV-08`（总表同一读数、恰有一根漏损），在原交接流程上增加**试关单**闭环。核心规则与实现见 `backend/src/domain/trial.py`（纯标准库，可脱离数据库单测）。

- **盲测成数对齐**：八场盲测轮流开漏（`BLIND-W32-08`，固定种子评分 0.91–0.97，校准成数 `0.94125`）。`POST /api/blind-tests` 记录盲测；建单时 `pre_trial_confidence` 必须等于盲测校准值（容差 1e-4），校准成数低于 0.90 一律拒单。
- **整套排好、逐单领取**：`POST /api/trial-plans` 一次生成整套有序试关单（每单一个 `order_no`，如 `TCO-000007`，`seq` 即领取顺序）。默认 `objective=trips_first` 给出**总趟数最少**方案：6 单、停水根次 24，闭合计码为缩短汉明码 `[6,3,3]`，八根支线签名两两汉明距离 ≥ 3。`objective=outage_first` 给出**停水根次最少**方案：15 个互不重叠的单阀单、根次 15、趟数 15（重量和下界证明 W≥15）。响应同时返回 `min_trips_reference`、`min_outage_reference` 与两个最优标记，满足“总趟数和停水根次至少一项最少，再省另一项”。
- **一次报反仍能认漏**：回单按**实关阀号**（`actual_closed_valves`）与总表 `meter_dropped` 构码，最近邻译码可纠正至多 1 个相反报告；`GET /api/trial-plans/{plan_no}/resolution` 返回 `identified_with_reversal`、认准的 `leak_valve`，以及被纠正的 `corrections[].order_no`。全部回单到齐后计划自动置 `completed` 并写入结论。
- **领单与回单复水**：`POST /api/trial-orders/{order_no}/claim` 以状态条件更新 + 行锁保证同一单只有一个领取者；`POST .../receipts` 写入追加式回单（`trial_receipts`），默认按回读实关阀号记录复水并把单置 `restored`；也可 `POST .../restore` 按原单号回读实关阀号补复水。
- **晚到禁关组合与领单并发**：`POST /api/forbidden-combinations` 留存禁关组合（可 `plan_no` 限定）。服务在同一事务内先锁计划行再锁单行，与领单严格串行：已领单按原单号冻结其签发阀组、不受重排影响并照常回读复水；仍为 `planned` 的余单由精确 MILP（scipy/HiGHS，缺失时退化为带界 DFS）在全部禁关组合约束下重排，合并已领单坐标后仍保持距离 ≥ 3（至少可认漏 d≥1）才写回并允许领取；若约束下无法认漏，禁关记录仍落库（`status=infeasible`），余单置 `blocked`、计划置 `blocked`，接口返回 409 `replan_infeasible`，领被冻结单返回 409 `order_blocked`。
- **查单 SLA**：`GET /api/trial-orders/{order_no}` 走 `trial_orders.order_no` 唯一索引（迁移 `003_trial_close.sql`），响应头 `X-Order-Lookup-Ms` 给出服务端耗时；本机压测 240 次并发查单最大值远低于 300 ms。

典型顺序（令牌同上）：

```bash
# 1) 查看八根支线与盲测校准
curl -s http://127.0.0.1:18241/api/valve-branches -H "Authorization: Bearer $T"
curl -s http://127.0.0.1:18241/api/blind-tests -H "Authorization: Bearer $T"

# 2) 建整套试关单（也可内联 blind_rounds 或引用 blind_session_id）
curl -s -X POST http://127.0.0.1:18241/api/trial-plans \
  -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"name":"w32 晨间试关","objective":"trips_first"}'

# 3) 逐单领取 -> 回单（实关阀号 + 总表是否回落；restore 默认 true 即复水）
curl -s -X POST http://127.0.0.1:18241/api/trial-orders/TCO-000001/claim \
  -H "Authorization: Bearer $T" -H 'Content-Type: application/json' -d '{"claimant_name":"养护班甲"}'
curl -s -X POST http://127.0.0.1:18241/api/trial-orders/TCO-000001/receipts \
  -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"meter_dropped":true,"actual_closed_valves":["GV-02","GV-03","GV-06","GV-07"]}'

# 4) 晚到禁关组合（与领单并发；余单自动重排）
curl -s -X POST http://127.0.0.1:18241/api/forbidden-combinations \
  -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  -d '{"plan_no":"TPL-000001","valves":["GV-02","GV-03"],"source":"调度晚到"}'

# 5) 查单（<=300ms）与最终认漏（含一次报反校正）
curl -s http://127.0.0.1:18241/api/trial-orders/TCO-000001 -H "Authorization: Bearer $T"
curl -s http://127.0.0.1:18241/api/trial-plans/TPL-000001/resolution -H "Authorization: Bearer $T"
```

权限：读接口任意已登录角色；建计划、领单、回单、复水、禁关记录允许 `analyst` 与 `reviewer`。演示启动会幂等装载 `BLIND-W32-08` 盲测与示范计划 `绿道w32八支线试关单示范`（6 单）。测试：`cd backend && python -m pytest tests/ -q`（域算法测试无需数据库；API 集成测试在 `DATABASE_URL` 不可达时自动跳过）。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `night_flow` | 0–50 |
| `pressure_drop` | 0–90 |
| `soil_delta` | -20–60 |
| `meter_age` | 0–20 |
| `confirmed_loss` | 0–1 |

调优字段为 `iterations`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
