# Config 管理界面（config UI）

给 flexgate 加一条链路：在现有 Python server 里加 `/config` 路由，
打开浏览器就是一个配置管理网页。不新建目录、不新增 node server、不加端口。
改完点保存 → 自动备份旧 config → 写入新 config → 2 秒内自动热加载生效。

---

## 1. 为什么这样设计

- 现有 server 已经在监听端口（本机 9927 / VPS 9926），加几个 `/config` 下的
  路由即可，复用现有热加载机制（`server.py` 每 2 秒检查一次
  `config.yaml` 的 mtime，变了就自动重新加载路由）。
- 写文件需要鉴权与备份逻辑，放在 server 端（Python）做，而不是让浏览器
  直接改文件。
- 前端就是一个静态 HTML + 少量 JS，由 server 直接吐出来，无构建。

## 2. 新增路由（挂在现有 Starlette app 上）

| 路由 | 方法 | 作用 |
|---|---|---|
| `/config` | GET | 返回单页 HTML（卡片式界面） |
| `/config/api/load` | GET | 返回当前 config 的 JSON 快照（providers + routes） |
| `/config/api/provider/test` | POST | 填 base_url + api_key，向该上游发一次最小探测（`max_tokens:1`），返回是否连通 |
| `/config/api/provider/models` | POST | 连通后拉取该 provider 的模型列表（`available_models` 下拉来源）。很多平台没有标准 /models 接口，拉不到就降级为手填模型名，不阻塞保存 |
| `/config/api/save` | POST | 接收修改后的完整 config；先写 `config.yaml.backup-YYYYmmdd-HHMMSS`，再写新 `config.yaml`；返回备份文件名 |
| `/config/api/provider/delete` | POST | 删除一个不再被任何路由引用的 provider（有引用的拒绝） |

全部只监听 127.0.0.1（现状），无需额外鉴权。

## 3. 页面：两个标签页

### 标签页 1 —— Providers（卡片式）

现有每个 provider 一张卡片：

```
┌─ deepseek-official ─────────────────────┐
│ base_url: https://api.deepseek.com/...   │
│ key:    sk-3d6…(打码) · 官方直连         │
│ 模型:  deepseek-v4-pro, deepseek-flash   │
│ 被路由: sonnet, 兜底                      │
└──────────────────────────────────────────┘
```

- 「添加 provider」按钮 → 弹窗三项：
  1. `base_url`
  2. `api_key`（可多条）
  3. 「测试并加载模型」按钮 → 调 test + models 接口，成功后模型列表出现在下拉里，勾选要列出的模型
- 卡片上有「删除」：若被任何路由引用则提示不可删。

### 标签页 2 —— 路由（每条路由一张卡）

按 tier 展示：`opus` / `sonnet` / `haiku` / 兜底，每张卡对应一条路由。

每张路由卡的内容：

```
┌─ 路由: ^claude-sonnet ───────────────────────────┐
│ 可选目标（按 provider 分组列出）:                 │
│   ▸ deepseek-official                            │
│       [●] deepseek-flash        [策略: 主]      │
│       [○] deepseek-v4-pro                            │
│   ▸ openference                                  │
│       [●] DeepSeek-V4.1-Flash…    [策略: 备]      │
│   [+ 添加目标]  →  选 provider → 选模型            │
│ 路由策略: [ 轮询 ▾ ]   (轮询 / 顺序 / 随机)      │
│ 总开关: [开]  每个目标行尾有一个 断线/连通 开关   │
└──────────────────────────────────────────────────┘
```

- 一条路由同时勾中 ≥2 个目标 → 按「路由策略」在它们之间分配流量
  （轮询 round-robin / 顺序 failover / 随机）。
- 每个目标行可以单独「打断」：该线路被关掉，但条目还在，随时可以再连通。
- 「添加目标」只从现有 provider 里选（provider + 模型成一条条目，
  按 provider 分组显示），不提供在路由页里新建 provider。
- 页面底部一个大「保存」按钮 → 调 save 接口。

## 4. 需要新增到 config schema 的两个字段（最小改动）

1. `RouteTarget.disabled: bool = False` —— 目标行尾的「断线」开关。
   router/proxy 选择目标时跳过 disabled 目标；全禁用则该路由报错提示。
   （目前 config.yaml 里没有任何"停用某条线"的表达方式，必须加。）
2. `RouteConfig.strategy: str = "round_robin"` —— 该路由的策略：
   `"round_robin"` / `"failover"` / `"random"`，默认 round_robin。
   落到 `migrate.MIGRATIONS` 一个新版本（v7 → v8），旧文件自动升级。

其余字段（providers、routes.pattern、active_key、schedule…）界面原样
透传，不重写、不丢字段。save 时只改 `providers` 和 `routes` 两节，
YAML 其余内容（含注释外的全部 key）保持不变。

## 5. 保存流程（点「保存」后 server 端做的事）

1. 校验提交的 config 能完整 parse（复用现有 config 加载器）。
2. `config.yaml` → `config.yaml.backup-20260701-153000`（时间戳备份，保留最近 N=5 份，旧的删掉）。
3. 原子写入新 `config.yaml`（写临时文件 + rename，带 `config_version`）。
4. 热加载：server 的 2 秒 mtime 监视器自动拾取，**约 2 秒后生效**（用户说的"两分钟"实际是 2 秒，文档里按 2 秒写）。
5. 返回备份文件名；前端 toast 提示「已保存，备份 xxx，即将自动生效」。

## 6. 文件改动清单

| 文件 | 改动 |
|---|---|
| `flexgate/server.py` | 新增上述 6 个 `/config*` 路由 + 单页 HTML 内嵌 |
| `flexgate/config_ui.py`（新） | 页面 HTML/JS 模板 + 各接口的 handler 逻辑 |
| `flexgate/config.py` | `RouteTarget.disabled`、`RouteConfig.strategy` 字段 + 序列化 |
| `flexgate/migrate.py` | 新增 v7 → v8 迁移（加默认值） |
| `flexgate/proxy.py` / `router.py` | 目标选择时尊重 `disabled`，多目标时按 `strategy` 选 |
| `flexgate/fallback.py` | 404 列表里补上新路由（一行） |

不新增目录（不建 `config/`）、不新增端口、不加 node。

## 7. 范围外（这版不做）

- schedule 时间段路由（界面不动它，save 原样保留）
- api key 的多条管理（只展示第一条 + 计数；增删 key 仍走 `flexgate config edit`）
- 权限/口令（仅 127.0.0.1 使用）
