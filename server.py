#!/usr/bin/env python3
"""Byclean WhatsApp automation backend (WhatsApp Cloud API webhook).

Pure Python 3 standard library — no external dependencies.

Endpoints:
  GET  /webhook   Meta webhook verification (hub.mode / hub.verify_token / hub.challenge)
  POST /webhook   Incoming WhatsApp messages from Meta
  GET  /health    Liveness check
  GET  /_debug/outbox   (DRY_RUN=1 only) messages the server would have sent

Conversation flow (see ../files/fluxo-atendimento-whatsapp.md):
  service -> size/type -> price -> day/time -> address -> confirmation
  Hours: every day 08:00-18:00 America/Recife, 1 hour per service,
  hourly slots, last start 17:00.
  Prices (BRL): sofa 2 seats R$150, sofa 3 seats R$200,
  reclining sofa 2 seats R$160, reclining sofa 3 seats R$200,
  double mattress R$180. Single mattress price UNKNOWN — never invented;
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
  BOOKINGS_FILE     default <this dir>/bookings.jsonl
  OUTBOX_FILE       default <this dir>/outbox.jsonl
  CALENDAR_ENABLED  1 (default) or 0
  DRY_RUN           1 = never call Graph API / never create calendar events
  TZ                default America/Recife
"""

import hashlib
import hmac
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
GWS_CLI = "/opt/hatch/bin/hatch_gws_cli"

# ---------------------------------------------------------------- prices/flow
PRICES = {
    ("sofa", "normal", 2): 150,
    ("sofa", "normal", 3): 200,
    ("sofa", "retratil", 2): 160,
    ("sofa", "retratil", 3): 200,
    ("colchao", "casal", None): 180,
    # ("colchao", "solteiro", None): UNKNOWN — never invent a price.
}

GREETING = "Olá! Aqui é da By Clean 🧼 O que você precisa higienizar, sofá ou colchão?"
OUT_OF_HOURS = (
    "Olá! Aqui é da By Clean 🧼 Atendemos todos os dias, das 8h às 18h. "
    "Deixe sua mensagem com o serviço que você precisa (sofá ou colchão) "
    "e o dia preferido, que respondemos assim que voltarmos!"
)
ASK_SOFA = "É sofá normal ou retrátil? E de quantos lugares — 2 ou 3?"
ASK_MATTRESS = "É colchão de casal ou de solteiro?"
ASK_DAY_TIME = (
    "Qual dia e horário você prefere? Atendemos todos os dias, das 8h às 18h, "
    "e cada higienização leva 1 hora."
)
ASK_ADDRESS = "Qual o endereço do atendimento?"
SINGLE_MATTRESS_WAIT = (
    "O colchão de solteiro está com o preço a confirmar — vou deixar seu "
    "agendamento registrado e te confirmo o valor assim que possível. "
    "Pode me dizer qual dia e horário você prefere?"
)
CANCELLED = "Sem problemas! Se precisar higienizar seu sofá ou colchão, é só chamar aqui. Obrigado por falar com a By Clean!"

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
    """Send a text via the Cloud API, or record it in the outbox in dry-run."""
    if DRY_RUN or not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        record_outbox(to, text)
        print(f"[dry-run] -> {to}: {text[:120]}", flush=True)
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
            return json.loads(resp.read())
    except HTTPError as e:
        body = e.read().decode(errors="replace")[:500]
        print(f"[send] Graph API error {e.code}: {body}", file=sys.stderr, flush=True)
        record_outbox(to, text)  # keep a record of what should have gone out
        return {"error": e.code, "body": body}
    except URLError as e:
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
        kind = "retrátil" if state.get("sofa_kind") == "retratil" else "normal"
        return f"sofá {kind} de {state.get('seats')} lugares"
    if state.get("service") == "colchao":
        return "colchão de casal" if state.get("mattress_kind") == "casal" else "colchão de solteiro"
    return state.get("service", "")


def is_out_of_hours(now=None):
    now = now or datetime.now(TZ)
    return not (8 <= now.hour < 18)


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
            else:
                reply = GREETING

        elif step == "ask_sofa_type":
            kind = "retratil" if "retratil" in incoming else "normal"
            m = re.search(r"\b([23])\b", incoming)
            if not m:
                reply = "Só pra confirmar: é sofá normal ou retrátil, de 2 ou 3 lugares?"
            else:
                seats = int(m.group(1))
                conv.update(sofa_kind=kind, seats=seats)
                price = PRICES[("sofa", kind, seats)]
                conv.update(price=price, step="ask_day_time")
                label = "retrátil" if kind == "retratil" else "normal"
                reply = (
                    f"Perfeito! Higienização do sofá {label} de {seats} lugares "
                    f"fica {money(price)}. {ASK_DAY_TIME}"
                )

        elif step == "ask_mattress_type":
            if "solteiro" in incoming:
                conv.update(mattress_kind="solteiro", price=None,
                            step="ask_day_time_pending_price")
                reply = SINGLE_MATTRESS_WAIT
            elif "casal" in incoming:
                conv.update(mattress_kind="casal", price=180, step="ask_day_time")
                reply = f"Perfeito! Higienização do colchão de casal fica R$ 180. {ASK_DAY_TIME}"
            else:
                reply = ASK_MATTRESS

        elif step in ("ask_day_time", "ask_day_time_pending_price"):
            day, hour = parse_day_and_hour(text)
            if day is None or hour is None:
                reply = (
                    "Pode me dizer o dia e o horário? Por exemplo: \"amanhã às 10h\" "
                    "ou \"20/12 às 14h\". Atendemos todos os dias, das 8h às 17h."
                )
            elif day < datetime.now(TZ).date():
                reply = "Esse dia já passou — pode me dizer outro dia?"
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
    """Yield (from, text, profile_name) for text messages in a webhook POST."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            contacts = {c.get("wa_id"): c.get("profile", {}).get("name")
                        for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                if msg.get("type") != "text":
                    continue
                text = msg.get("text", {}).get("body", "")
                yield msg.get("from"), text, contacts.get(msg.get("from"))


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[http] " + fmt % args + "\n")

    def _send(self, code, body, content_type="text/plain"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            return self._send(200, "ok")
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

    def do_POST(self):
        from urllib.parse import urlparse
        if urlparse(self.path).path != "/webhook":
            return self._send(404, "not found")
        length = int(self.headers.get("Content-Length") or 0)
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
        for phone, text, name in extract_messages(payload):
            if is_out_of_hours() and phone not in load_state():
                # First message outside business hours gets the spec's
                # out-of-hours auto-reply; the message itself is not
                # consumed — the flow starts on the customer's next reply.
                send_whatsapp(phone, OUT_OF_HOURS)
                continue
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
    print(f"Byclean WhatsApp backend listening on {host}:{port} "
          f"(CALENDAR_ENABLED={CALENDAR_ENABLED}, DRY_RUN={DRY_RUN})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
