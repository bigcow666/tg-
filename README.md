# Telegram Media Bot

基于 TDLib（Telegram 官方库）的 Telegram 机器人：机器人号与个人号双号全部走 TDLib，用于读取消息链接中的媒体，并转存到指定目标群/频道。下载、上传、转发、评论区读取均由 TDLib 完成，不再依赖 Telethon，也不再使用 StringSession。

---

## 快速开始

### 管理菜单（推荐）

```bash
curl -fsSL https://raw.githubusercontent.com/bigcow666/tg-/main/tg.py | sudo python3
```

打开「tg媒体转发机器人 管理菜单」，选 [1] 安装。装好后终端输入 `tg` 随时呼出菜单：

- [1] 安装 / 更新：已有配置时可选快速更新（只拉程序文件、补缺失依赖，几秒）或完整安装（apt/pip 全升级，几分钟，配置沿用）
- [2] 查看配置与服务状态
- [3] 改目标频道 [4] 改授权名单 [5] 改缓存上限 [6] 改 BOT_TOKEN [7] 改 API_ID/API_HASH
- [8] 个人号登录 / 换号 [9] 重启服务 [10] 查看最近日志
- [11] 卸载：保留配置/彻底两档，只删本程序装的东西，不碰系统包；`tg` 快捷命令永久保留，方便重装

也可以直接一键部署（与菜单 [1] 完整安装相同）：

```bash
curl -fsSL https://raw.githubusercontent.com/bigcow666/tg-/main/install_telegram_media_bot.sh | sudo bash
```

脚本会自动执行：下载最新代码、系统依赖、Python 虚拟环境与依赖、交互式参数配置、systemd 服务创建、自动启动并开机自启。

部署完成后，机器人号用 BOT_TOKEN 自动登录、立即生效；个人号需要再登录一次（菜单 [8]，见下方「个人号登录」），登录后评论区转存、-r 强制下载、/range 区间转发才可用。未登录时机器人降级为仅机器人号模式，状态消息里会显示个人号⚠️未登录，不影响普通转存。

全新安装与更新的区别：没有配置时是全新安装，逐项提问；已有配置时是更新，只换代码文件，不再提问、不覆盖配置，个人号登录状态也保留。

### 部署过程中需要输入

全新安装时逐项提问，每项都带说明和格式校验（所有者 ID 会自动加入授权名单，不用重复填）：

```
API_ID: 12345678
API_HASH: 0123456789abcdef0123456789abcdef
BOT_TOKEN: 1234567890:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
所有者 Telegram ID: 123456789
授权账号 User ID: 123456789,987654321
目标频道 ID: -1001234567890
缓存大小限制 (GB): 10
```

---

## 必填参数说明

以下参数统一写在 `/etc/tg-media-bot/config.json` 中（不在代码目录里，更新代码碰不到它）：首次安装时脚本会提问并自动生成，也可把仓库里的 `config.example.json` 复制到该路径后手动填写。更新代码（重跑安装脚本）不会覆盖它，不用重复输入；旧版写在 `telegram_media_bot.py` 里的配置会在更新时自动迁移过去。v2 已取消 StringSession：旧配置里若残留 `ENABLE_USER_LOGIN` / `USER_SESSION_STRING`，更新时会被自动移除（个人号登录状态改存在程序目录的 `tdlib/user` 下）。

### API_ID
Telegram 开发者平台申请的 API ID。

```json
"API_ID": 12345678
```

获取位置：https://my.telegram.org/apps

### API_HASH
Telegram 开发者平台申请的 API Hash。

```json
"API_HASH": "0123456789abcdef0123456789abcdef"
```

### BOT_TOKEN
由 @BotFather 创建机器人后获取的 Token。

```json
"BOT_TOKEN": "1234567890:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
```

### ALLOWED_USERS
只允许这些 Telegram User ID 使用此机器人。

```json
"ALLOWED_USERS": [123456789, 987654321]
```

如何获取自己的 User ID：
- 给机器人发送一条消息
- 查看日志或机器人返回信息
- 或使用 @userinfobot 查询

### DEFAULT_TARGET_CHAT_ID
默认转存目标频道 ID。

```json
"DEFAULT_TARGET_CHAT_ID": -1001234567890
```

注意：
- 不要使用 `@用户名`
- 必须使用数字 ID

### MAX_CACHE_GB
缓存大小限制（单位：GB）。

```json
"MAX_CACHE_GB": 10
```

---

## 个人号登录（装机后做一次）

个人号用于读取评论区、-r 强制下载与 /range 区间转发（原生转发由个人号执行）。机器人号不需要任何登录操作；个人号只需在装机后登录一次，登录状态保存在程序目录的 `tdlib/user` 下，之后重启自动复用。

登录、退出、换号在管理菜单选 [8] 完成（或直接运行账号工具）：

```bash
tg
# 选 [8] 个人号登录 / 换号
```

菜单包含：1 登录、2 退出登录（走 TDLib 正规注销，Telegram 的已登录设备里也会移除，并清掉本地状态）、3 换号（先退出当前号再登录新号）、4 查看状态。服务的停止/启动由脚本自己处理（TDLib 数据库同一时间只能被一个进程打开，脚本需要时会先停服务、办完自动启动回来），不用手动敲 systemctl。

首次登录在菜单选 1，按提示依次输入：手机号（带国家码，如 +86…）→ Telegram 发来的验证码 → 两步验证密码（如果开了）。注意：输密码时屏幕不显示任何字符，是正常的盲输，输完回车即可；验证码输错或过期会提示重新输入。登录成功后服务自动启动，去机器人那里发一条消息，看总状态消息的 ⚡ 行显示「个人号✅」就是好了。

登录完成后，在频道帖子链接后加空格和 -c（如 https://t.me/channel/123 -c），机器人才会读取该帖子评论区（关联讨论群）里的全部媒体，一并转存到目标频道（只处理帖子下的一级评论，评论是媒体组时整组转存）；不加 -c 时只转帖子本身，不检测评论区。如果个人号未加入该讨论群、无法读取评论区，机器人会单独发送一条消息说明失败原因；帖子本身不受影响，照常转存。

## 功能与命令

### 转存 Telegram 链接

直接发送消息链接即可转存（支持公开链接与 `t.me/c/` 私有链接），媒体组整组转存、不拆分。默认机器人号优先，读不到时自动换个人号。链接后可加参数（空格分隔）：

- `-c`：连评论区一起转。不加 `-c` 时只转主贴，完全不检测评论区。评论按顺序跟在主贴后面转存，媒体组保持整组；目标是频道且有关联讨论群时，主贴发频道、评论发讨论群并挂在新主贴下（分层）；目标是群组、或频道没有讨论群时，全部平铺发送。
- `-r`：强制用个人号下载。
- `-n 名字`：手动命名，名字写进文字说明（原说明为空直接用该名，不为空在末尾另起一行附加）。TG 链接、媒体直链、网页链接通用。

### 媒体直链

直接发送 mp4 / m3u8 / mpd 等视频直链或图片直链，自动下载并转发（视频取最高画质、自动生成封面图）。说明的取名顺序：`-n` 指定优先；没指定时，网址自带文件名就用文件名（去掉扩展名，media、index 这类通用名不取）；都没有就留空。下载的文件无法解析（如缺 moov）按源文件损坏处理，不上传、记入失败。

### 网页链接

发送视频网页链接（YouTube、PornHub 等 yt-dlp 支持的站点），自动提取下载并转发，默认用视频原标题当说明（`-n` 优先）。把关规则：

- 页面有多个候选视频时取体积最大的一个；
- 下到的视频短于 30 秒或小于 5 MB 按广告处理，不上传、记入失败；
- 文件损坏的把关同直链（无法解析不上传）。

注：少数站点被 yt-dlp 官方屏蔽（如 91porn），或正片地址由页面脚本动态生成、静态读取拿不到（如 papalah），这类网页链接下不了，只能拿到直链后按媒体直链发送。

### /range 区间批量转发

由个人号原生转发（不下载不上传），已内置最低速限速（批 10 条、批间 30 秒、每 200 条冷却 180 秒，遇 FloodWait 立即停并保存进度）：

- `/range 起始链接 结束链接`（结束也可写结束消息 ID，或写 `end` 表示转到频道末尾）
- `/range 链接`：只转这一条，是媒体组时整组转发
- 加 `-c` 连评论区一并转发，不加只搬主贴
- `/pauserange` 暂停并保存进度，`/resume` 继续，`/cancelallrange` 取消并清空进度

### 其他命令

- `/target` 设置自己的目标频道，`/target default` 恢复默认
- `/status` 查看设置，`/queue` 查看队列，`/cancel` 取消当前任务，`/cancelall` 取消自己的全部任务
- `/clearqueue` 清空任务队列（不删缓存），`/clearcache` 手动清理缓存
- `/failed` 查看失败存档（保留最近 50 条，任务成功后同链接的旧失败记录自动销账）
- `/retry 编号` 或 `/retry all` 重试失败任务；`/clearfailed` 清空失败记录，带编号只删一条

任务串行执行（一次一个），进度集中在一条总状态消息里显示（下载/上传带文件名、进度、实时速度与 ETA）。

- 批量发送：一条消息里复制多个链接（TG 链接、直链、网页链接混排均可），逐条识别、按粘贴顺序入队；每条链接的 `-c` / `-r` / `-n 名字` 只作用于该链接，名字取 `-n` 后一行。
- 转存说明只删 @ 提及，文字、# 标签与网址保留；`-n` 名字在清洗后附加。
- TG 下载卡住检测：进度 2 分钟不涨自动取消并重新下载该文件（最多 3 次）。
- 重启防重复：服务重启后任务自动恢复，已下完的文件直接复用、同一任务已发送的不重复上传。

---

## 机器人权限要求

如果机器人需要读取/转存群组里的媒体，必须保证：

- ✅ 机器人已加入源群/频道
- ✅ 能看到消息内容和媒体
- ✅ 已加入目标群/频道
- ✅ 目标群/频道允许机器人发送消息
- ✅ 如需发送媒体，需具备对应权限

---

## BotFather 基础设置

创建新机器人：

```bash
@BotFather
/newbot
```

常用命令：

```bash
/setname           # 设置机器人名称
/setusername       # 设置机器人用户名
/setdescription    # 设置机器人描述
/setuserpic        # 设置机器人头像
/token             # 查看或重置 Token
```

---

## 部署后的管理

### systemd 命令

```bash
# 查看状态
systemctl status tg-media-bot

# 启动
systemctl start tg-media-bot

# 停止
systemctl stop tg-media-bot

# 重启
systemctl restart tg-media-bot

# 开机自启（已自动设置）
systemctl enable tg-media-bot

# 取消开机自启
systemctl disable tg-media-bot
```

### 日志查看

```bash
# 实时日志
journalctl -u tg-media-bot -f

# 查看最近 50 条
journalctl -u tg-media-bot -n 50 --no-pager

# 查看最近 100 条
journalctl -u tg-media-bot -n 100 --no-pager

# 查看今天的日志
journalctl -u tg-media-bot --since today --no-pager
```

### 卸载

管理菜单选 [11]：[1] 卸载程序保留配置与登录状态，[2] 彻底卸载（程序、配置、缓存、登录状态全删）。只删本程序装的东西，不碰 apt/系统包。`tg` 快捷命令永久保留，方便以后重装；不要了手动删：

```bash
rm -f /usr/local/bin/tg
```

---

## 修改配置

推荐用管理菜单：终端输入 `tg` 呼出，可安装/更新（快速/完整）、改目标频道、授权名单、缓存上限、BOT_TOKEN、API_ID/API_HASH，也能个人号登录、重启服务、看日志、卸载；改完自动校验并询问是否重启生效。菜单没装时用快速开始的 curl 命令打开一次即自动装好 `tg` 快捷命令。

也可以手动修改配置参数（在 `/etc/tg-media-bot/config.json` 中），各字段含义：

- `API_ID` / `API_HASH`：Telegram 开发者平台的应用凭据（my.telegram.org 获取）
- `BOT_TOKEN`：机器人令牌（@BotFather 获取）
- `ALLOWED_USERS`：授权名单，能使用机器人的 Telegram 用户 ID 数组
- `DEFAULT_TARGET_CHAT_ID`：默认目标频道/群组 ID（频道一般是 -100 开头）
- `MAX_CACHE_GB`：缓存上限（GB），只作容量保底

```bash
# 1. 编辑配置文件
nano /etc/tg-media-bot/config.json

# 2. 检查语法
/root/tg_media_bot/venv/bin/python -m json.tool /etc/tg-media-bot/config.json

# 3. 重启服务
systemctl restart tg-media-bot

# 4. 查看日志
journalctl -u tg-media-bot -n 100 --no-pager
```

---

## 常见排查

### 查看完整状态和日志

```bash
systemctl status tg-media-bot --no-pager -l; journalctl -u tg-media-bot -n 100 --no-pager
```

### 检查机器人是否运行

```bash
systemctl is-active tg-media-bot
```

### 查看 Python 进程

```bash
ps aux | grep '[t]elegram_media_bot.py'
```

### 检查虚拟环境

```bash
ls -la /root/tg_media_bot/venv/bin/python
```

### 个人号显示未登录

机器人的总状态消息里有 ⚡ TDLib 状态行：机器人号✅/个人号✅ 表示双号就绪；个人号显示⚠️未登录时，按上方「个人号登录」一节停服务跑一次 `td_login.py` 再启动即可。

---

## 常用命令速记

```bash
# 启动/停止/重启
systemctl start tg-media-bot
systemctl stop tg-media-bot
systemctl restart tg-media-bot

# 查看状态和日志
systemctl status tg-media-bot --no-pager -l
journalctl -u tg-media-bot -f

# 日志查询
journalctl -u tg-media-bot -n 100 --no-pager
journalctl -u tg-media-bot --since today --no-pager

# 开机自启
systemctl enable tg-media-bot
systemctl disable tg-media-bot
```

---
## 注意事项

- ⚠️ 不要把 `API_ID` / `API_HASH` 和 `BOT_TOKEN` 混用
- ⚠️ `ALLOWED_USERS` 必须填写正确的 Telegram User ID
- ⚠️ 目标频道必须使用数字 ID，不能使用 `@用户名`
- ⚠️ 机器人必须加入源群/频道和目标频道
- ⚠️ 如需发送媒体，必须给机器人相应权限
- ⚠️ 修改代码后务必先检查语法，再重启服务
- ⚠️ /range 区间转发由个人号原生转发，大批量转发公开内容有被举报/受限风险，机器人已内置最低速限速（批 10 条、批间 30 秒、每 200 条冷却 180 秒），不要改大

---

## 项目说明

- 机器人号与个人号均为 TDLib 客户端（`td_client.py`），登录状态分别存在程序目录的 `tdlib/bot` 与 `tdlib/user` 下
- `telegram_media_bot.py` 是业务层主程序
- `tg.py` 是独立管理菜单（纯标准库），安装时装为 `/usr/local/bin/tg` 快捷命令
- `td_login.py` 是个人号账号工具（登录/退出/换号/状态）
- 安装脚本仅负责部署、配置和服务管理
- GitHub 仓库：https://github.com/bigcow666/tg-
