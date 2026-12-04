# 价格工作台 · 一键部署版

[直接下载启动程序](https://github.com/jiarongxu494-dotcom/price-workbench-auto/releases/download/auto-v2026.12.04-r3/Start.exe) · [下载ZIP](https://github.com/jiarongxu494-dotcom/price-workbench-auto/releases/download/auto-v2026.12.04-r3/price-workbench-auto-windows.zip)

价格工作台 · 一键部署版（2026-12-04）

发给别人：发送整个 ZIP，或单独发送 Start.exe。
对方使用：完整解压 ZIP → 双击 Start.exe；单独收到 EXE 时可直接双击。
程序自动安装、打开本机网页并连接数据库。以后双击桌面“TOPDON 价格工作台”。

支持 Windows 10/11 64位，无需安装 Python、Node.js、Git，也无需管理员权限。
第一次安装一般需要数秒，文件较多时请等待，避免连续双击。
首次中台导入需要登录自己的中台/钉钉账号；自动抓价使用电脑已有的 Edge 或 Chrome。
日常价格查看、编辑、保存可离线使用。中台导入和抓价需要联网；自动任务需开机并登录 Windows。
定时任务注册受公司策略限制时，工作台仍会打开；可在“中台导入 / 自动抓价”重试启用。

数据保存在各自电脑：%LOCALAPPDATA%\TOPDON\PriceWorkbenchAuto
程序保存在：%LOCALAPPDATA%\TOPDON\PriceWorkbenchAutoApp\versions
升级沿用现有数据库，升级前自动备份；分发包仅有90天示例，不包含发送人的业务数据库或登录状态。
每个人默认独立保存数据。移交自己的业务数据：旧电脑“导出业务备份” → 新电脑“开始编辑” → “导入业务备份”。
单独发送“导出分享网页”仅供查看和试算；完整编辑使用本启动程序。

无法启动时：弹窗会显示具体原因，诊断位于数据目录 launch-error.txt；服务日志为 service.log。
端口被占用时会提示关闭占用程序；不会把其他程序误当作已启动。
如果公司 Windows 策略拦截未签名程序，请交由公司 IT 放行。本包没有数字签名。
