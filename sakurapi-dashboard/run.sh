#!/bin/bash
# Launch the sakurapi dashboard. Press q or ESC to quit.
cd "$(dirname "$0")"
# 单实例：同时起两个会一起写 fb0，屏幕闪烁
exec 9>.run.lock || exit 1
if ! flock -n 9; then
    echo "仪表盘已在运行，先在原终端按 q 退出。" >&2
    exit 1
fi
# 上次被 kill -9 时 .quit 可能残留，不删掉会导致这次一启动就退出
rm -f .quit
# 记下启动终端的设置（从屏幕终端启动时就是 tty1）；kill -9 后也能恢复
# /dev/tty1 在新镜像里是 root 600，直接 stty -F 会失败，所以用 stdin
SAVED_TTY=$(stty -g 2>/dev/null)
# 先清掉启动前留在控制台上的提示符/命令，避免 VT 重绘时压到仪表盘上
printf '\033c'
# 日志重定向到文件：仪表盘直接画 /dev/fb0，任何写到 tty1 的文本都会叠在画面上
python3 dashboard.py > dashboard.log 2>&1
rc=$?
[ -n "$SAVED_TTY" ] && stty "$SAVED_TTY" 2>/dev/null
# 复位控制台（清屏+光标归位），这样退回 shell 后新提示符从左上角显示
printf '\033c'
printf '\033[?25h'
exit $rc
