# WxBot

运行在「云微（WOC）微信客户端容器」里的群机器人与发送服务。整个项目只有**一个容器**：微信客户端与 WxBot 同容器运行，不再有额外的旁挂容器。

## 1. 能力

| 能力 | 说明 |
| --- | --- |
| 上下线通知 | 启动时向所有监听群广播上线通知，停止时广播下线通知，让群里的人知道机器人是否在线 |
| 群内 @ 自动回复 | 轮询微信消息库，命中 `@机器人名` 后调用 AI 生成回复，超时降级为规则回复 |
| 分层持久记忆 | 群消息全量入库，再按段切分抽话题与事实、归纳群画像；回复时按「群约定/事实 → 相关事件 → 原文片段 → 最近群聊」分层召回，重启不丢 |
| 定向发送 | `fast-send` 通过搜索定位会话 → 粘贴 → 回车，发送后回读消息库确认入库 |
| HTTP 发送接口 | `127.0.0.1:8910` 提供 `/send`、`/probe`、`/health`，供外部脚本调用 |
| 自愈守护 | supervisor 每 60 秒检查发送接口与自动回复进程，挂了自动拉起 |
| 一键上下线 | `start` / `stop` 会先广播通知，再启停进程；不会重复广播 |

## 2. 目录结构

```
WxBot/
├── src/wxbot/            # 主程序（Python 包）
│   ├── settings.py       # 配置加载：环境变量 > config/config.json > 默认值
│   ├── runtime.py        # 运行环境抽象：docker 模式 / local（容器内）模式
│   ├── wal_apply.py      # 解密微信加密数据库并合并 WAL，生成可查询快照
│   ├── wx_send_api.py    # HTTP 发送服务 + GUI 操作实现（搜索、粘贴、回车）
│   ├── fast_send.py      # 快速发送：定位会话、发送、回读确认、失败重试
│   ├── notify.py         # 上线 / 下线 / 自定义群通知
│   ├── wx_auto_reply.py  # 自动回复主循环（含上下线通知接入）
│   ├── ai_reply.py       # AI 回复生成（多通道，失败降级规则回复）
│   ├── memory.py         # 记忆底层：消息落库、FTS 索引、关键词召回、最近消息
│   ├── recall.py         # 分层记忆：话题段/事实/画像、夜间巩固、混合检索与上下文拼装
│   ├── embed.py          # 本地向量编码：bge 中文模型 ONNX（CPU，int8）
│   ├── names.py          # 昵称解析：wxid → 备注/昵称（内存缓存，不落盘）
│   ├── answer_providers.py # AI 通道实现（DeepSeek / Ark / Marvis）
│   ├── web_tools.py      # 联网工具：搜索、天气、行情
│   ├── keeper.py         # supervisor：定时自愈
│   ├── ops.py            # 一键上下线（广播 + 启停进程）
│   ├── status.py         # 运行状态汇总
│   └── __main__.py       # 命令行入口
├── config/
│   ├── config.example.json  # 配置模板（入库）
│   └── config.json          # 真实配置（含密钥，不入库）
├── deploy/
│   ├── install.sh        # 把项目装进已有微信容器（一键）
│   ├── ctl.sh            # 宿主机侧控制脚本（exec 进容器执行）
│   ├── wxbot-init.sh     # 容器启动钩子，开机自启 supervisor
│   └── appex_watch.sh    # 关闭 WeChatAppEx 干扰窗口
├── tools/frida/          # 可选的 gadget 注入工具（协议级探索，默认不需要）
├── docs/
│   ├── USAGE.md          # 使用说明
│   └── CHANGELOG.md      # 变更记录（中文）
├── docker-compose.yml    # 全新部署用的一体化编排
└── var/                  # 运行数据：日志、状态、数据库快照（不入库）
```

## 3. 快速开始

### 3.1 已经有微信容器（推荐）

```bash
cd WxBot
./deploy/install.sh                      # 复制代码到容器 /config/wxbot，装启动钩子
./deploy/ctl.sh start                    # 启动（会先发上线通知）
./deploy/ctl.sh status                   # 查看状态
./deploy/ctl.sh stop                     # 停止（会先发下线通知）
```

`install.sh` 默认操作容器 `woc-wx-a2dc896f02`，可用环境变量覆盖：

```bash
WXBOT_CONTAINER=你的容器名 ./deploy/install.sh
```

### 3.2 全新部署

```bash
cp config/config.example.json config/config.json   # 填好密钥、容器名、群名
docker compose up -d
```

`docker-compose.yml` 里微信客户端与 WxBot 在同一个容器：源码挂到 `/config/wxbot/src`，`/custom-cont-init.d/07-wxbot` 负责开机拉起 supervisor。

## 4. 常用命令

在宿主机用 `./deploy/ctl.sh <命令>`，或在容器内用 `python3 -m wxbot <命令>`：

| 命令 | 作用 |
| --- | --- |
| `start` | 上线：先广播上线通知，再拉起 supervisor |
| `stop` | 下线：先广播下线通知，再停止所有进程 |
| `running` | 查看进程与停机标记 |
| `status` | 查看配置、容器、窗口、发送接口、监听群等 |
| `notify start` / `notify stop` | 只广播上线 / 下线通知，不动进程 |
| `notify "自定义内容"` | 向监听群广播自定义内容 |
| `fast-send "群名" "文本"` | 向指定群 / 人发送一条消息 |
| `send-api` | 前台启动 HTTP 发送服务 |
| `auto-reply` | 前台启动自动回复 |
| `memory stats` | 查看群记忆库各群消息数 |
| `memory backfill 200` | 把快照里最近的 200 条历史补进记忆库 |
| `memory build [群名\|all]` | 巩固：切话题段、抽事实、归纳画像（可反复增量执行） |
| `memory recall 群名 问题` | 按问题打印将要注入模型的分层上下文，用于排查召回 |
| `memory layers` | 查看话题段/事实/画像三层数量与向量条数 |
| `memory vec [群名\|all]` | 给历史话题段/事实回填向量（P2 语义检索，可反复增量执行） |
| `supervisor` | 前台启动自愈守护 |

## 5. 配置

优先级：环境变量 > `config/config.json` > 内置默认值。

| 字段 | 说明 |
| --- | --- |
| `mode` | `docker`（宿主机通过 docker exec 操作）或 `local`（容器内运行） |
| `container` | 微信容器名，docker 模式必填 |
| `bot_name` | 机器人在群里的名字，用于匹配 `@` |
| `self_wxid` | 机器人自己的 wxid |
| `reply_rooms` | 需要自动回复的群 |
| `notify_rooms` | 上下线通知要发的群，留空则等于 `reply_rooms` |
| `deny_rooms` | 禁止发送的群（防止误发） |
| `send_port` / `send_url` | HTTP 发送服务端口与地址 |
| `poll_seconds` | 消息轮询间隔（默认 2 秒） |
| `ai_timeout` | AI 生成超时（默认 15 秒），超时用规则回复 |
| `notify_on_start` / `notify_on_stop` | 是否启用上下线通知 |
| `start_text` / `stop_text` | 上下线通知文案，支持 `{time}` 占位 |
| `ai` | AI 通道配置（provider、key、model、base_url） |
| `memory_db` | 群记忆库路径，默认 `var/memory.db`，可用 `WXBOT_MEMORY_DB` 覆盖 |
| `memory_budget` | 单次回复注入的上下文字符预算，默认 1500 |

真实密钥只写在 `config/config.json`，该文件已被 `.gitignore` 排除。

## 6. 排障

| 现象 | 处理 |
| --- | --- |
| 发送返回 `gui_occluded` | 微信窗口被遮挡，程序会尝试 `openbox --restart`，仍失败时手动 `openbox --restart` |
| 微信停在「进入微信」小窗 | 该窗口约 280×380，点绿色按钮（窗口内约 139,294）进入主界面 |
| 发送 `sent_but_unconfirmed` | 消息库没查到新消息，`fast_send` 会自动重试一次；持续失败看窗口是否在前台 |
| `Connection refused`（8910） | send-api 没起，`./deploy/ctl.sh start` 或 `supervisor` 会拉起 |
| 自动回复不动 | 看 `var/auto_reply.log`，确认 `var/DAEMON_OFF` 是否存在（在线状态下不应存在） |

日志位置（容器内）：`/config/wxbot/var/auto_reply.log`、`send_api.log`、`supervisor.log`。

## 7. Git 提交规范

- 每次修正后用中文写提交说明，格式：`模块: 具体改动`，例如 `发送: 修复 xclip 阻塞导致的 40 秒延迟`。
- 只提交源码、配置模板、文档、部署脚本；`config/config.json`、`var/`、日志、`vendor/` 不入库。
- 远程仓库：`git@github.com:echow-cn/WxBot.git`。
- 严禁把任何密钥材料写进仓库或文档：私钥、公钥、密钥路径、Token、数据库密钥一律不入库。推送所用 SSH 密钥由运维侧统一管理，代码与文档中不出现。
