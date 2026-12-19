# =====================================================================
# 桌面天气钟 v1.3   LCDWIKI 2.8" ESP32-32E (E32R28T-1)
# 屏 ST7789P3  240x320  横屏 320x240     MicroPython 1.23+
# 数据 open-meteo.com（免 key）
#
# 局域网网页控制（开机自动启动，不用任何开关）：
#   1) 能连上路由器   -> 屏幕显示 http://192.168.x.x ，手机同 WiFi 直接开
#   2) 连不上/没填WiFi -> 自动开热点 WeatherClock / 12345678
#                        手机连这个热点，打开 http://192.168.4.1
#   网页里可以填 WiFi 名称密码（存 /wifi.json），以后再也不用改代码
#   还能调：亮度、夜间时段、城市搜索、刷新间隔、翻转、反相、显示项、重启
#
# 烧录：两个文件都拖进 Thonny 的板子根目录
#   1) main.py    ← 本文件（主程序）
#   2) page.html  ← 控制台网页，单独放是为了省 RAM，别塞进代码里
#   然后按 RESET
# 出问题看 Thonny Shell，会打印 [BOOT]/[WIFI]/[NTP]/[HTTP]/[WEB]/[CFG] 标记
# =====================================================================

import time
import gc
import os
import struct
import socket
import network
import ntptime
import ujson
import framebuf
import select
from machine import Pin, SPI, ADC, PWM, reset, RTC

# ---------------- 用户配置 ----------------
WIFI_SSID = "你的WiFi名"
WIFI_PASS = "你的WiFi密码"
PC_MAC = "AA:BB:CC:DD:EE:FF"   # 电脑有线网卡 MAC（Wake-on-LAN）

# 下列参数可在网页里改，改完存到板子 /cfg.json，重启不丢
CFG_DEF = {
    "tag": "茂名",          # 屏上显示的城市标签（选城市时会自动换成该城市名）
    "city": "茂名",        # 人类可读的名字，只在网页里显示
    "lat": 21.66, "lon": 110.92,
    "bri": 45, "nbri": 20, "n0": 22, "n1": 7,    # 日间/夜间亮度%，夜间时段
    "iv": 15,                                     # 天气刷新间隔（分钟）
    "inv": 0, "flip": 0,                          # 颜色反相 / 上下翻转
    "bar": 1, "fc": 1,                            # 显示温度条 / 三日预报
}
CFG_PATH = "/cfg.json"

# ---------------- 面板开关（不对就改这里）----------------
INVERT_COLOR = False        # 颜色反了改成 False（网页里也能改）
MADCTL_VAL   = 0x28         # 横屏（MV|BGR，对应 ILI9341 旋转1）。画面上下颠倒改成 0xE8
LIGHT_THEME  = True         # 白色浅色主题（图标自动改成深色）
BAT_CAL      = 1.00         # 电池电压校准系数，用万用表对着改

# ---------------- 板载引脚 ----------------
P_SCK, P_MOSI, P_CS, P_DC, P_BL = 14, 13, 15, 2, 21
P_BAT = 34

# ---------------- 配色 RGB565 ----------------
C_BG     = 0x0861
C_TEXT   = 0xFFFF
C_DIM    = 0x8C71
C_ACCENT = 0x07FF
C_WARN   = 0xF800
C_SUN    = 0xFD20
C_LINE   = 0x2945

W, H = 320, 240
TZ_OFFSET = 8 * 3600

CFG = None
WLAN = None


# =========================== 配置读写 ===========================
def _tag(s):
    """保留字母数字、空格和汉字（汉字只支持字库里那几十个）"""
    o = ""
    for ch in s:
        c = ord(ch)
        if c >= 128 or 48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122 or c == 32:
            o += ch
    return o[:8].strip().upper()


def cfg_load():
    c = {}
    for k in CFG_DEF:
        c[k] = CFG_DEF[k]
    try:
        f = open(CFG_PATH)
        d = ujson.load(f)
        f.close()
        for k in CFG_DEF:
            if k in d:
                c[k] = d[k]
        c["tag"] = _tag(c["tag"])
        print("[CFG] loaded")
    except Exception:
        print("[CFG] default")
    return c


def cfg_save(c):
    try:
        f = open(CFG_PATH, "w")
        ujson.dump(c, f)
        f.close()
        return True
    except Exception as e:
        print("[CFG] save err", e)
        return False


# =========================== 屏幕驱动 ===========================
class ST7789:
    def __init__(self, w=W, h=H):
        self.w, self.h = w, h
        self.spi = SPI(1, baudrate=20_000_000, polarity=0, phase=0,
                       sck=Pin(P_SCK), mosi=Pin(P_MOSI))
        self.cs = Pin(P_CS, Pin.OUT, value=1)
        self.dc = Pin(P_DC, Pin.OUT, value=1)
        self.bl = Pin(P_BL, Pin.OUT, value=1)
        self._init()

    # --- 底层 ---
    def _cmd(self, c):
        self.cs(0); self.dc(0); self.spi.write(bytes([c])); self.cs(1)

    def _dat(self, d):
        self.cs(0); self.dc(1); self.spi.write(d); self.cs(1)

    def _init(self):
        # 这块板子（LCDWiki E32R28T / 2.8" HSD028309）是 ILI9341，不是 ST7789
        self._cmd(0x01)                            # SWRESET
        time.sleep_ms(120)
        seq = [
            (0xEF, b'\x03\x80\x02'),
            (0xCF, b'\x00\xC1\x30'),
            (0xED, b'\x64\x03\x12\x81'),
            (0xE8, b'\x85\x00\x78'),
            (0xCB, b'\x39\x2C\x00\x34\x02'),
            (0xF7, b'\x20'),
            (0xEA, b'\x00\x00'),
            (0xC0, b'\x23'),                       # GVDD
            (0xC1, b'\x10'),                       # VCL
            (0xC5, b'\x3E\x28'),                   # VCM
            (0xC7, b'\x86'),                       # VMV
            (0x36, bytes([MADCTL_VAL])),           # MADCTL
            (0x37, b'\x00'),                       # 竖屏刷新
            (0x3A, b'\x55'),                       # RGB565
            (0xB1, b'\x00\x18'),                   # 帧率
            (0xB6, b'\x08\x82\x27'),               # 显示功能
            (0xF2, b'\x00'),                       # 3G disable
            (0x26, b'\x01'),                       # 伽马曲线
            (0xE0, b'\x0F\x31\x2B\x0C\x0E\x08\x4E\xF1\x37\x07\x10\x03\x0E\x09\x00'),
            (0xE1, b'\x00\x0E\x14\x03\x11\x07\x31\xC1\x48\x08\x0F\x0C\x31\x36\x0F'),
        ]
        for c, d in seq:
            self._cmd(c); self._dat(d)
        self._cmd(0x11)                            # SLPOUT
        time.sleep_ms(120)
        self._cmd(0x21 if INVERT_COLOR else 0x20)
        self._cmd(0x29)                            # DISPON
        time.sleep_ms(60)

    def madctl(self, v):
        self._cmd(0x36); self._dat(bytes([v]))

    def inv(self, on):
        self._cmd(0x21 if on else 0x20)

    def window(self, x, y, w, h):
        if w <= 0 or h <= 0:
            return
        self._cmd(0x2A)
        self._dat(bytes([x >> 8, x & 0xFF, (x + w - 1) >> 8, (x + w - 1) & 0xFF]))
        self._cmd(0x2B)
        self._dat(bytes([y >> 8, y & 0xFF, (y + h - 1) >> 8, (y + h - 1) & 0xFF]))
        self._cmd(0x2C)

    def blit(self, x, y, w, h, buf):
        if w <= 0 or h <= 0:
            return
        self.window(x, y, w, h)
        self.cs(0); self.dc(1); self.spi.write(buf); self.cs(1)

    def fill(self, x, y, w, h, color):
        if w <= 0 or h <= 0:
            return
        line = bytes([color >> 8, color & 0xFF]) * w
        self.window(x, y, w, h)
        self.cs(0); self.dc(1)
        for _ in range(h):
            self.spi.write(line)
        self.cs(1)

    def clear(self, color=C_BG):
        self.fill(0, 0, self.w, self.h, color)

    # --- 文字（8x8 内置字库，整数倍放大）---
    def text(self, s, x, y, color=C_TEXT, bg=C_BG, scale=1):
        if not s:
            return 0
        n = len(s)
        w, h = n * 8, 8
        mono = bytearray(w)
        fb = framebuf.FrameBuffer(mono, w, 8, framebuf.MONO_VLSB)
        fb.fill(0)
        fb.text(s, 0, 0, 1)

        hi, lo = color >> 8, color & 0xFF
        bhi, blo = bg >> 8, bg & 0xFF
        img = bytearray(w * scale * 8 * scale * 2)
        i = 0
        for row in range(8):
            for _ry in range(scale):
                for col in range(w):
                    # MONO_VLSB：一个字节是一列 8 像素，最低位在最上面
                    on = mono[col] & (0x01 << row)
                    if on:
                        for _rx in range(scale):
                            img[i] = hi; img[i + 1] = lo; i += 2
                    else:
                        for _rx in range(scale):
                            img[i] = bhi; img[i + 1] = blo; i += 2
        self.blit(x, y, w * scale, 8 * scale, img)
        return w * scale


def disc(lcd, cx, cy, r, color):
    if r <= 0:
        return
    for dy in range(-r, r + 1):
        half = int((r * r - dy * dy) ** 0.5)
        if half > 0:
            lcd.fill(cx - half, cy + dy, half * 2, 1, color)


# =========================== 天气图标 ===========================
RAIN = (51, 53, 55, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99)
SNOW = (71, 73, 75, 77, 85, 86)
CLOUDY = (2, 3, 45, 48)
FOG = (51, 53, 55, 45, 48)


def _ray(lcd, cx, cy, r0, r1, color):
    n = r1 - r0
    for i in range(n):
        rr = (r0 + i) / float(r1)
        lcd.fill(int(cx * (1 - rr) + cx * rr) + 0, cy, 1, 1, color)


# =========================== 网络 ===========================
def _dechunk(body):
    out = bytearray()
    try:
        while True:
            idx = body.find(b'\r\n')
            if idx < 0:
                break
            size = int(body[:idx], 16)
            if size == 0:
                break
            out += body[idx + 2: idx + 2 + size]
            body = body[idx + 2 + size + 2:]
    except Exception:
        return body
    return bytes(out)


def https_get(host, path):
    """socket + ssl 手写 GET，兜底 urequests 不存在的情况"""
    import ssl
    gc.collect()
    ai = socket.getaddrinfo(host, 443)[0][-1]
    s = socket.socket()
    s.settimeout(12)
    s.connect(ai)
    s = ssl.wrap_socket(s, server_hostname=host)
    req = ("GET %s HTTP/1.1\r\nHost: %s\r\n"
           "User-Agent: esp32\r\nAccept: */*\r\nConnection: close\r\n\r\n"
           % (path, host))
    s.write(req)
    raw = b''
    while True:
        try:
            chunk = s.read(512)
        except Exception:
            break
        if not chunk:
            break
        raw += chunk
        if len(raw) > 8192:
            break
    s.close()
    head_end = raw.find(b'\r\n\r\n')
    body = raw[head_end + 4:] if head_end >= 0 else raw
    if b'chunked' in raw[:head_end if head_end > 0 else 300]:
        body = _dechunk(body)
    return body.decode()


POLL_HOOK = None
CLOCK_HOOK = None
WHERE = "init"
RTC_DEV = RTC()
_HOSTCACHE = {}


def _resolve(host, port):
    k = (host, port)
    a = _HOSTCACHE.get(k)
    if a is None:
        a = socket.getaddrinfo(host, port)[0][-1]
        _HOSTCACHE[k] = a
    return a


def _pump_clock():
    h = CLOCK_HOOK
    if h is not None:
        try:
            h()
        except Exception:
            pass


def http_get(host, path, port=80, timeout=10):
    """纯 HTTP 拉数据；非阻塞循环期间持续响应网页请求，避免拉天气时网页卡死"""
    gc.collect()
    ai = _resolve(host, port)
    s = socket.socket()
    s.setblocking(False)
    req = ("GET %s HTTP/1.1\r\nHost: %s\r\n"
           "User-Agent: esp32\r\nAccept: */*\r\nConnection: close\r\n\r\n"
           % (path, host)).encode()
    raw = b''
    sent = 0
    try:
        try:
            s.connect(ai)
        except OSError:
            pass
        deadline = time.ticks_add(time.ticks_ms(), timeout * 1000)
        while time.ticks_diff(deadline, time.ticks_ms()) > 0:
            h = POLL_HOOK
            if h is not None:
                try:
                    h()
                except Exception:
                    pass
            try:
                r, w, e = select.select([s], [s] if sent < len(req) else [], [], 0.05)
            except OSError:
                break
            if w and sent < len(req):
                try:
                    n = s.send(req[sent:])
                    if n:
                        sent += n
                except OSError:
                    pass
            if r:
                try:
                    chunk = s.recv(512)
                except OSError:
                    chunk = None
                if chunk == b'':
                    break
                if chunk:
                    raw += chunk
                    if len(raw) > 16384:
                        break
    finally:
        try:
            s.close()
        except Exception:
            pass
    head_end = raw.find(b'\r\n\r\n')
    head = raw[:head_end if head_end >= 0 else 300]
    body = raw[head_end + 4:] if head_end >= 0 else raw
    if b' 200 ' not in head[:40]:
        raise OSError("http status: " + repr(head[:40]))
    if b'chunked' in head:
        body = _dechunk(body)
    return body.decode()


WIFI_CFG = "/wifi.json"
AP_SSID = "WeatherClock"
AP_PASS = "12345678"
NET = {"mode": "OFF", "ssid": "", "ip": ""}


def wifi_conf():
    """读 /wifi.json：s=名称 p=密码 ip/mask/gw=可选静态地址"""
    d = {"s": WIFI_SSID, "p": WIFI_PASS, "ip": "", "mask": "", "gw": ""}
    try:
        f = open(WIFI_CFG)
        dc = ujson.load(f)
        f.close()
        for k in d:
            if dc.get(k):
                d[k] = dc[k]
    except Exception:
        pass
    return d


def wifi_load():
    c = wifi_conf()
    return c["s"], c["p"]


def wifi_save(ssid, pwd):
    """换网络时清掉旧的固定 IP，否则换个网段会直接失联"""
    c = wifi_conf()
    if ssid != c["s"]:
        c["ip"] = c["mask"] = c["gw"] = ""
        print("[WIFI] ssid changed, static cleared")
    c["s"] = ssid
    c["p"] = pwd
    try:
        f = open(WIFI_CFG, "w")
        ujson.dump(c, f)
        f.close()
        return True
    except Exception as e:
        print("[WIFI] save err", e)
        return False


def _try_sta(ssid, pwd, secs=12):
    global WLAN
    sta = network.WLAN(network.STA_IF)
    sta.active(True)
    WLAN = sta
    if sta.isconnected():
        return True
    if not ssid or ssid == "你的WiFi名":
        return False
    c = wifi_conf()
    if c["ip"]:
        try:
            gw = c["gw"] or "192.168.1.1"
            sta.ifconfig((c["ip"], c["mask"] or "255.255.255.0", gw, gw))
            print("[WIFI] static", c["ip"])
        except Exception as e:
            print("[WIFI] static err", e)
    try:
        sta.connect(ssid, pwd)
    except Exception as e:
        print("[WIFI] connect err", e)
        return False
    for _ in range(int(secs * 2)):
        if sta.isconnected():
            return True
        time.sleep(0.5)
    return False


def net_up():
    """先连路由器；连不上就自己开热点。保证任何情况下网页都进得去"""
    ssid, pwd = wifi_load()
    try:
        network.hostname(MDNS_HOST)     # 固件自带 mDNS 用这个主机名（必须在连 WiFi 前设）
    except Exception as e:
        print("[MDNS] hostname err", e)
    if _try_sta(ssid, pwd):
        NET["mode"] = "STA"
        NET["ssid"] = ssid
        NET["ip"] = WLAN.ifconfig()[0]
        print("[WIFI] STA ok", NET["ip"], ssid)
        return True
    print("[WIFI] STA fail -> AP fallback")
    try:
        ap = network.WLAN(network.AP_IF)
        ap.active(True)
        try:
            ap.config(essid=AP_SSID, password=AP_PASS)
        except Exception:
            ap.config(essid=AP_SSID, authmode=0)
        NET["mode"] = "AP"
        NET["ssid"] = AP_SSID
        NET["ip"] = ap.ifconfig()[0]
        print("[WIFI] AP", NET["ip"], AP_SSID, "/", AP_PASS)
    except Exception as e:
        print("[WIFI] AP err", e)
        NET["mode"] = "OFF"
        NET["ssid"] = ""
        NET["ip"] = ""
    return False


def srv_open():
    """HTTP 服务：不依赖 WiFi，开机就绑 80 端口"""
    try:
        s_ = socket.socket()
        s_.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s_.bind(("0.0.0.0", 80))
        s_.listen(2)
        s_.setblocking(False)
        print("[WEB] listening :80")
        return s_
    except Exception as e:
        print("[WEB] err", e)
        return None


# =========================== 固定域名 weatherclock.local ===========================
# 内置极简 mDNS + LLMNR 应答器：
#   iPhone/iPad/Mac/Linux/Chrome -> weatherclock.local
#   Windows -> 同一个名字也能解析（走 LLMNR）
# 不用装任何库，两个 UDP 端口就地解析
MDNS_HOST = "weatherclock"
MDNS_FQDN = MDNS_HOST + ".local"
MDNS = {"a": None, "b": None}


def _ip_bytes():
    ip = NET["ip"] or "0.0.0.0"
    try:
        return bytes([int(x) for x in ip.split(".")])
    except Exception:
        return b"\x00\x00\x00\x00"


def _dn_name(h):
    out = b""
    for part in h.split("."):
        if part:
            out += bytes([len(part)]) + part.encode()
    return out + b"\x00"


def _dn_read(pkt, off):
    """读一个域名，返回 (小写名字, 新偏移)；遇到压缩指针就停"""
    labels = []
    n = len(pkt)
    while off < n:
        l = pkt[off]
        if l == 0:
            off += 1
            break
        if l & 0xC0:
            off += 2
            break
        if off + 1 + l > n:
            return "", off
        try:
            labels.append(bytes(pkt[off + 1:off + 1 + l]).decode().lower())
        except Exception:
            labels.append("")
        off += 1 + l
    return ".".join(labels), off


def _dn_query(pkt):
    """解析查询包，返回 (名字, qtype, qid)；不是查询就返回 None"""
    n = len(pkt)
    if n < 12:
        return None
    if pkt[2] & 0x80:
        return None
    qd = (pkt[4] << 8) | pkt[5]
    if qd < 1:
        return None
    qid = bytes(pkt[0:2])
    name, off = _dn_read(pkt, 12)
    if off + 4 > n:
        return None
    qtype = (pkt[off] << 8) | pkt[off + 1]
    return name, qtype, qid


def _dn_answer(qid, qname, ipb, echo_q, ttl):
    nb = _dn_name(qname)
    head = qid + b"\x84\x00"
    if echo_q:
        head += b"\x00\x01" + b"\x00\x01" + b"\x00\x00\x00\x00"
        head += nb + b"\x00\x01\x00\x01"        # 回显问题
        aname = b"\xc0\x0c"                        # 指针指回问题名
    else:
        head += b"\x00\x00" + b"\x00\x01" + b"\x00\x00\x00\x00"
        aname = nb
    ans = aname + b"\x00\x01" + b"\x80\x01"     # A, IN + cache-flush
    ans += bytes([(ttl >> 24) & 0xFF, (ttl >> 16) & 0xFF, (ttl >> 8) & 0xFF, ttl & 0xFF])
    ans += b"\x00\x04" + ipb
    return head + ans


def _udp_open(port, group):
    s_ = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s_.bind(("", port))
    except Exception as e:
        print("[MDNS] bind", port, e)
        return None
    if group:
        try:
            gb = bytes([int(x) for x in group.split(".")])
            s_.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                          struct.pack("4s4s", gb, b"\x00\x00\x00\x00"))
        except Exception as e:
            print("[MDNS] join", group, e)
    s_.setblocking(False)
    return s_


def mdns_start():
    """启动应答器；换网后重开一次即可"""
    mdns_stop()
    MDNS["a"] = None    # 5353 由固件自带 mDNS 占用，主机名靠 network.hostname 设置
    MDNS["b"] = _udp_open(5355, "224.0.0.252")     # LLMNR，给 Windows 用
    print("[MDNS] %s (builtin) / LLMNR -> %s" % (MDNS_FQDN, NET["ip"]))


def mdns_stop():
    for k in ("a", "b"):
        try:
            if MDNS[k]:
                MDNS[k].close()
        except Exception:
            pass
        MDNS[k] = None


def mdns_core():
    """主循环里调，非阻塞；有人查就回一条 A 记录"""
    ipb = _ip_bytes()
    if ipb == b"\x00\x00\x00\x00":
        return
    for k in ("a", "b"):
        s_ = MDNS[k]
        if s_ is None:
            continue
        for _ in range(4):
            try:
                pkt, addr = s_.recvfrom(512)
            except OSError:
                break
            except Exception:
                break
            try:
                q = _dn_query(pkt)
                if not q:
                    continue
                name, qtype, qid = q
                if (name != MDNS_FQDN and name != MDNS_HOST) or qtype not in (1, 255):
                    continue
                s_.sendto(_dn_answer(qid, name, ipb, True, 30), addr)
            except Exception:
                pass


# =========================== 数据 ===========================
def fetch_weather(lat, lon):
    host = "api.open-meteo.com"
    path = ("/v1/forecast?latitude=%.2f&longitude=%.2f"
            "&current=temperature_2m,weather_code,relative_humidity_2m,wind_speed_10m"
            "&daily=temperature_2m_max,temperature_2m_min,"
            "precipitation_probability_max,weather_code"
            "&hourly=temperature_2m,visibility"
            "&timezone=Asia%%2FShanghai&forecast_days=3") % (lat, lon)
    try:
        txt = http_get(host, path)
        d = ujson.loads(txt)
        cur = d["current"]
        day = d["daily"]
        out = {
            "t":    int(round(cur.get("temperature_2m") or 0)),
            "code": int(cur.get("weather_code") or 0),
            "tmax": [int(round(v or 0)) for v in day["temperature_2m_max"][:3]],
            "tmin": [int(round(v or 0)) for v in day["temperature_2m_min"][:3]],
            "pop":  int(day["precipitation_probability_max"][0] or 0),
            "humi": int(cur.get("relative_humidity_2m") or 0),
            "wind": int(round(cur.get("wind_speed_10m") or 0)),
            "curve": [], "vis": 10,
            "codes": [int(v or 0) for v in day.get("weather_code", [1, 1, 1])[:3]],
        }
        # 未来 12 小时温度曲线 + 能见度（hourly 从今天 0 点开始）
        try:
            hr = d["hourly"]
            h0 = time.localtime(time.time() + TZ_OFFSET)[3]
            out["h0"] = h0
            hs = hr["temperature_2m"][h0:h0 + 12]
            out["curve"] = [int(round((v or 0) * 10)) for v in hs]
            if hr.get("visibility"):
                out["vis"] = int((hr["visibility"][h0] or 10000) / 1000)
        except Exception as e2:
            print("[WX] hourly skip", e2)
        print("[HTTP] ok t=%d code=%d" % (out["t"], out["code"]))
        return out
    except Exception as e:
        print("[HTTP] err", e)
        return None
    finally:
        gc.collect()


# =========================== 界面 ===========================
W, H = 320, 240
BG_FILE = "bg.bin"
ICON_FILE = "icon.bin"
L_CARD = (4, 18, 172, 128)
R_CARD = (180, 18, 136, 128)

_c565 = lambda r, g, b: ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)

C_TXT  = _c565(16, 26, 44)
C_SUB  = _c565(58, 74, 98)
C_ACC  = _c565(24, 108, 230)
C_WARN = _c565(220, 45, 45)
C_DARK = _c565(244, 247, 251)
C_BG = C_DARK
C_TEXT = C_TXT
C_DIM = C_SUB
C_ACCENT = C_ACC

_bgf = None
_icf = None
_iclf = None
_wpf = None
_secbg = None
WP_RECTS = ((4, 76, 172, 70), (180, 42, 136, 100), (0, 146, 320, 44))


def bg_open():
    global _bgf, _icf, _iclf, _wpf, _secbg
    try:
        _bgf = open(BG_FILE, "rb")
    except Exception:
        print("[BG] bg.bin 缺失，退回纯色")
        _bgf = None
    try:
        _icf = open(ICON_FILE, "rb")
    except Exception:
        print("[BG] icon.bin 缺失，退回矢量图标")
        _icf = None
    try:
        _iclf = open("icon_l.bin", "rb")
    except Exception:
        _iclf = None
        print("[BG] icon_l.bin 缺失，使用慢速图标")
    try:
        _wpf = open("wpart.bin", "rb")
    except Exception:
        _wpf = None
    try:
        _secbg = open("secbg.bin", "rb").read()
    except Exception:
        _secbg = None


def bg_blit(lcd, step=8):
    """整屏铺预渲染背景：逐条流式读 flash，只占 step*320*2 字节 RAM"""
    if _bgf is None:
        lcd.clear(C_DARK)
        return
    y = 0
    while y < H:
        n = step
        if y + n > H:
            n = H - y
        _bgf.seek(y * W * 2)
        lcd.blit(0, y, W, n, _bgf.read(W * n * 2))
        y += n


def bg_rect(lcd, x, y, w, h):
    if _bgf is None:
        lcd.fill(x, y, w, h, C_DARK)
        return
    for j in range(h):
        _bgf.seek(((y + j) * W + x) * 2)
        lcd.blit(x, y + j, w, 1, _bgf.read(w * 2))


def wpart_blit(lcd):
    """一次恢复天气/预报/迷你区背景；预切块 wpart.bin 连续行按 8 行一批刷，省去 214 次零碎 blit"""
    if _wpf is None:
        for r in WP_RECTS:
            bg_rect(lcd, r[0], r[1], r[2], r[3])
        return
    off = 0
    for x, y, w, h in WP_RECTS:
        row = 0
        while row < h:
            nr = h - row
            if nr > 8:
                nr = 8
            _wpf.seek(off + row * w * 2)
            lcd.blit(x, y + row, w, nr, _wpf.read(w * nr * 2))
            row += nr
        off += w * h * 2


def bgpx(x, y):
    if _bgf is None:
        return C_DARK
    if x < 0: x = 0
    if x >= W: x = W - 1
    if y < 0: y = 0
    if y >= H: y = H - 1
    _bgf.seek((y * W + x) * 2)
    c = _bgf.read(2)
    return (c[0] << 8) | c[1]


# -------- 点阵字库 --------
FONT = None
IDX16 = {}
IDX8 = {}
IDX32 = {}
_TB = bytearray(32 * 32 * 2)
_PCT = b'\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x9e\x70\x00\x22\x00\x02\xff\xf0\x00\xf8\x00\x00\xaf\x70\x0b\xd0\x00\x00\x01\x00\x6f\x20\x00\x00\x00\x02\xf6\x00\x00\x00\x00\x0d\xb0\x00\x00\x00\x00\x9e\x00\x00\x00\x00\x04\xf3\x00\x00\x00\x00\x1f\x80\x04\xb6\x00\x00\xad\x00\x0e\xff\x10\x00\x21\x00\x0a\xfd\x00\x00\x00\x00\x00\x41\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00'


def font_load(path="font.bin"):
    global FONT
    try:
        FONT = open(path, "rb").read()
    except Exception:
        print("[FONT] font.bin 缺失")
        FONT = None
        return False
    n16 = FONT[0] | (FONT[1] << 8)
    n8 = FONT[2] | (FONT[3] << 8)
    n32 = FONT[4]
    o = 5
    for _ in range(n16):
        IDX16[(FONT[o] << 8) | FONT[o + 1]] = o + 2
        o += 130
    for _ in range(n8):
        IDX8[(FONT[o] << 8) | FONT[o + 1]] = o + 2
        o += 66
    for _ in range(n32):
        IDX32[(FONT[o] << 8) | FONT[o + 1]] = o + 2
        o += 514
    print("[FONT] 中文%d ASCII%d 数字%d" % (n16, n8, n32))
    return True


def _lut(fg, bg):
    """16 级 alpha 的混合色表，避免逐像素算乘除"""
    fr, fgn, fb = (fg >> 11) & 0x1F, (fg >> 5) & 0x3F, fg & 0x1F
    br, bgn, bb = (bg >> 11) & 0x1F, (bg >> 5) & 0x3F, bg & 0x1F
    t = []
    for a in range(16):
        r = (fr * a + br * (15 - a)) // 15
        g = (fgn * a + bgn * (15 - a)) // 15
        b = (fb * a + bb * (15 - a)) // 15
        t.append(((r << 11) | (g << 5) | b) >> 8)
        t.append(((r << 11) | (g << 5) | b) & 0xFF)
    return t


def txt(lcd, s, x, y, fg=None, bg=None):
    if fg is None:
        fg = C_TXT
    cx = x
    for i in range(len(s)):
        cp = ord(s[i])
        if cp == 37:
            b = bg if bg is not None else bgpx(cx, y + 8)
            t = _lut(fg, b)
            n = 0
            for r in range(16):
                for c in range(12):
                    v = _PCT[r * 6 + (c >> 1)]
                    a = (v >> 4) if (c & 1) == 0 else (v & 15)
                    _TB[n] = t[a * 2]; _TB[n + 1] = t[a * 2 + 1]; n += 2
            lcd.blit(cx, y, 12, 16, memoryview(_TB)[:384])
            cx += 12
            continue
        o = IDX8.get(cp)
        wide = 16
        if o is not None:
            wide = 8
            alen = 64
        else:
            o = IDX16.get(cp)
            if o is None:
                cx += 16
                continue
            alen = 128
        if bg is None:
            b = bgpx(cx, y + 8)
        else:
            b = bg
        t = _lut(fg, b)
        n = 0
        for r in range(16):
            base = o + r * (wide // 2)
            for c in range(wide // 2):
                v = FONT[base + c]
                a = v >> 4
                _TB[n] = t[a * 2]; _TB[n + 1] = t[a * 2 + 1]; n += 2
                a = v & 0x0F
                _TB[n] = t[a * 2]; _TB[n + 1] = t[a * 2 + 1]; n += 2
        lcd.blit(cx, y, wide, 16, memoryview(_TB)[:wide * 32])
        cx += wide
    return cx - x


def tw(s):
    w = 0
    for i in range(len(s)):
        cp = ord(s[i])
        w += 12 if cp == 37 else (8 if cp in IDX8 else 16)
    return w


def g32(lcd, s, x, y, fg=None, bg=None):
    if fg is None:
        fg = C_TXT
    cx = x
    for i in range(len(s)):
        o = IDX32.get(ord(s[i]))
        if o is None:
            cx += 14
            continue
        if bg is None:
            b = bgpx(cx + 16, y + 16)
        else:
            b = bg
        t = _lut(fg, b)
        n = 0
        for r in range(32):
            base = o + r * 16
            for c in range(16):
                v = FONT[base + c]
                a = v >> 4
                _TB[n] = t[a * 2]; _TB[n + 1] = t[a * 2 + 1]; n += 2
                a = v & 0x0F
                _TB[n] = t[a * 2]; _TB[n + 1] = t[a * 2 + 1]; n += 2
        lcd.blit(cx, y, 32, 32, memoryview(_TB)[:2048])
        cx += 32
    return cx - x


# -------- 抗锯齿图标（48 / 20 两套，带 4bit alpha）--------
ICON_VAR = ((0, 0), (1, 1), (2, 1), (3, 2), (45, 4), (48, 4),
            (51, 5), (53, 5), (55, 5), (56, 5), (57, 5), (61, 5), (63, 5), (65, 5),
            (71, 7), (73, 7), (75, 7), (77, 7), (80, 5), (81, 5), (82, 5),
            (85, 7), (86, 7), (95, 6), (96, 6), (99, 6))


def _varidx(code):
    for c, v in ICON_VAR:
        if c == code:
            return v
    return 1


def icon_draw(lcd, x, y, code, S=48):
    vi = _varidx(code)
    if _iclf is not None:
        off = -1
        ln = 0
        if S >= 48 and x == 10 and y == 84:
            off = 3 + vi * 4608
            ln = 4608
        elif S < 48 and x == 226:
            slot = (y - 44) // 32
            if 0 <= slot <= 2 and y == 44 + slot * 32:
                off = 3 + 8 * 4608 + (slot * 8 + vi) * 800
                ln = 800
        if off >= 0:
            _iclf.seek(off)
            lcd.blit(x, y, S, S, _iclf.read(ln))
            return
    if _icf is None:
        disc(lcd, x + S // 2, y + S // 2, S // 3, C_TEXT)
        return
    if S >= 48:
        off = 3 + vi * 5760
        alen = 4608
    else:
        off = 3 + 8 * 5760 + vi * 1000
        alen = 800
    _icf.seek(off)
    d = _icf.read(alen + (S * S + 1) // 2)
    buf = bytearray(S * S * 2)
    i = 0
    bgc = bgpx(x + S // 2, y)
    br = (bgc >> 11) & 0x1F
    bgg = (bgc >> 5) & 0x3F
    bb = bgc & 0x1F
    for p in range(S * S):
        c = (d[p * 2] << 8) | d[p * 2 + 1]
        if LIGHT_THEME:
            rr0 = ((c >> 11) & 0x1F) * 255 // 31
            gg0 = ((c >> 5) & 0x3F) * 255 // 63
            bb0 = (c & 0x1F) * 255 // 31
            if rr0 > bb0 + 40:
                # 太阳橙色：在白底上压深一点
                rr0 = rr0 * 92 // 100; gg0 = gg0 * 68 // 100; bb0 = bb0 * 35 // 100
            elif rr0 + gg0 + bb0 > 360:
                # 云朵等浅冷色：换成深蓝灰
                rr0, gg0, bb0 = 58, 82, 116
            c = ((rr0 & 0xF8) << 8) | ((gg0 & 0xFC) << 3) | (bb0 >> 3)
        ab = d[alen + (p >> 1)]
        a = (ab >> 4) if (p & 1) == 0 else (ab & 0x0F)
        if a >= 15:
            o = c
        elif a == 0:
            o = bgc
        else:
            r = (((c >> 11) & 0x1F) * a + br * (15 - a)) // 15
            g = (((c >> 5) & 0x3F) * a + bgg * (15 - a)) // 15
            b = ((c & 0x1F) * a + bb * (15 - a)) // 15
            o = (r << 11) | (g << 5) | b
        buf[i] = o >> 8
        buf[i + 1] = o & 0xFF
        i += 2
    lcd.blit(x, y, S, S, buf)


# -------- 区块 --------
# 数据刷新采用“原位覆盖、不先擦白”：每格字模都是带底色的整块，旧字尾才补擦
_LASTW = [0] * 12
_CITY_DRAWN = None
_CITY_W = 0
_LAST_BAT = [-2]


def _reset_keep():
    global _CITY_DRAWN, _CITY_W
    for i in range(len(_LASTW)):
        _LASTW[i] = 0
    _CITY_DRAWN = None
    _CITY_W = 0
    _LAST_BAT[0] = -2


def txt_keep(lcd, slot, x, y, s, fg=None, bg=None):
    old = _LASTW[slot]
    nw = txt(lcd, s, x, y, fg, bg)
    if nw < old:
        col = bg if bg is not None else bgpx(x + nw + 1, y + 8)
        lcd.fill(x + nw, y, old - nw, 16, col)
    _LASTW[slot] = nw
    return nw


def _kv_keep(lcd, slot, x, y, label, value, gap=4):
    lw = txt(lcd, label, x, y, C_SUB)
    return txt_keep(lcd, slot, x + lw + gap, y, value, C_TXT) + gap


def _bfill(buf, rw, x, y, w, h, c):
    if w <= 0 or h <= 0:
        return
    line = bytes([c >> 8, c & 0xFF]) * w
    for r in range(y, y + h):
        p = (r * rw + x) * 2
        buf[p:p + w * 2] = line


def draw_update_label(lcd, hh, mm):
    txt(lcd, "%02d:%02d 更新" % (hh, mm), 196, 2, C_SUB)


def draw_status(lcd, pct, hh=-1, mm=-1):
    if hh >= 0:
        for i in range(3):
            lcd.fill(8 + i * 7, 11 - i * 4, 5, 4 + i * 4, C_SUB)
        draw_update_label(lcd, hh, mm)
        _LAST_BAT[0] = -2
    if pct != _LAST_BAT[0]:
        if pct < 0:
            pct = 0
        elif pct > 100:
            pct = 100
        x0, y0, rw, rh = 284, 5, 28, 11
        bgc = bgpx(x0 + 4, y0 + 4)
        buf = bytearray(bytes([bgc >> 8, bgc & 0xFF]) * (rw * rh))
        _bfill(buf, rw, 0, 0, 24, 11, C_SUB)
        _bfill(buf, rw, 2, 2, 20, 7, bgc)
        fw = 20 * pct // 100
        if fw > 0:
            _bfill(buf, rw, 2, 2, fw, 7, C_ACC if pct > 20 else C_WARN)
        _bfill(buf, rw, 25, 3, 2, 5, C_SUB)
        lcd.blit(x0, y0, rw, rh, buf)
        _LAST_BAT[0] = pct


def draw_clock(lcd, hh, mm):
    # 不先擦背景：整块不透明字模原位覆盖，避免分钟跳变时整片闪白
    g32(lcd, "%02d:%02d" % (hh, mm), 10, 24)


WDN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

WNAME = ((0, "晴"), (1, "多云"), (2, "多云"), (3, "阴"), (45, "雾"),
         (48, "雾"), (51, "小雨"), (53, "小雨"), (55, "中雨"),
         (61, "小雨"), (63, "中雨"), (65, "大雨"), (71, "小雪"),
         (73, "小雪"), (75, "大雪"), (80, "阵雨"), (81, "阵雨"),
         (82, "大雨"), (95, "雷阵雨"), (96, "雷阵雨"), (99, "雷阵雨"))


def wname(code):
    for c, n in WNAME:
        if c == code:
            return n
    return "多云"


def draw_date(lcd, mon, day, wd):
    txt_keep(lcd, 11, 10, 60, "%s·%d月%d日" % (WDN[wd % 7], mon, day), C_SUB)


def draw_sec(lcd, ss):
    """整块合成新的一秒后一次写入 32x16，避免先擦白再逐字写造成闪烁"""
    if FONT is not None and _secbg is not None and len(_secbg) == 1024:
        glyphs = []
        for cp, x0 in ((48 + ss // 10, 0), (48 + ss % 10, 8), (ord("秒"), 16)):
            o = IDX8.get(cp)
            if o is not None:
                glyphs.append((o, 8, x0))
            else:
                o = IDX16.get(cp)
                if o is not None:
                    glyphs.append((o, 16, x0))
        if len(glyphs) == 3:
            buf = bytearray(_secbg)
            tab = _lut(C_SUB, 0xFFFF)
            for o, wide, x0 in glyphs:
                for r in range(16):
                    base = o + r * (wide // 2)
                    p = r * 64 + x0 * 2
                    for c in range(wide // 2):
                        v = FONT[base + c]
                        a = v >> 4
                        buf[p] = tab[a * 2]; buf[p + 1] = tab[a * 2 + 1]; p += 2
                        a = v & 0x0F
                        buf[p] = tab[a * 2]; buf[p + 1] = tab[a * 2 + 1]; p += 2
            lcd.blit(140, 60, 32, 16, buf)
            return
    if _secbg is not None:
        lcd.blit(140, 60, 32, 16, _secbg)
    else:
        bg_rect(lcd, 140, 60, 32, 16)
    txt(lcd, "%02d秒" % ss, 140, 60, C_SUB, 0xFFFF)


def tick_clock(lcd, st, adc=None):
    """每秒准点更新；直接读 RTC 秒字段（含微秒），长耗时渲染/网络/等待期间也调用，避免跳秒"""
    rd = RTC_DEV.datetime()
    ss = rd[6]
    now = time.time() + TZ_OFFSET
    t = time.localtime(now)
    hh, mm, wd = t[3], t[4], t[6]
    if (mm != st["last_min"] or hh != st["hh"] or
            t[1] != st["mon"] or t[2] != st["day"]):
        st["hh"], st["mm"] = hh, mm
        st["mon"], st["day"], st["wd"] = t[1], t[2], wd
        if adc is not None:
            st["bmv"], st["bpct"] = read_bat(adc)
        draw_clock(lcd, hh, mm)
        draw_date(lcd, t[1], t[2], wd)
        draw_status(lcd, st["bpct"])
        st["last_min"] = mm
    if ss != st["last_sec"]:
        prev = st["last_sec"]
        if prev >= 0 and ss != (prev + 1) % 60:
            print("[T] jump %d->%d gap=%dms where=%s us=%d" % (
                prev, ss,
                time.ticks_diff(time.ticks_ms(), st.get("last_tick_ms", 0)),
                WHERE, rd[7]))
        st["last_tick_ms"] = time.ticks_ms()
        st["ss"] = ss
        st["last_sec"] = ss
        draw_sec(lcd, ss)


def draw_weather(lcd, w):
    if not w:
        return
    bgc = bgpx(64, 100)
    icon_draw(lcd, 10, 84, w["code"], 48)
    tw_ = g32(lcd, "%d" % w["t"], 64, 86)
    # 数字与度数符号之间有 2px 空隙；位数变少时先把这 2px 旧像素擦净再写“°”
    lcd.fill(64 + tw_, 86, 2, 32, bgc)
    txt(lcd, "°", 66 + tw_, 90, C_SUB)
    dgw = tw("°")
    total = 2 + tw_ + dgw
    old = _LASTW[0]
    if total < old:
        lcd.fill(64 + total, 86, old - total, 32, bgc)
    _LASTW[0] = total
    txt_keep(lcd, 1, 64, 120, wname(w["code"]), C_SUB)
    _kv_keep(lcd, 2, 108, 120, "降水", "%d%%" % w["pop"], gap=2)


def draw_forecast(lcd, w, wd):
    txt(lcd, "未来三天", 188, 22, C_SUB)
    lcd.fill(188, 40, 120, 1, _c565(215, 223, 235))
    for i in range(3):
        y = 46 + i * 32
        if i == 2:
            nm = WDN[(wd + 2) % 7]
        else:
            nm = ("今天", "明天")[i]
        txt(lcd, nm, 188, y, C_TXT if i == 0 else C_SUB)
        if w:
            cds = w.get("codes") or [w["code"], 1, 1]
            icon_draw(lcd, 226, y - 2, cds[i], 20)
        else:
            icon_draw(lcd, 226, y - 2, 3, 20)
        if w:
            txt_keep(lcd, 3 + i, 252, y, "%d/%d" % (w["tmax"][i], w["tmin"][i]), C_TXT)
        else:
            txt_keep(lcd, 3 + i, 252, y, "--/--", C_SUB)


def _wind_level(kmh):
    t = (1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118)
    for i in range(len(t)):
        if kmh < t[i]:
            return i
    return 12


def _kv(lcd, x, y, label, value, gap=4):
    w = txt(lcd, label, x, y, C_SUB)
    return txt(lcd, value, x + w + gap, y, C_TXT) + gap


def draw_mini(lcd, w):
    if not w:
        return
    _kv_keep(lcd, 6, 10, 150, "湿度", "%d%%" % w["humi"])
    _kv_keep(lcd, 7, 104, 150, "风力", "%d级" % _wind_level(w["wind"]))
    _kv_keep(lcd, 8, 196, 150, "能见", "%d千米" % w.get("vis", 10))


def draw_city(lcd, y=168):
    global _CITY_DRAWN, _CITY_W
    tg = _tag(CFG["tag"])
    if not tg:
        return
    if _CITY_DRAWN == tg:
        return
    oldw = _CITY_W
    pw = tw(tg) + 16
    x = 10
    # 蓝色圆角胶囊标签 + 白字，整齐干净
    lcd.fill(x + 3, y, pw - 6, 20, C_ACC)
    lcd.fill(x + 1, y + 1, pw - 2, 18, C_ACC)
    lcd.fill(x, y + 3, pw, 14, C_ACC)
    txt(lcd, tg, x + 8, y + 2, 0xFFFF, C_ACC)
    if oldw > pw:
        bg_rect(lcd, x + pw, y, oldw - pw, 20)
    cap = "未来12小时"
    txt(lcd, cap, W - 12 - tw(cap), y + 2, C_SUB)
    _CITY_DRAWN = tg
    _CITY_W = pw


def draw_curve(lcd, temps, x, y, w, h, h0=None):
    if not temps or len(temps) < 2:
        return
    if h0 is None:
        h0 = time.localtime(time.time() + TZ_OFFSET)[3]
    lo, hi = min(temps), max(temps)
    flat = (hi == lo)
    if flat:
        hi = lo + 1
    top = 1
    bottom = h - 4          # 上下留空：曲线不贴底，底部也不再有横向硬边
    vspan = bottom - top
    mid = (top + bottom) // 2
    n = len(temps)
    rb = []
    for r in range(h):
        rb.append(bgpx(x + 4, y + r))
    br, bgn, bb = [], [], []
    for c in rb:
        br.append((c >> 11) & 0x1F)
        bgn.append((c >> 5) & 0x3F)
        bb.append(c & 0x1F)
    lr, lg, lb = (C_ACC >> 11) & 0x1F, (C_ACC >> 5) & 0x3F, C_ACC & 0x1F
    # 先按 yl 预计算整列配色：曲线下方蓝色阴影一路渐淡到完全透明，避免出现底部横线
    pats = []
    for yl in range(h):
        col = bytearray(h * 2)
        kk = 0
        den = h - 1 - yl
        if den < 1:
            den = 1
        for r in range(h):
            if r == yl or r == yl + 1:
                c = C_ACC
            elif r > yl:
                a = 9 * (h - 1 - r) // den
                if a <= 0:
                    c = rb[r]
                else:
                    if a > 15:
                        a = 15
                    c = ((((lr * a + br[r] * (15 - a)) // 15) << 11) |
                         (((lg * a + bgn[r] * (15 - a)) // 15) << 5) |
                         ((lb * a + bb[r] * (15 - a)) // 15))
            else:
                c = rb[r]
            col[kk] = c >> 8
            col[kk + 1] = c & 0xFF
            kk += 2
        pats.append(col)
    line = bytearray(w * h * 2)
    lspan = w * 2
    for i in range(w):
        if flat:
            yl = mid
        else:
            t = i / (w - 1.0) * (n - 1)
            i0 = int(t)
            f = t - i0
            if i0 >= n - 1:
                i0 = n - 2
                f = 1.0
            v = temps[i0] + (temps[i0 + 1] - temps[i0]) * f
            yl = bottom - int((v - lo) / (hi - lo) * vspan + 0.5)
            if yl < top:
                yl = top
            elif yl > bottom:
                yl = bottom
        p = pats[yl]
        k = i * 2
        kk = 0
        for r in range(h):
            line[k] = p[kk]
            line[k + 1] = p[kk + 1]
            k += lspan
            kk += 2
    lcd.blit(x, y, w, h, line)
    for k2 in range(n):
        xx = x + int(k2 * (w - 1) / (n - 1))
        if flat:
            yy = y + mid
        else:
            yl = bottom - int((temps[k2] - lo) / (hi - lo) * vspan + 0.5)
            if yl < top:
                yl = top
            elif yl > bottom:
                yl = bottom
            yy = y + yl
        disc(lcd, xx, yy, 2 if k2 == 0 else 1, C_ACC)
    s0 = "%d°" % int(round(temps[0] / 10))
    txt_keep(lcd, 9, x, y + h + 4, s0, C_SUB)
    s1 = "%d°" % int(round(temps[-1] / 10))
    nw1 = tw(s1)
    old1 = _LASTW[10]
    txt(lcd, s1, x + w - nw1, y + h + 4, C_TXT)
    if nw1 < old1:
        lcd.fill(x + w - old1, y + h + 4, old1 - nw1, 16, bgpx(x + w - old1 + 1, y + h + 12))
    _LASTW[10] = nw1
    # 在 +3h / +6h / +9h 处标出实际整点时间，对应曲线上相应位置
    for k in (3, 6, 9):
        if k < n:
            xx = x + int(k * (w - 1) / (n - 1))
            lbl = "%02d时" % ((h0 + k) % 24)
            lx = xx - tw(lbl) // 2
            if lx < x + 28:
                lx = x + 28
            if lx + tw(lbl) > x + w - 28:
                lx = x + w - 28 - tw(lbl)
            lcd.fill(xx, y + h, 1, 3, C_SUB)
            txt(lcd, lbl, lx, y + h + 4, C_SUB)


def _sync_badge(lcd, st):
    if not st["sync"]:
        txt(lcd, "未对时", 34, 2, C_WARN)


def render_all(lcd, st):
    gc.collect()
    _reset_keep()
    t0 = time.ticks_ms()
    w = st["w"]
    bg_blit(lcd)
    _pump_clock()
    _sync_badge(lcd, st)
    draw_status(lcd, st["bpct"], st["hh"], st["mm"])
    draw_clock(lcd, st["hh"], st["mm"])
    _pump_clock()
    draw_date(lcd, st["mon"], st["day"], st["wd"])
    draw_sec(lcd, st["ss"])
    _pump_clock()
    draw_weather(lcd, w)
    _pump_clock()
    draw_forecast(lcd, w, st["wd"])
    draw_mini(lcd, w)
    draw_city(lcd)
    _pump_clock()
    t1 = time.ticks_ms()
    draw_curve(lcd, (w or {}).get("curve"), 12, 192, 296, 26, (w or {}).get("h0"))
    _pump_clock()
    print("[R] all=%dms curve=%dms" % (time.ticks_diff(time.ticks_ms(), t0),
                                      time.ticks_diff(time.ticks_ms(), t1)))


def render_weather_parts(lcd, st):
    gc.collect()
    t0 = time.ticks_ms()
    global WHERE
    WHERE = "r-bg"
    w = st["w"]
    # 右上角“HH:MM 更新”跟随最后一次成功刷新天气的时间
    draw_update_label(lcd, st["hh"], st["mm"])
    # 不再整块擦背景再重画（会白屏闪一下）；各字段原位覆盖，缩短的字尾单独补擦
    ta = time.ticks_ms()
    WHERE = "r-wx"
    _pump_clock()
    draw_weather(lcd, w)
    tb = time.ticks_ms()
    WHERE = "r-fc"
    _pump_clock()
    draw_forecast(lcd, w, st["wd"])
    tc = time.ticks_ms()
    WHERE = "r-mini"
    _pump_clock()
    draw_mini(lcd, w)
    draw_city(lcd)
    td = time.ticks_ms()
    WHERE = "r-curve"
    _pump_clock()
    t1 = time.ticks_ms()
    draw_curve(lcd, (w or {}).get("curve"), 12, 192, 296, 26, (w or {}).get("h0"))
    _pump_clock()
    WHERE = "r-done"
    te = time.ticks_ms()
    print("[P] bg=%d wx=%d fc=%d mini=%d curve=%d" % (
        time.ticks_diff(ta, t0), time.ticks_diff(tb, ta),
        time.ticks_diff(tc, tb), time.ticks_diff(td, tc), time.ticks_diff(te, t1)))
    print("[R] wx=%dms curve=%dms" % (time.ticks_diff(time.ticks_ms(), t0),
                                     time.ticks_diff(time.ticks_ms(), t1)))


# =========================== 网页控制 ===========================
# 页面单独放 page.html（省 RAM：ESP32 无 PSRAM，编译期不要塞 10KB 字符串进 main.py）
HTML_PATH = "page.html"
MSG_MISSING = ("<!DOCTYPE html><meta charset=utf-8><body style=\"background:#0b111c;color:#e8eef8;"
               "font:16px/1.6 sans-serif;padding:34px\"><h2>缺少 page.html</h2>"
               "<p>用 Thonny 把 page.html 一起上传到板子根目录，再刷新本页。</p></body>")


def _sendall(cl, b, timeout=2.0):
    L = len(b)
    n = 0
    cl.setblocking(False)
    end = time.ticks_add(time.ticks_ms(), int(timeout * 1000))
    while n < L:
        _pump_clock()
        if time.ticks_diff(end, time.ticks_ms()) <= 0:
            raise OSError("send timeout")
        try:
            _, w, _ = select.select([], [cl], [], 0.05)
        except OSError:
            return
        if not w:
            continue
        try:
            k = cl.send(b[n:])
        except OSError as e:
            code = e.args[0] if e.args else 0
            if code in (11, 115):
                continue
            raise
        if not k:
            raise OSError("send 0")
        n += k


def _unq(s):
    o = bytearray()
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == '%' and i + 2 < n:
            try:
                o.append(int(s[i + 1:i + 3], 16))
                i += 3
                continue
            except Exception:
                pass
        if ch == '+':
            o.append(32)
        else:
            o.append(ord(ch))
        i += 1
    try:
        return o.decode()
    except Exception:
        return ""


def _params(qs):
    d = {}
    for kv in qs.split('&'):
        if not kv:
            continue
        j = kv.find('=')
        if j < 0:
            d[kv] = ''
        else:
            d[kv[:j]] = _unq(kv[j + 1:])
    return d


def _urlenc(s):
    o = ""
    for ch in s:
        c = ord(ch)
        if 48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122 or ch in "-_.~":
            o += ch
        else:
            for b in ch.encode():
                o += "%%%02X" % b
    return o


def _geo(q):
    if not q:
        return '{"r":[]}'
    try:
        body = http_get("geocoding-api.open-meteo.com",
                        "/v1/search?name=%s&count=6&language=zh&format=json" % _urlenc(q))
        d = ujson.loads(body)
        out = []
        for it in d.get("results", [])[:6]:
            out.append({"n": it.get("name", ""),
                        "a": it.get("admin1") or "",
                        "c": it.get("country") or "",
                        "lat": it.get("latitude"),
                        "lon": it.get("longitude")})
        # 再要一份英文名，给屏上的 8x8 字库用（中文上不了屏）
        try:
            body2 = http_get("geocoding-api.open-meteo.com",
                             "/v1/search?name=%s&count=6&language=en&format=json" % _urlenc(q))
            en = ujson.loads(body2).get("results", [])
            for i in range(len(out)):
                for j in range(i, min(i + 3, len(en))):
                    e = en[j]
                    if (abs((e.get("latitude") or 0) - out[i]["lat"]) < 0.3 and
                            abs((e.get("longitude") or 0) - out[i]["lon"]) < 0.3):
                        out[i]["e"] = e.get("name") or ""
                        break
        except Exception as e2:
            print("[GEO] en err", e2)
        print("[GEO] %s -> %d" % (q, len(out)))
        return ujson.dumps({"r": out})
    except Exception as e:
        print("[GEO] err", e)
        return '{"r":[]}'


def _state_json(st):
    d = {"ip": st["ip"], "rssi": st["rssi"],
         "mode": st.get("mode", ""), "ssid": st.get("ssid", ""),
         "host": MDNS_FQDN, "static": 1 if wifi_conf()["ip"] else 0,
         "up": int(time.time() - st["t0"]),
         "bpct": st["bpct"], "bmv": st["bmv"],
         "sync": 1 if st["sync"] else 0,
         "hh": st["hh"], "mm": st["mm"],
         "md": "%d/%d" % (st["mon"], st["day"]),
         "t": 0, "code": -1, "pop": 0,
         "tmax": [0, 0, 0], "tmin": [0, 0, 0],
         "cfg": CFG}
    w = st["w"]
    if w:
        d["t"] = w["t"]; d["code"] = w["code"]; d["pop"] = w["pop"]
        d["tmax"] = w["tmax"]; d["tmin"] = w["tmin"]
    return ujson.dumps(d)


def _apply(p, st, lcd):
    hit = False
    for k in p:
        if k not in CFG_DEF:
            continue
        v = p[k]
        try:
            if k == "tag":
                CFG[k] = _tag(v)
            elif k == "city":
                CFG[k] = v[:12]
            elif k in ("lat", "lon"):
                CFG[k] = float(v)
            elif k in ("inv", "flip", "bar", "fc"):
                CFG[k] = 1 if v in ("1", "true", "on", "yes") else 0
            else:
                CFG[k] = int(float(v))
        except Exception:
            continue
        hit = True
    if not hit:
        return "skip"
    if "inv" in p:
        lcd.inv(CFG["inv"])
    if "flip" in p:
        lcd.madctl(0xE8 if CFG["flip"] else 0x28)
        st["full_redraw"] = 1
    if "city" in p or "lat" in p or "lon" in p:
        st["force"] = True
    if "iv" in p:
        st["force"] = True
    if "tag" in p or "city" in p:
        st["city_dirty"] = 1
    if "bri" in p or "nbri" in p or "n0" in p or "n1" in p:
        st["bl"] = -1
    st["dirty"] = 1
    print("[WEB] set", p)
    return "ok"


def wol_wake():
    """向局域网广播 Wake-on-LAN 魔术包（开电脑用）"""
    try:
        m = bytes([int(x, 16) for x in PC_MAC.split(":")])
        if len(m) != 6:
            return False
        pkt = b"\xff" * 6 + m * 16
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except Exception:
            pass
        addrs = ["255.255.255.255"]
        try:
            ip, mask, _ = WLAN.ifconfig()[:3]
            ia = [int(x) for x in ip.split(".")]
            ma = [int(x) for x in mask.split(".")]
            addrs.append(".".join(str(ia[i] | (255 - ma[i])) for i in range(4)))
        except Exception:
            pass
        ok = False
        for a in addrs:
            for port in (9, 7):
                try:
                    s.sendto(pkt, (a, port))
                    ok = True
                except Exception:
                    pass
        s.close()
        return ok
    except Exception as e:
        print("[WOL] err", e)
        return False


def _route(path, p, st, lcd):
    if path == "/" or path == "/index.html":
        return "FILE", HTML_PATH, b""
    if path == "/favicon.ico":
        return "204 No Content", "text/plain", b""
    if path == "/s":
        return "200 OK", "application/json", _state_json(st)
    if path == "/api/set":
        return "200 OK", "application/json", ujson.dumps({"ok": 1, "m": _apply(p, st, lcd)})
    if path == "/api/geo":
        return "200 OK", "application/json", _geo(p.get("q", ""))
    if path == "/api/refresh":
        st["force"] = True
        st["resync"] = True
        return "200 OK", "application/json", '{"ok":1}'
    if path == "/api/wake":
        ok = wol_wake()
        print("[WOL] wake", ok)
        return "200 OK", "application/json", '{"ok":1}' if ok else '{"ok":0}'
    if path == "/api/def":
        for k in CFG_DEF:
            CFG[k] = CFG_DEF[k]
        st["dirty"] = 1
        st["force"] = True
        lcd.inv(CFG["inv"])
        lcd.madctl(0xE8 if CFG["flip"] else 0x28)
        st["full_redraw"] = 1
        st["bl"] = -1
        print("[WEB] defaults")
        return "200 OK", "application/json", '{"ok":1}'
    if path == "/api/lockip":
        try:
            cf = WLAN.ifconfig()
        except Exception:
            cf = None
        if not cf:
            return "200 OK", "application/json", '{"ok":0}'
        c = wifi_conf()
        c["ip"], c["mask"], c["gw"] = cf[0], cf[1], cf[2]
        try:
            f = open(WIFI_CFG, "w")
            ujson.dump(c, f)
            f.close()
        except Exception as e:
            print("[WIFI] lock err", e)
            return "200 OK", "application/json", '{"ok":0}'
        st["reboot"] = True
        print("[WEB] lock ip", cf[0])
        return "200 OK", "application/json", '{"ok":1}'
    if path == "/api/wifi":
        ns = p.get("s", "")
        if not ns:
            return "200 OK", "application/json", '{"ok":0}'
        wifi_save(ns, p.get("p", ""))
        st["reboot"] = True
        print("[WEB] wifi ->", ns)
        return "200 OK", "application/json", '{"ok":1}'
    if path == "/api/reboot":
        st["reboot"] = True
        return "200 OK", "application/json", '{"ok":1}'
    return "404 Not Found", "text/plain", "not found"


def _serve_file(cl, path):
    """按块从 flash 读，边读边发，不占 RAM"""
    try:
        sz = os.stat(path)[6]
        f = open(path, "rb")
    except Exception:
        body = MSG_MISSING.encode()
        _sendall(cl, ("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                      "Content-Length: %d\r\nConnection: close\r\n\r\n"
                      % len(body)).encode())
        _sendall(cl, body)
        print("[WEB] page.html missing")
        return
    _sendall(cl, ("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                  "Content-Length: %d\r\nConnection: close\r\n"
                  "Cache-Control: no-store\r\n\r\n" % sz).encode())
    try:
        while True:
            chunk = f.read(512)
            if not chunk:
                break
            _sendall(cl, chunk)
    finally:
        f.close()


def web_poll(srv, st, lcd):
    try:
        cl, addr = srv.accept()
    except OSError:
        return
    if cl is None:
        return
    try:
        cl.setblocking(False)
        data = b""
        for _ in range(10):
            try:
                rr, _, _ = select.select([cl], [], [], 0.04)
            except Exception:
                rr = []
            if rr:
                data = cl.recv(768)
                break
            _pump_clock()
        _pump_clock()
        if not data:
            return
        line = data.split(b"\r\n", 1)[0].decode()
        parts = line.split(" ")
        if len(parts) < 2:
            return
        path = parts[1]
        qs = ""
        k = path.find("?")
        if k >= 0:
            qs = path[k + 1:]
            path = path[:k]
        code, ctype, body = _route(path, _params(qs), st, lcd)
        if code == "FILE":
            _serve_file(cl, ctype)
            return
        if isinstance(body, str):
            body = body.encode()
        _sendall(cl, ("HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
                      "Connection: close\r\nCache-Control: no-store\r\n\r\n"
                      % (code, ctype, len(body))).encode())
        if body:
            _sendall(cl, body)
    except Exception as e:
        print("[WEB] err", e)
    finally:
        try:
            cl.close()
        except Exception:
            pass


def _do_redraw(lcd, st):
    if st["full_redraw"]:
        st["full_redraw"] = 0
        st["city_dirty"] = 0
        render_all(lcd, st)
    elif st["city_dirty"]:
        st["city_dirty"] = 0
        draw_city(lcd)


# =========================== 主程序 ===========================
def read_bat(adc):
    raw = 0
    for _ in range(16):
        raw += adc.read()
    mv = raw / 16 / 4095 * 3600 * 2 * BAT_CAL
    pct = int(max(0, min(100, (mv - 3300) / 900 * 100)))
    return mv, pct


def ntp_settime():
    """SNTP 对时（保留小数秒与实际 RTT 校正），非阻塞等待并继续走秒"""
    last_e = None
    for h in ("ntp.aliyun.com", "pool.ntp.org"):
        s = None
        try:
            addr = _resolve(h, 123)
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setblocking(False)
            pkt = bytearray(48)
            pkt[0] = 0x1B
            t0 = time.ticks_us()
            s.sendto(pkt, addr)
            deadline = time.ticks_add(time.ticks_ms(), 2500)
            msg = None
            t1 = t0
            while time.ticks_diff(deadline, time.ticks_ms()) > 0:
                _pump_clock()
                try:
                    rr, _, _ = select.select([s], [], [], 0.05)
                except OSError:
                    rr = []
                if rr:
                    msg = s.recv(48)
                    t1 = time.ticks_us()
                    break
            if not msg:
                raise OSError("ntp timeout")
            if len(msg) < 48:
                raise OSError("short packet")
            secs, frac = struct.unpack("!II", msg[40:48])
            if secs < 3913056000:
                raise OSError("bad ntp time")
            rtt_us = time.ticks_diff(t1, t0)
            if rtt_us < 0:
                rtt_us = 0
            ts = secs - 2208988800
            frac_us = (frac * 1000000) >> 32
            us = frac_us + rtt_us // 2
            if us >= 1000000:
                ts += 1
                us -= 1000000
            tm = time.gmtime(ts - 946684800)   # 本固件 time 纪元是 2000-01-01
            RTC_DEV.datetime((tm[0], tm[1], tm[2], tm[6], tm[3], tm[4], tm[5], us))
            return rtt_us, us
        except Exception as e:
            last_e = e
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    raise last_e if last_e else OSError("ntp fail")


def ntp_sync_best():
    """优先微秒级精准对时，失败退回固件 ntptime"""
    try:
        rtt, us = ntp_settime()
        print("[NTP] precise rtt=%dms us=%d" % (rtt // 1000, us))
        return True
    except Exception as e:
        print("[NTP] precise err", e)
    try:
        ntptime.settime()
        print("[NTP] fallback ok")
        return True
    except Exception as e:
        print("[NTP] retry", e)
        return False


def main():
    global CFG, POLL_HOOK, CLOCK_HOOK, WHERE
    print("[BOOT] start")
    gc.collect()
    CFG = cfg_load()

    lcd = ST7789()
    lcd.clear(C_BG)
    if not font_load():
        lcd.text("NO FONT.BIN", 4, 40, C_WARN, C_BG, 2)
    bg_open()
    lcd.text("BOOT", 4, 70, C_TEXT, C_BG, 4)
    time.sleep_ms(500)

    # 背光 PWM
    pwm = PWM(Pin(P_BL), freq=1000)
    try:
        pwm.duty_u16(65535)

        def bl_set(p):
            pwm.duty_u16(int(65535 * p))
    except AttributeError:
        pwm.duty(1023)

        def bl_set(p):
            pwm.duty(int(1023 * p))

    adc = ADC(Pin(P_BAT))
    adc.atten(ADC.ATTN_11DB)

    # HTTP 服务先起来，不等 WiFi
    srv = srv_open()

    gc.collect()
    online = net_up()
    ip = NET["ip"]
    mdns_start()

    lcd.fill(0, 60, W, 130, C_BG)
    lcd.text("BOOT", 4, 60, C_TEXT, C_BG, 4)
    if NET["mode"] == "AP":
        lcd.text("HOTSPOT MODE", 4, 100, C_WARN, C_BG, 2)
        lcd.text(AP_SSID, 4, 122, C_TEXT, C_BG, 2)
        lcd.text("PASS " + AP_PASS, 4, 146, C_DIM, C_BG, 1)
        lcd.text(ip, 4, 164, C_ACCENT, C_BG, 2)
        lcd.text(MDNS_FQDN, 4, 186, C_DIM, C_BG, 1)
    elif ip:
        lcd.text("WEB READY", 4, 106, C_DIM, C_BG, 1)
        lcd.text("http://" + ip, 4, 122, C_ACCENT, C_BG, 2)
        lcd.text(MDNS_FQDN, 4, 148, C_TEXT, C_BG, 2)
    else:
        lcd.text("NO NETWORK", 4, 110, C_WARN, C_BG, 2)
    if online:
        for _h, _p in (("api.open-meteo.com", 80), ("ntp.aliyun.com", 123)):
            try:
                _resolve(_h, _p)
            except Exception:
                pass
    time.sleep(5)

    synced = False
    if online:
        for _ in range(3):
            if ntp_sync_best():
                synced = True
                break
            time.sleep(1)

    mv, pct = read_bat(adc)
    now = time.time() + TZ_OFFSET
    t = time.localtime(now)

    st = {"w": None, "sync": synced, "last_w": -99999, "force": True,
          "resync": False, "reboot": False, "full_redraw": 0, "city_dirty": 0,
          "last_min": -1, "last_sec": -1, "hh": t[3], "mm": t[4], "ss": t[5],
          "mon": t[1], "day": t[2], "wd": t[6],
          "bmv": mv, "bpct": pct, "bl": -1, "dirty": 0,
          "t0": time.time(), "ip": ip, "rssi": 0,
          "last_ntp": time.time() if synced else 0,
          "mode": NET["mode"], "ssid": NET["ssid"]}

    lcd.inv(CFG["inv"])
    lcd.madctl(0xE8 if CFG["flip"] else 0x28)
    render_all(lcd, st)
    print("[BOOT] ui ready")

    def _tick_view():
        tick_clock(lcd, st, adc)

    def _live():
        _tick_view()
        if srv:
            web_poll(srv, st, lcd)
        mdns_core()
    CLOCK_HOOK = _tick_view
    POLL_HOOK = _live

    last_wifi_chk = 0
    last_save = 0

    rtc = RTC()
    while True:
        WHERE = "top"
        _tick_view()
        ld = time.ticks_ms()
        t = time.localtime(time.time() + TZ_OFFSET)
        hh, mm, wd = t[3], t[4], t[6]

        # ---- 背光（日/夜自动）----
        n0, n1 = CFG["n0"], CFG["n1"]
        if n0 <= n1:
            night = n0 <= hh < n1
        else:
            night = hh >= n0 or hh < n1
        b = CFG["nbri"] if night else CFG["bri"]
        if b != st["bl"]:
            bl_set(b / 100.0)
            st["bl"] = b

        # ---- 网络 60 秒体检（连不上就自动转热点）----
        if time.time() - last_wifi_chk > 60:
            last_wifi_chk = time.time()
            try:
                if NET["mode"] == "STA":
                    if WLAN is not None and WLAN.isconnected():
                        st["ip"] = WLAN.ifconfig()[0]
                        st["rssi"] = WLAN.status("rssi")
                    else:
                        print("[WIFI] lost, retry")
                        s2, p2 = wifi_load()
                        if not _try_sta(s2, p2, 8):
                            net_up()
                            mdns_start()
                else:
                    st["ip"] = NET["ip"]
                    st["rssi"] = 0
                st["mode"] = NET["mode"]
                st["ssid"] = NET["ssid"]
            except Exception as e:
                print("[WIFI] chk err", e)
            if not st["sync"] and st["ip"] and NET["mode"] == "STA":
                if ntp_sync_best():
                    st["sync"] = True
                    st["last_ntp"] = time.time()
                    st["last_sec"] = -1
                    print("[NTP] late ok")

        if st["resync"]:
            st["resync"] = False
            if ntp_sync_best():
                st["sync"] = True
                st["last_ntp"] = time.time()
                st["last_sec"] = -1
                print("[NTP] manual ok")

        # ---- 每 10 分钟自动重新校时，抵掉晶振漂移 ----
        if (st["sync"] and NET["mode"] == "STA" and WLAN is not None and
                WLAN.isconnected() and time.time() - st["last_ntp"] > 600):
            st["last_ntp"] = time.time()
            if ntp_sync_best():
                st["last_sec"] = -1
                print("[NTP] periodic ok")

        # ---- 天气 ----
        iv_s = CFG["iv"] * 60
        if st["sync"] and (st["force"] or st["w"] is None or
                           time.time() - st["last_w"] > iv_s):
            st["force"] = False
            WHERE = "fetch"
            w = fetch_weather(CFG["lat"], CFG["lon"])
            if w:
                st["w"] = w
                gc.collect()
                render_weather_parts(lcd, st)
            st["last_w"] = time.time()
            gc.collect()

        # ---- 存配置（限频，护 flash）----
        if st["dirty"] and time.time() - last_save > 3:
            st["dirty"] = 0
            last_save = time.time()
            cfg_save(CFG)

        # ---- 网页与固定域名 ----
        WHERE = "web"
        lp = time.ticks_ms()
        if srv:
            web_poll(srv, st, lcd)
        WHERE = "mdns"
        lm = time.ticks_ms()
        mdns_core()
        WHERE = "redraw"
        lr = time.ticks_ms()
        _do_redraw(lcd, st)
        ld2 = time.ticks_ms()
        if (time.ticks_diff(lr, lp) > 200 or time.ticks_diff(ld2, lr) > 200 or
                time.ticks_diff(lp, ld) > 200):
            print("[L] wp=%d md=%d rd=%d" % (time.ticks_diff(lm, lp),
                                             time.ticks_diff(lr, lm), time.ticks_diff(ld2, lr)))

        if st["reboot"]:
            cfg_save(CFG)
            print("[WEB] rebooting")
            time.sleep_ms(400)
            reset()

        # ---- 睡到本秒边界；分段小睡期间继续响应网页 ----
        WHERE = "sleep"
        wait_ms = (1000000 - rtc.datetime()[7]) // 1000
        if wait_ms > 4:
            target = time.ticks_add(time.ticks_ms(), wait_ms - 1)
            while True:
                rem = time.ticks_diff(target, time.ticks_ms())
                if rem <= 4:
                    break
                time.sleep_ms(25 if rem > 32 else rem - 2)
                _pump_clock()
                WHERE = "s-web"
                if srv:
                    web_poll(srv, st, lcd)
                _pump_clock()
                WHERE = "s-mdns"
                mdns_core()
                _pump_clock()
                WHERE = "s-redraw"
                _do_redraw(lcd, st)
                _pump_clock()
                WHERE = "s-sleep"
            rem = time.ticks_diff(target, time.ticks_ms())
            _pump_clock()
            if rem > 1:
                time.sleep_ms(rem - 1)
            _pump_clock()


try:
    main()
except Exception as e:
    import sys
    print("[FATAL]", e)
    sys.print_exception(e)