# keywordBot · Cloudflare Workers 版

Serverless 自用 Telegram 关键词监控，不需要 VPS、个人 Telegram 登录会话、Web 管理后台或 LLM。**本分支只使用公开 RSS，不是 main 分支的 Telethon 双源版。** 秒级抢货建议继续用 [main / Docker 版](https://github.com/tongyinmoon/keywordBot/tree/main)。

## 架构

Cloudflare Workers Cron（每分钟）→ NS/L 站公开 RSS → D1 去重、规则与发送队列 → Telegram Bot。
Telegram 向 Worker 的 HTTPS webhook 投递管理命令，所有设置保存在 D1。只接受指定私聊用户的命令和验证通过的 Telegram webhook 请求。无需配置域名，workers.dev 地址即可。

**边界**：Cron 不是精确实时推送；RSS 有缓存、窗口限制或 403，后端遗漏不能补回；Worker 免费版每次调用 CPU 上限 10ms，RSS 解析在真实边缘环境的开销未测量，不能保证一直在免费额度内运行。此项目通过本地模拟测试，尚未在你的 Cloudflare 账号部署。官方 [Workers 限制](https://developers.cloudflare.com/workers/platform/limits/) 与 [D1 价格](https://developers.cloudflare.com/d1/platform/pricing/)。

## 部署（本机 Node.js 22.13+ 或 24）

1. 克隆 `cloudflare` 分支，安装依赖：
   ```bash
   git clone -b cloudflare https://github.com/tongyinmoon/keywordBot.git
   cd keywordBot
   npm ci
   npm test
   npx wrangler login
   ```

2. 创建 D1 并初始化：
   ```bash
   npx wrangler d1 create keywordbot
   ```
   将返回的 database_id 填进 wrangler.toml，不要保留占位值。然后：
   ```bash
   npx wrangler d1 execute keywordbot --remote --file=schema.sql
   ```

3. 在 @BotFather 创建 **新的** Bot，给它发 /start，在本地用 getUpdates 获取你的个人 chat.id（正整数）。已有 Docker 版 Bot 不要复用：设置 webhook 后同一个 Bot 无法使用 getUpdates。

4. 保存 Worker Secrets；以下命令都会交互输入相应值：
   ```bash
   npx wrangler secret put BOT_TOKEN
   npx wrangler secret put CHAT_ID
   npx wrangler secret put WEBHOOK_SECRET
   ```
   WEBHOOK_SECRET 可以本地用 `openssl rand -hex 32` 生成；只使用字母、数字、下划线、连字符。
   不把任何真实值保存到 GitHub 或 wrangler.toml。首次部署时若 CLI 要求先创建 Worker，可先执行部署，再设置 Secrets。

5. 部署：
   ```bash
   npm run deploy
   ```
   记录输出的 workers.dev HTTPS URL。

6. 注册 webhook 和 Telegram 命令菜单。在**自己电脑**复制 `.dev.vars.example` 为 `.dev.vars`，填入同样三个值：
   ```bash
   cp .dev.vars.example .dev.vars
   chmod 600 .dev.vars
   # 用编辑器填写真实值，然后：
   node --env-file=.dev.vars setup-webhook.mjs https://keywordbot.YOUR-SUBDOMAIN.workers.dev
   ```
   此命令只在你自己本机执行。设置成功后可删除本地 .dev.vars 或妥善保存。Bot webhook 被设置为 max_connections=1，防止同一用户同时改设置。请勿用同一个 Bot Token 同时运行 Docker 和 Worker。

7. TG 私聊 Bot 发 /start。首次 RSS 成功抓取作为基线，不轰炸旧帖。/status 检查两源的 HTTP 状态和最近成功时间；403/429/503 会退避至少五分钟，不尝试过盾。Cron 配置可能需要几分钟传播。

## TG 命令

| 命令 | 功能 |
|---|---|
| `/start` | 帮助 + 常用菜单按钮 |
| `/add ns 家宽` / `/remove ns 家宽` | 增删关键词 |
| `/category ns 交易` / `/uncategory ns 交易` | 增删分区 |
| `/categories l` | 已观察到的分区 |
| `/addregex ns AT&T\|Verizon` / `/removeregex ns AT&T\|Verizon` | 正则规则 |
| `/and ns category:交易 & kw:AT&T` | 添加跨字段组合条件 |
| `/unand ns category:交易 & kw:AT&T` | 删除组合 |
| `/author l 用户名` / `/unauthor l 用户名` | 增删作者 |
| `/exclude ns 求购` / `/unexclude ns 求购` | 屏蔽词 |
| `/giveaway l on` / `/giveaway l off` | 抽奖开关 |
| `/pause ns` / `/resume ns` | 暂停/恢复新提醒 |
| `/list` / `/list l` | 查看规则 |
| `/history ns` | 最近 10 条帖子、匹配原因及投递结果 |
| `/status` | 数据源和发送统计 |
| `/reset ns confirm` | 恢复某论坛默认规则 |
| `/retryfailed ns confirm` | 人工重试死信 |

论坛参数 ns 或 l。普通关键词、正则、分区、作者、抽奖及各条组合规则之间用 OR，屏蔽词优先；一条组合规则内用 &（AND）。例如只想得到「交易区里的 AT&T」应移除独立 AT&T 关键词与交易区通配订阅，保留组合规则。新规则仅影响之后的新帖子；不重扫历史。
默认 ATT/ISP/DMIT 用 JS 词边界（ASCII），避免 attack、display 等误报。推送带直达原帖按钮。SQLite 和 D1 版数据独立，暂不提供自动迁移。

## 可靠性与容量

- 每分钟单独请求各 RSS，条件请求 ETag/Last-Modified；两源独立退避。源的历史窗口有限、受限内容可能无法获取。
- 独占 Cron 租约、防重主键、首次基线。新帖和投递状态原子入库；每次最多发送 8 条，避免超过免费版 subrequest 限额。永久 4xx（408/429 除外）或者失败 12 次转为死信。
- 若 Telegram 已接受发送但网络响应丢失，可能重复投递，不能保证 exactly once。
- 每日清理 30 天前已送达或未命中的记录，保留待发及死信。若极端情况下 RSS 仍包含超过 30 天的旧话题，历史去重有滚动窗口限制。
- 免费 D1 当前包含每日 10 万行写入、500 万行读取、总计 5 GB 存储；Workers 免费请求每日 10 万次，免费 Cron CPU 为 10 ms/次，具体请查看官方限额。每分钟两源约 1440 次 Cron/天，另计 webhook 和 D1；实际负载、解析耗时、全账号用量各不相同，请在 CF 面板观察错误和 CPU，用量不足时降低频率如 `*/2 * * * *` 或使用 main 的 Docker 版。没有自动开启付费。
- Worker 使用的公开 RSS 必须在 Cloudflare 边缘验证可用性，Cloudflare 可能返回 403；不可把本机 HTTP 200 当作 Worker 已验证。
- 公开 webhook 通过 Telegram secret header 鉴权；规则命令只允许配置的正数个人 CHAT_ID。没有 Web 管理入口、没有多用户系统。

## 本地测试

```bash
npm ci
npm test
```
测试使用 Node 内置 node:sqlite 模拟 D1，通过真实 Worker handler 逻辑和模拟 HTTP，不需要用户密钥或联网运行。

### P0 规则与健康告警

- `/and ns category:交易 & kw:AT&T`：组合内所有条件必须满足。分隔符是两侧留空格的 ` & `，例如 AT&T 不会拆成两词；旧版未留空格的组合需重新添加。其他正向规则仍各自 OR 匹配；要仅推送组合结果，请暂停其他正向规则（包括默认关键词、正则及抽奖开关）。
- `/off ns kw:家宽` / `/on ns kw:家宽` 暂停/恢复单条规则；类型 kw、regex、category、author、exclude、and。`/list` 标出暂停状态。规则保存在 D1，删除后重新添加默认启用。
- `/history ns matched` 仅列最近十条命中帖子，`/history ns` 显示所有最近十帖及命中原因、投递状态和原帖直链。
- 各 RSS 源连续三次实际检查失败后入队告警；恢复后入队恢复通知，避免反复刷屏。`/status` 显示连续失败次数和最近成功时间。告警与帖子共用持久化队列和重试策略；Bot API 或 Worker 整体不可用时不能保证即时通知。`/retryfailed health confirm` 重试告警死信。不需要修改已部署 D1 的表结构。
