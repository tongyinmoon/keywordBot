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

### 在 Telegram 直接管理订阅（推荐）

启动服务后向自己的 Bot 发送 `/start` 或 `/help`，可通过命令菜单管理，不需要 SSH 登录 VPS。

| 命令 | 功能 |
| --- | --- |
| `/add ns 家宽` | 添加 NS 关键词 |
| `/remove ns 家宽` | 移除关键词 |
| `/list` / `/list ns` | 查看全部或指定论坛规则 |
| `/category ns 交易` | 订阅板块 |
| `/uncategory ns 交易` | 取消板块订阅 |
| `/categories l` | 查看观察到的板块名称 |
| `/giveaway l on` / `/giveaway l off` | 抽奖专用匹配开关 |
| `/addregex ns AT&T\|Verizon` | 正则匹配 |
| `/removeregex ns AT&T\|Verizon` | 删除正则 |
| `/author ns 用户名` / `/unauthor ns 用户名` | 订阅 / 取消作者 |
| `/exclude ns 求购` / `/unexclude ns 求购` | 增删屏蔽词 |
| `/and ns category:交易 & kw:AT&T` | 添加 AND 组合规则（两侧留空格的 ` & ` 分隔） |
| `/unand ns category:交易 & kw:AT&T` | 删除组合规则 |
| `/off ns kw:家宽` / `/on ns kw:家宽` | 单条规则暂停/恢复 |
| `/history ns` / `/history ns matched` | 最近 10 帖 / 最近 10 条曾命中帖子 |
| `/pause ns` / `/resume ns` | 暂停 / 恢复新提醒 |
| `/reset ns confirm` | 丢弃该论坛的 Chat 自定义设置，恢复配置文件规则 |
| `/retryfailed ns confirm` | 修复投递问题后，重试死信 |
| `/mode` / `/mode rss` / `/mode dual` | 查看 / 即时切换 RSS-only 与 TG+RSS 双源 |
| `/status` | 查看模式、来源覆盖、当前/历史命中与发送队列统计 |

论坛参数为 `ns` 或 `l`（Linux.do）。所有命令仅接受配置的正数 CHAT_ID 对应的私人聊天发出的本人消息；其他用户和群组无法修改规则。无需 webhook、域名或入站端口。一个 Token 只运行一个轮询实例。

初始规则来自 config.toml；Bot 修改后的论坛规则保存在 SQLite，重启后优先读取已保存的该论坛规则。修改后新收到的帖子立即按新规则处理；不是重扫历史，已发送通知不会撤回。关闭抽奖专用规则不会覆盖普通关键词匹配（例如你主动订阅了“抽奖”）。暂停只影响新匹配事件，已有待发队列可能仍会发送。

发送 /start、/mode 或 /status 会显示常用 Telegram 键盘，包括「双源模式」「RSS 模式」。切换到 RSS-only 会真实取消 MTProto 监听并断开连接；保留已有 session、历史游标和待发队列，切回双源后按游标补拉，正常去重。首次启用双源仍需要填写 API_ID / API_HASH，并在自己的 VPS 上执行 docker compose run --rm monitor login。如果没有设置过账号凭据，要先更新 .env 并重新创建容器（docker compose up -d），之后完成登录。未授权或连接失败时状态会提示，RSS 与 Bot 继续运行。模式写入 SQLite，重启后优先使用已保存的模式；config.toml 的 telegram 用于首次默认模式，--rss-only 或 rss=false 显式启动参数会锁定模式。

版本升级：保留 Compose state 卷，拉取代码后执行 `docker compose up -d --build`；不要执行 `docker compose down -v`，否则会删除订阅数据库和登录 session。

### 配置规则

每个论坛单独配置：

- keywords: 任意文字匹配，忽略英文大小写；regex: Python 正则表达式。
- categories: 精确分区名称，与关键词为 OR；authors: 精确作者名；giveaways: 匹配抽奖等文字。
- exclude: 任意排除词优先；默认不配置避免误伤。
- 分类未知不会凭空推断；纯分区规则等待具有分类的数据补充。订阅源可能只给标签或无法给出真实分区，需在 stats 中查看分类样本后设置。
- 仅处理拥有可识别原帖链接的消息；不会把任意 URL 当成论坛链接。
- 调整规则仅对新收到或再次被源报告的帖子生效，不自动重扫整个历史库。短英文词默认使用 ASCII 词边界正则（兼容中文相邻，例如 ISP家宽）；手动添加的普通关键词仍为子串匹配。已有 SQLite 自定义规则不自动覆盖，可用 /reset ns confirm 恢复启动时加载的配置。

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

- RSS 默认 90 秒、条件请求，遇 403/429/503 暂停后退避，不尝试绕过访问限制。Telegram 历史对账默认每 120 秒一批，从持久化游标续传；批次打满时 2 秒后继续补拉。RSS 的轻微 XML 解析警告若仍有有效条目则继续处理。各任务独立退避重启，TG 登录失败不会停止 RSS 和 Bot 命令。
- 官方频道及 RSS 的覆盖范围/延迟不能由本程序保证。NS 频道通常只有标题；Linux.do 的受限分区、纯图片消息或源本身缺漏可能无法匹配。RSS 必须在实际 VPS 上验证可用性。
- 断线时依靠频道历史恢复；无法保证被撤回的消息、被两个源同时遗漏的帖子或超出源历史的帖子都能恢复。
- TG 发送成功后才标记 sent。网络超时发生在远端已接受消息但本地尚未收到确认时，可能出现极少数重复通知；Bot API 没有可用的幂等键。
- 出现发送错误时队列退避；永久 HTTP 4xx（408/429 除外）或 12 次失败转为 dead 死信，由 /status 查看，修复问题后 /retryfailed ns confirm 可人工重试。消息按 UTF-16 长度截断且保留原帖直链。运行实例应只有一个，不要同时启动多个发送进程。
- 程序不会自动发帖、回帖、签到或参与抽奖，仅提醒。
- 个人 session 等于登录凭据，必须保护 Docker state 卷；.env 和 session 均排除在 Git 和镜像之外。只在自己信任的 VPS 上运行，不公开数据目录。日志避免输出带 token 的 URL。Docker 默认非 root，不需要任何入站端口。
- SQLite 记录默认保留；历史命中为曾至少命中一次的非基线帖子数，与当前匹配数和实际发送数分别统计。旧数据库迁移时依据已保存的决策和投递记录恢复可知历史；早期已丢失的匹配记录不能重建。长期运行请定期备份、检查容量。无需 Redis。

### P0 规则与健康告警

- `/and ns category:交易 & kw:AT&T` 仅在两个条件同时满足时匹配这一条组合。条件支持普通词、`kw:`、`category:`、`author:`；分隔符必须是两侧有空格的 ` & `（AT&T 不拆开）。其他正向规则仍独立 OR 匹配；要仅接收组合结果，请关闭其他正向规则，包含默认关键词、正则及抽奖开关。
- `/off ns kw:家宽` 暂停已存在的单条规则，`/on ns kw:家宽` 恢复。类型可为 kw、regex、category、author、exclude、and；`/list` 用 ⏸ 标示已暂停规则。删除后重新添加默认启用；不重扫历史。
- `/history ns` 查看最近十帖，`/history ns matched` 仅看曾命中的帖子；包含判定、最近已知命中原因及投递状态、原帖直链。老数据库自动迁移，可恢复已有原因，而旧版已丢失的原因不可重建。
- 各 RSS / TG 历史对账源连续失败三次后生成一次持久化故障通知；恢复后通知一次。故障期间退避不变，查 `/status` 看最近成功和失败次数。主动关闭 TG 不算失败；故障告警仍依赖 Telegram Bot API 正常可用，整体进程或网络中断不能保证即时送达。健康告警发送失败可用 `/retryfailed health confirm` 重试。
