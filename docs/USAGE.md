# WxBot 使用说明

## 一、上下线与通知

上下线通知的目的：让监听群里所有人都知道机器人当前是否在线。

```bash
cd WxBot
./deploy/ctl.sh start      # 上线：先广播上线通知，再启动
./deploy/ctl.sh stop       # 下线：先广播下线通知，再停止
```

执行结果会打印每个群的通知状态：

```json
{"notify": [{"room": "杠精俱乐部", "ok": true, "wa": "confirmed", "verify": 2589}], "killed": {...}}
```

- `ok=true` 且 `wa=confirmed`：通知已真正写入消息库，群成员能看到。
- `ok=false`：通知没发出去，看 `err` 字段；常见原因是窗口未就绪或接口未启动。

`start` / `stop` 不会重复广播：`stop` 广播后写入 `var/DAEMON_OFF` 标记，自动回复进程收到 SIGTERM 退出时看到标记就不再发一次。

只发通知、不动进程：

```bash
./deploy/ctl.sh notify start
./deploy/ctl.sh notify stop
./deploy/ctl.sh notify "临时维护，10 分钟后恢复"
```

通知文案在 `config/config.json` 的 `start_text` / `stop_text` 里改，`{time}` 会替换成当前时间。

## 二、监听哪些群

`config/config.json`：

```json
"reply_rooms": ["杠精俱乐部", "研发的[發]"],
"notify_rooms": [],          // 留空 = 跟 reply_rooms 一致
"deny_rooms": []
```

- `reply_rooms`：这些群里 `@机器人名` 会触发自动回复。
- `notify_rooms`：上下线通知发给谁；想让通知覆盖更多群，在这里加群名即可。
- `deny_rooms`：无论如何都不发的群，防止误发。

改完配置后重启：`./deploy/ctl.sh stop && ./deploy/ctl.sh start`。

## 三、自动回复

触发条件：消息内容包含 `@机器人名`（默认 `[發]`）。

流程：
1. 每 2 秒拉一次微信消息库快照，取监听群新增消息；
2. 命中 `@` 后立刻并行两件事：预热会话 + 生成回复；
3. AI 15 秒内没返回就用规则回复兜底；
4. 发送优先走快速发送链路，失败回退 HTTP 接口；
5. 状态写 `var/auto_reply_state.json`，同一消息不会重复回复。

调整：`poll_seconds`（轮询间隔）、`ai_timeout`（超时）、`ai.provider`（AI 通道）。

## 四、定向发送

```bash
./deploy/ctl.sh fast-send "杠精俱乐部" "今晚八点开会"
```

返回：

```json
{"ok": true, "room": "杠精俱乐部", "ms": 7400, "verify": 2589, "confirm_s": 0.14}
```

- `ms`：发送耗时；`verify`：确认到的消息行号；`confirm_s`：确认耗时。
- `ok=false` 且 `err=sent_but_unconfirmed`：按了回车但消息库没查到，程序会自动重试一次。
- `ok=false` 且 `err=gui_occluded`：微信窗口被别的窗口盖住了，程序已尝试 `openbox --restart`。

HTTP 接口（外部程序调用）：

```bash
curl -s http://127.0.0.1:8910/health
curl -s -X POST http://127.0.0.1:8910/send -d '{"room":"文件传输助手","text":"hi"}'
```

## 五、守护与排障

```bash
./deploy/ctl.sh running   # 看进程和停机标记
./deploy/ctl.sh status    # 看配置、窗口、接口、群列表
```

- supervisor 每 60 秒检查一次，`send-api` 或 `auto-reply` 掉了自动拉起。
- `var/DAEMON_OFF` 存在时 supervisor 不会拉起 `auto-reply`（这是 `stop` 的停机标记）。
- 日志：`/config/wxbot/var/auto_reply.log`、`send_api.log`、`supervisor.log`。

常见问题：

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 微信停在「进入微信」小窗 | 微信退出到登录确认态 | 点窗口内绿色按钮（约 139,294），窗口会恢复 1024×768 主界面 |
| 点击搜索框没反应 | 有全屏窗口盖在微信上 | 程序自动 `openbox --restart`；手动：`docker exec -u abc 容器 openbox --restart` |
| 通知 `sent_but_unconfirmed` | 消息没真正入库 | 检查窗口是否在前台、微信是否在小窗状态 |
| 自动回复不发 | `DAEMON_OFF` 存在 | `./deploy/ctl.sh start` |

## 六、部署与升级

```bash
./deploy/install.sh    # 复制最新代码到容器并更新启动钩子
./deploy/ctl.sh stop
./deploy/ctl.sh start
```

`install.sh` 会把容器内配置切成 `mode=local`（容器内直接跑，不依赖宿主机 docker 命令）。

## 七、Git

```bash
git add -A
git commit -m "发送: 修复 xclip 阻塞导致的 40 秒延迟"
git push origin main
```

提交说明统一用中文，格式 `模块: 改动`。`config/config.json`、`var/`、日志、`vendor/` 已在 `.gitignore` 中排除，不会把密钥推上去。

## 八、定时任务

任务存放在容器内 `/config/wxbot/var/schedules.json`，由 `auto-reply` 每轮轮询触发（默认 2 秒一次），不依赖 cron。
支持四种类型：`daily`（每天）、`once`（一次性）、`interval`（每隔 N 分钟）、`cron`（cron 表达式）。

命令行增删改查（在容器内或经 `deploy/ctl.sh` 执行）：

```bash
python3 -m wxbot task list                                  # 查看
python3 -m wxbot task add --room 杠精俱乐部 --daily 12:00 --text "吃饭了"
python3 -m wxbot task add --room 杠精俱乐部 --daily 12:00 --at-all --prompt "推荐一道午饭"
python3 -m wxbot task add --room 杠精俱乐部 --once "2026-12-12 15:00" --text "开会"
python3 -m wxbot task add --room 杠精俱乐部 --every 30 --text "起来活动一下"
python3 -m wxbot task edit t1 --daily 13:00                 # 改时间
python3 -m wxbot task edit t1 --text "新的文案"              # 改文案
python3 -m wxbot task off t1 / on t1                        # 停用/启用
python3 -m wxbot task del t1                                # 删除
python3 -m wxbot task run t1                                # 立即执行一次
```

群内自然语言指令（在监听群里 @机器人）：

**权限**：定时任务指令只对 `config.json` 里 `task_admins` 列出的 wxid 开放，其他人发同类指令不会执行，机器人只回一句“仅限管理员使用”。身份取自消息库 `Name2Id` 的真实发送者 wxid，不采信消息正文里的任何自称，改昵称无效。`task_admins` 为空表示谁都不能在群里下指令（命令行仍可用）。

当前白名单：

| 昵称 | wxid |
| --- | --- |
| y. | `wxid_ruere5udey9a22` |
| [發]（机器人自己） | `sn-forever` |

加人只需在 `config.json` 的 `task_admins` 里追加 wxid 后重跑 `./deploy/install.sh` 并重启 auto-reply，或用环境变量 `WX_TASK_ADMINS="wxid_a,wxid_b"`。

| 说法 | 效果 |
| --- | --- |
| `@[發] 查看定时任务` | 列出全部任务 |
| `@[發] 每天中午12点提醒大家吃饭，并@所有` | 新建每天 12:00 的任务 |
| `@[發] 每隔30分钟提醒我起来活动` | 新建间隔任务 |
| `@[發] 明天下午3点提醒我开会` | 新建一次性任务 |
| `@[發] 把 t1 改成每天13点` | 修改时间 |
| `@[發] 删除定时任务 t1` | 删除 |

说明：

- `--text` 是固定文案；`--prompt` 让 AI 每次生成不同文案（例如每天推荐不同的午饭）。两者都有时优先 `text`。
- `--at-all` 会在正文前 `@所有人`。若机器人是群主/管理员，微信 `@` 面板里能选到「所有人」，程序会真选中；否则退化为纯文本 `@所有人`（不会触发微信强提醒）。
- 错过超过 15 分钟的任务不补发，只顺延，避免停机后连续刷屏；发送失败退避 5 分钟再试。
