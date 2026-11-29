# 工作约定

- 代码改动完成并验证后，默认直接 `git commit` 并推送到 `main`，不需要每次先向用户确认。
- 提交信息用中文，沿用现有前缀风格：`feat:` / `fix:` / `refactor:`。
- 长期运行的后台服务（开发服务器等）一律通过 `dev.bat` / `dev.ps1` 启停（start/stop/status/restart），不要手动裸起隐藏进程；需要重启服务时用 `dev.bat restart`。
- 注意：本机环境变量把代理指向 `127.0.0.1:7890`，代理软件常未运行。所有网络操作一律直连，不走代理：代码里的外部请求用 `urllib.request.ProxyHandler({})` 屏蔽系统代理，git push 直接去掉代理环境变量执行。
