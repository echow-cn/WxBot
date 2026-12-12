# 变更记录

本文件按时间倒序记录每次修正，提交说明同样使用中文。

## 2026-12-12

### 本地向量检索增强（P2）
- 新增 `embed.py`：本地 CPU 中文向量编码，模型 `bge-base-zh-v1.5` int8 ONNX（约 98MB，768 维），`bge-small-zh-v1.5`（512 维）作为兜底；懒加载、失败返回 `None` 不抛错，检索链路自动降级到纯关键词。
- `memory.db` 新增 `vec(kind,ref,room,dim,v,mtime)` 表，话题段与事实各存一份归一化向量；`consolidate()` 写段/写事实时同步写向量。
- 检索改为混合打分：关键词分 + 语义分（`SEM_MIN=0.38`，`SEM_W=14`，按 bge-base int8 实测分布设定），无关键词命中的条目也能靠语义进入候选；组装上下文时关键词命中者优先，纯语义命中补位，避免语义把字面命中挤掉。
- 话题扩展：命中的话题段内按语义相关度补 4 条事实，细节类问题（尺寸、型号、金额）能带出同段其它事实。
- 向量矩阵按 `(kind, room)` 缓存 30 秒，稳态单次上下文组装约 17–19ms（首次含模型加载 290ms）；写新向量后缓存自动失效。
- 新增命令 `memory vec [群名|all]`：给历史话题段/事实回填向量，可反复增量执行。
- 新增 `deploy/vendor.sh`：容器内一键准备 numpy / onnxruntime / tokenizers 与向量模型（走华为云 PyPI 镜像 + ModelScope，含下载完整性校验），`install.sh` 在模型缺失时自动调用。
- 实测（30 个问题）：纯关键词 25/30=83% → 混合 28/30=93%；原 P1 验收集 95%→100%，其中"老刘的车哪天不能开"靠语义救回；换说法集 60%→80%。
- 已知边界：纯口语指代（"那个挂件的长宽高"）和"提问→规则回复"类映射仍可能漏召回，留给 P3 人物卡/别名与规则卡。
- 运行时依赖装在 `/config/wxbot/vendor`、模型在 `/config/wxbot/models`，均随 `/config` 持久化，重建代码不受影响。

### 分层持久记忆（P1）
- 新增 `recall.py`：在消息库之上建三层——`episode`（话题段）、`fact`（事实）、`profile`（群画像），全部落在同一个 `var/memory.db`，重启不丢。
- 切段规则：段内最多 40 条、跨度超过 6 小时即切段，避免稀疏群聊碎成一两条一段；不足 4 条的尾段留到下次合并。
- 每段用低温度抽取模型归纳 `summary / keywords / members / facts`，事实按 `主体+属性` 去重，新值覆盖旧值。
- 画像：从事实与成员名单归纳群规则、成员职责与长期话题。
- 新增 `ai_reply.extract()`：低温度、只输出 JSON 的抽取通道，与对话通道分离。
- 回复上下文改为分层拼装：群约定与长期话题 → 已知事实 → 相关事件 → 原文片段 → 最近群聊，按 `memory_budget` 裁剪。
- 巩固自动化：auto-reply 后台每 10 分钟增量巩固一批（120 条），凌晨 3 点那一轮最多追平 8 批。
- 新增命令 `memory build / recall / layers`。
- 实测：全量 2248 条消息 100% 覆盖，65 段话题、305 条事实、21 条画像；20 个换说法问题召回 19 个（95%），检索耗时 5ms 级。

### 群记忆上下文（替代全量聊天记录）
- 新增 `memory.py`：群消息全量落库（`var/memory.db`），按 `room + local_id` 去重；`msg_fts` 建 trigram 索引。
- 回复时不再把整段群聊记录交给模型，改为按预算拼装「本群长期记忆 + 相关历史片段 + 最近群聊」，默认 1500 字符，可用 `memory_budget` 调整。
- 每群滚动摘要：新增满 60 条触发一次，用回答通道压缩成要点留存，`upto_id` 标记已压缩位置。
- 新增 `names.py`：从 `contact.db` 解出 wxid 对应的备注/昵称（内存缓存 6 小时，不落盘），上下文里不再出现裸 wxid。
- 消息入库统一清洗：剥掉 `wxid:
` 前缀与 `@[發]` 标记、去损坏字符、多行压单行、上下线播报不入库。
- 新增命令 `memory stats` / `memory backfill N`，可把快照里最近 N 条历史补进记忆库。
- 新增配置 `memory_db`、`memory_budget`；`WXBOT_MEMORY_DB` 可覆盖库路径。

### 定时任务权限
- 新增 `task_admins` 配置（wxid 白名单），群内定时任务指令只对 `y.`（`wxid_ruere5udey9a22`）和机器人 `[發]`（`sn-forever`）开放。
- 身份取自消息库 `Name2Id` 的真实 `real_sender_id`，不解析正文自称，改昵称无法绕过；未授权者只收到“仅限管理员使用”，任务表不变。
- 白名单为空即全员禁止；支持 `WX_TASK_ADMINS` 环境变量覆盖；命令行 `task` 子命令不受影响。

### 部署脚本修复
- `deploy/install.sh` 的 `docker cp` 在目标目录已存在时会套一层 `config/config`，导致新配置不生效；改为 `config/.` 形式并清理历史嵌套目录。
- 容器内切 `mode=local` 的 `docker exec` 缺少 `-i`，heredoc 未生效（一直静默失败）；补 `-i`。

### 重复回复修复
- 根因：`fast_send` 在消息库确认失败时重新输入文本再发一次，而第一次实际已发出，导致同一条 @ 被回两次。
- 确认失败后改为读输入框：已清空即视为发送成功；文本仍在输入框时只补一次回车，绝不重新输入。
- 新增同群同内容 60 秒去重指纹（`var/send_fp.json`）；修复 `_fp_check` 在刚发过时返回 `0.0` 被当成"没发过"的问题。
- `wx_auto_reply` 改为先登记 `replied` 再发送，进程中途被杀也不会对同一条消息重复回复。

### 发送性能
- `input_text` 里的 `xclip -o` 会 fork 常驻等待新 selection owner，单次卡到 45 秒超时；统一加 `timeout`，单条发送从 50 秒降到约 7 秒。

### 定时任务
- 新增 `scheduler.py`：`daily` / `once` / `interval` / `cron` 四类任务的增删改查、启停、手动触发。
- 群内支持自然语言建/删/改/查任务，CLI 支持 `python3 -m wxbot task ...`。
- 接入 `auto-reply` 每轮轮询，错过超 15 分钟不补发，发送失败退避 5 分钟，避免刷屏。
- 支持 `--prompt` 由 AI 每次生成不同文案；支持 `--at-all` 前置 `@所有人`。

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
