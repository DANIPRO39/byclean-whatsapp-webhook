#!/usr/bin/env python3
"""Byclean WhatsApp automation backend (WhatsApp Cloud API webhook).

Pure Python 3 standard library — no external dependencies.

Endpoints:
  GET  /webhook   Meta webhook verification (hub.mode / hub.verify_token / hub.challenge)
  POST /webhook   Incoming WhatsApp messages from Meta
  GET  /health    Liveness check
  GET  /privacy   Privacy policy (public page — Meta requires this URL
                  to publish the app)
  GET  /inbox     Owner's inbox (Daniel only): incoming/outgoing messages
                  and bookings, newest first. Requires ?key=<INBOX_KEY>;
                  returns 403 unless INBOX_KEY is set and matches.
  POST /send      Send a message to a customer (used by the follow-up cron
                  to nudge clients who got the greeting but never replied).
                  Requires ?key=<INBOX_KEY> and JSON {"to": phone,
                  "text": message}. Same key as /inbox; 403 without it.
  GET  /_debug/outbox   (DRY_RUN=1 only) messages the server would have sent

Conversation flow (see ../files/fluxo-atendimento-whatsapp.md):
  service -> size/type -> price -> day/time -> address -> confirmation
  The bot answers and takes bookings 24/7. The cleaning service runs
  Monday-Saturday 08:00-18:00 America/Recife, hourly slots, last
  start 17:00. No service on Sunday.
  Service durations (Daniel, 2026-12-06): sofa 1 hour, mattress
  40 minutes, chairs/armchairs 60 minutes. Drying time is always
  3-4 hours and must be stated whenever a price/quote is sent.
  Prices (BRL): sofa 2 seats R$150, sofa 3 seats R$200, sofa 5 seats
  R$250 (fixed or reclining), reclining sofa 2 seats R$160,
  reclining sofa 3 seats R$200, double mattress R$180, single
  mattress R$100, dining chairs R$20 each. Armchairs (poltronas) price UNKNOWN — never invented;
  the customer is told to wait for confirmation and the booking is
  recorded as PENDING_PRICE.

Calendar: when CALENDAR_ENABLED=1 (default) the server checks the
primary Google Calendar (via `hatch_gws_cli calendar freebusy query`)
for the requested 1-hour slot and, on confirmation, creates the event
(via `hatch_gws_cli calendar +insert`). If the calendar check fails,
the booking is recorded as PENDING_CALENDAR and the customer is told
the slot will be confirmed shortly. Nothing is ever sent to a real
customer while DRY_RUN=1 or WHATSAPP_TOKEN is unset — replies are
recorded in the outbox instead.

Env vars (see .env.example — never commit real tokens):
  VERIFY_TOKEN      token you set in Meta > API Setup > webhook (required)
  WHATSAPP_TOKEN    permanent system-user token (required to send for real)
  PHONE_NUMBER_ID   e.g. 1549699304885003 (test number)
  WABA_ID           e.g. 1759861429480256
  APP_SECRET        optional; if set, X-Hub-Signature-256 is verified
  PORT              default 8080 (Render sets PORT at runtime — do not hardcode)
  HOST              default 127.0.0.1; set HOST=0.0.0.0 on Render/hosted deploys
  STATE_FILE        default <this dir>/state.json
  SEEN_FILE         default <this dir>/seen.json (message ids already processed)
  BOOKINGS_FILE     default <this dir>/bookings.jsonl
  OUTBOX_FILE       default <this dir>/outbox.jsonl
  INBOX_FILE        default <this dir>/inbox.jsonl (last ~500 messages)
  INBOX_KEY         secret key for GET /inbox (?key=...); unset = page
                    always returns 403 (never open by default)
  CALENDAR_ENABLED  1 (default) or 0
  DRY_RUN           1 = never call Graph API / never create calendar events
  TZ                default America/Recife
"""

import hashlib
import hmac
import html
import json
import os
import re
import subprocess
import sys
import threading
import unicodedata
from datetime import date, datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo(os.environ.get("TZ", "America/Recife"))
GRAPH_VERSION = "v21.0"

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")
WABA_ID = os.environ.get("WABA_ID", "")
APP_SECRET = os.environ.get("APP_SECRET", "")
CALENDAR_ENABLED = os.environ.get("CALENDAR_ENABLED", "1") == "1"
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(BASE_DIR, "state.json"))
BOOKINGS_FILE = os.environ.get("BOOKINGS_FILE", os.path.join(BASE_DIR, "bookings.jsonl"))
OUTBOX_FILE = os.environ.get("OUTBOX_FILE", os.path.join(BASE_DIR, "outbox.jsonl"))
INBOX_FILE = os.environ.get("INBOX_FILE", os.path.join(BASE_DIR, "inbox.jsonl"))
INBOX_KEY = os.environ.get("INBOX_KEY", "")
_INBOX_MAX = 500
SEEN_FILE = os.environ.get("SEEN_FILE", os.path.join(BASE_DIR, "seen.json"))
GWS_CLI = "/opt/hatch/bin/hatch_gws_cli"

# ---------------------------------------------------------------- prices/flow
PRICES = {
    ("sofa", "fixo", 2): 150,
    ("sofa", "fixo", 3): 200,
    ("sofa", "fixo", 5): 250,
    ("sofa", "reclinavel", 2): 160,
    ("sofa", "reclinavel", 3): 200,
    ("sofa", "reclinavel", 5): 250,
    ("colchao", "casal", None): 180,
    ("colchao", "solteiro", None): 100,
    # Dining chairs are priced per unit (R$ 20 each), not in this table.
    # Armchairs (poltronas): price UNKNOWN — never invented.
}
CHAIR_PRICE_EACH = 20

GREETING = ("Olá! Aqui é da By Clean 🧼 O que você precisa higienizar, "
            "sofá ou colchão?")
# Daniel, 2026-12-06: the greeting must NOT mention the service hours
# ("Atendemos de segunda a sábado, das 8h às 18h") — only what the
# client needs cleaned. Hours/days are given only at the scheduling
# step (ASK_DAY_TIME), when the client is about to book.
# No out-of-hours auto-reply anymore: the bot answers and takes bookings
# 24/7 (Daniel, 2026-12-05). Only the service itself is limited to
# Monday-Saturday 08:00-18:00 — Sundays are refused in the day/time step.

# Service durations in minutes (Daniel, 2026-12-06). Booking slots stay
# hourly (last start 17:00) — the duration is what the cleaning itself
# takes. The drying time is always ~3-4 hours and must be stated
# whenever a price/quote is sent to the client.
DURATIONS_MINUTES = {
    "sofa": 60,
    "colchao": 40,
    "cadeira": 60,
}
DURATIONS_PT = {
    "sofa": "1 hora",
    "colchao": "40 minutos",
    "cadeira": "60 minutos",
}
DRYING_TIME = "o tempo de secagem é de 3 a 4 horas"


def duration_sentence(service):
    """Duration + drying time for a quote, e.g.
    'A higienização leva 1 hora e o tempo de secagem é de 3 a 4 horas.'
    Unknown service -> drying time only (never invent a duration)."""
    label = DURATIONS_PT.get(service)
    if label:
        return f"A higienização leva {label} e {DRYING_TIME}."
    return f"{DRYING_TIME.capitalize()}."


ASK_SOFA = ("Seu sofá é fixo ou reclinável? E de quantos lugares — "
            "2, 3 ou 5?")
ASK_MATTRESS = "É colchão de casal ou de solteiro?"
ASK_CHAIRS_COUNT = "Quantas cadeiras de mesa são? Cada uma fica R$ 20."
ASK_DAY_TIME = (
    "Qual dia e horário você prefere? Atendemos de segunda a sábado, "
    "das 8h às 18h."
)
SUNDAY_REFUSAL = (
    "No domingo não atendemos — nosso serviço é de segunda a sábado, "
    "das 8h às 18h. Pode escolher outro dia?"
)
ASK_ADDRESS = "Qual o endereço do atendimento?"
# Armchairs (poltronas): price UNKNOWN — never invented; booking is
# recorded as PENDING_PRICE for Daniel to confirm.
POLTRONA_WAIT = (
    "A higienização de poltronas leva 60 minutos e o tempo de secagem é "
    "de 3 a 4 horas. O preço está a confirmar — vou deixar seu "
    "agendamento registrado e te confirmo o valor assim que possível. "
    "Pode me dizer qual dia e horário você prefere?"
)
CANCELLED = "Sem problemas! Se precisar higienizar seu sofá ou colchão, é só chamar aqui. Obrigado por falar com a By Clean!"

# ---------------------------------------------------------------- privacy
# Public privacy policy, served at GET /privacy. Meta requires a
# Privacy Policy URL to publish the app. Plain and honest: no address,
# CNPJ or company registration is claimed here, because none was
# provided — only the contact channels the business actually uses.
PRIVACY_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Política de Privacidade — By Clean</title>
</head>
<body>
<h1>Política de Privacidade — By Clean</h1>
<p><strong>Última atualização:</strong> 05/12/2026</p>
<p>A By Clean é uma empresa de higienização de estofados (sofás e
colchões). Atendemos pelo WhatsApp <strong>(81) 98117-2759</strong>,
pelo Instagram <strong>@bycleanoficial</strong> e pelo e-mail
<strong>daniforte1385@gmail.com</strong>.</p>
<h2>Quais dados coletamos</h2>
<p>Quando você fala com a gente pelo WhatsApp, coletamos apenas o que
você mesmo informa para o atendimento: seu nome e número de telefone,
o endereço do atendimento e o serviço, dia e horário escolhidos.</p>
<h2>Para que usamos esses dados</h2>
<p>Usamos esses dados somente para responder você, agendar e realizar
o serviço de higienização contratado. Não usamos seus dados para
nenhuma outra finalidade.</p>
<h2>Com quem compartilhamos</h2>
<p>Não vendemos nem compartilhamos seus dados com terceiros, exceto
com a Meta / WhatsApp, que é a plataforma usada para entregar as
mensagens do atendimento.</p>
<h2>Seus direitos</h2>
<p>Você pode pedir a exclusão dos seus dados a qualquer momento,
chamando a gente no WhatsApp <strong>(81) 98117-2759</strong> ou
escrevendo para <strong>daniforte1385@gmail.com</strong>.</p>
<h2>Contato</h2>
<p>Dúvidas sobre esta política: WhatsApp (81) 98117-2759 ou
daniforte1385@gmail.com.</p>
</body>
</html>
"""

WEEKDAYS_PT = {
    "segunda": 0, "segunda-feira": 0, "terca": 1, "terça": 1,
    "terca-feira": 1, "terça-feira": 1, "quarta": 2, "quarta-feira": 2,
    "quinta": 3, "quinta-feira": 3, "sexta": 4, "sexta-feira": 4,
    "sabado": 5, "sábado": 5, "domingo": 6,
}


def norm(text):
    """Lowercase, strip accents — for matching only, never for display."""
    text = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(c for c in text if not unicodedata.combining(c)).strip()


def money(value):
    return f"R$ {value}"


def _log(msg):
    """One timestamped log line to stdout (Render captures stdout, so
    this is what you grep in the Render dashboard after a real send).
    Never pass message bodies or tokens here."""
    print(f"{datetime.now(TZ).isoformat()} {msg}", flush=True)


# ---------------------------------------------------------------- state store
_lock = threading.RLock()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ------------------------------------------------------- idempotency (dedupe)
# Meta retries a webhook POST when it gets no 200 back. A retry carries
# the identical payload, so we dedupe on (message id, sender, text):
# identical retries are skipped, while two different messages that
# happen to share an id are still processed. The set is persisted so a
# restart cannot re-process a message it already answered.
_seen = None
_SEEN_MAX = 2000


def _load_seen():
    global _seen
    if _seen is not None:
        return _seen
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            _seen = set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        _seen = set()
    return _seen


def _save_seen():
    tmp = SEEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(_load_seen())[-_SEEN_MAX:], f, ensure_ascii=False)
    os.replace(tmp, SEEN_FILE)


def already_seen(msg_id, phone, text):
    """True if this exact message was already processed. Call under _lock."""
    if not msg_id:
        return False
    key = f"{msg_id}|{phone}|{text}"
    seen = _load_seen()
    if key in seen:
        return True
    seen.add(key)
    if len(seen) > _SEEN_MAX:
        # keep the most recent ids; order is insertion order of the set
        # only approximately, so trim by rewriting the newest slice
        _seen = set(list(seen)[-_SEEN_MAX:])
    _save_seen()
    return False


def record_booking(booking):
    booking = dict(booking)
    booking["recorded_at"] = datetime.now(TZ).isoformat()
    with _lock:
        with open(BOOKINGS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(booking, ensure_ascii=False) + "\n")
    return booking


def record_outbox(to, text):
    entry = {"to": to, "text": text, "at": datetime.now(TZ).isoformat()}
    with _lock:
        with open(OUTBOX_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def record_inbox(direction, phone, text, name=None):
    """Append one message to the owner's inbox log (inbox.jsonl).

    direction: "in" (client -> Byclean) or "out" (Byclean -> client).
    This file is the ONLY place message bodies are stored — stdout
    logs never contain them. Kept to the last _INBOX_MAX entries.
    Call under _lock (send_whatsapp / webhook handler both hold it
    only for the state, so take it here)."""
    entry = {"at": datetime.now(TZ).isoformat(), "dir": direction,
             "phone": phone, "name": name, "text": text}
    with _lock:
        lines = []
        try:
            with open(INBOX_FILE, encoding="utf-8") as f:
                lines = [l for l in f if l.strip()]
        except FileNotFoundError:
            pass
        lines = lines[-(_INBOX_MAX - 1):]
        lines.append(json.dumps(entry, ensure_ascii=False) + "\n")
        tmp = INBOX_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
        os.replace(tmp, INBOX_FILE)
    return entry


def load_inbox():
    try:
        with open(INBOX_FILE, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def load_bookings():
    try:
        with open(BOOKINGS_FILE, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def render_inbox():
    """HTML inbox page for Daniel: messages + bookings, newest first.
    All user-supplied text is escaped. No external assets."""
    msgs = load_inbox()[::-1]
    bookings = load_bookings()[::-1]
    rows = []
    for m in msgs:
        when = m.get("at", "")[:16].replace("T", " ")
        who = "Cliente" if m.get("dir") == "in" else "By Clean"
        name = m.get("name")
        who_txt = f"{who} ({html.escape(name)})" if name and m.get("dir") == "in" else who
        rows.append(
            f'<div class="msg {html.escape(m.get("dir", ""))}">'
            f'<div class="meta">{html.escape(who_txt)} · '
            f'{html.escape(m.get("phone", ""))} · {html.escape(when)}</div>'
            f'<div class="text">{html.escape(m.get("text", ""))}</div></div>')
    msg_html = "\n".join(rows) or "<p>Nenhuma mensagem ainda.</p>"
    brows = []
    for b in bookings:
        price = money(b["price"]) if b.get("price") else "preço a confirmar"
        dur = (f" · {b['duration_minutes']} min" if b.get("duration_minutes")
               else "")
        brows.append(
            f'<div class="booking"><b>{html.escape(b.get("service_label", ""))}</b> — '
            f'{html.escape(price)}{html.escape(dur)}<br>'
            f'{html.escape(str(b.get("date", "")))} às '
            f'{html.escape(str(b.get("hour", "")))}:00<br>'
            f'{html.escape(b.get("address", ""))}<br>'
            f'Cliente: {html.escape(b.get("customer_phone", ""))} · '
            f'{html.escape(b.get("status", ""))}</div>')
    book_html = "\n".join(brows) or "<p>Nenhum agendamento ainda.</p>"
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Caixa de entrada — By Clean</title>
<style>
body{{font-family:sans-serif;max-width:640px;margin:0 auto;padding:12px}}
.msg{{border:1px solid #ccc;border-radius:8px;padding:8px;margin:8px 0}}
.msg.out{{background:#e8f5e9}}
.msg.in{{background:#fff}}
.meta{{font-size:12px;color:#555;margin-bottom:4px}}
.text{{white-space:pre-wrap;word-break:break-word}}
.booking{{border:1px solid #ccc;border-radius:8px;padding:8px;margin:8px 0;background:#fff8e1}}
</style>
</head>
<body>
<h1>Caixa de entrada — By Clean</h1>
<h2>Agendamentos</h2>
{book_html}
<h2>Mensagens</h2>
{msg_html}
</body>
</html>
"""


# ---------------------------------------------------------------- calendar
def _run_gws(args, timeout=20):
    try:
        out = subprocess.run(
            [GWS_CLI, "calendar"] + args,
            capture_output=True, text=True, timeout=timeout,
        )
        if out.returncode != 0:
            print(f"[calendar] gws failed ({out.returncode}): {out.stderr[:300]}",
                  file=sys.stderr, flush=True)
            return None
        return json.loads(out.stdout)
    except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        print(f"[calendar] unavailable: {e}", file=sys.stderr, flush=True)
        return None


def check_slot_free(day, hour):
    """True if the 1h slot is free, False if busy, None if unknown."""
    if not CALENDAR_ENABLED:
        return None
    start = datetime.combine(day, time(hour, 0), tzinfo=TZ)
    end = start + timedelta(hours=1)
    res = _run_gws(["freebusy", "query", "--json", json.dumps({
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "items": [{"id": "primary"}],
    })])
    if res is None:
        return None
    busy = res.get("calendars", {}).get("primary", {}).get("busy", [])
    return len(busy) == 0


def create_calendar_event(booking):
    """Create the Google Calendar event. Returns event id or None."""
    if not CALENDAR_ENABLED or DRY_RUN:
        return None
    day = date.fromisoformat(booking["date"])
    start = datetime.combine(day, time(booking["hour"], 0), tzinfo=TZ)
    end = start + timedelta(hours=1)
    res = _run_gws([
        "+insert", "--summary",
        f"By Clean — {booking['service_label']} ({booking['customer_phone']})",
        "--start", start.isoformat(), "--end", end.isoformat(),
        "--location", booking["address"],
        "--description",
        f"Agendamento via WhatsApp automático. Preço: {money(booking['price'])}. "
        f"Cliente: {booking['customer_phone']}.",
    ])
    if res is None:
        return None
    return res.get("id") or res.get("event", {}).get("id")


# ---------------------------------------------------------------- sending
def send_whatsapp(to, text):
    """Send a text via the Cloud API, or record it in the outbox in dry-run.
    Every reply is also recorded in the owner's inbox log (inbox.jsonl)
    so Daniel can read the conversation in GET /inbox."""
    record_inbox("out", to, text)
    if DRY_RUN or not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        record_outbox(to, text)
        # Log only the recipient — never the text: confirmation replies
        # echo back the customer's address, which must not land in logs.
        _log(f"[dry-run] send to={to} chars={len(text)} (recorded in outbox)")
        return {"dry_run": True}
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages"
    payload = json.dumps({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": text},
    }).encode()
    req = urlrequest.Request(url, data=payload, method="POST", headers={
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    })
    try:
        with urlrequest.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
            msgs = data.get("messages") or []
            wamid = msgs[0].get("id") if msgs else None
            _log(f"[send] ok to={to} wamid={wamid} http={resp.status}")
            return data
    except HTTPError as e:
        body = e.read().decode(errors="replace")[:500]
        err = {}
        try:
            err = json.loads(body).get("error", {}) or {}
        except json.JSONDecodeError:
            pass
        _log(f"[send] error to={to} http={e.code} code={err.get('code')} "
             f"message={str(err.get('message', ''))[:200]}")
        print(f"[send] Graph API error {e.code}: {body}", file=sys.stderr, flush=True)
        record_outbox(to, text)  # keep a record of what should have gone out
        return {"error": e.code, "body": body}
    except URLError as e:
        _log(f"[send] error to={to} network={e}")
        print(f"[send] network error: {e}", file=sys.stderr, flush=True)
        record_outbox(to, text)
        return {"error": str(e)}


# ---------------------------------------------------------------- parsing
def parse_date(text, today=None):
    """pt-BR date: 'hoje', 'amanha', '20/12', '20/12/2026', weekday name."""
    today = today or datetime.now(TZ).date()
    t = norm(text)
    if "hoje" in t:
        return today
    if "amanha" in t:
        return today + timedelta(days=1)
    m = re.search(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", t)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        try:
            parsed = date(y, mo, d)
        except ValueError:
            return None
        if parsed < today:  # assume next year if the date already passed
            try:
                parsed = date(y + 1, mo, d)
            except ValueError:
                return None
        return parsed
    for name, weekday in WEEKDAYS_PT.items():
        if name in t:
            delta = (weekday - today.weekday()) % 7
            return today + timedelta(days=delta if delta else 7)
    return None


def parse_hour(text):
    """Hour slot 8..17 from '14', '14h', '14:00', 'as 14 horas'.
    Times with non-zero minutes are rejected (slots are hourly only)."""
    t = norm(text)
    m = re.search(r"(\d{1,2}):(\d{2})", t)
    if m:
        if int(m.group(2)) != 0:
            return None
        hour = int(m.group(1))
        return hour if 8 <= hour <= 17 else None
    m = re.search(r"(\d{1,2})\s*h(?:oras?)?\b", t)
    if not m:
        m = re.search(r"\b(\d{1,2})\b", t)
        if not m:
            return None
    hour = int(m.group(1))
    return hour if 8 <= hour <= 17 else None


def parse_day_and_hour(text, today=None):
    """Return (date, hour) if both can be found in one message."""
    return parse_date(text, today), parse_hour(text)


def service_label(state):
    if state.get("service") == "sofa":
        kind = "reclinável" if state.get("sofa_kind") == "reclinavel" else "fixo"
        return f"sofá {kind} de {state.get('seats')} lugares"
    if state.get("service") == "colchao":
        return "colchão de casal" if state.get("mattress_kind") == "casal" else "colchão de solteiro"
    if state.get("service") == "cadeira":
        count = state.get("chairs_count")
        if count:
            return f"{count} cadeiras de mesa"
        return "cadeiras/poltronas"
    return state.get("service", "")


def is_service_day(day):
    """True if the cleaning service runs on this date (Monday-Saturday).
    Sunday (weekday 6) has no service."""
    return day.weekday() < 6


# ---------------------------------------------------------------- flow
def handle_message(phone, text, profile_name=None):
    """Run one step of the conversation. Returns the reply text."""
    with _lock:
        state = load_state()
        conv = state.get(phone, {"step": "ask_service"})
        step = conv.get("step", "ask_service")
        incoming = norm(text)

        if incoming in ("cancelar", "cancela", "desistir"):
            state.pop(phone, None)
            save_state(state)
            return CANCELLED

        reply = None

        if step == "ask_service":
            if "sofa" in incoming:
                conv.update(service="sofa", step="ask_sofa_type")
                reply = ASK_SOFA
            elif "colchao" in incoming:
                conv.update(service="colchao", step="ask_mattress_type")
                reply = ASK_MATTRESS
            elif "cadeira" in incoming:
                conv.update(service="cadeira", step="ask_chairs_count")
                reply = ASK_CHAIRS_COUNT
            elif "poltrona" in incoming:
                conv.update(service="cadeira", price=None,
                            duration_minutes=60,
                            step="ask_day_time_pending_price")
                reply = POLTRONA_WAIT
            else:
                reply = GREETING

        elif step == "ask_sofa_type":
            # Daniel (2026-12-06): ALWAYS ask fixo ou reclinável before
            # quoting — the 2-seat price differs (fixo R$ 150,
            # reclinável R$ 160). Never assume a type the client did
            # not state. Type and seats may arrive in separate
            # messages, so remember each partial answer.
            if "reclin" in incoming or "retratil" in incoming:
                conv["sofa_kind"] = "reclinavel"
            elif "fixo" in incoming:
                conv["sofa_kind"] = "fixo"
            m = re.search(r"\b([235])\b", incoming)
            if m:
                conv["seats"] = int(m.group(1))
            kind = conv.get("sofa_kind")
            seats = conv.get("seats")
            if kind is None or seats is None:
                reply = ("Só pra confirmar: seu sofá é fixo ou reclinável, "
                         "de 2, 3 ou 5 lugares?")
            else:
                conv.update(duration_minutes=60)
                price = PRICES[("sofa", kind, seats)]
                conv.update(price=price, step="ask_day_time")
                label = "reclinável" if kind == "reclinavel" else "fixo"
                reply = (
                    f"Perfeito! Higienização do sofá {label} de {seats} lugares "
                    f"fica {money(price)}. {duration_sentence('sofa')} "
                    f"{ASK_DAY_TIME}"
                )

        elif step == "ask_chairs_count":
            m = re.search(r"\b(\d{1,2})\b", incoming)
            if not m or int(m.group(1)) < 1:
                reply = ASK_CHAIRS_COUNT
            else:
                count = int(m.group(1))
                price = CHAIR_PRICE_EACH * count
                conv.update(chairs_count=count, price=price,
                            duration_minutes=60, step="ask_day_time")
                reply = (
                    f"Perfeito! Higienização de {count} cadeiras de mesa "
                    f"fica {money(price)}. {duration_sentence('cadeira')} "
                    f"{ASK_DAY_TIME}"
                )

        elif step == "ask_mattress_type":
            if "solteiro" in incoming:
                conv.update(mattress_kind="solteiro", price=100,
                            duration_minutes=40, step="ask_day_time")
                reply = (f"Perfeito! Higienização do colchão de solteiro "
                         f"fica R$ 100. {duration_sentence('colchao')} "
                         f"{ASK_DAY_TIME}")
            elif "casal" in incoming:
                conv.update(mattress_kind="casal", price=180,
                            duration_minutes=40, step="ask_day_time")
                reply = (f"Perfeito! Higienização do colchão de casal fica "
                         f"R$ 180. {duration_sentence('colchao')} "
                         f"{ASK_DAY_TIME}")
            else:
                reply = ASK_MATTRESS

        elif step in ("ask_day_time", "ask_day_time_pending_price"):
            day, hour = parse_day_and_hour(text)
            if day is None or hour is None:
                reply = (
                    "Pode me dizer o dia e o horário? Por exemplo: \"amanhã às 10h\" "
                    "ou \"20/12 às 14h\". Atendemos de segunda a sábado, das 8h às 17h."
                )
            elif day < datetime.now(TZ).date():
                reply = "Esse dia já passou — pode me dizer outro dia?"
            elif not is_service_day(day):
                reply = SUNDAY_REFUSAL
            else:
                free = check_slot_free(day, hour)
                if free is False:
                    reply = (
                        f"O horário das {hour:02d}:00 do dia {day.strftime('%d/%m')} "
                        "já está ocupado. Pode escolher outro horário entre 8h e 17h?"
                    )
                else:
                    conv.update(date=day.isoformat(), hour=hour,
                                step="ask_address",
                                calendar_checked=bool(free))
                    if free is None:
                        reply = (
                            f"Anotado: {day.strftime('%d/%m')} às {hour:02d}:00. "
                            "Só vou confirmar a disponibilidade e já te retorno — "
                            "qual o endereço do atendimento?"
                        )
                    else:
                        reply = (
                            f"Ótimo, {day.strftime('%d/%m')} às {hour:02d}:00 está livre! "
                            f"{ASK_ADDRESS}"
                        )

        elif step == "ask_address":
            address = text.strip()
            if len(address) < 5:
                reply = "Pode me passar o endereço completo do atendimento?"
            else:
                conv.update(address=address, step="confirm")
                label = service_label(conv)
                price_txt = (f" — {money(conv['price'])}" if conv.get("price")
                             else " — preço a confirmar")
                reply = (
                    f"Confirmado! {label} no dia {conv['date'][8:10]}/{conv['date'][5:7]}, "
                    f"às {conv['hour']:02d}:00, no endereço {address}{price_txt}. "
                    f"{duration_sentence(conv.get('service'))} "
                    "Está certo? Responda \"sim\" para confirmar ou \"cancelar\"."
                )

        elif step == "confirm":
            if incoming in ("sim", "confirmo", "confirmado", "certo", "ok", "pode ser"):
                booking = {
                    "customer_phone": phone,
                    "customer_name": profile_name,
                    "service": conv.get("service"),
                    "service_label": service_label(conv),
                    "price": conv.get("price"),
                    "duration_minutes": conv.get("duration_minutes"),
                    "date": conv.get("date"),
                    "hour": conv.get("hour"),
                    "address": conv.get("address"),
                    "status": "CONFIRMED",
                }
                event_id = create_calendar_event(booking)
                booking["calendar_event_id"] = event_id
                if booking["price"] is None:
                    booking["status"] = "PENDING_PRICE"
                elif CALENDAR_ENABLED and not DRY_RUN and event_id is None:
                    booking["status"] = "PENDING_CALENDAR"
                record_booking(booking)
                state.pop(phone, None)
                save_state(state)
                label = service_label(conv)
                price_txt = (f" — {money(conv['price'])}" if conv.get("price")
                             else " — preço a confirmar com você em breve")
                reply = (
                    f"Confirmado! {label} no dia {conv['date'][8:10]}/{conv['date'][5:7]}, "
                    f"às {conv['hour']:02d}:00, no endereço {conv['address']}{price_txt}. "
                    f"{duration_sentence(conv.get('service'))} "
                    "Qualquer mudança é só chamar aqui. Obrigado por escolher a By Clean!"
                )
                return reply
            elif incoming in ("nao", "não", "errado"):
                state.pop(phone, None)
                save_state(state)
                return "Sem problemas, vamos começar de novo. " + GREETING
            else:
                reply = "Está certo? Responda \"sim\" para confirmar ou \"cancelar\"."

        else:  # unknown step — restart cleanly
            conv = {"step": "ask_service"}
            reply = GREETING

        state[phone] = conv
        save_state(state)
        return reply


def extract_messages(payload):
    """Yield (message id, from, text, profile_name) for text messages."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            contacts = {c.get("wa_id"): c.get("profile", {}).get("name")
                        for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                if msg.get("type") != "text":
                    continue
                text = msg.get("text", {}).get("body", "")
                yield msg.get("id"), msg.get("from"), text, contacts.get(msg.get("from"))


def extract_statuses(payload):
    """Yield (wamid, recipient, status, timestamp, error_code, error_title)
    for Meta delivery-status updates (sent/delivered/read/failed).
    These arrive on the same /webhook endpoint as messages."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for st in value.get("statuses", []):
                errors = st.get("errors") or []
                err = errors[0] if errors else {}
                yield (st.get("id"), st.get("recipient_id"), st.get("status"),
                       st.get("timestamp"), err.get("code"), err.get("title"))


def log_statuses(payload):
    """Log every delivery-status update (stdout = Render logs).
    Returns the number of statuses logged. Never logs message bodies."""
    count = 0
    for wamid, recipient, status, _ts, err_code, err_title in extract_statuses(payload):
        line = f"[webhook] status wamid={wamid} to={recipient} status={status}"
        if err_code is not None:
            line += f" error={err_code} {err_title or ''}".rstrip()
        _log(line)
        count += 1
    return count


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 with an explicit "Connection: close" on every response.
    # The previous default (HTTP/1.0, no Connection header) dropped
    # responses intermittently behind Render's proxy: 4 of 9 live POSTs
    # were processed (reply in the outbox) but the client got no HTTP
    # response at all. With HTTP/1.1 + Content-Length + Connection:
    # close the framing is unambiguous and the proxy never tries to
    # reuse a half-closed connection, so the response always gets out.
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[http] " + fmt % args + "\n")

    def _send(self, code, body, content_type="text/plain"):
        data = body.encode() if isinstance(body, str) else body
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as e:
            # Client went away mid-response; nothing more we can do,
            # but log it instead of letting the handler die silently.
            print(f"[http] client disconnected while sending {code}: {e}",
                  file=sys.stderr, flush=True)
        finally:
            self.close_connection = True

    def _handle_safely(self, fn):
        """Run a handler; a processing error must still produce a 500,
        never a dropped connection (a dropped response makes Meta
        retry the delivery, which is how duplicates happen)."""
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            import traceback
            traceback.print_exc()
            try:
                self._send(500, "internal error")
            except Exception:
                self.close_connection = True

    def do_GET(self):
        self._handle_safely(self._do_get)

    def do_POST(self):
        self._handle_safely(self._do_post)

    def _do_get(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            return self._send(200, "ok")
        if parsed.path == "/privacy":
            return self._send(200, PRIVACY_HTML, "text/html; charset=utf-8")
        if parsed.path == "/inbox":
            qs = parse_qs(parsed.query)
            key = qs.get("key", [""])[0]
            # Never open by default: unset key means always 403.
            if not INBOX_KEY or not key or not hmac.compare_digest(key, INBOX_KEY):
                return self._send(403, "forbidden")
            return self._send(200, render_inbox(), "text/html; charset=utf-8")
        if parsed.path == "/webhook":
            qs = parse_qs(parsed.query)
            mode = qs.get("hub.mode", [""])[0]
            token = qs.get("hub.verify_token", [""])[0]
            challenge = qs.get("hub.challenge", [""])[0]
            if mode == "subscribe" and token and token == VERIFY_TOKEN:
                print("[webhook] verification OK", flush=True)
                return self._send(200, challenge)
            print("[webhook] verification FAILED", flush=True)
            return self._send(403, "verification failed")
        if parsed.path == "/_debug/outbox":
            if not DRY_RUN:
                return self._send(403, "debug outbox only in DRY_RUN mode")
            try:
                with open(OUTBOX_FILE, encoding="utf-8") as f:
                    lines = [json.loads(l) for l in f if l.strip()]
            except FileNotFoundError:
                lines = []
            return self._send(200, json.dumps(lines, ensure_ascii=False),
                              "application/json")
        return self._send(404, "not found")

    def _do_post(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        if parsed.path == "/send":
            # Follow-up sender (Daniel, 2026-12-06): lets the follow-up
            # cron nudge a client who got the greeting but never replied.
            # Same INBOX_KEY as GET /inbox — never open by default.
            qs = parse_qs(parsed.query)
            key = qs.get("key", [""])[0]
            if not INBOX_KEY or not key or not hmac.compare_digest(key, INBOX_KEY):
                return self._send(403, "forbidden")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                             except ValueError:
                return self._send(400, "invalid content-length")
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw or b"{}")
                             except json.JSONDecodeError:
                return self._send(400, "invalid json")
            to = str(body.get("to", "")).strip()
            text = str(body.get("text", "")).strip()
            if not to.isdigit() or not 8 <= len(to) <= 15:
                return self._send(400, "invalid 'to'")
            if not text or len(text) > 4096:
                return self._send(400, "invalid 'text'")
            result = send_whatsapp(to, text)
            if isinstance(result, dict) and result.get("error") is not None:
                return self._send(502, json.dumps({"ok": False, "error": str(result.get("error"))[:200]}), "application/json")
            return self._send(200, json.dumps({"ok": True, "to": to}, ensure_ascii=False), "application/json")
        if parsed.path != "/webhook":
            return self._send(404, "not found")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._send(400, "invalid content-length")
        raw = self.rfile.read(length) if length else b""
        if APP_SECRET:
            sig = self.headers.get("X-Hub-Signature-256", "")
            expected = "sha256=" + hmac.new(
                APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                print("[webhook] bad signature", flush=True)
                return self._send(403, "bad signature")
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, "invalid json")
        # Delivery-status updates (sent/delivered/read/failed) arrive on
        # the same endpoint. Log them — this is the only way to prove,
        # from Render logs, whether a message Meta accepted was actually
        # delivered. Statuses never produce a reply or a booking.
        log_statuses(payload)
        for msg_id, phone, text, name in extract_messages(payload):
            # Log arrival with id + sender only — never the message body.
            _log(f"[webhook] message id={msg_id} from={phone}")
            # Idempotency: a Meta retry is the identical payload. Skip
            # re-processing it (no duplicate reply/booking) but still
            # answer 200 below, so Meta stops retrying.
            with _lock:
                if already_seen(msg_id, phone, text):
                    print(f"[webhook] duplicate delivery skipped: {msg_id}",
                          flush=True)
                    continue
            # Record the incoming message for the owner's inbox page.
            # (Bodies live only in inbox.jsonl, never in stdout logs.)
            record_inbox("in", phone, text, name)
            # The bot answers and takes bookings 24/7 — there is no
            # out-of-hours branch anymore (Daniel, 2026-12-05). Only
            # the service days are limited (Mon-Sat), enforced in
            # handle_message when the customer picks a day.
            reply = handle_message(phone, text, name)
            send_whatsapp(phone, reply)
        return self._send(200, "EVENT_RECEIVED")


def main():
    port = int(os.environ.get("PORT", "8080"))
    # HOST: 127.0.0.1 locally; set HOST=0.0.0.0 on a host like Render,
    # which assigns PORT at runtime and must reach the server externally.
    host = os.environ.get("HOST", "127.0.0.1")
    if not VERIFY_TOKEN:
        print("WARNING: VERIFY_TOKEN is not set — webhook verification will fail.",
              file=sys.stderr)
    if DRY_RUN:
        print("DRY_RUN=1 — no Graph API calls, no calendar events will be created.",
              file=sys.stderr)
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.request_queue_size = 128
    print(f"Byclean WhatsApp backend listening on {host}:{port} "
          f"(CALENDAR_ENABLED={CALENDAR_ENABLED}, DRY_RUN={DRY_RUN})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
