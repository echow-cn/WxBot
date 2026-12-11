# 变更记录

本文件按时间倒序记录每次修正，提交说明同样使用中文。

## 2026-12-11

### 项目整理
- 把原先散落在多个会话目录、多个容器里的脚本合并为统一项目 `WxBot`，源码集中在 `src/wxbot/`。
- 新增 `settings.py` 统一配置（环境变量 > config.json > 默认值），移除脚本内的容器名、数据库密钥、群名、端口等硬编码。
- 新增 `runtime.py` 抽象 docker / local 两种运行方式，同一套代码既能在宿主机跑，也能在微信容器内跑。
- 部署收敛为「微信客户端 + WxBot 同容器」，提供 `deploy/install.sh`、`deploy/ctl.sh`、`docker-compose.yml`。

### 上下线通知
- 新增 `notify.py`：`start` / `stop` / 自定义文本广播到所有监听群。
- 自动回复启动时异步发上线通知，收到 SIGTERM/SIGINT 时发下线通知。
- 新增 `ops.py`：一键上下线，先广播再启停进程；用 `var/DAEMON_OFF` 标记避免下线通知重复发送。
- 修正通知成功判定：只有消息库确认入库才算成功，`sent_but_unconfirmed` 改为失败并回退 HTTP 接口。

### 发送链路
- `fast_send` 增加未确认重试：首次确认失败后重新定位会话并重发一次。
- 输入方式改为剪贴板粘贴（base64 → `/tmp/_wxt.txt` → `xclip` → `ctrl+v`），中文与表情更稳。
- 修复 `xclip` 后台化导致的 40 秒阻塞：改回前台管道（实测 5ms 返回），单条发送从 96 秒降到约 7.4 秒。
- 新增窗口遮挡检测 `_ensure_foreground`：点击位置被别的窗口盖住时先尝试置前，仍失败则 `openbox --restart`。
- 修正搜索框坐标（约 123,55）与搜索结果第一条坐标（约 y=160）。
- 移除不可靠的草稿校验：当前微信版本不把普通输入写入 `SessionTable.draft` / `SessionDraft`，改以消息库回读作为唯一确认依据。

### 运维
- 新增 `keeper.py` supervisor，每 60 秒自愈发送接口与自动回复。
- 新增 `status.py` 状态汇总与 `ctl.sh` 宿主机控制脚本。
- 清理宿主机旧进程（`wx_auto_reply.py`、`wx_send_api.py`、`wx_send_api2.py`、`wx_send_api3.py`）与旧 crontab 守护任务。
- 已验证：上线通知、下线通知在两个监听群均为 `confirmed`；supervisor 杀掉自动回复后能自动拉起。
