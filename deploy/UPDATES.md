# 一键更新

当前服务器信息、日常维护和恢复步骤见 [部署与运维手册](OPERATIONS.md)。本文说明发布机制及首次启用方式。

首次配置完成后，进入 GitHub 仓库 **Actions → Deploy → Run workflow**，保持 workflow 分支为 `main`，直接点击运行。

- `ref` 默认 `main`，也可填写已知完整提交 SHA。实际发布的是测试通过的那个提交，不会在测试后重新拉取可能变化的 main。
- `check_only` 勾选时仅测试和打包，不连接服务器。
- 只有手动触发会更新服务器，普通 push 不自动发布。多个发布请求排队执行，不会互相取消。

测试在 GitHub 托管的 Ubuntu 22.04 / Python 3.10 runner 上执行，不增加服务器的常驻进程。测试和部署分属不同 runner；SSH 私钥仅提供给部署步骤。使用固定版本的官方 Actions，服务器 SSH 主机公钥固定在 `deploy/known_hosts`。

## 发布行为

发布前检查压缩包路径、文件类型、源码语法、依赖锁定和剩余空间。拒绝链接、路径越界和运行数据；保留服务器的 `config.json`、`data/`、`logs/`、`wallets.csv`、`/etc/hyperliquid-monitor/auth.json`。

依赖未变化时直接复用当前虚拟环境。依赖变化时提前以无登录权限的 `hl-build` 用户创建独立环境，仅安装固定版本的 wheel；准备失败不会停止原服务。环境会缓存于 `/opt/hyperliquid-monitor-envs/`，构建缓存位于 `/var/cache/hyperliquid-build/`。依赖环境与部署备份目前不自动清理，需结合剩余磁盘定期管理。

发布时临时返回 HTTP 503，暂停两个应用服务和备份任务，使用 SQLite backup API 备份数据库，再替换代码并以 `hl-monitor` 用户执行数据库初始化。先验证网页健康状态，再启动采集器并等待新的成功采集时间，最后恢复网页访问。期间网站会有短暂不可用。

失败时恢复更新前的代码、Python 环境、数据库和服务状态；回滚失败时保持维护状态，并在 Actions 日志中给出备份目录。部署备份保存在服务器 `/var/backups/hyperliquid-monitor/deployments/`。每日数据库备份仍按原计划保留最近 7 份。部署备份包含更新前的数据，因此回滚会回到该快照；恢复访问前，新增采集数据可能被重新补录。

## 首次启用

由服务器管理员审核并运行：

```bash
bash deploy/enable-actions.sh /安全目录/actions-deploy.pub
```

脚本新增 `hl-deploy` 账号，只接受指定 Ed25519 公钥；该公钥被强制限定为 `deploy FULL_COMMIT_SHA` 命令，不能申请 shell、PTY、端口转发或运行任意 sudo 命令。账号的家目录和 authorized_keys 由 root 所有，部署接收器固定安装在 `/usr/local/sbin/hyperliquid-deploy`。

将配对私钥保存在此仓库 Actions secret **`HL_DEPLOY_SSH_KEY`**。私钥不进入仓库和发布包。服务器只保存公钥，不需要 GitHub token，也不需要 GitHub 仓库读取密钥。

发布脚本不会自动更新 root 部署接收器、SSH 权限、systemd unit 或 Nginx 配置。需要调整这些管理权限或基础设施时，应由管理员单独审核并重新安装对应配置；仓库普通应用更新不能借此获得 root 执行权限。

## 验证及版本

Actions 成功后可在日志查看 `DEPLOY_OK commit=...`。服务器当前版本保存在 `/opt/hyperliquid-monitor/.deployment.json`。要重新发布一个旧提交，在 ref 输入该提交 SHA；这会发布旧程序，但不会主动将数据库恢复到历史快照，需确认旧程序与现有数据库兼容。

本地检查：

```bash
python -m unittest discover -v
bash -n deploy/*.sh
```
