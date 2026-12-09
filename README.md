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
│   │   │   ├── decision.py    复核门槛与下发动作
│   │   │   ├── dispatch.py    六根线三晚配签/揭签派查核心（枚举、双目标、备用金锁足、并发续配、按签号回读）
│   │   │   ├── pairing.py     配签模块的兼容入口（转发到 dispatch）
│   │   │   ├── tickets.py     签簿/回读兼容入口（转发到 dispatch）
│   │   │   └── fixture.py     生成演示用的合成观测数据
│   │   ├── models/            读写 PostgreSQL 中的用户、数据集、任务和审计记录
│   │   ├── routes/            提供登录、数据集导入、任务查询、结果审核和派查配签接口
│   │   │   └── dispatch.py    `/api/dispatch/*` 配签、三晚揭签会话与按签号回读
│   │   ├── schemas/           校验数据集、计算任务和派查请求字段
│   │   │   └── dispatch.py    六根线、禁停记录、两笔钱与计价策略的请求模型
│   │   └── services/          处理数据导入、执行计算、导出产物和派查会话仓库
│   │       └── dispatch.py    派查服务层再导出（纯领域逻辑，不依赖数据库）
│   ├── tests/                 pytest 验收测试（含题面逐条不变量与 HTTP 端到端）
│   ├── pytest.ini             pytest 配置（pythonpath=.）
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

## 三晚配签派查（改造后的派查流程）

原派查流程对同分支的六根线“抽两根、总是头两根”，首两根永远被查、其余永远轮空。
`src/domain/dispatch.py` 把它改造为**三晚各揭一对、六根不重查**的配签流程，纯标准库
实现，配签枚举规模固定（六根 15 个完美匹配），单次配签实测约 0.2 ms，验收线 300 ms。

### 规则与实现对应

| 题面要求 | 实现 |
|---|---|
| 六根同分支线，三晚各揭一对、不重查 | 六根线枚举全部完美匹配（3 对），会话按第 1/2/3 晚各揭一枚签，三对恰好覆盖六根一次 |
| 首晚各根机会相等 | 首晚在选定计划的三枚签中均匀抽一枚；三签瓜分六根，每根首晚上场概率严格 `1/3`。另提供 `fair_first_night_table`：在全部合法匹配上“等概率匹配 + 等概率签位”，对任意禁停图都给出相等根概率 |
| 禁同停的不配对 | `BanRecord` 禁停边命中的匹配直接剔除；初始记录与晚到记录同约束；无合法匹配抛 `NoFeasibleMatching`（HTTP 409） |
| 同沟省开挖 | 一对线同 `trench` 只开一次沟：`开挖费 = dig_fee 之和 + 1 × trench_open_fee`，异沟为 `+2 ×`；也可用 `policy.pair_excavation` 给每对显式报价 |
| 分洼地防同淹 | 同 `depression` 的一对计 `depression_loss`（默认 `same_depression_loss`），跨洼地为 0；目标为三对同淹损失合计 |
| 两目标不能同时最低 | 求 `avg_excavation` 与 `flood_loss` 的全局最低；存在同时最低匹配则选 `joint_minimum` |
| 保住一项最低 + 备用金锁足 | `preserve="excavation"/"flood"/"auto"`：保住指定（或按题面顺序优先开挖）目标到全局最低；另一项超出其最低的**总金额**必须 ≤ 该项钱袋余额，否则抛 `ReserveShortfall`（HTTP 409）且不揭签。认证结果含 `minima/excess/reserve_locks/gate/options` |
| 晚到禁停与揭签并发 | `DispatchSession.reveal_next(late_bans=...)` 在同一把可重入锁内线性化：已揭原签按签发原价 `照价记工`（晚到禁停即使正撞该对也只留痕、不追溯）；剩余四根用最新禁停集与扣账后的两笔钱重新配两签，旧余签标记 `superseded` 但报价仍可回读 |
| 余签按剩余两笔钱续配 | 两笔钱 `funds.excavation`（开挖费）/ `funds.flood`（同淹备用金）按已记工金额扣减，续配以剩余余额作为金锁足门槛 |
| 按签号回读每对机会和占款 | `GET /api/dispatch/sessions/{id}/tickets/{sign_no}` 或 `session.read_ticket(sign_no)` 返回 `chance`（机会）与 `occupied/占款`（开挖、同淹、合计）；`GET .../sessions/{id}` 返回整簿、事件与两笔钱台账 |
| 配签 ≤ 300 ms | 每次 `plan_dispatch` 回报 `elapsed_ms`，会话回读含 `max_plan_ms/within_300ms`；测试断言全部 < 300 ms |

每枚签（Ticket）同时给出英文与中文键：`sign_no/签号`、`pair/对`、`chance/机会`、
`excavation_fee/开挖费`、`flood_loss/同淹损失`、`occupied/占款`。

### HTTP 接口（无需登录，随 API 与网关暴露）

| 方法与路径 | 作用 |
|---|---|
| `GET /api/dispatch/rule` | 规则、术语映射与 300 ms 验收线 |
| `GET /api/dispatch/demo` | 题面同款六根冲突场景一站式跑通（含并发晚到禁停） |
| `POST /api/dispatch/plans` | 只配签不揭签，返回三枚签、机会表、双目标认证与自检 |
| `POST /api/dispatch/runs` | 一次性跑完三晚（请求可带 `late_bans`），返回整簿回读与 `spec_compliance` |
| `POST /api/dispatch/sessions` | 建会话并完成首次配签，返回 `session_id` 与回读 |
| `POST /api/dispatch/sessions/{id}/reveal` | 揭下一晚签，body 可带 `late_bans` 与 `draw_seed`（可复现） |
| `POST /api/dispatch/sessions/{id}/late-bans` | 单独提交晚到禁停记录（线程安全） |
| `GET /api/dispatch/sessions/{id}` | 整簿回读：三晚、全部签、钱账、事件、耗时 |
| `GET /api/dispatch/sessions/{id}/tickets/{sign_no}` | 按签号回读机会与占款 |

`POST /api/dispatch/runs` 请求样例（六根、两笔钱、计价参数、首晚并发晚到禁停）：

```bash
curl --fail http://127.0.0.1:18241/api/dispatch/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "lines": [
      {"id":"GW-01","trench":"东沟","depression":"洼一","dig_fee":10},
      {"id":"GW-02","trench":"东沟","depression":"洼二","dig_fee":10},
      {"id":"GW-03","trench":"西沟","depression":"洼一","dig_fee":10},
      {"id":"GW-04","trench":"西沟","depression":"洼二","dig_fee":10},
      {"id":"GW-05","trench":"北沟","depression":"洼三","dig_fee":10},
      {"id":"GW-06","trench":"北沟","depression":"洼三","dig_fee":10}
    ],
    "funds": {"excavation_fund": 2000, "flood_reserve": 600},
    "policy": {"trench_open_fee": 100, "same_depression_loss": 300,
               "depression_loss": {"洼三": 500}},
    "preserve": "auto", "seed": 20261209,
    "late_bans": [{"a":"GW-05","b":"GW-06","reason":"晚到禁停"}]
  }'
```

该场景中“同沟最优匹配”（三对同沟，平均开挖 120、同淹 500）与“分洼最优匹配”
（同淹 0、平均开挖 186.67，开挖总超额 200）恰好冲突：`auto` 在同淹备用金 600
足够锁足 500 超额时保住开挖最低；若备用金不足则自动改保同淹最低，两方向都锁不足时
返回 409 且不揭签。

### 本地运行与验收测试

```bash
cd backend
python scripts/demo_dispatch.py          # 打印完整回读 JSON
python -m pytest tests/ -q               # 89 条需求/性质/HTTP/CLI 测试
```

本环境内置解释器为 `/opt/solo2611/python/bin/python`（已装 pytest/fastapi/httpx）。

核心也可直接在 Python 中使用：`from src.domain.dispatch import plan_dispatch, run_dispatch, DispatchSession`
（兼容入口 `src.domain.pairing`、`src.domain.tickets`、`src.domain.signbook`、
`src.services.dispatch` 均转发到同一实现；中文别名 `配签`、`三晚派查`、`派查会话`
可用）。派查接口为纯内存算法表面，不读写 PostgreSQL/Redis；既有鉴权业务接口不变。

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
