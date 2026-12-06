# flowmusic-cli

[English](./README.md) | 简体中文

[![CI](https://github.com/Eleven1111/flowmusic-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/Eleven1111/flowmusic-cli/actions/workflows/ci.yml)

面向 **Google Flow Music**（`https://www.flowmusic.app`）的轻量级 Python CLI 与 MCP Server。项目沿用 [`gflow-cli`](https://github.com/ffroliva/gflow-cli) 的工程规范（真实 Chrome OAuth 初始化、`ProfileLease` 跨进程文件锁、防重复扣费的 `SubmitAttempt`、统一 `--json` 输出信封以及 `--no-spend` MCP 安全策略），同时充分利用 Flow Music 的纯 HTTP Supabase + REST/SSE 协议栈——日常命令无需常驻浏览器，也无需触发 reCAPTCHA。

## 核心特性

- **一次 Chrome 登录，日常纯 HTTP 运行**：支持通过当前活跃 Chrome（PKCE OAuth）、独立 Playwright 配置或直接导入 `refresh_token` 完成一次认证；后续日常命令全部走纯 HTTP/SSE 并自动轮换 Token。
- **完整音乐生成与编辑链路**：支持文生音乐（`Lyria 3.5` / `Lyria 3 Pro` / `Lyria 4`）、对话式 Producer 创作、分轨提取（stems）、翻唱/续写/局部替换（`cover` / `extend` / `replace`）、音频上传与 MP3/WAV 下载，以及音频裁剪（`trim`）。
- **媒体库与视频管理**：支持零积分搜索、收藏、作品元数据与隐私管理、对话记录、歌单管理，以及作品视频渲染、短视频生成与 MV 媒体库查询。
- **26 个工具的 MCP Server（`mcp>=2.0.0`）**：开箱即用的 stdio MCP 服务，适配 Claude Desktop / Cursor / Antigravity，提供 `--no-spend` 模式一键隐藏所有消耗积分/配额的工具。
- **Agent 友好与防误扣费**：支持多 Profile 隔离（`0600` 权限 + `ProfileLease` 跨进程锁）、阶段追踪的 `SubmitAttempt`（请求发出后绝不自动重发）与结构化 `--json` 信封。

## 安装

### 前置依赖与推荐环境

- **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)
- **ego 浏览器（[`ego lite`](https://lite.ego.app/)）与 `ego-browser` skill** *（Agent 辅助登录与浏览器协作的依赖项，强烈建议所有用户提前安装）*：
  - **安装 ego 浏览器（`ego lite`）**：前往 [https://lite.ego.app/](https://lite.ego.app/) 下载安装并完成首次引导（引导过程中可一键导入现有 Chrome/Google 登录态，同时会自动将 `ego-browser` 命令注册到 `PATH`）。
  - **安装 `ego-browser` skill**：在你的 AI Agent / IDE（Antigravity、Claude Code、Cursor 等）中安装并启用 `ego-browser` skill。
  - **为什么建议安装**：`flowmusic-cli` 在日常纯 HTTP 运行前需要完成一次 Google OAuth PKCE 登录。安装 **ego 浏览器**与 **`ego-browser` skill** 后，AI Agent 可直接复用你已登录的 Google 会话协作完成授权握手（`flowmusic auth login --start --no-open` → 在 ego 浏览器完成授权 → `flowmusic auth login --code <CODE>`），避免无头浏览器风控拦截或手动抓取 Token。
  - **验证 ego 浏览器已就绪**：
    ```bash
    command -v ego-browser
    ego-browser skill
    ```
  > 说明：如果你不通过 Agent 操作，也仍支持使用本机 Google Chrome 手动完成登录（`flowmusic auth login`）、`--method isolated-chrome` 或直接通过 `flowmusic auth import-token` 导入 Token。

### 安装 `flowmusic-cli`

```bash
git clone https://github.com/Eleven1111/flowmusic-cli.git
cd flowmusic-cli
uv sync --extra dev

# 安装全局 `flowmusic` 与 `flowmusic-mcp` 命令：
uv tool install -e .
flowmusic --version
```

### 下一步：完成一次性登录

- **推荐方式（ego 浏览器 + `ego-browser` skill）**：执行 `flowmusic auth login --start --no-open`，由 Agent 通过 `ego lite` 打开授权链接完成 Google OAuth，再执行 `flowmusic auth login --code <CODE>` 完成绑定。
- **本机手动登录**：直接执行 `flowmusic auth login`，在浏览器完成授权后粘贴页面显示的授权码即可。

登录完成后执行 `flowmusic auth status` 验证会话（后续所有日常命令均为纯 HTTP 调用，不再依赖浏览器）。

## 快速开始

```bash
# 1. 通过当前活跃的 Google Chrome 完成一次性登录（PKCE OAuth）
flowmusic auth login

# 或使用非交互式两步 PKCE / 独立 Playwright 浏览器 / 导入 refresh_token：
flowmusic auth login --start
flowmusic auth login --code <CODE>
flowmusic auth login --method isolated-chrome
flowmusic auth import-token

# 2. 验证会话并查看账号、积分、模型与作品库（纯 HTTP，无需浏览器）
flowmusic auth status
flowmusic me
flowmusic credits
flowmusic models
flowmusic list --limit 10

# 3. 生成歌曲（`Lyria 3.5` / `Lyria 3 Pro` / `Lyria 4`）并自动下载 MP3
flowmusic generate "warm lo-fi beats for midnight coding" --instrumental --bpm 85 --out-dir ./out

# 4. 对话式 Producer 创作模式
flowmusic chat "Make an acoustic indie folk song about autumn rain in Tokyo" --download --out-dir ./out

# 5. 分轨提取、二次创作（`cover` / `extend` / `replace`）、上传与下载
flowmusic stems <clip-id> --out-dir ./stems
flowmusic cover <clip-id> --strength 0.5 -i "acoustic jazz piano trio" --out-dir ./out
flowmusic extend <clip-id> --seconds 30 --out-dir ./out
flowmusic replace <clip-id> --region 12:24 -i "bright brass solo" --out-dir ./out
flowmusic upload-audio ./track.mp3 --json
flowmusic download <clip-id> --format wav --out-dir ./out

# 6. 搜索、收藏、作品元数据、对话记录与歌单管理（0 积分）
flowmusic search "lofi piano" --limit 10
flowmusic search "jazz" --type playlists --limit 10
flowmusic favorites --limit 10
flowmusic clip update <clip-id> --title "Midnight Sketch" --privacy unlisted
flowmusic clip favorite <clip-id>
flowmusic clip preference <clip-id> liked
flowmusic conversations list --limit 10
flowmusic conversations show <conversation-id>
flowmusic conversations rename <conversation-id> "Tokyo Rain Drafts"
flowmusic playlists list --kind mine
flowmusic playlists list --kind featured
flowmusic playlists create "Late Night Focus" --privacy private
flowmusic playlists update <playlist-id> --name "Focus v2" --privacy unlisted
flowmusic playlists add <playlist-id> <clip-id>
flowmusic playlists remove <playlist-id> <clip-id>
flowmusic playlists favorite <playlist-id>
flowmusic playlists show <playlist-id>
flowmusic playlists delete <playlist-id> --yes

# 7. 作品视频渲染、MV 媒体库、社交短视频与音频裁剪（v0.4）
flowmusic video clip <clip-id> --preset modern --out ./clip.mp4
flowmusic video quota
flowmusic video list --limit 20
flowmusic video show <video-id>
flowmusic video social <clip-id> --length 15
flowmusic trim <clip-id> --start 0 --end 10 --title "Intro Hook" --out-dir ./out
```

## MCP Server（`mcp>=2.0.0`）

```bash
# 为 Claude Desktop / Cursor / Antigravity 启动 stdio MCP 服务：
flowmusic mcp run
flowmusic-mcp

# 隐藏所有消耗积分/配额的工具（`generate`, `chat`, `stems`, `edit`, `create_social_video`, `trim_clip`）：
flowmusic mcp run --no-spend
```

共暴露 26 个 MCP 工具：
- 只读 / 搜索 / 媒体库 / 媒体工具（20 个，始终可用）：`flowmusic_auth_status`、`flowmusic_credits`、`flowmusic_models`、`flowmusic_list_clips`、`flowmusic_get_clips`、`flowmusic_download_audio`、`flowmusic_upload_audio`、`flowmusic_search`、`flowmusic_favorites`、`flowmusic_update_clip`、`flowmusic_list_conversations`、`flowmusic_get_conversation`、`flowmusic_rename_conversation`、`flowmusic_list_playlists`、`flowmusic_get_playlist`、`flowmusic_manage_playlist`、`flowmusic_render_clip_video`、`flowmusic_social_video_quota`、`flowmusic_list_music_videos`、`flowmusic_get_music_video`
- 消耗积分/配额的工具（6 个，开启 `--no-spend` 时隐藏）：`flowmusic_generate_song`、`flowmusic_chat_generate`、`flowmusic_split_stems`、`flowmusic_edit_song`、`flowmusic_create_social_video`、`flowmusic_trim_clip`

## 多 Profile 与 Agent 调用

- 所有命令均支持 `--profile <name>`，会话按 Profile 隔离存储在 `~/Library/Application Support/flowmusic-cli/profiles/<name>/session.json`（权限 `0600`），可通过环境变量 `FLOWMUSIC_CLI_HOME` 自定义根目录。
- 所有 CLI 命令均支持 `--json`，返回稳定可解析的结构化信封（`{"ok": true, ...}` 或 `{"ok": false, "error": {"type", "detail", "charged", "retryable", "next_action"}}`）；MCP 调用失败时统一标记 `isError: true`。

## 架构概览

- `src/flowmusic_cli/session.py` — 从 `www.flowmusic.app` 动态发现 Supabase 配置、解码分片/`base64-` 编码的 `@supabase/ssr` Cookie、`0600` 原子化持久化以及 GoTrue `refresh_token` 轮换。
- `src/flowmusic_cli/auth_chrome.py` — 一次性真实 Chrome OAuth 登录（`channel="chrome"` + 反 webdriver 标识）与 `import-token` 兜底方案。
- `src/flowmusic_cli/profile_lease.py` — 跨进程操作系统级文件锁（`fcntl.flock` / `msvcrt.locking`），防止并发刷新 `refresh_token` 发生冲突。
- `src/flowmusic_cli/submit_policy.py` — 阶段追踪的 `SubmitAttempt`：一旦生成类 POST 请求字节离开客户端，绝不自动重试。
- `src/flowmusic_cli/payloads.py` — 纯函数式配方与请求体构建器（`CoverSong`、`ExtendSection`、`ReplaceSection`、Lyria 4 编辑计划）、分轨 base64 校验与 MIME 推断。
- `src/flowmusic_cli/operations.py`、`library_ops.py`、`video_ops.py` 与 `client.py` — 纯 HTTP 异步 `httpx` 客户端（`/__api/` REST、multipart 音频上传、SSE 流式解析、搜索/收藏/对话/歌单、作品视频渲染、MV 媒体库、社交短视频、裁剪与原子化下载）。
- `src/flowmusic_cli/cli_helpers.py`、`cli_auth.py`、`cli_library.py`、`cli_video.py`、`cli.py` — Click CLI 命令层。
- `src/flowmusic_cli/mcp_server.py`、`mcp_library.py` 与 `mcp_video.py` — `MCPServer` stdio 服务（26 个工具），包含 stdout 隔离、`--no-spend` 策略与 `isError` 失败标记。

## 设计理念

- **日常纯 HTTP，Chrome 仅用一次**：Flow Music 底层基于 Supabase Auth 与 `/__api/` REST/SSE，完成初始 PKCE OAuth 握手后无需常驻浏览器。
- **架构级防重复扣费**：所有写入/生成类 POST 请求受阶段追踪的 `SubmitAttempt` 保护（请求发出后绝不自动重发），且 `--no-spend` 可一键移除所有消耗积分/配额的 MCP 工具。
- **面向 Agent 的稳定契约**：每条 CLI 命令均提供统一 `--json` 信封（`ok`、`error.type`、`charged`、`retryable`、`next_action`），每次 MCP 失败均置位 `isError=True`，会话文件在跨进程 `ProfileLease` 锁保护下强制 `0600` 权限。

## 目录结构

```text
flowmusic-cli/
├── LICENSE
├── README.md
├── README.zh-CN.md
├── pyproject.toml
├── src/flowmusic_cli/
│   ├── auth_chrome.py      # 一次性活跃/独立 Chrome PKCE OAuth 登录
│   ├── cli.py              # Click CLI 根入口
│   ├── cli_auth.py         # `auth` 子命令
│   ├── cli_helpers.py      # 共享 JSON 信封、Rich 表格与 Profile 校验
│   ├── cli_library.py      # `search`、`favorites`、`clip`、`conversations`、`playlists`
│   ├── cli_video.py        # `video` 与 `trim` 子命令
│   ├── client.py           # 异步 httpx 客户端与认证/SSE 传输层
│   ├── config.py           # 配置项、Profile 路径与超时参数
│   ├── errors.py           # 分级异常体系与退出码
│   ├── library_ops.py      # 零积分媒体库 REST Mixin
│   ├── mcp_library.py      # MCP 媒体库工具注册
│   ├── mcp_server.py       # MCPServer stdio 宿主与 `--no-spend` 策略
│   ├── mcp_video.py        # MCP 视频与裁剪工具注册
│   ├── operations.py       # 歌曲生成、分轨、二次创作、上传与下载
│   ├── payloads.py         # 纯函数配方/请求体构建器与 ID 校验
│   ├── profile_lease.py    # 跨进程 refresh_token 文件锁
│   ├── session.py          # 动态 Supabase 配置发现与 0600 持久化
│   ├── sse.py              # 增量式 SSE 解析器
│   ├── submit_policy.py    # 阶段追踪的防重复扣费 SubmitAttempt
│   └── video_ops.py        # 作品视频渲染、MV 媒体库、社交短视频与裁剪
└── tests/                  # 34 个单元测试与 stdio MCP 测试（pytest）
```

## 致谢

- 特别感谢 [`ffroliva/gflow-cli`](https://github.com/ffroliva/gflow-cli) 项目为本项目提供的设计思路与工程范式——包括一次性真实 Chrome OAuth 初始化、跨进程 `ProfileLease` 文件锁、防重复扣费的 `SubmitAttempt` 机制、统一 `--json` 输出信封以及 `--no-spend` MCP 安全策略。

## 开源协议

详见 [LICENSE](./LICENSE)（MIT）。
