# 参与青序开发

欢迎提交有关期货策略研究、回测可复现性、交易安全和运行稳定性的改进。

## 报告问题

请提供平台版本、Python 与 TqSdk 版本、最小复现步骤、预期结果和实际结果。用合成数据说明问题。涉及行情时，请注明交易所、合约月份、周期和交易日，尤其是夜盘跨日的情况。

请勿在公开 Issue、提交记录或附件中包含账户、真实持仓、成交、访问令牌、密码或私人策略。发现安全问题时请使用仓库 Security 页的私密报告入口，避免公开可用于攻击的细节。

## 提交修改

1. 从主分支创建单独的工作分支。一次提交集中解决一个问题。
2. 保留中文模块说明。策略使用原生 Python 和官方 TqSdk 接口，主合约在运行前绑定。
3. 使用隔离数据和离线替身验证，不让测试自动连接账户、下单、撤单或平仓。修改交易相关功能时说明对既有风控、持仓和恢复行为的影响。
4. 提交前检查暂存差异，确保没有本机路径、凭据、数据库、运行日志或构建产物。

按 [README](README.md) 安装依赖后，可在项目根目录做基础检查。

```powershell
.\.venv\Scripts\python.exe scripts/check_environment.py
.\.venv\Scripts\python.exe -m compileall -q app scripts strategies
Push-Location web
npm.cmd run build
Pop-Location
```

请在 Pull Request 中写明改动范围、实际执行的验证及尚未验证的场景。提交的代码应由你原创或具有兼容的授权，并可按本仓库的 [MIT 许可证](LICENSE) 分发。
