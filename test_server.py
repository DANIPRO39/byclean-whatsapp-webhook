#!/usr/bin/env python3
"""Tests for the Byclean WhatsApp backend (server.py).

Runs the server as a subprocess with DRY_RUN=1 (no Graph API calls, no
calendar events created) and drives it with simulated Meta webhook
payloads, exactly as Meta would POST them. Two instances are used:
  - port 18099, CALENDAR_ENABLED=0 (deterministic flow tests)
  - port 18100, CALENDAR_ENABLED=1 (real freebusy check against Daniel's
    Google Calendar — uses the known busy slot Mon 2026-12-07 16:00,
    the BM training, and a free slot for contrast)

Usage:  python3 test_server.py
Exit code 0 = all tests passed.
"""
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")
TZ = ZoneInfo("America/Recife")
TMP = "/tmp/byclean-backend-test"
os.makedirs(TMP, exist_ok=True)

PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f" — {detail}" if detail and not cond else ""))


def start_server(port, calendar_enabled, log_path=None):
    env = dict(os.environ)
    env.update({
        "PORT": str(port),
        "VERIFY_TOKEN": "test-verify-123",
        "WHATSAPP_TOKEN": "",
        "PHONE_NUMBER_ID": "1549699304885003",
        "WABA_ID": "1759861429480256",
        "DRY_RUN": "1",
        "CALENDAR_ENABLED": calendar_enabled,
        "STATE_FILE": os.path.join(TMP, f"state-{port}.json"),
        "BOOKINGS_FILE": os.path.join(TMP, f"bookings-{port}.jsonl"),
        "OUTBOX_FILE": os.path.join(TMP, f"outbox-{port}.jsonl"),
        "INBOX_FILE": os.path.join(TMP, f"inbox-{port}.jsonl"),
        "INBOX_KEY": "test-inbox-key-123",
        "SEEN_FILE": os.path.join(TMP, f"seen-{port}.json"),
    })
    for f in (env["STATE_FILE"], env["BOOKINGS_FILE"], env["OUTBOX_FILE"],
              env["INBOX_FILE"], env["SEEN_FILE"]):
        if os.path.exists(f):
            os.remove(f)
    if log_path:
        if os.path.exists(log_path):
            os.remove(log_path)
        log_file = open(log_path, "w", encoding="utf-8")
    else:
        log_file = subprocess.PIPE
    proc = subprocess.Popen([sys.executable, SERVER], env=env,
                            stdout=log_file, stderr=subprocess.STDOUT, text=True)
    proc._log_file = log_file if log_path else None
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            if http_get(port, "/health")[0] == 200:
                return proc
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"server on port {port} did not start"
                       + (f" (see {log_path})" if log_path else
                          f":\n{proc.stdout.read()}"))


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    if getattr(proc, "_log_file", None):
        proc._log_file.close()


def http_get(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path)
    resp = conn.getresponse()
    return resp.status, resp.read().decode()


def http_post(port, path, payload):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    body = json.dumps(payload)
    conn.request("POST", path, body=body,
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    return resp.status, resp.read().decode()


def outbox(port):
    status, body = http_get(port, "/_debug/outbox")
    assert status == 200, f"outbox endpoint returned {status}"
    return json.loads(body)


def post_payload(port, payload, conn=None):
    """POST one payload; returns (status, body, conn). Reuses conn when given,
    like a proxy / requests Session does — this is what caught the dropped
    responses behind Render's proxy (HTTP/1.0, no Connection header)."""
    own = conn is None
    conn = conn or http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", "/webhook", body=json.dumps(payload),
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    body = resp.read().decode()
    if own:
        conn.close()
    return resp.status, body, conn


def make_payload(phone, text, msg_id, name="Cliente Teste"):
    return {"object": "whatsapp_business_account", "entry": [{
        "id": "1759861429480256",
        "changes": [{"value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "15556400478",
                         "phone_number_id": "1549699304885003"},
            "contacts": [{"profile": {"name": name}, "wa_id": phone}],
            "messages": [{"from": phone, "id": msg_id,
                          "timestamp": "1790000000", "type": "text",
                          "text": {"body": text}}],
        }, "field": "messages"}]}]}


def make_status_payload(wamid, recipient, status, error=None):
    """Meta delivery-status update payload, as POSTed to /webhook."""
    st = {"id": wamid, "recipient_id": recipient, "status": status,
          "timestamp": "1790000001",
          "conversation": {"id": "conv.1", "origin": {"type": "service"}}}
    if error:
        st["errors"] = [error]
    return {"object": "whatsapp_business_account", "entry": [{
        "id": "1759861429480256",
        "changes": [{"value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "15556400478",
                         "phone_number_id": "1549699304885003"},
            "statuses": [st],
        }, "field": "messages"}]}]}


_MSG_COUNTER = [0]


def send_msg(port, phone, text, name="Cliente Teste"):
    # Unique message id per call, like real Meta wamid ids. (The old
    # scheme, wamid.{phone}.{len(text)}, collided for repeated texts
    # from the same phone — e.g. "sofá" before and after a cancel —
    # and the dedupe then wrongly skipped the second one.)
    _MSG_COUNTER[0] += 1
    payload = make_payload(phone, text, f"wamid.test.{_MSG_COUNTER[0]}", name)
    status, _ = http_post(port, "/webhook", payload)
    assert status == 200, f"webhook POST returned {status}"
    time.sleep(0.05)
    return outbox(port)[-1]["text"]


def bookings(port):
    path = os.path.join(TMP, f"bookings-{port}.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def next_service_day():
    """Next date (from tomorrow) on which the service runs — Mon-Sat.
    Flow tests must use this, not a bare 'amanhã', because tomorrow
    may be a Sunday (no service)."""
    d = datetime.now(TZ).date() + timedelta(days=1)
    while d.weekday() == 6:
        d += timedelta(days=1)
    return d


def upcoming_weekday(target):
    """Next date with this weekday (0=Mon..6=Sun), today included."""
    d = datetime.now(TZ).date()
    while d.weekday() != target:
        d += timedelta(days=1)
    return d


def inbox_entries(port):
    path = os.path.join(TMP, f"inbox-{port}.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def main():
    sys.path.insert(0, HERE)
    import server  # noqa: E402  (unit-test the pure functions directly)

    print("== unit: parsing ==")
    today = date(2026, 12, 5)  # a Saturday
    check("parse hoje", server.parse_date("hoje", today) == today)
    check("parse amanha", server.parse_date("amanhã", today) == date(2026, 12, 6))
    check("parse 20/12", server.parse_date("20/12", today) == date(2026, 12, 20))
    check("parse segunda (next)", server.parse_date("segunda", today) == date(2026, 12, 7))
    check("parse invalid date", server.parse_date("32/13", today) is None)
    check("parse hour 10h", server.parse_hour("às 10h") == 10)
    check("parse hour 14:00", server.parse_hour("14:00") == 14)
    check("parse hour 7 rejected", server.parse_hour("7h") is None)
    check("parse hour 18 rejected", server.parse_hour("18h") is None)
    check("parse hour with minutes rejected", server.parse_hour("10:30") is None)
    check("price sofa fixo 2", server.PRICES[("sofa", "fixo", 2)] == 150)
    check("price sofa reclinavel 2", server.PRICES[("sofa", "reclinavel", 2)] == 160)
    check("price sofa reclinavel 3", server.PRICES[("sofa", "reclinavel", 3)] == 200)
    check("price colchao casal", server.PRICES[("colchao", "casal", None)] == 180)
    check("price colchao solteiro R$ 100 (Daniel, 2026-12-06)",
          server.PRICES[("colchao", "solteiro", None)] == 100)
    check("chair price R$ 20 each", server.CHAIR_PRICE_EACH == 20)
    # Durations (Daniel, 2026-12-06): sofa 1h, mattress 40 min,
    # chairs/armchairs 60 min; drying always 3-4h, stated in every quote.
    check("duration sofa 60 min", server.DURATIONS_MINUTES["sofa"] == 60)
    check("duration colchao 40 min", server.DURATIONS_MINUTES["colchao"] == 40)
    check("duration cadeira 60 min", server.DURATIONS_MINUTES["cadeira"] == 60)
    check("duration sentence sofa: 1 hour + drying",
          "1 hora" in server.duration_sentence("sofa")
          and "3 a 4 horas" in server.duration_sentence("sofa"),
          server.duration_sentence("sofa"))
    check("duration sentence colchao: 40 minutes + drying",
          "40 minutos" in server.duration_sentence("colchao")
          and "3 a 4 horas" in server.duration_sentence("colchao"),
          server.duration_sentence("colchao"))
    check("duration sentence cadeira: 60 minutes + drying",
          "60 minutos" in server.duration_sentence("cadeira")
          and "3 a 4 horas" in server.duration_sentence("cadeira"),
          server.duration_sentence("cadeira"))
    # New hours (Daniel, 2026-12-05): bot answers 24/7; service runs
    # Mon-Sat 08:00-18:00, no service on Sunday.
    check("service day: Saturday", server.is_service_day(date(2026, 12, 5)))
    check("service day: Monday", server.is_service_day(date(2026, 12, 7)))
    check("no service: Sunday", not server.is_service_day(date(2026, 12, 6)))
    check("greeting asks only what to clean, no hours mentioned",
          "sofá ou colchão" in server.GREETING
          and "segunda a sábado" not in server.GREETING
          and "8h às 18h" not in server.GREETING, server.GREETING)

    print("== http: verification + health ==")
    proc1 = start_server(18099, "0")
    try:
        status, body = http_get(18099, "/health")
        check("health ok", status == 200 and body == "ok")
        status, body = http_get(18099, "/privacy")
        check("privacy page returns 200", status == 200)
        check("privacy page names the business",
              "By Clean" in body and "@bycleanoficial" in body, body[:200])
        check("privacy page has WhatsApp number + contact email",
              "(81) 98117-2759" in body and "daniforte1385@gmail.com" in body,
              body[:200])
        check("privacy page states data use + deletion",
              "agendar" in body and "exclusão" in body, body[:200])
        check("privacy page has last-updated date",
              "05/12/2026" in body, body[:200])
        status, body = http_get(
            18099, "/webhook?hub.mode=subscribe&hub.verify_token=test-verify-123"
                    "&hub.challenge=CHALLENGE-42")
        check("verify success returns challenge", status == 200 and body == "CHALLENGE-42")
        status, _ = http_get(
            18099, "/webhook?hub.mode=subscribe&hub.verify_token=wrong"
                    "&hub.challenge=x")
        check("verify wrong token -> 403", status == 403)
        status, _ = http_post(18099, "/webhook",
                              {"entry": [{"changes": [{"value": {"messages": []},
                                                      "field": "messages"}]}]})
        check("status-only payload -> 200, no reply", status == 200 and outbox(18099) == [])

        print("== http: inbox is key-protected and records messages ==")
        # Time-independent: the bot answers 24/7 now, so whatever the
        # reply is, the incoming text and the outgoing reply must both
        # land in the inbox.
        status, _ = http_get(18099, "/inbox")
        check("inbox without key -> 403", status == 403)
        status, _ = http_get(18099, "/inbox?key=wrong-key")
        check("inbox with wrong key -> 403", status == 403)
        status, body = http_get(18099, "/inbox?key=test-inbox-key-123")
        check("inbox with correct key -> 200",
              status == 200 and "Caixa de entrada" in body, body[:200])
        phone_inbox = "5581999990007"
        send_msg(18099, phone_inbox, "sofá")
        entries = inbox_entries(18099)
        check("incoming message recorded in inbox.jsonl",
              any(e["dir"] == "in" and e["phone"] == phone_inbox
                  and e["text"] == "sofá" for e in entries),
              json.dumps(entries))
        check("outgoing reply recorded in inbox.jsonl",
              any(e["dir"] == "out" and e["phone"] == phone_inbox
                  for e in entries), json.dumps(entries))
        status, body = http_get(18099, "/inbox?key=test-inbox-key-123")
        check("inbox page shows incoming text + sender",
              phone_inbox in body and "sofá" in body, body[:500])

        print("== http: POST /send is key-protected and sends (follow-up) ==")
        nudge_phone = "5581999990010"
        nudge_text = "Oi! Você conseguiu ver minha mensagem?"
        status, _ = http_post(18099, "/send", {"to": nudge_phone, "text": nudge_text})
        check("POST /send without key -> 403", status == 403)
        status, _ = http_post(18099, "/send?key=wrong-key", {"to": nudge_phone, "text": nudge_text})
        check("POST /send with wrong key -> 403", status == 403)
        status, _ = http_post(18099, "/send?key=test-inbox-key-123", {"to": nudge_phone})
        check("POST /send without text -> 400", status == 400)
        status, _ = http_post(18099, "/send?key=test-inbox-key-123", {"to": "abc", "text": nudge_text})
        check("POST /send with invalid phone -> 400", status == 400)
        status, body = http_post(18099, "/send?key=test-inbox-key-123", {"to": nudge_phone, "text": nudge_text})
        check("POST /send with key -> 200", status == 200, body[:200])
        sent = outbox(18099)
        check("nudge recorded in outbox (dry-run)",
              any(o.get("to") == nudge_phone and nudge_text in o.get("text", "") for o in sent),
              json.dumps(sent)[:500])
        entries = inbox_entries(18099)
        check("nudge recorded in inbox.jsonl as outgoing",
              any(e["dir"] == "out" and e["phone"] == nudge_phone
                  and nudge_text in e.get("text", "") for e in entries))

        print("== flow A: sofa reclinavel 3 lugares, happy path ==")
        phone = "5581999990001"
        r = send_msg(18099, phone, "Olá, boa tarde")
        check("greeting asks sofa or colchao", "sofá ou colchão" in r, r)
        check("greeting does NOT state hours (hours only at scheduling)",
              "segunda a sábado" not in r and "8h às 18h" not in r, r)
        r = send_msg(18099, phone, "sofá")
        check("asks sofa type: fixo ou reclinável",
              "fixo ou reclinável" in r, r)
        r = send_msg(18099, phone, "reclinável, 3 lugares")
        check("price R$ 200 quoted", "R$ 200" in r, r)
        check("sofa quote states 1 hour + drying 3-4h",
              "1 hora" in r and "3 a 4 horas" in r, r)
        check("asks day/time after price", "8h às 18h" in r, r)
        svc_day = next_service_day()
        day_str = svc_day.strftime("%d/%m")
        r = send_msg(18099, phone, f"{day_str} às 10h")
        check("slot accepted, asks address", "endereço" in r, r)
        r = send_msg(18099, phone, "Rua das Flores, 123, Boa Viagem, Recife")
        check("confirmation prompt has service/date/time/address/price",
              all(s in r for s in ("reclinável", "3 lugares", day_str, "10:00",
                                   "Rua das Flores", "R$ 200")), r)
        r = send_msg(18099, phone, "sim")
        check("final confirmation message",
              all(s in r for s in ("Confirmado!", "10:00", "R$ 200",
                                   "By Clean")), r)
        b = bookings(18099)
        check("booking recorded CONFIRMED, price 200, duration 60 min",
              len(b) == 1 and b[0]["status"] == "CONFIRMED"
              and b[0]["price"] == 200 and b[0]["hour"] == 10
              and b[0].get("duration_minutes") == 60
              and b[0]["customer_phone"] == phone, json.dumps(b))

        print("== flow B: colchao solteiro — now R$ 100 (Daniel, 2026-12-06) ==")
        phone = "5581999990002"
        send_msg(18099, phone, "colchão")
        r = send_msg(18099, phone, "solteiro")
        check("single mattress quoted R$ 100, 40 min + drying",
              "R$ 100" in r and "40 minutos" in r and "3 a 4 horas" in r, r)
        send_msg(18099, phone, f"{next_service_day().strftime('%d/%m')} às 11h")
        send_msg(18099, phone, "Av. Agamenon Magalhães, 500, Recife")
        r = send_msg(18099, phone, "sim")
        check("single mattress final msg confirms R$ 100",
              "R$ 100" in r and "Confirmado!" in r, r)
        b = [x for x in bookings(18099) if x["customer_phone"] == phone]
        check("single mattress booking CONFIRMED, price 100, duration 40",
              len(b) == 1 and b[0]["status"] == "CONFIRMED"
              and b[0]["price"] == 100 and b[0].get("duration_minutes") == 40,
              json.dumps(b))

        print("== flow C: prices for other services ==")
        phone = "5581999990003"
        send_msg(18099, phone, "sofá")
        r = send_msg(18099, phone, "fixo 2 lugares")
        check("sofa fixo 2 -> R$ 150", "R$ 150" in r, r)
        phone = "5581999990004"
        send_msg(18099, phone, "colchão")
        r = send_msg(18099, phone, "casal")
        check("colchao casal -> R$ 180, 40 min + drying",
              "R$ 180" in r and "40 minutos" in r and "3 a 4 horas" in r, r)
        phone = "5581999990009"
        send_msg(18099, phone, "sofá")
        r = send_msg(18099, phone, "reclinável 2 lugares")
        check("sofa reclinavel 2 -> R$ 160", "R$ 160" in r, r)

        print("== flow D: cancel ==")
        phone = "5581999990005"
        send_msg(18099, phone, "sofá")
        r = send_msg(18099, phone, "cancelar")
        check("cancel resets conversation", "Sem problemas" in r, r)
        r = send_msg(18099, phone, "sofá")
        check("after cancel, flow restarts", "reclinável" in r, r)

        print("== flow E: new hours — Sunday refused, Saturday slots, night ==")
        # Bot answers 24/7 (Daniel, 2026-12-05): no out-of-hours reply
        # anymore; service runs Mon-Sat 08:00-18:00, last start 17:00.
        sunday = upcoming_weekday(6).strftime("%d/%m")
        saturday = upcoming_weekday(5).strftime("%d/%m")
        monday = upcoming_weekday(0).strftime("%d/%m")
        phone = "5581999990012"
        r = send_msg(18099, phone, "oi")
        check("night greeting is the flow greeting, not out-of-hours",
              "sofá ou colchão" in r and "voltarmos" not in r, r)
        send_msg(18099, phone, "sofá")
        send_msg(18099, phone, "fixo 2 lugares")
        r = send_msg(18099, phone, f"{sunday} às 10h")
        check("Sunday booking refused, Mon-Sat hours stated",
              "domingo" in r and "segunda a sábado" in r
              and "endereço" not in r, r)
        check("Sunday refusal records no booking",
              not any(x["customer_phone"] == phone for x in bookings(18099)),
              json.dumps(bookings(18099)))
        r = send_msg(18099, phone, f"{monday} às 10h")
        check("Monday after Sunday refusal is accepted",
              "endereço" in r, r)
        phone = "5581999990013"
        send_msg(18099, phone, "sofá")
        send_msg(18099, phone, "fixo 2 lugares")
        r = send_msg(18099, phone, f"{saturday} às 17h")
        check("Saturday 17:00 (last start) accepted",
              "endereço" in r, r)
        phone = "5581999990014"
        send_msg(18099, phone, "sofá")
        send_msg(18099, phone, "fixo 2 lugares")
        r = send_msg(18099, phone, f"{saturday} às 18h")
        check("Saturday 18:00 refused, asks day/time again",
              "Pode me dizer o dia e o horário?" in r
              and "endereço" not in r, r)

        print("== flow F: sofa type must be asked before quoting ==")
        # Daniel (2026-12-06): the bot must ALWAYS ask fixo ou
        # reclinável before quoting a sofa — never assume the type.
        phone = "5581999990015"
        r = send_msg(18099, phone, "sofá")
        check("sofa question asks fixo ou reclinável",
              "fixo ou reclinável" in r, r)
        r = send_msg(18099, phone, "2 lugares")
        check("seats without type -> asks type again, quotes NO price",
              "fixo ou reclinável" in r and "R$" not in r, r)
        r = send_msg(18099, phone, "fixo")
        check("fixo 2 lugares quoted R$ 150 with duration + drying",
              "R$ 150" in r and "1 hora" in r and "3 a 4 horas" in r, r)

        print("== flow F2: sofa 5 lugares R$ 250 (Daniel, 2026-12-06) ==")
        phone = "5581999990018"
        r = send_msg(18099, phone, "sofá")
        check("sofa question offers 2, 3 or 5 seats",
              "2, 3 ou 5" in r, r)
        r = send_msg(18099, phone, "reclinável, 5 lugares")
        check("reclinável 5 lugares quoted R$ 250, 1h + drying",
              "R$ 250" in r and "5 lugares" in r and "1 hora" in r
              and "3 a 4 horas" in r, r)
        send_msg(18099, phone, f"{next_service_day().strftime('%d/%m')} às 15h")
        send_msg(18099, phone, "Rua Cinco, 5, Recife")
        r = send_msg(18099, phone, "sim")
        check("5-seat sofa booking confirmed",
              "Confirmado!" in r and "sofá reclinável de 5 lugares" in r
              and "R$ 250" in r, r)
        b = [x for x in bookings(18099) if x["customer_phone"] == phone]
        check("5-seat sofa booking CONFIRMED, price 250, duration 60",
              len(b) == 1 and b[0]["status"] == "CONFIRMED"
              and b[0]["price"] == 250 and b[0].get("duration_minutes") == 60,
              json.dumps(b))
        phone = "5581999990019"
        r = send_msg(18099, phone, "sofá")
        r = send_msg(18099, phone, "fixo 5 lugares")
        check("fixo 5 lugares also quoted R$ 250, 1h + drying",
              "R$ 250" in r and "5 lugares" in r and "1 hora" in r
              and "3 a 4 horas" in r, r)

        print("== flow G: chairs (R$ 20 each) and armchairs ==")
        phone = "5581999990016"
        r = send_msg(18099, phone, "cadeira")
        check("chairs: asks how many, R$ 20 each",
              "Quantas cadeiras" in r and "R$ 20" in r, r)
        r = send_msg(18099, phone, "6 cadeiras")
        check("6 chairs quoted R$ 120, 60 min + drying",
              "R$ 120" in r and "60 minutos" in r and "3 a 4 horas" in r, r)
        send_msg(18099, phone, f"{next_service_day().strftime('%d/%m')} às 13h")
        send_msg(18099, phone, "Rua Cadeiras, 10, Recife")
        r = send_msg(18099, phone, "sim")
        check("chairs booking confirmed",
              "Confirmado!" in r and "6 cadeiras de mesa" in r
              and "R$ 120" in r, r)
        b = [x for x in bookings(18099) if x["customer_phone"] == phone]
        check("chairs booking CONFIRMED, price 120, duration 60",
              len(b) == 1 and b[0]["status"] == "CONFIRMED"
              and b[0]["price"] == 120 and b[0].get("duration_minutes") == 60,
              json.dumps(b))
        phone = "5581999990017"
        r = send_msg(18099, phone, "poltrona")
        check("armchair: price to confirm, 60 min + drying, no R$ invented",
              "a confirmar" in r and "60 minutos" in r
              and "3 a 4 horas" in r and "R$" not in r, r)
        send_msg(18099, phone, f"{next_service_day().strftime('%d/%m')} às 14h")
        send_msg(18099, phone, "Rua Poltronas, 20, Recife")
        r = send_msg(18099, phone, "sim")
        check("armchair final msg says price to confirm",
              "preço a confirmar" in r, r)
        b = [x for x in bookings(18099) if x["customer_phone"] == phone]
        check("armchair booking is PENDING_PRICE, price null, duration 60",
              len(b) == 1 and b[0]["status"] == "PENDING_PRICE"
              and b[0]["price"] is None and b[0].get("duration_minutes") == 60,
              json.dumps(b))
        # Regression test for the live fault (2026-12-05): 4 of 9 POSTs
        # behind Render's proxy got no HTTP response. Every POST here
        # must return 200 with a body, on a single reused connection.
        phone = "5581999990010"
        svc = next_service_day().strftime("%d/%m")
        cycle = ["oi", "sofá", "fixo 2", f"{svc} às 12h",
                 "Rua Rep, 1, Recife", "sim"]
        conn = None
        statuses = []
        last_payload = None
        for i in range(20):
            txt = cycle[i % len(cycle)]
            last_payload = make_payload(phone, txt, f"wamid.repeat.{i}")
            status, body, conn = post_payload(18099, last_payload, conn)
            statuses.append(status)
        conn.close()
        check("20 reused-connection POSTs all return 200",
              all(s == 200 for s in statuses), str(statuses))
        check("reused-connection flow produced replies",
              len(outbox(18099)) >= 20, str(len(outbox(18099))))

        print("== http: duplicate delivery (Meta retry) is idempotent ==")
        # Resend the exact last payload (same id, sender, text): Meta
        # does this when it gets no 200. Must still return 200, but
        # must NOT produce a second reply or a second booking.
        n_out_before = len(outbox(18099))
        n_book_before = len(bookings(18099))
        status, _, _ = post_payload(18099, last_payload)
        check("duplicate POST still returns 200", status == 200)
        check("duplicate POST adds no reply",
              len(outbox(18099)) == n_out_before,
              f"{len(outbox(18099))} != {n_out_before}")
        check("duplicate POST adds no booking",
              len(bookings(18099)) == n_book_before,
              f"{len(bookings(18099))} != {n_book_before}")

        print("== http: inbox shows bookings ==")
        # Render check only (not a flow test): write one booking
        # directly and confirm the page displays it.
        with open(os.path.join(TMP, "bookings-18099.jsonl"), "a",
                  encoding="utf-8") as f:
            f.write(json.dumps({
                "customer_phone": "5581999990008",
                "service_label": "sofá reclinável de 3 lugares",
                "price": 200, "date": "2026-12-20", "hour": 10,
                "address": "Rua Inbox, 99, Recife",
                "status": "CONFIRMED"}, ensure_ascii=False) + "\n")
        status, body = http_get(18099, "/inbox?key=test-inbox-key-123")
        check("inbox page shows booking (service, price, date, address)",
              all(s in body for s in ("sofá reclinável de 3 lugares", "R$ 200",
                                      "2026-12-20", "Rua Inbox, 99",
                                      "5581999990008")), body[:800])
    finally:
        stop_server(proc1)

    print("== http: status updates are logged, never replied to ==")
    # Regression test for the 2026-12-05 live mystery: Meta's panel said
    # the hello_world sends succeeded, nothing arrived, and the server
    # logged nothing — status updates were ignored silently. Now every
    # status update must be logged (wamid, recipient, status, error
    # code) and still return 200 with no reply and no booking.
    log_path = os.path.join(TMP, "server-18101.log")
    proc3 = start_server(18101, "0", log_path=log_path)
    try:
        status, _ = http_post(
            18101, "/webhook",
            make_status_payload("wamid.status.sent.1", "5581981172759", "sent"))
        check("status 'sent' -> 200", status == 200)
        status, _ = http_post(
            18101, "/webhook",
            make_status_payload("wamid.status.failed.1", "5581981172759",
                                "failed", {"code": 131026,
                                           "title": "Message undeliverable"}))
        check("status 'failed' -> 200", status == 200)
        check("status updates produce no reply", outbox(18101) == [])
        check("status updates produce no booking", bookings(18101) == [])
        # A real text message, to check the arrival + dry-run send logs.
        phone = "5581999990011"
        send_msg(18101, phone, "sofá")
        check("text message still answered in dry-run",
              len(outbox(18101)) == 1)
        time.sleep(0.2)
        with open(log_path, encoding="utf-8") as f:
            log_text = f.read()
        check("status 'sent' logged with wamid + recipient",
              "[webhook] status wamid=wamid.status.sent.1 to=5581981172759 "
              "status=sent" in log_text, log_text[-500:])
        check("status 'failed' logged with error code",
              "[webhook] status wamid=wamid.status.failed.1 to=5581981172759 "
              "status=failed error=131026 Message undeliverable" in log_text,
              log_text[-500:])
        check("inbound message logged with id + sender",
              "[webhook] message id=wamid.test." in log_text
              and "from=5581999990011" in log_text, log_text[-500:])
        check("dry-run send logged with recipient",
              "[dry-run] send to=5581999990011" in log_text, log_text[-500:])
        check("no customer message body in server log",
              "sofá" not in log_text and "Rua das Flores" not in log_text,
              log_text[-500:])
    finally:
        stop_server(proc3)

    print("== http: real calendar freebusy check ==")
    proc2 = start_server(18100, "1")
    try:
        phone = "5581999990006"
        send_msg(18100, phone, "sofá")
        send_msg(18100, phone, "fixo 2 lugares")
        # Mon 2026-12-07 16:00-18:00 is the BM training on Daniel's calendar.
        r = send_msg(18100, phone, "07/12 às 16h")
        check("busy slot 07/12 16h rejected (BM training on calendar)",
              "ocupado" in r, r)
        r = send_msg(18100, phone, "07/12 às 14h")
        check("free slot 07/12 14h accepted", "endereço" in r, r)
        send_msg(18100, phone, "Rua Teste, 10, Recife")
        r = send_msg(18100, phone, "sim")
        check("calendar-enabled booking confirmed (dry-run: no event created)",
              "Confirmado!" in r, r)
        b = [x for x in bookings(18100) if x["customer_phone"] == phone]
        check("calendar booking recorded, no event id in dry-run",
              len(b) == 1 and b[0]["calendar_event_id"] is None, json.dumps(b))
    finally:
        stop_server(proc2)

    print(f"\n{PASSED.__len__()} passed, {FAILED.__len__()} failed")
    if FAILED:
        print("FAILED:", ", ".join(FAILED))
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
