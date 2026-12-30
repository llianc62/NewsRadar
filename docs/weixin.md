# 微信个人号

微信通道默认关闭。先在 NewsRadar 主机上扫码登录，再启用通道并启动 daemon：

```bash
python -m cli weixin login   # 显示绑定二维码；若微信要求 PIN，会在终端提示输入
```

在 `config/config.yaml` 中将 `weixin.enabled` 设为 `true`，然后运行 `python main.py`。
Bot 凭证保存到 `~/.newsradar/weixin/account.json`（权限 `0600`），不会写进 YAML 或 Git。
`allow_from` 默认只允许扫码登录的微信用户；不要将该 Bot 暴露给不可信发送者。

首版仅支持**个人私聊文字问答**，并复用 PostgreSQL 中的 Agent 会话。群聊、媒体和定时主动推送暂不支持。
微信端没有网页审批弹窗，因此 NewsRadar 的普通工具策略会继续拒绝需要人工审批的高等级工具。
同一个 iLink Bot 只能由一个进程轮询；不要同时让 OpenClaw 和 NewsRadar 使用同一账号。

**Agent 选择**：默认对话走"默认助手"（与网页聊天共用，具有跨会话长期记忆）。`weixin.agent_id` 可把整个通道指向某个自定义角色；微信里发 `/agent 名字或ID` 临时切换、`/agent 默认` 切回、`/agent` 查看可用角色（命令由代码处理，不消耗模型调用）。每个微信账号对应一个 PostgreSQL 会话，对话每轮结束后自动触发记忆提炼。
