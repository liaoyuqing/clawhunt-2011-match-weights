# 匹配权重版本管理与历史推荐复现（S3-MATCH-014）

会员空间平台的匹配权重版本管理服务：运营可以新建、调整、激活匹配权重版本，系统保证**同一租户同一站点永远只有一个生效版本**；每次推荐（`match_run`）冻结当时的权重、惩罚参数、算法版本与完整输入快照，`replay(run_id)` 用这份快照重算，得分与排序必须与历史记录逐位一致；切换生效版本只影响新推荐，**不改写任何历史推荐**。

Python 3.11 + FastAPI + SQLAlchemy 2 + Alembic + PostgreSQL 16（`pgvector` 可用）。所有数值计算走 `decimal.Decimal`，代码路径里没有一处 `float` 参与打分。

## 1. 运行

```bash
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 必须的环境变量：连接串（口令里的特殊字符按 URL 规则编码）与身份签名密钥
export MATCH_DATABASE_URL='postgresql+psycopg://<user>:<password>@<host>:<port>/<dbname>'
export MATCH_IDENTITY_SIGNING_KEY='<与签发方共享的密钥>'
export MATCH_IDENTITY_KEY_ID='k-2026-12'
export MATCH_IDENTITY_CLOCK_TOLERANCE_SECONDS=60

python -m alembic upgrade head      # 建表：4 张表 + 部分唯一索引
python -m app.seed                  # 可选：写入基线版本 w1 并激活（幂等）
python -m uvicorn --factory app.factory:create_app --port 8000
```

轮换签名密钥时把当前值挪到上一个槽位，再装新值（无需停机）：

```bash
export MATCH_IDENTITY_PREVIOUS_KEY="$MATCH_IDENTITY_SIGNING_KEY"
export MATCH_IDENTITY_PREVIOUS_KEY_ID="$MATCH_IDENTITY_KEY_ID"
export MATCH_IDENTITY_SIGNING_KEY='<新密钥>'
export MATCH_IDENTITY_KEY_ID='k-2027-01'
```

健康检查 `GET /healthz` 返回 `{"status":"ok","algo_version":"match-scoring/1.0.0"}`，算法版本号出现在每一份响应快照里，便于排查「这段得分是哪套规则算出来的」。

### 从零复现（可选容器）

仓库自带 `docker-compose.yml`（`pgvector/pgvector:pg16`，宿主端口 55432，健康检查 `pg_isready`，命名卷持久化）与 `scripts/prepare_db.py`。脚本只用你给的两个连接串，没有 docker 的机器也能指向已有的 PostgreSQL 16：

```bash
docker compose up -d
export MATCH_DATABASE_URL='postgresql+psycopg://clawhunt:clawhunt@<host>:55432/clawhunt2011'
export MATCH_TEST_DATABASE_URL="$MATCH_DATABASE_URL"
# 本机自测时 <host> 就是本地回环地址；口令里的特殊字符按 URL 规则编码
python scripts/prepare_db.py
```

空库实跑输出（脚本先校验两个变量，缺哪个就点名报错；连不上直接抛驱动原文）：

```
extension vector: ready on clawhunt2011
extension vector: ready on clawhunt2011
alembic upgrade head: exit 0
tables on clawhunt2011
match_weight_version: 0 rows
match_run: 0 rows
match_run_item: 0 rows
audit_log: 0 rows
READY
```

## 2. 测试

测试**必须**连真 PostgreSQL 16，不允许退化到 SQLite：唯一 active 的保证是部分唯一索引，复现保证依赖 `JSONB` 与 `NUMERIC` 的语义，SQLite 两者都不成立。

```bash
export MATCH_TEST_DATABASE_URL='postgresql+psycopg://<user>:<password>@<host>:<port>/<dbname>'
python -m pytest -p no:asyncio -o addopts= -q
```

- 每个用例在同一个库里建一个独立 schema（`t_<12 位随机十六进制>`）并 `create_all`，用例结束 `drop schema ... cascade`，用例之间零共享数据，可以并行 debug 单个用例。
- 并发用例真的开两个线程、两条独立连接，先让两个事务都停在行锁上，再放开，验证「一个成功 + 一个 409，绝无两个 active」。
- 迁移与复现的完整证据在 `docs/checks/`，由 `python tools/make_evidence.py` 现场生成（不是手写）。

## 3. 数据模型

四张表，都带平台的七个公共列（`id UUID` 主键、`org_id`、`site_id`、`created_at`、`created_by`、`updated_at`、`deleted_at` 软删除）。

| 表 | 用途 | 关键约束 |
| --- | --- | --- |
| `match_weight_version` | 权重版本：`code`、`weights` JSONB、`penalties` JSONB、`status`（draft/active/retired）、`activated_at`、`activated_by`、`note` | `unique (org_id, site_id, code)`；`check status in ('draft','active','retired')`；`check jsonb_typeof(weights/penalties) = 'object'`；部分唯一索引 `uq_match_weight_version_one_active` |
| `match_run` | 一次推荐：`weight_version_id`、`algo_version`、`weight_snapshot` JSONB、`input_snapshot` JSONB、`request_key`、`candidate_count` | `weight_version_id` 外键 `ON DELETE RESTRICT`（有历史推荐引用的版本不允许物理删除） |
| `match_run_item` | 推荐明细：`run_id`、`candidate_id`、`position`、`score NUMERIC(12,6)`、`score_text`、`factors` JSONB | `unique (run_id, candidate_id)`、`unique (run_id, position)` |
| `audit_log` | 审计：`event`、`actor_id`、`target_type/target_id`、`before`/`after` JSONB、`request_id`、`occurred_at` | 只追加 |

唯一 active 由数据库兜底，不依赖应用层判断：

```sql
CREATE UNIQUE INDEX uq_match_weight_version_one_active
    ON match_weight_version (org_id, site_id)
    WHERE status = 'active';
```

`status = 'retired'` 的行不参与该索引，所以历史版本可以任意多；两个请求同时激活不同草稿时，后提交的一方会被数据库以 `23505` 拒绝，服务层把它翻译成 409 并把约束名带回响应，前端可以直接提示「刚被别人改过，请刷新」。

## 4. 权重与参数

六项权重对应需求给定的六个因子，初始值与含义：

| 键 | 含义 | 初始值 |
| --- | --- | --- |
| `supply_demand` | 供需互补度 | 0.35 |
| `industry_chain` | 行业与产业链契合 | 0.20 |
| `semantic` | 语义相似度 | 0.20 |
| `market_geo` | 市场与地域 | 0.10 |
| `activity` | 活跃与响应 | 0.10 |
| `historical` | 历史成效 | 0.05 |

规则：六个键必须**恰好**齐全（少一个、多一个都 422），每个值必须能解析成十进制数（布尔、字符串 `high`、NaN、Inf 都拒），取值 `[0,1]`；**合计与 1 的绝对误差 ≤ 0.001**（`MATCH_WEIGHT_SUM_TOLERANCE` 可调，默认 `0.001`）才允许激活，否则 422 并在 `details` 里回带 `weights_sum` 与 `tolerance` 两个具体数字。求和全程用 `Decimal`（`Decimal(repr(float))` 保留字面量），**不做 float 累加**，因此 0.35+0.20+0.20+0.10+0.10+0.05 严格等于 1.000，不会出现 0.9999999 这类漂移。校验发生在创建、修改、激活三处，但**激活是最后一道闸**：草稿可以保存成不合规的中间态用于评审，激活时一定拦。

库层还有一道兜底：`weights` 与 `penalties` 两列各带一条 `CHECK (jsonb_typeof(col) = 'object')`（`ck_match_weight_version_weights_object` / `ck_match_weight_version_penalties_object`），绕过 API 直接写 SQL 也写不进数组或标量。键级的严格性由服务层保证，因为库里要允许评审用的空对象草稿。

惩罚项两个，默认参数如下（都可按版本覆盖）：

```json
{"exposure":      {"enabled": true, "threshold": 3,  "rate": "0.020", "cap": "0.100"},
 "recent_reject": {"enabled": true, "window_days": 14, "rate": "0.050", "cap": "0.200"}}
```

惩罚参数同样严格：`rate` 与 `cap` 必须落在 `[0,1]`（负数、1.5、2.0 都 422），`enabled` 必须是布尔，`threshold` 必须是非负整数、`window_days` 必须是正整数（`"3"` 这种字符串也拒）；未知块（`decay`）、未知键（`exposure.window`）一律拒绝并在消息里点名。上限是硬性的，所以「rate × 计数」永远不会超过 cap，叠加两项惩罚后原始分有下界 -`cap_e + cap_r`，再由下面的钳制收进 `[0,1]`。

打分公式（全部十进制，最后一步定点到 6 位小数、四舍五入）：

```
base   = Σ weight[i] * feature[i]                       # 六项加权和，Decimal
penalty_exposure = min(rate_e * max(0, exposure_count - threshold), cap_e)
penalty_reject   = min(rate_r * recent_reject_count, cap_r)
raw    = base - penalty_exposure - penalty_reject
score  = round_half_up(min(1, max(0, raw)), 6)          # 双向钳制 + 定点 6 位
```

候选特征进入打分前逐个校验：六个键齐全、`[0,1]`、非 NaN/Inf，越界直接 422（**不静默记 0**，理由是不让上游脏数据被一张漂亮的推荐列表掩盖），消息形如 `candidate cand-11-01 feature market_geo is outside 0..1: 1.7`。两个钳制边界都真实可达并会被记录：极端惩罚把原始分压到负数时输出 `0.000000` 且 `floored_at_zero: true`；权重和取容差上界 1.001 且六项特征全为 1.0 时输出 `1.000000` 且 `capped_at_one: true`。

单条明细的 `factors` 里保留了 `base`、六项 `contributions`、两项惩罚值、`raw_score`（钳制前的值）、`floored_at_zero`、`capped_at_one`，以及算法版本号，客服可以直接回答「这个候选为什么排第三」。

缺键默认 **fail-closed**：新建 run 与 replay 都严格要求六键齐全，缺键抛 `MissingFeatureError`、HTTP `422`，`details.missing_feature_keys` 回带缺了哪些键，整个过程不写任何 `match_run` 行——因为缺键说明存量数据已漂移，宁可响亮失败也不静默改分。只有调用方在 `POST /api/match/runs/{id}/replay` 显式传 `{"allow_missing_features": true}`，缺的键才按 `0.0` 参与加权（语义是「该因子无数据即无贡献」），缺键按 `WEIGHT_KEYS` 顺序记进候选 `factors.missing_feature_keys`，且该次报告顶层带 `relaxed: true` 与 `relaxed_keys: [...]`；不放宽时 `relaxed: false`。六键全缺且显式放宽时得分 `0.000000`、六个键全部列出。`tests/test_ac3_replay.py` 五条用例覆盖「默认拒绝 / 显式放宽 / 全缺 / 补回后升高 0.180000 / API 两态」，`docs/checks/replay.log` 末尾四行实测两种模式。

## 5. 接口

前缀 `/api/match`。身份是一个签名头 `X-Principal: <agent_id>.<role>.<issued_at>.<key_id>.<signature>`，租户由 `X-Org-Id`/`X-Site-Id` 指定，详见下面的「身份与租户边界」。缺签名、签名不符、key_id 不认识或时间戳越窗返回 401；角色不具备所需权限返回 403 并在 `details.required_permission` 指明缺哪个；旧式的明文头一律 403。

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/match/weight-versions` | `match.weight.write` | 新建草稿，201 |
| GET | `/api/match/weight-versions` | `match.weight.read` | 列表，支持 `status`/`limit`/`offset` |
| GET | `/api/match/weight-versions/{id}` | `match.weight.read` | 详情 |
| PATCH | `/api/match/weight-versions/{id}` | `match.weight.write` | **仅草稿**可改，非草稿 409 |
| DELETE | `/api/match/weight-versions/{id}` | `match.weight.write` | 仅草稿软删除，204；非草稿 409 |
| POST | `/api/match/weight-versions/{id}/activate` | `match.weight.activate` | 仅运营主管；权重和不合规 422 |
| POST | `/api/match/runs` | `match.run.execute` | 执行一次推荐并落库，201 |
| GET | `/api/match/runs/{id}` | `match.run.read` | 读历史推荐 |
| POST | `/api/match/runs/{id}/replay` | `match.run.read` | 用当时的快照重算并比对 |

所有行级操作都带 `org_id`/`site_id` 过滤，跨租户读写一律 404（不泄露存在性），且写不生效。

### 身份与租户边界

S2-IAM 的正式签名体系还没接入，本单用共享密钥做 HMAC 签名替代；接线固定在一个函数里（`app/identity.py` 的 `verify_principal`），S2-IAM 就绪后只需把这一处换成服务方签发的非对称签名或 introspection 调用。

**为什么是现在这个形状**：对称 HMAC 不引入新的基础设施（不依赖 S2-IAM 的 JWKS 端点、不新增网络往返），在本单范围内足以把「请求头自报身份」堵死。它防的是伪造身份头、改写角色提权、越权写别人的租户；它不防密钥泄露——拿到共享密钥的人可以签发任意角色，所以密钥必须与签发方一起保管、只在受控环境注入。为此加了两个具体机制：

- **`kid`**：`X-Principal` 的第 4 段是密钥标识，签名消息是 `agent_id|role|issued_at|key_id`，换密钥时旧 token 不会因为「话不同」而莫名通过/失败；不认识的 `kid` 一律 401 `invalid_identity`（`details.key_id` 回带）。
- **双密钥窗口**：`MATCH_IDENTITY_SIGNING_KEY`/`MATCH_IDENTITY_KEY_ID` 是当前密钥，`MATCH_IDENTITY_PREVIOUS_KEY`/`MATCH_IDENTITY_PREVIOUS_KEY_ID` 是上一把；两把都接受，窗口仍受时钟容差约束，超窗即 401 `expired_identity`。轮换从「换密钥即全站 503」变成「窗口内平滑切换，窗口结束自然淘汰」。

调用方每次请求必须带：

```
X-Principal: <agent_id>.<role>.<issued_at>.<key_id>.<signature>
```

其中 `signature = HMAC_SHA256(key_for(key_id), "agent_id|role|issued_at|key_id")` 的十六进制串。校验规则：

- 用 `hmac.compare_digest` 比较，避免计时侧信道；签名缺失、格式不对或对不上返回 401 `missing_identity` / `invalid_identity`；
- `issued_at` 与服务端时钟的偏差必须 ≤ `MATCH_IDENTITY_CLOCK_TOLERANCE_SECONDS`（1–300 秒），越窗返回 401 `expired_identity` 并回带 `clock_skew_seconds` 与 `tolerance_seconds`；
- `role` 在签名消息里，改成别的角色签名立即失效；权限集合由 `app/config.py` 的角色表查得，**请求头无法自报权限**；
- 两个角色：`ops_supervisor` 可激活与读写权重版本，`match_admin` 可建改草稿、执行推荐、复现；跨角色操作 403 并回带 `required_permission`；
- 旧头 `X-Actor-Id`/`X-Permissions`/`X-Role`/`X-Roles` 出现即 403 `legacy_identity_header`；
- 密钥、`key_id` 与容差都是**必填、无默认值**：缺失、`key_id` 重复或容差越界，进程拒绝启动（`ConfigError`）；运行中密钥/ `key_id` 被删除或与启动值不一致，一律 503 `identity_unavailable`，绝不退回匿名路径；
- 上一个密钥可省略；一旦设置，其 `key_id` 必填且必须与当前不同，运行中改动同样 503。窗口结束（清空两个 `PREVIOUS_*` 变量并重启）后旧 token 立即失效。

租户仍由 `X-Org-Id`/`X-Site-Id` 指定并随签名主体同请求携带；所有行级读写按这两个值过滤。跨租户写（PATCH / activate / DELETE）统一 404，目标行保持原样：`tests/test_tenancy.py` 在操作前后对 `status`、`weights`、`penalties`、`note`、`activated_at`、`updated_at` 做整行快照比对。密钥只从环境变量读，仓库里没有任何密钥字面量。

激活的语义细节：

- 幂等：目标版本已经是 active，返回 `changed: false`，不写审计、不动其它行；
- 原子：同一事务里先把当前 active 行改成 `retired`，再置目标为 `active`，任何一步失败整笔回滚，旧版本仍是 active（不存在「中间无 active」的窗口）；
- 已 retired 的版本不能再激活，需要克隆成新草稿（有意为之：历史推荐引用着那个行，状态回滚会让审计读起来自相矛盾）。

## 6. 复现（replay）

`match_run` 落库时冻结三样东西：`weight_version_id` 外键、完整的 `weight_snapshot`（版本号、六项权重、惩罚参数、`algo_version`）、`input_snapshot`（请求摘要 + 每个候选的特征值与曝光/未采纳计数，全部以十进制字符串保存，JSONB 里没有任何 float）。

`replay(run_id)` **不产生任何写入**（不新增 `match_run` / `match_run_item` / `audit_log` 行，测试在调用前后比对三张表的行数）：从快照再跑一遍同一个打分函数（打分只有一份实现，run 与 replay 共用，不存在两套逻辑漂移），然后逐条比较 `candidate_id`、`position`、`score_text`。排序是全序：`scored.sort(key=lambda item: (-Decimal(item["score_text"]), item["candidate_id"]))`——排序键是已量化到 6 位小数的 `score_text`，隐藏的第 7 位不参与；同分按 `candidate_id` 升序，`position` 由这个全序 enumerate 得到，给定落库的 `score_text` 与 `candidate_id` 任何人都能复算同一份排名与摘要。指纹 `result_digest` 按 `position:candidate_id:score_text` 逐行拼接：

- 比较用**六位小数文本**而不是浮点近似，`0.350000` 与 `0.350001` 就是不一致；
- 报出**全部**差异而不是第一个，`mismatches` 里每条带 `field`、`recorded`、`replayed`；
- 返回 `recorded_digest` 与 `replayed_digest` 两个 sha256，相等即整份结果一致，适合放进发布流水线做回归判定；
- 有两道前置校验：记录里的 `algo_version` 与当前实现不一致返回 409（诚实报错，不假装复现成功）；快照缺特征键默认返回 422，只有显式 `allow_missing_features=true` 才降级重算并在报告里标注 `relaxed`；
- 无副作用：连续 replay 一千次，`match_run`/`match_run_item`/`audit_log` 的行数与 `updated_at` 都不变。

## 7. 切换版本不改写历史

历史推荐的得分来自 `match_run_item`，而那一行只在创建 run 时写入一次；切换 active 只更新 `match_weight_version.status`。因此：

1. 旧 run 的 `score_text` 与 `position` 不变（测试断言逐行相等，含 `updated_at`）；
2. 旧 run 的 `weight_snapshot.version_code` 仍指向它当时用的版本，即便那个版本已经 retired；
3. 切换后再 replay 旧 run，仍然 `identical: true`（因为 replay 读的是 run 自己的快照，不是「当前 active 版本」）；
4. 切换后的**新** run 用新权重，与旧 run 的得分不同，但两者各自都能复现。

## 8. 对接点（S2-AUDIT 桩）

审计通过 `app/audit.py` 的 `AuditPort` 协议注入，默认实现 `DbAuditSink` 写本地 `audit_log` 表；`MATCH_AUDIT_SINK=null` 可切到 `NullAuditSink`（测试与压测用）。S2-AUDIT 就绪后只需替换 `build_sink()` 的返回实现，事件载荷已经是最终形态：

```python
{"event": "match.weight_version.activated",
 "actor_id": "op-1001", "org_id": "...", "site_id": "...",
 "target_type": "match_weight_version", "target_id": "<uuid>",
 "before": {"active": {...旧版本快照...}},
 "after":  {"active": {...新版本快照...}, "retired": {"id": "...", "code": "w1"}},
 "request_id": "..."}
```

事件名：`match.weight_version.created` / `.updated` / `.deleted` / `.activated`、`match.run.created`。审计载荷里的权重一律是十进制字符串，下游不会因为 JSON 浮点丢精度。

## 9. 环境变量

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `MATCH_DATABASE_URL` | 是 | — | 运行库连接串（仅接受 PostgreSQL） |
| `MATCH_TEST_DATABASE_URL` | 测试必填 | — | pytest 用的库，每用例建独立 schema |
| `MATCH_WEIGHT_SUM_TOLERANCE` | 否 | `0.001` | 权重和允许误差 |
| `MATCH_AUDIT_SINK` | 否 | `db` | `db` 或 `null` |
| `MATCH_IDENTITY_SIGNING_KEY` | 是 | — | 校验 `X-Principal` 的共享密钥；缺失则拒绝启动 |
| `MATCH_IDENTITY_KEY_ID` | 是 | — | 当前密钥标识，出现在 `X-Principal` 第 4 段；缺失拒绝启动 |
| `MATCH_IDENTITY_PREVIOUS_KEY` | 否 | — | 轮换窗口内仍接受的上一把密钥 |
| `MATCH_IDENTITY_PREVIOUS_KEY_ID` | 有上一把密钥时必填 | — | 上一把密钥的标识，必须与当前不同 |
| `MATCH_IDENTITY_CLOCK_TOLERANCE_SECONDS` | 是 | — | 时间戳允许偏差，1–300 秒；缺失或越界拒绝启动 |

配置与密钥只从环境变量读，仓库里没有任何连接串或口令；`alembic.ini` 的 `sqlalchemy.url` 留空，由 `MATCH_DATABASE_URL` 在运行时注入。

## 10. 目录

```
app/
  models.py    四张表与全部约束（部分唯一索引、外键、唯一键）
  validation.py 输入校验唯一源：六键权重、0..1 区间、Decimal 求和、惩罚参数、特征向量、得分钳制
  scoring.py   打分内核：十进制权重、惩罚、快照规范化、digest；run 与 replay 共用
  service.py   WeightVersionService / MatchRunService（草稿、激活、软删、执行）
  replay.py    replay_run：零写入重算 + 逐条比对
  api.py       FastAPI 路由、权限、错误映射
  identity.py  X-Principal 校验：HMAC-SHA256、时钟窗、角色白名单、旧头拒绝
  auth.py      Principal 与权限闸（角色表在 config.py）
  audit.py     AuditPort + DbAuditSink / NullAuditSink
  seed.py      基线版本 w1（幂等）
alembic/       迁移（0001 建 4 张表与索引）
tests/         AC1–AC4 与模型 / 接口 / 审计用例，真 PG16
scripts/prepare_db.py    空库准备：建 vector 扩展、迁移、打印表清单，末行 READY
docker-compose.yml       pgvector/pgvector:pg16，映射 55432，健康检查 pg_isready
tools/make_evidence.py   一条命令按固定顺序重生成 docs/checks/*（见下节）
docs/checks/  迁移、复现、并发、权重校验与 AC 状态证据
```

### 重新生成证据（无需人工步骤）

`tools/` 全部入库（`git ls-files tools` 可见），只有 `make_evidence.py` 一个脚本；它自己解析 `--all` / `--only` / `--skip-pytest`，按固定顺序跑 pytest、Alembic 往返、权重表、并发、20 批 replay 与 AC 状态表，产物直接落 `docs/checks/`，全程不联网、不读手写数字：

```bash
python tools/make_evidence.py --all
```

末行输出为 `done: 6 logs regenerated in docs/checks (pytest, alembic, weights, concurrency, replay, ac)`；`prepare-db.log` 由 `scripts/prepare_db.py` 在空库上生成（末行 `READY`）。

## 11. 边界与未覆盖

- S2-IAM / S2-AUDIT 未正式接入：身份用共享密钥 HMAC 签名代替（密钥必填、缺失拒启动，运行中缺失返回 503），审计落本地表——两处都是单点替换。
- `replay` 只支持同一 `algo_version` 内的重算；跨算法版本的历史需要保留旧版内核（当前按 409 拒绝，不做静默降级）。
- 权重版本的「克隆成新草稿」接口不在本单范围，当前用 POST 新建 + 手工填参数达成。
- 列表接口未做游标分页，按 `limit`/`offset`，量级（百级版本）足够。
- 库层只对 `weights`/`penalties` 做 `jsonb_typeof = 'object'` 这一级约束：六键形状的 CHECK 会让评审用的空对象草稿写不进去，键级严格性由 `app/validation.py` 统一保证。