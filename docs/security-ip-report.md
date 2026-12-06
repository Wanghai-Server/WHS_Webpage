# 用户访问 IP 记录与登录异地校验技术报告

> 分支：`fix/security-ip`
> 状态：方案设计（本报告不含应用代码）
> 日期：2026-12-06

## 1. 摘要

本报告设计官网的 **IP 访问记录** 与 **登录时异地风险校验**。目标不是"用 IP 判断用户真实位置"，而是把 IP/粗略归属地作为**风险信号**，用于：

1. 登录审计：记录成功/失败登录、IP、粗略归属地、风险等级；
2. 会话审计：记录每个登录会话最近一次访问 IP，支持用户查看与管理员追溯；
3. 异地登录防护：对高风险登录做邮箱二次验证/提醒，对低风险登录保持无感；
4. 隐私与合规：最小化采集、限定保留期限、脱敏展示、离线 GeoIP 查询。

推荐基线：

- **不以"城市不同"直接拒绝登录**。默认采用风险分级：
  - 已知 IP / 同网段：放行；
  - 同国新城市：放行 + 站内或邮件提醒；
  - 新国家或"不可能旅行"：要求邮箱验证码二次验证；
  - GeoIP 无数据：只记录，不据此拦截。
- **离线 GeoIP 数据库**（GeoLite2 City 或 DB-IP Lite），不在登录请求里调用第三方在线 API。
- **原始 IP 只用于安全审计**，默认保留 180 天；用户侧展示脱敏 IP 与粗略地区。
- 访问记录只覆盖登录、会话最近访问和安全敏感操作，**不把每个静态资源/API 请求都写入数据库**。
- 实施前必须先修复当前 `client_ip()` 的信任边界：它现在无条件信任 `X-Real-IP`。

## 2. 现状与差距

### 2.1 现有链路

```text
浏览器
  │ HTTPS
  ▼
nginx / Vite preview
  │ /api/*
  ▼
FastAPI（README 约定监听 127.0.0.1:7777）
  ├─ HMAC 无状态会话 Token + HttpOnly Cookie + CSRF Cookie
  ├─ 用户库 SQLite：data/database/basic_user_data.db
  └─ 内存限流：login_ip_limiter / login_account_limiter / _login_failures
```

关键现状：

- `backend/security.py::client_ip()`：

  ```python
  real = request.headers.get("x-real-ip")
  if real:
      return real.strip()
  client = getattr(request, "client", None)
  return getattr(client, "host", "") or "unknown"
  ```

  设计意图是"只信任本机 nginx"，但代码没有校验请求是否真的来自可信代理。只要后端端口被外部访问，客户端就可以伪造 `X-Real-IP`。这是本次方案的前置修复项。

- `backend/api/auth.py::login()` 已按 IP/账号做登录限流，但：
  - 成功登录不落库 IP；
  - 失败计数在内存（`_login_failures`），重启丢失；
  - 没有登录历史、没有风险等级、没有异地提醒/二次验证。

- 会话 Token 为无状态 HMAC（`uid`、`exp`、`v`），通过 `token_version` 可使全部旧令牌失效；当前没有 `jti`/会话表，无法区分"同一用户的不同设备会话"。

- 用户表（`data/main/database/user_database.py`）只有 `email/username/fullname/password/avatar/permission/locked/banned/token_version`，没有 IP、登录时间、会话字段。新表可以按现有 `BasicDatabase` 模式新增，不需要改动旧表。

- 依赖中没有 GeoIP 库；`send_code`、SMTP、邮箱验证码登录均已存在，可作为高风险二次验证的基础能力。

- README 的 nginx 示例会设置 `X-Real-IP`，并明确后端只监听本机；但实际部署如果采用"nginx → Vite preview → backend"，需要验证 Vite preview 是否原样转发 `X-Real-IP`，否则后端只能看到 `127.0.0.1`。

### 2.2 差距清单

| 差距 | 影响 |
|------|------|
| `X-Real-IP` 未校验来源 | IP 可伪造，限流、审计、异地判断全部失真 |
| 无持久化登录事件 | 重启后无法追溯、无法做长期基线 |
| 无每账号/每 IP 的历史成功记录 | 无法判断"是否异地" |
| 无 GeoIP | 只有 IP 字符串，无法判断国家/城市 |
| 无会话级访问 IP | 无法回答"这个账号从哪些设备/IP 登录过" |
| 无风险分级和二次验证 | 只能一刀切放行或阻断 |
| 无脱敏/保留策略 | IP 属于个人信息，存在合规风险 |

## 3. 设计目标与非目标

### 3.1 目标

1. 所有登录尝试可追溯：时间、结果、IP、粗略地区、风险等级、失败原因（不记录密码）。
2. 成功登录后更新"已知 IP/网段"基线，用于后续异地判断。
3. 高风险登录触发邮箱二次验证；中风险登录提醒；低风险无感。
4. 登录会话可查看最近访问 IP，支持"退出所有设备"。
5. 安全事件持久化，重启不丢；支持保留期清理。
6. 不泄露完整 IP/位置给普通用户或未登录者；GeoIP 查询离线化。

### 3.2 非目标

- 不把 IP 当作身份认证因子，不承诺识别 VPN/代理后的真实位置。
- 不因"城市不同"自动永久封禁账号。
- 不记录每个静态资源请求的完整访问日志到 SQLite（那是 nginx access log 的职责）。
- 不引入第三方在线 IP 定位 API 作为登录链路依赖。
- 本期不实现"精确 GPS 定位"或"设备指纹"。

## 4. 总体架构

```mermaid
flowchart TD
    A[浏览器] --> B[nginx]
    B -->|X-Real-IP 覆盖写入| C[FastAPI]
    C --> D[IpResolver]
    D --> E[Auth / Login]
    E --> F[LoginRiskService]
    F --> G[GeoIpService<br/>离线 mmdb]
    F --> H[SecurityStore<br/>SQLite]
    E --> I[ChallengeService<br/>邮箱二次验证]
    H --> J[登录事件/已知IP/会话]
    E --> K[Notification<br/>邮件/站内]
    C --> L[AccessRecorder]
    L --> H
    H --> M[用户/管理员查询接口]
```

组件职责：

| 组件 | 职责 |
|------|------|
| `IpResolver` | 从可信代理头/直连地址解析并规范化 IP；拒绝伪造头 |
| `GeoIpService` | 离线查询国家/省/城市/ASN；缓存；数据库缺失时降级 |
| `SecurityStore` | 登录事件、已知 IP、会话、挑战的持久化与保留期清理 |
| `LoginRiskService` | 与历史基线比对，输出 low/medium/high/unknown |
| `ChallengeService` | 高风险登录的一次性邮箱验证码挑战 |
| `AccessRecorder` | 认证请求的会话 last_seen/last_ip 更新（节流） |
| `Notification` | 新地点登录提醒、验证码邮件、管理员告警 |

## 5. IP 获取与可信代理链

### 5.1 规则

1. **只接受可信代理写入的 `X-Real-IP`**：
   - 配置 `security.trusted_proxies`（CIDR 列表，默认 `127.0.0.1/32`、`::1/128`）；
   - 仅当 `request.client.host` 属于可信代理时，才读取 `X-Real-IP`；
   - 顶层反向代理必须**覆盖**写入 `X-Real-IP $remote_addr`，不能拼接客户端传入值。
2. **不直接信任 `X-Forwarded-For`**：它可以是客户端自带的多段链；如未来需要，只在可信代理内部按固定跳数解析。
3. **规范化 IP**：
   - 使用 `ipaddress.ip_address()` 校验；
   - 去除端口/方括号，IPv4-mapped IPv6 统一为 IPv4；
   - 拒绝非法字符串、域名、空值；无法解析记为 `unknown`；
   - 私有/保留地址单独标记，不参与 GeoIP 风险判断。
4. **失败策略**：
   - IP 无法解析：不影响登录主流程，但记录 `unknown`；
   - 请求不是来自可信代理却带了 `X-Real-IP`：忽略该头，使用 `request.client.host`，并记录一次告警（防止代理配置错误）。
5. **部署边界**：
   - FastAPI 仅监听 `127.0.0.1:7777`；
   - 防火墙禁止公网直连 7777；
   - nginx 对 `/api/` 直接反代 7777（当前 README 示例），不要把 Vite preview 暴露到公网；
   - 若实际链路必须经过 Vite preview，需要验证 Vite 是否转发 `X-Real-IP`，并把它也纳入可信边界；不能让 preview 直接面向公网。

### 5.2 推荐 nginx 片段

```nginx
location /api/ {
    proxy_pass http://127.0.0.1:7777;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;             # 覆盖，不是追加
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;                                 # AI SSE
    proxy_read_timeout 300s;
}
```

如果前面还有 CDN/负载均衡，**只允许最外层可信代理写 `X-Real-IP`**；后续代理不得用客户端传值覆盖。若无法保证，改为内部共享头（如 `X-WHS-Real-IP` + 随机密钥）并只信任该头，但复杂度更高，优先保持"本机 nginx 覆盖 + 后端仅回环"。

## 6. 数据模型

新增独立数据库 `data/database/security_data.db`，按现有 `BasicDatabase` 模式实现 `SecurityDatabase`，在 FastAPI `lifespan` 中 `connect()` / `close()`。独立库避免与用户库/考试库的写锁互相影响。

### 6.1 `login_events`

```sql
CREATE TABLE IF NOT EXISTS login_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    uid             INTEGER,                 -- 未识别账号时为空
    identifier_hash TEXT,                    -- HMAC(identifier)，不存原始邮箱/用户名
    ip              TEXT NOT NULL,            -- 规范化后的 IP 或 unknown
    ip_version      INTEGER,                 -- 4 / 6 / NULL
    country_code    TEXT,                    -- ISO 3166-1 alpha-2
    region          TEXT,
    city            TEXT,
    asn             INTEGER,
    result          TEXT NOT NULL,            -- success / failed / challenged / blocked
    reason          TEXT,                    -- known_ip / new_country / impossible_travel ...
    risk            TEXT,                    -- low / medium / high / unknown
    user_agent_hash TEXT,                    -- 可选，HMAC，不存完整 UA
    created_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_login_events_uid_time
    ON login_events(uid, created_at);
CREATE INDEX IF NOT EXISTS idx_login_events_ip_time
    ON login_events(ip, created_at);
```

说明：

- `uid` 为空用于失败登录审计；不要把明文密码、验证码写入该表。
- `identifier_hash` 使用服务端密钥 HMAC，避免直接存邮箱/用户名。
- 失败事件也记录，但只用于安全审计/限流分析；不要对用户展示"某账号存在"的信息。

### 6.2 `user_ip_history`（成功登录基线）

```sql
CREATE TABLE IF NOT EXISTS user_ip_history (
    uid           INTEGER NOT NULL,
    ip            TEXT NOT NULL,
    ip_version    INTEGER,
    country_code  TEXT,
    region        TEXT,
    city          TEXT,
    asn           INTEGER,
    first_seen    INTEGER NOT NULL,
    last_seen     INTEGER NOT NULL,
    success_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (uid, ip)
);

CREATE INDEX IF NOT EXISTS idx_ip_history_uid_time
    ON user_ip_history(uid, last_seen);
```

只写入**成功登录/成功二次验证**的 IP；失败登录不能进入基线，避免攻击者用失败请求"污染"已知 IP。

### 6.3 `user_sessions`

```sql
CREATE TABLE IF NOT EXISTS user_sessions (
    session_key      TEXT PRIMARY KEY,       -- HMAC(token_secret, 会话 token)
    uid              INTEGER NOT NULL,
    initial_ip       TEXT,
    last_ip          TEXT,
    country_code     TEXT,
    region           TEXT,
    city             TEXT,
    user_agent_hash  TEXT,
    created_at       INTEGER NOT NULL,
    last_seen        INTEGER NOT NULL,
    revoked_at       INTEGER
);

CREATE INDEX IF NOT EXISTS idx_user_sessions_uid_time
    ON user_sessions(uid, last_seen);
```

- 不存原始 token；`session_key = HMAC-SHA256(token_secret, token)`，截断后存储即可。
- 不改变现有 token 格式：登录后由 `set_auth_cookies` 生成 token，同时写入 session 记录；后续认证请求可用 token 计算 session_key。
- 现有 `token_version` 仍负责"全部设备立即失效"；单会话撤销（`revoked_at`）是可选项，需要 `get_current_user` 额外查询，建议作为第二期能力。
- 若不做单会话撤销，仍然可以展示"最近会话"并支持"退出所有设备"（递增 token_version）。

### 6.4 `login_challenges`

```sql
CREATE TABLE IF NOT EXISTS login_challenges (
    challenge_id  TEXT PRIMARY KEY,          -- 随机 128-bit，URL-safe
    uid           INTEGER NOT NULL,
    ip            TEXT NOT NULL,
    risk          TEXT NOT NULL,
    reason        TEXT,
    code_hash     TEXT NOT NULL,             -- HMAC(验证码)
    attempts      INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL,
    consumed_at   INTEGER
);
```

- 验证码只存 HMAC，不存明文；TTL 建议 10 分钟；最多 5 次尝试；成功后 `consumed_at` 置位，事务保证一次性。
- 也可用无状态签名 challenge，但"一次性/尝试次数"仍需要存储；本方案优先 SQLite 表，规模小、实现直接。

### 6.5 保留期与清理

| 表 | 默认保留 | 说明 |
|----|----------|------|
| `login_events` | 180 天 | 安全审计；可按结果区分 |
| `user_ip_history` | 最近 180 天活跃 | 清理长期未使用的 IP |
| `user_sessions` | 30 天或 token 过期后 | 过期/撤销会话清理 |
| `login_challenges` | 10 分钟 / 清理过期 | 不长期保留 |

清理任务建议每天低峰执行一次，删除过期记录；备份文件同样执行保留期，避免"主库删了、备份里还在"。

## 7. 异地判定算法

### 7.1 输入与基线

- 当前 IP 的规范化值、国家/省/市、ASN；
- 该 uid 最近 180 天成功登录的 IP 历史；
- 最近一次成功登录的时间、IP、坐标（如果有）；
- 当前登录方式（密码 / 邮箱验证码）；
- 可选：IP 信誉/是否数据中心（只作为辅助信号，不作为唯一依据）。

### 7.2 分级规则（推荐默认）

| 条件 | 风险 | 处置 |
|------|------|------|
| 无历史成功登录（首次登录） | low | 放行，建立基线 |
| 当前 IP 在历史成功记录中 | low | 放行 |
| 同 IPv4 `/24` 或 IPv6 `/64`，且同国 | low | 放行 |
| 同国、同省、不同 IP/城市 | medium | 放行 + 提醒 |
| 同国、不同省或不同 ASN | medium | 放行 + 提醒 |
| 不同国家 | high | 邮箱二次验证 + 提醒 |
| 不同国家且时间/距离不可能 | high | 邮箱二次验证 |
| GeoIP 无数据/无法解析 | unknown | 只记录，不挑战 |
| 同一 IP 短时间大量失败 | 独立限流信号 | 429/延迟，不依赖 GeoIP |

补充规则：

- **已知 IP 只是弱信号**：CGNAT、校园网、公司出口、移动网络会让大量用户共享 IP；不能因为"IP 相同"就跳过所有验证，也不能因为"IP 不同"就认定盗号。
- **同国不同城市**默认只提醒，不强制验证，避免移动网络/ISP 换出口造成高频打扰。
- **不可能旅行**：用最近一次成功登录的粗略坐标与当前坐标计算球面距离；若 `距离 / 时间` 超过阈值（如 1000 km/h）判 high。坐标只存城市级中心点或按需计算，不存精确 GPS。
- **GeoIP 精度**：国家 > 省 > 城市；城市级误差可能很大。只有国家变化或不可能旅行才触发 high；城市不同单独不触发 high。
- **代理/VPN**：GeoIP 可能显示代理出口国家；这本身不是封禁理由，只作为风险信号。若未来接入 IP 信誉库，应独立配置且允许误报申诉。
- **IPv6**：用户可能使用隐私地址频繁变化；优先用 `/64` 判断"同一网络"，不要因单个地址变化频繁告警。
- **首次登录**：不挑战；即使用户在注册后首次从异地登录，也缺少基线，强行挑战会伤害正常用户。可在"注册后 24 小时内首次登录"提高提醒级别，但不阻断。

### 7.3 风险判定伪代码

```text
assess(uid, ip, geo, now):
    history = successes(uid, days=180)
    if not history:
        return LOW, "first_login"

    if ip in history:
        # 共享 IP 仍可能多人使用，只作为低风险信号
        return LOW, "known_ip"

    if same_subnet(ip, history, v4=24, v6=64):
        return LOW, "known_subnet"

    if geo.unknown or not geo.country:
        return UNKNOWN, "geo_unknown"     # 只记录，不挑战

    if all(h.country == geo.country for h in history):
        if same_region_or_asn(ip, history, geo):
            return MEDIUM, "new_ip_same_region"
        return MEDIUM, "new_city_same_country"

    if impossible_travel(history.latest, geo, now):
        return HIGH, "impossible_travel"

    return HIGH, "new_country"
```

注意：`history` 只包含成功登录；不要用失败事件建立"可信 IP"。

## 8. 登录流程与二次验证

### 8.1 账密登录（主流程）

```text
POST /api/user/login
  1. 解析可信 IP（IpResolver）
  2. 现有 IP/账号限流
  3. 校验密码 / 邮箱验证码
  4. 校验账号状态（banned/locked）
  5. 记录登录尝试（先落库，结果 success/failed/challenged）
  6. 计算风险（LoginRiskService）
     - low/unknown：签发会话，更新已知 IP
     - medium：签发会话，记录，发送提醒
     - high：不签发会话，创建 challenge，发送邮箱验证码，返回 428/403
  7. 成功：写 user_sessions、更新 user_ip_history、清除失败计数
```

响应示例（高风险）：

```json
{
  "code": "login_ip_challenge",
  "challenge_id": "随机值",
  "expires_in": 600,
  "message": {"zh": "检测到新地点登录，请完成邮箱验证", "en": "..."}
}
```

不要返回完整 IP、精确城市或"该账号存在"的信息；只在密码验证通过后才进入 challenge，避免账号枚举和邮件轰炸。

### 8.2 二次验证

建议新增独立端点，避免和现有"邮箱验证码登录"混淆：

```text
POST /api/user/login/verify_ip
body: { "challenge_id": "...", "code": "123456" }
  1. 按 challenge_id 查未消费、未过期记录
  2. 校验尝试次数、验证码 HMAC
  3. 事务内标记 consumed_at
  4. 重新校验账号状态
  5. 签发会话、更新 session/known IP、发送成功提醒
```

安全要求：

- challenge_id 随机 128-bit，不复用；
- 验证码 TTL 10 分钟，最多 5 次尝试；
- 验证码只存 HMAC；比较用常量时间；
- challenge 绑定 uid；**不要严格绑定 IP**（移动网络切换会让用户无法完成验证）；可记录初始 IP 用于审计；
- 发送验证码仅在高风险且密码已通过后触发；每 uid/每 IP 限频（如 3 次/10 分钟），沿用现有 `send_code` 的冷却与 hCaptcha 策略；
- 邮件发送失败时：记录错误、返回通用失败；不能因为"发不出邮件"就静默放行高风险登录；提供管理员解锁/人工核验路径；
- 验证码登录（email + code）本身已证明邮箱控制权：可放行 + 记录 + 提醒，不强制再挑战；否则用户体验重复。

### 8.3 提醒

高风险/中风险成功后发送提醒（邮件或站内）：

- 时间、脱敏 IP（如 `1.2.*.*`）、国家/省份、登录方式；
- "不是我"操作：引导用户立即修改密码/退出所有设备（`token_version` 递增）；
- 不在邮件里放可被转发即用的登录凭据；操作链接使用一次性签名 token 或仅引导到站内设置页。

## 9. 访问 IP 记录

### 9.1 记录层级

| 层级 | 内容 | 频率 | 存储 |
|------|------|------|------|
| 登录事件 | 每次登录尝试 | 每次登录 | `login_events` |
| 已知 IP 基线 | 成功登录 IP/地区 | 成功登录 | `user_ip_history` |
| 会话最近访问 | 每会话最后 IP/时间 | 认证请求，节流 | `user_sessions` |
| 敏感操作 | 改密/改邮箱/管理员操作等 | 事件触发 | `security_events`（可选） |
| 全量 HTTP 访问 | nginx access log | 每请求 | 文件，短期保留 |

不把每个 `/api/*` 请求都写 SQLite：写放大、锁竞争、隐私暴露面都变大。用户要"访问记录"时，登录事件 + 会话最近访问 + 敏感操作足以回答"这个账号从哪些 IP 登录/操作过"。

### 9.2 会话识别

- 现有 token 无 `jti`；可在 **不修改 token 格式** 的前提下：
  - 登录时由后端生成 token，计算 `session_key = HMAC(token_secret, token)`；
  - 认证时从 Cookie/Bearer 取得 token，计算同样 key，更新 `user_sessions.last_seen/last_ip`；
  - 不存 token 明文，只存 HMAC key。
- 如果需要**单会话撤销**，`get_current_user` 需要查 `user_sessions.revoked_at`；这会增加每次认证的 DB 查询。建议：
  - 第一期只做"退出所有设备"（现有 token_version），不做单会话撤销；
  - 第二期再评估 `revoked_at` 查询/缓存。
- 若未来要更规范的设备管理，再考虑给 token 加 `jti`，但会导致现有 token 全部失效一次，需要版本迁移。

### 9.3 节流写入

认证请求很多，不能每次写库：

```text
AccessRecorder.touch(uid, session_key, ip, now):
    if now - last_write[session_key] < 15 分钟:
        return
    if ip == last_ip[session_key] and now - last_seen < 1 小时:
        return
    UPDATE user_sessions SET last_seen=?, last_ip=?, ... WHERE session_key=?
    last_write[session_key] = now
```

- 内存节流表用有界 TTL（参考现有 `BoundedTTLDict`），定期清理；
- 只在 IP 变化或超过 15 分钟时落库；
- 失败不影响业务请求（记录异常日志，但不让认证失败）。

### 9.4 用户/管理员查询

建议接口（具体命名在实现时定）：

- `GET /api/user/security/logins?limit=20`：当前用户最近登录，返回脱敏 IP、国家/省、时间、结果、是否当前会话；
- `GET /api/user/security/sessions`：最近会话（脱敏 IP、最后活跃、设备摘要），支持"退出所有设备"；
- `GET /api/admin/security/logins?uid=`：仅 permission ≥3，且记录管理员查询审计；
- 普通用户不能查看其他 uid；管理员不能查看同级/上级的敏感信息（复用 `can_manage_user` 思路）；
- 分页 + 最大条数；脱敏在服务端完成，前端不能拿到原始 IP。

## 10. 隐私、合规与数据保留

- IP 地址、粗略地理位置属于个人信息；需要：
  - 隐私政策说明采集目的（账号安全/异地登录保护）、范围、保留期限；
  - 最小必要：只存安全审计所需字段，不存完整 User-Agent、请求体、精确坐标；
  - 保留期：建议 `login_events` 180 天、`user_sessions` 30 天、`user_ip_history` 180 天；
  - 提供用户查询/删除/更正渠道（删除账号时匿名化安全事件或按法律要求保留）；
  - 管理员访问原始 IP 需权限校验与审计；普通用户只看到脱敏值；
  - 若涉及未成年人信息，额外限制展示与访问。
- GeoIP 数据源：
  - 推荐离线 **DB-IP Lite City** 或 **GeoLite2 City**（需遵守各自许可/署名要求）；
  - 不在登录请求中把 IP 发给第三方 API；
  - 数据库文件不在 Web 根目录，文件权限最小化；
  - 每月更新，更新前校验哈希/签名，失败回滚旧库；缺失时降级为 `unknown`，不影响登录。
- 数据库/备份：
  - `security_data.db` 与备份设置文件权限；
  - 磁盘/备份加密；不要把数据库放入静态目录；
  - nginx access log 也存 IP，需单独设置保留期和访问权限，避免与安全库重复长期保存。

## 11. 安全防护策略

### 11.1 威胁与对策

| 威胁 | 对策 |
|------|------|
| 伪造 `X-Real-IP` | 仅信任可信代理；后端回环监听；nginx 覆盖写头；非法头忽略并告警 |
| 撞库/暴力破解 | 现有 IP/账号限流 + 持久化失败审计 + 告警；高风险 challenge 不替代密码校验 |
| 会话劫持/ Cookie 被盗 | HttpOnly + Secure + SameSite + CSRF；token_version 全端失效；高风险登录提醒；异常时引导改密 |
| 异地登录被绕过 | 不承诺 IP 是身份；结合邮箱二次验证、登录提醒、管理员核验；不依赖单一 GeoIP |
| VPN/代理/移动网络误报 | 风险分级、只对 high 挑战；medium 提醒；提供误报反馈/管理员解锁 |
| 邮件轰炸/验证码滥用 | challenge 仅在密码通过后创建；每 uid/IP 限频；码 TTL/尝试次数；验证码只存 HMAC |
| 挑战重放 | 一次性 consumed_at，事务消费；随机 challenge_id；常量时间比较 |
| SQLite 写锁/性能 | 独立 security 库；WAL/busy_timeout；节流写入；保留期清理；避免每请求写 |
| 数据库泄露 | 最小化字段；脱敏 API；文件权限/加密；备份保留策略；管理员访问审计 |
| 日志注入 | IP 先解析为 `ipaddress`，非法值记 unknown；不拼接原始头到 SQL/日志 |
| 反向代理配置错误 | 启动时检查 `trusted_proxies` 非空；若公网直连 7777 则拒绝启动/告警；部署检查清单 |
| GeoIP 供应链 | 校验更新包；原子替换；失败回退；版本记录 |

### 11.2 明确不做

- 不因城市/国家不同直接永久封号；
- 不把 `X-Forwarded-For` 第一段直接当客户端 IP；
- 不在浏览器/前端做 GeoIP 或信任前端上报的 IP；
- 不在 URL/日志中放完整 IP 或验证码；
- 不用 IP 作为唯一会话绑定因子（会大量误伤移动用户）。

## 12. 配置与部署

建议新增 `data/config.json` 的 `security` 段（键名待实现时定稿）：

```json
{
  "security": {
    "trusted_proxies": ["127.0.0.1/32", "::1/128"],
    "real_ip_header": "X-Real-IP",
    "geoip": {
      "enabled": true,
      "database": "data/GeoLite2-City.mmdb",
      "cache_seconds": 3600
    },
    "login_ip": {
      "mode": "risk",
      "lookback_days": 180,
      "challenge_new_country": true,
      "challenge_impossible_travel": true,
      "notify_medium": true
    },
    "retention": {
      "login_events_days": 180,
      "session_days": 30,
      "ip_history_days": 180
    }
  }
}
```

- 上线初期 `mode: "passive"`：只记录/提醒，不阻断；观察误报率后切换 `risk`。
- `trusted_proxies` 不能为空；生产只允许 nginx 所在地址/回环。
- GeoIP 文件路径不在 `whs/dist`/静态目录；更新任务由系统 cron/定时器执行，失败时保留旧库。
- 给运维的检查清单：
  1. 后端只监听 127.0.0.1；
  2. nginx 覆盖 `X-Real-IP`；
  3. 禁止公网访问 7777；
  4. GeoIP 文件权限最小化；
  5. 备份与清理任务已配置；
  6. 邮件验证码通道可用。

## 13. 实施阶段（本报告不写代码）

| 阶段 | 内容 | 验收 |
|------|------|------|
| 0 | 修复 `client_ip()` 信任边界；增加 `IpResolver` 与配置；补 IP 解析单测 | 伪造头被忽略；IPv4/IPv6 正确；现有登录/限流不回归 |
| 1 | 新增 `SecurityDatabase`、登录事件/已知 IP/会话表；登录成功/失败落库；被动模式 | 重启后事件仍在；无行为变化；保留期任务可运行 |
| 2 | GeoIP 离线库、风险评分、用户/管理员登录历史接口；提醒通知 | 新国家识别、unknown 降级、脱敏正确 |
| 3 | 高风险邮箱 challenge + 前端二次验证；medium 提醒；功能开关 | 新国家触发 challenge；验证码一次性/过期/限次；低风险无感 |
| 4 | 会话 last_ip 节流记录、退出所有设备、保留期/监控/告警 | 会话列表正确；写放大可控；告警可用 |

建议先做阶段 0-1，观察登录量和 IP 分布；GeoIP 和 challenge 均通过配置开关开启，避免一次性改变所有用户登录体验。

## 14. 测试计划

### 14.1 单元/集成

- IP：IPv4、IPv6、IPv4-mapped、带端口、空/非法、私网、IPv6 `/64`；
- 信任链：来自可信代理的合法头；公网直连伪造头被忽略；Vite preview 转发链路；
- 风险矩阵：首次登录、已知 IP、同 `/24`、同国新城市、新国家、unknown、不可能旅行；
- challenge：TTL、尝试次数、一次性、验证码错误、并发消费；
- 会话：token hash 稳定、last_seen 节流、退出所有设备后旧 token 失效；
- 保留期：过期记录删除、备份清理；
- 脱敏：普通用户/匿名/管理员返回不同字段；
- 回归：现有登录、邮箱验证码、改密、登出、token_version、限流不变。

### 14.2 安全测试

- 从公网接口伪造 `X-Real-IP`、`X-Forwarded-For`，确认审计/限流不受影响；
- challenge 暴力尝试、重放、跨 uid 使用；
- IDOR：普通用户读取他人登录记录；
- SQLite 注入/日志注入；
- GeoIP 文件缺失/损坏时登录不崩；
- 邮件发送失败时高风险路径不静默放行；
- 高频登录/验证码发送的限流与资源占用。

### 14.3 性能

- GeoIP 预加载后单次查询目标 <5ms；
- 登录新增 DB 写入不超过约 10-20ms（SQLite WAL，低峰批处理清理）；
- 认证请求 last_seen 节流，避免每请求写库；
- 压测登录/会话接口，确认 SQLite 锁不拖慢现有业务。

## 15. 风险与待确认决策

### 15.1 推荐默认值

- 异地判定：国家变化/不可能旅行 = high；同国新城市 = medium；已知 IP/同网段 = low；GeoIP unknown = 只记录。
- 处置：high 要求邮箱二次验证，medium 提醒，low 放行；默认不硬阻断。
- 数据：原始 IP 保留 180 天；会话 30 天；离线 GeoIP；普通用户脱敏。
- 记录范围：登录事件 + 会话 last_ip + 敏感操作；全量 HTTP 仍由 nginx 短期日志承担。

### 15.2 需要你确认

1. **高风险处置**：是否接受"邮箱验证码二次验证 + 提醒"作为默认？还是只提醒/记录，或需要直接阻断？
2. **异地粒度**：同国不同城市是否只提醒？还是也要二次验证？
3. **GeoIP 数据源**：可接受离线 GeoLite2/DB-IP 每月更新（需确认许可/署名/下载渠道）吗？
4. **保留期/隐私**：原始 IP 180 天、会话 30 天是否可接受？是否需要更短/更长或匿名化？
5. **访问记录范围**：是否同意只记录登录/会话 last_ip/敏感操作，不把每个请求写入数据库？
6. **会话撤销**：先只做"退出所有设备"（token_version），还是本期就要单会话撤销（需要额外 DB 查询/缓存）？

## 16. 结论

本方案的核心不是"根据 IP 直接判定异地并拦截"，而是建立**可审计、可解释、可降级**的风险链路：

1. 先修复可信代理/IP 解析，保证所有安全判断的输入是真的；
2. 用登录事件和成功 IP 基线做风险分级；
3. 用离线 GeoIP 做粗略国家/城市/ASN 判断；
4. 高风险才做邮箱二次验证，中风险提醒，低风险无感；
5. 原始 IP 最小化、脱敏、限时保留，GeoIP 不依赖在线第三方。

按推荐基线，可以先以 `passive` 模式上线观察，再逐步开启提醒和 challenge，避免误伤移动网络/CGNAT 用户。
