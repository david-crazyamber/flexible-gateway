# 配置管理 Web UI（`/config`）

Flexgate 在现有 Python 网关进程里内置一个配置管理网页：打开浏览器即可编辑
provider 和路由，不需要额外前端服务、构建步骤或新端口。修改先写入草稿，只有
点击「应用」才会备份并替换 `config.yaml`，随后由网关的热加载机制自动生效。

## 设计要点

- **复用现有进程**：`/config*` 路由挂在现有 Starlette app 上，随网关一起启动。
- **草稿隔离**：provider 和路由分别保存为 `config.yaml` 同目录下的
  `config.draft.providers.json` 和 `config.draft.routes.yml`；自动保存不影响正在
  运行的配置。providers 草稿可能包含 API key，文件权限为 `0600`。
- **应用时校验**：应用接口先写临时文件并用正常的 config loader 校验，通过后
  备份 `config.yaml`（保留最近 5 份），再原子替换；校验失败不会改动线上配置。
- **无构建前端**：单页 HTML/CSS/JS 直接内嵌在 `flexgate/config_ui.py` 中。
- **仅本机使用**：默认监听 `127.0.0.1`，无额外鉴权；不要把 `/config` 暴露到公网。
  POST 接口要求 `Content-Type: application/json`，并且不提供 CORS 响应头，
  用于阻止跨站表单写入。

## HTTP 路由

| 路由 | 方法 | 作用 |
|---|---|---|
| `/config` | GET | 返回配置管理单页 HTML |
| `/config/api/load` | GET | 返回当前 config 快照、本地草稿状态和 UI 偏好 |
| `/config/api/provider/test` | POST | 用填写的 `base_url` / `api_key` / `wire` 向上游发一次最小探测 |
| `/config/api/provider/models` | POST | 尝试从上游 `/models` 或兼容端点拉取模型列表；失败时页面允许手填 |
| `/config/api/draft` | POST | 保存 `providers` 和/或 `routes` 草稿 |
| `/config/api/apply` | POST | 应用 `providers` / `routes` / 两者（`scope` 为 `providers`、`routes` 或 `all`） |
| `/config/api/discard` | POST | 删除对应范围的草稿 |
| `/config/api/ui` | POST | 保存界面偏好（左侧列表宽度、节点位置、卡片颜色/透明度） |

## 页面功能

页面只有一块统一画布，不再分标签页：

- **Provider 面板**：页眉提供「添加 provider」和「应用」；每个 provider 可编辑、
  删除、批量测试模型，单个模型也可直接测试连通性。删除 provider 前会检查路由
  引用，有引用时在应用内对话框提示。
- **拖拽建模**：把左侧模型拖到画布创建模型卡片；把模型卡片连到路由入口卡片，
  组成该路由的 provider/model 目标。点击连线可断开。
- **路由卡片**：添加/删除路由、编辑正则 pattern、选择策略
  （`auto` 均衡模式 / `failover` 第一可用优先 / `round_robin` 轮询模式）、执行路由测试；
  工具条上的「路由策略帮助」解释会话绑定、失败切换与轮询语义。
- **模型卡片**：测试连通性、切换「连通/断线」（对应 target 的 `disabled`）、
  用 `↑↓` 调整同一路由内目标的优先级；路由为均衡模式时可填写基础权重
  （对应 target 的 `weight`）。
- **画布操作**：
  - 普通拖动路由卡片会连同它连接的模型卡片一起移动；按住 `Shift` 只移动路由卡片
  - 拖动模型卡片可单独调整位置
  - 平移空白处，滚轮缩放（50%–200%，悬浮条显示百分比）
  - 「重置视图」回到初始缩放和位置
  - 「自动布局」保持现有大致位置不变，对路由和模型卡片做对齐整理
- **外观设置**：可分别选择路由入口卡片和模型卡片的颜色与透明度（0–100%），
  实时预览并保存到 UI 偏好。
- **应用提示**：provider 或路由有未应用修改时，对应「应用」按钮启用并带呼吸
  边框动画；没有修改时按钮禁用。页面刷新后根据服务器上的草稿文件恢复状态。

## 草稿与应用流程

1. 页面修改自动调用 `/config/api/draft` 保存草稿（provider 修改和路由修改互不
   覆盖）。
2. 点击 provider 或路由区域的「应用」后，前端先把待提交内容写入草稿，再调用
   `/config/api/apply`。
3. 服务端合并草稿到当前配置、补上 `config_version`、校验后备份并原子写入
   `config.yaml`，成功后删除对应草稿文件。
4. 网关的约 2 秒 mtime 监视器（或 SIGUSR1 热重载）拾取新配置并生效。

## UI 偏好文件

界面偏好保存在与 `config.yaml` 同目录的 `config.ui.json`：

- `palette_width`：左侧 provider 面板宽度（120–2000）
- `route_bg` / `model_bg`：`{"color": "#rrggbb", "opacity": 0-100}`
- `canvas`：路由和模型卡片的保存位置（按 pattern / route+provider+model 匹配）

这些文件都属于本地运行时数据，默认被 `.gitignore` 忽略。

## 相关实现

- `flexgate/config_ui.py`：单页 HTML/JS 与 `/config*` handler
- `flexgate/server.py`：注册 `/config` 路由
- `flexgate/config.py` / `flexgate/router.py` / `flexgate/proxy.py`：路由策略与
  disabled target 的运行时支持
