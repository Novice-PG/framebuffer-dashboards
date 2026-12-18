anbernic 交互式仪表盘 (640x480, 中文)
======================================

启动: 在设备终端输入 anbernicdash  (等价命令: /home/anbernic/dashboard/run.sh)
退出: q / ESC / Ctrl-C（在启动它的终端）、touch .quit、pkill -f dashboard.py
      退出会清屏、恢复光标；控制台复位后提示符从左上角重新显示。

界面 (4:3 屏；字体统一等比放大不变形，四卡片行和天气面板纵向拉长填满整屏):
  顶栏   ANBERNIC + IP + 电池图标(百分比居中) + 时间 + 中文日期
  卡片1  处理器: 总使用率 + 四核占用(C0~C3 带小条)
  卡片2  内存: 使用率 + 已用/总量 MB
  卡片3  温度: SoC 温度(小框)
  卡片4  实时网速: ↓下载 / ↑上传 KB/s 或 MB/s (按默认路由网卡自动采样)
  天气   新疆墨玉县: 今天实况(体感/湿度/风速) + 未来7天预报


其他:
  - 顶栏电池图标每秒刷新：读 axp20x-battery 的 capacity/status，
    按电量填充，数字画在图标内居中，仅 status 为 Charging/Full 时右侧显示闪电；
    颜色按电量：≤20% 红色、21~60% 黄色、≥61% 绿色
  - 屏幕 640x480 32bpp BGRA；方向正常，不旋转
  - 字体按 4/3 等比放大保持原比例；只拉开卡片/天气面板的纵向间距，图标不拉伸
  - 启动时隐藏控制台光标；光标隐藏/显示写当前控制终端 /dev/tty
  - fb0 若处于 blank 状态，靠 FBIOBLANK ioctl 点亮，不需要 root
  - 天气每 10 分钟后台刷新(不卡画面)，离线用缓存 weather.json，
    标题显示 "· 缓存" (橙色)，在线为 "· 实时" (青色)
  - 断网 1 秒内变 "· 缓存"；网络一恢复立即重新抓取，抓到就变 "· 实时"。
    抓取失败后 5 秒重试，之后 10/20/40 秒逐次放慢，最长 45 秒一次
  - 天气主接口被卡住(TLS 握手超时)时，自动直连同服务的备用 IP 取数，
    仍按 api.open-meteo.com 校验证书，不改 DNS/系统的任何配置
  - 运行时所有输出写进 dashboard.log，不往 tty1 打印，避免刷屏叠在画面上
  - run.sh 单实例运行（重复启动会提示并退出），启动时清掉残留的 .quit
  - run.sh 退出时(含 kill -9)会恢复启动终端的设置和光标
  - 全部在 /home/anbernic/dashboard/，不改系统/服务/网络

卸载: sudo rm /usr/local/bin/anbernicdash && rm -rf /home/anbernic/dashboard
