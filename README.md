# Telegram Media Bot

基于 TDLib（Telegram 官方库）的 Telegram 机器人：机器人号与个人号双号全部走 TDLib，用于读取消息链接中的媒体，并转存到指定目标群/频道。下载、上传、转发、评论区读取均由 TDLib 完成，不再依赖 Telethon，也不再使用 StringSession。

---

## 快速开始

### 一键部署

```bash
curl -fsSL https://raw.githubusercontent.com/bigcow666/tg-/main/install_telegram_media_bot.sh | sudo bash
```

脚本会自动执行：
- ✅ 下载最新代码（直接下载，不用 git；目录已存在则覆盖更新代码文件）
- ✅ 系统依赖安装
- ✅ Python 虚拟环境创建
- ✅ Python 依赖安装
- ✅ 交互式参数配置
- ✅ systemd 服务创建
- ✅ 自动启动并设置开机自启

部署完成后，机器人号用 BOT_TOKEN 自动登录、立即生效；个人号需要再登录一次（见下方「个人号登录」一节），登录后评论区转存、-r 强制下载、/range 区间转发才可用。未登录时机器人降级为仅机器人号模式，状态消息里会显示个人号⚠️未登录，不影响普通转存。

### 部署过程中需要输入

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

```bash
# 1. 先停服务（TDLib 数据库同一时间只能被一个进程打开）
systemctl stop tg-media-bot

# 2. 运行登录脚本，按提示输入手机号（带国家码）、验证码、两步验证密码
/root/tg_media_bot/venv/bin/python /root/tg_media_bot/td_login.py

# 3. 再启动服务
systemctl start tg-media-bot
```

登录完成后，在频道帖子链接后加空格和 -c（如 https://t.me/channel/123 -c），机器人才会读取该帖子评论区（关联讨论群）里的全部媒体，一并转存到目标频道（只处理帖子下的一级评论，评论是媒体组时整组转存）；不加 -c 时只转帖子本身，不检测评论区。如果个人号未加入该讨论群、无法读取评论区，机器人会单独发送一条消息说明失败原因；帖子本身不受影响，照常转存。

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

```bash
# 停止并取消开机自启
systemctl stop tg-media-bot
systemctl disable tg-media-bot

# 删除服务文件并重载
rm /etc/systemd/system/tg-media-bot.service
systemctl daemon-reload

# 删除程序目录（个人号的 TDLib 登录状态也在此目录的 tdlib/ 下，删了重装要重新登录）
rm -rf /root/tg_media_bot

#（可选）备份配置后再删：配置里含 token，删了重装要重新填
cp /etc/tg-media-bot/config.json /root/config-backup.json
rm -rf /etc/tg-media-bot
```

系统依赖（ffmpeg、curl、openssl 等）是系统共用工具，不要卸载。

---

## 修改配置

如果需要修改配置参数（在 `/etc/tg-media-bot/config.json` 中）：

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
- 安装脚本仅负责部署、配置和服务管理
- GitHub 仓库：https://github.com/bigcow666/tg-
