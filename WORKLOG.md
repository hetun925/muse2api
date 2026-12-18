# MUSE2API 修复工作日志

## 2026-12-18 基线调查

### 环境与版本

- 本地仓库：`D:\Projects\muse2api`
- 修复分支：`fix/v1.6.17-production`
- 修复前分支：`main`，提交 `9e8e6db`（基于官方 `v1.6.16` 的本地镜像加速提交）
- 官方最新发布：`v1.6.17`，提交 `3db24a118e619b203bf1b18a8fbe27ef19170325`
- 飞牛 NAS：`192.168.50.15`，fnOS CLI profile `fnos`
- Compose 目录：`/vol1/1000/docker/muse2api`
- 容器：`muse2api`，镜像 `muse2api:local`，当前镜像 ID `sha256:f054fa1378a06de402a2046f24b9afadaf50c691b5d819e6ff1032414a16f116`
- 容器重启策略：`unless-stopped`；当前检查时运行正常，历史 `RestartCount=4`
- 数据挂载：`/vol1/1000/docker/muse2api/data:/app/data:rw`
- 生产版本：`1.6.15`，生产源码哈希与官方 `f1bf3ba`（`v1.6.15`）逐文件一致
- 生产实际环境：`MUSE2API_CONCURRENCY=1`，`MUSE2API_MANAGED_DEPLOYMENT` 未设置

### 备份

- 本地仓库完整副本：`D:\Projects\muse2api-backups\20261218-baseline\repo`
- Git 全量历史 bundle：`D:\Projects\muse2api-backups\20261218-baseline\muse2api-before.bundle`
- NAS 项目与数据归档：`project-20261218.tar.gz`（55,768,506 字节，SHA-256 `0272C74F3B7B7CA15DBFDFFA49679B21820074EC46B611BA7E5B7A4CF7B30FEF`）
- NAS Chromium Profile 归档：`profiles-20261218.tar.gz`（49,070,487 字节，SHA-256 `4F92B63A59A2FDF50A5E4284EC9323F1DE727B34156458F6B4C3AA95CAD728F9`）
- 容器 stdout/stderr 日志：`D:\Projects\muse2api-backups\20261218-baseline\nas-full\muse2api-container.log`

### 401 根因证据

- 三个账号 `197abc28a337`、`36026243f134`、`04d01d1ea41c` 均启用，Cookie 数分别为 12、13、15，均含 `hatch_sess` 与 One-Tap Cookie。
- 经账号代理 `http://192.168.50.15:20172` 直接请求 `https://muse.ai/api/session`，三个账号均返回上游 Vercel 401：
  `{"error":"Authentication required","sessionRecovery":{"scope":"hatch","reason":"authentication"}}`。
- 代理出口检测可达（首个账号记录出口 IP `66.90.98.106`），因此 401 不是代理 TCP 连通性误报，也不是程序伪造。
- 容器日志显示：`17:55:11` 账号 3 的 `hatch_sess` 401 触发 One-Tap 自愈成功，随后 `17:55:31` 额度查询返回 200；但 `17:56:02` 同一账号再次查询即 401，后续 One-Tap 变为 `invalidNonce`。
- 代码根因：`MuseEngine.ensure_page()` 调用 `renew_session_http()` 成功后，仅在 `MuseSessionUnavailable` 异常分支调用 `_report_rotated_cookies()`；成功返回的新 `hatch_sess` / One-Tap Cookie 没有回写 `Store`。下一次请求复用旧 Cookie，而旧 Cookie 已被上游轮换吊销。
- `POST /admin/accounts/{id}/proxy/test` 直接调用 `renew_session_http()` 后也没有持久化返回的新 Cookie。
- 账号 1、2 的 One-Tap 在导入后即报 `invalidNonce` 或“需二次验证 (2FA)”，当前旧 Cookie 已不被上游接受；这类账号需要重新登录导入，程序无法伪造恢复。账号 3 的首次 One-Tap 成功证明其导入凭据可恢复，但新 Cookie 被上述缺陷丢失。

### 其他发现

- 浏览器进程为每个账号创建独立 `BrowserContext`，但所有上下文共用 `/root/muse2api-profiles/generate`；该目录当前未挂载到持久卷，容器重建后 Profile 丢失。
- `_run_generation_locked()` 在唯一账号失败后仍尝试切换账号；旧账号被加入排除集后，`AccountPoolManager.acquire()` 会等到完整排队超时，而不是立即返回原错误。`tests/test_account_proxy_routing.py` 因此在当前代码上挂起。
- `query_quota()` 成功后未把已确认的账号状态恢复为正常，账号可能继续显示旧异常。

### 已完成的官方同步

- 已将官方 `v1.6.17` 的 `app.py`、`README.md`、`tests/test_muse_v2_models.py`、`tests/test_reference_media.py` 与版本说明同步到修复分支。
- 保留本地 `Dockerfile` 的阿里云 apt 源与清华 PyPI 源。
- 提交：`b43e4f1 merge: sync upstream v1.6.17 Video 2 and Image 2 support`

### 基线测试

- 离线 Python 测试：42 项，37 通过、4 失败、1 超时。
- 失败项中 3 项为 Windows 默认 GBK 解码问题，设置 `PYTHONUTF8=1` 后通过。
- `tests/test_extension_upgrade_notice.py` 在 UTF-8 下仍失败：官方 `v1.6.17` 的 `version.json` 不再包含该测试要求的旧版“手动升级扩展”文案。
- `tests/test_media_thumbnails.py` 因 Windows 当前用户无创建符号链接权限失败，属本机环境限制。
- `tests/test_account_proxy_routing.py` 超时，已定位为账号排除集为空后无限等待的真实调度缺陷。
- Node 测试：`test_admin_api_error_messages.mjs`、`test_extension_cookie_store.mjs` 均通过。

### 下一步

1. 修复 `ensure_page()` 成功续签后的 Cookie 持久化，并覆盖代理测试直接续签路径。
2. 修复账号池在无其他候选账号时的快速失败，避免排队死等。
3. 补充 One-Tap 失败诊断、额度成功后状态复核与对应离线回归。
4. 将 Chromium Profile 目录挂载到持久卷并验证容器重建后数据完整。
5. 重新运行全套测试、构建镜像、部署到飞牛 NAS 并逐项验收。

## 2026-12-18 修复实现与离线验证

### 代码修改

- `engine.py`
  - `ensure_page()` 在 `/api/session` 成功续签后，通过 `cookie_sink` 立即持久化返回的完整 Cookie 与到期时间。
  - 保存 `_renew_one_tap_with_proxy()` 的失败原因，并在最终 401 错误中附带 One-Tap 失败诊断（如 `invalidNonce`、`2FA`），不再把所有 401 混为同一句“重新导入”。
- `app.py`
  - `_persist_session_cookies()` 改为持久化完整会话快照，可正确删除失效或被剔除的 Cookie（如已失效的 One-Tap），同时保留未变化 Cookie 的到期时间。
  - `/admin/accounts/{id}/proxy/test` 成功续签后持久化轮换 Cookie，并用更新后的 Cookie 生成/核验代理测试回执。
  - 代理测试的认证失败信息包含 One-Tap 诊断；`/admin/relogin` 成功后同步浏览器 Cookie 并标记账号有效。
  - 额度查询成功会清除旧的认证异常状态并标记“额度读取成功，会话有效”。
  - 账号池在重试时没有任何“排除集之外”的候选账号会快速失败，不再空等到整个排队超时；原发失败仍向上返回。
- `docker-compose.yml`
  - 新增 `./data/profiles:/root/muse2api-profiles`，Chromium Profile 不再只存在于容器可写层。
- `version.json`
  - 保留官方 `v1.6.17` 特性说明，同时记录本仓库镜像构建与本地生产修复。
- 测试
  - 新增 `tests/test_session_persistence.py`。
  - 扩充 `tests/test_session_cookie_rotation.py`、`tests/test_onetap_renewal.py`。
  - 修复测试脚本在 Windows 上查找 Chrome、结束进程树、临时目录清理与无符号链接权限时的兼容问题；未改变产品逻辑。

### 本轮测试结果

- Python 离线/浏览器测试：43 个测试脚本全部退出码 0。
- Node 测试：2 个脚本全部通过。
- `tools/build_admin.py --check`：`admin.html` 与 `web/` 源文件一致。
- `compileall`：Python 源文件与测试全部可编译。
- 关键回归覆盖：
  - 成功 assigned 续签后 Cookie 写入。
  - One-Tap 401 成功自愈后的 Cookie 持久化与失效令牌剔除。
  - 代理测试轮换 Cookie 持久化与回执身份匹配。
  - 额度成功恢复真实健康状态、失败不伪造缓存。
  - 唯一账号失败时快速返回原错误，不再等待排队超时。
  - 真实 Chrome 下的发送按钮、上传、媒体选择、查看器、缩略图、管理后台中英文与布局检查。

### 仍待完成

1. 提交修复提交到独立分支。
2. 将当前代码与持久化 Profile 备份同步到 NAS。
3. 在 NAS 上真实构建镜像、替换容器并验证容器状态、端口、数据卷、CDP 与日志。
4. 真实访问管理页与 API；由于三个账号当前 Cookie 已被上游拒绝，真实生成验收以账号重新登录导入为前提。

## 2026-12-18 v1.6.18 发布与飞牛 NAS 收尾

### GitHub 与版本

- `version.json`：`1.6.18`，更新日期 `2026-12-18`。
- FastAPI 应用版本改为从 `version.json` 动态读取，避免代码内长期停留在 `1.6.12`。
- Git 提交：
  - `b43e4f1`：同步官方 v1.6.17 Video 2 / Image 2。
  - `77de83e`：修复成功续签 Cookie 持久化、代理轮换、One-Tap 诊断、账号池快速失败与 Profile 持久化。
  - `41b0904`：浏览器离线回归在 Windows 上的 Chrome 查找、进程树清理与临时目录适配。
  - `33862d2`：发布 v1.6.18，更新 GHCR 镜像配置、版本号、README 与 `.dockerignore`。
- 已推送 `main`、`fix/v1.6.17-production` 与标签 `v1.6.18`。
- GitHub Release：`https://github.com/hetun925/muse2api/releases/tag/v1.6.18`。

### 离线与浏览器回归

- Python 离线/浏览器测试：43 个测试脚本全部通过，退出码均为 0。
- Node 测试：2/2 通过。
- `tools/build_admin.py --check`：通过。
- Chromium 真实浏览器回归：管理后台布局与中英文、媒体选择、查看器、发送按钮、文件上传、媒体缩略图均通过。
- 新版本一致性测试确认 `app.version == version.json.version == 1.6.18`。

### GHCR 镜像

- 构建工具：本机 Docker Desktop BuildKit，目标平台 `linux/amd64`。
- 构建参数：`BUILD_SHA=33862d20838479e9184a0f13a8bfdff41d98067b`。
- 发布镜像：`ghcr.io/hetun925/muse2api:1.6.18`。
- 同步标签：`v1.6.18`、`latest`。
- 远程镜像索引摘要：`sha256:08cc385badcec6be14e039fbca3517e77b711512c1a7c4a77d0ba606eff4c72a`。
- `linux/amd64` 镜像 manifest：`sha256:e83bb7835eab8f372123dc7536337089cc26bb1de2813b2aa7877d3d28bd5f4d`。
- 包地址：`https://github.com/users/hetun925/packages/container/package/muse2api`（私有包）。
- 构建时本机 Docker Desktop 到阿里云 apt 主索引持续超时，临时构建上下文改用清华 Debian 镜像完成；构建的代码、版本和 `BUILD_SHA` 与 `33862d2` 一致。

### 飞牛 NAS 清理与 Compose

- `/vol1/1000/docker/muse2api` 现仅保留：
  - `docker-compose.yml`
  - `data/`
- Compose 已更新为：
  - `image: ghcr.io/hetun925/muse2api:1.6.18`
  - `pull_policy: always`
  - 保留原 API Key、并发 `MUSE2API_CONCURRENCY=1`、端口 `18610`、超时与参考图限制。
  - 保留 `./data:/app/data` 与 `./data/profiles:/root/muse2api-profiles`。
- 已删除的 NAS 非运行文件：
  - 项目目录内源码、测试、Web 源文件、构建文件、扩展、工具与文档。
  - `/vol1/1000/docker/muse2api-41b0904.tar.gz`。
  - `/vol1/1000/docker/muse2api-deploy-helper`。
  - `/vol1/1000/docker/muse2api-deploy-logs`。
  - 临时镜像标签 `muse2api:1.6.15-rollback-20261218`。
- 数据核验：
  - `accounts.json` 保留，仍为 3 个既有账号（原始 Cookie 是否有效仍取决于 Muse 上游）。
  - `tasks.json`、媒体、下载、缩略图与 `data/profiles/generate` 均保留。
- 旧容器 `muse2api` 当前仍在运行原 `muse2api:local` 镜像，未被替换；用户将在本机拉取 GHCR 镜像后执行 Compose 更新。
- 下一步由用户在飞牛执行：

```bash
docker compose pull
docker compose up -d
```

随后可重新点击账号“测试/保活”；已失效的账号仍需通过官网重新登录并用扩展 1.0.3 重新导入 Cookie，程序不会再丢弃成功续签得到的新 Cookie。
