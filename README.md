# MUSE2API

MUSE2API 是一个自托管的 Muse 网页接口网关，对外提供 OpenAI 兼容的对话、图像和视频接口，并提供账号池、账号独立代理、会话保活、任务队列和媒体管理功能。运行时由 Chromium 访问 muse.ai，因此部署机器需要能够运行 Chromium 并访问 muse.ai。

> 本项目与 Muse / Meta 无隶属关系。使用前请自行准备并登录 Muse 账号，并遵守 Muse 服务条款和所在地法律法规。

## 当前版本与部署基线

- 当前版本：`1.6.19`
- Docker 运行时：Python 3.11、Chromium、FFmpeg
- 默认镜像：`ghcr.io/hetun925/muse2api:1.6.19`
- 默认服务端口：`18610`
- 仓库内 `docker-compose.yml` 已按本仓库部署方式配置：
  - 固定镜像 `ghcr.io/hetun925/muse2api:1.6.19`
  - 固定仓库 `MUSE2API_REPOSITORY=hetun925/muse2api`
  - 固定 `MUSE2API_MANAGED_DEPLOYMENT=1`
  - 挂载 `./data:/app/data`
  - 挂载 `./data/profiles:/root/muse2api-profiles`
- 托管模式会关闭管理页中的在线代码升级，避免覆盖当前镜像版本。升级时请拉取或重建镜像，再重建容器。
- `Dockerfile` 使用阿里云 Debian apt 源和清华 PyPI 源，可在国内网络及飞牛 NAS 环境构建。

## 部署

### 方式一：Docker Compose（与当前仓库配置一致）

需要 Docker Engine / Docker Desktop 和 Compose v2。服务器需要能够访问 GitHub、GHCR 以及 `muse.ai`。

1. 克隆仓库并准备环境变量：

   ```bash
   git clone https://github.com/hetun925/muse2api.git
   cd muse2api
   cp .env.example .env
   ```

   Windows CMD 可使用 `copy .env.example .env`。

2. 编辑 `.env`，至少设置自己的管理密钥：

   ```dotenv
   MUSE2API_KEY=m2a_请替换为自行生成的随机密钥
   ```

   不要把默认示例值用于公网部署，也不要提交 `.env`。

3. 如果 GHCR 镜像包为私有，先登录 GHCR：

   ```bash
   docker login ghcr.io -u hetun925
   ```

   密码位置填写具有 `read:packages` 权限的 GitHub Personal Access Token。镜像包公开时可跳过此步。

4. 拉取镜像并启动：

   ```bash
   docker compose pull
   docker compose up -d
   docker compose ps
   ```

   查看日志：

   ```bash
   docker compose logs -f muse2api
   ```

5. 访问管理面板：

   ```text
   http://<服务器地址>:18610/admin
   ```

   打开 `/admin` 后，在页面中的 API Key 输入框填写 `MUSE2API_KEY`。不要把带 `?key=` 的地址写入浏览器书签、日志或聊天记录，因为查询参数可能进入访问日志。

API Base URL 为 `http://<服务器地址>:18610/v1`。

#### 当前 Compose 的配置范围

当前 `docker-compose.yml` 只从 `.env` 替换以下变量：

- `MUSE2API_KEY`
- `MUSE2API_IMAGE`

容器内的 `MUSE2API_PUBLIC_BASE`、`MUSE2API_REPOSITORY`、`MUSE2API_MANAGED_DEPLOYMENT` 和三个超时值在 Compose 的 `environment` 中直接写死。`MUSE2API_CONCURRENCY`、`MUSE2API_REF_IMAGE_LOCAL_FILES` 等变量即使写入 `.env`，也不会自动传入容器。

需要调整这些变量时，请在 `docker-compose.yml` 的 `environment` 列表中显式增加条目，例如：

```yaml
environment:
  - MUSE2API_KEY=${MUSE2API_KEY:-}
  - MUSE2API_CONCURRENCY=1
  - MUSE2API_PUBLIC_BASE=https://api.example.com
```

宿主机端口同样在 Compose 的 `ports` 中配置，当前为 `18610:18610`。如需修改宿主机端口，请修改冒号左侧的值，而不是只修改 `.env` 中的 `MUSE2API_PORT`。

#### 数据持久化与备份

Compose 使用两个绑定挂载：

- `./data:/app/data`：账号、任务、生成媒体、下载临时文件、缩略图等。
- `./data/profiles:/root/muse2api-profiles`：Chromium Profile。

容器重建不会删除这两个目录。备份时请同时备份整个 `./data` 目录；其中 `accounts.json` 含有登录 Cookie 和可能的代理认证信息，必须限制访问权限。停止并重建容器时不要加 `-v`，也不要手动删除 `data/`。

#### 更新镜像

当前部署通过镜像更新，不在容器内直接覆盖代码：

```bash
docker compose pull
docker compose up -d --force-recreate
```

默认镜像标签是 `1.6.19`。如需固定其他版本，可在 `.env` 中设置：

```dotenv
MUSE2API_IMAGE=ghcr.io/hetun925/muse2api:1.6.19
```

升级后，管理页仍会读取 `hetun925/muse2api` 的版本信息，但在 `MUSE2API_MANAGED_DEPLOYMENT=1` 下不会执行面板内代码升级。

### 方式二：从本仓库源码构建镜像

如需修改代码后自行构建，可先将 `.env` 中的镜像名改为本地标签：

```dotenv
MUSE2API_IMAGE=muse2api:local
```

然后构建并重建容器：

```bash
docker compose build --build-arg BUILD_SHA=$(git rev-parse HEAD)
docker compose up -d --force-recreate
```

`BUILD_SHA` 会写入镜像环境变量，用于管理页区分当前构建提交。源码构建仍使用 Compose 中已设置的托管部署参数。

使用 `muse2api:local` 这类本地标签后，后续更新应重新执行 `docker compose build`，而不是拉取该本地标签。

### 方式三：Linux 源码部署（Ubuntu / Debian）

适用于需要直接运行 Python 进程、使用 systemd 管理服务的部署。

1. 安装系统依赖：

   ```bash
   sudo apt-get update
   sudo apt-get install -y git chromium ffmpeg fonts-wqy-zenhei python3 python3-pip python3-venv
   ```

2. 克隆本仓库并安装 Python 依赖：

   ```bash
   sudo git clone https://github.com/hetun925/muse2api.git /opt/muse2api
   sudo chown -R "$USER":"$USER" /opt/muse2api
   cd /opt/muse2api
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env
   ```

3. 编辑 `.env`。使用 Nginx 反向代理时建议只监听本机：

   ```dotenv
   MUSE2API_KEY=m2a_请替换为自行生成的随机密钥
   MUSE2API_HOST=127.0.0.1
   MUSE2API_PORT=18610
   MUSE2API_CHROMIUM=/usr/bin/chromium
   MUSE2API_REPOSITORY=hetun925/muse2api
   MUSE2API_MANAGED_DEPLOYMENT=1
   ```

   - `MUSE2API_REPOSITORY` 应显式指向 `hetun925/muse2api`，避免版本检查使用程序内置的默认仓库。
   - `MUSE2API_MANAGED_DEPLOYMENT=1` 会禁止管理页覆盖源码，适合手工执行 Git 更新的部署。需要保留面板内更新能力时可设为 `0`。
   - 如果直接对外监听，可将 `MUSE2API_HOST` 设为 `0.0.0.0`，并自行配置防火墙。
   - 如使用 snap 版 Chromium，请将 `MUSE2API_CHROMIUM` 改为实际路径，例如 `/snap/bin/chromium`。

4. 直接启动测试：

   ```bash
   source venv/bin/activate
   python -m uvicorn app:app --host 127.0.0.1 --port 18610
   ```

5. 使用 systemd 运行：

   仓库提供 `deploy/muse2api.service` 模板。模板默认使用用户 `ubuntu`、目录 `/opt/muse2api`、Chromium 路径 `/snap/bin/chromium`，并以 `0.0.0.0:18610` 启动。复制前请按实际用户、路径和监听地址修改：

   ```bash
   sudo cp deploy/muse2api.service /etc/systemd/system/muse2api.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now muse2api
   sudo systemctl status muse2api
   ```

6. 反向代理：

   `deploy/nginx.example.conf` 提供了 Nginx 示例。生产反向代理至少应设置：

   - `client_max_body_size 200M`
   - `proxy_read_timeout 600s`
   - `proxy_send_timeout 600s`
   - `proxy_buffering off`

   这些设置用于支持大素材上传、长时间生图和流式对话。反向代理层可以再设置独立的下游 API Key，避免把 `MUSE2API_KEY` 直接交给不可信调用方。

7. 源码更新：

   ```bash
   cd /opt/muse2api
   git pull --ff-only
   source venv/bin/activate
   pip install -r requirements.txt
   sudo systemctl restart muse2api
   ```

   更新前请备份 `.env` 和 `data/`。如果设置了 `MUSE2API_MANAGED_DEPLOYMENT=1`，管理页不会替您执行上述操作。

### 方式四：Windows 10 / 11 源码部署

需要 Python 3.10 或更高版本，以及 Chrome 或 Edge。

1. 克隆本仓库并创建虚拟环境：

   ```bat
   git clone https://github.com/hetun925/muse2api.git
   cd muse2api
   python -m venv venv
   venv\Scripts\python.exe -m pip install -r requirements.txt
   copy .env.example .env
   ```

2. 编辑 `.env`：

   - 设置 `MUSE2API_KEY`。
   - 仅本机使用时建议设置 `MUSE2API_HOST=127.0.0.1`；`.env.example` 默认是 `0.0.0.0`，会监听局域网接口。
   - 如自动探测不到浏览器，设置 `MUSE2API_CHROMIUM=C:\Program Files\Google\Chrome\Application\chrome.exe` 或 Edge 的实际路径。
   - 设置 `MUSE2API_REPOSITORY=hetun925/muse2api`。需要禁止管理页覆盖源码时设置 `MUSE2API_MANAGED_DEPLOYMENT=1`。

3. 使用控制脚本启动：

   ```bat
   deploy\windows\muse2api.bat start
   deploy\windows\muse2api.bat status
   deploy\windows\muse2api.bat restart
   deploy\windows\muse2api.bat stop
   deploy\windows\muse2api.bat log
   ```

   双击 `deploy\windows\muse2api.bat` 也可以打开菜单。脚本会读取 `.env` 中的 `MUSE2API_PORT`、`MUSE2API_CDP_PORT`、`MUSE2API_HOST`、`MUSE2API_PROFILE_ROOT` 和 `MUSE2API_KEY`。

4. 管理面板：

   ```text
   http://127.0.0.1:18610/admin
   ```

   控制脚本启动时会自动打开带 `?key=` 的本机管理地址。对外分享截图或日志前请移除其中的密钥；也可以直接打开 `/admin` 后手动输入 Key。

Windows 控制脚本会校验端口占用进程和浏览器 Profile，避免停止其他程序。多个源码实例同时运行时，请为每个实例设置不同的 `MUSE2API_PORT`、`MUSE2API_CDP_PORT` 和 `MUSE2API_PROFILE_ROOT`。默认 Profile 根目录是 `%USERPROFILE%\muse2api-profiles`。

## 账号导入

账号导入只负责把浏览器中的 `muse.ai` 登录 Cookie 保存到本服务。导入成功不代表上游会话仍然有效，完成后请在管理页点击账号的“测试”。

### Chrome / Edge 扩展

仓库内置扩展位于 `extension/`，当前版本为 `1.0.3`。也可以在管理面板中下载当前实例打包的扩展。

1. 打开 `chrome://extensions` 或 `edge://extensions`，启用开发者模式。
2. 选择“加载已解压的扩展程序”，选中仓库中的 `extension/` 目录。
3. 在同一个浏览器中登录 [muse.ai](https://muse.ai/) 并进入聊天主界面。
4. 打开扩展，填写本服务地址和 `MUSE2API_KEY`。
5. 点击“读取并导入”。
6. 回到管理页点击账号“测试”。如果返回 `401`，先确认该账号能在官网正常登录，再重新导入 Cookie；如果返回 `403`，检查账号权限、服务器出口网络和代理。

无痕 / InPrivate 窗口使用时，需要在扩展详情中允许该扩展在无痕模式运行。每个浏览器个人资料需要分别加载或更新扩展。

### Tampermonkey 脚本

脚本位于 [tools/muse2api_cookie_importer.user.js](tools/muse2api_cookie_importer.user.js)，当前版本为 `1.1.2`。安装 Tampermonkey 后，可从本仓库原始文件地址安装：

```text
https://raw.githubusercontent.com/hetun925/muse2api/main/tools/muse2api_cookie_importer.user.js
```

安装后打开已登录的 `muse.ai` 页面，在悬浮面板中填写服务地址和 Key，再执行导入。`hatch_sess` 是必需的会话 Cookie；缺少它时应先完成官网登录。

### 账号独立代理

在管理面板的账号池中可以为每个账号单独设置 HTTP、SOCKS5 或 SOCKS5h 代理，并支持用户名和密码认证：

```text
http://proxy.example.com:8080
socks5://proxy.example.com:1080
socks5h://proxy.example.com:1080
```

请先点击“测试连通性”再保存。代理测试会分别返回代理连通性、出口 IP 和 Muse 会话状态。代理连接失败时，账号请求不会自动回退到直连。`127.0.0.1` 指部署服务器自身，不是导入 Cookie 的浏览器所在电脑。VLESS、VMess、HTTPS 代理端点和订阅链接不能直接填写，应先转换为部署服务器可访问的 HTTP 或 SOCKS5 入口。

## API

### 鉴权与基础端点

API Base URL：

```text
http://<服务器地址>:18610/v1
```

除健康检查和媒体文件路由外，API 需要携带管理密钥：

```http
Authorization: Bearer <MUSE2API_KEY>
```

`/v1/messages` 还支持 Anthropic 客户端常用的：

```http
x-api-key: <MUSE2API_KEY>
```

基础端点：

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 进程健康检查 |
| `GET` | `/readyz` | 当前启用账号数和浏览器状态 |
| `GET` | `/v1/models` | 可用模型列表 |
| `GET` | `/v1/media/{filename}` | 读取已生成的图片或视频，不要求 API Key |

`/v1/media/*` 不鉴权，公网部署时应通过反向代理限制访问来源，或不要把媒体路径直接暴露给不可信网络。

模型入口：

- 对话：`muse-spark`
- 图像：`muse-image`、`muse-image-2.0`
- 视频：`muse-video`、`muse-video-2.0`

常用第三方模型名会映射到上述 Muse 通道，具体列表以 `GET /v1/models` 返回为准。

### 对话

支持：

- `POST /v1/chat/completions`
- `POST /v1/responses`
- `POST /v1/messages`（纯文本，不支持结构化工具调用）

示例：

```bash
export MUSE2API_KEY="m2a_你的密钥"

curl -X POST "http://localhost:18610/v1/chat/completions" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-spark",
    "messages": [
      {"role": "user", "content": "请用三句话介绍 FastAPI"}
    ],
    "stream": false
  }'
```

`/v1/chat/completions` 和 `/v1/responses` 支持 `image_url` / `input_image` 多模态图片输入。`/v1/messages` 只处理纯文本内容块，不执行 `tools` 定义；请求中的历史 `tool_use` / `tool_result` 会作为文本上下文处理。

`muse.ai` 网页不返回 token 用量，因此默认响应中的 `usage` 为 0。设置 `MUSE2API_ESTIMATE_USAGE=1` 后，对话接口会按字符估算用量，并在响应头返回 `X-Muse2api-Usage: estimated`。该数值只是估算，不是上游计量。

### 图像

同步接口：

- `POST /v1/images/generations`
- `POST /v1/images/edits`

示例：

```bash
curl -X POST "http://localhost:18610/v1/images/generations" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-image-2.0",
    "prompt": "一只穿着宇航服的机械柴犬，电影级光影",
    "size": "16:9",
    "response_format": "url"
  }'
```

`response_format` 支持 `url` 和 `b64_json`。多参考图可以使用 `images` 数组；`/v1/images/edits` 的 multipart 请求可以重复提交同名的 `image`、`video`、`audio`、`file` 字段。

长耗时生图建议使用异步任务：

```bash
curl -X POST "http://localhost:18610/v1/images/tasks" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Idempotency-Key: my-request-001" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-image-2.0",
    "prompt": "雨夜霓虹街道",
    "response_format": "url"
  }'
```

`POST /v1/images/tasks` 成功受理时返回 HTTP `202` 和任务 `id`，随后轮询 `GET /v1/images/tasks/{id}`。相同 `Idempotency-Key` 和相同请求会返回原任务；相同键但请求内容不同会返回 `409`。同步接口传入 `"async": true` 也会切换到同一异步处理。

### 视频

创建任务：

```bash
curl -X POST "http://localhost:18610/v1/videos" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "金色枫叶在微风中飘落，阳光穿过树梢",
    "duration": 20,
    "aspect_ratio": "16:9"
  }'
```

返回任务 `id` 和 `status: "queued"`。轮询状态：

```bash
curl "http://localhost:18610/v1/videos/<task_id>" \
  -H "Authorization: Bearer $MUSE2API_KEY"
```

任务完成后，可通过 OpenAI Videos 兼容路由取回文件：

```bash
curl -L "http://localhost:18610/v1/videos/<task_id>/content" \
  -H "Authorization: Bearer $MUSE2API_KEY" \
  -o output.mp4
```

视频参数：

- `duration`：4–30 秒。
- `aspect_ratio` 或 `size`：`21:9`、`16:9`、`4:3`、`1:1`、`3:4`、`9:16`。
- `model`：`muse-video` 或 `muse-video-2.0`。
- `video_mode`：`edit` 修改参考视频但不续拍，`extend` 从参考视频结尾继续生成。
- 提示词可以使用 `@Image1`、`@Video1`、`@Audio1` 指代参考素材。

`GET` 和 `HEAD /v1/videos/{task_id}/content` 返回 `video/mp4` 文件流。

### 参考素材

图像、图像编辑、图片任务和视频接口均支持参考素材：

| 项目 | 限制 |
|---|---|
| 数量 | 每次最多 10 个，所有字段合计 |
| 单个大小 | 40 MiB |
| 合计大小 | 100 MiB |
| 图片 | jpg、png、gif、webp、heic、heif、avif |
| 视频 | mp4、mov、webm、3gp；时长不超过 120 秒 |
| 音频 | mp3、wav、m4a、ogg、flac、aac、opus |
| 文档 | pdf、doc、docx |

JSON 请求可使用 `images`、`videos`、`audios`、`files` 字段，每项支持 URL、Data URL、Base64，或包含 `url` / `video_url` / `audio_url` 的对象。视频任务中如果第一个素材是图片，该图片作为主要起始画面。

默认安全策略会拒绝服务器本地路径和内网 / 本机 URL。需要把本服务生成的媒体作为参考素材时，请先下载后转为 Data URL；公网 URL 和有效的 Data URL / Base64 可以直接使用。仅可信单用户部署才考虑设置：

```dotenv
MUSE2API_REF_IMAGE_LOCAL_FILES=1
MUSE2API_REF_IMAGE_PRIVATE_FETCH=1
```

这两个开关会扩大可读取范围，开启前请确认调用方和网络边界可信。Nginx 反向代理的 `client_max_body_size` 应不低于 `200M`。

## 环境变量

下表列出当前代码支持的常用变量。Docker Compose 的变量传递范围见前文说明。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MUSE2API_KEY` | 留空时自动生成 | 管理面板与 API 鉴权密钥；生产环境应显式设置 |
| `MUSE2API_IMAGE` | `ghcr.io/hetun925/muse2api:1.6.19` | Compose 镜像标签，可由 `.env` 覆盖 |
| `MUSE2API_REPOSITORY` | Compose 中为本仓库 | 版本检查与面板更新使用的 `owner/repo` |
| `MUSE2API_REPO_REF` | `main` | 版本检查使用的分支或引用 |
| `MUSE2API_MANAGED_DEPLOYMENT` | Compose 为 `1`，代码默认 `0` | 设为 `1` 时禁止面板内升级代码 |
| `MUSE2API_HOST` | 代码和 Docker 为 `0.0.0.0` | 监听地址；Windows 脚本未配置时使用 `127.0.0.1` |
| `MUSE2API_PORT` | `18610` | 服务监听端口 |
| `MUSE2API_PUBLIC_BASE` | 空 | 对外访问地址前缀；留空时管理页根据当前访问地址生成 |
| `MUSE2API_CHROMIUM` | 自动探测 | Chromium / Chrome 可执行文件路径；Docker 中为 `/usr/bin/chromium` |
| `MUSE2API_CDP_PORT` | `19210` | 内部 CDP 调试端口 |
| `MUSE2API_PROFILE_ROOT` | `~/muse2api-profiles` | Chromium Profile 根目录；Docker 中为 `/root/muse2api-profiles` |
| `MUSE2API_CONCURRENCY` | 代码默认 `8`，`.env.example` 为 `2` | 最大并发生成任务数；当前 Compose 不会自动传入此变量 |
| `MUSE2API_IMAGE_TIMEOUT` | `240` | 生图超时，单位秒 |
| `MUSE2API_VIDEO_TIMEOUT` | `600` | 生视频超时，单位秒 |
| `MUSE2API_CHAT_TIMEOUT` | `300` | 对话超时，单位秒 |
| `MUSE2API_BUSY_RETRIES` | `3` | 上游报告服务过载、503 或暂时不可用时额外重试次数 |
| `MUSE2API_BUSY_RETRY_DELAY` | `20` | 忙重试前等待秒数 |
| `MUSE2API_BUSY_RETRY_MIN_REMAINING` | `180` | 剩余生成时间不足时不再重试 |
| `MUSE2API_VIDEO_HEDGE` | `1` | 近期出现过载时，视频可同时在两个空闲账号生成，先完成者生效；`0` 关闭 |
| `MUSE2API_VIDEO_HEDGE_WINDOW` | `1200` | 过载后保持并行生成的秒数 |
| `MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT` | `5` | 第二路等待空闲账号的最长秒数 |
| `MUSE2API_REF_IMAGE_LOCAL_FILES` | `0` | 设为 `1` 时允许读取服务器本地参考文件 |
| `MUSE2API_REF_IMAGE_PRIVATE_FETCH` | `0` | 设为 `1` 时允许下载内网 / 本机参考 URL |
| `MUSE2API_ESTIMATE_USAGE` | `0` | 设为 `1` 时对对话接口估算 `usage` |
| `MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS` | `0` | 设为 `1` 时也对管理页中禁用的账号执行保活 |
| `MUSE2API_DOWNLOAD_TEMP_TTL` | `7200` | 临时下载目录保留秒数，最小 600 |
| `MUSE2API_MEDIA_RETENTION_DAYS` | `0` | 媒体文件自动清理天数；`0` 表示不自动清理 |

## 运行与维护

### 健康检查

```bash
curl http://127.0.0.1:18610/healthz
curl http://127.0.0.1:18610/readyz
```

`/readyz` 会返回启用账号数和浏览器进程状态。账号 Cookie 失效、上游 `401`、上游 `403` 或代理不可达需要分别排查，不能只根据进程存活判断可用。

### 数据与隐私

- 账号 Cookie、任务记录、媒体文件和 Chromium Profile 保存在本地 `data/` 或系统 Profile 目录。
- 程序没有内置第三方遥测；运行时会访问 `muse.ai`、所配置的账号代理，并在版本检查时访问 GitHub。
- `data/accounts.json` 包含敏感凭据。备份、日志和问题反馈中不要公开 Cookie、API Key、代理密码或带密钥的管理页地址。
- 删除账号或媒体前确认已完成备份；删除 `data/profiles` 会使浏览器 Profile 重新初始化。

### 常见问题

- **管理页提示未登录或接口返回 401**：确认输入的 `MUSE2API_KEY` 与容器环境变量一致，且不要使用带旧 `?key=` 参数的缓存页面。
- **账号测试返回 401**：先在官网确认账号可登录，再通过扩展重新导入。续签失败时查看管理页中的 One-Tap 诊断信息。
- **账号测试返回 403**：检查账号权限、服务器出口地区、代理节点和上游限制；不要只反复重导 Cookie。
- **浏览器启动失败**：确认 Chromium / Chrome 可执行文件存在，并检查 `MUSE2API_CHROMIUM`、`MUSE2API_PROFILE_ROOT` 的权限。
- **视频缩略图不显示**：源码部署需要安装 `ffmpeg`；Docker 镜像已经包含 FFmpeg。
- **容器重建后账号状态丢失**：确认 `./data:/app/data` 和 `./data/profiles:/root/muse2api-profiles` 两个挂载都存在。

### 离线检查

仓库包含不依赖真实账号的回归脚本。安装依赖和 Chromium 后，可从仓库根目录运行：

```bash
python tools/build_admin.py --check
python tests/test_session_persistence.py
python tests/test_release_integration.py
python tests/test_muse_v2_models.py
python tests/test_ref_image_safety.py
```

Windows PowerShell 运行 Python 测试前建议设置 `$env:PYTHONUTF8='1'`，避免默认 GBK 解码导致测试脚本读取 UTF-8 文件失败。涉及真实 Chromium 的测试可能还需要设置 `MUSE2API_CHROMIUM`。JavaScript 测试可使用：

```bash
node tests/test_admin_api_error_messages.mjs
node tests/test_extension_cookie_store.mjs
```

## 项目结构

```text
app.py                      FastAPI 接口、管理 API 和任务入口
engine.py                   Chromium 页面驱动与 Muse 交互
store.py                    账号、任务与媒体元数据存储
config.py                   环境变量与运行配置
proxy.py                    账号独立代理支持
generation_timing.py        任务排队与生成计时
thumbnails.py               视频缩略图生成
admin.html                  管理面板构建产物
web/                        管理面板源码
extension/                  Chrome / Edge Cookie 导入扩展
tools/muse2api_cookie_importer.user.js  Tampermonkey 导入脚本
docker-compose.yml          Docker Compose 部署配置
Dockerfile                  镜像构建文件
deploy/                     systemd、Nginx 与 Windows 控制脚本
tests/                      离线与浏览器回归测试
data/                       本地持久化数据目录
```

## 联系方式

项目定制二次开发需求可联系。

邮箱：[845259223@qq.com](mailto:1844025705@qq.com)

## 赞助支持

本项目长期开放广告赞助合作，欢迎品牌 / 产品投放，你的支持是持续更新的动力！

## 许可证

本项目使用 [MIT License](LICENSE)。
