# 版本与构建标识

客户端、服务端、Windows 安装包和 QMT 策略共用一个发行版本。Python 包、策略生成器和发布流程从 [version.py](https://github.com/realqiyan/qmt-rpyc/blob/master/src/qmt_rpyc/version.py) 读取版本号。用 `qmt-rpyc-client --version` 和 `qmt-rpyc-server --version` 查看本机安装的版本。

版本采用 `MAJOR.MINOR.PATCH` 格式。在 1.0 之前，破坏性变更升级 MINOR，兼容修复升级 PATCH。预发布使用 `rcN`。已发布版本及标签不可覆盖。调试未发布的构建时，无需每次都增加发行版本。

两份 README 和使用指南只在安装要求、操作步骤或行为变化时更新。下载链接指向[最新正式版](https://github.com/realqiyan/qmt-rpyc/releases/latest)，首次安装示例使用包名，指定版本的示例用 `X.Y.Z` 占位。

## 策略构建标识

```text
QMT_RPYC_BRIDGE ready; version=<发行版本>; build=<16位十六进制指纹>; read_only=False
```

策略启动日志中的 `build` 取策略内容 SHA-256 的前 16 个十六进制字符。生成器自动计算这个可复现的指纹，用于区分同一未发布版本下的不同策略内容，无需手工添加修订标签。该指纹仅用于识别构建，不用作版本号或安全签名。策略使用 GBK 编码，兼容 Python 3.6。

## 兼容编号

公共契约兼容编号和内部桥协议兼容编号用于通信校验。在 0.x 阶段，两项编号统一取发行版本的 MINOR。发布新的 MINOR 时同步调整两项编号，PATCH 修复保持不变。

客户端和服务端协商时还会校验契约哈希。即使只给公共模型增加可选字段，也会改变哈希，须升级 MINOR。跨 MINOR [升级或回退](setup.md#升级与回退)时，客户端、服务端和策略必须配套更新。各版本的变更见[更新日志](https://github.com/realqiyan/qmt-rpyc/blob/master/CHANGELOG.md)。

诊断和错误报告应明确使用“契约兼容编号”或“桥协议兼容编号”。用户安装和升级以软件发行版本为准。

## 发布检查

### 准备与验证

1. 从已同步的 `master` 开始，确认工作区没有无关改动，目标版本和标签尚未发布。
2. 在 `src/qmt_rpyc/version.py` 设置 `__version__`，将 `install-server.bat` 的 `QMT_RPYC_VERSION` 固定为同一版本，在 `CHANGELOG.md` 记录本次变更。`install.ps1` 中的最低支持版本只在安装要求变化时调整。
3. 审阅本次发布的完整差异。运行 `python -m pytest tests/ -v -m "not live"`，确认全部适用的非实机测试通过。
4. 用 `python -m build --outdir <temp-dir>` 在空临时目录中生成 wheel 和 sdist，再运行 `python -m twine check <temp-dir>/*`。
5. 扫描所有受版本控制的文件和解包后的 wheel、sdist，排除真实密钥、账户号、证书、本机 QMT 路径、日志及其他本地环境数据。
6. 在全新虚拟环境安装该 wheel，分别运行 `qmt-rpyc-client` 和 `qmt-rpyc-server` 的 `--help` 与 `--version`，核对版本。

### 发布

将发布准备作为一笔独立的 Conventional Commit 提交。在该提交上创建与软件版本匹配的附注标签 `v<version>`，再推送提交和标签。推送标签会触发 `.github/workflows/release.yml`。CI 通过后，工作流创建 GitHub Release，并将候选版发布到 TestPyPI、正式版发布到 PyPI。
