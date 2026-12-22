# 路由请求统计（config UI 画布展示）— 实施计划

目标：统计每条路由（按 pattern）被请求了多少次、实际调用了哪些上游模型、
大致的 token 量（不必精确，能拿到多少算多少），并支持按天、按周查看；
在 `/config` 画布的路由卡片上展示这些数字；路由工具条上加一个「清空统计」
按钮；数据保存在一个独立文件里。

存储：单个 SQLite 数据库 `config.stats.db`（与 `config.yaml` 同目录，0600），
每天一行粒度的事件记录（`events` 表），周数据在读取时由天聚合得出（不单独
建周表，不做月统计）。

## 数据模型

`config.stats.db`，单表 `events`：

| 列 | 类型 | 说明 |
|----|------|------|
| `ts` | INTEGER | 事件发生的 Unix 时间戳（秒） |
| `day` | TEXT | 事件所属 UTC 天 `YYYY-MM-DD`（插入时写死） |
| `pattern` | TEXT | 命中的路由 pattern（画布/`flexgate log` 里看到的同一个字符串） |
| `model` | TEXT | 实际发给上游的模型名（池路由即最终被选中的目标模型） |
| `input_tokens` | INTEGER | 上游 usage 报的输入 token（含缓存读/写；拿不到记 0） |
| `output_tokens` | INTEGER | 上游 usage 报的输出 token（拿不到记 0） |

索引：`(pattern, ts)`。文件权限 0600（含路由 pattern 与用量，不含 key 明文）。

读取聚合（`snapshot()`）按 pattern 分组返回：

- `all` / `today` / `week`：请求数、input/output token 合计
  - `today` = `day` = 今天（UTC）
  - `week` = 当天所在的 ISO 周（周一至周日），聚合 `day >= 周一 AND day <= 周日`
- `models`：该路由下按请求数降序前 20 个模型的合计
- `days`：该路由最近 7 个自然天的逐日请求数 + token（缺的日期不出行）

## 已完成（工作区里的改动，未提交）

- [x] `flexgate/stats.py`（新）：`StatsStore`（SQLite，WAL 模式，`record` /
      `clear` / `snapshot` / `_recent_days`）+ `load_stats(config_path)`、
      `stats_path(config_path)`
- [x] `flexgate/proxy.py`：`handle_request()` 增加可选参数 `record`
      （签名 `fn(pattern, model, input_tokens, output_tokens)`，在路由请求被
      成功服务（非 retryable 分支）时调用一次）——**只在 `record` 传入时
      生效，不影响现有调用方与测试**

## 待做

### 1. `flexgate/proxy.py` — 把 usage 接进 `record`（进行中）

- `handle_request` 的「成功服务」两处（JSON 分支 `resp.status_code == 200`
  的 `record_success` 之后、流式分支 `on_stream_done` 内）调用
  `record(route.pattern.pattern, model, input, output)`：
  - JSON：input = `usage_obs.input_tokens + cache_read + cache_creation`
    （output token 需要新加：`UsageObservation` 目前只有 input/cache 三字段，
    在 `flexgate/scheduler.py` 的 `_extract()` 里读 `usage.output_tokens` 并加
    一个 `output_tokens` 字段；Responses 线 `response.completed` 里的
    `response.usage.output_tokens` 已被 sniffer 覆盖）
  - 流式：`on_stream_done(obs)` 里同样取 `obs.input_tokens + cache_read +
    cache_creation` 与 `obs.output_tokens`
- `handle_pool_request` 同样加 `record` 参数：成功服务某个 candidate 时用
  `route.pattern.pattern` + `cand.model` 记录
- 上游报错（4xx/5xx、全 key 失败）不记统计，只记成功

### 2. `flexgate/server.py` — 创建 store 并在端点里传入

- `create_app()` 里 `from flexgate.stats import load_stats`，
  `app.state.stats = load_stats(config_path) if config_path else None`
  （`run` 无 config 时没有统计；`lifespan` 的 SIGUSR1 热重载不重建 store，
  统计不受配置重载影响）
- `messages()` / `responses()` 调 `handle_request` / `handle_pool_request` 时
  传 `record=...`：
  ```python
  def _record(pattern, model, i, o):
      if app_state_stats is not None:
          app_state_stats.record(pattern, model, i, o)
  ```
  （注意 `responses` 端点走 anthropic 转换时 model 用 `display_model`；
  pool 路由用 `cand.model`）
- lifespan 结束时 `stats.close()`
- 记录失败必须不中断请求：`record` 内部对 SQLite 异常只 `logger.warning`

### 3. `flexgate/config_ui.py` — 两个新接口 + 画布展示

接口（挂在现有 `/config/api/*` 旁，POST 需 JSON content-type，同 CSRF 约定）：

- `GET /config/api/stats` → `{"ok": true, "routes": {pattern: snapshot 一项}}`
  读 `app.state.stats.snapshot()`；无 store 时返回空 `routes`
- `POST /config/api/stats/clear`（body `{}`）→ `stats.clear()`，返回
  `{"ok": true}`；405/400 规则与 `/config/api/ui` 一致

路由注册在 `flexgate/server.py` 的 `routes = [...]` 列表里（与
`ui_save` 同一位置），并更新 `flexgate/fallback.py` 的 404 路由列表文案。

前端（`flexgate/config_ui.py` 的 `INDEX_HTML`）：

- 路由卡片页眉（`node-head` 里 `路由测试` / `×` 旁边或 pattern 输入行下方）
  加一块统计行：
  - 总览：`共 N 次 · 近 7 天逐日（每格一天，标题悬浮显示该天数）· 本周 M 次`
  - 模型：该路由下请求数 top 3 的模型 + token 合计
    （`1. deepseek-flash 1234 次 · in 1.2M / out 84k` 这种紧凑格式）
  - token 数字用 `Intl.NumberFormat` / K/M 缩写，超短（"大致"统计，
    0 也照实显示）
- 数据获取：`loadStats()` 在 `reload()` 后调用（`api('/config/api/stats')`），
  结果放 `state.stats`（按 pattern 索引）；`renderRoutes()` 里按
  `r.pattern` 查表（pattern 未填时显示「—」）
- 路由工具条（`.cv-toolbar` 的「测试所有路由 / 应用路由」那组）加
  「清空统计」按钮：`uiConfirm('清空全部路由的统计数据？（不可恢复）',
  {okText:'清空', danger:true})` → `api('/config/api/stats/clear')` →
  `loadStats()` 刷新 + `showStatus`
- 画布上的数字延迟一次渲染周期是允许的（统计是低频读，不做轮询；
  页面刷新即最新）

### 4. `.gitignore`

加 `config.stats.db*`（含 `-wal` / `-shm` 附属文件），与
`config.ui.json`、`config.draft.*` 同一注释组。

### 5. 测试（`tests/test_config_ui.py` 或新 `tests/test_stats.py`）

- `StatsStore`：record/clear/snapshot；`day` 与 ISO 周聚合（monkeypatch
  `datetime.now` 或插入历史 `day` 值验证）；文件 0600 权限
- `/config/api/stats`：GET 返回空/有数；`/config/api/stats/clear` 非 JSON
  415、成功后统计归零
- `handle_request(record=...)`：mock upstream（复用现有
  `.test-mock` 或 httpx MockTransport）返回 200 JSON 带 usage，断言
  record 被以 (pattern, model, in, out) 调用；失败路径不调用
- 页面断言（沿用 `test_page_served`）：HTML 含 `清空统计` 按钮与
  `/config/api/stats` 引用

## 验收

- `flexgate run` 发几个请求 → 画布对应路由卡片出现次数/模型/token，
  今日、本周、近 7 天逐日数字正确（UTC 天、ISO 周）
- 「清空统计」后归零，`config.stats.db` 仍在、表为空
- 池路由（pool）也计入（按实际选中的目标模型记 model）
- 现有 58+ 测试全绿；`/config` 返回 200；本地 launchd 服务重启验证

## 备注 / 不做

- 不统计月（用户明确要天 + 周）
- 不精确到每条流式请求的 output（sniffer 拿不到就记 0，符合"大致"要求）
- 统计文件不做备份/迁移，清空即丢；DB 损坏（非 0 字节非 DB）时
  `load_stats` 直接重建空库
- `/v1/images/*`、`/v1/responses` 非池直连上游（wire: responses 透传）
  的请求也走同一 `handle_request` 路径，一并计入（pattern 相同）
