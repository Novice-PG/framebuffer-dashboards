#!/usr/bin/env python3
"""交互式 640x480 framebuffer 仪表盘 (anbernic RG40XXV)。

启动: ./run.sh   退出: q / ESC / Ctrl-C (终端)、touch .quit、pkill -f dashboard.py
全部文件都在本目录，不改系统配置、不装系统包、不动网络。
"""
import fcntl
import glob
import http.client
import json
import math
import os
import select
import signal
import socket
import ssl
import subprocess
import sys
import termios
import threading
import time
import tty
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "pylibs"))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

# ---------------------------------------------------------------- 配置
FB_PATH = "/dev/fb0"
W, H = 480, 272                 # 逻辑画布：沿用 480x272 的成熟排版
FB_W, FB_H = 640, 480          # 实际屏幕
S = FB_W / W                    # 横向放大 4/3
BAR_H = int(35 * S)             # 顶栏等比放大，字形不变形
BODY_H = FB_H - BAR_H           # 四卡片行 + 天气面板占满剩余高度
BAR_SY = BAR_H / 35             # 顶栏纵向比例
BODY_SY = BODY_H / (H - 35)     # 内容区纵向比例（只拉开间距，字体统一等比）
ORIENTATION = 0                 # 这块屏方向正常
CACHE = os.path.join(HERE, "weather.json")
QUIT_FLAG = os.path.join(HERE, ".quit")
FONT_REG = os.path.join(HERE, "fonts", "NotoSansCJK-Regular.ttc")
FONT_BLD = os.path.join(HERE, "fonts", "NotoSansCJK-Bold.ttc")
FONT_INDEX = 2                        # 简体中文字形 (SC)
LAT, LON = 37.27, 79.94               # 新疆墨玉县
CITY = "新疆墨玉县"
TZ = timezone(timedelta(hours=8))
WEATHER_REFRESH = 600                 # 天气刷新间隔
WEATHER_RETRY_MIN = 5                   # 失败后首次重试间隔，之后逐次翻倍
WEATHER_RETRY_MAX = 45                  # 一直连不上时的最长重试间隔
WEATHER_TIMEOUT = 8                   # 主接口单次抓取超时（后台线程，不卡画面）
WEATHER_TIMEOUT_BACKUP = 6            # 备用地址单次超时
WEATHER_GIVEUP = 30                   # 抓取线程超过这么久没返回就放弃这次结果
FRAME_INTERVAL = 1.0
IP_REFRESH = 30                       # IP 多久重新查一次

WEATHER_HOST = "api.open-meteo.com"
WEATHER_PATH = (
    "/v1/forecast"
    f"?latitude={LAT}&longitude={LON}"
    "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
    "&daily=weather_code,temperature_2m_max,temperature_2m_min"
    "&timezone=Asia%2FShanghai&forecast_days=8"
)
WEATHER_URL = f"https://{WEATHER_HOST}{WEATHER_PATH}"
UA = "anbernic-dashboard/5.0"
# 备用入口：同一个服务的其它 IP。域名解析到的 IP 偶尔会被卡住（TLS 握手一直超时），
# 直连这些 IP 仍能拿到数据。TLS 仍按 api.open-meteo.com 校验，不改 DNS、不改系统配置。
WEATHER_BACKUP_IPS = ("138.199.128.119", "5.9.98.12", "178.63.121.29")

WEEK_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# ---------------------------------------------------------------- 配色
BG       = (12, 16, 22)
PANEL    = (22, 29, 39)
PANEL_HI = (32, 41, 55)
TEXT     = (236, 241, 248)
MUTED    = (140, 154, 173)
CYAN     = (56, 189, 248)
GREEN    = (74, 222, 128)
ORANGE   = (251, 146, 60)
BLUE     = (96, 165, 250)
PINK     = (244, 114, 182)
YELLOW   = (250, 204, 21)
RED      = (248, 113, 113)

_fc = {}
def font(size, bold=False):
    key = (size, bold)
    if key not in _fc:
        try:
            _fc[key] = ImageFont.truetype(FONT_BLD if bold else FONT_REG, max(1, int(round(size * S))), index=FONT_INDEX)
        except OSError:
            _fc[key] = ImageFont.load_default()
    return _fc[key]


# ---------------------------------------------------------------- 指标
def read_stat():
    lines = {}
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("cpu"):
                v = line.split()
                idle = int(v[4]) + (int(v[5]) if len(v) > 5 else 0)
                lines[v[0]] = (idle, sum(map(int, v[1:])))
            else:
                break
    return lines

_prev_stat = None
def cpu_usage():
    """返回 (总使用率, [4个核心使用率])。"""
    global _prev_stat
    cur = read_stat()
    if _prev_stat is None:
        time.sleep(0.2)
        _prev_stat = read_stat()
        cur = _prev_stat
    def pct(a, b):
        di, dt = a[0] - b[0], a[1] - b[1]
        return max(0.0, min(100.0, 100.0 * (1 - di / dt))) if dt > 0 else 0.0
    total = pct(cur.get("cpu", (0, 0)), _prev_stat.get("cpu", (0, 0)))
    cores = [pct(cur.get(f"cpu{i}", (0, 0)), _prev_stat.get(f"cpu{i}", (0, 0))) for i in range(4)]
    _prev_stat = cur
    return total, cores

def mem_info():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, rest = line.split(":", 1)
            info[k] = int(rest.strip().split()[0])
    total = info.get("MemTotal", 1)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - avail)
    return used / 1024, total / 1024, 100.0 * used / total

def soc_temp():
    best = None
    for path in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
        try:
            with open(path) as f:
                t = int(f.read().strip()) / 1000.0
            with open(path.replace("/temp", "/type")) as f:
                name = f.read().strip().lower()
        except (OSError, ValueError):
            continue
        if "soc" in name or "cpu" in name:
            return t
        best = t if best is None else max(best, t)
    return best or 0.0

def net_iface():
    """默认路由所在的网卡。换成有线/USB 网卡时，网速采样能跟着走。"""
    try:
        with open("/proc/net/route") as f:
            for line in f:
                v = line.split()
                if len(v) > 1 and v[1] == "00000000":
                    return v[0]
    except OSError:
        pass
    return "wlan0"

_prev_net = None
def net_speed():
    """返回 (下载 KB/s, 上传 KB/s)，基于默认路由网卡的 /proc/net/dev 采样差值。"""
    global _prev_net
    iface = net_iface()

    def read():
        try:
            with open("/proc/net/dev") as f:
                for line in f:
                    if line.strip().startswith(iface + ":"):
                        v = line.split(":", 1)[1].split()
                        return int(v[0]), int(v[8])
        except OSError:
            pass
        return 0, 0
    cur = read()
    now = time.time()
    # 网卡换了就重新起基准，别把两个网卡的累计字节数相减
    if _prev_net is None or _prev_net[0] != iface:
        _prev_net = (iface, cur, now)
        return 0.0, 0.0
    (_, (prx, ptx), pt) = _prev_net
    _prev_net = (iface, cur, now)
    dt = now - pt
    if dt <= 0:
        return 0.0, 0.0
    return (max(0, cur[0] - prx) / dt / 1024, max(0, cur[1] - ptx) / dt / 1024)

def rate_str(kb):
    if kb >= 1024:
        return f"{kb / 1024:.1f}", "MB/s"
    return f"{kb:.0f}", "KB/s"

_ip_cache = None
def ip_addr():
    """本机局域网 IP，IP_REFRESH 秒内直接用缓存。"""
    global _ip_cache
    now = time.time()
    if _ip_cache and now - _ip_cache[1] < IP_REFRESH:
        return _ip_cache[0]
    addr = "?"
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2, stderr=subprocess.DEVNULL)
        addr = next((a for a in out.split() if a.startswith(("192.168.", "10.", "172."))), "?")
    except Exception:
        pass
    _ip_cache = (addr, now)
    return addr

def battery_info():
    """(axp20x 电池百分比, 是否充电, 颜色)。百分比为 None 表示没有电池节点。"""
    b = "/sys/class/power_supply/axp20x-battery"
    try:
        with open(b + "/capacity") as f:
            pct = int(f.read().strip())
        with open(b + "/status") as f:
            st = f.read().strip().lower()
    except (OSError, ValueError):
        return None, False, MUTED
    # 只看 status：axp20x 的 current_now 正数是放电电流，不能用来判充电
    charging = st in ("charging", "full")
    color = RED if pct <= 20 else (YELLOW if pct <= 60 else GREEN)
    return pct, charging, color


def net_ready():
    """有没有默认路由（= 网络已连上、可以上网）。每帧读一次 /proc/net/route，开销极小。
    只看路由而不看 wlan0：有线、USB 网卡等其它联网方式也能识别。"""
    try:
        with open("/proc/net/route") as f:
            return any(line.split()[1] == "00000000" for line in f if line.strip())
    except (OSError, IndexError):
        return False

# ---------------------------------------------------------------- 天气
WMO = {
    0: ("晴", "sun"), 1: ("大致晴朗", "partly"), 2: ("多云", "partly"), 3: ("阴", "cloud"),
    45: ("雾", "fog"), 48: ("雾凇", "fog"),
    51: ("小毛毛雨", "drizzle"), 53: ("毛毛雨", "drizzle"), 55: ("大毛毛雨", "drizzle"),
    56: ("冻毛毛雨", "drizzle"), 57: ("冻毛毛雨", "drizzle"),
    61: ("小雨", "rain"), 63: ("中雨", "rain"), 65: ("大雨", "rain"),
    66: ("冻雨", "rain"), 67: ("冻雨", "rain"),
    71: ("小雪", "snow"), 73: ("中雪", "snow"), 75: ("大雪", "snow"), 77: ("雪粒", "snow"),
    80: ("阵雨", "rain"), 81: ("阵雨", "rain"), 82: ("强阵雨", "rain"),
    85: ("阵雪", "snow"), 86: ("阵雪", "snow"),
    95: ("雷阵雨", "storm"), 96: ("雷阵雨", "storm"), 99: ("雷阵雨", "storm"),
}
def wmo(code):
    return WMO.get(int(code), ("未知", "cloud"))

def fit_text(draw, text, max_w, max_size=16, min_size=9):
    """在 max_w 内选能放下的最大字号；实在放不下返回 None。"""
    for s in range(max_size, min_size - 1, -1):
        f = font(s)
        if draw.textlength(text, font=f) <= max_w:
            return text, f
    return None

class _PinnedHTTPS(http.client.HTTPSConnection):
    """连固定 IP、仍按 WEATHER_HOST 做 SNI 和证书校验：域名被卡时走备用入口。"""

    def __init__(self, ip, timeout):
        super().__init__(WEATHER_HOST, 443, timeout=timeout,
                         context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        raw = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=WEATHER_HOST)


def _fetch_pinned(ip):
    """直连备用 IP 拉一次天气，返回响应体 bytes。"""
    conn = _PinnedHTTPS(ip, WEATHER_TIMEOUT_BACKUP)
    try:
        conn.request("GET", WEATHER_PATH, headers={"User-Agent": UA, "Connection": "close"})
        resp = conn.getresponse()
        if resp.status != 200:
            raise OSError(f"HTTP {resp.status}")
        return resp.read()
    finally:
        conn.close()


def fetch_weather():
    last = None
    payload = None
    try:
        req = urllib.request.Request(WEATHER_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=WEATHER_TIMEOUT) as r:
            payload = r.read()
    except Exception as exc:
        last = exc
    if payload is None:
        for ip in WEATHER_BACKUP_IPS:
            try:
                payload = _fetch_pinned(ip)
                print(f"天气主接口失败({last})，改用备用入口 {ip}", flush=True)
                break
            except Exception as exc:
                last = exc
    if payload is None:
        raise last
    data = json.loads(payload.decode())
    cur = data["current"]
    daily = data["daily"]
    result = {
        "temp": cur["temperature_2m"], "feels": cur["apparent_temperature"],
        "hum": cur["relative_humidity_2m"], "wind": cur["wind_speed_10m"],
        "code": cur["weather_code"], "fetched": time.time(), "days": [],
    }
    # 今天(索引0)已单独显示，这里只取未来7天
    for i in range(1, min(8, len(daily["time"]))):
        result["days"].append({"date": daily["time"][i], "code": daily["weather_code"][i],
                               "tmax": daily["temperature_2m_max"][i],
                               "tmin": daily["temperature_2m_min"][i]})
    try:
        # 原子写：后台线程写缓存时，主线程 load_weather() 不会读到半个 JSON
        tmp = CACHE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(result, f)
        os.replace(tmp, CACHE)
    except OSError:
        pass
    return result

def load_weather():
    try:
        with open(CACHE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None

_fetch_lock = threading.Lock()
_fetch_state = {"gen": 0, "result": None}   # 代际计数：晚到的旧线程结果直接丢弃
def fetch_weather_async():
    """在后台线程抓天气，不阻塞画面。结果写进 _fetch_state["result"]。"""
    with _fetch_lock:
        _fetch_state["gen"] += 1
        gen = _fetch_state["gen"]
        _fetch_state["result"] = None
    def work():
        try:
            res = fetch_weather()
        except Exception as exc:
            res = exc
        with _fetch_lock:
            if _fetch_state["gen"] == gen:
                _fetch_state["result"] = res
    threading.Thread(target=work, daemon=True).start()

def weather_status(weather, online):
    """状态保持固定宽度：在线用青色"实时"，离线用橙色"缓存"。"""
    return (" · 实时", CYAN) if online else (" · 缓存", ORANGE)


# ---------------------------------------------------------------- 图标
def _icon_geom(d, kind, cx, cy, s, color=TEXT):
    if kind in ("sun", "partly"):
        # "partly" 的太阳往右收一点，否则 48px 图标的光芒会超出面板左边界
        sx, sy = (cx - s * .10, cy - s * .2) if kind == "partly" else (cx, cy)
        r = s * .22
        for a in range(0, 360, 45):
            rad = math.radians(a)
            d.line((sx + math.cos(rad) * r * 1.35, sy + math.sin(rad) * r * 1.35,
                    sx + math.cos(rad) * r * 1.85, sy + math.sin(rad) * r * 1.85),
                   fill=ORANGE, width=2)
        d.ellipse((sx - r, sy - r, sx + r, sy + r), fill=ORANGE)
    if kind != "sun":
        cc = color if kind in ("cloud", "fog") else (175, 190, 210)
        bx, by = cx + (s * .12 if kind == "partly" else 0), cy + (s * .1 if kind == "partly" else 0)
        cr = s * .2
        d.ellipse((bx - cr * 1.5, by - cr * .3, bx + cr * .6, by + cr * .9), fill=cc)
        d.ellipse((bx - cr * .7, by - cr * 1.1, bx + cr * 1.3, by + cr * .7), fill=cc)
        d.ellipse((bx + cr * .2, by - cr * .5, bx + cr * 1.7, by + cr * .8), fill=cc)
    if kind in ("rain", "drizzle", "storm", "snow"):
        base = cy + s * .34
        for i in range(3):
            x = cx - s * .28 + i * s * .28
            if kind == "snow":
                d.ellipse((x - 2, base - 2, x + 2, base + 2), fill=TEXT)
            else:
                d.line((x, base, x - 3, base + s * .16), fill=BLUE, width=2)
    if kind == "storm":
        d.polygon([(cx - 2, cy + s * .18), (cx + 5, cy + s * .18), (cx, cy + s * .32),
                   (cx + 6, cy + s * .32), (cx - 4, cy + s * .55), (cx - 1, cy + s * .36),
                   (cx - 7, cy + s * .36)], fill=ORANGE)
    if kind == "fog":
        for i in range(3):
            y = cy + s * (.28 + i * .12)
            d.line((cx - s * .4, y, cx + s * .4, y), fill=MUTED, width=2)


# ---------------------------------------------------------------- 绘制组件
def draw_icon(d, kind, cx, cy, s, color=TEXT):
    """图标画在等比图层上再贴入，避免被纵向拉伸成椭圆或贴错位置。"""
    half = int(s * 1.2 * S)        # 图层半径(物理像素)，中心也在 half
    layer = Image.new("RGBA", (half * 2, half * 2), (0, 0, 0, 0))
    _icon_geom(ImageDraw.Draw(layer), kind, half, half, s * S, color)
    d.img.paste(layer, (int(d.tx(cx) - half), int(d.ty(cy) - half)), layer)


class LayoutDraw:
    """逻辑坐标转物理坐标：x 等比放大，y 分段拉开；字体统一等比，文字不变形。"""

    def __init__(self, img):
        self.img = img
        self.d = ImageDraw.Draw(img)

    def tx(self, x):
        return x * S

    def ty(self, y):
        return y * BAR_SY if y <= 35 else BAR_H + (y - 35) * BODY_SY

    def text(self, xy, text, **kw):
        self.d.text((self.tx(xy[0]), self.ty(xy[1])), text, **kw)

    def textlength(self, text, **kw):
        return self.d.textlength(text, **kw) / S   # 返回逻辑宽度

    def rectangle(self, box, width=1, **kw):
        self.d.rectangle((self.tx(box[0]), self.ty(box[1]), self.tx(box[2]), self.ty(box[3])),
                         width=max(1, int(width * S)), **kw)

    def rounded_rectangle(self, box, radius=0, width=1, **kw):
        self.d.rounded_rectangle((self.tx(box[0]), self.ty(box[1]), self.tx(box[2]), self.ty(box[3])),
                                 radius=int(radius * S), width=max(1, int(width * S)), **kw)

    def line(self, xy, width=1, **kw):
        pts = [self.tx(v) if i % 2 == 0 else self.ty(v) for i, v in enumerate(xy)]
        self.d.line(pts, width=max(1, int(width * S)), **kw)

    def ellipse(self, box, **kw):
        self.d.ellipse((self.tx(box[0]), self.ty(box[1]), self.tx(box[2]), self.ty(box[3])), **kw)

    def polygon(self, xy, **kw):
        self.d.polygon([(self.tx(x), self.ty(y)) for x, y in xy], **kw)


def bar(d, x, y, w, pct, color, h=5):
    d.rounded_rectangle((x, y, x + w, y + h), radius=2, fill=PANEL_HI)
    fw = max(2, int(w * max(0.0, min(1.0, pct))))
    if fw > 2:
        d.rounded_rectangle((x, y, x + fw, y + h), radius=2, fill=color)

# 四个不等宽卡片: 处理器205 / 内存92 / 温度62 / 网速86 = 445, +gap18 = 463, 左右各留8
# 网速砍到极限，省下的宽度全给处理器四核
CARD_Y, CARD_H, CARD_GAP = 38, 86, 6
CARD_W = [205, 92, 62, 86]
CARD_X = []
_x = (W - (sum(CARD_W) + CARD_GAP * 3)) // 2
for _w in CARD_W[:-1]:
    CARD_X.append(_x)
    _x += _w + CARD_GAP
CARD_X.append(_x)

def render_base(weather, status, status_color):
    """不随秒变化的那一层：顶栏底色与 IP、四个卡片的框和标题、整个天气面板。
    只在天气/IP/在线状态变化时重建。"""
    img = Image.new("RGB", (FB_W, FB_H), BG)
    d = LayoutDraw(img)
    now = datetime.now(TZ)

    # ===== 顶部栏（时间/日期是动态的，不在这里画）=====
    d.rectangle((0, 0, W, 35), fill=(18, 25, 35))
    d.text((9, 8), "ANBERNIC", font=font(15, True), fill=CYAN)
    d.text((102, 12), f"IP {ip_addr()}", font=font(10), fill=MUTED)

    # ===== 卡片外框 + 标题 + 左侧色条 =====
    cy, ch = CARD_Y, CARD_H
    cx1, cx2, cx3, cx4 = CARD_X
    cw1, cw2, cw3, cw4 = CARD_W
    for cx, cw, accent, title, tsize, tx in (
            (cx1, cw1, CYAN, "处理器", 11, 11), (cx2, cw2, GREEN, "内存", 11, 9),
            (cx3, cw3, ORANGE, "温度", 10, 8), (cx4, cw4, PINK, "实时网速", 10, 8)):
        d.rounded_rectangle((cx, cy, cx + cw, cy + ch), radius=8, fill=PANEL)
        d.rounded_rectangle((cx, cy, cx + 3, cy + ch), radius=1, fill=accent)
        d.text((cx + tx, cy + 7), title, font=font(tsize, True), fill=MUTED)

    # ===== 天气面板 (y=128..268) =====
    wy = 128
    d.rounded_rectangle((8, wy, W - 8, H - 4), radius=8, fill=PANEL)
    if weather:
        desc, kind = wmo(weather["code"])
        # === 今天（左侧无框，三者一体化自动定位）===
        tx0, ty0 = 16, wy + 10
        by = ty0
        # 标题 + 状态（"实时"/"缓存" 等宽，标题长度固定）
        title = f"天气 - {CITY}"
        tf = font(9, True)
        d.text((tx0, ty0 + 2), title, font=tf, fill=CYAN)
        d.text((tx0 + d.textlength(title, font=tf), ty0 + 2), status, font=tf, fill=status_color)
        # 图标：固定在左侧
        icon_cx = tx0 + 18
        draw_icon(d, kind, icon_cx, ty0 + 56, 48)
        # 温度大字：起点跟随图标右缘自动定位；三位数/负两位数降到 font30，
        # 否则竖排描述会被钳位挤压、和温度重叠
        big = f"{weather['temp']:.0f}°"
        big_size = 36
        big_f = font(36, True)
        if d.textlength(big, font=big_f) > 60:
            big_size = 30
            big_f = font(30, True)
        temp_x = icon_cx + 26
        d.text((temp_x, ty0 + (32 if big_size == 36 else 35)), big, font=big_f, fill=TEXT)
        # 天气描述：竖排在温度右侧、相对图标垂直居中，用完整文案（不再缩成"雨"）。
        # 字号按可用高度自适应：4 个字也能放下，1~3 个字会更大。
        size = 16
        while size > 9 and len(desc) * (size + 1) > 55:
            size -= 1
        lh = size + 1
        dy = int(ty0 + 56 - len(desc) * lh / 2)
        desc_x = min(temp_x + d.textlength(big, font=big_f) + 5, 144 - size)
        for j, c in enumerate(desc):
            d.text((desc_x, dy + j * lh), c, font=font(size, True), fill=ORANGE)
        # 体感/湿度 一行，风速 一行（字体放大）
        d.text((tx0 + 4, ty0 + 92),
               f"体感 {weather['feels']:.0f}°   湿度 {weather['hum']}%", font=font(11), fill=TEXT)
        d.text((tx0 + 4, ty0 + 110),
               f"风速 {weather['wind']:.0f} km/h", font=font(11), fill=MUTED)
        # === 未来7天：左侧竖排腾出的空间全部给预报格，按可用宽度自动加宽 ===
        cell_gap = 2
        cell_x = min(150, max(132, int(desc_x + size + 16)))
        cell_w = (468 - cell_x - cell_gap * 6) // 7
        today = now.strftime("%Y-%m-%d")
        for i, day in enumerate(weather.get("days", [])[:7]):
            bx = cell_x + i * (cell_w + cell_gap)
            label = "今天" if i == 0 and day["date"] == today \
                    else WEEK_CN[datetime.strptime(day["date"], "%Y-%m-%d").weekday()]
            ddesc, dk = wmo(day["code"])
            d.rounded_rectangle((bx, by, bx + cell_w, by + 118), radius=5, fill=PANEL_HI)
            d.text((bx + cell_w / 2 - d.textlength(label, font=font(13, True)) / 2, by + 5),
                   label, font=font(13, True), fill=MUTED)
            # 图标中心下移到 +46、缩到 27：多云的太阳光芒不再顶到上面的星期字
            draw_icon(d, dk, bx + cell_w / 2, by + 46, 27)
            # 天气字样（晴/多云/雪…）：在格宽内尽量用大字
            fitted = fit_text(d, ddesc, cell_w - 2, 12, 10) or (ddesc, font(10))
            d.text((bx + cell_w / 2 - d.textlength(fitted[0], font=fitted[1]) / 2, by + 66),
                   fitted[0], font=fitted[1], fill=MUTED)
            dtxt = f"{day['tmax']:.0f}/{day['tmin']:.0f}°"
            d.text((bx + cell_w / 2 - d.textlength(dtxt, font=font(13, True)) / 2, by + 92),
                   dtxt, font=font(13, True), fill=TEXT)
    else:
        d.text((16, wy + 60), "暂无天气数据（离线）", font=font(12), fill=MUTED)
    return img

_base = None          # (weather 对象, status, ip, 底图)
def render(weather, online, message=None):
    """底图只画一次，每帧拷贝后只画会变的数字。"""
    global _base
    ip = ip_addr()
    status, status_color = weather_status(weather, online) if weather else (None, None)
    if _base is None or _base[0] is not weather or _base[1] != status or _base[2] != ip:
        _base = (weather, status, ip, render_base(weather, status, status_color))
    img = _base[3].copy()
    d = LayoutDraw(img)
    now = datetime.now(TZ)

    # ===== 顶部栏：时间/日期 =====
    ts = now.strftime("%H:%M:%S")
    d.text((W - 9 - d.textlength(ts, font=font(15, True)), 4), ts, font=font(15, True), fill=TEXT)
    ds = now.strftime(f"%Y-%m-%d {WEEK_CN[now.weekday()]}")
    d.text((W - 9 - d.textlength(ds, font=font(10)), 22), ds, font=font(10), fill=MUTED)
    # 电池状态每秒刷新（顶栏底图在 base 里，文字画在动态层）
    bpct, bcharging, bcolor = battery_info()
    if bpct is not None:
        # 宽度刚好容下 "100%"：字体宽约 25，左右各留 2px 边框
        bx, by, bw, bh = 215, 11, 30, 14
        d.rounded_rectangle((bx, by, bx + bw, by + bh), radius=2, outline=bcolor, width=1)
        d.rectangle((bx + bw + 1, by + 3, bx + bw + 3, by + bh - 3), fill=bcolor)
        # 填充按物理像素算，四周统一留 2px，避免 x/y 缩放取整后间隙不均
        x0, y0 = int(d.tx(bx)), int(d.ty(by))
        x1, y1 = int(d.tx(bx + bw)), int(d.ty(by + bh))
        # 边框经取整/圆角后可见像素比 bbox 内缩 1px，四边分别补偿保证间隙都是 2px
        pl, pt, pr, pb = 3, 3, 2, 2
        fillw = max(0, int((x1 - pr - x0 - pl) * bpct / 100))
        if fillw:
            d.d.rounded_rectangle((x0 + pl, y0 + pt, x0 + pl + fillw, y1 - pb),
                                  radius=1, fill=bcolor)
        # 数字按物理像素在填充区内上下居中，左右仍贴边（字号不缩）
        btxt = f"{bpct:.0f}%"
        bf = font(10)
        bb = bf.getbbox(btxt)
        tw = d.d.textlength(btxt, font=bf)
        # 按实际渲染边界算中心，1/2/3 位数都一样居中，不依赖具体数字
        fx0, fx1, fy0, fy1 = x0 + pl, x1 - pr, y0 + pt, y1 - pb
        tx = (fx0 + fx1) / 2 - tw / 2
        ty = (fy0 + fy1) / 2 - (bb[1] + bb[3] - 1) / 2
        d.d.text((tx, ty), btxt, font=bf, fill=TEXT)
        if bcharging:
            cx, cy = bx + bw + 9, by + bh / 2
            d.polygon([(cx + 2, cy - 5), (cx - 2, cy), (cx + 1, cy),
                       (cx - 1, cy + 5), (cx + 3, cy), (cx + 1, cy)], fill=ORANGE)

    cpu, cores = cpu_usage()
    mu, mt, mp = mem_info()
    temp = soc_temp()
    drx, dtx = net_speed()
    rxs, rxu = rate_str(drx)
    txs, txu = rate_str(dtx)

    cy, ch = CARD_Y, CARD_H
    cx1, cx2, cx3, cx4 = CARD_X
    cw1, cw2, cw3, cw4 = CARD_W

    # --- 处理器 ---
    cpu_txt = f"{cpu:.0f}"
    d.text((cx1 + 9, cy + 28), cpu_txt, font=font(30, True), fill=TEXT)
    pvx = cx1 + 10 + d.textlength(cpu_txt, font=font(30, True))
    d.text((pvx + 1, cy + 46), "%", font=font(12), fill=MUTED)
    # 四核使用率：右侧单列 4 行，核号 + 加宽长条 + 百分比（二/三位数都能放下）
    for i, core in enumerate(cores[:4]):
        by = cy + 11 + i * 18
        d.text((cx1 + 84, by), f"C{i}", font=font(12, True), fill=MUTED)
        bs = cx1 + 108
        bw4 = cw1 - 108 - 8 - 30 - 6  # 右侧给百分比留足 30px
        bar(d, bs, by + 4, bw4, core / 100, CYAN, h=5)
        vtxt = f"{core:.0f}%"
        d.text((cx1 + cw1 - 8 - d.textlength(vtxt, font=font(11, True)), by - 1),
               vtxt, font=font(11, True), fill=TEXT)

    # --- 内存 ---
    # 数字略微上移，字号稍降，腾出下方一行给用量文字
    mp_txt = f"{mp:.0f}"
    d.text((cx2 + 8, cy + 22), mp_txt, font=font(30, True), fill=TEXT)
    mvx = cx2 + 8 + d.textlength(mp_txt, font=font(30, True))
    d.text((mvx + 2, cy + 40), "%", font=font(11), fill=MUTED)
    mu_txt = f"已用 {mu:.0f}/{mt:.0f} MB"
    d.text((cx2 + 9, cy + 62), mu_txt, font=font(9), fill=MUTED)
    bar(d, cx2 + 9, cy + 76, cw2 - 18, mp / 100, GREEN, h=4)

    # --- SoC 温度（缩小） ---
    temp_txt = f"{temp:.0f}"
    d.text((cx3 + 7, cy + 26), temp_txt, font=font(28, True), fill=TEXT)
    tvx = cx3 + 8 + d.textlength(temp_txt, font=font(28, True))
    d.text((tvx + 1, cy + 42), "°C", font=font(11), fill=MUTED)
    bar(d, cx3 + 8, cy + 76, cw3 - 16, max(0.0, min(1.0, (temp - 30) / 60)), ORANGE, h=4)

    # --- 网速（压缩到极限）：↓数值单位 / ↑数值单位 ---
    # 单位按剩余宽度自动放大 font10~13，极限 20.1MB/s 也不裁切
    net_start = cx4 + 20
    net_right = cx4 + cw4 - 2
    d.text((cx4 + 5, cy + 29), "↓", font=font(14, True), fill=GREEN)
    d.text((net_start, cy + 27), rxs, font=font(17, True), fill=TEXT)
    ux = net_start + d.textlength(rxs, font=font(17, True)) + 1
    uf = fit_text(d, rxu, net_right - ux, 13, 10)
    if uf:
        d.text((ux, cy + 35), uf[0], font=uf[1], fill=MUTED)
    # 上传
    d.text((cx4 + 5, cy + 57), "↑", font=font(14, True), fill=CYAN)
    d.text((net_start, cy + 55), txs, font=font(17, True), fill=TEXT)
    ux = net_start + d.textlength(txs, font=font(17, True)) + 1
    uf = fit_text(d, txu, net_right - ux, 13, 10)
    if uf:
        d.text((ux, cy + 63), uf[0], font=uf[1], fill=MUTED)

    if message:
        d.rounded_rectangle((60, H // 2 - 16, W - 60, H // 2 + 16), radius=8, fill=(0, 0, 0))
        d.text((W / 2 - d.textlength(message, font=font(12, True)) / 2, H // 2 - 8),
               message, font=font(12, True), fill=TEXT)
    return img

def write_fb(img):
    _write_raw(img)

def _write_raw(img):
    if ORIENTATION:
        img = img.rotate(ORIENTATION, expand=False)
    r, g, b, a = img.convert("RGBA").split()
    data = Image.merge("RGBA", (b, g, r, a)).tobytes()
    fd = os.open(FB_PATH, os.O_RDWR)
    try:
        # FBIOBLANK(0x4611) + 0: 有的镜像启动后 fb0 是 blank 状态，普通用户也能靠 ioctl 点亮
        try:
            fcntl.ioctl(fd, 0x4611, 0)
        except OSError:
            pass
        os.lseek(fd, 0, os.SEEK_SET)
        mv = memoryview(data)
        while mv:
            mv = mv[os.write(fd, mv):]
    finally:
        os.close(fd)

def clear_screen():
    try:
        _write_raw(Image.new("RGB", (FB_W, FB_H), (0, 0, 0)))
    except OSError:
        pass


# ---------------------------------------------------------------- 输入 / 光标
def kbhit(fd):
    return bool(select.select([fd], [], [], 0)[0])

def is_quit_key(data):
    """q/Q/Ctrl-C 退出；ESC 也退出，但方向键等功能键的转义序列(ESC [ A)不算。"""
    return b"q" in data or b"Q" in data or b"\x03" in data or data == b"\x1b"

def _write_tty(seq):
    """写到当前进程的控制终端。新镜像里 /dev/tty1 是 root 600，普通用户写不了；
    从屏幕终端启动时 /dev/tty 就是 tty1，不需要 root。"""
    for dev in ("/dev/tty", "/dev/tty1", "/dev/tty0"):
        try:
            with open(dev, "w") as f:
                f.write(seq)
        except OSError:
            pass

def hide_console_cursor():
    _write_tty("\033[?25l\033[?12l")
    try:
        with open("/sys/class/graphics/fb0/blank", "w") as f:
            f.write("0")
    except OSError:
        pass

def show_console_cursor():
    _write_tty("\033[?25h")

def open_console_input():
    try:
        fd = os.open("/dev/tty1", os.O_RDONLY | os.O_NOCTTY)
        old = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        return fd, old
    except OSError:
        return None, None

_stop = False
def on_signal(signum, frame):
    global _stop
    _stop = True
signal.signal(signal.SIGTERM, on_signal)
signal.signal(signal.SIGINT, on_signal)


def main():
    global _stop, _ip_cache
    weather = load_weather()
    online = False
    next_fetch = 0.0          # 下次抓天气的时间；0 表示立刻抓
    retry_delay = WEATHER_RETRY_MIN   # 失败后的重试间隔，逐次退避到 WEATHER_RETRY_MAX
    fetching_since = None    # 正在抓取时的起始时间，None 表示没在抓
    link_up = net_ready()    # 上一帧的网络状态
    hide_console_cursor()

    stdin_fd = sys.stdin.fileno()
    stdin_old = None
    try:
        stdin_old = termios.tcgetattr(stdin_fd)
        tty.setcbreak(stdin_fd)
    except (OSError, termios.error):
        stdin_fd = None
    con_fd, con_old = open_console_input()

    try:
        while not _stop:
            if os.path.exists(QUIT_FLAG):
                break
            frame_start = time.monotonic()
            now = time.time()

            # --- 网络状态：断网立刻显示"缓存"，恢复联网立刻抓一次，不等重试间隔 ---
            link = net_ready()
            resumed = link and not link_up
            link_up = link
            if not link:
                online = False
            if resumed:
                retry_delay = WEATHER_RETRY_MIN
                _ip_cache = None        # 顶栏 IP 也马上重查，不等 30 秒缓存

            # --- 天气：后台抓取，主循环不等网络 ---
            if fetching_since is None:
                if resumed or weather is None or now >= next_fetch:
                    try:
                        fetch_weather_async()
                        fetching_since = now
                    except Exception as exc:
                        print(f"天气线程启动失败: {exc}", flush=True)
                        next_fetch = now + retry_delay
            else:
                with _fetch_lock:
                    res = _fetch_state["result"]
                    _fetch_state["result"] = None
                if res is not None or now - fetching_since > WEATHER_GIVEUP:
                    fetching_since = None
                    if isinstance(res, dict):
                        weather, online, next_fetch = res, link, now + WEATHER_REFRESH
                        retry_delay = WEATHER_RETRY_MIN
                    else:
                        print(f"天气获取失败: {res or '超时未返回'}", flush=True)
                        if weather is None:
                            weather = load_weather()
                        online = False
                        next_fetch = now + retry_delay
                        retry_delay = min(retry_delay * 2, WEATHER_RETRY_MAX)

            try:
                write_fb(render(weather, online))
            except OSError as exc:
                print(f"framebuffer: {exc}", flush=True)
                time.sleep(2)
            for f in (stdin_fd, con_fd):
                if f is not None and kbhit(f):
                    data = os.read(f, 16)
                    # 方向键的 ESC 和后续字节可能分两批到达，稍等一下再判
                    if data == b"\x1b" and select.select([f], [], [], 0.06)[0]:
                        data += os.read(f, 16)
                    if is_quit_key(data):
                        write_fb(render(weather, online, "正在退出..."))
                        time.sleep(0.4)
                        _stop = True
            # 按固定周期出帧，渲染耗时不再累加到刷新间隔上
            time.sleep(max(0.05, FRAME_INTERVAL - (time.monotonic() - frame_start)))
    finally:
        if stdin_fd is not None and stdin_old is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, stdin_old)
            except (OSError, termios.error):
                pass
        if con_fd is not None and con_old is not None:
            try:
                termios.tcsetattr(con_fd, termios.TCSADRAIN, con_old)
            except (OSError, termios.error):
                pass
            os.close(con_fd)
        if os.path.exists(QUIT_FLAG):
            os.remove(QUIT_FLAG)
        clear_screen()
        show_console_cursor()
        print("仪表盘已关闭。", flush=True)


if __name__ == "__main__":
    main()
