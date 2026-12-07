# API 文档

所有接口除 `/api/health` 外都需要 `Authorization: Bearer <key>`。
错误统一为：

```json
{"error": {"code": "forbidden", "message": "缺少工具能力作用域：['orders:purge']",
           "details": {"step_id": "stp_…"}}}
```

## 鉴权与作用域

| 作用域 | 能力 |
| --- | --- |
| `tools:read` | 读目录、契约、模型清单、策略试算 |
| `tools:write` | 建工具、改草稿、开新版本 |
| `tools:publish` | 发布 / 废弃版本 |
| `runs:read` | 读运行、步骤、事件 |
| `runs:invoke` | 建运行、发起调用、关闭运行 |
| `approvals:decide` | 审批 |
| `policy:write` | 策略增删改 |
| `audit:read` | 审计链 |
| `metrics:read` | `/metrics` |
| `admin` | 密钥管理、死信重放、审批超时清扫（并隐含 `ops:breakglass`） |

工具还会声明**业务能力作用域**（如 `payments:charge`）；主体必须同时具备平台作用域与工具作用域。

## 健康与运维

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 无鉴权，返回服务与上游地址 |
| GET | `/api/overview` | 工具/运行/作业/熔断/预算总览 |
| GET | `/api/network` | 出站白名单与防护开关 |
| GET | `/metrics` | Prometheus 文本格式 |
| GET | `/api/audit` | 最近审计记录 |
| GET | `/api/audit/verify` | 校验哈希链，返回 `valid/entries/broken_at` |
| GET | `/api/budget/verify` | 复算预算台账 |
| GET | `/api/jobs` | 作业列表与队列深度（admin） |
| POST | `/api/jobs/{id}/replay` | 重放死信（重新占预算，admin） |
| POST | `/api/approvals/expire` | 手动触发审批超时清扫（admin） |

## 密钥

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/keys` | 列出主体（不含明文） |
| POST | `/api/keys` | 创建，**明文仅返回一次** |
| DELETE | `/api/keys/{id}` | 吊销 |

```bash
curl -sX POST localhost:8080/api/keys -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"billing-agent","scopes":["runs:invoke","payments:charge"]}'
# {"id":"key_…","key":"gk_…","scopes":[...],"masked":"key_…"}
```

## 工具目录

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/tools?q=&status=` | 列表 |
| GET | `/api/tools/{name}` | 详情（全部版本与 spec） |
| POST | `/api/tools` | 创建（含 v1 草稿） |
| PUT | `/api/tools/{name}/versions/{v}` | 更新草稿（仅 draft） |
| POST | `/api/tools/{name}/versions` | 从最新版本复制新草稿 |
| POST | `/api/tools/{name}/versions/{v}/publish` | 发布（校验 + 旧版本废弃） |
| POST | `/api/tools/{name}/versions/{v}/deprecate` | 废弃 |
| POST | `/api/tools/{name}/validate` | 只校验入参，不执行 |
| GET | `/api/manifest?format=openai\|anthropic` | 模型可见工具清单 |

`/api/manifest` 只包含当前主体**策略允许或需审批但不被拒绝**的已发布工具；被 deny 的工具不会暴露给模型。

## 运行与调用

### 创建运行

```bash
curl -sX POST localhost:8080/api/runs -H "Authorization: Bearer $AGENT" \
  -H 'Content-Type: application/json' \
  -d '{"title":"工单处理","budget":40,"idempotency_key":"ticket-123"}'
```

`budget` 省略时取服务默认值（100），上限 5000。

### 发起调用

```bash
curl -sX POST localhost:8080/api/runs/$RUN/steps -H "Authorization: Bearer $AGENT" \
  -H 'Content-Type: application/json' \
  -d '{"tool":"orders.lookup","input":{"order_id":"O-1001"},"async":false,"idempotency_key":"look-1"}'
```

```json
{
  "step": {"id":"stp_…","seq":1,"tool":"orders.lookup","tool_version":1,
            "status":"succeeded","side_effect":"read","cost":1,"attempt":1,
            "output":{"order":{"id":"O-1001","status":"paid","amount":19900}},
            "error_code":null},
  "run": {"id":"run_…","budget":40,"reserved":0,"settled":1,"remaining":39,
           "step_counts":{"succeeded":1}},
  "pending": false, "replayed": false
}
```

返回码：

| 码 | 含义 |
| --- | --- |
| 200 | 已执行（步骤 `succeeded` 或 `failed`，看 step.status） |
| 202 | 已受理：`awaiting_approval` 或异步 `queued` |
| 401/403 | 令牌无效、缺平台作用域、缺工具作用域、策略拒绝 |
| 404 | 运行或工具不存在 |
| 409 | 预算不足（`budget_exceeded`）、运行已关闭（`run_closed`） |
| 422 | 入参不合契约（`details.errors` 含字段级错误）、请求体不合法 |

### 其他运行接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/runs?status=&owner=&limit=` | 列表（含步骤计数） |
| GET | `/api/runs/{id}` | 详情（步骤 + 预算 + 审批） |
| POST | `/api/runs/{id}/close` | 关闭；`force=true` 取消在途步骤并释放预留 |
| GET | `/api/steps/{id}` | 步骤详情（含每次尝试的延迟与错误） |
| GET | `/api/runs/{id}/events?after=` | 事件列表 |
| GET | `/api/runs/{id}/events/stream` | SSE，支持 `Last-Event-ID` |

## 审批

```bash
curl -s localhost:8080/api/approvals?status=pending -H "Authorization: Bearer $OPERATOR"
curl -sX POST localhost:8080/api/approvals/$ID/decision -H "Authorization: Bearer $OPERATOR" \
  -H 'Content-Type: application/json' -d '{"decision":"approve","note":"核对完成"}'
```

- `decision` 只能是 `approve` / `deny`；
- 申请人自批 → 403（除非 admin）；
- 已处理 / 已超时 → 409；
- 批准时预算不足 → 409 `budget_exceeded`，审批置 `denied`，步骤 `failed`。

## 策略

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/policies` | 规则列表（按优先级） |
| POST | `/api/policies` | 新建 |
| PUT | `/api/policies/{id}` | 更新 |
| DELETE | `/api/policies/{id}` | 删除 |
| POST | `/api/policies/simulate` | 试算 |

规则字段：

```json
{
  "priority": 20,
  "name": "破坏性操作必须人工审批",
  "effect": "require_approval",
  "tool_pattern": "*",
  "side_effects": ["destructive"],
  "principal_scopes": [],
  "unless_scope": "ops:breakglass",
  "approver_scope": "approvals:decide",
  "note": "值班主体可跳过审批",
  "enabled": true
}
```

匹配语义：按 `priority` 升序，第一条命中即生效；`side_effects` 为空表示任意；`principal_scopes` 需全部具备；`unless_scope` 表示「主体缺少该作用域时」才匹配；未命中默认放行。

## 指标

`/metrics` 主要指标：

| 指标 | 类型 | 标签 | 含义 |
| --- | --- | --- | --- |
| `gantry_steps_total` | counter | tool, status | 步骤结果计数 |
| `gantry_step_latency_ms` | histogram | tool | 端到端调用延迟（含重试） |
| `gantry_step_retries_total` | counter | tool | 执行器内部重试次数 |
| `gantry_step_rescheduled_total` | counter | tool | 作业级重排次数 |
| `gantry_steps_rejected_total` | counter | code | 被拒原因分布 |
| `gantry_budget_settled_total` | counter | tool | 结算点数 |
| `gantry_approvals_requested_total` / `_expired_total` / `_decided_total` | counter | tool / decision | 审批流 |
| `gantry_breaker_state` | gauge | tool | 0 closed / 1 half_open / 2 open |
| `gantry_jobs_queued` / `gantry_jobs_dead` | gauge | — | 队列深度 |
| `gantry_tool_rate_limited_total` | counter | tool | 工具级限流 |
| `gantry_rate_limited_total` | counter | — | 主体级限流 |

## 控制台

`GET /` 返回单页控制台，支持 `?token=gk_…` 深链与 `#/runs/{id}` 等路由；令牌保存在 localStorage。
