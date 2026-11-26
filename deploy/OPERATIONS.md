# 部署与运维手册

记录日期：2026-11-20。本文描述本项目在阿里云上的部署结果和维护方法；资源数据及发布记录是当日验证结果，不代表持续监测。文档中的命令除特别说明外均在服务器管理员终端执行。

## 1. 当前部署

| 项目 | 配置 |
| --- | --- |
| 仓库 | [zhumetro/hyperliquid-wallet-monitor](https://github.com/zhumetro/hyperliquid-wallet-monitor) |
| 实例 | `i-2ze12ce8ezgayhte28an`，阿里云北京 `cn-beijing` |
| 系统 | Ubuntu 22.04，Python 3.10 |
| 规格 | 2 vCPU / 标称 2 GiB 内存 / 40 GiB 系统盘 |
| 网站 | [http://47.93.63.100/](http://47.93.63.100/) |
| 请求路径 | 浏览器 → Nginx `:80` → Streamlit `127.0.0.1:8501` |
| 应用目录 | `/opt/hyperliquid-monitor`，发布文件目录，不是 Git checkout |
| 登录 | 单一访问密码，至少 10 个字符；由所有者在服务器交互设置 |
| 日常发布 | GitHub Actions 手动触发，普通 push 不自动发布 |

按照所有者选择使用 HTTP，备案由所有者另行办理。应用只读取公开钱包数据，不需要钱包私钥，不执行交易。

## 2. 这次加入的改动

- `auth.py` 与网页入口：密码验证、登录/退出、8 小时会话过期；PBKDF2-SHA256 600,000 次迭代，不存明文密码；连续失败 5 次锁定 15 分钟，计数保存在数据库中。锁定对整个访问账户生效，重启网页或换浏览器不会清除。
- `collector.py`：先创建日志目录，再初始化日志；日志滚动保存为每份最多 5 MiB、当前文件加 3 份历史文件；WebSocket 心跳使用 25 秒间隔。
- `requirements.lock.txt`：固定本次验证的依赖版本。
- `deploy/install.sh`、`finish.sh`、systemd 与 Nginx 配置：首次安装、服务隔离、自动重启、HTTP 反向代理和每日数据库备份。
- `.github/workflows/deploy.yml`、部署接收器与启用脚本：测试、打包、受限 SSH 发布、数据库快照、健康检查及失败回滚。
- `.gitignore` 与测试：排除运行数据和凭据，覆盖认证、页面访问、SQLite WAL 备份和发布失败恢复。

| 提交 | 内容 |
| --- | --- |
| `b227e0d` | 密码登录和 Ubuntu 部署服务 |
| `6270277` | 受限部署接收器、备份回滚与测试 |
| `b6d36bf` | 手动 GitHub Actions 工作流 |

## 3. 目录与权限

| 路径 | 用途 |
| --- | --- |
| `/opt/hyperliquid-monitor/.venv/` | 当前 Python 环境；后续依赖变更后可能改为指向缓存环境的符号链接 |
| `/opt/hyperliquid-monitor/config.json` | 服务器配置，普通发布保留，不随仓库覆盖 |
| `/opt/hyperliquid-monitor/data/monitor.db` | 监控数据库 |
| `/opt/hyperliquid-monitor/data/auth-state.db` | 登录失败计数数据库 |
| `/opt/hyperliquid-monitor/logs/collector.log` | 采集日志 |
| `/opt/hyperliquid-monitor/data/backups/` | 每日监控数据库备份，最多 7 份 |
| `/etc/hyperliquid-monitor/auth.json` | 密码哈希配置，`root:hl-monitor`、`0640` |
| `/opt/hyperliquid-monitor/.deployment.json` | 最近一次成功发布的提交 SHA、文件清单和 UTC 时间 |
| `/var/backups/hyperliquid-monitor/deployments/` | 每次发布前的代码、监控数据库及存在时的认证状态数据库快照 |
| `/opt/hyperliquid-monitor-envs/` | 依赖环境缓存及保留的旧环境 |
| `/var/cache/hyperliquid-build/` | pip 构建缓存 |
| `/usr/local/sbin/hyperliquid-deploy` | 固定安装、root 所有的部署接收器 |
| `/usr/local/libexec/hyperliquid-deploy-ssh` | 固定安装的 SSH 命令校验入口 |
| `/etc/sudoers.d/hyperliquid-deploy` | 仅授予部署接收器的 sudo 权限 |
| `/var/lib/hyperliquid-deploy/.ssh/authorized_keys` | 带强制命令及 `restrict` 限制的部署公钥，root 所有 |
| `/etc/nginx/sites-available/hyperliquid-http.conf` | 本网站 Nginx 配置，链接到 `sites-enabled/` |
| `/run/hyperliquid-monitor-maintenance` | 发布维护标志，存在时本网站返回 503 |

应用代码和 Python 环境由 root 管理，运行用户 `hl-monitor` 只能写应用的 `data/`、`logs/`；这两个目录权限为 `0700`。`hl-build` 负责安装变化的依赖，没有登录 shell。`hl-deploy` 只能接受 `deploy FULL_COMMIT_SHA`，不能开启交互 shell、PTY 或端口转发。

部署私钥仅保存在 GitHub 仓库 Secret `HL_DEPLOY_SSH_KEY`；服务器保存公钥。首次验证后，本机生成的临时私钥已删除。文档和仓库均不保存网站密码、密码哈希内容或部署私钥。

## 4. 以后如何更新

1. 在本地修改代码、提交并推送到仓库。
2. 打开 [Actions → Deploy](https://github.com/zhumetro/hyperliquid-wallet-monitor/actions/workflows/deploy.yml)，点 **Run workflow**。
3. 工作流分支保持 `main`；`ref` 默认 `main`，也可填完整 40 位提交 SHA。
4. 正式发布不要勾选 `check_only`；只检查代码时勾选它。
5. 点运行，等待 `Test and package` 和 `Publish to Alibaba Cloud` 都变绿，再打开网站确认。

测试和安装验证在 GitHub 托管 runner 上执行，不在服务器增加常驻 Actions runner。发布使用测试通过的那个提交生成的包；多个发布请求按顺序执行。服务器不需要 GitHub 仓库读取凭据，也不需要手工上传代码。

发布按以下顺序处理：

1. 检查包路径、文件类型、Python 语法、依赖固定版本和剩余空间。
2. 依赖没变则复用环境；依赖变化先以 `hl-build` 创建新环境，仅安装 wheel。准备失败不会停服务。
3. 开启维护标志，暂停网页、采集器和备份任务，使用 SQLite backup API 生成一致性快照。
4. 更新代码，保留服务器 `config.json`、`data/`、`logs/`、`wallets.csv` 和外部密码文件。
5. 以 `hl-monitor` 执行数据库初始化，启动网页并检查健康接口，再启动采集器并等待新的成功采集时间。
6. 恢复备份定时器，写入成功版本，解除维护状态。失败则恢复更新前的代码、环境、数据库和原服务状态。

期间网站会短暂返回 503。成功日志包含 `DEPLOY_OK commit=... backup=...`。发布不会自动安装仓库中的 root 接收器、systemd unit 或 Nginx 配置变更；这些基础设施改动需管理员另行审核并安装。修改仓库 `config.json` 也不会改变现有服务器配置。

部署备份和依赖缓存目前不自动清理；随更新次数增长，应检查磁盘。保留当前使用的环境及恢复所需快照后，再由管理员清理确定不再需要的历史内容。

## 5. 日常检查与日志

```bash
systemctl is-active hyperliquid-dashboard.service hyperliquid-collector.service hyperliquid-backup.timer
systemctl status hyperliquid-dashboard.service hyperliquid-collector.service --no-pager
curl --fail --silent --show-error http://127.0.0.1:8501/_stcore/health
curl --fail --silent --show-error http://47.93.63.100/_stcore/health
cat /opt/hyperliquid-monitor/.deployment.json
journalctl -u hyperliquid-collector.service -n 100 --no-pager
journalctl -u hyperliquid-dashboard.service -n 100 --no-pager
tail -n 100 /opt/hyperliquid-monitor/logs/collector.log
```

两个健康接口正常时返回 `ok`。网页可打开只说明网页服务正常，还应在登录后的“系统状态”检查采集成功时间和错误信息；空钱包列表下成功一轮不等于已验证真实钱包的完整采集。

需要重启应用时：

```bash
systemctl restart hyperliquid-collector.service hyperliquid-dashboard.service
```

首次安装脚本拒绝覆盖已存在的应用目录，不用于日常更新。不要在运行目录执行 `git pull`，也不要用首次启用脚本代替更新。

## 6. 备份与恢复

### 每日备份

`hyperliquid-backup.timer` 按服务器本地时区每天 04:15 触发，并随机延后最多 10 分钟；错过执行时间会补跑。实际下一次时间以服务器显示为准：

```bash
timedatectl
systemctl list-timers hyperliquid-backup.timer --all
systemctl start hyperliquid-backup.service
journalctl -u hyperliquid-backup.service -n 30 --no-pager
ls -lh /opt/hyperliquid-monitor/data/backups/
```

每日任务固定备份 `data/monitor.db`，使用 SQLite backup API 并检查完整性，最多保留最近 7 份。若人工更改数据库路径，应同时调整备份任务。每日备份不包含密码配置或 `auth-state.db`。

### 部署失败

先看 Actions 的部署日志。显示 previous version restored 表示接收器已执行回滚，再核对服务和网站；若提示 rollback needs attention，网站会保持维护状态，日志会给出快照路径。此时应暂停后续发布并检查：

```bash
systemctl status hyperliquid-dashboard.service hyperliquid-collector.service --no-pager
journalctl -u hyperliquid-dashboard.service -u hyperliquid-collector.service -n 150 --no-pager
ls -lt /var/backups/hyperliquid-monitor/deployments/
df -h /opt/hyperliquid-monitor
```

快照内的 `rollback.json` 记录代码文件和数据库的对应关系，`code/` 保存更新前的受管文件，`database-*.db` 是数据库副本。不要仅删除维护标志后继续发布，应先确认代码、环境、数据库和服务均已恢复。

### 手动恢复的原则

1. 选定并校验快照，保留当前故障现场和配置；明确恢复会回到快照时间点。
2. 保持维护状态，停止采集器、网页和备份定时器及正在执行的备份任务。
3. 按快照清单恢复匹配的代码、依赖环境和数据库。旧环境可能在环境缓存目录中，避免将新代码与旧数据库任意组合。
4. 数据库恢复必须在所有写入进程停止后处理，同时处理目标库残留的 `-wal`、`-shm`；恢复文件的 `hl-monitor` 所有权和私有权限，再运行 SQLite `PRAGMA quick_check`。
5. 先启动网页检查健康，再启动采集器并确认新的成功时间，最后恢复定时器、解除维护状态并检查公网访问。

只需退回旧程序时，可在 Actions 的 `ref` 填旧提交 SHA 再发布。这不会自动把数据库恢复到历史时间点，必须确认旧代码兼容当前数据库。

同服务器快照不能应对整机或磁盘丢失。完整恢复还需要单独、安全保存服务器 `config.json`、外部密码文件和基础设施配置；本次未配置异地备份。

## 7. 密码维护

当前密码由所有者掌握，不需要提供给部署流程。更换时，由管理员在终端亲自创建一个尚不存在的新文件，输入并确认至少 10 个字符的密码：

```bash
/opt/hyperliquid-monitor/.venv/bin/python /opt/hyperliquid-monitor/auth.py /etc/hyperliquid-monitor/auth.next.json
chown root:hl-monitor /etc/hyperliquid-monitor/auth.next.json
chmod 640 /etc/hyperliquid-monitor/auth.next.json
mv /etc/hyperliquid-monitor/auth.next.json /etc/hyperliquid-monitor/auth.json
systemctl restart hyperliquid-dashboard.service
```

`auth.py` 拒绝覆盖已有文件；如 `auth.next.json` 已存在，先查明来源，不要直接覆盖。更换后旧会话失效，需要重新登录。连续失败触发锁定时，正常处理是等待 15 分钟，不通过重启清除限制。

## 8. 资源占用基线

2026-11-20 的一次空载采样（0 个监控钱包、无历史数据）：

| 项目 | 当时读数 |
| --- | --- |
| 采集器 | 约 31.9 MiB RSS，CPU 约单核的 0.036% |
| 网页进程 | 约 134.6 MiB RSS，CPU 约单核的 0.514% |
| 整机 CPU | 约 2.28% |
| 整机可用内存 | 约 952.9 MiB；Linux 可见总内存约 1608.9 MiB |
| Swap 已用 | 约 185 MiB |
| 应用目录 | 约 446 MiB，主要是 Python 环境 |
| 系统盘剩余 | 约 9.93 GiB |

这些读数包含服务器原有其他进程的影响，不能推算多个活跃钱包、多人查看网页或长期历史积累时的占用。可用以下命令重新采样：

```bash
systemctl show hyperliquid-dashboard.service hyperliquid-collector.service -p MainPID -p MemoryCurrent -p CPUUsageNSec
free -h
df -h /
du -sh /opt/hyperliquid-monitor /var/backups/hyperliquid-monitor /var/cache/hyperliquid-build
```

`CPUUsageNSec` 是累计 CPU 时间，不是即时百分比；需要按时间差计算。关注磁盘中数据库、部署快照和环境缓存的增长，常驻服务没有额外的 CI runner。

## 9. 验证记录与后续边界

2026-11-20 已通过一次真实 Actions 发布：[Deploy #2](https://github.com/zhumetro/hyperliquid-wallet-monitor/actions/runs/44760368348)。发布提交为 `b6d36bf2104e733882aa82516bd1ac5adc915a65`，整次运行约 1 分钟，测试打包 39 秒，发布 job 14 秒；该时长不等于网站维护时间，也不是以后每次发布的保证。

- 28 项测试通过，包括认证、页面访问、WAL 备份、压缩包校验和模拟服务失败回滚。
- 正式发布后核对成功版本、密码与配置指纹、数据库计数及 `quick_check`；网页、采集器和备份定时器均正常。
- 公网 HTTP 返回 200，健康接口返回 `ok`，未登录页面仍要求密码；采集器产生新的成功时间。
- 受限 SSH 账号拒绝普通命令和无效 SHA。测试部署后，本机临时私钥已删除。
- 本次生产发布成功，未人为破坏生产服务验证回滚；失败恢复由隔离测试覆盖。
- 此时钱包数为 0；真实活跃钱包负载、长时间稳定性、变化依赖后的线上构建路径及异地灾备未完成实测。

本文是部署记录，不会因文档提交自动更新服务器。查询当前实际应用版本应以服务器 `.deployment.json` 和对应 Actions 成功日志为准。


## 10. 临时 HTTPS 诊断链接（按需开启）

诊断服务默认关闭。需要时可临时生成一个 HTTPS 链接，把链接发给 ChatGPT 读取诊断包；不需要下载日志文件。实现使用 Cloudflare Quick Tunnel，不要求为服务器 IP 配置域名或修改现有网站的 HTTP 入口。

### 一次性启用准备

1. 在服务器按 Cloudflare 官方 Ubuntu 安装说明安装 `cloudflared`，并确认 `cloudflared --version` 正常。Quick Tunnel 由 Cloudflare 提供临时公网 HTTPS 入口；请求会经过 Cloudflare，启用前应接受该第三方处理诊断数据。
2. 创建只允许 root 和服务组读取的随机令牌文件：

```bash
sudo install -o root -g hl-monitor -m 0640 /dev/null /etc/hyperliquid-monitor/diagnostics.env
TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
printf 'HL_DIAGNOSTICS_TOKEN=%s\n' "$TOKEN" | sudo tee /etc/hyperliquid-monitor/diagnostics.env >/dev/null
sudo chown root:hl-monitor /etc/hyperliquid-monitor/diagnostics.env
sudo chmod 640 /etc/hyperliquid-monitor/diagnostics.env
```

3. 为采集器添加 systemd 环境文件：

```bash
sudo systemctl edit hyperliquid-collector.service
```

写入：

```ini
[Service]
EnvironmentFile=/etc/hyperliquid-monitor/diagnostics.env
```

保存后执行：

```bash
sudo systemctl daemon-reload
sudo systemctl restart hyperliquid-collector.service
```

确认采集器仍正常运行。诊断 API 只绑定 `127.0.0.1:8765`，不要在安全组、防火墙或 Nginx 中开放/代理 8765 端口。

### 每次需要诊断时

在服务器运行：

```bash
sudo /opt/hyperliquid-monitor/.venv/bin/python /opt/hyperliquid-monitor/diagnostics_link.py --days 1 --ttl-minutes 30
```

命令会启动临时 Cloudflare HTTPS 隧道并打印诊断链接。把打印出的完整链接发给 ChatGPT；命令窗口保持运行，读取完成后按 `Ctrl+C`，脚本会撤销分享令牌并关闭隧道。即使没有手动结束，链接也会在 30 分钟后失效。默认读取最近 24 小时；需要 7 天时使用 `--days 7`。有效期可在 5 至 30 分钟之间设置。

### 分享链接包含什么

- 采集器总体状态、钱包级采集结果、数据库表计数。
- WebSocket 连接、消息和重连状态。
- 钉钉通知队列状态（不包含 Webhook 或签名密钥）。
- SQLite 完整性检查和数据库大小。
- 指定时间范围内的最近日志及错误/警告日志。

分享链接是随机高熵凭证，最多允许 10 次读取；服务器只保存令牌哈希，分享状态只在采集器进程内存中，重启采集器会使所有现存分享链接失效。创建链接必须持有本机诊断主令牌；分享链接只读，不允许数据库写入、任意 SQL、文件下载、Shell、服务控制或交易操作。所有响应设置禁止缓存和搜索引擎索引。

日志会对常见 token、密码、Webhook 字段做基础脱敏，但无法保证识别任意业务文本中的所有秘密。分享前仍应确认日志中没有不应披露的信息。诊断包会包含钱包地址、钱包标签及交易监控运行信息。Cloudflare Quick Tunnel 是临时第三方中转服务，Cloudflare 能处理经过其边缘网络的请求内容；不要用它传输私钥、交易所凭据或其他秘密。

链接是否能被 ChatGPT 当前的读取环境访问，必须在首次部署后用实际生成的链接验证。若读取失败，不要把诊断主令牌发给 ChatGPT，也不要改为开放 8765 公网端口；应先检查临时 HTTPS 隧道状态。
