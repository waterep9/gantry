# Gantry · AI Agent 工具执行平台

一个可运行的「agent 调工具」治理层：**工具契约注册 → 策略与人工审批 → 预算账本 → 幂等执行 → 熔断/重排/死信 → 事件、审计与指标**。

Gantry 要解决的不是「agent 能不能调通一个工具」，而是当 agent 真的能改数据、动资金、删订单时，工程团队必须回答的那几个问题：

- 这个工具是谁发布的、契约是什么、改过几版，正在跑的 agent 用的是哪一版？
- agent 有能力退款，就代表它应该能退吗？谁批准？能不能自批？
- 一次会话花掉多少额度？超了是拒绝还是排队？失败的那次扣不扣钱？
- 上游抖动时，重试会不会把「扣款」执行两遍？
- 上游持续不可用时，是每个调用都等满超时，还是快速失败并在恢复后自动补？
- 出了事故，能不能证明「谁在什么时候批准了什么」，而且事后没被改过？

> 一句话：**把工具调用当成一次需要契约、预算、授权与证据的事务**，而不是一次随手 `requests.post`。

---

## 30 秒跑起来

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

gantry demo            # 同时拉起「演示上游」+ 平台 + 预置工具/主体/示例运行
# 浏览器打开 http://127.0.0.1:8080 ，粘贴命令行输出的令牌（operator 可体验审批）
```

也可以分开跑：

```bash
gantry upstream                       # 演示业务系统，127.0.0.1:8099
gantry seed --demo-url http://127.0.0.1:8099
gantry serve --port 8080
```

`gantry demo` 会打印四类主体令牌（只显示一次，明文不入库）：

| 主体 | 用途 | 关键作用域 |
| --- | --- | --- |
| `agent` | 发起工具调用 | `runs:invoke` + 各业务能力（含 `billing:refund`，但仍会被策略拒绝） |
| `operator` | 审批破坏性操作 | `approvals:decide` |
| `builder` | 编辑/发布工具与策略 | `tools:write` `tools:publish` `policy:write` |
| `admin` | 密钥、死信重放、运维 | `admin` |

---

## 它长什么样

**总览**：工具数、待审批、运行与作业队列、熔断状态。

![控制台总览](docs/console-overview.png)

**运行时间线**：每一步的工具、版本、状态、成本、重试次数、错误码与输出；右侧可直接发起调用、审批破坏性操作。

![运行时间线](docs/console-run.png)

**工具契约**：版本不可变、Schema、副作用等级、成本、所需作用域、出站地址。

![工具契约](docs/console-tools.png)

更多截图见 `docs/console-policies.png`、`docs/console-approvals.png`、`docs/console-audit.png`、`docs/console-metrics.png`。

---

## 架构

```mermaid
flowchart LR
  A["Agent / SDK / 控制台"] -->|"Bearer Key"| API["HTTP API"]
  subgraph G["Gantry 单进程（可水平扩展）"]
    API --> GUARD["鉴权 · 作用域 · 令牌桶"]
    GUARD --> REG["工具目录<br/>版本不可变"]
    GUARD --> POL["策略引擎<br/>allow / deny / 需审批"]
    GUARD --> RUN["运行编排<br/>run / step 状态机"]
    RUN --> BUD["预算账本<br/>预留 · 结算 · 释放"]
    RUN --> APR["人工审批<br/>职责分离"]
    RUN --> IDEM["幂等闸门"]
    RUN --> EXEC["连接器执行器"]
    EXEC --> NET["出站校验<br/>白名单 · 禁重定向 · 体积上限"]
    EXEC --> BRK["熔断器<br/>按工具@版本"]
    QUEUE["作业队列<br/>租约 · 退避 · 死信"] --> RUN
    RUN --> EVT["事件流 · SSE"]
    RUN --> AUD["审计哈希链"]
    RUN --> MET["Prometheus 指标"]
  end
  EXEC --> UP["业务上游（HTTP）"]
  DB[("SQLite WAL<br/>可替换为 PostgreSQL")] --- RUN
```

分层职责（自上而下）：

| 层 | 模块 | 职责 | 关键设计 |
| --- | --- | --- | --- |
| 接入 | `api.py` / `security.py` | 鉴权、作用域、限流、错误映射 | 令牌只存摘要；请求级错误（4xx）与调用失败（200+失败步骤）严格区分 |
| 契约 | `registry.py` / `jsonschema.py` / `templating.py` | 工具版本、Schema 校验、入参到请求的编译 | 发布即校验；草稿可改、发布不可变；单活版本 + 运行期钉版本 |
| 治理 | `policy.py` / `runs.py`(审批) | 能力边界之外的「该不该调」 | 规则按优先级首命中；破坏性默认审批；申请人 ≠ 审批人 |
| 执行 | `executor.py` / `breaker.py` / `netguard.py` | 受控 HTTP 调用与故障处理 | 不跟随重定向；响应体流式截断；按工具熔断；重试只对幂等调用 |
| 账务 | `runs.py`(预算) | 预留/结算/释放与台账 | 单条条件 UPDATE 保证不超卖；失败释放、成功结算、审批通过才占用 |
| 异步 | `jobs.py` | 异步步骤、审批后执行、熔断重排、死信 | 租约 + 心跳超时回收；`visible_at` 延迟重排；死信可重放 |
| 证据 | `audit.py` / `events.py` / `metrics.py` | 审计哈希链、运行事件、指标 | 审计对落库字符串直接哈希；事件序号与数据变更同事务 |

数据模型（核心表）：

```
tools ──< tool_versions            # 目录 + 不可变版本
runs ──< run_steps ──< step_attempts
  │         └── approvals
  ├──< budget_entries               # 预留 / 结算 / 释放 台账
  ├──< run_events                   # 单调 seq
  └──< jobs                         # 异步 / 重排 / 死信
policy_rules        audit（哈希链）       api_keys（仅摘要）
```

设计细节与取舍写在 [`docs/architecture.md`](docs/architecture.md)。

---

## 核心不变量（有测试兜底）

| 不变量 | 如何保证 | 对应测试 |
| --- | --- | --- |
| 预算绝不超卖 | `UPDATE runs SET reserved=reserved+? WHERE ... reserved+settled+?<=budget` 的 rowcount 决定成败 | `test_budget_never_oversells`（12 并发 / 预算 10 / 成本 3 → 恰好 3 次成功） |
| 台账自洽 | 每次预留/结算/释放同事务写 `budget_entries`，并有 `verify_budget` 复算 | `test_budget_ledger_balanced`、`test_budget_verify_detects_manual_drift` |
| 幂等键只执行一次 | `(run_id, idempotency_key)` 唯一索引 + 写事务内二次查 | `test_concurrent_same_idempotency_key_executes_once`（6 并发，上游只被调 1 次） |
| 审批只生效一次 | 先条件更新 `approvals.status='pending'`，rowcount 为 0 即冲突 | `test_concurrent_approval_only_one_wins`（5 并发只有 1 个成功） |
| 申请人不能自批 | 比对 `requested_key` 与审批人，除非显式 admin | `test_requester_cannot_self_approve` |
| 失败不扣费 | 失败只释放预留；仅「上游已执行但输出契约不符」照常计费 | `test_upstream_failure_releases_budget`、`test_output_schema_violation_charges_but_fails` |
| 审计不可悄悄篡改 | 每条记录把前一条摘要纳入自身哈希，校验重算 | `test_audit_tamper_is_detected` |
| 事件顺序 = 事实顺序 | `seq` 在同一写事务内取 `MAX+1`，SSE 支持续传 | `test_events_are_monotonic` |

---

## 契约与执行：一个工具长什么样

```json
{
  "description": "对订单发起扣款，amount 单位为分；支持幂等键避免重复扣款。",
  "side_effect": "write",
  "cost": 5,
  "max_attempts": 1,
  "retry_safe": false,
  "scopes": ["payments:charge"],
  "input_schema": {
    "type": "object",
    "properties": {
      "order_id": {"type": "string", "pattern": "^O-[0-9]{4}$"},
      "amount": {"type": "integer", "minimum": 1, "maximum": 500000},
      "currency": {"type": "string", "enum": ["CNY", "USD"]}
    },
    "required": ["order_id", "amount"],
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "properties": {"payment_id": {"type": "string"}, "status": {"type": "string"},
                    "amount": {"type": "integer", "minimum": 1}},
    "required": ["payment_id", "status", "amount"]
  },
  "connector": {
    "type": "http",
    "method": "POST",
    "url": "https://payments.internal/charge",
    "headers": {"Authorization": "Bearer {{env.PAYMENTS_TOKEN}}"},
    "body": {"order_id": "{{input.order_id}}", "amount": "{{input.amount}}",
             "currency": "{{input.currency?}}"},
    "timeout_ms": 3000,
    "max_response_bytes": 65536,
    "response_map": {"payment_id": "body.payment_id", "status": "body.status",
                     "amount": "body.amount"}
  }
}
```

几个刻意的选择：

- **自己实现受限 JSON Schema**（`jsonschema.py`）：只支持被显式枚举的关键字，未知关键字在发布期直接报错。拼错 `required` 后静默失效，比拒绝发布危险得多。
- **模板只支持「取路径」**（`templating.py`）：不支持表达式、过滤器、循环。工具作者能越界的地方越少，求值器 30 行可审计。
- **`{{input.currency?}}` 可选语义**：路径缺失渲染为 null，JSON 请求体会整键移除，对应「可选参数」；不带 `?` 的缺失是硬错误 —— 把 `amount` 渲染成空串打到上游，比失败更糟。
- **`secret_refs` 显式声明**：模板只能读声明过的环境变量，发布期校验；秘密不进数据库、不进 API 响应。

---

## API 速览

完整清单见 [`docs/api.md`](docs/api.md)，也可直接访问 `/docs`（OpenAPI）。

```bash
# 建一个运行（预算 40 点）
curl -sX POST localhost:8080/api/runs -H "Authorization: Bearer $AGENT" \
  -H 'Content-Type: application/json' -d '{"title":"工单处理","budget":40}'

# 调用工具（写操作带幂等键）
curl -sX POST localhost:8080/api/runs/$RUN/steps -H "Authorization: Bearer $AGENT" \
  -H 'Content-Type: application/json' \
  -d '{"tool":"payments.charge","input":{"order_id":"O-1002","amount":8800},"idempotency_key":"charge-O-1002"}'

# 破坏性操作 → 202 待审批
curl -sX POST localhost:8080/api/runs/$RUN/steps -H "Authorization: Bearer $AGENT" \
  -H 'Content-Type: application/json' \
  -d '{"tool":"orders.purge","input":{"order_id":"O-1003"}}'

# 审批人批准（申请人自己批会 403）
curl -sX POST localhost:8080/api/approvals/$APPROVAL/decision \
  -H "Authorization: Bearer $OPERATOR" -H 'Content-Type: application/json' \
  -d '{"decision":"approve","note":"核对工单"}'

# 模型可见的工具清单（OpenAI function calling 格式）
curl -s "localhost:8080/api/manifest?format=openai" -H "Authorization: Bearer $AGENT"
```

主要端点：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/runs` | 创建运行（预算、标题、幂等键） |
| POST | `/api/runs/{id}/steps` | 发起工具调用（同步 200 / 异步或待审批 202） |
| GET | `/api/runs/{id}` | 运行详情（步骤、预算、审批） |
| GET | `/api/runs/{id}/events/stream` | SSE 事件流（Last-Event-ID 续传） |
| POST | `/api/approvals/{id}/decision` | 批准 / 拒绝 |
| GET/POST/PUT/DELETE | `/api/policies` | 策略规则与试算 |
| POST | `/api/tools`、`/publish` | 工具草稿与发布 |
| GET | `/api/manifest` | 导出模型可用工具 |
| GET | `/api/audit/verify` | 审计链校验 |
| GET | `/api/budget/verify` | 预算台账复算 |
| GET | `/metrics` | Prometheus 文本指标 |

**状态码语义**（有意区分）：

- `4xx`：请求本身有问题 —— 缺作用域、策略拒绝、入参不合契约、预算不足、运行已关闭。被拒绝的调用仍会落一条 `rejected` 步骤，便于审计「agent 想做什么但被拦了」。
- `200` + `step.status=failed`：调用确实发出去了，但上游超时 / 5xx / 熔断 / 输出不符契约。对 agent 来说这是可处理的**结果**，不该中断整个循环。

---

## 可靠性与可观测性

- **重试分类**：只读（或 `retry_safe`）才自动重试；写工具默认单次执行，避免重复副作用。4xx 不重试也不计熔断，429 单独处理（背压，不是故障）。
- **熔断**：按 `工具@版本` 隔离，连续失败达阈值后打开；冷却后单探针半开；打开期间 1ms 内快速失败，异步步骤则被重排到冷却结束，而不是直接判死。
- **死信**：重试预算耗尽进 `dead`，可人工重放；重放会重新占用预算、重置步骤状态，绝不「免费重跑」。
- **响应防护**：不跟随 3xx（防白名单绕过）、响应体按字节流截断（防内存打爆）、URL 白名单 + 禁 userinfo + 内网地址拒绝。
- **审计**：运行、审批、工具发布、策略变更、死信重放全部入链；`/api/audit/verify` 可证明未被改写。
- **指标**：`gantry_steps_total{tool,status}`、`gantry_step_latency_ms`、`gantry_budget_settled_total`、`gantry_breaker_state`、`gantry_jobs_*`、`gantry_tool_rate_limited_total` 等。

---

## 验证结果

### 单元 / 集成测试

```
155 passed（pytest，约 33s）
```

覆盖：Schema 子集语义、模板求值、目录版本与发布校验、策略优先级、执行器分类与重试、熔断三态、预算与幂等并发、审批与职责分离、死信重放、租约回收、审计防篡改、HTTP 状态码语义、SSE。

### 端到端故障演练（真实 HTTP + 独立上游进程）

```bash
python scripts/scenarios.py     # 41/41 通过
```

12 组场景：正常链路与契约、权限边界、审批（含自批被拒、批准后自动执行）、幂等重放、预算硬限、单次/持续 5xx、熔断快速失败与半开恢复、超大响应与重定向、异步死信与重放、并发预算不超卖、模型清单与指标审计、关闭保护。

### 压测（Windows 单进程、本机环回、每次调用 1 点）

| 并发 | 直连上游 rps | 经 Gantry rps | 网关 p50 | 网关 p95 | 网关 p99 |
| --- | --- | --- | --- | --- | --- |
| 1 | 911 | 317 | 2.3ms | 5.1ms | 17.7ms |
| 4 | 1166 | 251 | 4.2ms | 59.0ms | 101.7ms |
| 8 | 1150 | 218 | 6.8ms | 128.9ms | 284.6ms |
| 16 | — | 189 | 12.4ms | 291.1ms | 666.3ms |

解读（也写进 README 而不是藏起来）：

- 每次调用含 **3 次写事务**（建步骤+预留、置 running、结算+追加尝试），写锁在进程内串行化；并发升高后排队而非并行，**吞吐反而下降、长尾拉长**。这是单进程 SQLite 的运行时瓶颈，不是架构上限。
- 第一版压测得到「直连 5 rps」的假数据，原因是每请求新建 `httpx.Client`；改为线程内复用连接池后才是上表。压测脚本本身也会骗人。
- 横向扩展路径：PostgreSQL 替换 SQLite、预算改为行级锁/乐观版本、按 run 分片；API 层本身无状态（除熔断器进程内状态）。

复现：`python scripts/bench.py`（结果写 `docs/bench.json`）。

---

## 部署

### Docker Compose（演示形态）

```bash
docker compose up --build
# 平台 http://localhost:8080
```

`docker-compose.yml` 起两个容器：`upstream`（演示业务系统）与 `gantry`（平台）。启动时 `docker/entrypoint.sh` 先 `seed` 再 `serve`。

> 诚实说明：开发机未安装 Docker，本文的容器配置只做过 `docker-compose.yml` 的 YAML 结构校验与镜像构建脚本审查，**没有实际跑起过容器**。非容器路径（`pip install` + `gantry serve`）已实测可用；容器里跑不通时优先检查两处：演示上游地址是否指向 `http://upstream:8099`（`GANTRY_DEMO_BASE_URL`）、以及 `data/` 卷的写权限（镜像内以非 root 用户运行）。

### 生产化建议

| 关注点 | 现状 | 上线前建议 |
| --- | --- | --- |
| 存储 | SQLite WAL（单写者） | 换 PostgreSQL；`Store` 已把 SQL 收敛在一处 |
| 密钥 | 只存 sha256 摘要；工具秘密走环境变量 | 接 Vault/KMS，`secret_refs` 换成引用解析器 |
| 多副本 | API 无状态，但熔断器状态在进程内 | 熔断状态外置到 Redis，或接受「每副本独立熔断」 |
| 限流 | 进程内令牌桶 | 网关级/Redis 全局限流 |
| 审计 | 单机哈希链 | 定期锚定到外部存储（对象存储 + 时间戳），防整库替换 |
| 出站 | 主机白名单 | 加 egress 代理 + DNS 解析后的私网校验 |

---

## 目录结构

```
src/gantry/
  app.py           装配与生命周期          api.py           HTTP 路由
  store.py         SQLite/事务             security.py      鉴权/作用域/令牌桶
  registry.py      工具与版本              jsonschema.py    受限 Schema 校验
  templating.py    入参→请求模板           policy.py        策略引擎
  runs.py          运行/步骤/预算/审批     executor.py      受控 HTTP 执行
  breaker.py       熔断三态                netguard.py      出站校验
  jobs.py          作业队列/租约/死信      events.py        事件流
  metrics.py       指标                    audit.py         审计哈希链
  demo_upstream.py 演示业务系统            demo.py          预置工具/主体
  cli.py           seed / serve / demo / verify
  static/index.html 单页控制台
tests/             155 个 pytest
scripts/           scenarios.py（41 项演练）、bench.py（压测）、demo_data.py
docs/              架构说明、API 文档、截图、压测结果
```

---

## 已知边界（不假装没有）

- 出站校验只做**主机白名单**，不做 DNS 解析后的私网判定（每次调用解析会让 p99 不可控）；依赖「白名单主机本身受控」。生产建议加 egress 代理。
- 漏斗式单写者：并发写吞吐受 SQLite 限制；这是刻意的部署简化，替换成本被压在 `Store` 一层。
- 审批没有多级会签，只有「单人 + 不能自批」；多级审批需要再加一条 `approval_steps` 表。
- 工具连接器只实现 HTTP；gRPC / 消息队列连接器是清晰但未做的扩展点。

## License

MIT
