# 工作约定

- 代码改动完成并验证后，默认直接 `git commit` 并推送到 `main`，不需要每次先向用户确认。
- 提交信息用中文，沿用现有前缀风格：`feat:` / `fix:` / `refactor:`。
- 长期运行的后台服务（开发服务器等）一律通过 `dev.bat` / `dev.ps1` 启停（start/stop/status/restart），不要手动裸起隐藏进程；需要重启服务时用 `dev.bat restart`。
- 尝试重启或者启动服务之前，先确认服务是否已经启动，如果已经启动，则不需要你二次启动服务。
- 确实需要重启才能验证改动时（例如 `--reload` 卡在 Reloading、页面还是旧代码），**由 Agent 直接执行 `dev.bat restart`**，前台跑完即返回；不要用后台任务、`run_in_background` 或「后台 shell + sleep」把进程吊住。执行后必须用 `dev.bat status` 复核：若进程已随命令结束消失（Agent 的 shell 退出会把子进程一并回收），如实汇报并请我在自己的终端跑一次，不要反复重试，也不要转用 schtasks / COM 等绕过手段（这些已被安全策略拦截）。

