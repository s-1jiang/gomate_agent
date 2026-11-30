# MCP 测试范围

项目尚未接入 MCP 服务器。此目录记录协议测试的计划范围：

- initialize、initialized、tools/list 和 tools/call。
- stdio 正常退出、取消与超时。
- 签名绑定目标服务、参数与有效期。
- 工具预算、用户归属与会话隔离。

现有工具权限测试位于 `tests/integration/test_security_contracts.py`，业务隔离测试位于 `tests/isolation/`。模块状态见 [实现状态](../../docs/IMPLEMENTATION_STATUS.md)。
