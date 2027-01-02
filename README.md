<div align="center">

# MUSE2API

**把 Muse 网页的多模态能力变成自托管的 OpenAI / Anthropic 兼容 API 服务**

[![Version](https://img.shields.io/badge/version-1.25.0-4f8cff)](https://github.com/hetun925/muse2api/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![License](https://img.shields.io/badge/License-MIT-orange)](LICENSE)

自托管部署 · 多账号池调度 · 账号独立代理 · 静默会话续签 · 图文视频生成 · Web 管理控制台

[快速开始](#快速开始) · [账号导入](#账号导入与网络配置) · [API 接入](#api-接入) · [环境变量](#环境变量) · [问题反馈](https://github.com/hetun925/muse2api/issues)

</div>

---

MUSE2API 是一个运行在本地服务器、NAS 或个人电脑上的多模态接口网关。它通过 Chromium 与 CDP 协议驱动 `muse.ai` 网页会话，对外暴露标准的 `/v1` HTTP 接口，让 OpenAI SDK、Codex 兼容客户端、LangChain、New API、One API 以及自研应用直接调用文本对话、图片生成/编辑和视频生成能力。

服务内置完整的账号池、独立代理、Cookie 自动续签、额度冷却与故障转移、任务队列、媒体文件存储、缩略图管理和深色 Web 控制台，并提供 Chrome / Edge 扩展、油猴脚本以及**零插件网页直接登录导入**（隔离 Chromium 实时画面）等多种导号方式。Docker 镜像与 Compose 配置同时适配国内服务器和飞牛 NAS（fnOS）网络环境。

> **使用声明**
> - MUSE2API 是独立的社区开源项目，与 Muse、Meta 没有任何隶属、授权或官方合作关系。
> - 你需要自备可正常登录 `muse.ai` 的账号。使用时请遵守 Muse 服务条款以及所在国家或地区的法律法规。
> - 本服务通过网页会话工作，稳定性受网页结构、账号状态、网络出口和平台风控影响；它不是官方商业 API 的替代品保证。

## 核心特性

### 多协议模型接口

- **文本对话**：兼容 `POST /v1/chat/completions` 与 `POST /v1/responses`，支持 SSE 流式输出与非流式响应，支持多轮上下文、System Prompt 和图片输入（`image_url` / `input_image`）。
- **Anthropic 兼容**：提供 `POST /v1/messages` 纯文本对话接口，支持 `x-api-key` 或 `Authorization: Bearer` 鉴权。历史 `tool_use` / `tool_result` 仅作为文本上下文处理，不执行结构化工具调用。
- **模型别名路由**：内置模型为 `muse-spark`、`muse-image`、`muse-image-2.0`、`muse-video`、`muse-video-2.0`。常见的 `gpt-*`、`claude-*`、`deepseek-*`、`dall-e-3`、`sora-2` 等名称会自动映射到对应通道，完整映射以 `GET /v1/models` 和源码 `MODEL_ALIASES` 为准。
- **Token 用量说明**：Muse 网页不返回真实 token 用量，响应中的 `usage` 默认为 `0`。设置 `MUSE2API_ESTIMATE_USAGE=1` 后按字符粗估，并在响应头返回 `X-Muse2api-Usage: estimated`，估算值不代表平台真实计量。

### 图像生成与编辑

- 支持 `POST /v1/images/generations`（文生图）与 `POST /v1/images/edits`（图生图 / 图像编辑，兼容 JSON 与 `multipart/form-data`）。
- 支持单图或多参考图输入、`url` / `b64_json` 两种返回格式，以及 `1:1`、`16:9`、`9:16`、`4:3`、`3:4` 等画幅。
- 自动打开图片查看器读取原图，并按内容哈希排除本次上传的参考素材，避免把原图误当生成结果返回。
- 适配网页 **8 MiB 内联图片预算**：超大参考图按公平份额预算自动调用 FFmpeg 预压缩为 JPEG；输入框拒收附件时快速失败，不空等超时。
- 提供异步图片任务 `POST /v1/images/tasks` + `GET /v1/images/tasks/{task_id}`，支持 `Idempotency-Key` 幂等提交，适合长耗时任务与反向代理/CDN 场景。

### 视频生成与长视频处理

- 支持 **4–30 秒** 视频生成、六种画幅（`21:9`、`16:9`、`4:3`、`1:1`、`3:4`、`9:16`）、`duration` 或 `seconds` 时长参数，像素尺寸 `size` 会映射到最接近的画幅。
- 支持 `video_mode: "edit"`（修改参考视频，不续拍）与 `video_mode: "extend"`（从参考视频结尾续拍）；提示词可用 `@Image1`、`@Video1`、`@Audio1` 或 `[图1]` 等标记引用素材。
- 标准异步流程：`POST /v1/videos` 创建任务，轮询 `GET /v1/videos/{task_id}`，完成后通过 `GET /v1/videos/{task_id}/content` 直接下载 `video/mp4` 文件流，避免第三方网关代理回环。
- **按时长分级超时**：未显式传 `timeout` 时，`<=12s` 默认预算 420 秒，`13–20s` 默认 600 秒，`21–30s` 默认 840 秒（若环境变量 `MUSE2API_VIDEO_TIMEOUT` 配置更高则取较大值）。
- **长视频中文语音分段**：超过 20 秒且包含中文台词的请求，会自动按 10–15 秒分段生成并用 FFmpeg 拼接；分段进行中的状态不会被误判为最终成品。
- **额度与故障转移**：识别 24 小时滚动额度、7 天/周额度（含 `video_daily_budget_exhausted`）和地区限制；周额度优先按额度快照中的 `weekly_reset` 时间冷却，自动切换到健康账号。
- **公平调度与过载保护**：视频选号避开近期失败的代理出口，优先最久未使用（LRU）与低消耗账号；支持送达失败自动换号、完成声明 30 秒宽限复核、过载时双账号并行竞速（Video Hedge）。

### 账号池、会话保活与独立代理

- **隔离执行环境**：每个账号在 Chromium 中使用独立 `BrowserContext`，Cookie 与会话互不串扰；账号级互斥防止同一账号被并发踩踏。
- **双层会话维护**：后台定期检测 `/api/session` 并按需唤醒工作区 VM；当 `hatch_sess` 或 One-Tap 凭据临近到期或遇到 HTTP 401 时，按账号代理执行静默续签。
- **完整 Cookie 快照持久化**：续签成功或代理测试返回新 Cookie 后立即原子写盘，剔除已被轮换失效的旧令牌，容器重建不丢失最新会话。
- **真实健康诊断**：区分代理连接失败（如 HTTP 407、超时）与账号认证失败（401/403），附带 One-Tap 失败原因（如 `invalidNonce`、需要 2FA），不虚增 Cookie 有效期。
- **账号独立代理**：每个账号可配置独立的 HTTP、SOCKS5 或 SOCKS5h 代理及认证信息，支持保存前测试连通性、出口 IP 与 Muse 会话状态。代理失败不会静默回退为直连。
- **密钥安全持久化**：Docker 模式下若未显式设置 `MUSE2API_KEY`，服务会自动生成 `m2a_...` 随机密钥并安全写入数据卷 `data/muse2api.key`（权限 `0600` 原子写入），容器重建后保持不变。

### 管理控制台与部署体验

- 内置零前端构建依赖的模块化 `web/` 源码与单文件 `admin.html`：包含账号池、Cookie 获取引导、任务记录、媒体库、接口测试、接入文档和系统设置，支持中英文切换。
- 安全加固：管理密钥常量时间比对、账号标签与媒体文件名 XSS 防护、扩展弹窗与油猴面板安全文本渲染、API 参数校验、默认拒绝本地文件与私网 URL 参考素材抓取（防 SSRF）。
- 版本与更新可控：管理页默认只读检查版本，需管理员确认后才执行在线更新，且保留 `.env` 与 `data/`；镜像托管模式下禁止面板覆盖源码，避免降级误覆盖。
- **国内与飞牛 NAS 友好**：`Dockerfile` 默认使用阿里云 Debian apt 源和清华 PyPI 源（CI 构建时自动切回官方源），内置 GitHub Actions 自动构建 GHCR 镜像工作流，并提供 systemd、Nginx、Windows 控制脚本。

## 当前版本：v1.25.0

> 自 `v1.7.0` 起采用标准语义化版本号（SemVer `MAJOR.MINOR.PATCH`）：兼容新功能升 `MINOR`（如 `1.25.0`），缺陷修复与安全补丁升 `PATCH`（如 `1.21.4`），不兼容变更升 `MAJOR`（如 `2.0.0`）。

### v1.25.0 实时队列监控、自定义模型别名路由与五轮全站体检修复
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.25.0`（同步 `v1.25.0`、`latest`）
- **新功能 · 实时并发与排队队列监控**：新增 `GET /admin/queue/live` 与任务页顶部实时队列卡片，展示并发槽位占用、视频队列水位、繁忙账号、执行中任务耗时及 FIFO 排队顺序，并支持一键取消。
- **新功能 · 自定义模型别名路由**：新增 `GET/PUT /admin/model-aliases` 与系统设置页管理卡片，支持配置最多 100 条自定义模型名映射到 5 个标准模型（优先于内置别名、免重启热生效，并纳入配置备份导出/导入）。
- **引擎数值与超时加固（R1）**：`engine.py` 新增 `_parse_cookie_exp` 与 `_parse_timeout_sec`，加固 `read_cookies`、`chat_stream` 及 `_wait_ws_ready` 对 `bool`/`NaN`/`Inf`/负值的防护。
- **存储全链路容错加固（R2）**：`store.py` 加固 `get_daily_for_key`、`earliest_video_cooldown`、`has_non_cooling_video_account`、`mark_video_cooldown`、`clear_all_video_cooldowns`、`record_account_outcome`、`clear_all_circuit_breakers`、`pick_account`、`consume_api_key_quota`、`touch_api_key` 与 `update_proxy_test` 对损坏字段的容错。
- **Pydantic 校验加固（R3）**：`app.py` 在 `ChatRequest` / `AnthropicMessagesRequest` 的 `temperature` 与 `AccountRequest` 的 `expires` 中拦截布尔值与非有限浮点数（HTTP 422）。
- **MCP 参数校验与错误美化（R4）**：`POST /mcp` 的 `tools/call` 新增 `_mcp_str_arg` 严格校验 `prompt` 字符串，补齐 `n`/`duration` 整数校验，并捕获 `ValidationError` 返回简洁错误提示。
- **接入文档与全站双语闭环（R5）**：补齐 `tab-docs.html` 全部 73 处遗漏英文翻译与新增功能文案（全部 8 个 HTML 分片零未覆盖静态中文，零重复键），重建纯 LF `admin.html`。
- **扩展与脚本**：浏览器扩展仍为 `1.0.4`，油猴脚本仍为 `1.1.3`（无需升级）。

### v1.24.0 动态并发上限热调整（默认 2）与三轮全站体检修复
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.24.0`（同步 `v1.24.0`、`latest`）
- **新功能 · 在线热调整并发上限（默认 2，支持 1–32）**：`config.py` 将 `MUSE2API_CONCURRENCY` 默认值对齐为 `2`；`generation_timing.py` 的 `QueueSettings` 新增持久化 `max_concurrency`；`app.py` 将 `ConcurrencyLock` 升级为基于 `Condition` 的动态并发锁，调高立即唤醒排队任务、调低平滑等待现有任务完成，视频等待队列按 `max(16, limit * 4)` 自适应扩容；管理台「系统设置 → 并发上限与排队时限」支持免重启热调整并附「按当前可用账号数填充」按钮，账号池容量条同步展示实时并发占用。
- **本机导号脚本修复（R1）**：`tools/get_muse_cookie.py` 修复倒计时混用 `time.monotonic()` 与 `time.time()` 导致的负数显示问题，并新增 `_parse_cookie_expires` 防护 `bool`/`NaN`/`Inf`/`OverflowError`。
- **维护策略与备份恢复加固（R2）**：`store.py` 的 `get_maintenance` 改为深拷贝返回并消毒 `credit_weights`，`save_maintenance` 改用 `_safe_int`；`app.py` 的 `POST /admin/backup/import` 使用 `QueueSettings` 严格校验并拒收布尔值，导入后立即同步 `GEN_LOCK.set_limit`。
- **静态双语覆盖补齐（R3）**：`web/js/i18n.js` 补齐 `web/index.html` 遗漏英文词条及全部新增并发设置文案，重建纯 LF `admin.html`。
- **扩展与脚本**：浏览器扩展仍为 `1.0.4`，油猴脚本仍为 `1.1.3`（无需升级）。

### v1.23.0 账号池一键网页重登录（方案 A）、账户指纹防重复/防串号与云端构建缓存
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.23.0`（同步 `v1.23.0`、`latest`）
- **账号池一键网页重登录（方案 A）**：失效/过期/无 Cookie 的账号行内直接高亮显示「重登录」按钮，健康账号可在 `···` 更多菜单点「网页重登录」；顶部过期提醒条与「更新账号 Cookie」弹窗同样内置快捷入口。重登录自动继承原账号代理、标签与分组，进行中时在账号池顶部展示实时倒计时状态条（支持打开登录页、复制链接与取消）。
- **账户指纹防重复与防串号**：`engine.py` 新增 `_extract_session_uid` 从 `/api/session` 生成 SHA-256 脱敏指纹（不存明文邮箱）；`store.py` 新增 `find_matching_account`；`app.py` 与 `login_import.py` 在重登录模式下若误登其他已有账号则拦截提示防串号，在普通新增模式下命中已有账户则自动原位更新避免重复入库。
- **云端 Docker 构建加速**：`.github/workflows/docker-ghcr.yml` 启用 BuildKit GitHub Actions 缓存（`cache-from: type=gha` / `cache-to: type=gha,mode=max`），显著加速后续镜像构建推送。
- **扩展与脚本**：浏览器扩展仍为 `1.0.4`，油猴脚本仍为 `1.1.3`（无需升级）。

### v1.22.0 智能网页重登继承、实时账号池容量预测与三轮全站体检修复
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.22.0`（同步 `v1.22.0`、`latest`）
- **新功能 · 智能网页重登继承与活跃会话面板**：`POST /admin/login-sessions` 传入 `account_id` 时自动继承目标账号的标签、分组与已绑定代理（支持 `proxy_mode: "direct"` 或显式 `proxy_id` 覆盖），返回 `target_account_id` 与 `inherited_proxy`；方式四新增「目标账号（可选，原位更新）」下拉与「活跃登录会话」管理列表（实时倒计时、单条取消与刷新）。
- **新功能 · 实时账号池容量与 24h 视频槽位预测**：新增 `GET /admin/pool/capacity` 及账号池顶部容量条，实时展示对话/生图/视频可用账号数、24h 视频槽位余量、冷却/熔断数量、下次恢复时间及按分组容量分布。
- **底层基础设施加固（R1）**：`proxy.py` 的 `normalize_server` 拒绝非字符串及畸形 IPv6/zone-id 地址并规范化 IPv6；`cdp.py` 新增 `_safe_timeout` 保护 `CDP.__init__` / `send` / `pump`（拦截布尔、`NaN`/`Inf` 与负值）；`thumbnails.py` 的 `generate_contact_sheet` 安全校验 `cols`/`rows`。
- **接口与管理端防护（R2）**：`app.py` 在 `EstimateRequest` 中拒收布尔 `n`/`duration`（422）；`admin_analytics` 与 `export_analytics` 安全钳制 `days` 并拒绝未知 `format`（400）；`admin_summary` 与 `admin_self_check` 安全跳过损坏的 `expires_at`；`_contact_sheet_for_media` 与 `admin_media` 安全处理布尔与损坏时间戳。
- **分析统计与工具脚本修复（R3）**：`store.py` 的 `get_analytics` 全面防护损坏计数字段与非有限延迟采样；`tools/mailtm_otp.py` 修复倒计时混用 `time.monotonic()` 与 `time.time()` 导致负数显示的问题，并钳制 `--timeout >= 1`。
- **扩展与脚本**：浏览器扩展仍为 `1.0.4`，油猴脚本仍为 `1.1.3`（无需升级）。

### v1.21.4 五轮全站深度体检与缺陷修复（登录与引擎解析、存储深拷贝、Pydantic/查询布尔防护与静态双语）
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.21.4`（同步 `v1.21.4`、`latest`）
- **登录导入与引擎数值加固（R1）**：`login_import.py` 新增 `_safe_bounded_int` 加固 `LoginImportSession`/`LoginImportManager` TTL 与会话上限参数，并在 `_extract_muse_cookies` 中拦截布尔值、`NaN`/`Inf` 与 `OverflowError` 避免误丢有效 Cookie；`engine.py` 新增 `_parse_login_wait` 安全解析 `cfg.login_wait`。
- **存储深拷贝隔离与浏览器探测（R2）**：`store.py` 在 `add_api_key`、`update_api_key`、`reset_api_key_daily`、`topup_api_key_credits`、`public_proxy_item`（`status`）、`public_node`（`status`）及 `set_media_favorite` 中改为深拷贝，防止调用方修改嵌套集合污染内存状态；`config.py` 的 `_detect_chromium()` 补齐 64 位 Edge 与 `%LOCALAPPDATA%` Chrome 自动探测。
- **Pydantic 请求模型布尔拒收（R3）**：`app.py` 在 `ImageRequest`（`n`/`timeout`）、`VideoRequest`（`timeout`）、`ChatRequest`（`max_tokens`/`timeout`）、`ResponsesRequest`（`max_output_tokens`/`timeout`）、`AccountPatch`（`priority`）和 `AnthropicMessagesRequest`（`max_tokens`/`timeout`）中拦截布尔值并返回 422。
- **查询参数布尔防护与统一钳制（R4）**：`app.py` 新增 `_clamp_query_int` 并统一应用于 `get_v1_usage_history`、`_filter_tasks_for_principal`（`/v1/images/tasks`）、`_summarize_batches`（`/v1/batch/tasks`）、`admin_audit`、`admin_logs`、`list_webhook_deliveries`、`admin_tasks`、`export_tasks_report` 与 `admin_requests`，避免 `bool` 被强转成 `1`/`0`。
- **静态 HTML 英文覆盖补齐（R5）**：`web/partials/tab-canvas.html` 为外接与未挂载提示块补齐 `data-i18n="canvas-external-hint"` / `"canvas-unavailable-hint"`；`tab-pool.html`、`tab-settings.html` 及 `web/js/i18n.js` 补齐全部未覆盖静态中文提示与富文本标签（1012 条整句 + 30 个 HTML 块 + 194 条规则，零重复），重建纯 LF `admin.html`。
- **扩展与脚本**：浏览器扩展仍为 `1.0.4`，油猴脚本仍为 `1.1.3`（无需升级）。

### v1.21.3 五轮全站深度体检与缺陷修复（引擎解析、存储防护、启动/WS 安全、管理校验、HTML 属性双语与工具链）
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.21.3`（同步 `v1.21.3`、`latest`）
- **引擎环境变量与 URL 解析（R1）**：新增 `_parse_first_nav_wait` 安全解析 `MUSE2API_FIRST_NAV_WAIT`（拦截空值、非法字符串、`NaN`/`Inf`、负数并限制 8–60 秒）；`_normalize_image` 与 `_pick_ext` 安全处理畸形 IPv6 URL。
- **存储布尔与数值防护（R2）**：`store.py` 在 `add_account`/`update_account` 的 `priority`、`record_account_outcome` 的 `latency_ms`、`add_api_key` 各限额与 `expires_at`、`add_template`/`update_template` 的 `duration` 中全面拦截布尔值与非法/非有限数值。
- **启动配置、WS Origin 与管理校验（R3–R4）**：`app.py` 新增 `_env_int_safe`/`_env_float_safe` 加固重试与竞速环境变量，`_seed_overload_from_tasks` 忽略 `NaN`/`Inf`/`bool` 时间戳，`_ws_origin_allowed` 拒绝控制字符/空白/畸形 Origin（关闭码 `4403`）；`_s3_validate_fields` 与 `_validate_node_base_url` 遇到畸形 IPv6 URL 返回 `400` 而非 `500`，`admin_requests` 安全处理布尔 `limit`。
- **HTML 属性双语与工具加固（R5）**：`web/js/i18n.js` 补齐 18 条 `placeholder`/`title`/`aria-label` 英文翻译（含多行占位符逐行覆盖，996 条整句 + 194 条规则，零重复）并重建纯 LF `admin.html`；`tools/build_admin.py` 拒绝符号链接与缺失分片；`tools/prune_ghcr_versions.py` 加固 `parse_time`、修复 SemVer 标签按语义版本升序排序并钳制非负宽限期。

### v1.21.2 三轮全站深度体检与缺陷修复（引擎 SSRF/Cookie、存储数值防护、URL 解析与弹窗双语）
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.21.2`（同步 `v1.21.2`、`latest`）
- **引擎、Cookie 与下载（R1）**：`_open_public_ref_image` 拒绝控制字符、空白、内嵌凭据、畸形 IPv6 与非法端口；`_harvest_response_cookies` 回退 CookieJar 路径正确处理空值、过期、`NaN`/`Inf` 与布尔 `expires`；`_download_fallback` 忽略子目录与符号链接。
- **存储布尔与异常数值防护（R2）**：`store.py` 在 `update_api_key`、`topup_api_key_credits`、`save_maintenance`（含 `credit_weights`）、`list_tasks` 与 `clear_tasks` 中拦截布尔值与非法/溢出数值，避免 `True -> 1` 静默篡改或 500 崩溃。
- **后端 URL 校验与弹窗英文翻译（R3）**：`app.py` 加固 `_safe_canvas_url`（控制字符/空白/凭据/端口/畸形 URL），`_s3_validate_endpoint` 与 `_validate_webhook_url` 遇到畸形 IPv6 URL 返回 `400` 而非 `500`，`_disable_expired_accounts_sync` 与 `admin_logs` 拦截布尔/非法值；`web/js/i18n.js` 补齐 15 条整句与 11 条模板 `confirm`/`prompt` 弹窗英文翻译（978 条整句 + 194 条规则，零重复），重新构建纯 LF `admin.html`。

### v1.21.1 五轮全站深度体检与缺陷修复（网页登录导入、代理中继、存储配置、安全管理台、前端与工具链）
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.21.1`（同步 `v1.21.1`、`latest`）
- **网页登录导入、代理与媒体（R1）**：修复 `login_import.py` 校验期间取消仍会入库、CDP 意外断连卡在 `ready`、`refresh_frame` 受 0.8s 防抖限制、新标签抢占未立即唤醒旧连接及默认 TTL 未透传的问题；修复 `proxy.py` 明文 HTTP `POST`/`PUT` 响应头重写前同步阻塞导致的死锁（移入 `selectors` 双向循环并发转发并保留 `Connection: close`）；`thumbnails.py` 拒绝布尔型参数并增加 Windows 原子替换重试。
- **配置、存储与计时（R2）**：`config.py` 支持 `.env` 中 `export KEY=VAL` 前缀并收口 `login_import_max_sessions` / `login_import_ttl` 边界；`store.py` 在备份恢复中原子拒绝非对象 `proxies.proxy` 并自动去除 `api_keys.key` 首尾空白，`record_usage_event` 防范非有限延迟并限制 `by_key`/`by_account` 基数（500），`get_analytics`/`get_daily_for_key` 与节点权重统一安全解析；`generation_timing.py` 限制 `last_error` 最大 500 字符。
- **核心接口、WebSocket 与管理安全（R3–R4）**：`app.py` 接入 `CFG` 登录导入参数、拒绝已禁用代理（400）、修复 `login_import_ws` 事件丢失唤醒竞态（`ev.clear()` 前置）、旧标签页被抢占时主动返回 WS `4409` 并阻止双端重连乒乓、`_ws_origin_allowed` 归一化默认端口（`:80`/`:443`）；登录页修复乱序帧覆盖、中文输入法组合键误发与 macOS `Cmd+V`；`/v1/videos/{task_id}/content` 补齐 `X-Content-Type-Options: nosniff`；加固 `_safe_external_media_url`（拦截控制字符、空白与内嵌凭据）；媒体 ZIP 临时文件迁入 `data/downloads`（兼容缺失回退）、外链经校验并强制 `no-store`/`nosniff`；分享链接严格校验布尔 `download`；诊断快照补充 `cancelled` 与活跃登录会话统计；扩展打包与列表跳过符号链接。
- **前端、英文翻译与命令行工具（R5）**：`weblogin.js` 在 `401/403/404/410` 或连续失败后自动停止轮询、取消按钮防重入并补齐英文徽章；`i18n.js` 补齐 42 条整句与 26 条错误前缀英文翻译（覆盖全站 `toast(...)` 文案，共 963 条整句 + 183 条规则，零重复）；`get_muse_cookie.py` 与 `mailtm_otp.py` 轮询超时统一改为单调时钟 `time.monotonic()`；重新构建纯 LF `admin.html`。

### v1.21.0 方式四：网页直接登录导入（零插件隔离 Chromium 实时画面）
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.21.0`（同步 `v1.21.0`、`latest`）
- **核心能力**：管理台「获取 Cookie」新增 **方式四：网页直接登录导入**。点击生成临时导入链接并在独立 `BrowserContext` 实时画面中登录 `muse.ai` 后，服务端自动抓取完整 `httpOnly` Cookie（含 `__Host-hatch_one_tap` 免密续签令牌）、校验会话并自动入库，完成后立即销毁临时会话。
- **架构与交互**：新增 `login_import.py`，复用现有 Chromium + CDP Screencast 与原生 FastAPI WebSocket（零新增依赖），支持独立代理/账号分组绑定、快捷文本/粘贴输入栏、鼠标/键盘/触控转发、401 自动重试与待分配工作区自动入库；补齐 `MUSE2API_LOGIN_IMPORT_MAX_SESSIONS`（1–4，默认 2）与 `MUSE2API_LOGIN_IMPORT_TTL`（60–900 秒，默认 300）配置。
- **安全加固**：`POST /admin/login-sessions` 与 `DELETE /admin/login-sessions/{sid}` 仅限管理员主密钥调用；`/login-import/{token}` 零内联 `onclick=`、`Cache-Control: no-store`、`X-Frame-Options: DENY`；`/ws/login-import/{token}` 强制同源 `Origin` 与 IP 访问限制，日志自动脱敏临时令牌，接口与 WebSocket 均不回传明文 Cookie。

### v1.20.1 五轮全站深度体检与缺陷修复（引擎、存储、核心接口、安全管理台、前端工具与部署）
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.20.1`（同步 `v1.20.1`、`latest`）
- **引擎、CDP、代理与媒体（R1）**：CDP 异常路径主动释放连接并保持 `Session` 回环安全关闭；代理中继与 SOCKS5 握手补齐 15 秒累计超时、控制字符拒绝、`CONNECT` 校验、hop-by-hop 头部剥离与 `Connection: close`；`engine.py` 递归校验公网 IP（兼容 IPv4 映射 IPv6）、统一单调时钟、UTC Cookie 过期解析、HTTP 响应安全关闭与图像魔数校验；`thumbnails.py` 临时文件使用 `.tmp-` 前缀并增强 `ffprobe` 容错。
- **存储、配置与计时（R2）**：`config.py` 空环境变量回退默认值、限制端口与缓存 TTL 范围，并支持 UTF-8 BOM / GB18030 `.env`；`generation_timing.py` 拦截布尔型配置、Clamp 非法数值并加锁防止终态任务回退；`store.py` 拦截非有限 JSON、补齐多处深拷贝隔离、备份原子预校验与 `replace` 清空空配置、修复闰日重置与分析模型基数上限、增加任务原子状态更新与积分退回防重。
- **核心 `/v1/*` API、管理台与安全（R3–R4）**：流式对话/Responses/Messages 改为异步流与 `ExitStack` 预占额度；修复任务取消与后台线程间的状态竞态及节点回退空响应判定；子密钥创建/编辑禁止与观察者密钥冲突并统一常量时间比对；分享令牌升级为 v2 流加密并兼容旧版；`/metrics` 即使公开也执行 IP 访问控制并聚合清洗后冲突标签；补齐回调重放、S3/Webhook SSRF 与错误脱敏、批量代理预校验、SemVer 预发布排序及暂存目录防符号链接升级。
- **前端、门户、扩展、工具链与部署（R5）**：`/portal` 增加 `_qSeq` 防乱序、按钮防重入、标题联动与 IndexedDB `onabort` 兜底；管理台 URL `?key` 优先、完善登出重置与 `_sessionGen` 守卫、SSE 支持 CRLF 分帧并释放响应体；`i18n.js` 清理 13 个重复词条与 3 条死规则并补齐英文翻译；补齐浅色主题变量与响应式栅格；修复扩展/油猴 `normBase`、工具脚本安全解析与重试、Nginx `Connection` map、Windows 脚本脱敏输出、Compose 健康检查绕过代理与 GHCR 工作流超时关闭。

### v1.20.0 六轮全站深度体检、持久化幂等、批量 v2/MCP v2.5、自动巡检修复、门户 v3 与 Node 24 CI
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.20.0`（同步 `v1.20.0`、`latest`）
- **安全、幂等与 CI 加固（R1–R2）**：视频任务 `Idempotency-Key` 持久化（防重启重复、不同参数 `409 Conflict`、取消/失败后可重提）；`_s3_validate_endpoint` 拦截控制字符/空白/内嵌凭据，`_s3_sigv4_put` 强制 `fail_on_dns=True` 并关闭连接；媒体删除接口显式拦截符号链接；画布静态文件补齐 `nosniff`；`BatchTaskItem` 拒绝布尔型数值；`POST /v1/batch/tasks` 支持 `Idempotency-Key` 与 `409`、新增 `GET /v1/batch/tasks`、`GET /admin/batches` 与 MCP v2.5 工具 `muse_list_batches`（共 13 个工具）；单任务回调支持瞬时故障重试、HMAC-SHA256 签名与投递记录；GitHub Actions 全部升级至 Node 24 原生版本。
- **运维、门户 v3 与主题/UI（R3–R5）**：新增 `POST /admin/pool/advisor/auto-fix`（默认 `dry_run` 预览）与账号池「一键巡检修复」按钮；Prometheus `/metrics` v2 新增 `cancelled` 任务状态、巡检分、幂等缓存、对话缓存命中率与 Webhook 投递指标，`/admin/summary` 增加 `advisor` 摘要；`/portal` 升级至 v3（中英文切换、7 日 SVG 趋势、最近任务、费用预检、批次追踪、HTTP 剪贴板回退、`recommended_script` 保留与零内联 onclick）；补齐 `--surface-subtle*` 浅色主题变量与任务列表可点击 `batch_id` 徽章筛选。

### v1.19.0 六轮全站深度体检、安全/协议/引擎加固与批量/巡检/重放/模板包新功能
- **镜像标签**：`ghcr.io/hetun925/muse2api:1.19.0`（同步 `v1.19.0`、`latest`）
- **基线、跨平台与引擎加固（R1–R2）**：安装 `httpx2` 恢复 Starlette 1.10 测试基线，新增 `.gitattributes` 强制 LF 与 `build_admin.py --check` 字节级校验；清理 `tests/_browser_env.py` 死代码与过期 UI/签名断言；`engine.py` 对话流、查看器、关闭弹窗与下载回退超时循环全部改为 `time.monotonic()`；`/v1/media` 增加 `.xhtml` 强制下载与 `nosniff` + `sandbox` CSP；分享链接创建/访问统一拒绝符号链接；`/mcp` 严格拦截非对象/缺 `method`（`-32600`）与布尔型 `duration`/`at_sec`；`/v1/estimate` 补齐 `enabled_ok`/`expired`/`active_tasks`；联邦节点 URL 拦截控制字符/空白/内嵌凭据并处理非 JSON 200；`/admin/requests` 支持按 `request_id` 与 `method` 搜索；`store.import_backup` 硬化 `media_meta` 与 `templates` 校验。
- **新功能（R3–R4）**：统一异步任务 `Idempotency-Key` 去重与 `X-Idempotency-Replayed: true`（失败/取消后支持重提）；新增 `POST /v1/batch/tasks`（原子预检并发/队列/积分）、`GET /v1/batch/tasks/{batch_id}`、`POST /v1/batch/tasks/{batch_id}/cancel` 与 MCP v2.4 工具 `muse_batch_status`（共 12 个工具）；新增调用方隔离 `GET /v1/usage/history?days=N`；新增 `GET /admin/pool/advisor` 智能巡检建议卡片、`POST /admin/webhook/deliveries/{id}/replay`（脱敏快照与重放 SSRF 复检）及 `GET /admin/templates/export` / `POST /admin/templates/import` 模板包导入导出。
- **前端、i18n 与文档（R5）**：修复 `web/js/i18n.js` 中前置 `([✓✗] )(.*)` 通配符遮蔽 7 条 `✓` 翻译规则的缺陷并补齐 90+ 条英文文案；移除 `tasks.js` 动态内联 `copyText` onclick；登出重置 `_advisorInFlight`；同步 `tab-docs.html` 新接口文档并重新构建纯 LF `admin.html`。

### v1.18.2 收官三轮全站深度体检与安全/引擎/前端细节收口
- **安全与协议修复**：`_client_ip` / `_client_ip_from_scope` 优先按 `X-Forwarded-For` 右向左剥离信任代理（防 `CF-Connecting-IP` 伪造，若部署在 Cloudflare 后需将 Cloudflare 网段加入 `MUSE2API_TRUSTED_PROXIES`）；`_ip_in_networks` 同时兼容 IPv4 与 `::ffff:x.x.x.x` IPv6 网段；Webhook 3xx 重定向记为失败并保留 `events: []` 静音语义；`/v1/media/share` 拦截非 ASCII payload 返回 `403`；`/mcp` 无 `id` 通知返回 `202`、带 `id` 返回 JSON-RPC `-32601`；`_AUTH_FAIL_BUCKETS` / `_API_KEY_RPM_BUCKETS` 增加上限防内存增长；`_s3_sigv4_put` 规范化 `Host` 与默认端口并显式传递 `Host` 头，`/admin/storage/s3/test` 透传 `400`；GHCR 清理脚本与 CI 统一小写包名。
- **引擎与媒体处理**：`_generate_attached()` 下载回退增加字节级 MIME 嗅探、非图片/非视频拒绝与共享 `_VIDEO_EXTS`（兼容 `.avi/.flv/.3gp/.ts`）；`_pick_ext()` 仅匹配 URL path 扩展名（修复 `*.ts.net`/`.tsx`/`.ts.png` 误判）；`reset_thread()` 视频灯箱关闭后复核页面状态并在未关闭时强制导航；`_media_quota_exhausted()` 支持英文句号与中英文分句否定（含“暂未达到恢复时间”）；`chat_stream()` 与上传阶段共享总超时预算。
- **前端、主题与油猴脚本**：`testAllAccounts()` / `queryAllQuotas()` 及全站关键交互补齐 `_sessionGen` 中止与防重入守卫；`api()` 仅对 `GET /admin/status` 与 `GET /admin/accounts` 的 `403` 触发未登录（避免 viewer 误登出）；登出关闭所有 `<dialog>` 并重置 `_repoSeq`/`_repoInFlight`；补齐浅色主题 `--hover-bg` / `--zebra-bg`（消除全部硬编码白透明悬停）与截帧英文文案；油猴脚本补齐 `30s` 超时（含 `fetch` 回退 `AbortController`）、`responseText` 强转、剪贴板保护与 `_pushInFlight` 防重入。

### v1.18.1 三轮全站深度体检与积分/备份/流式/媒体/前端全面加固
- **积分计费与并发预占原子性**：全部非流式、流式、节点转发与提示词润色路径统一接入 `_reserve_credits()` / `_commit_reserved_credits()`（`_CREDITS_RESERVE_LOCK` 内原子校验并落账），消除高并发超额透支与失败/无号/畸形响应误扣费；批量生图/编辑按实际成功数 `len(results)` 计费且在 `b64_json` 文件校验读取成功后扣费。
- **备份原子性、存储与参数校验**：`import_config_backup` / `Store.import_backup` 预校验 `accounts[].proxy`、`api_keys` 数值/计数器/模型列表与 `webhook`（`replace` 模式不回退旧 `url`，`api_keys` 异常不部分覆盖 `accounts.json`，新账号补齐 `priority`/`preferred_kinds` 归一化）；补齐 `import math` 与 `bool`/`NaN`/`Infinity`/负数拦截；停机与升级重启前补调 `flush_api_keys`/`flush_analytics`；保留清理保护 S3 `external_url` 元数据；异步生图补传 `allow_delete_local` 与 `external_url`。
- **引擎、CDP、缩略图、工具链与 CI**：`_sniff_mime()` 补齐 AVI/FLV/MPEG-TS/Ogg-Theora 并增加 QuickTime atom 尺寸校验防文本误判；长视频（>180s）分镜拼图补齐 `trim=end_frame=1,setpts=PTS-STARTPTS`、每路独立 `-protocol_whitelist file -threads 1` 与 EOF 回退；`probe_video()` 补齐 `-f fmt`；被动 401 One-Tap 失效自动剔除死令牌；`cdp.py` 区分 `TimeoutError` 不误关连接；`tools/get_muse_cookie.py` 缓冲解析 WebSocket 帧并限制 64 MiB；`docker-ghcr.yml` 动态包名；油猴脚本拒绝空/纯空白核心 Cookie。
- **管理台会话隔离与只读观察者加固**：补齐所有异步加载器 `_sessionGen` 守卫与 `_statusSeq`/`_statusInFlightGen` 轮询去重；登出重置 `btnLoadMoreTasks.disabled` 与统计图表 DOM；`/admin/events` 遇 `401`/`403` 停止重连；`runChat` 退出自动 `reader.cancel()`；`openCanvasRoute`/`openCanvasFullscreen` 补齐会话守卫与模式判断；`toggleAcc()` 失败自动回滚开关；补全 `.admin-only` 与 `isViewer` 隐藏并保留只读查看投递历史。

### v1.18.0 两轮全站深度体检、视频分镜拼图、媒体查重清理、代理故障转移与临时签名分享
- **新增功能**：
  - **视频规格探测与分镜拼图**：新增 `GET /admin/media/{name}/probe`、`POST /admin/media/{name}/contact-sheet`、`POST /v1/videos/{task_id}/contact-sheet`（`fps`/`duration` `math.isfinite` 钳制，超 180s 长视频自动 `-ss` 分段跳帧）。
  - **媒体库查重与安全清理**：新增 `GET /admin/media/duplicates`、`POST /admin/media/duplicates/clean`（按 SHA-256 分组，仅扫描媒体扩展名，保护收藏与 `external_url` 元数据，`_STORAGE_CLEANUP_LOCK` 与删前复核防 TOCTOU）。
  - **代理连续失败自动禁用与故障转移**：新增 `proxy_auto_disable_threshold` 与 `fail_streak`（改配置/重新启用时自动重置），新增 `POST /admin/proxies/failover`（支持 `dry_run`、跳过繁忙账号、仅迁至 `ok is True` 健康代理并剔除同 `(server, username)` 避免自我迁移）。
  - **临时签名媒体分享链接**：新增 `POST /admin/media/{name}/share` 与 `GET /v1/media/share/{token}`（HMAC-SHA256、过期 `410`、篡改/非 ASCII `403`、`Cache-Control: private, no-store`、CSP sandbox 与 `.xhtml` 强制下载，统一复用 `_safe_external_media_url()`）。
- **安全、运行时与前端修复**：修复 `_chat_cache_key` 租户隔离与命中计费、`_authenticate_v1` 返回 `default_callback_url`、`X-Muse2api-Hop` 防节点转发环路、启用节点存在守卫与畸形 2xx 响应拒扣费、`_share_secret()` 二进制 `.strip()` 损坏与锁保护、`media_duplicates_clean` 未定义 `THUMBNAIL_DIR`、`_LOG_SECRET_RES` 脱敏补齐、`CDP` `RLock`、`extract_bytes()` 解码守卫、`prune_ghcr_versions.py` fail-closed 与 `Dockerfile` 环境变量展开；修复 `closeRowMenus` 事件参数卡死刷新、初始化及登录同步切换 `body.role-viewer`、补齐 `.admin-only` 与 `isViewer` 权限隐藏、`runImage()` `finally` `_sessionGen` 守卫、`media.js` 并发/断开 DOM/复制提示及英文 i18n。

### v1.17.0 两轮全站深度体检、异步任务 SSE、模板变量与 MCP v2.3、免打扰时段与可观测性 v2
- **新增功能**：
  - **异步任务实时进度 SSE**：新增 `GET /v1/videos/{task_id}/events` 与 `GET /v1/images/tasks/{task_id}/events`（独立订阅池防打满 `/admin/events`、防漏唤醒竞态、严格子密钥隔离、终态自动关闭）。
  - **提示词模板变量渲染与 MCP v2.3**：支持 `{{var}}` / `{{var|default}}` 占位符提取与渲染，新增 `POST /v1/templates/{tid}/render` 与 MCP 工具 `muse_render_template`（共 11 个工具），测试页选中带变量模板自动显示参数输入框。
  - **子密钥默认回调与 Webhook 免打扰**：子密钥新建/编辑/批量生成支持 SSRF 校验的 `default_callback_url`；Webhook 支持跨夜免打扰时段（`quiet_start`–`quiet_end`）及保留账号异常告警开关。
  - **可观测性 v2**：`analytics`、`GET /admin/summary` 与 Prometheus `/metrics` 新增 `P50 / P95 / P99` 延迟分位与失败原因分布（`muse2api_failures_by_reason_total`），管理台统计面板新增分位 KPI 与条形图。
- **安全与后端修复**：修复 `/admin/*` 与 `/metrics` 绕过全局 IP 黑白名单、S3 `bucket`/`region` SSRF 注入与 `public_url_base` 校验、已删除子密钥 fail-open、积分在校验/幂等/无号/冷却/流式响应前误扣、`_enhance_prompt_sync` 误传 `allowed_ids`、`POST /v1/videos/{id}/frame` 与 MCP `muse_extract_frame` 权限/配额绕过、PATCH payload 白名单、任务取消竞态、批删账号繁忙保护、非阻塞 S3 同步、SSE 槽位泄漏、`_git_auth` 线程安全与 `import_backup` 覆盖/空 Cookie/免打扰时间校验。
- **核心运行时与前端修复**：修复 `generate()`/`chat_stream()`/`ensure_page()` `CDPConnectionClosed` 资源泄漏与截止时间/取消传播、`CDP.js()` `undefined` 返回值、`HTTPProxyRelay.close()` 跨线程 fd 竞态、`thumbnails.py` 缺失源文件与缺失 `ffmpeg` 区分、Windows `os.replace` 重试、当日周额度重置误触 7 天冷却、`pick_account`/`get_account` 深拷贝与熔断器校验；修复启动 15 并发 401 误封 IP、登出轮询残留、viewer 只读隔离、浅色主题 `.spin`/按钮对比度、移动端表单溢出、80+ 英文文案、Windows `taskkill` 脚本及 Cookie 工具/扩展 `/v1`/`/admin` 后缀剥离。

### v1.16.0 三轮全站深度体检与安全/稳定性全面加固
- **安全、鉴权与并发隔离**：4 个 CSV 导出增加公式注入防护；`_parse_strict_int` 严格校验数值参数；`_check_task_key_access` 阻止子密钥越权访问缺少 `api_key_id` 的主任务；统一 `_check_apikey_queue_concurrency_locked` 锁序并修复 `create_image_task` 漏传 `principal` 及幂等重试误报 `429`；固定账号子密钥跳过联邦转发；`images_edits(async=True)` 仅扣 1 倍积分；`_safe_media_path` 拦截 Windows NTFS ADS（`:`）；Webhook/S3 SSRF 校验拦截 `100.100.100.200` / `169.254.169.254` / `fd00:ec2::254` / NAT64 与非法端口（统一返回 `400`），投递日志剥离 URL `user:pass@` 凭据。
- **引擎、CDP、代理与工具链**：`chat_stream` 将 `CDPConnectionClosed` 关页转译为 `MuseGenerationError`（避免非流式对话返回 `500`）；One-Tap 续签后 `/api/session` 网络抖动不再被吞成 `401` `MuseAuthError`；修复多句额度耗尽误判、短气泡流式漏字、`_clear_attachments` 调用错误、过期 Cookie 删除、MIME 嗅探拦截伪装 `#EXTM3U`/HTML/SVG/XML、代理隧道半关闭与尾帧抽帧冲突；缺失 `ffmpeg` 正确返回 `503`，缺失文件返回 `404`。
- **管理台、无限画布、浅色主题与扩展**：消除 5 处内联 `onclick` XSS 风险，修复 `openAccHealth` 重复解码；`currentRole` 从 `muse2api_role` 初始化避免 `viewer` 刷新竞态写入只读密钥；`resetSessionState()` 与失败分支彻底清理 Webhook/S3 表单、`_selectedMedia`、片段/批量框与 Canvas IDB；无鉴权模式自动启动 SSE；`canvas.js` 补齐 `tx.onabort` 与统一超时；修复浅色主题低对比度按钮/菜单/代码块样式，并对齐扩展 401/403 多语言提示。

### v1.15.0 S3 兼容打包下载、Webhook 重试与新渠道、全量任务导出、会话去重与文档补全
- **缺陷修复**：修复 `POST /admin/media/download-zip` 混合勾选 S3 已卸载外链文件时 404 中断（自动写入 `s3_links.txt` 并返回 `X-Muse2api-S3-Skipped` 计数，纯 S3 返回 400）；`_emit_webhook` 后台推送遇瞬态 502 自动延迟 `1.5s` 重试一次。
- **Webhook 与任务导出**：新增企业微信（`wecom`）、钉钉（`dingtalk`）与 Discord（`discord`）机器人通知格式，新增 `POST /admin/webhook/deliveries/clear`；新增服务端全量任务导出接口 `GET /admin/tasks/export?format=csv|json` 及任务页「导出 CSV」按钮。
- **会话去重与文档同步**：新增 `POST /admin/accounts/deduplicate`（支持 `disable`/`delete` 模式）及账号池「重复会话去重」按钮，全站体检 `hygiene` 新增重复 `hatch_sess` 告警；管理台「接入文档」补齐预检、模板、润色、抽帧、取消/删除、MCP v2.2 与监控快照说明。

### v1.14.0 备份合并崩溃修复、多图计费修正、S3 媒体目录、任务删除/取消与综合运营快照
- **关键缺陷修复**：修复 `import_backup(mode="merge")` 合并联邦节点时 `KeyError: 'nodes'` 崩溃；修正 `/v1/images/generations` 与 `/v1/images/edits` 同步多图请求的积分倍增计费（异步单图保持 1 倍）；媒体库补齐 S3 `delete_local` 外链展示与 `S3` 标识并支持直接清理元数据；存储清理新增孤立 `media_meta` 自动回收（保留 S3 外链记录）。
- **任务生命周期与 MCP v2.2**：新增 `POST /v1/images/tasks/{task_id}/cancel`、`DELETE /v1/videos/{task_id}` 与 `DELETE /v1/images/tasks/{task_id}`（严格子密钥隔离，运行中拒绝删除返回 409）；`GET /mcp` 与 `POST /mcp` 扩展至 10 个工具（新增 `muse_cancel_task`）。
- **运营总览与批量治理**：新增只读综合快照 `GET /admin/summary` 与 `GET /readyz?detail=1`；新增 `POST /admin/accounts/delete-disabled` 及账号池「清理已禁用」按钮；设置页子密钥表新增多选框与批量启用/禁用/重置/删除工具栏。

### v1.13.0 深度审计修复、公开视频抽帧 API、批量重试、子密钥充值与集群测速
- **6 项缺陷修复**：S3 启用 `delete_local` 后 `/v1/media/{name}` 与 `/v1/videos/{task_id}/content` 安全 302 跳转外链并防自跳转回环；`/v1/media/{name}` 与 `/thumbnail` 补齐 `HEAD` 支持；`MUSE2API_VIEWER_KEY` 放行 `/admin/update/check` 与 `/admin/repo/status` 只读检查；统一 `/v1/videos/{task_id}/content` 子密钥归属校验；`/v1/estimate` 补全模型、端点及日/月/总配额预检并返回 `reason`；任务重试保留 `n`、`enhance_prompt`、`callback_url` 与 `api_key_id`。
- **视频抽帧与 MCP v2.1**：新增公开接口 `POST /v1/videos/{task_id}/frame`；`GET /mcp` 与 `POST /mcp` 扩展至 9 个工具（新增 `muse_extract_frame`），支持智能体直接抽取尾帧串联续拍。
- **运营与集群增强**：新增 `POST /admin/tasks/retry-failed` 批量重试失败任务、`POST /admin/apikeys/{kid}/topup` 子密钥积分充值与延期、`POST /admin/apikeys/batch-action` 批量启停删与重置、`POST /admin/nodes/test-all` 联邦节点并发测速、`GET /admin/self-check` 第 9 项「密钥与缓存卫生」体检及测试页容量预检按钮；`deploy/nginx.example.conf` 补充 `MUSE2API_TRUST_PROXY`、SSE/MCP 与画布 `/config.js` 示例配置。

### v1.12.0 深度审计修复、MCP v2（8 工具）、全站体检评分、S3 补传与分析导出
- **6 项缺陷修复**：修复 `import_backup(merge)` 丢失账号 `priority`/`preferred_kinds` 与子密钥 `credit_limit`；`/v1/images/edits` 补齐 `enhance_prompt`、`callback_url` 与联邦节点溢出转发；任务重试保留 `callback_url`；超期媒体清理同步移除过期 `media_meta`；门户跳转画布等待 IndexedDB 写入完成；管理台切换/清除/轮换密钥时通过 `stopAdminEventStream()` 安全重连 SSE。
- **MCP v2 与运维增强**：新增 `GET /mcp` 发现接口，扩展 `POST /mcp` 至 8 个工具（新增 `muse_enhance_prompt`、`muse_list_templates`、`muse_estimate`、`muse_list_tasks`）；新增 `GET /admin/self-check` 八维实时体检与管理台评分面板；新增 `POST /admin/storage/s3/sync-all` 存量媒体补传、`POST /admin/accounts/groups-batch` 批量分组、`GET /admin/analytics/export?format=csv|json` 统计报表导出及媒体预览「存为模板」。

### v1.11.0 修复内置画布 iframe 拦截、全链路追踪、实时 SSE、Webhook 历史与预检 API
- **关键修复**：修复内置无限画布 iframe 被 `X-Frame-Options: DENY` 拦截的问题（`/canvas`、`/create`、`/prompts`、`/assets`、`/extensions/*` 改为 `SAMEORIGIN` + `frame-ancestors 'self'`，其余页面维持 `DENY`）；Request Inspector 支持可信反代真实 IP 与 `X-Request-Id` 关联；`/v1/messages` 补齐可选 LRU 缓存与联邦节点溢出转发；普通媒体文件返回 `Cache-Control: public, max-age=604800`。
- **可观测与实时性**：管理台正式连接 `GET /admin/events` SSE（顶部徽章切换「实时连接」，任务/账号/审计变更即时刷新）；新增 Webhook 投递历史（`GET /admin/webhook/deliveries`，脱敏域名与耗时）；诊断快照支持 `GET /admin/diagnostics?download=1` 下载。
- **预检与导出**：新增免配额费用与容量预检接口 `POST /v1/estimate`；新增脱敏子密钥报表导出 `GET /admin/apikeys/export?format=csv|json`；提示词模板管理表新增「试用」与「编辑」按钮。

### v1.10.0 全站审计修复、画布素材同步、门户 v2、批量子密钥、SSE 与模板管理
- **审计修复**：修复 `/portal` 错误 `openai-chat` 脚本 ID（改为 `openai-text` / `openai-multimodal-video`）；补齐 4 个只读管理 `GET` 接口对 `MUSE2API_VIEWER_KEY` 的放行；主密钥轮换/自定义自动同步画布桥接；`loadApiKeys()` 联动刷新画布密钥下拉框；内置画布默认优先选中 `muse-image-2.0` 与 `muse-video-2.0`。
- **联动与生态**：媒体库新增单条/批量「发到画布」（直写 `infinite-canvas-v1` IndexedDB 素材库）；`/v1/models` 透出 `recommended_script`；`/portal` 新增积分单价展示、一键以该密钥打开无限画布与 `curl` 验证命令。
- **接口与运维**：新增调用方隔离的 `GET /v1/videos` 与 `GET /v1/images/tasks`；`/v1/responses` 补齐可选 LRU 缓存与联邦节点溢出转发；新增 `POST /admin/apikeys/batch` 批量生成子密钥、`POST /admin/accounts/recover-errors` 异常账号恢复探测、`GET /admin/events` SSE 实时事件流与设置页提示词模板库管理面板。

### v1.9.0 里程碑版本：内置完整版无限画布（infinite-canvas）同源工作台与多模态兼容修复
- **内置无限画布**：Docker 镜像（`ghcr.io/hetun925/muse2api:1.9.0`）通过多阶段构建直接内置 `ghcr.io/hetun925/infinite-canvas:v1.1.2` 静态前端产物至 `/app/canvas`；源码部署自动探测 `./canvas` 或 `../infinite-canvas/apps/web/dist`，亦支持 `MUSE2API_CANVAS_DIR` / `MUSE2API_CANVAS_URL`。
- **一键自动同步与无缝体验**：管理台新增「无限画布」导航与顶部快捷按钮，支持选择主密钥或子密钥后一键同源写入浏览器 IndexedDB（`infinite-canvas-v1`）并加载 `/canvas`、`/create`、`/prompts`、`/assets` 及全屏模式（全屏模式左下角附带返回管理台按钮）；`/config.js` 不包含任何服务端密钥。
- **多模态兼容修复**：`_parse_video_request` 完整支持无限画布 `openai-multimodal-video` 协议（`first_frame` / `last_frame` / `video[]` / `audio[]`，自动去重 `images` 副本）；`build_image_prompt` 支持任意 `WxH` 像素尺寸自动映射至最接近标准画幅比例。

### v1.8.0 深度审计修复、模板库、缓存、标签治理、只读观察者与测试页多轮续拍
- **6 项深度审计与安全修复**：`POST /mcp` 生成工具强制执行子密钥 RPM/配额校验；备份导入补全 S3 `endpoint_url` 与联邦节点 `base_url` SSRF 校验；`external_url` 原子持久化至 `media_meta.json` 且取消收藏不丢失；修复 `b64_json` + S3 `delete_local=True` 的 404 问题；非流式 `/v1/chat/completions` 支持联邦节点溢出转发；multipart `POST /v1/videos` 补齐 `enhance_prompt` 与 `callback_url`。
- **提示词模板库与 LRU 缓存**：内置 6 套精选模板并支持自定义 CRUD（`GET /v1/templates`、`/admin/templates`、备份导入导出）；可选纯文本对话/润色 LRU 缓存（`MUSE2API_CHAT_CACHE_TTL` 或维护面板动态配置，响应头 `X-Muse2api-Cache: HIT/MISS`、`POST /admin/cache/clear` 与 Prometheus 指标）。
- **媒体治理、账号过期与额度预警**：媒体库支持标签筛选、标签胶囊与批量收藏/打标（`/admin/media/tags`、`/admin/media/favorite-batch`）；支持一键/保活自动禁用已过期账号（`POST /admin/accounts/disable-expired`）与脱敏报表导出（`GET /admin/accounts/export?format=csv|json`）；新增 `subkey_quota_low` 80%/100% 每日去重 Webhook 预警。
- **只读观察者、动态积分与体验升级**：新增 `MUSE2API_VIEWER_KEY` 只读管理密钥（修改与密钥查询返回 403）；`/v1/models` 动态透出 `credit_cost`；`/healthz?detail=1` 返回详细运行遥测；测试页新增多轮上下文对话与视频尾帧一键续拍快捷按钮。

### v1.7.0 里程碑版本：创作闭环、S3/R2 存储、多节点联邦、自助门户、积分计费与原生 MCP
- **创作闭环与生态**：视频首帧/尾帧/指定秒抽帧（`POST /admin/media/{name}/frame`）、媒体库一键送入测试页作参考图、AI 提示词润色（`POST /v1/prompts/enhance` & `enhance_prompt: true`）、独立子密钥自助查询门户（`GET /portal`）、原生轻量 MCP Server（`POST /mcp`）。
- **对象存储与集群扩展**：纯标准库 SigV4 同步至 S3 / Cloudflare R2 / MinIO（`GET/PUT /admin/storage/s3`、`POST /admin/storage/s3/test`）；多节点集群联邦转发（`/admin/nodes`）；加权积分制扣减（`credit_weights` + `credit_limit`）；单任务级回调 `callback_url`；失败/取消任务一键重试（`POST /admin/tasks/{tid}/retry`）。
- **运维与体验**：账号临期提前预警 Webhook（`account_expiring`）；账号健康详情弹窗（近 10 次明细）与调度优先级 `priority` / 偏好类型 `preferred_kinds`；脱敏 API 请求链路追踪（`GET /admin/requests`）；亮色/暗色主题切换与 `Ctrl+K` 快捷命令面板。

### v1.6.41 全站体检、安全加固、任务取消与体验完善
- **反向代理真实 IP 解析**：新增 `MUSE2API_TRUST_PROXY` 与 `MUSE2API_TRUSTED_PROXIES`，仅在直连来源属于可信代理网段时解析 `CF-Connecting-IP` / `X-Real-IP` / `X-Forwarded-For`（防伪造请求头绕过 IP 黑白名单与防爆破限流）。
- **备份导入安全加固**：导入前校验 Webhook URL（防 SSRF）、代理格式与子密钥 `allowed_ips` / `allowed_endpoints`；禁止脱敏备份（`include_secrets: false`）使用覆盖模式 `replace` 以防误清账号与密钥。
- **任务主动取消**：新增 `POST /admin/tasks/{tid}/cancel`（管理台任务列表「取消」按钮）与 `POST /v1/videos/{tid}/cancel`（带子密钥归属校验），支持协作终止排队/执行/双路并行任务且不计入失败或熔断。
- **媒体元数据持久化与参数容错**：同步生图接口与异步任务统一将提示词、模型、耗时持久化至 `media_meta.json`（取消收藏或清理任务后不丢失）；`VideoRequest` 的 `duration` / `seconds` 兼容 `"5s"` / `"6.0"` 等字符串。
- **维护与界面完善**：接入每日定时自动刷新额度开关（`daily_quota_refresh`）、账号池「熔断中」筛选、一键复制「无限画布 Video 2.0 自定义多素材脚本」、月配额一键重置，并补齐 v1.6.40–v1.6.41 全部新增文案的英文翻译。

### v1.6.40 全量功能增强与无限画布深度适配
- **无限画布（`hetun925/infinite-canvas`）无缝兼容**：`POST /v1/videos` 与 `/v1/videos/generations` 支持 `multipart/form-data`（`input_reference`）与 JSON（`ratio` / `resolution_name` / `reference_images`）并返回 `request_id`；`POST /v1/images/generations` 与 `/v1/images/edits` 支持 `n=1..4` 并发多图与 `size: "auto"`；内置一键生成多客户端配置弹窗（无限画布 / OpenAI Python & Node / Claude Code / LobeChat / cURL）。
- **精细化子密钥与 IP 访问控制**：新增全局 `MUSE2API_IP_ALLOWLIST` / `MUSE2API_IP_DENYLIST` 与子密钥 `allowed_ips`（CIDR）；子密钥新增并发上限 `max_concurrency`、月/总量限额与端点权限 `allowed_endpoints`，并新增自助查询端点 `GET /v1/usage` 与 `/v1/dashboard/billing/usage`。
- **高可用、代理池与运维监控**：新增账号健康分与智能熔断器（连续失败自动熔断冷却、择优调度）；新增代理池管理（批量导入、出口 IP 与延迟检测、批量/轮询分配）；新增零依赖 SVG 用量统计仪表盘（`GET /admin/analytics`）、Prometheus `/metrics` 端点、配置备份与合并/覆盖恢复、定时保活周期与每日日报 Webhook。
- **媒体库与测试页升级**：媒体库关联任务提示词/模型并支持搜索与收藏保护（防过期自动清理误删）；接口测试页新增多图并发/多行批量出图，以及视频编辑/续拍（`video_mode`）与视频/音频参考素材上传。

### v1.6.39 Webhook 通知、媒体库打包 ZIP、账号分组路由与测试页升级

- **Webhook 消息通知引擎**：新增 `GET/PUT /admin/webhook` 与 `POST /admin/webhook/test`，支持 **飞书群机器人**、**Telegram Bot**、**通用 JSON（可选 HMAC-SHA256 签名）**；订阅 `task_completed`、`task_failed`、`account_error` 事件，默认拦截内网/回环地址防 SSRF（可设 `MUSE2API_WEBHOOK_ALLOW_PRIVATE=1` 放开）。
- **媒体库批量打包下载 ZIP**：新增 `POST /admin/media/download-zip`（`ZIP_STORED` 零重压开销，最多 100 文件 / 512 MiB，自动清理临时文件）及媒体库多选 **打包下载 ZIP** 按钮。
- **账号分组与动态子密钥路由**：账号支持多分组标签（`groups`），账号池新增分组筛选与 **设置分组**；子 API Key 支持绑定 `allowed_groups` 实现按分组动态调度账号池。
- **接口测试页全面升级**：流式对话测试支持上传看图图片（最多 5 张多模态视觉输入）；对话/生图/生视频新增快捷预设与本地测试历史记录（支持一键回填与清空）。

### v1.6.38 实时脱敏运行日志、测试页参考图上传、审计筛选与账号备注/批量启用

- **实时脱敏运行日志**：系统设置页新增 **实时运行日志** 面板与 `GET /admin/logs` 接口（内存环形缓冲最近 300 条，自动脱敏 `m2a_*`、`Bearer`、`hatch_sess` / `hatch_vml` / `__Host-hatch_one_tap` 与代理账密，支持级别筛选、关键字搜索与一键复制）。
- **接口测试页升级**：在线生图与生视频测试新增 **参考图上传**（最多 10 张，支持图生图/编辑与图生视频）。
- **审计日志升级**：`GET /admin/audit` 新增 `category`（`security` / `account` / `system`）与 `q` 筛选参数；前端审计面板新增分类下拉框、彩色徽章与 **导出 JSON** 按钮。
- **账号池效率升级**：`PATCH /admin/accounts/{aid}` 支持更新 `note` 备注字段（行内 `···` 菜单新增 **编辑备注**）；新增 `POST /admin/accounts/enable-all` 接口与 **启用全部** 按钮（仅启用含 Cookie 的禁用账号）。

### v1.6.37 存储清理预览与媒体库稳定性

- 系统设置 → **预览存储清理**：确认前显示候选数量，默认只清理超期临时下载和孤立缩略图。勾选 **同时清理超期媒体原件** 才应用服务器保留天数；已有后台自动保留策略不变。
- 管理 API：`GET /admin/storage/cleanup/preview` 只读预览。可传 `?include_media=true` 纳入超期原件；旧的 `POST /admin/storage/cleanup` 保持兼容，如需仅清缓存请传 `?include_media=false`。
- 活跃浏览器下载目录不参与回收，删除失败时单独计数。媒体文件在扫描期间消失不再导致整个媒体列表失败。

### v1.6.36 任务历史拓展与误删保护

- 任务页默认加载最近 200 条，可点 **加载更早记录** 逐步扩大到 5000 条；搜索和 JSON 导出以已加载范围为准。
- 运行中的任务记录不允许删除。调用清理接口时显式传 `{"keep":0}` 清理已结束记录，或传 `{"only_failed":true}` 仅清理失败记录；无效或缺失参数返回 400。
- 修复无全局截止时间时的结果下载回退异常，已超时的任务不再触发回退下载。

### v1.6.35 第十轮全站安全加固、防爆破限流与操作审计日志

- **安全加固**：
  - 全局安全响应头中间件：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: DENY`、`Permissions-Policy: camera=(), microphone=(), geolocation=()`，`/admin/*` 附加 `Cache-Control: no-store`。
  - 媒体文件隔离：`/v1/media/*` 附加 `Content-Security-Policy: default-src 'none'; sandbox`，`.svg/.html/.htm/.xml` 强制以 `application/octet-stream` 附件下载。
  - `store.py` 在 POSIX 系统落盘 JSON 时强制 `chmod 0600`，保护 `accounts.json` 与 `api_keys.json`。
- **防爆破与审计日志**：
  - 新增 `MUSE2API_AUTH_FAIL_LIMIT`（默认 `30` 次/分钟/IP，`0` 关闭），超限返回 `429` + `Retry-After` 并记录审计事件。
  - 新增脱敏审计日志接口 `GET /admin/audit`（内存环形缓冲最近 200 条）与系统设置页 **安全与操作审计日志** 面板。

### v1.6.34 第九轮全站体检、CDP/代理加固、密钥轮换与异常账号一键禁用

- **底层修复与加固**：
  - `CDP.send()` 捕获 `WebSocketConnectionClosedException` 与 `(ConnectionError, OSError)` 统一转换为 `CDPConnectionClosed`。
  - `HTTPProxyRelay` 启用 `allow_reuse_address = True`，代理账密编码由 `latin-1` 改为 `utf-8`，避免非拉丁字符报 `UnicodeEncodeError`。
  - `/v1/responses` 与 `/v1/messages` 调整为在下载参考图片前优先校验子 API Key 模型权限（无权限直接返回 `403`）。
- **新增管理功能**：
  - 新增 `POST /admin/apikeys/{kid}/rotate` 及子密钥列表 **轮换** 按钮（原地更换 `m2a_` 密钥，保留原有模型/账号范围与配额，并尝试自动复制到剪贴板）。
  - 新增 `POST /admin/accounts/disable-error` 及账号池 **禁用异常** 按钮（自动跳过繁忙账号）。

### v1.6.33 修复远端版本读取失败并默认开启 Docker 一键在线升级

- **远端版本与下载回退**：
  - `_check_update_sync()` 在 `raw.githubusercontent.com` 无法访问时自动回退到 GitHub Contents API（`api.github.com/repos/.../contents/version.json`，同时兼容 raw JSON 与 base64 返回）。
  - `_upgrade_from_github_sync()` 在 `git` 与 `codeload.github.com` 失败时自动回退 GitHub API tarball 下载。
- **开启 Docker 一键在线升级**：
  - `docker-compose.yml` 默认将 `MUSE2API_MANAGED_DEPLOYMENT` 设为 `0`，管理台「一键从 GitHub 在线更新并重启」可直接点击使用（如需锁定纯镜像更新可设为 `1`）。
  - 在线热升级后同时写入容器内 `.installed_sha` 并优先于 `MUSE2API_BUILD_SHA` 读取，容器重建后自动回到新镜像版本。
  - 修复前端更新横幅在远端 `version.json` 读取失败时误将本地版本显示为远端版本的问题。

### v1.6.32 第八轮深度体检、诊断快照、任务详情/导出与批量测试

- **后端加固与修复**：
  - `config.py` 新增 `_env_int()` 安全整型解析，所有整型环境变量留空或非法值自动回退默认值并钳制下限，防止容器因 `.env` 误填崩溃。
  - `/v1/chat/completions` 调整为在下载参考图片前优先校验子 API Key 模型权限（无权限立即返回 `403`，避免无效外部下载）。
  - `_cleanup_storage_sync()` 自动回收孤立视频缩略图缓存并返回 `removed_thumbs`。
- **新功能**：
  - 新增脱敏系统诊断接口 `GET /admin/diagnostics` 及系统设置页 **复制诊断报告** 按钮（不含任何 Cookie/密钥）。
  - 任务记录新增 **详情** 弹窗（完整提示词/错误/耗时/来源密钥与一键复制）及 **导出 JSON** 按钮。
  - 账号池新增 **批量测试** 按钮，顺序检测所有启用账号有效性并汇报汇总结果。

### v1.6.31 第七轮全站体检、视频队列背压与效率/双语增强

- **后端加固**：
  - 视频任务提交（`POST /v1/videos` / `/v1/videos/generations`）新增 `VIDEO_TASK_LOCK` 与 `MAX_VIDEO_QUEUE = 16` 准入上限保护，队列满时返回 `429`，防止无界并发堆积。
  - 将冷却检查合并为单次线程安全的 `store.earliest_video_cooldown()` 调用，消除无锁读取 `store.accounts` 的竞态。
- **管理台效率与双语完善**：
  - 媒体库卡片新增一键 **复制链接** 按钮（自动拼接完整绝对 URL）。
  - 任务记录新增 **复用** 按钮，一键将提示词填入接口测试页并跳转。
  - 补齐近期所有新增 UI 文案的完整英文 `i18n.js` 词典。

### v1.6.30 第六轮全站体检、子密钥配额重置与批量查额度

- **体检修复**：
  - 修复 `_safe_media_path()` 误拦中间包含双点的合法文件名（如 `clip..final.mp4`），与 `thumbnails.py` 行为保持一致，同时严格拦截 `..`、`/`、`\`、隐藏文件及符号链接穿越。
  - 修复 `clearCooldown(aid)` 缺少 `encodeURIComponent` 的细节；账号池 8s 自动刷新若检测到行内更多操作菜单展开则延后重绘，防止菜单闪关。
- **新功能**：
  - 新增 `POST /admin/apikeys/{kid}/reset-usage` 接口及子 API Key 列表 **重置配额** 按钮，可一键清零当日调用计数并清空 RPM 滑动窗口。
  - 账号池新增 **批量查额度** 按钮，按顺序刷新全部启用账号额度并展示进度与成败汇总。

### v1.6.29 补齐全部 5 个模型能力发现元数据与界面/文档同步

- `GET /v1/models` 与 `GET /v1/models/{model_id}` 按序返回全部 5 个模型：`muse-spark`、`muse-image`、`muse-image-2.0`、`muse-video`、`muse-video-2.0`。
- 全部 5 个模型统一补齐标准化元数据：`input_modalities`、`output_modalities`、`default_endpoint`、`max_reference_images` 与视频 `supported_durations`（`[4, 5, 8, 10, 15, 20, 30]`），配合 `https://muse.925810.xyz/v1` + `API Key` 可直接接入无限画布自动识别模型名称与对应功能。
- 同步更新系统设置页提示、英文 `i18n.js`、内置「接入文档」页签（补齐 `muse-image-2.0` 的 `POST /v1/images/tasks`）与 README 端点总览。

### v1.6.28 第五轮全站体检、只读配额修复与媒体/测试体验升级

- **核心修复**：
  - 拆分只读鉴权 `api_auth_readonly`，`/v1/models`、`GET /v1/models/{id}`、`GET /v1/images/tasks/{id}`、`GET /v1/videos/{id}` 与 `GET/HEAD /v1/videos/{id}/content` 不再误扣子 API Key 的 RPM/每日配额或虚增调用计数，轮询任务状态不会再触发 `429`。
  - `Store.clear_tasks(keep=0)` 清空任务记录时自动保留排队中（`queued`）和处理中（`processing`）的活跃任务，防止中断运行中任务轮询。
- **管理台体验升级**：
  - 媒体库新增文件名实时搜索与图片大图灯箱预览（复用 `#mediaDialog`）。
  - 接口测试页新增测试 API Key 下拉切换（可切换为子密钥直接验证模型/账号范围与配额）、`muse-image-2.0` / `muse-video-2.0` 模型切换与完整画幅选项（含图片 `3:2` / `2:3` 与视频 `4:3` / `3:4` / `21:9`）。
  - 任务搜索支持按账号备注与子 API Key 名称匹配；子密钥过期日期改为按本地时区格式化显示。

### v1.6.27 第四轮全站体检、任务/存储清理与文档更新

- **新功能与体验完善**：
  - 任务记录新增 **清理失败记录** 按钮与 `POST /admin/tasks/clear` 的 `only_failed: true` 参数（保留排队/处理中/已完成记录），并在任务行展示来源子 API Key 徽章。
  - 系统设置页运行状态概览卡片新增 **清理临时缓存** 按钮与 `POST /admin/storage/cleanup` 接口。
- **体检修复与文档同步**：
  - `docker-compose.yml` 补齐 `MUSE2API_MAX_TASKS` 透传（同步纳入部署一致性测试）。
  - `DELETE /admin/accounts/{aid}` 拦截正在执行任务的账号（返回 `409`）并清理 `_last_http_renew` 缓存。
  - 全面更新内置「接入文档」页签，补齐 5 个模型、`/v1/models` 能力发现、多密钥与清理管理接口。

### v1.6.26 子密钥限流/配额/过期控制与第三轮全站体检

- **多 API Key 限流、配额与实时测试**：
  - 子密钥新增 `rpm_limit`（每分钟滑动窗口限流，超限返回 `429` + `Retry-After`）、`daily_limit`（每日调用上限，跨天自动重置）与 `expires_at`（支持 Unix 秒时间戳或 `YYYY-MM-DD`，过期返回 `403`）。
  - 管理台子密钥列表新增一键 **测试**（真实用该子密钥调用 `/v1/models` 校验模型清单与配额）与 **配置** 复制（`BASE_URL` + `API_KEY`）。
- **任务自动清理与多租户安全加固**：
  - 新增 `MUSE2API_MAX_TASKS`（默认 `2000`，`0` 为不限），创建新任务时自动清理最早的已完结记录（保留全部排队/运行中任务）。
  - 异步生图 `Idempotency-Key` 改为按 API Key 隔离防跨密钥碰撞；`/admin/status` 的 `active_tasks` 改为精确全量统计；编辑子密钥时保留已删除绑定账号复选框防止静默放宽权限；修复 `loadPool()` 与 `loadApiKeys()` 首次渲染竞态。

### v1.6.25 丰富模型能力元数据与多 API Key 权限管理

- **模型发现与能力元数据（适配无限画布等下游）**：
  - 增强 `GET /v1/models` 并新增 `GET /v1/models/{model_id}`，每个模型返回 `name`、`type`（`chat`/`image`/`video`）、`capabilities`、`endpoints`、`supports_streaming`、`supports_reference_media`、`supported_aspect_ratios`、`min_duration`/`max_duration`、`max_reference_images` 等完整元数据，且按当前 API Key 权限自动过滤。
- **自定义与多 API Key 体系**：
  - 支持自定义管理员主密钥（`PUT /admin/apikey`）。
  - 支持创建/编辑/启停/删除多个子 API Key（`GET`/`POST`/`PATCH`/`DELETE /admin/apikeys`），可自定义密钥字符串或自动生成 `m2a_...`，并独立绑定 **允许调用的模型** 与 **绑定使用的账号**；全部 `/v1/*` 接口及任务查询均强制执行权限隔离，子密钥不可访问 `/admin/*` 管理接口（返回 403）。
  - 系统设置页新增「自定义」主密钥按钮与「多 API Key 与权限管理」表格与弹窗编辑器，持久化存储在 `data/api_keys.json`（已加入 `.gitignore`）。

### v1.6.24 第二轮全站体检与功能完善

- **新功能与体验增强**：
  - 接口测试页新增 **在线流式对话测试**（`POST /v1/chat/completions`, `stream: true`），支持手动停止（`AbortController`）、实时显示首字延迟（TTFT）与总耗时。
  - 账号池新增 **搜索框**（按标签/ID/代理/备注过滤）、**状态筛选器**（全部/可用/异常/冷却中/已禁用）与 **一键解除全部冷却**（`POST /admin/accounts/clear-cooldowns`）。
  - 系统设置页新增 **运行状态概览** 卡片（实时显示服务版本、运行时长、并发槽位占用、活跃任务数与媒体磁盘占用）。
- **可靠性与安全加固**：修复 One-Tap 续签删除 Cookie 复活与畸形 `Max-Age`、媒体字节提取/下载未受任务 `deadline`/`stop_event` 约束、`wake_vm` 校验头未过滤临时鉴权 Cookie、`CDP.pump()` 并发锁、`http_json()` 状态码检查、存储清理跳过软链、`admin_repo_push` `.env` 异步落盘、前端统一 `safeUrl()` 与媒体库刷新误关播放弹窗、扩展密码框与局域网 `http://` 默认协议、Windows 脚本环境变量优先覆盖 `.env`、`mailtm_otp` 跳过 4 位年份误判、`thumbnails.py` 文件名双点兼容。

### v1.6.23 全站安全体检、稳定性修复与功能增强

- **新功能与体验增强**：
  - Anthropic `/v1/messages` 新增图片多模态输入（支持 `base64` 与 `url` image block）与 `timeout` 参数校验（1–1800 秒）。
  - 更新链路 `GITHUB_UPDATE_PROXY` 新增 `socks5://` / `socks5h://` 代理支持（复用内置 `request_proxy_context`）。
  - `GET /admin/tasks` 返回 `total` 与 `truncated` 字段，管理台在超过 200 条时显示 `已加载 / 总数` 提示。
  - 管理台后台轮询增加页面可见性（`document.hidden`）、鉴权状态与并发防重入保护；额度查询按钮在加载/失败后保留原始 SVG 图标。
- **全站安全与漏洞修复**：修复任务列表 DOM XSS、`.env` 换行注入与可重入 `RLock` 锁竞争、更新包解压大小写绕过与 50 MiB 流式上限、`/admin/update/check` 与 `/admin/repo/status` 未鉴权、multipart 分片大小与字段类型校验、视频下载路径穿越校验、Windows 启动脚本命令注入、GitHub Actions 表达式注入与 Token 命令行暴露、以及 `.gitignore` / `.dockerignore` 敏感路径规则。
- **引擎、代理、前端与工具加固**：修复 `GIT_ASKPASS` 包装脚本、账号导入直接绑定代理、对话流式失败自动切号、流式 tool-call 3 字符围栏等待、`/v1/messages` Anthropic 错误格式、`response.failed` 错误详情、`store` 原子 `fsync` 与闰日重置解析、`proxy.py` `DefaultSelector` 与空闲超时、`engine.py` 退出清理顺序 / Windows 进程树与 `msedge.exe` 残留回收 / 查看器关闭 / 非视频文件防落盘 / `Ctrl+Enter` 兜底 / 中文额度耗尽与地区拒绝匹配、油猴脚本域名精确匹配与 `Escape` 关闭、`get_muse_cookie.py` 随机临时目录、`mailtm_otp.py` `secrets` 密码与重试、`nginx.example.conf` 900s 超时。

### v1.6.22 全站体检与长视频生成增强

- **长视频中文语音分段强化**：优化超过 20 秒中文语音视频的 10–15 秒分段生成指令（逐段台词隔离、无台词静音镜头只保留环境音、尾帧衔接保持主体与声线一致、统一分辨率与音轨参数后用 FFmpeg 拼接、只交付完整成品不提前挂载半成品），并补齐边界回归用例。
- **修复 Windows 孤儿浏览器进程占用**：根 `chrome.exe` 因崩溃或 `Browser.close` 先退出时，仍按本实例 `profile_dir` 精确清理残留渲染/崩溃上报子进程，避免 Profile 锁与 `chromium.log` 被占用导致下次启动异常；同步修复浏览器测试辅助函数的进程树回收。
- **Compose 的 `.env` 真正生效**：并发数 `MUSE2API_CONCURRENCY`、公开地址 `MUSE2API_PUBLIC_BASE`、图像/视频/对话超时、安全开关（本地文件与私网参考图抓取、工具协议、usage 估算）、存储自动清理、是否保活禁用账号等变量现在都会透传进容器；端口映射支持 `${MUSE2API_PORT:-18610}:18610`，并内置容器 `/healthz` 健康检查。
- **版本回退一致性**：`version.json` 读取失败时，`app.version`、更新状态接口和管理页统一使用运行时版本兜底，不再回退显示陈旧的 `1.5.0`。
- **发布流程加固**：CI 在 `main` 分支推送时只更新 `latest` 与 `sha-<短哈希>` 标签，不再覆盖 `1.6.x` 固定版本标签；只有推送 `v*` Tag 或手动触发才发布版本镜像，避免固定拉取旧版本的部署被开发提交悄悄替换。新增 Tag 自动发布 GitHub Release（含更新说明与浏览器扩展 zip）的工作流，并校验 Tag 与 `version.json` 版本号一致。
- **文档校准**：修正 `MUSE2API_PUBLIC_BASE` 留空时媒体链接为相对路径的说明，补充 `MUSE2API_TOOL_PROTOCOL` 环境变量说明。

### v1.6.21 基线特性

- **多参考图与提示词增强**：原图提取严格限定在当前查看器弹窗内新加载的图片，避免多图编辑误取参考图；单图提示词含 `[图1]` / `@Image1` 时生成附件角色对照而不强绑首帧；生成指令减少出图/出片前的反复确认。
- **视频调度与额度冷却升级**：LRU 公平轮询与同出口避让、周额度 `weekly_reset` 冷却、地区限制自动冷却与改代理后解除、异代理故障转移、按视频时长分级超时。
- **引擎与媒体链路加固**：参考图 8 MiB 内联预算预压缩、附件拒收快速报错、生成中/完成状态气泡区分、CDP 断连立即报错与 socket 超时恢复、非视频任务访问视频接口返回 404。
- **安全与部署一致性**：修复管理页、扩展与油猴脚本的 XSS 风险；修复替换 Cookie 时继承旧过期时间的问题；加固队列配置损坏恢复、非阻塞锁参数、子进程退出清理和 Compose 托管部署参数。
- **配套工具版本**：Chrome / Edge 扩展 `1.0.4`（请手动替换并重新加载）、油猴脚本 `1.1.3`。

## 运行要求与架构

- **运行依赖**：Python 3.10+（Docker 镜像使用 Python 3.11）、Chromium / Chrome / Edge、FFmpeg（视频拼接与缩略图必需，生图预压缩也会用到）。
- **网络条件**：部署机器（或配置的账号代理出口）必须能够访问 `muse.ai`；拉取 GHCR 镜像与检查版本需要访问 GitHub / GHCR（可配置更新专用加速前缀或代理）。
- **资源建议**：单个 Chromium 实例多账号并发运行建议至少 2 vCPU / 4 GB 内存。小内存机器建议将 `MUSE2API_CONCURRENCY` 设为 `1` 或 `2` 并配置 Swap。

```text
客户端 / OpenAI SDK / 网关
          │  HTTP / SSE（Bearer Key 或 x-api-key）
          ▼
┌─────────────────────────── FastAPI (app.py) ───────────────────────────┐
│  /v1/chat/*  /v1/responses  /v1/messages  /v1/images/*  /v1/videos/*     │
│  鉴权与参数校验 · 账号池调度 · 冷却与重试 · 幂等队列 · 媒体存储与控制台   │
└───────────────┬─────────────────────────────────────┬──────────────────┘
                ▼                                     ▼
     Chromium CDP 引擎 (engine.py)              本地持久化 (store.py)
     独立 BrowserContext · 页面交互              data/accounts.json
     每账号独立代理 · One-Tap 续签               data/tasks.json
     原图提取 · 视频分片 FFmpeg 拼接             data/media · thumbnails
                │
                ▼
           muse.ai 网页服务
```

## 快速开始

### 方式一：Docker Compose + GHCR 镜像（推荐）

适用平台：Linux 服务器、飞牛 NAS（fnOS）、群晖/威联通（支持 Compose v2）、Docker Desktop。

默认镜像：`ghcr.io/hetun925/muse2api:1.25.0`

> **镜像可见性说明**：如果拉取时提示 `unauthorized` 或 `denied`，说明 GHCR 包当前为私有状态，需先在服务器执行 `docker login ghcr.io -u hetun925`，或在 GitHub 的 `Packages → muse2api → Package settings` 中将包可见性改为 Public。关联仓库的 CI 已配置 `GHCR_TOKEN`：推送到 `main` 会更新 `latest` 与 `sha-<短哈希>`，推送 `v*` 标签（或手动运行）才会发布对应的固定版本镜像并自动创建/更新 GitHub Release。
>
> **镜像自动保留最新 2 个版本**：每次镜像构建并推送成功后，工作流会自动运行 `tools/prune_ghcr_versions.py --keep-releases 2`，只保留最新两个正式版本（如 `1.6.27`、`1.6.26`）以及 `latest` 指向的镜像（连同它们引用的子层），自动清理其余旧版本标签、多余的 `sha-*` 标签（默认 60 分钟宽限期只保护未打标签的子层，防止并发构建被中断）。若工作流提示 `token lacks delete:packages`，请在仓库 `Settings → Secrets and variables → Actions` 中把 `GHCR_TOKEN` 换成具备 `write:packages` 和 `delete:packages` 权限的 PAT。

```bash
# 1. 克隆仓库
git clone https://github.com/hetun925/muse2api.git
cd muse2api

# 2. 准备环境变量文件
cp .env.example .env        # Windows CMD 使用: copy .env.example .env
```

编辑 `.env`，建议显式设置一个强随机管理密钥：

```dotenv
MUSE2API_KEY=m2a_请替换为你自己生成的随机字符串
```

如果 GHCR 包为私有，先在服务器登录（PAT 只需 `read:packages` 权限）：

```bash
docker login ghcr.io -u hetun925
# 按提示输入具有 read:packages 权限的 GitHub Personal Access Token
```

拉取镜像并启动：

```bash
docker compose pull
docker compose up -d
docker compose ps
docker compose logs -f muse2api
```

打开管理面板：

```text
http://<服务器IP>:18610/admin
```

在页面顶部的 **API Key** 输入框粘贴你的密钥并保存。建议不要通过 `http://.../admin?key=...` 长期收藏或分享链接，查询参数可能写入浏览器历史、Nginx 日志或容器访问日志。

#### 仓库自带 Compose 的默认行为

`docker-compose.yml` 已为本项目预设以下参数：

- 镜像：`${MUSE2API_IMAGE:-ghcr.io/hetun925/muse2api:1.25.0}`
- 版本检查仓库：`MUSE2API_REPOSITORY=${MUSE2API_REPOSITORY:-hetun925/muse2api}`
- 托管部署模式：`MUSE2API_MANAGED_DEPLOYMENT=${MUSE2API_MANAGED_DEPLOYMENT:-1}`（默认禁止管理页直接覆盖容器内源码）
- 数据挂载：`./data:/app/data` 与 `./data/profiles:/root/muse2api-profiles`
- 共享内存：`shm_size: 2gb`，降低 Chromium 多标签渲染因 `/dev/shm` 不足崩溃的概率
- 端口映射：宿主机 `${MUSE2API_PORT:-18610}` → 容器 `18610`
- 健康检查：内置 `GET /healthz` 容器健康检查

**Compose 的环境变量传递**：`.env.example` 中列出的常用运行变量均已通过 `environment:` 透传进容器（含 `${VAR:-默认值}` 回退）。修改 `.env` 后执行 `docker compose up -d --force-recreate` 即可生效。只有未在 Compose 中列出的变量才需要手动追加到 `environment:`，例如：

```yaml
    environment:
      - MUSE2API_CORS_ORIGINS=${MUSE2API_CORS_ORIGINS:-}
```

修改宿主机端口可直接在 `.env` 设置 `MUSE2API_PORT=8080`，或直接改 `ports` 左侧（如 `"8080:18610"`）；容器内部监听端口仍保持 `18610`。

#### 镜像更新与版本固定

```bash
docker compose pull
docker compose up -d --force-recreate
```

如需固定某个镜像版本，在 `.env` 中设置：

```dotenv
MUSE2API_IMAGE=ghcr.io/hetun925/muse2api:1.25.0
```

**不要**在 `docker compose down` 时加 `-v` 或手动删除 `./data`；备份时请完整备份整个 `./data` 目录（其中包含账号 Cookie、自动生成的 API Key、任务记录和生成的媒体）。

### 方式二：从源码构建 Docker 镜像

适合自行修改代码或在离线/内网环境构建：

1. 在 `.env` 中把镜像名改成本地标签：

   ```dotenv
   MUSE2API_IMAGE=muse2api:local
   ```

2. 构建并启动：

   ```bash
   docker compose build --build-arg BUILD_SHA=$(git rev-parse HEAD)
   docker compose up -d --force-recreate
   ```

如果构建机访问 Debian 官方源较慢，默认的 `Dockerfile` 已使用阿里云 apt 镜像与清华 PyPI 源，无需额外修改；也可通过 `--build-arg APT_MIRROR=...` 和 `--build-arg PIP_INDEX_URL=...` 覆盖。

### 方式三：Linux 源码部署（Ubuntu / Debian + systemd）

```bash
# 1. 系统依赖
sudo apt-get update
sudo apt-get install -y git chromium ffmpeg fonts-wqy-zenhei python3 python3-pip python3-venv

# 2. 获取代码与 Python 依赖
sudo git clone https://github.com/hetun925/muse2api.git /opt/muse2api
sudo chown -R "$USER":"$USER" /opt/muse2api
cd /opt/muse2api
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
```

编辑 `/opt/muse2api/.env`：

```dotenv
MUSE2API_KEY=m2a_请替换为强随机密钥
MUSE2API_HOST=127.0.0.1
MUSE2API_PORT=18610
MUSE2API_CHROMIUM=/usr/bin/chromium
MUSE2API_REPOSITORY=hetun925/muse2api
MUSE2API_MANAGED_DEPLOYMENT=1
```

说明：

- 如果通过 Nginx 反代对外提供服务，建议 `MUSE2API_HOST=127.0.0.1` 只监听本机。
- 如果直接监听公网网卡，可设为 `0.0.0.0`，但务必配置防火墙与强密钥。
- 使用 Ubuntu snap 版 Chromium 时，将 `MUSE2API_CHROMIUM` 改为 `/snap/bin/chromium`。snap 的 AppArmor 限制要求浏览器 Profile 位于用户 `$HOME` 下，默认 `~/muse2api-profiles` 已满足要求。
- 源码部署设置 `MUSE2API_MANAGED_DEPLOYMENT=1` 时，版本检查仍可用，但更新由你手动执行 `git pull` 与重启完成。

配置 systemd 服务（模板默认用户和目录为 `ubuntu` / `/opt/muse2api`，部署前请按实际情况检查修改）：

```bash
sudo cp deploy/muse2api.service /etc/systemd/system/muse2api.service
sudo nano /etc/systemd/system/muse2api.service   # 确认 User/Group/WorkingDirectory/MUSE2API_CHROMIUM
sudo systemctl daemon-reload
sudo systemctl enable --now muse2api
sudo systemctl status muse2api
```

Nginx 反向代理示例（仓库提供完整文件 `deploy/nginx.example.conf`）：

```nginx
server {
    listen 80;
    server_name api.example.com;

    client_max_body_size 200M;

    location / {
        proxy_pass http://127.0.0.1:18610;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";

        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
```

> **公网安全建议**：`MUSE2API_KEY` 同时拥有管理页和 `/v1` 接口的完整权限。如果要把接口开放给不可信下游，建议在反代层校验独立的“前置 Key”，验证通过后再注入真实的 `Authorization: Bearer <MUSE2API_KEY>` 转发给后端，不要把管理密钥直接分发给外部用户。同时注意 `/v1/media/*` 本身不要求 API Key。

#### 源码更新说明

常规更新：

```bash
cd /opt/muse2api
git pull --ff-only
./venv/bin/pip install -r requirements.txt
sudo systemctl restart muse2api
```

> **历史基线重建提示**：如果本地克隆仍停留在旧提交历史，直接 `git pull` 可能提示分叉。请先备份 `.env` 和整个 `data/` 目录，然后执行 `git fetch origin && git reset --hard origin/main`，或者直接重新克隆一份干净目录后再迁回 `.env` 与 `data/`。使用镜像部署的实例在拉取新镜像重建容器后，提交号会自动对齐最新 `main`。

### 方式四：Windows 10 / 11 本地运行

需要 Python 3.10+，以及本机已安装 Chrome 或 Edge（自动探测，也可用 `MUSE2API_CHROMIUM` 指定完整路径）。视频拼接与缩略图功能额外需要安装 FFmpeg 并加入 `PATH`。

```bat
git clone https://github.com/hetun925/muse2api.git
cd muse2api
python -m venv venv
venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

编辑 `.env`，设置 `MUSE2API_KEY`。仅本机使用建议设置 `MUSE2API_HOST=127.0.0.1`；如需局域网访问可保持 `0.0.0.0` 并注意防火墙放行。

使用控制脚本管理（双击 `deploy\windows\muse2api.bat` 可打开交互菜单）：

```bat
deploy\windows\muse2api.bat start
deploy\windows\muse2api.bat status
deploy\windows\muse2api.bat restart
deploy\windows\muse2api.bat log
deploy\windows\muse2api.bat stop
```

控制脚本默认以后台 `pythonw.exe` 方式运行（不弹黑色命令行窗口），日志写入项目目录 `server.log`。脚本会严格核对端口占用进程归属与浏览器 Profile/CDP 参数，避免误停其他 Python 程序或你自己的浏览器窗口。

访问 `http://127.0.0.1:18610/admin` 即可打开控制台。如果同一台机器要运行多个实例，请为每个实例设置不同的 `MUSE2API_PORT`、`MUSE2API_CDP_PORT` 和 `MUSE2API_PROFILE_ROOT`。

## 账号导入与网络配置

导入 Cookie 只是把浏览器中的登录状态保存到 MUSE2API，**导入成功不等于会话已通过平台验证**。每次导入后，请在管理页点击该账号的 **“测试”** 按钮。

### 方式 A：Chrome / Edge 扩展（推荐，v1.0.4）

也可以直接在管理页点击“下载扩展”获取当前服务打包的扩展压缩包。

1. 打开 `chrome://extensions` 或 `edge://extensions`，启用 **开发者模式**。
2. 点击 **加载已解压的扩展程序**，选择本仓库的 `extension/` 目录（若使用压缩包，先完整解压后选择解压目录）。
3. 在**同一个浏览器窗口/个人资料**中打开并登录 [muse.ai](https://muse.ai/)，进入能看到聊天输入框的主界面。
4. 点击扩展图标，填写服务地址（如 `http://192.168.1.10:18610`）和 `MUSE2API_KEY`。
5. 点击 **读取并导入**，然后回到管理页点击 **测试**。
6. 如果需要在无痕 / InPrivate 窗口使用，请在扩展详情页开启“允许在无痕模式下运行”。不同浏览器 Profile 需要分别加载扩展。

> 从旧版扩展升级时，服务端更新不会自动更新浏览器里已加载的扩展。请下载 1.0.4 替换原目录文件，并在扩展管理页点击 **重新加载**（每个浏览器个人资料都要手动操作一次）。1.0.4 严格按当前窗口隔离 Cookie 存储区，找不到对应存储区时会停止导入而不是误读其他窗口。

### 方式 B：Tampermonkey 油猴脚本（v1.1.3）

适合 Firefox、Safari 或不便安装本地扩展的环境。

一键安装地址（需已安装 Tampermonkey 扩展）：

<https://raw.githubusercontent.com/hetun925/muse2api/main/tools/muse2api_cookie_importer.user.js>

安装后打开已登录的 `muse.ai` 页面，点击页面悬浮按钮打开面板，填入服务地址和 API Key 后导入。必需的会话 Cookie 是 `hatch_sess`；缺少它时请先完成官网登录。

### 方式 C：网页直接登录导入（管理台「方式四」，零插件）

适合不想安装浏览器扩展或本机脚本的环境（移动端、无插件浏览器、远程服务器）：

1. 在管理台进入 **获取 Cookie → 方式四：网页直接登录导入**，可选填写账号标签、代理与分组。
2. 点击 **生成导入链接并打开登录页**（仅管理员主密钥可用；链接默认 300 秒有效）。
3. 在打开的临时登录页面中直接完成 `muse.ai` 登录（推荐使用邮箱验证码登录，可通过底部快捷输入栏粘贴）。
4. 登录成功后服务端自动抓取完整 `httpOnly` Cookie、校验并入库，随后立即销毁临时浏览器会话。

> 并发会话数与链接有效期可通过 `MUSE2API_LOGIN_IMPORT_MAX_SESSIONS`（默认 `2`，范围 `1–4`）和 `MUSE2API_LOGIN_IMPORT_TTL`（默认 `300`，范围 `60–900`）调整。

### 常见账号状态与排查

| 现象 | 含义与处理建议 |
|---|---|
| 测试返回 `401` | Cookie 已失效或被平台轮换拒绝。先在官网确认账号能正常登录，再用 1.0.4 扩展重新导入。留意管理页显示的 One-Tap 失败原因。 |
| 测试返回 `403` | 不一定是 Cookie 过期，常与账号权限、服务器出口 IP、地区限制或平台风控有关。优先检查该账号代理或服务器网络，不要盲目反复重导。 |
| 代理测试连接超时 / `407` | 代理服务器不可达或认证失败，不会直接判定 Cookie 失效，也不会回退直连。检查代理地址、端口和用户名密码。 |
| 提示找不到聊天输入框 | 检查浏览器能否正常打开 `muse.ai`、账号是否进入工作区、页面是否完成加载，以及代理地区是否被支持。 |
| 提示“无可用渠道” | 当前可用账号可能都在冷却中，或服务尚未导入健康账号。可在管理页查看冷却倒计时并手动调整代理或解除冷却。 |

### 账号独立代理格式

在管理页点击账号旁的 **代理** 按钮，粘贴完整代理 URL：

```text
http://user:password@proxy.example.com:8080
socks5://proxy.example.com:1080
socks5h://user:password@proxy.example.com:1080
```

- `socks5h://` 会通过代理解析目标域名，减少本地 DNS 污染影响。
- 如果用户名或密码包含 `@`、`#`、`/`、`:` 等特殊字符，请先做 URL 百分号编码，或使用界面上的分栏认证输入。
- **不支持**直接填写 VLESS、VMess、Trojan 节点链接或订阅地址。使用 Clash / Mihomo 等工具时，请填写本服务所在机器能够访问到的本地/局域网 HTTP 或 SOCKS5 端口（如 `http://192.168.1.10:7890`）。
- 注意：`127.0.0.1` 指的是**运行 MUSE2API 的机器或容器自身**。在 Docker 容器里访问宿主机代理，请填宿主机局域网 IP 或 `host.docker.internal`（视系统支持而定），不要用 `127.0.0.1`。
- 账号正在执行任务时修改代理会返回 HTTP 409，请等任务结束后再修改；新代理在下次请求时生效。

## API 接入

### 鉴权方式

除 `/healthz`、`/readyz`、`/admin` 静态页面和 `/v1/media/*` 外，业务接口和管理接口都需要携带密钥：

```http
Authorization: Bearer <MUSE2API_KEY>
```

`/v1/messages` 等 Anthropic 客户端也可使用：

```http
x-api-key: <MUSE2API_KEY>
```

### 端点总览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 进程存活检查（无需鉴权） |
| `GET` | `/readyz` | 就绪状态、启用账号数与浏览器状态（无需鉴权） |
| `GET` | `/v1/models` | 返回全部 5 个模型（`muse-spark`、`muse-image`、`muse-image-2.0`、`muse-video`、`muse-video-2.0`）及完整能力元数据（`type`、`capabilities`、`input_modalities`、`output_modalities`、`default_endpoint`、`endpoints` 等） |
| `GET` | `/v1/models/{model_id}` | 查询单个模型的完整能力与参数元数据（按当前 API Key 权限过滤） |
| `POST` | `/v1/chat/completions` | OpenAI 兼容对话，支持 SSE 流式、多模态图片输入 |
| `POST` | `/v1/responses` | OpenAI Responses API 兼容接口，支持 `input`、流式与图片输入 |
| `POST` | `/v1/messages` | Anthropic Messages 纯文本兼容接口，支持 `x-api-key` |
| `POST` | `/v1/images/generations` | 文生图 / 参考图生成（支持 `"async": true` 转异步） |
| `POST` | `/v1/images/edits` | 图像编辑（JSON 或 multipart 上传文件） |
| `POST` | `/v1/images/tasks` | 创建异步图片任务（返回 HTTP 202，支持 `Idempotency-Key`） |
| `GET` | `/v1/images/tasks/{id}` | 查询异步图片任务（`status` 为 `queued` / `processing` / `completed` / `failed`） |
| `POST` | `/v1/videos`（或 `/v1/videos/generations`） | 创建异步视频任务（返回 HTTP 200，`status: "queued"`） |
| `GET` | `/v1/videos/{id}` | 查询视频任务状态与进度 |
| `GET` / `HEAD` | `/v1/videos/{id}/content` | 以 `video/mp4` 文件流返回已完成视频（支持 Range） |
| `GET` | `/v1/media/{filename}` | 直接访问已生成的媒体文件（**无需 API Key**） |

### 对话示例

```bash
export MUSE2API_KEY="m2a_你的密钥"

curl -N -X POST "http://127.0.0.1:18610/v1/chat/completions" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-spark",
    "messages": [
      {"role": "system", "content": "你是一个简洁的技术助手。"},
      {"role": "user", "content": "用三句话解释什么是 CDP 协议。"}
    ],
    "stream": true,
    "stream_options": {"include_usage": true}
  }'
```

多模态看图（`/v1/chat/completions` 与 `/v1/responses`）可传 `image_url` 或 `input_image`，值支持公网 URL 或 Data URL。默认拒绝内网/本机图片地址以防 SSRF，详见下方安全策略。

### 图像生成与异步轮询

同步文生图：

```bash
curl -X POST "http://127.0.0.1:18610/v1/images/generations" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-image-2.0",
    "prompt": "雨夜霓虹街道上的机械柴犬，电影感光影",
    "size": "16:9",
    "response_format": "url"
  }'
```

multipart 多图编辑：

```bash
curl -X POST "http://127.0.0.1:18610/v1/images/edits" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -F "prompt=把主体融合进第二张图的背景，保持主体外观不变" \
  -F "image=@subject.png" \
  -F "image=@background.png"
```

长耗时生图推荐使用异步任务，避免客户端或 CDN 在生成完成前断开连接而重复扣费重试：

```bash
# 提交任务：返回 HTTP 202 与 {"id": "...", "status": "queued", ...}
curl -X POST "http://127.0.0.1:18610/v1/images/tasks" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Idempotency-Key: order-20261225-0001" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-image",
    "prompt": "极简主义蓝色玻璃质感 Logo",
    "response_format": "url"
  }'

# 每 3 秒轮询一次；只有 status == "completed" 时读取结果，status == "failed" 时查看 error
curl "http://127.0.0.1:18610/v1/images/tasks/<任务ID>" \
  -H "Authorization: Bearer $MUSE2API_KEY"
```

幂等规则：相同 `Idempotency-Key` 且请求内容一致时返回原任务（不会重复生成）；相同键但请求内容不同返回 HTTP `409`；未结束图片任务队列满（默认上限 8）时返回 HTTP `429`。

### 视频创建、轮询与下载

```bash
# 1. 创建视频任务（HTTP 200，status 为 queued）
curl -X POST "http://127.0.0.1:18610/v1/videos" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-video-2.0",
    "prompt": "金色枫叶在微风中缓缓飘落，阳光穿过树梢，电影感",
    "duration": 10,
    "aspect_ratio": "16:9"
  }'

# 2. 轮询进度（完成后 status 为 completed，progress 为 100）
curl "http://127.0.0.1:18610/v1/videos/<任务ID>" \
  -H "Authorization: Bearer $MUSE2API_KEY"

# 3. 下载 MP4（兼容 GET / HEAD，支持断点续传请求头）
curl -L "http://127.0.0.1:18610/v1/videos/<任务ID>/content" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -o output.mp4
```

带参考素材的编辑与续拍：

```json
{
  "prompt": "保持 @Video1 的运镜节奏，将画面人物服装替换为 @Image1 的款式",
  "videos": ["https://example.com/source.mp4"],
  "images": ["https://example.com/clothes.png"],
  "video_mode": "edit",
  "duration": 10,
  "size": "16:9"
}
```

注意：轮询接口只查询已有任务，不会创建新任务。网络超时时请先查询任务状态，不要立刻重新 `POST` 创建任务，以免重复生成。

### 参考素材规范

生图、图像编辑、异步图片任务和视频接口支持以下参考素材：

| 项目 | 限制 |
|---|---|
| 总数量 | 每次请求最多 10 个（所有素材字段合计） |
| 单文件大小 | 最大 40 MiB |
| 合计大小 | 最大 100 MiB（Base64 编码前体积） |
| 图片格式 | jpg、png、gif、webp、heic、heif、avif |
| 视频格式 | mp4、mov、webm、3gp（时长不超过 120 秒） |
| 音频格式 | mp3、wav、m4a、ogg、flac、aac、opus |
| 文档格式 | pdf、doc、docx |

传参方式：

- JSON 字段：`images`、`videos`、`audios`、`files` 数组。数组成员可以是公网 URL、Data URL、Base64 字符串，或包含 `url` / `video_url` / `audio_url` 的对象。
- 单个引用字段：`image` / `reference_image`（图片）等旧式字段仍兼容，但 `images` 数组不要与单图字段混用。
- `/v1/images/edits` 的 multipart 请求可重复提交 `image`、`video`、`audio`、`file` 字段。
- 第一个素材是图片的视频请求，默认把该图作为主要起始画面（除非明确属于非首帧语义标记的提示词处理）；系统按内容哈希排除上传原图，确保返回新生成的文件。

**参考素材安全边界（重要）**：默认配置下，服务拒绝读取服务器本地文件路径，也会拒绝访问 `127.0.0.1`、局域网地址或触发 DNS 重绑定/重定向到内网的 URL。若要把自己服务生成的图片作为参考图传给下一次生成，请先下载该文件再转成 `data:image/...;base64,...` 传入，或放在公网可访问地址。

只有在你完全信任所有 API 调用方且确有需要时，才开启以下开关（并确保它们已通过 `docker-compose.yml` 的 `environment` 传入容器）：

```dotenv
MUSE2API_REF_IMAGE_LOCAL_FILES=1
MUSE2API_REF_IMAGE_PRIVATE_FETCH=1
```

## 环境变量

### 常用变量速查

| 变量 | 代码默认值 | 说明 |
|---|---|---|
| `MUSE2API_KEY` | 空（自动生成） | 管理台与 API 密钥；生产环境强烈建议显式设置。Docker 留空时生成到 `data/muse2api.key`，源码模式写入 `.env` |
| `MUSE2API_IMAGE` | `ghcr.io/hetun925/muse2api:1.25.0` | Compose 使用的镜像标签，仅在 Compose 中读取 |
| `MUSE2API_HOST` | `0.0.0.0` | HTTP 服务监听地址（Windows 控制脚本未配置时默认 `127.0.0.1`） |
| `MUSE2API_PORT` | `18610` | HTTP 服务监听端口（Compose 中映射宿主机 `${MUSE2API_PORT:-18610}` 到容器 `18610`） |
| `MUSE2API_PUBLIC_BASE` | 空 | 对外公开 Base URL（如 `https://api.example.com`），用于生成媒体绝对链接与管理页接入地址；留空时媒体链接返回相对路径，管理页按当前访问来源展示 |
| `MUSE2API_CHROMIUM` | 自动探测 | Chromium / Chrome / Edge 可执行文件路径；Docker 内为 `/usr/bin/chromium` |
| `MUSE2API_CDP_PORT` | `19210` | Chromium 远程调试端口，多实例运行时需错开 |
| `MUSE2API_PROFILE_ROOT` | `~/muse2api-profiles` | 浏览器 Profile 根目录；Docker 默认挂载在 `/root/muse2api-profiles` |
| `MUSE2API_CONCURRENCY` | `2`（支持管理台热调整 `1–32`） | 默认最大并发任务槽位数，保存于 `data/generation-queue.json` 后可免重启生效 |
| `MUSE2API_IMAGE_TIMEOUT` | `240` | 单张图片生成超时秒数（请求 `timeout` 可指定 1–600 秒） |
| `MUSE2API_VIDEO_TIMEOUT` | `600` | 视频基础超时秒数；未显式传请求 `timeout` 时还会受 420/600/840 分级下限保护 |
| `MUSE2API_CHAT_TIMEOUT` | `300` | 对话超时秒数 |
| `MUSE2API_BUSY_RETRIES` | `3` | 遇到平台过载 / 503 时的额外重试次数 |
| `MUSE2API_BUSY_RETRY_DELAY` | `20` | 过载重试前等待秒数 |
| `MUSE2API_BUSY_RETRY_MIN_REMAINING` | `180` | 剩余预算低于该阈值时不再进行过载重试 |
| `MUSE2API_DELIVERY_RETRIES` | `1` | 提示词未确认送达时的额外重试次数 |
| `MUSE2API_QUOTA_RETRIES` | `4` | 额度查询重试预算 |
| `MUSE2API_VIDEO_HEDGE` | `1` | 近期发生过载时启用双空闲账号并行生成视频；`0` 关闭 |
| `MUSE2API_VIDEO_HEDGE_WINDOW` | `1200` | 过载后保持并行竞速窗口的秒数 |
| `MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT` | `5` | 第二路竞速等待空闲账号的最长秒数 |
| `MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS` | `0` | 设为 `1` 时，管理页手动禁用的账号也继续做静默保活（但不参与业务调度） |
| `MUSE2API_REF_IMAGE_LOCAL_FILES` | `0` | 设为 `1` 允许读取服务器本地参考文件路径（高风险，仅可信环境） |
| `MUSE2API_REF_IMAGE_PRIVATE_FETCH` | `0` | 设为 `1` 允许抓取内网/本机参考 URL（高风险，仅可信环境） |
| `MUSE2API_ESTIMATE_USAGE` | `0` | 设为 `1` 对对话接口按字符粗估 `usage` 并加 `X-Muse2api-Usage: estimated` 响应头 |
| `MUSE2API_TOOL_PROTOCOL` | `0` | 设为 `1` 开启工具调用协议适配注入与解析（默认关闭，避免模型拒绝伪工具调用） |
| `MUSE2API_LOGIN_IMPORT_MAX_SESSIONS` | `2` | 网页直接登录导入最大并发临时会话数（范围 `1–4`） |
| `MUSE2API_LOGIN_IMPORT_TTL` | `300` | 网页直接登录导入链接有效期秒数（范围 `60–900`） |
| `MUSE2API_CORS_ORIGINS` | `*` | 跨域允许来源，多个用英文逗号分隔；如需限制网页跨域来源可显式配置 |
| `MUSE2API_DOWNLOAD_TEMP_TTL` | `7200` | 下载临时目录保留秒数（最小 600 秒） |
| `MUSE2API_MEDIA_RETENTION_DAYS` | `0` | 媒体自动清理天数，`0` 表示永不自动删除 |
| `MUSE2API_FIRST_NAV_WAIT` | `12` | 冷页面首次导航未就绪时重发 `Page.navigate` 的等待秒数 |
| `MUSE2API_LOGIN_WAIT` | `60` | 页面登录态/输入框加载的总等待秒数 |
| `MUSE2API_REPOSITORY` | `hetun925/muse2api` | 管理页版本检查与在线更新对应的 `owner/repo` |
| `MUSE2API_REPO_REF` | `main` | 版本检查跟踪的分支或引用 |
| `MUSE2API_MANAGED_DEPLOYMENT` | 代码 `0`，Compose `1` | 设为 `1` 时禁止面板一键覆盖代码，仅通过镜像或人工命令更新 |
| `MUSE2API_GITHUB_PROXY_PREFIX`（或 `GITHUB_PROXY_PREFIX`） | 空 | 仅作用于版本检查与在线更新的 GitHub 加速前缀；配置 `GITHUB_TOKEN` 时默认自动禁用以防泄露令牌 |
| `MUSE2API_GITHUB_UPDATE_PROXY`（或 `GITHUB_UPDATE_PROXY`） | 空 | 仅作用于版本检查与在线更新的 HTTP/SOCKS5 代理，不影响 Muse 业务流量 |
| `MUSE2API_GITHUB_TIMEOUT` | `12` | 更新链路单次 GitHub 请求超时秒数（最小 4 秒） |

### GitHub Token 与更新链路防泄露

- 私有仓库拉取或提高 GitHub API 限额时，可通过 `GITHUB_TOKEN`（运行时读取 `.env` 或环境变量）提供访问令牌。
- 更新检查只请求 GitHub API、Raw 文件和 `codeload.github.com`。配置 `MUSE2API_GITHUB_PROXY_PREFIX` 后，若检测到有 `GITHUB_TOKEN` 且未显式设置 `MUSE2API_GITHUB_PROXY_ALLOW_TOKEN=1`，系统会自动绕过公共加速前缀直连 GitHub，防止令牌被第三方镜像站截获。
- 加速链路失败时会自动回退直连；更新链路代理与业务代理完全隔离。

## 运维、数据与故障排查

### 健康检查与日常维护

```bash
curl http://127.0.0.1:18610/healthz
curl http://127.0.0.1:18610/readyz
```

- `/healthz` 只说明 FastAPI 进程在运行；要确认有可用账号和浏览器状态，请查看 `/readyz` 或管理页账号“测试”结果。
- `data/accounts.json` 保存账号 Cookie、过期时间和代理密码（接口与页面不会回显代理密码，但磁盘文件是明文 JSON），请务必限制文件访问权限，备份时同样加密保管。
- `data/tasks.json` 保存任务元数据。服务重启时仍处于 `queued` / `processing` 的任务会被标记为失败（`服务重启中断了任务`），不会自动重复生成。
- 临时下载文件默认 2 小时自动清理。媒体库视频缩略图由 FFmpeg 按需生成并缓存在 `data/thumbnails/`。

### 常见问题

1. **管理页提示未登录 / 401**
   - 检查输入的 Key 是否等于当前生效的 `MUSE2API_KEY`。Docker 显式配置了环境变量时，以环境变量为准，管理页轮换密钥会返回 409。
   - 如果之前用 `?key=旧密钥` 打开过页面，浏览器可能缓存了旧 Key，请直接打开 `/admin` 重新输入最新 Key。

2. **容器重建后账号没了或 Key 变了**
   - 检查 `./data:/app/data` 与 `./data/profiles:/root/muse2api-profiles` 两个卷是否都挂载正确，是否误执行了 `docker compose down -v`。
   - 检查宿主机 `.env` 是否后来新增了 `MUSE2API_KEY` 覆盖了原来的自动生成密钥。旧的自动密钥保存在宿主机 `./data/muse2api.key` 中。

3. **GHCR 拉取镜像报 `denied` 或 `permission_denied`**
   - 私有包需要先 `docker login ghcr.io -u hetun925`，使用具有 `read:packages` 权限的 PAT。
   - 如果希望 NAS 免登录拉取，可在 GitHub 网页 `Packages → muse2api → Package settings → Danger Zone → Change visibility` 将包改为 Public。

4. **GitHub Actions 构建镜像推送失败**
   - 本仓库工作流 `.github/workflows/docker-ghcr.yml` 优先使用 Secrets 中的 `GHCR_TOKEN`，其次使用自动注入的 `GITHUB_TOKEN`。
   - 若包尚未与仓库关联，自动 `GITHUB_TOKEN` 可能对私有包只有只读权限。请确保仓库 `Settings → Secrets and variables → Actions` 中存在具有 `write:packages` 权限的 `GHCR_TOKEN`，或在 GHCR 包设置中将 Package 关联到本仓库。

5. **浏览器无法启动或视频没有缩略图**
   - 源码部署确认 `MUSE2API_CHROMIUM` 指向真实可执行文件，运行用户对该路径和 `MUSE2API_PROFILE_ROOT` 有读写权限。
   - 源码部署确认系统已安装 `ffmpeg` 并能在 `PATH` 中找到；Docker 镜像已自带 FFmpeg。

6. **公网访问页面正常但生图/视频 502 或流式对话卡住**
   - 检查 Nginx / 1Panel / 宝塔反向代理超时是否不低于 `600s`，并关闭 `proxy_buffering`。
   - 检查客户端上传素材是否超过反代 `client_max_body_size`（建议 `200M`）。

## 本地检查与测试

以下回归测试不需要真实 Muse 账号，也不会消耗生成额度。Windows PowerShell 建议先设置 UTF-8 编码：

```powershell
$env:PYTHONUTF8 = '1'
$env:MUSE2API_CHROMIUM = 'C:\Program Files\Google\Chrome\Application\chrome.exe'  # 按本机实际路径调整

python tools/build_admin.py --check
python tests/test_deploy_config_consistency.py
python tests/test_extension_upgrade_notice.py
python tests/test_session_persistence.py
python tests/test_release_integration.py
python tests/test_muse_v2_models.py
python tests/test_ref_image_safety.py
python tests/test_api_security_and_validation.py
python tests/test_anthropic_messages.py
python tests/test_async_images.py

node tests/test_admin_api_error_messages.mjs
node tests/test_extension_cookie_store.mjs
node tests/test_task_history.mjs
node tests/test_storage_cleanup_ui.mjs
```

部分涉及真实浏览器界面、图片原图查看器或 FFmpeg 缩略图的测试（如 `test_admin_layout.py`、`test_media_selection.py`、`test_media_thumbnails.py`）需要本机已安装 Chrome/Chromium 和 FFmpeg。修改 `web/` 目录下的源码后，请重新生成单文件 `admin.html`：

```bash
python tools/build_admin.py
python tools/build_admin.py --check
```

## 项目结构

```text
app.py                      FastAPI 入口、OpenAI/Anthropic 接口、账号池调度、管理 API 与更新器
engine.py                   Chromium CDP 引擎、页面交互、One-Tap 续签、素材上传与媒体提取
login_import.py             隔离 Chromium CDP Screencast 网页直接登录导入会话管理器
store.py                    账号、Cookie 快照、任务记录与配额冷却持久化（带锁保护）
config.py                   环境变量加载、默认配置、浏览器路径自动探测与目录初始化
proxy.py                    账号独立 HTTP / SOCKS5 / SOCKS5h 代理支持
cdp.py                      Chrome DevTools Protocol WebSocket 客户端
generation_timing.py        任务排队耗时与生成耗时分离统计
thumbnails.py               视频缩略图生成与缓存
admin.html                  由 tools/build_admin.py 生成的单文件管理控制台
web/                        管理控制台模块化源码（HTML partials / CSS / JS，零 npm 依赖）
extension/                  Chrome / Edge Manifest V3 Cookie 导入扩展（v1.0.4）
tools/                      油猴脚本（v1.1.3）、管理页构建脚本、辅助 Cookie 工具等
deploy/                     systemd 服务模板、Nginx 配置示例、Windows 启停脚本
tests/                      离线单元测试、API 安全测试与真实浏览器回归测试
Dockerfile                  Python 3.11 + Chromium + FFmpeg 一体化镜像（国内 apt/PyPI 源）
docker-compose.yml          托管镜像部署配置（持久化 data 与 Chromium Profile）
.github/workflows/          GitHub Actions 自动构建并推送 linux/amd64 镜像到 GHCR
version.json                当前版本号与中英文更新说明
LICENSE                     MIT 开源许可证
```

## 作者与维护

- **项目主页**：<https://github.com/hetun925/muse2api>
- **问题反馈 / Bug 报告**：<https://github.com/hetun925/muse2api/issues>
- **版本发布记录**：<https://github.com/hetun925/muse2api/releases>

欢迎通过 Issues 提交问题与改进建议，或直接在本仓库发起 Pull Request。反馈问题时请附带上服务版本、部署方式（Docker / 源码 / Windows）和脱敏后的错误日志，**不要**提交 Cookie、API Key、代理密码或带 `?key=` 的完整链接。

## 联系与合作

如需项目定制、私有化部署协助或二次开发合作，欢迎联系：

- 邮箱：[845259223@qq.com](mailto:845259223@qq.com)
- GitHub：[@hetun925](https://github.com/hetun925)

### 赞助支持

本项目长期开放广告赞助合作，欢迎品牌 / 产品投放。你的支持是项目持续维护与更新的动力！

## 开源许可证

本项目基于 [MIT License](LICENSE) 开源发布。你可以自由使用、复制、修改、合并、发布和再分发本项目，但须遵守 MIT 许可证条款，在副本或实质性部分中保留许可证文本及原有版权声明。

本软件按“现状”提供，不附带任何明示或默示担保。使用本项目访问第三方网页服务所产生的风险由使用者自行承担。
