# astrbot_plugin_music_together

网易云音乐、QQ 音乐与 Apple Music 三平台「一起听歌」独立网页与 AstrBot 同步插件。

启用插件后会在独立端口提供一个支持桌面端与移动端的听歌网页，支持**自由切换网易云音乐 / QQ 音乐 / Apple Music 并自动记住上次使用的平台**，将当前平台、播放歌曲、进度、近期操作记录与正在唱到的歌词实时注入对话上下文，同时提供完整 LLM 工具链让 AI 查进度、切平台、搜歌、点歌切歌、暂停/继续、调整音质与开启推荐漫游。

## 功能特性

- **三平台自由切换 & 记忆上次平台**
  - 支持「网易云音乐」、「QQ 音乐」与「Apple Music」三平台，网页顶部和 AI 工具均可一键切换
  - 切换时自动保存各平台独立的播放队列、当前曲目、播放进度与循环模式，下次打开默认恢复上次使用的平台
  - 三平台各自独立管理登录态，互不覆盖
  - 检测到链接解析插件时，支持自动跟踪同步其保活刷新的网易云 / QQ 音乐 Cookie，避免凭证过期掉试听
- **独立同步网页播放器（FastAPI + WebSocket）**
  - 动态封面氛围背景、桌面端布局与移动端自适应界面
  - 实时滚动歌词（支持双语翻译歌词、**三平台逐字歌词同步渲染**：网易云 YRC / QQ 音乐纯 Python QRC 解密 / Apple Music TTML 逐字时间戳，支持跨平台智能补全逐字歌词与精确行结束时间、间奏/尾奏过渡及点击歌词跳转进度）
  - 网易云支持二维码扫码与手动粘贴 Cookie（`MUSIC_U`）登录；QQ 音乐支持 QQ 扫码、自动续签与手动粘贴网页 Cookie（`uin` + `qm_keyst`）登录；Apple Music **原生开箱支持纯 Python Widevine L3 网页 Token 模式**（任意系统/架构零二进制依赖，粘贴 `media-user-token` 即可完整播放 256kbps AAC 并同步资料库、歌单、歌词与红心），亦可选配本地原生无损引擎解锁 24bit/192kHz ALAC 无损/Hi-Res 流式解密
  - 支持在线搜歌、个人歌单、每日推荐 / 每日30首、私人漫游 / 猜你喜欢、**持续生效的相似漫游**（切歌后保持选中状态，队列播完自动继续按相似曲风补歌，再次点击退出；Apple Music 支持官方单曲相似电台、个人专属/发现电台交替漫游、专属推荐歌单与随机模式跨轮自动续播）
  - 支持**红心收藏状态同步与切换**：自动读取当前账号“我喜欢”列表高亮红心按钮，点击收藏、再次点击取消红心并实时同步操作日志
  - **三平台独立音质体系**：网易云支持超清母带 / 沉浸环绕声 / 高清环绕声 / Hi-Res / SQ 无损 / 极高 / 较高 / 标准；QQ 音乐支持臻品母带 / 臻品全景声 / Hi-Res / SQ 无损 / HQ 高品质 / 标准 / 流畅；Apple Music 支持高解析度无损（24bit/192kHz ALAC）/ 无损（24bit/48kHz ALAC）/ 高质量（AAC 256kbps），无权限或无对应音源时自动降级至最高可用完整音质
  - 内置后端音频流代理（支持 Range 分片拖动、本地解密文件直出与各平台独立 Referer），解决浏览器跨域与鉴权播放限制
  - **长效登录保护门卫**：启用访问锁后提供独立登录页与「记住这台设备」签名 HttpOnly Cookie（最长 365 天，向下兼容 HTTP Basic Auth），并支持签发临时流凭证 `_mt_token`（`/api/stream-token`）供原生下载器/移动端在无 Cookie 时鉴权拉流；改密后旧设备凭证自动失效
  - **本机曲库与零服务器持久化下载**：支持将音频与滚动歌词直存到浏览器本地 IndexedDB（`mt_device_music_library_v1`）或移动端本地目录（支持批量下载与自定义音质），不占用服务器磁盘空间；播放本机曲目时仍可与服务端同步进度与滚动歌词
  - **断线冻结、缓冲防误切与下一首预加载**：客户端断线或缓冲卡顿时冻结服务端估算进度、禁止越权自动切歌；临近播完自动预加载下一首音源与逐字歌词（随机模式下与实际切歌目标保持一致）
  - **服务端音频缓存自动清理**：支持配置 Apple Music 解密音频缓存过期时长（`audio_cache_ttl_hours`）与最大保留曲目数（`audio_cache_max_files`），自动清理过期缓存与孤儿元数据并保护正在播放的曲目，设置台提供一键清理按钮
- **操作日志与对话实时感知**
  - 自动读取对应 QQ 用户的实时昵称作为网页端操作者显示名（支持自动抓取最近私聊对象 QQ 昵称、按指定 QQ 号读取或手动覆写，适合多人部署）
  - 自动在 LLM 请求前注入当前平台、当前曲目、播放进度、近期操作记录、自定义句数的附近歌词与队列概览
  - 网页端提供「听歌视角」实时预览，支持在线自定义提示词模板、前后歌词句数、操作日志保留时长与 Bot 可见日志窗口
  - 支持开启「仅私聊注入」，避免在群聊中泄露私人听歌状态
- **AI 听歌工具链**
  - `music_together_status`：查询当前平台、实时播放状态、进度、歌词、队列与网页链接
  - `music_together_search`：在当前或指定平台（`netease` / `qq` / `apple`）搜索歌曲
  - `music_together_play`：按歌名或歌曲 ID 点歌（立即播放 / 插播下一首 / 加入队列），支持指定平台并自动切换
  - `music_together_control`：切换平台、播放、暂停、上一首、下一首、切到指定序号、调进度、切音质、切循环模式、开关自动推荐与队列管理
  - `music_together_recommend`：开启私人漫游/猜你喜欢、每日推荐/每日30首、相似漫游、追加推荐、列出/播放个人歌单
- **AstrBot WebUI 插件设置页**
  - 内置设置台视图，可直接查看当前平台与登录状态、打开播放器并修改端口、默认平台、按平台动态联动的音质档位、网页操作者 QQ 昵称绑定、操作日志与视角模板、服务端音频缓存过期策略与一键清理、保活 Cookie 同步与访问锁

## 安装方式

### 方式一：在 AstrBot 面板中通过仓库地址安装

在 AstrBot 插件市场选择「通过 Git 仓库安装」，填入本仓库地址：

```text
https://github.com/jjf1126/astrbot_plugin_music_together
```

### 方式二：手动放置插件目录

将本仓库克隆或解压到 AstrBot 的 `data/plugins/astrbot_plugin_music_together` 目录，并安装依赖：

```bash
pip install -r requirements.txt
```

重启或重载插件即可。

## 主要配置项

可在 AstrBot 插件配置页、内置「一起听歌设置台」或听歌网页「听歌视角」弹窗中修改：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `web_port` | `7230` | 独立网页播放器监听端口 |
| `web_host` | `0.0.0.0` | 监听地址，仅本机访问可改为 `127.0.0.1` |
| `public_base_url` | `""` | 可选外部访问地址（如反向代理域名或 `http://IP:端口`） |
| `auth_enabled` | `false` | 是否启用网页外层访问密码锁（支持记住设备 Cookie 与 Basic Auth，公网暴露时建议开启） |
| `auth_username` | `""` | 开启访问锁后的用户名 |
| `auth_password` | `""` | 开启访问锁后的密码 |
| `web_actor_qq` | `""` | 网页操作者对应的 QQ 号（留空自动读取最近私聊 QQ 昵称） |
| `web_actor_name_override` | `""` | 网页操作者显示名称覆写（可选，留空自动使用 QQ 昵称） |
| `auto_inject_context` | `true` | 是否自动向对话注入当前平台、歌曲与实时歌词 |
| `inject_when_paused` | `true` | 暂停时是否仍保留最近播放状态 |
| `private_chat_only_inject` | `true` | 是否仅在私聊中注入一起听歌状态 |
| `action_log_retention_minutes` | `1440` | 操作日志本地保留时长（分钟，0 为不按时间清理） |
| `bot_visible_log_minutes` | `30` | Bot 听歌视角中可见的近期操作记录时长（分钟） |
| `bot_visible_log_max_items` | `10` | Bot 听歌视角最多展示的操作记录条数 |
| `lyric_context_before` | `2` | 听歌视角当前歌词向前显示的句数 |
| `lyric_context_after` | `2` | 听歌视角当前歌词向后显示的句数 |
| `custom_context_prompt` | `""` | 自定义听歌状态提示词模板（留空使用内置默认模板） |
| `default_platform` | `netease` | 默认音乐平台（`netease` / `qq` / `apple`）；切换后会自动记住上次使用的平台 |
| `default_quality` | `lossless` | 默认首选音质级别（按平台自动映射并在无权限时自动降级） |
| `auto_recommend_enabled` | `true` | 队列播完后是否默认开启自动推荐续播 |
| `import_cookie_from_link_parser` | `true` | 检测到链接解析插件时是否自动跟踪同步其保活的网易云 / QQ 音乐 Cookie |
| `use_plugin_data_dir` | `true` | 将登录态与队列保存在 `data/plugin_data/astrbot_plugin_music_together`，更新插件不丢数据 |
| `audio_cache_ttl_hours` | `24` | 服务端 Apple Music 音频缓存自动清理时长（小时，0 为不按时间清理） |
| `audio_cache_max_files` | `24` | 服务端 Apple Music 音频缓存最多保留曲目数（0 为不限数量） |

## 常用指令

- `/music panel`：查看一起听歌网页链接、当前平台登录状态与当前播放概览

## Apple Music 两种播放模式说明

1. **跨平台开箱即用模式（推荐，零额外二进制）**：
   - 适用于 **Linux x86_64 / arm64、Windows、macOS、Docker** 等所有环境，无需部署任何外部程序。
   - 在浏览器登录 [music.apple.com](https://music.apple.com) 后，按 F12 在 Application → Cookies 中复制 `media-user-token`，填入播放器右上角「Apple 登录 → 粘贴 media-user-token」。
   - 插件内置纯 Python Widevine L3 解密引擎，自动拉取并解密完整 **256kbps AAC** 曲目，同时完整支持个人资料库歌单、单曲相似电台、私人/发现电台动态漫游、TTML 逐行歌词与红心同步。
2. **原生无损引擎模式（可选，进阶）**：
   - 若服务器为 Linux arm64 且希望播放 **ALAC 无损（16bit/44.1kHz ~ 24bit/48kHz）或 Hi-Res 高解析度无损（24bit/192kHz）**，可自备 Apple Music Wrapper 运行环境放于插件目录 `data/apple_wrapper/rootfs` 并安装 `ffmpeg`。启用后插件会自动优先走无损通道，未部署时无缝回退到上述 Widevine 256kbps AAC 通道（本仓库不含任何专有二进制或个人登录凭据）。

## 隐私与免责声明

- 本仓库不包含任何个人账号、Cookie、Token、密码或私密配置；登录后生成的凭据与队列仅保存在你本地的插件数据目录。
- 本项目仅供个人学习与交流使用，音乐数据与音源版权归网易云音乐、QQ 音乐、Apple Music 及相关版权方所有，请遵守相应平台服务条款。

## License

MIT
