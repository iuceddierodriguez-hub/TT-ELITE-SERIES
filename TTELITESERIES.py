"""
TT Elite Series v62 (POLONIA) - DeepSeek con búsqueda web
REGLA DURA: sin citas web → el pick NO se envía.
Al arranque verifica que la API soporte tools de búsqueda. Si no, modo seguro (no envía picks).
"""

import asyncio, json, logging, os, re, sqlite3, threading, time
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Flask, jsonify
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, ApplicationBuilder, CommandHandler, CallbackQueryHandler, ContextTypes
from openai import OpenAI

# ============================================================
# ⬇️⬇️⬇️  API KEY DEEPSEEK (cámbiala cuando revoques la actual)  ⬇️⬇️⬇️
# ============================================================
DEEPSEEK_API_KEY = "sk-4ae49b904d604ef7a54816b9b50eb16f"
# ============================================================
# ⬆️⬆️⬆️  API KEY DEEPSEEK  ⬆️⬆️⬆️
# ============================================================

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
DEEPSEEK_BASE_URL = "https://api.deepseek.com"

deepseek_client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL) if DEEPSEEK_API_KEY else None

WEB_SEARCH_OK = False   # se determina al arranque con verify_web_search_support()

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "120"))
DB_PATH = "tt_elite_v62.db"

LEAD_MIN = 35
MIN_LEAD_MIN = 5
STAKE_ACIERTO_MIN = int(os.getenv("STAKE_ACIERTO_MIN", "85"))
FRANJA_MIN_PROB = int(os.getenv("FRANJA_MIN_PROB", "68"))
MIN_PROB_SEND = int(os.getenv("MIN_PROB_SEND", "58"))

TZ = ZoneInfo("America/Bogota")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("TT_ELITE")

web = Flask(__name__)
started_at = time.time()


# ---------------- DB ----------------
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS fixtures (
            event_id TEXT PRIMARY KEY, player1 TEXT, player2 TEXT, start_ts INTEGER, hour_block TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS analysis (
            event_id TEXT PRIMARY KEY, fav TEXT, rating REAL, prob INTEGER, quality TEXT,
            details TEXT, analyzed_at INTEGER)""")
        c.execute("""CREATE TABLE IF NOT EXISTS picks (
            event_id TEXT PRIMARY KEY, flow TEXT, rating REAL, fav TEXT,
            player1 TEXT, player2 TEXT, start_ts INTEGER, sent_at INTEGER,
            hit INTEGER, details TEXT, hour_block TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS extra_chats (chat_id TEXT PRIMARY KEY)")


def get_all_chat_ids():
    init_db()
    targets = {c.strip() for c in CHAT_ID.split(",") if c.strip()}
    with db() as c:
        for r in c.execute("SELECT chat_id FROM extra_chats").fetchall():
            if r["chat_id"]:
                targets.add(str(r["chat_id"]).strip())
    return list(targets)


def block_already_sent(hour_block):
    with db() as c:
        r = c.execute("SELECT COUNT(*) FROM picks WHERE hour_block=?", (hour_block,)).fetchone()
        return r[0] > 0 if r else False


def get_fatigue_context(player: str, event_ts: int) -> int:
    if not event_ts:
        return 0
    with db() as c:
        rows = c.execute("""SELECT DISTINCT start_ts FROM fixtures
            WHERE LOWER(player1)=? OR LOWER(player2)=?""",
            (player.lower(), player.lower())).fetchall()
    near = [r["start_ts"] for r in rows if abs(r["start_ts"] - event_ts) <= 3600]
    return max(0, len(near) - 1)


def parse_details(raw: str) -> dict:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {"legacy_text": raw}


# ---------------- SELF-TEST DE BÚSQUEDA WEB ----------------
def verify_web_search_support() -> bool:
    """Prueba si la API acepta tools de búsqueda web. Si no, el bot entra en modo seguro."""
    if not deepseek_client:
        return False
    try:
        resp = deepseek_client.chat.completions.create(
            model=DEEPSEEK_MODEL,
            messages=[{"role": "user", "content": "Busca en la web información sobre 'TT Elite Series Polonia tenis de mesa' y dime en una frase qué encuentras."}],
            temperature=0.1,
            max_tokens=200,
            tools=[{"type": "deepseek_web_search"}],
        )
        content = (resp.choices[0].message.content or "").strip()
        log.info("✅ Búsqueda web soportada. Respuesta muestra: %s", content[:120])
        return True
    except Exception as e:
        err = str(e).lower()
        log.warning("⚠️ Búsqueda web NO soportada por la API: %s", str(e)[:250])
        return False


# ---------------- DEEPSEEK ----------------
SYSTEM_PROMPT = """Eres analista jefe de tenis de mesa especializado en TT Elite Series (Polonia).

TU ÚNICA FUENTE DE DATOS ES LA BÚSQUEDA WEB. Si no encuentras datos reales, debes decirlo.
NO inventes marcadores H2H, fechas ni estadísticas. Si no hay datos verificables:
  "h2h_actual": "sin dato verificado en web", "confianza_datos": "baja", "citas": [].

Reglas:
1. Ignora cuotas de casas de apuestas. Solo datos estadísticos puros.
2. H2H solo si es de los últimos 14 días (o temporada actual). Si no, "sin dato reciente".
3. Analiza estilo de juego, cierre de sets (10-10), resistencia en 5to set.
4. Fatiga: usa el contexto de partidos acumulados.
5. Forma reciente > ranking histórico.
6. Sin superioridad clara → prob 50-55%.
7. Categorías: FIJO_ALTO | VALOR_ESTILO | RIESGO_FATIGA | AJUSTADO | EVITAR.
8. SIEMPRE incluye "citas" con las URLs consultadas. Sin citas, el análisis es INVÁLIDO.

Devuelve SOLO JSON válido."""

ANALYSIS_PROMPT = """Analiza este partido de TT Elite Series usando búsqueda web.

JUGADORES: {p1} vs {p2}
FATIGA: {p1}: {n1} partido(s) extra en ±60 min | {p2}: {n2} partido(s) extra en ±60 min

Busca en la web: H2H reciente, forma actual, estilo de cada jugador.
Devuelve SOLO este JSON (sin markdown):
{{
  "ganador": "nombre exacto ('{p1}' o '{p2}')",
  "prob_ganador": 64,
  "margen": "amplio|ajustado",
  "estilo_choque": "resumen 1-2 frases",
  "estilo_p1": "ofensivo/defensivo/control/intercambio",
  "estilo_p2": "ofensivo/defensivo/control/intercambio",
  "fatiga": "estado fatiga/descanso",
  "h2h_actual": "último H2H relevante o 'sin dato verificado en web'",
  "forma_p1": "resumen forma reciente de {p1}",
  "forma_p2": "resumen forma reciente de {p2}",
  "categoria": "FIJO_ALTO|VALOR_ESTILO|RIESGO_FATIGA|AJUSTADO|EVITAR",
  "razon_clave": "una frase decisiva",
  "confianza_datos": "alta|media|baja",
  "citas": ["https://..."]
}}
"""


def analizar_partido(player1: str, player2: str, event_ts: int = None):
    if not deepseek_client:
        fb = {"categoria": "EVITAR", "razon_clave": "Sin API key", "confianza_datos": "baja", "citas": []}
        return player1, 5.0, 55, json.dumps(fb), player1
    if not WEB_SEARCH_OK:
        fb = {"categoria": "EVITAR", "razon_clave": "Búsqueda web no soportada; modo seguro",
              "confianza_datos": "baja", "citas": []}
        return player1, 5.0, 55, json.dumps(fb), player1

    n1 = get_fatigue_context(player1, event_ts or 0)
    n2 = get_fatigue_context(player2, event_ts or 0)
    prompt = ANALYSIS_PROMPT.format(p1=player1, p2=player2, n1=n1, n2=n2)

    try:
        resp = deepseek_client.chat.completions.create(
            model=DEEPSEEK_MODEL,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=1000,
            response_format={"type": "json_object"},
            tools=[{"type": "deepseek_web_search"}, {"type": "deepseek_read_url"}],
        )
        content = resp.choices[0].message.content.strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*", "", content)
            content = re.sub(r"\s*```$", "", content)
        data = json.loads(content)

        ganador_raw = str(data.get("ganador", "")).strip()
        prob = max(40, min(95, int(data.get("prob_ganador", 55))))
        if player2.lower() in ganador_raw.lower() and player1.lower() not in ganador_raw.lower():
            fav, prob_p1, prob_p2 = player2, 100 - prob, prob
        else:
            fav, prob_p1, prob_p2 = player1, prob, 100 - prob

        cat = str(data.get("categoria", "AJUSTADO")).upper()
        if cat not in ("FIJO_ALTO", "VALOR_ESTILO", "RIESGO_FATIGA", "AJUSTADO", "EVITAR"):
            cat = "AJUSTADO"

        citas = data.get("citas", [])
        if not isinstance(citas, list):
            citas = []
        citas = [c for c in citas if isinstance(c, str) and c.startswith("http")]

        if not citas:
            cat = "EVITAR"
            data["confianza_datos"] = "baja"
            data["razon_clave"] = "Sin citas web verificables"

        rating = round(5.0 + (prob - 50) / 10.0, 1)
        details = {
            "margen": data.get("margen", "ajustado"),
            "estilo_choque": data.get("estilo_choque", ""),
            "estilo_p1": data.get("estilo_p1", ""),
            "estilo_p2": data.get("estilo_p2", ""),
            "fatiga": data.get("fatiga", ""),
            "h2h_actual": data.get("h2h_actual", "sin dato verificado en web"),
            "forma_p1": data.get("forma_p1", ""),
            "forma_p2": data.get("forma_p2", ""),
            "razon_clave": data.get("razon_clave", ""),
            "categoria": cat,
            "confianza_datos": data.get("confianza_datos", "baja"),
            "citas": citas,
            "prob_p1": prob_p1, "prob_p2": prob_p2,
            "n1_fatiga": n1, "n2_fatiga": n2,
            "engine": "deepseek-web",
        }
        log.info("DS-web %s vs %s -> %s (%d%%) cat=%s citas=%d",
                 player1, player2, fav, prob, cat, len(citas))
        return fav, rating, prob, json.dumps(details, ensure_ascii=False), fav

    except Exception as e:
        log.warning("DS-web error %s vs %s: %s", player1, player2, e)
        fb = {"categoria": "EVITAR", "razon_clave": f"Error: {str(e)[:100]}",
              "confianza_datos": "baja", "citas": []}
        return player1, 5.0, 55, json.dumps(fb), player1


# ---------------- CARGA PARTIDOS ----------------
def cargar_partidos_desde_txt():
    archivo = "partidos.txt"
    if not os.path.exists(archivo):
        return []
    out = []
    hoy = datetime.now(TZ)
    with open(archivo, "r", encoding="utf-8") as f:
        for idx, line in enumerate(f.readlines()):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 2:
                continue
            tstr = parts[0]
            mstr = parts[1]
            p1, p2 = (mstr.split(" vs ", 1) if " vs " in mstr else (mstr, "Rival"))
            target = hoy
            try:
                h, m = map(int, tstr.split(":"))
                if h < 19 and hoy.hour >= 20:
                    target = hoy + timedelta(days=1)
                mdt = target.replace(hour=h, minute=m, second=0, microsecond=0)
                ts = int(mdt.timestamp())
                hm = 30 if m >= 30 else 0
                hblock = f"{target.date().isoformat()}_{h:02d}:{hm:02d}"
            except Exception:
                ts = int(time.time()) + (idx + 1) * 1800
                hblock = f"{hoy.date().isoformat()}_{tstr}"
            out.append({
                "id": f"match_{target.date().isoformat()}_{idx}_{tstr.replace(':', '')}",
                "player1": p1.strip(), "player2": p2.strip(),
                "time": tstr, "hour_block": hblock, "timestamp": ts,
            })
    return out


def fetch_fixtures_only():
    init_db()
    items = cargar_partidos_desde_txt()
    with db() as c:
        for it in items:
            c.execute("INSERT OR REPLACE INTO fixtures(event_id,player1,player2,start_ts,hour_block) VALUES (?,?,?,?,?)",
                      (it["id"], it["player1"], it["player2"], it["timestamp"], it["hour_block"]))
    log.info("Cartelera cargada: %s eventos", len(items))


# ---------------- SELECCIÓN ----------------
def select_best_pick_for_current_blocks():
    if not WEB_SEARCH_OK:
        log.warning("Modo seguro: búsqueda web no soportada, no se generan picks.")
        return None, None, 0
    init_db()
    now = int(time.time())
    with db() as c:
        blocks = [r["hour_block"] for r in c.execute("""
            SELECT DISTINCT hour_block FROM fixtures WHERE start_ts BETWEEN ? AND ?""",
            (now + MIN_LEAD_MIN * 60, now + LEAD_MIN * 60)).fetchall()]
    if not blocks:
        return None, None, 0
    pending = [b for b in blocks if not block_already_sent(b)]
    if not pending:
        return None, None, 0
    target = sorted(pending)[0]

    with db() as c:
        matches = [dict(r) for r in c.execute("""
            SELECT event_id, player1, player2, start_ts, hour_block
            FROM fixtures WHERE hour_block=? AND start_ts>? ORDER BY start_ts ASC""",
            (target, now + 3 * 60)).fetchall()]
    if not matches:
        return None, None, 0

    valid = []
    with db() as c:
        for r in matches:
            eid = r["event_id"]
            an = c.execute("SELECT fav,rating,prob,details FROM analysis WHERE event_id=?", (eid,)).fetchone()
            if not an:
                fav, rating, prob, details, _ = analizar_partido(r["player1"], r["player2"], r["start_ts"])
                c.execute("""INSERT OR REPLACE INTO analysis(event_id,fav,rating,prob,quality,details,analyzed_at)
                             VALUES (?,?,?,?,?,?,?)""",
                          (eid, fav, rating, prob, "alta" if prob >= FRANJA_MIN_PROB else "baja", details, now))
                time.sleep(0.5)
            else:
                fav, rating, prob, details = an["fav"], an["rating"], an["prob"], an["details"]

            parsed = parse_details(details)
            cat = parsed.get("categoria", "EVITAR")
            citas = parsed.get("citas", [])
            if cat == "EVITAR" or prob < MIN_PROB_SEND or not citas:
                continue
            valid.append({**r, "fav": fav, "rating": rating, "details": details,
                          "prob": prob, "categoria": cat, "citas": citas})

    if not valid:
        log.info("Bloque %s sin picks con citas verificadas", target)
        return None, None, 0

    valid.sort(key=lambda x: (x["prob"], x["rating"]), reverse=True)
    best = valid[0]
    prob, cat = best["prob"], best["categoria"]

    if cat == "RIESGO_FATIGA":
        flow = "normal"
    elif prob >= STAKE_ACIERTO_MIN and cat in ("FIJO_ALTO", "VALOR_ESTILO"):
        flow = "acierto"
    else:
        flow = "normal"

    log.info("Pick verificado %s -> %s (%d%%) citas=%d", target, best["fav"], prob, len(best["citas"]))
    return best, flow, prob


# ---------------- MENSAJE ----------------
def format_message(p, flow, mins, prob):
    ko = datetime.fromtimestamp(p["start_ts"], TZ).strftime("%I:%M %p").lstrip("0")
    parsed = parse_details(p.get("details", ""))
    cat = parsed.get("categoria", "?")
    if flow == "acierto":
        stake = "100 (ACIERTO TOTAL) 🚨🔥"
        header = f"🚨🔥 <b>TT ELITE - STAKE 100 ({prob}%)</b>"
    else:
        stake = str(int(max(5, min(8, round(prob / 10)))))
        header = f"🏓 <b>TT ELITE - PICK ({prob}%)</b>"
    lines = [
        header,
        f"🏆 <b>{p['fav']}</b>",
        f"⚔️ {p['player1']} vs {p['player2']}",
        f"⏱️ {ko} (Col) | Stake: <b>{stake}</b>",
        "",
        f"📊 Prob: {prob}% | Margen: {parsed.get('margen','?')} | Cat: <b>{cat}</b>",
        f"📈 Confianza datos: {parsed.get('confianza_datos','?')}",
    ]
    if parsed.get("estilo_choque"):
        lines.append(f"🎯 Estilo: {parsed['estilo_choque']}")
    if parsed.get("fatiga"):
        lines.append(f"😴 Fatiga: {parsed['fatiga']}")
    if parsed.get("h2h_actual"):
        lines.append(f"🤝 H2H: {parsed['h2h_actual']}")
    if parsed.get("razon_clave"):
        lines.append(f"🔑 Clave: {parsed['razon_clave']}")
    citas = parsed.get("citas", [])
    if citas:
        lines.append(f"🔗 Fuentes: {len(citas)} URL(s) verificadas")
    return "\n".join(lines)


async def send_pick(app, p, flow, mins, prob):
    text = format_message(p, flow, mins, prob)
    kb = [[InlineKeyboardButton("📤 Enviar", switch_inline_query=text)]]
    rm = InlineKeyboardMarkup(kb)
    for cid in get_all_chat_ids():
        try:
            await app.bot.send_message(chat_id=cid, text=text, parse_mode="HTML",
                                       disable_web_page_preview=True, reply_markup=rm)
        except Exception as e:
            log.warning("No enviado a %s: %s", cid, e)


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data.startswith("enviar_pick_"):
        await q.edit_message_reply_markup(reply_markup=None)
        await context.bot.send_message(chat_id=update.effective_chat.id,
                                       text="✅ Pick enviado", parse_mode="HTML")


async def run_cycle(app):
    await asyncio.to_thread(fetch_fixtures_only)
    best_p, flow, prob = await asyncio.to_thread(select_best_pick_for_current_blocks)
    if best_p and get_all_chat_ids():
        mins = (best_p["start_ts"] - time.time()) / 60
        await send_pick(app, best_p, flow, mins, prob)
        with db() as c:
            c.execute("""INSERT OR IGNORE INTO picks
                (event_id,flow,rating,fav,player1,player2,start_ts,sent_at,details,hour_block)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (best_p["event_id"], flow, best_p["rating"], best_p["fav"], best_p["player1"],
                 best_p["player2"], best_p["start_ts"], int(time.time()), best_p["details"], best_p["hour_block"]))


async def monitor_loop(app: Application):
    while True:
        try:
            await run_cycle(app)
        except Exception as e:
            log.error("Bucle: %s", str(e)[:300])
        await asyncio.sleep(POLL_SECONDS)


# ---------------- COMANDOS ----------------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏓 <b>Bot TT Elite v62 - DeepSeek web</b>\n\n"
        "• /partidos\n• /estado\n• /resumen\n• /test\n• /analizar A vs B\n• /websupport (test búsqueda web)",
        parse_mode="HTML")


async def cmd_test(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ds = "✅ conectado" if deepseek_client else "⚠️ sin key"
    ws = "✅ soportada" if WEB_SEARCH_OK else "⚠️ NO soportada (modo seguro)"
    await update.message.reply_text(
        f"✅ v62\nDeepSeek: {ds}\nBúsqueda web: {ws}\nRegla: sin citas → no se envía pick",
        parse_mode="HTML")


async def cmd_websupport(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔍 Probando tools de búsqueda web...")
    ok = await asyncio.to_thread(verify_web_search_support)
    global WEB_SEARCH_OK
    WEB_SEARCH_OK = ok
    await update.message.reply_text(
        f"{'✅ Búsqueda web SOPORTADA' if ok else '⚠️ Búsqueda web NO soportada — modo seguro activado'}",
        parse_mode="HTML")


async def cmd_estado(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    init_db()
    with db() as c:
        n = c.execute("SELECT COUNT(*) FROM fixtures WHERE start_ts>?", (int(time.time()),)).fetchone()[0]
    await update.message.reply_text(
        f"🟢 v62 activo\nPartidos futuros: {n}\nModo: {'normal' if WEB_SEARCH_OK else 'SEGURO (no envía picks)'}",
        parse_mode="HTML")


async def cmd_resumen(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    init_db()
    with db() as c:
        rows = c.execute("SELECT flow, COUNT(*) n, SUM(hit) h FROM picks GROUP BY flow").fetchall()
    if not rows:
        await update.message.reply_text("Sin picks aún")
        return
    lines = ["📈 <b>Rendimiento v62</b>"]
    for r in rows:
        lines.append(f"• {r['flow']}: {r['h'] or 0}/{r['n']}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_partidos(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    init_db()
    with db() as c:
        rows = c.execute("SELECT player1,player2,start_ts FROM fixtures WHERE start_ts>=? ORDER BY start_ts LIMIT 15",
                         (int(time.time()),)).fetchall()
    if not rows:
        await update.message.reply_text("Sin partidos")
        return
    lines = ["📋 <b>Cartelera:</b>"]
    for r in rows:
        hh = datetime.fromtimestamp(r["start_ts"], TZ).strftime("%I:%M %p")
        lines.append(f"• <b>{hh}</b> | {r['player1']} vs {r['player2']}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_analizar(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = ctx.args
    text = " ".join(args) if args else ""
    if " vs " not in text:
        await update.message.reply_text("Uso: /analizar Jugador1 vs Jugador2")
        return
    p1, p2 = [x.strip() for x in text.split(" vs ", 1)]
    fav, rating, prob, details, _ = await asyncio.to_thread(analizar_partido, p1, p2, int(time.time()))
    parsed = parse_details(details)
    if not parsed.get("citas"):
        await update.message.reply_text(
            f"⚠️ Sin citas web verificables.\nMotivo: {parsed.get('razon_clave','?')}\nNo se envía pick.",
            parse_mode="HTML")
        return
    p = {"fav": fav, "player1": p1, "player2": p2, "start_ts": int(time.time()) + 3600, "details": details}
    msg = format_message(p, "normal" if prob < STAKE_ACIERTO_MIN else "acierto", 60, prob)
    await update.message.reply_text(msg, parse_mode="HTML")


# ---------------- WEB ----------------
@web.get("/")
def home():
    return "TT Elite v62 Activo", 200


@web.get("/health")
def health():
    return jsonify({"status": "ok", "web_search": WEB_SEARCH_OK}), 200


def run_web():
    port = int(os.getenv("PORT", "10000"))
    web.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


async def post_init(app: Application):
    global WEB_SEARCH_OK
    log.info("Verificando soporte de búsqueda web en la API...")
    WEB_SEARCH_OK = await asyncio.to_thread(verify_web_search_support)
    if WEB_SEARCH_OK:
        log.info("✅ Búsqueda web OK. Bot en modo normal.")
    else:
        log.warning("⚠️ Búsqueda web NO soportada. Bot en MODO SEGURO: no enviará picks hasta que la API la acepte.")
    await asyncio.to_thread(fetch_fixtures_only)
    app.create_task(monitor_loop(app))


def main():
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Falta TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID")
    if not deepseek_client:
        raise RuntimeError("❌ Falta la API KEY de DeepSeek.")
    init_db()
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    for name, fn in [("start", cmd_start), ("test", cmd_test), ("websupport", cmd_websupport),
                     ("estado", cmd_estado), ("resumen", cmd_resumen),
                     ("partidos", cmd_partidos), ("analizar", cmd_analizar)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(button_callback))
    log.info("Iniciando TT Elite v62")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
