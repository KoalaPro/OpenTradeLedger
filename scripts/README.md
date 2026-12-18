# 发布前检查

在仓库根目录运行 `python scripts/privacy_audit.py`，再按[本地验证命令](../docs/PROJECT.md#4-本地验证命令)运行后端测试、前端测试和生产构建。

## 版本与发行说明

发版前核对 `pyproject.toml`、`backend/src/opentradeledger/__init__.py`、`web/package.json` 和 `web/package-lock.json` 中的版本。锁文件的顶层版本与根包版本都应与目标版本一致。

使用带注释的 Git 标签发布。首行以标签名和空格开头，空一行后列出用户可以直接体验的变化。以下是一个示例。

```text
v1.4.45 · 带单员收益曲线与多平台同步优化

- 跟单监控支持查看带单员的公开收益曲线。
- 多家交易所可同时同步，同平台账户保留原有同步顺序。
```

推送版本标签后，核对 GitHub Releases 的标题、正文、升级包和 SHA-256 校验值，再确认对应版本的 Docker 镜像已构建完成。重新构建同一版本会保留发布页上的标题和正文。
