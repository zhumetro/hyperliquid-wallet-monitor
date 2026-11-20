# Hyperliquid Trader Monitor V2.0

本项目基于 V1 升级：用户级 WebSocket 实时成交、REST 历史成交补录、账户状态快照、动态钱包管理、交易周期重建。只读公开数据，不需要钱包私钥。

## 采集设计和限制

- 用户级 WebSocket 订阅 `userFills`，对启用钱包列表前 10 个建立订阅。Hyperliquid 对同一公网 IP 的 user-specific 订阅最多覆盖 10 个不同用户；同 IP 多开连接不能绕过。
- 所有启用钱包都通过 REST `userFillsByTime` 定期补录；实时与补录数据通过数据库唯一键去重。首次同步默认回补最近 30 天，但官方历史查询可用范围有限（最近 10,000 条），不能保证更早历史完整。
- 账户权益、保证金、持仓、杠杆等通过 REST `clearinghouseState` 按 DEX 轮询快照，不是 WebSocket 逐笔历史状态。
- 账本事件通过 REST `userNonFundingLedgerUpdates` 轮询。资金费率暂未分摊到交易周期。
- 钱包管理写入 SQLite；collector 每轮重新读取，不需重启。停用钱包保留历史数据。
- 交易周期由成交方向、`startPosition`、数量和价格重建。数据起点缺失或仓位不连续时必须人工核验。

## Windows 本地测试

1. 安装 Python 3.12。
2. 运行 `install.bat`。
3. 运行 `start_collector.bat`，再运行 `start_dashboard.bat`。
4. 在“钱包管理”添加测试钱包；无需重启 collector。
5. 查看“历史成交”“账户状态”“交易周期”“系统状态”。
6. 连续运行 24–48 小时，测试断网恢复、collector 重启、钱包暂停/恢复。

## 云端部署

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
- 周期净盈亏当前按已实现盈亏减手续费显示，未扣资金费。
- 当前版本不自动跟单、不存储私钥。
