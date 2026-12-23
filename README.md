# astrbot_plugin_music_together

网易云音乐与 QQ 音乐双平台「一起听歌」独立网页与 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 同步插件。

启用插件后会在独立端口提供一个支持桌面端与移动端的听歌网页，支持**自由切换网易云音乐 / QQ 音乐并自动记住上次使用的平台**，将当前平台、播放歌曲、进度与正在唱到的歌词实时注入对话上下文，同时提供完整 LLM 工具链让 AI 查进度、切平台、搜歌、点歌切歌、暂停/继续、调整音质与开启推荐漫游。

## 功能特性

- **双平台自由切换 & 记忆上次平台**
  - 支持「网易云音乐」与「QQ 音乐」双平台，网页顶部和 AI 工具均可一键切换
  - 切换时自动保存各平台独立的播放队列、当前曲目、播放进度与循环模式，下次打开默认恢复上次使用的平台
  - 双平台各自独立管理扫码 / Cookie 登录态，互不覆盖
- **独立同步网页播放器（FastAPI + WebSocket）**
  - 动态封面氛围背景、桌面端布局与移动端自适应界面
  - 实时滚动歌词（支持双语翻译歌词与点击歌词跳转进度）
  - 网易云支持二维码扫码与手动粘贴 Cookie（`MUSIC_U`）登录；QQ 音乐支持 QQ / 微信扫码与手动粘贴网页 Cookie（`uin` + `qm_keyst`）登录
  - 支持在线搜歌、个人歌单、每日推荐 / 每日30首、私人漫游 / 猜你喜欢、相似歌曲漫游与队列播完自动续播
  - 多档音质选择（超清母带 / Hi-Res / SQ 无损 / 极高 / 较高 / 标准），无权限或无对应音源时自动降级至最高可用完整音质
  - 内置后端音频流代理（支持 `Range` 分片拖动与各平台独立 Referer），解决浏览器跨域与鉴权播放限制
  - 可选 HTTP Basic Auth 外层访问密码锁
- **对话实时感知**
  - 自动在 LLM 请求前注入当前平台、当前曲目、播放进度、附近歌词与队列概览
  - 支持开启「仅私聊注入」，避免在群聊中泄露私人听歌状态
  - 网页端提供「听歌视角」预览，随时查看 AI 当前收到的状态上下文
- **AI 听歌工具链**
  - `music_together_status`：查询当前平台、实时播放状态、进度、歌词、队列与网页链接
  - `music_together_search`：在当前或指定平台（`netease` / `qq`）搜索歌曲
  - `music_together_play`：按歌名或歌曲 ID 点歌（立即播放 / 插播下一首 / 加入队列），支持指定平台并自动切换
  - `music_together_control`：切换平台、播放、暂停、上一首、下一首、切到指定序号、调进度、切音质、切循环模式、开关自动推荐与队列管理
  - `music_together_recommend`：开启私人漫游/猜你喜欢、每日推荐/每日30首、相似漫游、追加推荐、列出/播放个人歌单
- **AstrBot WebUI 插件设置页**
  - 内置设置台视图，可直接查看当前平台与登录状态、打开播放器并修改端口、默认平台、音质、访问锁与同步开关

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

可在 AstrBot 插件配置页或内置「一起听歌设置台」修改：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `web_port` | `7230` | 独立网页播放器监听端口 |
| `web_host` | `0.0.0.0` | 监听地址，仅本机访问可改为 `127.0.0.1` |
| `public_base_url` | `""` | 可选外部访问地址（如反向代理域名或 `http://IP:端口`） |
| `auth_enabled` | `false` | 是否启用 HTTP Basic Auth 外层密码锁（公网暴露时建议开启） |
| `auth_username` | `""` | 开启访问锁后的用户名 |
| `auth_password` | `""` | 开启访问锁后的密码 |
| `auto_inject_context` | `true` | 是否自动向对话注入当前平台、歌曲与实时歌词 |
| `inject_when_paused` | `true` | 暂停时是否仍保留最近播放状态 |
| `private_chat_only_inject` | `true` | 是否仅在私聊中注入一起听歌状态 |
| `default_platform` | `netease` | 默认音乐平台（`netease` / `qq`）；切换后会自动记住上次使用的平台 |
| `default_quality` | `lossless` | 默认首选音质级别 |
| `auto_recommend_enabled` | `true` | 队列播完后是否默认开启自动推荐续播 |
| `import_cookie_from_link_parser` | `true` | 首次启动未登录时是否自动复用链接解析插件已保存的 Cookie |
| `use_plugin_data_dir` | `true` | 将登录态与队列保存在 `data/plugin_data/astrbot_plugin_music_together`，更新插件不丢数据 |

## 常用指令

- `/music panel`：查看一起听歌网页链接、当前平台登录状态与当前播放概览

## 隐私与免责声明

- 本仓库不包含任何个人账号、Cookie、密码或私密配置；登录后生成的 Cookie 与队列仅保存在你本地的插件数据目录。
- 本项目仅供个人学习与交流使用，音乐数据与音源版权归网易云音乐、QQ 音乐及相关版权方所有，请遵守相应平台服务条款。

## License

[MIT](./LICENSE)
