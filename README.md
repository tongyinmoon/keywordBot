# ForumWatch

轻量自用 NodeSeek / Linux.do 新帖通知服务。Python + SQLite，支持两个独立公开数据源和 Telegram Bot 推送。不登录论坛、不请求主帖页面、不处理验证码。

- Telegram 频道长连接优先：`@nodeseekc`、`@linux_do_channel`。
- RSS 补充标题/摘要/分类：`https://rss.nodeseek.com/`、`https://linux.do/latest.rss`。
- 以论坛 + topic ID 去重，RSS 新增正文能再次触发规则；源是否出现、过滤原因、发送状态可审计。
- SQLite 持久化待发送队列、自动重试、断线历史补拉、首次启动不批量推送旧帖。
- 单独的 RSS-only 模式，不需要个人 Telegram session。

## 快速部署（Docker Compose）

1. `cp .env.example .env && chmod 600 .env`。
2. 用 @BotFather 建立自己的 Bot，发 `/start` 给它，在本机通过 Bot API 的 getUpdates 查找自己的 chat.id。将 BOT_TOKEN 和 CHAT_ID 写入 .env。不要把 token 贴给别人或写进 Git。
3. 若开启频道监听，向 https://my.telegram.org 申请 API_ID、API_HASH，写入 .env；使用自有 Telegram 账号先订阅两个公开频道。
4. 编辑 config.toml。
5. `docker compose build`
6. 频道模式首次运行 `docker compose run --rm monitor login`，**在自己的终端**输入 Telegram 手机号、验证码及可能的两步验证密码。如果只想使用 RSS，把 config.toml 的 telegram 改为 false，跳过这一步。
7. `docker compose up -d`
8. `docker compose logs -f monitor`
9. `docker compose exec monitor python monitor.py stats` 查看最近 80 条已接收的帖子、数据源、匹配原因和推送结果。关闭或编辑配置后用 `docker compose restart monitor`。

### 配置规则

每个论坛单独配置：

- keywords: 任意文字匹配，忽略英文大小写；regex: Python 正则表达式。
- categories: 精确分区名称，与关键词为 OR；authors: 精确作者名；giveaways: 匹配抽奖等文字。
- exclude: 任意排除词优先；默认不配置避免误伤。
- 分类未知不会凭空推断；纯分区规则等待具有分类的数据补充。订阅源可能只给标签或无法给出真实分区，需在 stats 中查看分类样本后设置。
- 仅处理拥有可识别原帖链接的消息；不会把任意 URL 当成论坛链接。
- 调整规则仅对新收到或再次被源报告的帖子生效，不自动重扫整个历史库。

## 无密钥预演

先创建空 .env（`cp .env.example .env`）。开启 RSS 后：
```bash
docker compose run --rm monitor run --dry-run --rss-only
```
另开终端：`docker compose run --rm monitor stats --dry-run`。这使用独立 dry.sqlite，不推送真实 TG 消息，也不改变生产的去重状态。首次 RSS 成功抓取建立基线；此后才处理新增帖子。若运行频道预演，也需要真实 Telegram 登录会话。

离线测试（不使用任何密钥和网络；先安装 requirements.txt）：
```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

## 可靠性和边界

- RSS 默认 90 秒、条件请求，遇 403/429/503 暂停后退避，不尝试绕过访问限制。Telegram 历史对账默认每 120 秒一批，从持久化游标续传。
- 官方频道及 RSS 的覆盖范围/延迟不能由本程序保证。NS 频道通常只有标题；Linux.do 的受限分区、纯图片消息或源本身缺漏可能无法匹配。RSS 必须在实际 VPS 上验证可用性。
- 断线时依靠频道历史恢复；无法保证被撤回的消息、被两个源同时遗漏的帖子或超出源历史的帖子都能恢复。
- TG 发送成功后才标记 sent。网络超时发生在远端已接受消息但本地尚未收到确认时，可能出现极少数重复通知；Bot API 没有可用的幂等键。
- 出现发送错误时队列退避，不丢弃记录。运行实例应只有一个，不要同时启动多个发送进程。
- 程序不会自动发帖、回帖、签到或参与抽奖，仅提醒。
- 个人 session 等于登录凭据，必须保护 Docker state 卷；.env 和 session 均排除在 Git 和镜像之外。只在自己信任的 VPS 上运行，不公开数据目录。日志避免输出带 token 的 URL。Docker 默认非 root，不需要任何入站端口。
- SQLite 记录默认保留；长期运行请定期备份、检查容量。无需 Redis。
