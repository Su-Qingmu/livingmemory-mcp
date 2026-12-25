# 双模式安装向导（简易/极客）

- 首次运行（无 lm-config.json、数据库不存在、无 LM_* 环境变量）进入向导；已有部署不打扰。
- 三路一致落同一配置文件（LM_CONFIG 指定，或数据库同目录 lm-config.json）：CLI 交互、非交互（setup --mode simple|geek --non-interactive / LM_MODE）、Dashboard /setup 引导页（无配置时免鉴权，落盘后恢复鉴权）与 /settings 设置页。
- 简易模式只问必须项（数据库路径、传输、host/port、向量开关、总结开关），推荐默认值一路回车；HTTP 模式 setup 时生成管理员 token（只显示一次）。极客模式全量分组（基础/向量/自动摄入/身份权限/日志）。
- 危险参数标 ⚠ 重点提醒：数据库路径、host 暴露、embedding 模型/维度（索引失效）、总结每日上限、限流过低；改动需二次确认（CLI --yes / 页面勾选）。
- 校验失败中文错误+修复建议；写配置原子化+旧配置 .bak 备份。
- 后续更改：config show（逐项标来源：命令行>环境变量>配置文件>默认值）/ config set / config mode，模式切换不丢已有值；环境变量优先级高于配置文件。
