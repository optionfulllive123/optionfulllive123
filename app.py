import os
import json
import time
import hmac
import hashlib
import secrets
import threading
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template_string, request, redirect, url_for, session, jsonify
import psycopg2

# ============================================================
# OPTION FULL LIVE - yon sèl fichye app.py
# Done OTC li atravè OTCharts. Aplikasyon an pa egzekite tranzaksyon.
# Lè yo montre nan telefòn chak moun selon fuzo orè pa l (nenpòt peyi).
# ============================================================

app = Flask(__name__)

# Kle sesyon: si FLASK_SECRET_KEY pa defini, nou fè yon kle ki estab
# (pou sesyon yo pa kase lè Gunicorn gen plizyè worker oswa lè l redeploye).
_secret = os.environ.get("FLASK_SECRET_KEY")
if not _secret:
    _seed = (os.environ.get("DATABASE_URL") or "") + (os.environ.get("ADMIN_CODE") or "") + "optionfulllive"
    _secret = hashlib.sha256(_seed.encode("utf-8")).hexdigest()
app.secret_key = _secret

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER") or os.environ.get("HTTPS_ONLY")),
    PERMANENT_SESSION_LIFETIME=timedelta(days=31),
)

DATABASE_URL = os.environ.get("DATABASE_URL")
DB_SSLMODE = os.environ.get("DB_SSLMODE", "require")
OTCHARTS_API_KEY = os.environ.get("OTCHARTS_API_KEY")
ADMIN_CODE = os.environ.get("ADMIN_CODE")
LTC_ADDRESS = os.environ.get("LTC_ADDRESS", "LTC1QNN4LA7CYV5XP7VQGSR4Q8KQYJMC8GMEKXU3S4Z")
CONTACT_NUMBER = os.environ.get("CONTACT_NUMBER", "829-208-8760")
OTCHARTS_BASE = "https://otcharts.com"
MIN_PAYOUT = int(os.environ.get("MIN_PAYOUT", "90"))
MIN_SCORE = int(os.environ.get("MIN_SCORE", "5"))
# Chak konbyen segonn analiz la refèt. 60 = chak minit (siyal yo rete fre).
REFRESH_SECONDS = int(os.environ.get("REFRESH_SECONDS", "60"))
DT_FMT = "%Y-%m-%d %H:%M:%S"

PREFERRED_SYMBOLS = [
    "EURUSD_otc", "GBPUSD_otc", "USDJPY_otc", "BTCUSD_otc", "AUDUSD_otc"
]

SIGNAL_CACHE = {"bucket": None, "updated": None, "signals": [],
                "message": "Ap tann premye analiz...", "server_ts": 0}
SYMBOL_CACHE = {"at": 0, "items": {}}
SIGNAL_LOCK = threading.Lock()
ATTEMPTS = {}


# --------------------------- UTILITE ---------------------------

def utc_now():
    """Lè UTC san tzinfo (se sa nou estoke nan baz done a)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() or request.remote_addr or "?"


def too_many(key, limit=10, window=600):
    """Limite tantativ pou evite moun devine kòd yo."""
    now = time.time()
    recent = [t for t in ATTEMPTS.get(key, []) if now - t < window]
    recent.append(now)
    ATTEMPTS[key] = recent
    return len(recent) > limit


def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL pa defini nan Render Environment Variables.")
    return psycopg2.connect(DATABASE_URL, sslmode=DB_SSLMODE)


def init_db():
    conn = db()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS access_codes (
                        code TEXT PRIMARY KEY,
                        days INTEGER NOT NULL,
                        status TEXT DEFAULT 'unused',
                        used_by_email TEXT,
                        activation_date TEXT,
                        expiration_date TEXT
                    )
                """)
    finally:
        conn.close()


# Gunicorn enpòte modil la san pase nan __main__, se poutèt sa nou kreye tab la isit la.
# Si baz done a pa reponn, app la pa mouri: erè a parèt nan Logs.
if DATABASE_URL:
    try:
        init_db()
    except Exception as exc:
        print("init_db echwe:", exc, flush=True)


def make_code(length):
    return "".join(str(secrets.randbelow(10)) for _ in range(length))


# --------------------------- OTCHARTS ---------------------------

def api_get(path, params=None):
    if not OTCHARTS_API_KEY:
        raise RuntimeError("OTCHARTS_API_KEY pa defini sou Render.")
    query = urllib.parse.urlencode(params or {})
    url = OTCHARTS_BASE + path + (("?" + query) if query else "")
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + OTCHARTS_API_KEY,
            "Accept": "application/json",
            "User-Agent": "OptionFullLive/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=18) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError("OTCharts HTTP " + str(exc.code) + ": " + detail)
    except Exception as exc:
        raise RuntimeError("Pa kapab li done OTCharts: " + str(exc))


def get_otc_symbols():
    now = time.time()
    if now - SYMBOL_CACHE["at"] < 900 and SYMBOL_CACHE["items"]:
        return SYMBOL_CACHE["items"]
    payload = api_get("/v1/symbols", {"venue": "otc"})
    items = {}
    for item in payload.get("symbols", []):
        symbol = item.get("symbol")
        if symbol:
            items[symbol] = item
    SYMBOL_CACHE.update({"at": now, "items": items})
    return items


# --------------------------- ENDIKATÈ ---------------------------

def ema_series(values, period):
    if len(values) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    current = sum(values[:period]) / period
    result = [current]
    for value in values[period:]:
        current = alpha * value + (1.0 - alpha) * current
        result.append(current)
    return result


def ema(values, period):
    series = ema_series(values, period)
    return series[-1] if series else None


def rsi(values, period=14):
    if len(values) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = ((avg_gain * (period - 1)) + gains[i]) / period
        avg_loss = ((avg_loss * (period - 1)) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def bollinger(values, period=20, deviations=2):
    if len(values) < period:
        return None
    window = values[-period:]
    mid = sum(window) / period
    variance = sum((x - mid) ** 2 for x in window) / period
    sd = variance ** 0.5
    return mid, mid + deviations * sd, mid - deviations * sd


def macd_histogram(values):
    if len(values) < 35:
        return None
    e12 = ema_series(values, 12)
    e26 = ema_series(values, 26)
    if not e12 or not e26:
        return None
    # e12[j] koresponn ak endèks j+11; e26[i] ak i+25  =>  j = i + 14
    macd_line = [e12[i + 14] - e26[i] for i in range(len(e26))]
    if len(macd_line) < 9:
        return None
    signal_line = ema(macd_line, 9)
    return macd_line[-1] - signal_line if signal_line is not None else None


def candle_pattern(candles, direction):
    if len(candles) < 3:
        return False
    prev, last = candles[-2], candles[-1]
    po, pc = float(prev["open"]), float(prev["close"])
    lo, lc = float(last["open"]), float(last["close"])
    lh, ll = float(last["high"]), float(last["low"])
    body = abs(lc - lo)
    full_range = max(lh - ll, 1e-12)
    if direction == "BUY":
        engulf = pc < po and lc > lo and lo <= pc and lc >= po
        strong = lc > lo and body / full_range >= 0.58 and lc >= (lh + ll) / 2
        return engulf or strong
    engulf = pc > po and lc < lo and lo >= pc and lc <= po
    strong = lc < lo and body / full_range >= 0.58 and lc <= (lh + ll) / 2
    return engulf or strong


def aggregate_m5(candles):
    groups = {}
    for candle in candles:
        stamp = int(candle["time"])
        key = stamp - (stamp % 300)
        groups.setdefault(key, []).append(candle)
    result = []
    for key in sorted(groups):
        group = sorted(groups[key], key=lambda x: int(x["time"]))
        if len(group) == 5:
            result.append({
                "time": key,
                "open": float(group[0]["open"]),
                "high": max(float(x["high"]) for x in group),
                "low": min(float(x["low"]) for x in group),
                "close": float(group[-1]["close"]),
            })
    return result


def evaluate_symbol(symbol, meta):
    payout = meta.get("payout")
    if not isinstance(payout, (int, float)) or payout < MIN_PAYOUT:
        return None, "Payout pa rive " + str(MIN_PAYOUT) + "% oswa li pa disponib."
    if meta.get("open") is False:
        return None, "Pè a fèmen sou platfòm nan."

    payload = api_get("/v1/candles", {
        "venue": "otc", "symbol": symbol, "tf": 60, "limit": 300
    })
    raw = payload.get("candles", [])
    if payload.get("open") is False:
        return None, "Pè a pa ouvè kounye a."
    if len(raw) < 100:
        return None, "Pa gen ase bouji pou analiz."
    raw = sorted(raw, key=lambda x: int(x["time"]))

    # Retire dènye bouji a (li poko fini).
    closed = raw[:-1]
    if len(closed) < 80:
        return None, "Done yo pa ase."
    closes = [float(x["close"]) for x in closed]
    m5 = aggregate_m5(closed)
    if len(m5) < 20:
        return None, "Pa gen ase istwa M5."
    m5_closes = [x["close"] for x in m5]

    e9, e20, e50 = ema(closes, 9), ema(closes, 20), ema(closes, 50)
    m5e20, m5e50 = ema(m5_closes, 20), ema(m5_closes, 50)
    rv = rsi(closes, 14)
    bands = bollinger(closes, 20, 2)
    mh = macd_histogram(closes)
    if None in (e9, e20, e50, m5e20, m5e50, rv, bands, mh):
        return None, "Endikatè yo poko gen ase done."

    last_close = closes[-1]
    mid, upper, lower = bands
    checks_buy = [
        m5e20 > m5e50,
        e9 > e20 > e50,
        50 <= rv <= 68,
        mh > 0,
        mid < last_close < upper,
        candle_pattern(closed, "BUY"),
    ]
    checks_sell = [
        m5e20 < m5e50,
        e9 < e20 < e50,
        32 <= rv <= 50,
        mh < 0,
        lower < last_close < mid,
        candle_pattern(closed, "SELL"),
    ]

    buy_score, sell_score = sum(checks_buy), sum(checks_sell)
    if buy_score >= MIN_SCORE and buy_score > sell_score:
        direction, score = "BUY", buy_score
    elif sell_score >= MIN_SCORE and sell_score > buy_score:
        direction, score = "SELL", sell_score
    else:
        return None, "Pa gen ase konfimasyon (" + str(max(buy_score, sell_score)) + "/6)."

    # Lè yo voye an timestamp UTC (segonn). Navigatè a konvèti yo
    # nan lè lokal telefòn nan, kèlkeswa peyi a.
    now = datetime.now(timezone.utc)
    entry = (now + timedelta(minutes=1)).replace(second=0, microsecond=0)
    entry_ts = int(entry.timestamp())
    return {
        "pair": meta.get("name") or symbol,
        "symbol": symbol,
        "direction": direction,
        "score": score,
        "payout": int(payout),
        "rsi": round(rv, 1),
        "entry_ts": entry_ts,
        "target_ts": entry_ts + 60,
        "note": "Konfimasyon " + str(score) + "/6 - pa gen garanti rezilta.",
    }, None


def build_signals():
    now = datetime.now(timezone.utc)
    bucket = int(now.timestamp() // REFRESH_SECONDS)
    if SIGNAL_CACHE["bucket"] == bucket:
        return SIGNAL_CACHE

    with SIGNAL_LOCK:
        if SIGNAL_CACHE["bucket"] == bucket:
            return SIGNAL_CACHE

        if not OTCHARTS_API_KEY:
            SIGNAL_CACHE.update({
                "bucket": bucket, "updated": now.isoformat(), "signals": [],
                "message": "Mete OTCHARTS_API_KEY nan Render Environment Variables.",
            })
            return SIGNAL_CACHE

        try:
            catalogue = get_otc_symbols()
            candidates = []
            reasons = []
            for symbol in PREFERRED_SYMBOLS:
                meta = catalogue.get(symbol)
                if not meta:
                    reasons.append(symbol + ": pa nan katalòg API a.")
                    continue
                try:
                    signal, reason = evaluate_symbol(symbol, meta)
                except Exception as exc:
                    signal, reason = None, str(exc)[:120]
                if signal:
                    candidates.append(signal)
                elif reason:
                    reasons.append(symbol + ": " + reason)

            candidates.sort(key=lambda x: (x["score"], x["payout"]), reverse=True)
            selected = candidates[:2]
            message = (
                "Analiz fini. " + str(len(selected)) + " siyal konfime."
                if selected else
                "PA GEN BON SINYAL KOUNYE A. Sistèm nan ap tann plis konfimasyon."
            )
            SIGNAL_CACHE.update({
                "bucket": bucket, "updated": now.isoformat(),
                "signals": selected, "message": message,
                "diagnostics": reasons[:8],
            })
        except Exception as exc:
            SIGNAL_CACHE.update({
                "bucket": bucket, "updated": now.isoformat(),
                "signals": [], "message": "Analiz pa disponib: " + str(exc)[:220],
                "diagnostics": [],
            })
        return SIGNAL_CACHE


# --------------------------- HTML ---------------------------

LOGIN_HTML = """
<!doctype html><html lang="ht"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OPTION FULL LIVE</title><style>
body{font-family:Arial;background:#fff;color:#111;display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0}
.card{width:90%;max-width:390px;border:2px solid #d00;border-radius:12px;padding:24px;text-align:center}
h2{color:#d00}input,button{box-sizing:border-box;width:100%;padding:13px;margin:9px 0;border-radius:6px;font-size:16px}
input{border:1px solid #bbb}button{background:#d00;color:white;border:0;font-weight:bold}
</style></head><body><div class="card"><h2>OPTION FULL LIVE</h2>
<p>Antre non ak imèl ou pou kontinye.</p>
<form method="post"><input name="name" placeholder="Non ou" required maxlength="100">
<input type="email" name="email" placeholder="Imèl ou" required maxlength="254">
<button>KONTINYE</button></form></div></body></html>
"""

PLANS_HTML = """
<!doctype html><html lang="ht"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Plan - Option Full Live</title><style>
body{font-family:Arial;background:#f7f7f7;color:#111;padding:16px;margin:0}.wrap{max-width:520px;margin:auto;text-align:center}
.card{background:white;border:2px solid #d00;border-radius:10px;padding:17px;margin:14px 0}
h1,.red{color:#d00}.address{background:#eee;padding:12px;word-break:break-all;border:1px dashed #d00;border-radius:6px}
button{background:#d00;color:white;border:0;padding:11px 16px;border-radius:6px;font-weight:bold}
input{width:90%;box-sizing:border-box;padding:12px;margin:8px;border:1px solid #aaa;border-radius:5px}
.err{color:#c00;font-weight:bold}.adminlink{color:#d00}
</style></head><body><div class="wrap"><h1>PLAN D'ABÒNMAN</h1>
<div class="card"><b>Lè w fin peye, kontakte nou pou resevwa kòd ou:</b><h2 class="red">{{ contact }}</h2></div>
<p>Voye peman an sou adrès LTC sa a:</p>
{% for title,price,days,length in plans %}
<div class="card"><h2 class="red">{{ title }}</h2><h3>{{ price }} USD</h3>
<p>Kòd {{ length }} chif - {{ days }} jou</p><div class="address" id="ltc{{ loop.index }}">{{ ltc }}</div>
<button onclick="copyLtc('ltc{{ loop.index }}')">KOPYE ADRÈS LTC</button></div>{% endfor %}
<div class="card"><h3>RANTRE KÒD AKSÈ OU</h3>{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post" action="/verify-code"><input name="access_code" placeholder="Kòd aksè ou" required inputmode="numeric">
<button>ANTRE NAN PLATFÒM LAN</button></form></div>
<p><a class="adminlink" href="/admin">Administratè</a></p></div>
<script>function copyLtc(id){let t=document.getElementById(id).innerText.trim();if(navigator.clipboard){navigator.clipboard.writeText(t).then(()=>alert('Adrès LTC kopye.'));}else{alert('Tanpri seleksyone epi kopye adrès la.');}}</script>
</body></html>
"""

SIGNALS_HTML = """
<!doctype html><html lang="ht"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Siyal OTC - Option Full Live</title><style>
body{font-family:Arial;background:#fff;color:#111;padding:14px;margin:0;text-align:center}
header{background:#d00;color:white;padding:15px;border-radius:8px}
#clock{font-size:28px;color:#d00;font-weight:bold;margin:6px}
#tz{font-size:13px;color:#666;margin-bottom:8px}
.card{border:2px solid #222;border-radius:9px;padding:15px;margin:12px auto;max-width:390px}
.card.old{opacity:.45;border-color:#aaa}
.buy{color:green;font-size:24px;font-weight:bold}.sell{color:#d00;font-size:24px;font-weight:bold}
.muted{color:#666;font-size:13px}.warning{background:#fff3cd;padding:12px;border-radius:7px}
.count{font-size:20px;font-weight:bold;margin:6px 0}
</style></head><body><header><h2>OPTION FULL LIVE</h2><p>Analiz mache Pocket Option OTC</p></header>
<p>Lè telefòn ou (an tan reyèl):</p><div id="clock">--:--:--</div><div id="tz"></div>
<h3>Siyal yo - analiz chak minit</h3><p class="muted">M1 + tandans M5 | EMA 9/20/50 | RSI 14 | MACD | Bollinger | bouji konfimasyon</p>
<div id="status" class="warning">Ap chèche done reyèl...</div><div id="signals"></div>
<p class="muted">Done yo soti nan OTCharts. Pa gen pousantaj genyen garanti. Verifye siyal la sou grafik ou anvan ou antre. Lè yo montre selon fuzo orè telefòn ou.</p>
<p><a href="/plans" style="color:#d00">Retounen / soti</a></p>
<script>
var offsetMs = 0;          // diferans ant revèy sèvè a ak revèy telefòn nan
var currentSignals = [];
var tzName = (Intl.DateTimeFormat().resolvedOptions().timeZone) || '';
document.getElementById('tz').innerText = tzName ? ('Fuzo orè: ' + tzName) : '';

function fmt(ts){
  return new Date(ts*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'});
}
function nowSec(){ return (Date.now() + offsetMs) / 1000; }

function tick(){
  document.getElementById('clock').innerText = new Date().toLocaleTimeString();
  currentSignals.forEach(function(item){
    var left = Math.ceil(item.s.entry_ts - nowSec());
    var el = item.count, card = item.card;
    if (left > 0){ el.innerText = 'Antre nan ' + left + ' s'; el.style.color = '#d00'; card.classList.remove('old'); }
    else if (left > -30){ el.innerText = 'ANTRE KOUNYE A'; el.style.color = 'green'; card.classList.remove('old'); }
    else { el.innerText = 'Siyal sa a pase'; el.style.color = '#666'; card.classList.add('old'); }
  });
}
setInterval(tick, 1000);

async function loadSignals(){
  try{
    var r = await fetch('/api/signals', {cache:'no-store'});
    if (r.status === 401){ window.location = '/plans'; return; }
    var d = await r.json();
    if (d.server_ts){ offsetMs = d.server_ts*1000 - Date.now(); }
    document.getElementById('status').innerText = d.message || '';
    var box = document.getElementById('signals'); box.innerHTML = '';
    currentSignals = [];
    (d.signals || []).forEach(function(s){
      var div = document.createElement('div'); div.className = 'card';
      var pair = document.createElement('h3'); pair.innerText = s.pair;
      var dir = document.createElement('div'); dir.className = s.direction === 'BUY' ? 'buy' : 'sell';
      dir.innerText = s.direction === 'BUY' ? 'BUY (ANAUT)' : 'SELL (ANBA)';
      var info = document.createElement('p'); info.innerText = 'Nòt: ' + s.score + '/6 | Payout: ' + s.payout + '% | RSI: ' + s.rsi;
      var time = document.createElement('p'); time.innerText = 'Antre: ' + fmt(s.entry_ts) + ' | Bouji sib: ' + fmt(s.target_ts);
      var count = document.createElement('div'); count.className = 'count';
      var note = document.createElement('p'); note.className = 'muted'; note.innerText = s.note;
      div.append(pair, dir, info, time, count, note); box.appendChild(div);
      currentSignals.push({s: s, card: div, count: count});
    });
    tick();
  }catch(e){ document.getElementById('status').innerText = 'Erè koneksyon. Eseye ankò.'; }
}
loadSignals(); setInterval(loadSignals, 15000);
</script></body></html>
"""

ADMIN_LOGIN_HTML = """
<!doctype html><html lang="ht"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin Login</title><style>body{font-family:Arial;background:#f5f5f5;padding:20px}.box{max-width:420px;margin:40px auto;background:white;border:2px solid #d00;padding:22px;border-radius:9px}
input,button{width:100%;box-sizing:border-box;padding:12px;margin:8px 0}button{background:#d00;color:white;border:0;font-weight:bold}.err{color:red}</style></head>
<body><div class="box"><h2>OPTION FULL LIVE - ADMIN</h2>{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post" action="/admin/login"><input type="password" name="admin_code" placeholder="Kòd administratè" required>
<button>ANTRE NAN PANEL ADMIN</button></form><a href="/plans">Retounen</a></div></body></html>
"""

ADMIN_HTML = """
<!doctype html><html lang="ht"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Panel Administratè</title><style>
body{font-family:Arial;background:#f4f4f4;padding:15px;color:#111}.box{max-width:1000px;margin:auto;background:white;padding:18px;border:2px solid #d00;border-radius:9px}
button{background:#d00;color:white;border:0;padding:10px;margin:4px;border-radius:5px;font-weight:bold}
table{border-collapse:collapse;width:100%;margin-top:18px;font-size:12px}td,th{border:1px solid #ccc;padding:7px;text-align:center;word-break:break-word}th{background:#d00;color:white}
.code{background:#e8f7ed;padding:12px;color:green;font-size:20px;font-weight:bold}
.tablewrap{overflow-x:auto}.top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap}
</style></head><body><div class="box"><div class="top"><h2>PANEL ADMINISTRATÈ</h2><form method="post" action="/admin/logout"><button>SOTI NAN ADMIN</button></form></div>
<p>Kreye kòd aksè pou kliyan yo:</p>
<form method="post" action="/admin/generate">
<button name="plan_type" value="7">7 jou - 6 chif</button>
<button name="plan_type" value="15">15 jou - 7 chif</button>
<button name="plan_type" value="30">30 jou - 8 chif</button></form>
{% if new_code %}<div class="code">NOUVO KÒD: {{ new_code }} - {{ plan_days }} jou<br><small>Bay kliyan an kòd sa a sèlman yon fwa.</small></div>{% endif %}
<h3>Lis kòd ak dat ekspirasyon (lè UTC)</h3><div class="tablewrap"><table><tr><th>Kòd</th><th>Jou</th><th>Estati</th><th>Imèl</th><th>Aktive</th><th>Ekspire</th></tr>
{% for c in codes %}<tr><td><b>{{ c[0] }}</b></td><td>{{ c[1] }}</td><td>{{ c[2] }}</td><td>{{ c[3] or '-' }}</td><td>{{ c[4] or '-' }}</td><td>{{ c[5] or '-' }}</td></tr>{% endfor %}
</table></div></div></body></html>
"""


# --------------------------- ROUTES ---------------------------

@app.route("/", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        if not name or "@" not in email:
            return render_template_string(LOGIN_HTML)
        session.clear()
        session.permanent = True
        session["user_name"] = name[:100]
        session["user_email"] = email[:254]
        return redirect(url_for("plans"))
    return render_template_string(LOGIN_HTML)


@app.route("/plans")
def plans():
    if "user_email" not in session:
        return redirect(url_for("login"))
    plans_data = [
        ("PLAN 7 JOU", "59.99", 7, 6),
        ("PLAN 15 JOU", "119.00", 15, 7),
        ("PLAN 1 MWA (30 JOU)", "233.99", 30, 8),
    ]
    return render_template_string(
        PLANS_HTML, plans=plans_data, ltc=LTC_ADDRESS,
        contact=CONTACT_NUMBER, error=request.args.get("error")
    )


@app.route("/verify-code", methods=["POST"])
def verify_code():
    if "user_email" not in session:
        return redirect(url_for("login"))
    if too_many("code:" + client_ip()):
        return redirect(url_for("plans", error="Twòp tantativ. Tann 10 minit epi eseye ankò."))
    entered = (request.form.get("access_code") or "").strip()
    if not entered.isdigit() or len(entered) not in (6, 7, 8):
        return redirect(url_for("plans", error="Kòd la dwe gen 6, 7 oswa 8 chif."))
    conn = db()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT code, days, status, used_by_email, expiration_date "
                    "FROM access_codes WHERE code=%s FOR UPDATE", (entered,)
                )
                row = cur.fetchone()
                if not row:
                    return redirect(url_for("plans", error="Kòd sa a pa egziste."))
                code, days, status, used_email, expiry = row
                email = session["user_email"]
                now = utc_now()
                if status == "unused":
                    expires = now + timedelta(days=int(days))
                    cur.execute("""
                        UPDATE access_codes SET status='active', used_by_email=%s,
                        activation_date=%s, expiration_date=%s WHERE code=%s
                    """, (email, now.strftime(DT_FMT), expires.strftime(DT_FMT), code))
                elif status == "active" and expiry:
                    expires = datetime.strptime(expiry, DT_FMT)
                    if used_email and used_email.lower() != email.lower():
                        return redirect(url_for("plans", error="Kòd sa a deja lye ak yon lòt imèl."))
                    if now > expires:
                        cur.execute("UPDATE access_codes SET status='expired' WHERE code=%s", (code,))
                        return redirect(url_for("plans", error="Kòd aksè sa a ekspire."))
                else:
                    return redirect(url_for("plans", error="Kòd sa a pa aktif oswa li deja ekspire."))
        session["access_code"] = entered
        return redirect(url_for("signals"))
    finally:
        conn.close()


def valid_access():
    code = session.get("access_code")
    email = session.get("user_email")
    if not code or not email:
        return False
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, used_by_email, expiration_date FROM access_codes WHERE code=%s",
                (code,)
            )
            row = cur.fetchone()
        if not row or row[0] != "active" or (row[1] and row[1].lower() != email.lower()) or not row[2]:
            return False
        expiry = datetime.strptime(row[2], DT_FMT)
        if utc_now() > expiry:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE access_codes SET status='expired' WHERE code=%s", (code,))
            session.pop("access_code", None)
            return False
        return True
    finally:
        conn.close()


@app.route("/signals")
def signals():
    if not valid_access():
        return redirect(url_for("plans", error="Tanpri konekte epi verifye kòd aksè ou a."))
    return render_template_string(SIGNALS_HTML)


@app.route("/api/signals")
def api_signals():
    if not valid_access():
        return jsonify({"signals": [], "message": "Aksè ou pa aktif."}), 401
    data = build_signals()
    return jsonify({
        "signals": data.get("signals", []),
        "message": data.get("message", ""),
        "updated": data.get("updated"),
        "server_ts": int(time.time()),
    })


@app.route("/admin", methods=["GET"])
def admin():
    if not session.get("is_admin"):
        return render_template_string(ADMIN_LOGIN_HTML, error=None)
    return admin_page()


@app.route("/admin/login", methods=["POST"])
def admin_login():
    if too_many("admin:" + client_ip(), limit=8):
        return render_template_string(
            ADMIN_LOGIN_HTML, error="Twòp tantativ. Tann 10 minit."
        ), 429
    supplied = request.form.get("admin_code", "")
    if not ADMIN_CODE:
        return render_template_string(
            ADMIN_LOGIN_HTML, error="ADMIN_CODE poko defini nan Render."
        ), 500
    if not hmac.compare_digest(supplied.encode("utf-8"), ADMIN_CODE.encode("utf-8")):
        return render_template_string(ADMIN_LOGIN_HTML, error="Kòd administratè a pa kòrèk.")
    session["is_admin"] = True
    return redirect(url_for("admin"))


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("admin"))


def admin_page(new_code=None, plan_days=None):
    conn = db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT code, days, status, used_by_email, activation_date, expiration_date
                FROM access_codes ORDER BY activation_date DESC NULLS FIRST
            """)
            codes = cur.fetchall()
    finally:
        conn.close()
    return render_template_string(
        ADMIN_HTML, codes=codes, new_code=new_code, plan_days=plan_days
    )


@app.route("/admin/generate", methods=["POST"])
def admin_generate():
    if not session.get("is_admin"):
        return redirect(url_for("admin"))
    try:
        days = int(request.form.get("plan_type", "0"))
    except ValueError:
        return "Plan pa valid.", 400
    lengths = {7: 6, 15: 7, 30: 8}
    if days not in lengths:
        return "Plan pa valid.", 400
    conn = db()
    new_code = None
    try:
        with conn:
            with conn.cursor() as cur:
                for _ in range(30):
                    candidate = make_code(lengths[days])
                    cur.execute(
                        "INSERT INTO access_codes (code, days, status) VALUES (%s,%s,'unused') "
                        "ON CONFLICT (code) DO NOTHING",
                        (candidate, days)
                    )
                    if cur.rowcount == 1:
                        new_code = candidate
                        break
        if not new_code:
            return "Pa kapab jenere yon kòd inik. Eseye ankò.", 500
    finally:
        conn.close()
    return admin_page(new_code, days)


@app.route("/health")
def health():
    return jsonify({
        "app": "Option Full Live",
        "database_configured": bool(DATABASE_URL),
        "otcharts_key_configured": bool(OTCHARTS_API_KEY),
        "admin_code_configured": bool(ADMIN_CODE),
        "server_time_utc": utc_now().strftime(DT_FMT),
    })


# Sou Render itilize Gunicorn: gunicorn app:app
if __name__ == "__main__":
    try:
        init_db()
    except Exception as exc:
        print("init_db echwe:", exc, flush=True)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
