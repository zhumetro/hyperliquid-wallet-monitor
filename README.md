# Hyperliquid Trader Monitor V2.1

在 V2.0 基础上增加三个研究页面：实时交易记录、交易分析、风险分析。保留原有钱包管理、账户状态、历史成交、交易周期和系统状态页面。只读公开数据，不需要钱包私钥。

## 新增页面

- **实时交易记录**：读取 `fills` 数据表，默认每 5 秒刷新；支持钱包、时间范围和行为类型筛选；显示成交价格、数量、名义价值、已实现盈亏、手续费、成交前仓位，并可查看原始成交 JSON。行为类型优先使用 Hyperliquid `dir` 字段，缺失时才根据 `startPosition`、`side` 和成交数量推断。
- **交易分析**：从 `trade_cycles` 统计已完成周期的胜率、净盈亏（已实现盈亏减手续费）、Profit Factor、平均盈利/亏损、累计净盈亏曲线、币种贡献和持仓时间；提供完整周期明细和重建备注。
- **风险分析**：按钱包和 DEX 分开显示账户权益快照曲线、快照采样区间最大回撤、经济杠杆、保证金使用率、最新持仓和最近账本事件。

## 重要口径与限制

- 实时交易记录展示的是已写入数据库的成交。页面自动刷新不等于直接连接 WebSocket；collector 必须运行，且钱包需启用。
- 行为标签属于交易所 `dir` 字段或基于成交前仓位的推断。反手成交、历史缺失和仓位断点需结合完整交易周期人工核验。
- 交易分析的周期净盈亏当前按已实现盈亏减手续费计算，尚未分摊资金费。盈利统计仅使用状态为 `CLOSED` 的周期。
- 交易周期重建依赖历史成交完整性和 `startPosition`。监控开始时已有仓位、历史成交缺失或仓位断点都可能影响周期归属、均价、持仓时长和盈亏。
- 风险分析的权益、回撤、杠杆和保证金数据来自定时 REST 快照，不是逐笔历史账户状态。最大回撤仅针对数据库已保存的采样点，历史采集起点较晚或快照缺失时会低估风险。
- 经济杠杆 = 总名义仓位绝对值 ÷ 账户权益，是计算指标，不等同于交易所设置的杠杆。多 DEX 分开分析，避免错误合并不同账户分区。
- 资金流水目前展示采集到的非资金费账本事件；未根据资金流调整权益曲线。资金费率尚未纳入周期净盈亏。

## 采集设计和限制

- 用户级 WebSocket 订阅 `userFills`，对启用钱包列表前 10 个建立订阅。Hyperliquid 对同一公网 IP 的 user-specific 订阅最多覆盖 10 个不同用户；同 IP 多开连接不能绕过。
- 所有启用钱包都通过 REST `userFillsByTime` 定期补录；实时与补录数据通过数据库唯一键去重。首次同步默认回补最近 30 天，但官方历史查询可用范围有限（最近 10,000 条），不能保证更早历史完整。
- 账户权益、保证金、持仓、杠杆等通过 REST `clearinghouseState` 按 DEX 轮询快照，不是 WebSocket 逐笔历史状态。
- 账本事件通过 REST `userNonFundingLedgerUpdates` 轮询。
- 钱包管理写入 SQLite；collector 每轮重新读取，不需重启。停用钱包保留历史数据。
- 交易周期由成交方向、`startPosition`、数量和价格重建。数据起点缺失或仓位不连续时必须人工核验。

## Windows 本地测试

1. 安装 Python 3.12。
2. 运行 `install.bat`。
3. 运行 `start_collector.bat`，再运行 `start_dashboard.bat`。
4. 在“钱包管理”添加测试钱包；无需重启 collector。
5. 检查“实时交易记录”“交易分析”“风险分析”以及原有页面。
6. 连续运行 24–48 小时，测试断网恢复、collector 重启、钱包暂停/恢复。

## 云端部署

后续更新支持 GitHub **Actions → Deploy → Run workflow** 手动一键发布。首次启用步骤、数据保留和失败回滚说明见 [一键更新](deploy/UPDATES.md)。

本地部署补充：网页现在必须配置访问密码，缺少配置时拒绝访问。密码使用随机盐和 PBKDF2-SHA256（600,000 次迭代），不保存明文。连续失败 5 次会对整个访问账户锁定 15 分钟，切换浏览器或重启网页进程不能重置计数；这也意味着他人可通过连续失败暂时阻止正常登录。会话最长 8 小时，退出、过期或密码哈希更换后需要重新登录，不使用持久登录 Cookie。

针对 Ubuntu 22.04 / Python 3.10 的首次安装文件在 `deploy/`。`bash deploy/install.sh` 安装到 `/opt/hyperliquid-monitor`，创建独立服务用户；已存在该目录时拒绝覆盖。安装脚本不会启动服务、设置密码或开放网页。`requirements.lock.txt` 固定本次验证所使用的 Python 依赖版本。

安装后，由管理员在终端亲自创建密码（至少 10 个字符）：

```bash
/opt/hyperliquid-monitor/.venv/bin/python /opt/hyperliquid-monitor/auth.py /etc/hyperliquid-monitor/auth.json
chown root:hl-monitor /etc/hyperliquid-monitor/auth.json
chmod 640 /etc/hyperliquid-monitor/auth.json
systemctl enable --now hyperliquid-collector.service hyperliquid-dashboard.service hyperliquid-backup.timer
```

网页只监听 `127.0.0.1:8501`。由管理员运行 `bash deploy/finish.sh`，交互设置密码、启动服务并添加针对 `47.93.63.100` 的 HTTP Nginx 入口；不会覆盖现有默认站点。首次部署中途失败时，应先检查已写入的文件后再处理，不可盲目重复运行脚本。

按所有者选择使用 HTTP，访问地址为 `http://47.93.63.100`。HTTP 不加密密码和页面传输，请仅使用专用、不复用的随机长密码。上线验证包括登录成功和失败、退出后访问、两个 systemd 服务状态以及 collector 的实际更新。

每日备份使用 SQLite backup API，在同一服务器的 `data/backups/` 保存最多 7 个完整副本；这不能替代异地备份，也不包含访问密码配置。生产使用需留意磁盘空间和数据库增长。中国内地公网网站的备案要求同样适用于纯 IP 访问，备案由所有者另行办理。

本地测试网页时，先用 `python auth.py /安全目录/auth.json` 创建哈希，再设置 `HL_AUTH_FILE` 指向该文件。`HL_AUTH_STATE` 可指定登录失败计数数据库，默认放在项目 `data/auth-state.db`。

1. 推送代码到 GitHub；不要提交 `data/`、`logs/`、`.venv/`、`wallets.csv` 或数据库。
2. 服务器 clone 仓库并安装 `requirements.txt`。
3. 首次启动自动创建 `data/monitor.db`；通过 Streamlit 钱包管理页添加地址。
4. 使用 systemd/supervisor 将 collector 设为常驻服务；Streamlit 单独运行并通过防火墙/VPN限制访问。
5. 定期备份 SQLite。更新前停止 collector 并备份数据库，更新后再启动。

## V1 数据迁移

V2 源码包不包含历史数据库。若要把旧 V1 历史带到服务器：先停止 V1 collector/dashboard，对 V1 SQLite 使用 SQLite backup API 生成一致性备份，再把备份放到服务器 `data/monitor.db`。V2 初始化会添加新表，不会删除原有 fills/snapshots/positions。不要直接在 V1 运行时只复制 `monitor.db` 主文件，因为 WAL 中可能还有未 checkpoint 的数据。

## 当前边界

- WebSocket 实时流仅订阅 `userFills`；账户状态和账本仍由 REST 轮询。
- 同一 IP 最多 10 个不同用户的 user-specific 订阅；超过 10 个的钱包用 REST 补录/轮询。
- 首次 30 天是请求窗口，不代表服务端一定能返回完整 30 天数据。
- 当前版本不自动跟单、不存储私钥。
