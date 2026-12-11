# V1 入口退役

本次为不保留兼容接口的 2.0 升级。以下旧源码和对应实现测试从活动工作区删除，原版可从 Git 基线 `<pre-v2-baseline-commit-sha>` 查阅；历史业务证据、运行数据和生产配置未删除。

通用任务服务替代 VPS Codex/Cursor 进程、固定 provider 路由、旧 HTTP SDK、模型目录同步和旧代理。原来的定时工程审计、依赖通知、账户诊断、组合提案及固定策略编排不再自动运行。需要这些功能时由调用方提交材料与目标，不能恢复旧 workflow 作为兼容入口。

SOXL、Global ETF、CN 研究入口在对应策略仓；平台候选修复在 LongBridgePlatform；共享 watcher、漂移审查、工程材料审查在 QuantPlatformKit；监控日报的消费和发送仍在 ops/quant-monitor。候选采用、数据准入和金融权限仍由业务方控制。

旧 Cloudflare 看板（`cloudflare/ai-gateway-dash` 与 `publish-ai-gateway-dash.yml`）仅保留历史提交记录，已从活动工作区移除；相关身份配置核对资料保留于本目录。云端旧服务停用和已部署工作流的切换按 V2 迁移进度推进。

删除的源码与测试文件共 212 个。

## 2026-12-11：V1 Quant Monitor 整体退役

Owner 批准整体退役 V1 Quant Monitor（`ops/quant-monitor/`，含四市场生命周期漂移监控、Azure Blob 状态、运行诊断、日报消费与 VPS 部署脚本，以及 `quant-monitor-inputs`、`quant-monitor-operational-diagnosis`、`release-azure-monitor`、`ai-unit-alert-tests` 工作流）。它监控的 `cn_equity`、`crypto` 源仓已不存在，Binance 实盘已退出。QuantSentinel Telegram 密钥同步保留，移至 `scripts/sync_sentinel_secret.py`。V2 哨兵按 V2 Layer 3 范围另行建设，不恢复旧监控。

云端收尾（Owner 已于 2026-12-11 核实）：QuantStrategyLab 量化系统在 Azure 上已没有任何资源，监控运行资源与存储均已不存在；日报只由 GCP Cloud Run 服务 `qsl-daily-digest` 经 Cloud Scheduler 发送。`QUANT_MONITOR_*` 相关 GitHub secrets/vars 与 Azure 联邦凭据的清理、以及 VPS 上是否仍有 `codex-quant` / `codex-daily-briefing` / `quant-ai-unit-alerts` systemd 定时器，本次未核实，仍由 Owner 确认。
