# keywordBot / ForumWatch v2

轻量自用的通用公开消息监控器。Python + SQLite，个人 Telegram 会话负责监听，Bot 负责通知，同时支持任意公开 RSS/Atom。原有 NodeSeek/Linux.do 双源去重、待发送队列、重试、断线补拉继续保留。

## 新功能

- **跟随订阅（默认）**：定期同步你已经加入的公开 Telegram 频道与公开超级群组。自行订阅/退出频道，不需要修改程序或重启容器。
- **白名单**：只监听自己已加入、且列在配置里的公开频道/群组。黑名单优先，支持公开用户名、`https://t.me/username`、`sources` 显示的数字频道 ID。
- 普通 Telegram 文本/媒体说明文字也可命中规则，不再要求出现 NodeSeek/Linux.do 原帖链接。链接直接指向原 Telegram 公开消息。
- 任意公开 RSS/Atom 订阅源、默认规则和每个来源独立覆盖规则。配置修改自动读取，错误配置保留上一次有效版本。
- 通用 Telegram 消息按频道 ID + 消息 ID 去重，RSS 按来源 + GUID/链接去重；内置 NS/L 帖子仍按论坛 + topic ID 合并 TG 和 RSS。
- 默认每 60 秒同步 Telegram 订阅；新加入或重新启用的频道从同步时最新消息建立游标，不会群发历史通知。已启用的来源依旧断线补拉、持久去重。

## 从 v1 升级（保留原有会话和通知历史）

1. 先备份旧项目文件、`.env`、旧 `config.toml` 和 Docker 的 `state` 数据卷。**不要运行 `docker compose down -v`**。
2. 把新版项目文件覆盖到原来用来执行 Docker Compose 的项目目录，保留原来的 `.env` 和同一个 Compose 项目名。不要重新创建新项目的同名数据卷来代替旧卷。
3. 合并原 config.toml 中你自行设置的关键词/规则到新版 **`config/config.toml`**。配置文件现在位于一个只读挂载的目录中，支持编辑器原子保存；旧根目录的 config.toml 不再是 Docker 的配置来源。
4. 新版预设为 `mode = "follow"` 和 `include_groups = true`。如果不希望一开始监控所有公开订阅，将 mode 改为 `whitelist` 或先填写 blacklist。
5. 在原目录运行：

```bash
docker compose up -d --build
docker compose logs -f monitor
```

已有有效的个人 Telegram session 和 Bot 配置通常可直接沿用，不必重新登录。如果 session 已失效，按首次部署步骤重新登录。旧数据库结构和 NS/L 游标无需迁移。

## 首次部署

1. `cp .env.example .env && chmod 600 .env`。
2. 用 @BotFather 建 Bot；向自己的 Bot 发 /start，再在自己的设备上通过 Bot API 的 getUpdates 查找自己的 chat.id。将 BOT_TOKEN 和 CHAT_ID 写入 .env。不要把 token 贴给别人或写进 Git。
3. 若开启 Telegram 监听，向 https://my.telegram.org 申请 API_ID、API_HASH，写入 .env；使用自己的 Telegram 账号订阅希望监控的公开频道/群组。程序不会自动加入。
4. 编辑 `config/config.toml`。
5. `docker compose build`
6. 首次执行 `docker compose run --rm monitor login`，在自己的终端输入手机号、验证码及可能的两步验证密码。如果只使用 RSS，配置 `monitor.telegram = false`，跳过这一步。
7. `docker compose up -d`
8. `docker compose logs -f monitor`

查看当前已经同步到运行实例的来源和近期处理情况：

```bash
docker compose exec monitor python monitor.py sources
docker compose exec monitor python monitor.py stats
```

## 配置说明

编辑 `config/config.toml`。示例：

```toml
[telegram]
mode = "follow"                # follow 或 whitelist
include_groups = true          # false = 只监听公开广播频道
allowlist = ["nodeseekc", "linux_do_channel"]
blacklist = ["@examplechannel"]
sync_interval = 60
reconcile_batch = 10

[feeds]
NS = "https://rss.nodeseek.com/"
L = "https://linux.do/latest.rss"
LET = "https://lowendtalk.com/categories/offers/feed.rss"

[rules.default]
keywords = ["VPS", "hosting", "restock", "补货", "优惠"]
exclude = ["expired"]
regex = []
giveaways = false

[rules."tg:examplechannel"]
keywords = ["VPS", "restock"]

[rules."rss:let"]
keywords = ["VPS", "KVM", "offer"]
```

- `mode = "follow"` 时 allowlist 不限制来源；`whitelist` 时才限制为名单与实际订阅的交集。blacklist 两种模式都生效。公开超级群组必须开启 include_groups。无需把通知 Bot 加入商家频道。
- Telegram 来源名单只会读取拥有公开用户名、账号已加入的公开频道/超级群组。私聊、Bot 对话、无公开用户名的私有群组/频道均不会纳入，程序不会尝试入群或搜集非公开消息。
- RSS 的名字保持稳定，NS/L 用于原来的论坛双源。自定义例如 LET、论坛名，规则键使用 `rss:let`（小写）。
- 默认规则 `rules.default` 会被继承，每个来源可以按字段覆盖。内置论坛使用原 `rules.NS`、`rules.L`；Telegram 可额外使用 `rules."tg:username"` 或 `rules."tg:数字ID"`。优先级：默认 → 原论坛（如适用）→ 频道 ID → 频道用户名。注意：NS/L 的 RSS 仍按论坛规则处理。
- keywords: 任意文字匹配（忽略英文大小写）；regex: Python 正则表达式；categories: 精确分区名称；authors: 精确作者名（仅有公开源提供时）；giveaways: 匹配抽奖等文字；exclude: 排除词优先。
- 规则、白/黑名单、RSS 列表自动热更新，通常约 10–70 秒内生效。同步耗时、Telegram 限流和网络异常可能增加延迟。**如果在启动前把 Telegram 总开关关闭，之后想开启需要重启。**
- 新规则只适用于后续收到或再次由来源报告的内容，不重扫全部历史。已经排队的通知不会因修改名单而自动撤消。
- 通用消息只处理文字/媒体说明，图片 OCR、视频内容识别、Discord 和全网 Telegram 搜索不在本版范围内。

## 无密钥预演与测试

```bash
# 仅 RSS，不发送真实通知；使用独立 dry.sqlite
docker compose run --rm monitor run --dry-run --rss-only
# 另一个终端查看
docker compose run --rm monitor stats --dry-run
docker compose run --rm monitor sources --dry-run
```

本地离线测试：

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

测试使用模拟 Telegram 客户端、HTTP MockTransport 和临时 SQLite，无需实际账号、密钥或外部网络。真实 Telegram 连接、RSS 可用性、Docker 镜像构建、Telegram 推送均需要部署者在自己的环境验证。

## 可靠性和边界

- 保留每个已启用频道的持久游标。实时消息不推进历史补拉游标，断线后仍可恢复；不能保证恢复已撤回消息、服务端超过可访问历史的内容。新订阅在首次发现前发布的内容不回溯。
- 历史对账默认每 120 秒分批（每次最多 10 个频道），按轮转方式恢复；大量频道的全量补拉会变慢。Telegram FloodWait 按服务端要求等待，RSS 遇 403/429/503 退避，不绕过访问限制。
- 自定义源的 GUID 或链接变更可能形成新的记录。不同自定义来源之间不强行合并，避免误将不同消息视为同一条。
- TG 发送成功才标记 sent；网络超时若远端已接收而本地没收到确认，极少数情况可能重复。运行实例应只有一个。
- SQLite 默认保存公开匹配与未匹配文字记录、规则/游标及投递队列；长期运行请定期备份、检查容量。无需 Redis。
- 程序不会自动发帖、回帖、签到、抽奖或加入群组，不会访问私聊或私人频道。
- 个人 session 等于登录凭据。仅在自己信任的 VPS 运行，保护 .env 和 Docker state 卷；不要公开 data 或 log。Bot 通知目的地固定使用 CHAT_ID。Docker 非 root 且无需入站端口。
- 如果只需要频道公告、不需要群聊，将 include_groups 设为 false，可明显减少消息量。
