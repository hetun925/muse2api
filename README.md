<div align="center">

# MUSE2API

**把 Muse 网页的多模态能力变成自托管的 OpenAI / Anthropic 兼容 API 服务**

[![Version](https://img.shields.io/badge/version-1.6.35-4f8cff)](https://github.com/hetun925/muse2api/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![License](https://img.shields.io/badge/License-MIT-orange)](LICENSE)

自托管部署 · 多账号池调度 · 账号独立代理 · 静默会话续签 · 图文视频生成 · Web 管理控制台

[快速开始](#快速开始) · [账号导入](#账号导入与网络配置) · [API 接入](#api-接入) · [环境变量](#环境变量) · [问题反馈](https://github.com/hetun925/muse2api/issues)

</div>

---

MUSE2API 是一个运行在本地服务器、NAS 或个人电脑上的多模态接口网关。它通过 Chromium 与 CDP 协议驱动 `muse.ai` 网页会话，对外暴露标准的 `/v1` HTTP 接口，让 OpenAI SDK、Codex 兼容客户端、LangChain、New API、One API 以及自研应用直接调用文本对话、图片生成/编辑和视频生成能力。

服务内置完整的账号池、独立代理、Cookie 自动续签、额度冷却与故障转移、任务队列、媒体文件存储、缩略图管理和深色 Web 控制台，并提供 Chrome / Edge 扩展与油猴脚本两种一键导号方式。Docker 镜像与 Compose 配置同时适配国内服务器和飞牛 NAS（fnOS）网络环境。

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

## 当前版本：v1.6.35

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

默认镜像：`ghcr.io/hetun925/muse2api:1.6.35`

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

- 镜像：`${MUSE2API_IMAGE:-ghcr.io/hetun925/muse2api:1.6.35}`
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
MUSE2API_IMAGE=ghcr.io/hetun925/muse2api:1.6.35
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
| `MUSE2API_IMAGE` | `ghcr.io/hetun925/muse2api:1.6.35` | Compose 使用的镜像标签，仅在 Compose 中读取 |
| `MUSE2API_HOST` | `0.0.0.0` | HTTP 服务监听地址（Windows 控制脚本未配置时默认 `127.0.0.1`） |
| `MUSE2API_PORT` | `18610` | HTTP 服务监听端口（Compose 中映射宿主机 `${MUSE2API_PORT:-18610}` 到容器 `18610`） |
| `MUSE2API_PUBLIC_BASE` | 空 | 对外公开 Base URL（如 `https://api.example.com`），用于生成媒体绝对链接与管理页接入地址；留空时媒体链接返回相对路径，管理页按当前访问来源展示 |
| `MUSE2API_CHROMIUM` | 自动探测 | Chromium / Chrome / Edge 可执行文件路径；Docker 内为 `/usr/bin/chromium` |
| `MUSE2API_CDP_PORT` | `19210` | Chromium 远程调试端口，多实例运行时需错开 |
| `MUSE2API_PROFILE_ROOT` | `~/muse2api-profiles` | 浏览器 Profile 根目录；Docker 默认挂载在 `/root/muse2api-profiles` |
| `MUSE2API_CONCURRENCY` | 代码 `8`（`.env.example` 示例为 `2`） | 最大并发任务槽位数，应按可用账号数与内存大小设置 |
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
