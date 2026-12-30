<div align="center">

<img src="web/src/assets/ledger-logo.png" width="76" alt="交易账本 Logo" />

# 交易账本 · OpenTradeLedger

**部署在电脑或 NAS 上的多交易所只读账本，逐笔核对成交、手续费、资金费和实际盈亏。**

**交易所 API 只用于读取账户数据。** 在交易所创建 API Key 时，只需开启读取权限。通过设置页添加的凭证仅加密保存在运行账本的电脑或 NAS 上。同步时，账本向对应交易所发送 API Key、签名等鉴权信息，查询余额、成交和资金流水。

[![CI](https://github.com/KoalaPro/OpenTradeLedger/actions/workflows/ci.yml/badge.svg)](https://github.com/KoalaPro/OpenTradeLedger/actions/workflows/ci.yml)
[![Docker GHCR](https://github.com/KoalaPro/OpenTradeLedger/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/KoalaPro/OpenTradeLedger/pkgs/container/opentradeledger)
[![License: MIT](https://img.shields.io/badge/开源协议-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![React 19 + Vite](https://img.shields.io/badge/前端-React%2019%20%2B%20Tailwind%20v4-38BDF8.svg)](web/package.json)
[![交易所只读访问](https://img.shields.io/badge/交易所访问-只读-10B981.svg)](backend/src/opentradeledger/security/readonly_guard.py)

[项目主页 (README.md)](README.md) · [项目与架构说明](docs/PROJECT.md) · [发行说明](https://github.com/KoalaPro/OpenTradeLedger/releases) · [贡献指南](CONTRIBUTING.md) · [English Documentation](README.en.md)

</div>

**v1.4.49** · 新增全部 11 家交易所订单收益率与杠杆展示（严格遵循各平台官方口径，缺失历史杠杆平台支持同步实时捕获），交割明细补全待结算预估返佣、返佣后实际手续费花费（含双边 bps）及返佣前后收益率对照，并升级易币资金账户返佣自动到账识别与小额充值防误判保护。[查看发行说明](https://github.com/KoalaPro/OpenTradeLedger/releases/tag/v1.4.49)

---

> 中文主文档已设为主页 [README.md](README.md)，完整图文与实机演示视频请直接查看 [README.md](README.md)（本文件保持同步兼容引用）。

### 实机演示视频与快速入口

- **[🎬 点击观看 / 下载高清完整演示视频（MP4 · 1600×1000）](docs/demo/opentradeledger-demo.mp4)**
- **中文完整使用与 NAS 部署指南**：[README.md](README.md)
- **核心架构与精算核账说明**：[docs/PROJECT.md](docs/PROJECT.md)
- **English Documentation**：[README.en.md](README.en.md)
