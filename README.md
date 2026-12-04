# IBKR 收益日历

这个工具用 IBKR Flex Web Service 拉取各账户的每日 NAV 和成交记录（T+1），存进本地 SQLite，然后在网页里展示：

- **收益日历**：有月视图和年视图，可以在"收益（金额）"和"收益率"之间切换，点某一天可以看各账户的明细
- **区间统计**：近1月、近6月、本年、近1年、全部，也可以自定义区间。显示区间盈亏、时间加权收益率、盈亏天数、最大单日盈亏和累计曲线
- **已实现盈亏排行**：按标的汇总区间内的已实现盈亏，有盈利和亏损两个榜单，首页显示 Top5
- **订单查询**：历史订单的标的、方向、数量、成交均价和时间；可以按名称或代码搜索，按方向、品种筛选；点开能看到成交金额、佣金和已实现盈亏
- **多账户**：可以合并查看，也可以只看单个账户
- 手机浏览器打开体验和 App 接近，也可以"添加到主屏幕"

<p>
  <img src="docs/screenshots/month.png" width="240" alt="月视图：每日盈亏日历与区间统计">
  <img src="docs/screenshots/year.png" width="240" alt="年视图：每月收益率">
  <img src="docs/screenshots/ranking.png" width="240" alt="已实现盈亏排行榜">
  <img src="docs/screenshots/orders.png" width="240" alt="订单查询">
</p>

> 截图使用的是演示模式的模拟数据（`python -m app.demo`）。
>
> 页面支持通过 URL 参数打开指定视图，例如 `/?view=year&metric=ret&range=1y`、`/?day=2026-09-11`、`/?range=ytd#/ranking`、`/#/orders`。

---

## 一、在 IBKR 后台配置 Flex Query（只需做一次）

登录 IBKR 网页端，进入 **Performance & Reports → Flex Queries**。

### 1. 编辑 Activity Flex Query

你已经建好了 `Daily NAV`，点它右边的 ✏️ 修改即可（新建一个也行）。

**Sections 需要勾选下面这些**（点开每个 section，在里面选 *Select All* 字段）：

| Section | 必选？ | 说明 |
|---|---|---|
| **Net Asset Value (NAV) in Base** | ✅ 必选 | 每日总资产，计算的核心数据 |
| **Cash Transactions** | ✅ 必选 | 里面的选项**只需要勾 `Deposits & Withdrawals`**，Level of detail 选 **Detail** |
| **Transfers** | ✅ 必选 | 账户间现金划转、持仓转入转出。**点开后务必 Select All 字段**，否则只有空记录 |
| **Trades** | 建议 | 订单查询和盈亏排行需要。选项里**只勾 `Execution`**，字段 **Select All**。其他选项（Closed Lots、Order、Symbol Summary 等）勾了也不影响，程序只读逐笔成交 |
| **Change in NAV** | 建议（接算盘时必选） | 用来对账：拉取时会核对明细出入金的合计是否等于 IBKR 的汇总值，不一致会提示 |
| **Conversion Rates** | 可选 | 只有账户的基础货币不是 USD 时才需要 |

**Delivery Configuration / General Configuration** 这样设置：

| 选项 | 值 |
|---|---|
| Accounts | **勾选你的所有账户**（在页面顶部 *Select Account(s)* 里多选）。同一个登录名下的多个账户，一个 Query 就能全部拿到 |
| Format | **XML** |
| Period | **Last 365 Calendar Days**（这是 IBKR 允许的最长期间） |
| Date Format | **yyyyMMdd** |
| Time Format | HHmmss |
| Date/Time Separator | `;`（分号） |

保存即可。

### 2. 找到 Query ID

在 Activity Flex Query 列表里，点 Query 名字左边的 **ⓘ** 图标，弹窗中会显示 **Query ID**（一串数字）。

### 3. 获取 Token

在右侧 **Flex Web Service Configuration** 点 ⚙️，可以看到或生成 **Current Token**。

> Token 有有效期（生成时可以选，最长 1 年）。过期后拉取会报错 `[1012] Token has expired`，到这里重新生成，再更新 `.env` 就行。

---

## 二、安装

需要 Python 3.10 或更高版本。

```bash
git clone <本仓库地址> ibkr-dashboard && cd ibkr-dashboard
```

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

## 三、填写配置

```bash
cp .env.example .env
```

用编辑器打开 `.env`，至少填这两项：

```ini
IBKR_FLEX_TOKEN=你的token
IBKR_FLEX_QUERY_ID=你的QueryID
```

可选项：

```ini
# 给账户起别名，页面上显示的是别名
ACCOUNT_ALIASES=U1234567:主账户,U7654321:IRA
# 服务运行期间每天自动拉取的时间（本机时区）。IBKR 一般在美东收盘后几个小时出日终数据，北京时间早上拉比较稳
AUTO_FETCH_TIME=08:30
# 想用手机在同一局域网访问，就改成 0.0.0.0
HOST=127.0.0.1
PORT=8000
```

> `.env` 里有 token，已经加进 `.gitignore`，不要提交到任何地方。

## 四、第一次拉取数据

```bash
.venv/bin/python -m app.fetch
```

成功时会输出类似下面的内容：

```
Query 123456 已提交，ReferenceCode=...，等待报表生成…
query 123456 -> U1234567: 251 天 NAV, 3 笔出入金/转仓 (2025-09-30 ~ 2026-09-29); U7654321: ...
```

原始 XML 会同时保存到 `data/raw/`，方便以后核对。`.env` 里配了几个 Query ID，每次拉取就产出几份 XML（每个 Query 一份，每份都是完整的 365 天）。

## 五、启动网页

```bash
.venv/bin/python -m app.server
```

浏览器打开 <http://127.0.0.1:8000>。

- 右上角 🔄 按钮会立即从 IBKR 重新拉取一次
- 页脚可以切换 **红涨绿跌**（默认绿涨红跌，和你截图里的 App 一样）

---

## 六、补录 365 天以前的历史（可选）

Web Service 一次最多拉 365 天，更早的数据需要手动导出后导入：

1. 在 Flex Queries 页面，点 Query 右边的 **➜（Run）**
2. Period 选 **Custom Date Range**，一次选不超过 365 天，Format 选 **XML**，然后下载
3. 按年份分段重复上面两步
4. 导入（可以一次导入多个文件）：

```bash
.venv/bin/python -m app.fetch --file ~/Downloads/2023.xml ~/Downloads/2024.xml
```

导入同一段日期会先删除旧数据再写入，所以重复导入不会重复计算。

---

## 七、让它一直在后台运行（可选）

服务运行期间，每天会在 `AUTO_FETCH_TIME` 自动拉取一次，所以只要保持服务一直运行就行。服务启动时（或电脑睡眠醒来后）如果已经过了这个时间、当天还没成功拉取过，会立即补拉一次。在 macOS 上可以用 launchd 让它开机自启：

在项目目录下执行（可以重复运行：更新代码、移动目录后再跑一次就会重新加载）：

```bash
deploy/install-macos.sh
```

它会生成 `~/Library/LaunchAgents/com.ibkr-dashboard.server.plist` 并加载，最后告诉你服务有没有起来。确认状态、停止或取消自启：

```bash
launchctl list | grep ibkr-dashboard     # 第一列是进程号就是在运行；是 "-" 就是没起来，第二列是上次的退出码
deploy/install-macos.sh uninstall
```

日志在 `~/Library/Logs/ibkr-dashboard/server.log`（内置硬盘上）。同时装好的还有每天两次的备份任务，见「九、备份与恢复」。

**更新代码后重启服务**：`git pull` 之后，后台还在跑旧代码，要重启一次新代码才生效：

```bash
launchctl kickstart -k gui/$(id -u)/com.ibkr-dashboard.server
```

**服务没在跑了怎么办**：先用 `launchctl list | grep ibkr-dashboard` 查一下。

- 没有任何输出：说明服务没有被加载（比如重装系统、手动卸载过，或者 plist 还在但没加载上）。重新加载一次就会立即启动，以后开机也会自动启动：

  ```bash
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ibkr-dashboard.server.plist
  ```

  如果提示找不到这个文件，或者项目目录换过位置，就在项目目录下重新运行 `deploy/install-macos.sh`。
- 有输出，但第一列是 `-`：服务已加载但没起来，看第二列的退出码和上面的日志。退出码 `78` 见下面外接硬盘的说明。修好后用上面的 `kickstart` 命令再启动。

确认服务正常：浏览器打开 `http://localhost:8000`（端口以 `.env` 里的 `PORT` 为准），或者运行 `curl -s localhost:8000/api/meta`，能返回 JSON 就是好的。

> **项目放在外接硬盘（`/Volumes/...`）或「文稿」「桌面」「下载」里**：macOS 不让后台服务读这些位置，服务起不来，`launchctl list` 里显示退出码 `78`。给虚拟环境实际用的 Python 开「完全磁盘访问权限」：系统设置 → 隐私与安全性 → 完全磁盘访问权限 → 点「＋」→ 按 ⌘⇧G 粘贴脚本打印出的路径（也可以用 `.venv/bin/python -c 'import os,sys;print(os.path.realpath(sys.executable))'` 查）→ 打开开关，再运行一次 `deploy/install-macos.sh`。日志特意放在内置硬盘上，因为 launchd 打不开外接硬盘上的日志文件，旧版模板把日志放在 `data/` 里就会这样失败。开机时硬盘还没挂载好也没关系，挂上后服务会自己启动。

**手机访问**：网页和 `/api/` 下的旧接口没有登录验证，谁能连上端口谁就能看到全部账户。

- 只有你自己用、家里网络可信：把 `.env` 里的 `HOST` 改成 `0.0.0.0`，手机连同一个 Wi-Fi 访问 `http://<Mac的局域网IP>:8000`。
- 家里还有别人（比如只授权给她一个账户），或者想在外面看：`HOST` 保持 `127.0.0.1`，用 [Tailscale Serve](https://tailscale.com/kb/1312/serve) 把本机端口发布到你的 tailnet，再用 ACL 只放行你自己：

  ```bash
  tailscale serve --bg --https=8443 http://127.0.0.1:8000
  ```

  在 Tailscale 管理后台的 Access controls 里，只允许你的账号访问这台 Mac 的 8443 端口（`你的Mac` 换成它在 tailnet 里的名字或 tag）：

  ```json
  {"grants": [{"src": ["you@example.com"], "dst": ["你的Mac"], "ip": ["tcp:8443"]}]}
  ```

  然后在手机上打开 `https://<Mac 的 tailnet 域名>:8443`。只监听 127.0.0.1 时，ACL 本身不会把请求转进来，必须经过 Serve。**不要**用 Funnel，也不要把端口暴露到公网。

---

## 八、给记账软件（算盘）用的接口（可选）

[算盘](https://github.com/LorenzoSun-V/suanpan-ledger) 可以从这里读取每个账户的每日 NAV 和出入金，用来核对转账、记投资收益。这部分数据和网页用的分开存：

- 金额、汇率保存 Flex 里的原始十进制文本（NAV 常有 9 位小数），不经过浮点；
- 每份报表是一个版本，带覆盖区间和核对结果。较新的报表（按 IBKR 的生成时间）在它覆盖的日期内取代较旧的，IBKR 修订历史数据后能看出来；
- 核对不通过的报表照样保存，但不使用，接口会说明原因：缺少 NAV、Cash Transactions、Transfers、Change in NAV 任一 section，本位币不是 USD，`linkingAdjustments` 不为零，Change in NAV 的期初、期末值和 NAV 不符，或者出入金明细合计和 Change in NAV 的汇总差超过 0.01。

### 签发密钥

接口必须带密钥，每把密钥只能读指定的账户（写完整账号）：

```bash
.venv/bin/python -m app.keys add lorenzo U1234567 U7654321
.venv/bin/python -m app.keys add zoey U7654321
.venv/bin/python -m app.keys list
.venv/bin/python -m app.keys revoke zoey
```

密钥只在签发时显示一次，数据库里只存它的 SHA-256。把它填到算盘对应账本的配置里。算盘的账本备份里没有密钥，从备份恢复后要在这里重新签发、再填回去。带密钥的请求只能访问 `/api/ledger/*`，访问网页用的接口会被拒绝（403），所以即使在算盘里把地址填错成网页接口，也读不到密钥授权以外的账户。

### 升级后第一次

新表一开始是空的。拉取一次，或者把 `data/raw/` 里已有的 XML 重新导入一遍（导入顺序不影响结果）：

```bash
.venv/bin/python -m app.fetch --file data/raw/*.xml
```

### 接口

请求头带 `Authorization: Bearer <密钥>`。没有或无效返回 401，读没授权的账户返回 403。

- `GET /api/ledger/accounts`：这把密钥能读的账户，各自最新的报表日。
- `GET /api/ledger/statement?account=U1234567&since=2026-01-01`：`since`（含）之后每天的 NAV、所有资金流水（现金出入金、账户间划转、持仓转移，带 transactionID、原币金额、币种、`fxRateToBase`、折算成本位币的金额、美东时间的 `dateTime`、`reportDate`），以及覆盖区间、最新一份报表和最新一份完整报表的信息。每一行都带提供它的报表编号。

## 九、备份与恢复

`data/` 里有两样东西要备份：

- `data/ibkr.db`：网页上看到的所有数据，还有给算盘签发的密钥（只存哈希）。最重要，只有几 MB。
- `data/raw/`：每次拉取时 IBKR 返回的原始 XML。程序运行不读它，但 IBKR 只给最近 365 天，更早的历史除了数据库就只剩这里。数据库被 bug 改错时，可以用旧 XML 重放（`python -m app.fetch --file ...`）找回来。

`deploy/install-macos.sh` 会多装一个任务 `com.ibkr-dashboard.backup`，每天 12:40 和 23:40 跑一次 `python -m app.backup`（Mac 关机时错过的不补跑），日志在 `~/Library/Logs/ibkr-dashboard/backup.log`。

**不要把 `data/` 直接放进同步文件夹**，同步工具可能在写入一半时复制数据库。备份是这样做的：

- 数据库用 SQLite 自带的在线备份复制到本机临时文件夹，检查完整性，再写成目的地里的一个 `ibkr-dashboard-日期-时间.zip`（里面是 `ibkr.db` 和记录校验值的 `manifest.json`），写完再核对一遍（读回时出 I/O 错误的新快照先留着，下次能读了再核对，这次不轮换）。每个目的地保留最近 `BACKUP_KEEP` 份（默认 60 份）。这是按份数算的：每天两次，60 份约一个月，30 份约半个月；手动跑的备份也占一份。只有完整的快照（清单和数据库都在）才计入份数；中途断掉留下的半个 zip 不占名额，超过一小时会被清掉；一时读不了的（权限、I/O 错误）不删也不计数，日志里记一条错误。程序先把整个文件读进内存再检查，所以只有确认内容坏了（zip 结构、解压、清单或校验值有问题）才会当坏包清掉，读文件时的 I/O 错误不会被误当成坏包。
- 原始 XML 不进 zip，而是增量复制到目的地的 `raw/` 文件夹：每次只复制那边还没有的，复制完核对校验值；新文件复制前先在旁边写好预期校验值（`.文件名.ibkr-backup-pending`），写成功了才复制，核对通过再去掉；所以读回出错、NAS 断线或被中断时留下的副本都带着这个标记，下次对上了才参与留档和清理，对不上就删掉重新复制。目的地已有的完整副本**不会被本机的同名文件覆盖**；目的地那份坏了、本机那份完整时才替换，而且先写到临时文件、校验通过才换上。
- 目的地的 `raw/` 按下面的保留规则单独清理，只看那边文件本身，**不跟着本机删**，所以本机 `data/raw` 被误删或改坏时备份那份还在。每个月要留的那份必须是目的地里读得出的完整报表，一份都没有就整月不删；某个文件这次读不了（权限、I/O 错误）时，它所在的那个月整月不删，日志记一条错误，等下次能读了再判断；这次有文件没复制成功，就什么都不删。
- 一个目的地出任何错（NAS 没挂载、读写出错、意料之外的异常）都不影响别的，日志里记一条 `error:`。
- 同一时间只跑一个备份：定时和手动的重叠时，后来的那个等前一个做完（最多等 10 分钟，超时就这次不做）。恢复和 `app.raw prune` 也用同一把锁（`data/.backup.lock`）。

### 设置目的地

在 `.env` 里写。项目目录里的本机目的地（`backups`）第一次备份时会自动建；NAS 上的文件夹要先自己建好，没挂载时程序不会在本机凭空建出 `/Volumes/...`。NAS 的挂载方式和算盘一样，在 Finder 里 ⌘K 连 SMB 共享，加进登录项开机自动挂载：

```ini
BACKUP_DIRS=backups,/Volumes/service/ibkr-dashboard
BACKUP_KEEP=60
```

`backups` 是项目目录下的本机备份，和数据在同一块盘上，盘坏了就只剩 NAS 那份。改完重新运行一次 `deploy/install-macos.sh`，然后手动备份一次看看：

```bash
launchctl kickstart "gui/$(id -u)/com.ibkr-dashboard.backup"
cat ~/Library/Logs/ibkr-dashboard/backup.log
```

每个目的地都应该有一行「快照已写入」和一行「raw：新复制 N 个」；NAS 目的地还有每个账户一行「CSV 已导出」。

### 明文 CSV（给读不了 zip 的工具）

每次备份写完 zip 和 raw/ 后，还会从同一份检查过的数据库副本导出明文 CSV，给经网盘读文件的 AI 助手或 Excel 用。zip 照旧是恢复用的，CSV 只用来读。默认写到每个项目目录以外的备份目的地（NAS）下的 `export/`，本机 `backups/` 不导出；`.env` 里写 `EXPORT_DIRS=...` 换位置，写成空 `EXPORT_DIRS=` 关掉。

```
export/<账户号>/每日净值.csv 出入金.csv 成交.csv 持仓.csv 说明.json    最新一份，名字固定
export/<账户号>/按日期/2026-12-04_每日净值.csv …                     每天一套，保留最近 EXPORT_KEEP 天（默认 30）
```

- **每日净值**：净值、当日净流入、当日盈亏、当日收益率和从第一天起的累计（时间加权）收益率，口径和网页一样。**出入金**：银行出入金和划转、转仓。**成交**：逐笔成交，含已取消的（有一列标出）。各列含义写在 `说明.json` 里。
- **持仓**：数据库里不存持仓，所以从 `data/raw` 里最新一份带 Open Positions 的报表读（只读），标出报表日期，超过 7 天在 `说明.json` 里提醒。Flex Query 没勾选 **Open Positions** 时持仓是空的，勾上后下次拉取起才有。
- 每个文件先写成同目录下的 `.名字.tmp`，写完再整体换上去，读的人不会读到半个文件；`说明.json` 最后写。同一天第二次备份会覆盖当天那套日期版。
- 导出失败（比如 NAS 没挂载）只在日志里记一条 `error: …（CSV 导出）`，不影响快照和 raw 备份。
- 每个账户一个文件夹，共享给别的工具时可以只共享其中一个。**CSV 是明文**，不要共享整个备份目录。

### data/raw 的保留规则

每份 XML 都含完整的 365 天，相邻两天的几乎一样，所以不用全留：

- 最近 30 天的全部保留，方便按天重放。
- 更早的，每个 Query 每个月只留最早的一份**完整的报表**：有账户 ID、网页能读出 NAV，而且通过记账接口的完整性检查（section 齐全、NAV 和资金流水的必需字段都在、Change in NAV 对得上），也就是重放后算盘能拿到这份报表的净值和资金流水。最早那份不完整就往后找，整个月都没有完整的就整月都留（比如 Query 还没勾全 section 时拉的那些月份）；有文件读不了（权限、I/O 错误）的月份这次也整月都留。
- 不是程序存的文件（文件名不是 `日期_时间_QueryID.xml`）一律不动。

本机默认不清理。先看看会删哪些，确认没问题再真删：

```bash
.venv/bin/python -m app.raw prune           # 只列出
.venv/bin/python -m app.raw prune --apply   # 真删
```

想以后每次拉取成功后自动清理，在 `.env` 里加 `RAW_PRUNE_AFTER_FETCH=1`，再重启服务。备份目的地的 `raw/` 不受这个开关影响，总是按规则清理。

### 从备份恢复数据库

1. 停掉所有会写数据库的进程：服务和备份任务都卸掉（`deploy/install-macos.sh uninstall`），也不要同时手动跑 `app.fetch`。
2. 恢复：

   ```bash
   .venv/bin/python -m app.backup restore /Volumes/service/ibkr-dashboard/ibkr-dashboard-日期-时间.zip
   ```

   它只读一次快照，用内存里同一份内容核对校验值、解出数据库并检查数据库本身，坏的不会用；然后把现在的 `data/ibkr.db` **连同旁边的 `ibkr.db-journal`、`ibkr.db-wal`、`ibkr.db-shm`** 一起改名为 `ibkr.db.before-restore-日期-时间*` 留底，再换上快照里的库。没有任何表的快照（比如旧版从带 `#` 的路径备份出的空库）不会被用来恢复。换库那几步改名时先不理 Ctrl+C，做完再退出；换库中途出错或被中断时，已经挪走的文件会挪回原位；万一挪不回去，错误信息会列出每个留底文件该放回哪里，这时先别启动服务（它会在原路径新建一个空库）。不要只手动换主库：旧库崩溃时留下的 `-journal` 会在第一次打开时被 SQLite 当成要回滚的日志写进新库，读出来的是备份之后的数据，完整性检查还照样通过。
3. 重新运行 `deploy/install-macos.sh`。

只想看看某份快照里有什么、不动现在的库，用 `.venv/bin/python -m app.backup unpack 快照.zip --into 一个新的空文件夹`。

密钥哈希在数据库里，所以恢复后算盘那边的密钥照常能用。快照之后才拉到的数据，重新拉取一次就能补上；超过 365 天的，从备份的 `raw/` 里把对应的 XML 拷回 `data/raw/`，再用 `python -m app.fetch --file` 导入。`.env`（Token、Query ID）不在备份里，丢了去 IBKR 后台重新生成。

---

## 计算口径

单个账户、单日：

```
当日盈亏   = NAV_今天 − NAV_上一交易日 − 当日净入金
当日收益率 = 当日盈亏 / (NAV_上一交易日 + 当日入金)     # 入金视为开盘前到账
```

- **净入金**包括现金出入金（Deposits/Withdrawals）和持仓转入转出（Transfers），这部分会被剔除，不算作盈亏
- 股息、利息、手续费、税都算在盈亏里（它们本来就体现在 NAV 中）
- **多账户合并**：先把各账户的盈亏和分母换算成展示币种后分别相加，再相除
- **区间收益率**使用时间加权收益率（TWR）：`Π(1 + 当日收益率) − 1`，和 IBKR PortfolioAnalyst 的口径一致，不受出入金时点影响
- 周末、休市日没有 NAV，日历上这些日子显示为空
- 出入金没能更新、或分不清是否重复的日期标为「待核对」，区间里含有这样的日子时，汇总也会注明

**已实现盈亏排行和订单：**
- 已实现盈亏使用 IBKR 的 `fifoPnlRealized`：按 FIFO（先进先出）配对开平仓，**已扣除佣金**。如果在 IBKR 后台把税务批次方法改成了其他方式，数字会和 IBKR 报表不同
- 排行按合约汇总：股票按代码，期权按具体合约（到期日加行权价），只统计区间内**有平仓**的标的
- 订单：同一个 IBKR 订单号下的多笔成交合并为一个订单，价格是按数量加权的成交均价；时间取第一笔成交的实际时间，时区与 IBKR 报表一致（一般为美东时间）。夜盘成交会被 IBKR 记入下一个交易日，这时列表按实际成交日期显示和排序，点开能看到「计入交易日」；区间筛选和排行仍按交易日。从旧版升级后重新拉取一次，报表覆盖的最近 365 天订单日期就会更正；更早的订单仍按交易日显示。想更正可以用 `python -m app.fetch --file` 重新导入当时的 XML，但 XML 里有的净值和出入金也会一起换成那份报表的版本；XML 里没有的部分不受影响
- 只包含已成交的记录。Flex Query 里没有未成交或已撤销的委托

---

## 常见问题

**Flex Query 要收费吗？**
不收费。唯一的限制是请求频率（每个 token 大约每秒 1 次、每分钟 10 次），每天拉一次远远用不到上限。

**拉取报错怎么办？**

| 错误 | 原因 / 处理 |
|---|---|
| `[1012] Token has expired` | Token 过期了，去后台重新生成 |
| `[1015] Token is invalid` / `[1014] Query is invalid` | `.env` 里的 token 或 Query ID 填错了 |
| `[1018] Too many requests` | 请求太频繁，程序会自动等待重试；如果仍然失败，过几分钟再试 |
| `[1019] Statement generation in progress` | 报表还在生成，程序会自动轮询等待 |
| `[1013] IP restriction` | 你给 token 设置了 IP 白名单，当前 IP 不在名单里 |
| `没有 NAV 数据` | Query 里没勾选 *Net Asset Value (NAV) in Base* |
| `无法识别的日期格式` | 把 Query 的 Date Format 改为 `yyyyMMdd` |

**某一天的盈亏明显不对（比如特别大）？**
一般是那天有出入金或转仓没有被识别出来。先检查 Query 是否勾选了 Cash Transactions → Deposits & Withdrawals 和 Transfers，然后在 `data/raw/` 里找到对应日期的 XML 核对。

**网页顶部出现黄色提示、有些日期标着「待核对」？**
说明有数据没能更新，或有一笔记录程序分不清。提示里写了是哪个账户、哪类数据、影响哪些日期。

- 「没有更新」：报表里缺了这部分，或明细读不全。已有数据不会动，但新日期的出入金没进来，入金可能被算成盈利，所以这几天标为「待核对」，也不用涨跌色。以前导入过的日子，如果这次只更新了净值、没更新出入金（或反过来），盈亏因此变了，也会标上。周一的盈亏包含周末的流水，所以报表没覆盖周末时也会标。Period 按前面的表设为 Last 365 Calendar Days 就不会有这种缺口；设成只含一天的期间，每个周一都可能被标出来。按提示检查 Flex Query 后点刷新，补齐了提示会自动消失。受影响的日期如果已经超出最近 365 天，要导出包含它们的 XML，用 `python -m app.fetch --file` 导入
- 「没有导入」「可能重复入账」：这一笔可能是某笔旧记录的更正，但缺少交易 ID，无法确认。对照 IBKR 的报表核对后，点「已核对，不再提示」。这个按钮只关掉提示，不会改数据

成交记录没有更新只影响订单和排行，收益日历不会标「待核对」。

**只想看效果、先不连 IBKR？**
运行演示模式。它会用模拟数据（两个账户、含出入金）生成一个单独的数据库 `data/demo.db`，然后在 <http://127.0.0.1:8001> 启动页面，不会影响正式数据：

```bash
.venv/bin/python -m app.demo
```

---

## 目录结构

```
app/
  config.py       读取 .env
  flex_client.py  Flex Web Service 请求（SendRequest → GetStatement）
  parser.py       解析 Flex XML（NAV / 出入金 / 转仓 / 汇率 / 成交）
  db.py           SQLite 存储
  calc.py         每日盈亏、收益率、TWR、按月/年汇总
  trades.py       订单合并、已实现盈亏排行
  issues.py       哪类数据没更新、影响哪些日期（网页上的「待核对」）
  ledger.py       给记账软件用的原始数据：按版本保存、核对、叠加
  keys.py         命令行：管理记账接口的只读密钥
  fetch.py        命令行：拉取或导入数据
  backup.py       命令行：备份数据库和原始 XML、从快照恢复
  raw.py          命令行：按规则清理 data/raw
  server.py       FastAPI 接口 + 托管前端、每日定时拉取
  demo.py         演示模式（模拟数据）
web/              前端页面（原生 HTML/JS/CSS，无需构建）
deploy/           macOS 开机自启（install-macos.sh 生成 launchd 配置）
tests/            单元测试
docs/screenshots/ README 截图（由演示数据生成）
data/             数据库与原始 XML（自动创建，已 gitignore）
backups/          本机备份（默认的 BACKUP_DIRS，已 gitignore）
```

---

## 免责声明与许可证

本项目与 Interactive Brokers 没有任何关联。页面上的数据仅供个人复盘参考，不构成投资建议；准确性请以 IBKR 官方报表为准。

以 [MIT License](LICENSE) 开源。
