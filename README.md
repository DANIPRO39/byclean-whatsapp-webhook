# Byclean — backend de atendimento automático no WhatsApp

Servidor webhook da API do WhatsApp Cloud (Meta) para o atendimento da
By Clean. Python 3 puro, sem dependências externas.

## Status (2026-12-05)

- ✅ Conta de desenvolvedor criada; app **"Byclean"** (App ID
  `1923493782153989`); portfólio "Byclean" (`1156816820552366`).
- ✅ WhatsApp Business Account ID `1759861429480256`; número de teste
  **+1 555 640 0478** (Phone Number ID `1549699304885003`).
- ❌ Número real **(81) 98117-2759 ainda NÃO registrado** na API — a Meta
  diz que ele já está numa conta do WhatsApp Business em outro portfólio.
  **Não registrar nem excluir nada antes de Daniel fazer backup das
  conversas e confirmar a exclusão da conta no app do celular.**
- ✅ Backend pronto e testado localmente (100 testes, todos passando,
  2026-12-06).
- ✅ Webhook inscrito na Meta (2026-12-05 16:53) e token permanente
  configurado no Render; `DRY_RUN=1` ainda ligado.
- ⚠️ Falha encontrada no teste ao vivo (dry-run, 2026-12-05 ~16:55):
  4 de 9 POSTs foram processados mas o cliente não recebeu resposta
  HTTP. **Corrigido em 2026-12-05** (ver "Correção da resposta HTTP"
  abaixo) — **ainda falta reimplantar no Render (push para o GitHub)
  e repetir o teste ao vivo antes de ligar o envio de verdade.**

## Arquivos

| Arquivo | O quê |
|---|---|
| `server.py` | Servidor webhook (verificação GET, POST de mensagens, máquina de estados da conversa, envio via Graph API, checagem/criação de eventos no Google Calendar) |
| `test_server.py` | Testes automatizados com payloads simulados da Meta |
| `.env.example` | Modelo de variáveis de ambiente (sem nenhum token real) |
| `state.json` | Estado das conversas em andamento (criado em runtime) |
| `bookings.jsonl` | Agendamentos registrados, um por linha (JSON) |
| `outbox.jsonl` | Mensagens enviadas/registradas em dry-run (JSONL) |

## Como rodar localmente

```bash
cd ~/workspace/goals/atendimento-automatico-whatsapp-byclean/backend
# 1. Configure as variáveis (copie o modelo e preencha):
cp .env.example .env   # edite .env com seus valores
export $(grep -v '^#' .env | xargs)

# 2. Teste sem enviar nada de verdade (dry-run):
DRY_RUN=1 VERIFY_TOKEN=test-verify-123 PORT=8080 python3 server.py

# 3. Em outro terminal, rode os testes:
python3 test_server.py
```

Sem `.env`, o servidor sobe com `VERIFY_TOKEN` vazio (a verificação do
webhook vai falhar) e sem token do WhatsApp — nesse caso ele só registra
as respostas no `outbox.jsonl`, nunca chama a API da Meta.

## Como testar com payloads simulados da Meta

```bash
# 1. Verificação do webhook (o que a Meta faz ao inscrever o webhook):
curl "http://127.0.0.1:8080/webhook?hub.mode=subscribe&hub.verify_token=test-verify-123&hub.challenge=abc123"
# -> responde "abc123"

# 2. Mensagem de cliente (payload igual ao que a Meta envia):
curl -X POST http://127.0.0.1:8080/webhook -H 'Content-Type: application/json' -d '{
  "object": "whatsapp_business_account",
  "entry": [{"id": "1759861429480256", "changes": [{"value": {
    "messaging_product": "whatsapp",
    "contacts": [{"profile": {"name": "Maria"}, "wa_id": "5581999990001"}],
    "messages": [{"from": "5581999990001", "id": "wamid.1",
                  "timestamp": "1790000000", "type": "text",
                  "text": {"body": "sofá"}}],
    "metadata": {"display_phone_number": "15556400478",
                 "phone_number_id": "1549699304885003"}
  }, "field": "messages"}]}]}'

# 3. Ver o que o servidor responderia (em DRY_RUN=1):
curl http://127.0.0.1:8080/_debug/outbox
cat bookings.jsonl
```

O fluxo completo testado em `test_server.py`: saudação → sofá/colchão/
cadeiras/poltronas → tipo/tamanho/quantidade → preço → dia/hora →
endereço → confirmação ("sim") → agendamento registrado. O robô
atende e agenda 24 horas por dia; o serviço é de segunda a sábado,
08:00–18:00 (domingo recusado). Todo orçamento informa a duração do
serviço (sofá 1 hora, colchão 40 minutos, cadeiras/poltronas
60 minutos) e o tempo de secagem (3 a 4 horas).

## Variáveis de ambiente

| Variável | Obrigatória | Descrição |
|---|---|---|
| `VERIFY_TOKEN` | sim (p/ webhook) | String secreta inventada por você; a mesma no painel da Meta |
| `WHATSAPP_TOKEN` | sim (p/ enviar) | Token permanente de usuário do sistema (Business Settings) |
| `PHONE_NUMBER_ID` | sim (p/ enviar) | ID do número remetente (teste: `1549699304885003`) |
| `WABA_ID` | não | ID da conta de mensagens (`1759861429480256`) |
| `APP_SECRET` | não | Se definido, verifica a assinatura `X-Hub-Signature-256` |
| `PORT` | não | Padrão `8080` |
| `CALENDAR_ENABLED` | não | `1` (padrão): checa disponibilidade e cria evento no Google Calendar primário via `hatch_gws_cli`; `0`: só registra o agendamento |
| `DRY_RUN` | não | `1`: nunca chama a Graph API nem cria eventos; respostas vão para `outbox.jsonl` |
| `STATE_FILE`, `BOOKINGS_FILE`, `OUTBOX_FILE` | não | Caminhos dos arquivos de estado/registros |
| `SEEN_FILE` | não | Arquivo de ids de mensagens já processadas (idempotência — ver abaixo) |

## Preços e regras (do fluxo aprovado)

- Sofá fixo 2 lugares R$ 150 · 3 lugares R$ 200 · 5 lugares R$ 250
- Sofá reclinável 2 lugares R$ 160 · 3 lugares R$ 200 · 5 lugares R$ 250
- Colchão casal R$ 180
- Colchão solteiro R$ 100 (confirmado por Daniel em 2026-12-06)
- Cadeiras de mesa R$ 20 cada (confirmado por Daniel em 2026-12-06)
- **Poltronas: preço NÃO informado — o servidor nunca inventa
  um valor.** O cliente recebe "preço a confirmar" e o agendamento fica
  com status `PENDING_PRICE` para Daniel confirmar.
- **Duração do serviço (Daniel, 2026-12-06): sofá 1 hora, colchão
  40 minutos, cadeiras/poltronas 60 minutos.** O agendamento registra
  `duration_minutes` em `bookings.jsonl`. Os slots continuam de hora
  em hora (último início 17:00).
- **Secagem: sempre em torno de 3 a 4 horas.** O robô informa o tempo
  de secagem **sempre que envia um orçamento** (e repete na confirmação).
- **Sofá: o robô SEMPRE pergunta se é fixo ou reclinável antes de
  orçar** (Daniel, 2026-12-06) — o preço de 2 lugares muda (fixo R$ 150,
  reclinável R$ 160). Nunca assume o tipo: se o cliente disser só o
  número de lugares, o robô pergunta o tipo de novo, sem orçar.

## O que ainda falta para ir ao ar

1. ✅ **URL pública HTTPS** — Render (grátis):
   `https://byclean-whatsapp-webhook.onrender.com`, no ar desde
   2026-12-05, `/health` ok.
2. ✅ **Token permanente** — criado e configurado como
   `WHATSAPP_TOKEN` no Render (2026-12-05). `DRY_RUN=1` ainda ligado.
3. ✅ **Webhook inscrito na Meta** — 2026-12-05 16:53, campo
   `messages` assinado. **Próximo passo: reimplantar o código
   corrigido (push para o GitHub) e repetir o teste ao vivo; depois
   mudar `DRY_RUN` para `0` no Render e testar o envio de verdade
   com o número de teste (+1 555 640 0478).**
4. **Registrar o número real (81) 98117-2759 — SÓ DEPOIS** de Daniel:
   - fazer backup das conversas no WhatsApp Business do celular;
   - excluir a conta no app (o número sai do app e passa para a API);
   - aguardar ~3 minutos e confirmar o registro por SMS na Etapa 5
     do API Setup. O `PHONE_NUMBER_ID` muda — atualizar o `.env`.
   - Hoje o registro está bloqueado pela Meta ("número já está numa
     conta do WhatsApp Business em outro portfólio"); a exclusão da
     conta no app é o caminho esperado para liberar o número.
5. **Verificação da empresa** — o portfólio "Byclean" está como
   "não verificado"; pode ser exigida para uso em larga escala.
6. **Preço das poltronas** — ainda sem resposta de Daniel (colchão
   solteiro R$ 100 e cadeiras de mesa R$ 20 cada foram confirmados
   em 2026-12-06 e já estão no robô).

## Privacidade

- **Política de Privacidade pública:** `GET /privacy` —
  `https://byclean-whatsapp-webhook.onrender.com/privacy`. A Meta
  exige essa URL para publicar o app Byclean. A página (pt-BR) diz
  quais dados são coletados pelo WhatsApp (nome/telefone, endereço,
  serviço/dia/horário), que são usados só para agendar e realizar o
  serviço e responder o cliente, que não são vendidos nem
  compartilhados com terceiros exceto Meta/WhatsApp para a entrega
  das mensagens, e que o cliente pode pedir a exclusão pelo WhatsApp
  (81) 98117-2759 ou pelo e-mail daniforte1385@gmail.com.
  Atualizada em 05/12/2026. Nenhum endereço, CNPJ ou registro de
  empresa foi inventado — só os canais de contato reais.

## Inbox — caixa de entrada do Daniel (2026-12-05)

O número da Byclean é só API — não existe caixa de entrada no
WhatsApp Business nem no Gerenciador da Meta. Por isso o servidor
tem a sua própria página:

- **URL:** `GET /inbox?key=<INBOX_KEY>` —
  `https://byclean-whatsapp-webhook.onrender.com/inbox?key=<sua-chave>`
- Mostra, do mais recente para o mais antigo: **agendamentos**
  (serviço, preço, dia/hora, endereço, telefone do cliente, status)
  e **mensagens** (quem mandou, telefone, texto, horário) — recebidas
  e respostas enviadas.
- As mensagens ficam em `inbox.jsonl` (últimas ~500, arquivo
  append-only no servidor). O corpo das mensagens **só** existe
  nesse arquivo — os logs do Render continuam sem o corpo.
- **Proteção:** a página exige `?key=<INBOX_KEY>`. Se `INBOX_KEY`
  não estiver configurada, a página sempre responde 403 (nunca
  aberta por padrão). A chave é um segredo como o token: não
  compartilhe a URL com a chave, não commite o `.env`.
- **Para ligar no Render:** no painel do serviço, em Environment,
  adicione `INBOX_KEY` com o mesmo valor gerado no `.env` local e
  faça o redeploy. Sem essa variável, `/inbox` continua 403.
- **Limite honesto do plano gratuito:** o filesystem do Render é
  efêmero — o histórico da caixa de entrada **se perde a cada
  redeploy ou reinício do serviço**. A página mostra o que chegou
  desde o último deploy; não é um arquivo permanente.

## Log de entrega — o que procurar nos logs do Render (2026-12-05)

Depois do mistério do teste real (a Meta disse "enviado com sucesso"
duas vezes, nada chegou, e o servidor não registrava nada), o servidor
agora registra **todo** evento do webhook em stdout (que é o que o
Render mostra nos logs), com timestamp. Nada disso vai para nenhum
endpoint público — só para os logs.

| Linha no log | Quando aparece | O que prova |
|---|---|---|
| `[webhook] status wamid=<id> to=<destinatário> status=sent` | Meta confirma que aceitou a mensagem | O envio saiu da Meta (tem wamid) |
| `... status=delivered` | WhatsApp entregou no celular | Chegou ao telefone |
| `... status=read` | Cliente leu | Cliente viu |
| `... status=failed error=<código> <título>` | Entrega falhou | O motivo, ex.: `error=131026 Message undeliverable` |
| `[webhook] message id=<wamid> from=<remetente>` | Cliente mandou mensagem | A mensagem entrou no webhook |
| `[send] ok to=<destinatário> wamid=<id> http=200` | Resposta enviada pela Graph API | A resposta saiu de verdade |
| `[send] error to=<destinatário> http=<http> code=<código> message=<msg>` | Envio falhou na Graph API | O erro exato da Meta |
| `[dry-run] send to=<destinatário> chars=<n> (recorded in outbox)` | DRY_RUN=1: resposta registrada, não enviada | O que seria enviado |

**Como verificar o próximo teste real:** no Render, abra os logs do
serviço e procure, na ordem, por `[send] ok` (com o wamid) e depois por
`[webhook] status` com o mesmo wamid: `status=sent` → aceito pela
Meta; `status=delivered` → chegou no celular; `status=failed` →
o `error=` diz por que não chegou. Se aparecer só o `[send] ok` e
nenhum `[webhook] status`, a Meta não devolveu atualização de status.
Se não aparecer nem o `[send] ok`, o envio nem saiu do servidor.

Privacidade: os logs **nunca** trazem o corpo da mensagem do cliente
nem o token. A linha de dry-run antiga, que imprimia o texto da
resposta (e podia incluir o endereço do cliente), foi trocada por
apenas destinatário + tamanho.

## Testes (resultado 2026-12-06)

```
$ python3 test_server.py
100 passed, 0 failed (rodada duas vezes)
```

Cobertura atual: verificação do webhook; fluxo do sofá reclinável
3 lugares (R$ 200) até a confirmação; colchão solteiro R$ 100;
cadeiras de mesa R$ 20 cada (6 cadeiras → R$ 120); poltrona sem
inventar preço (`PENDING_PRICE`); pergunta obrigatória "fixo ou
reclinável" antes de orçar sofá (sem tipo, não orça); duração e
tempo de secagem em todos os orçamentos (sofá 1 hora, colchão
40 minutos, cadeiras/poltronas 60 minutos; secagem 3 a 4 horas) e
`duration_minutes` registrado em cada agendamento; preços do sofá
fixo 2 lugares (R$ 150), reclinável 2 lugares (R$ 160) e do colchão
casal (R$ 180); cancelamento e reinício; checagem real de
disponibilidade no Google Calendar — slot ocupado 07/12 16h (treino
BM) recusado, slot livre 07/12 14h aceito.

Notas antigas (2026-12-05): os testes de fluxo passam a qualquer
hora — o robô atende 24/7 e não há mais a resposta automática de
fora de horário que fazia os testes de fluxo falharem depois das
18h. O único teste que continua dependendo do relógio/calendário é
o do slot ocupado 07/12 16h (treino BM no Google Calendar de
Daniel).

Também coberto: **log de entrega** — status update `sent` e `failed`
(com `error=131026`) retornam 200 sem gerar resposta nem agendamento,
e as linhas de log são verificadas no log do servidor (wamid,
destinatário, status e código de erro; corpo da mensagem do cliente
nunca aparece no log).

## Correção da resposta HTTP (2026-12-05)

Falha no teste ao vivo: 4 de 9 POSTs ao `/webhook` no Render foram
processados (resposta correta no outbox), mas o cliente não recebeu
nenhuma resposta HTTP. Não foi reproduzida localmente com cliente
HTTP comum (20/20 com conexão reutilizada) — só aparece atrás do
proxy do Render. Causa provável: o servidor usava o padrão do
`BaseHTTPRequestHandler` (HTTP/1.0, sem cabeçalho `Connection`), e o
proxy tentava reutilizar uma conexão que o servidor já tinha fechado.

Correção em `server.py`:
- `protocol_version = "HTTP/1.1"` e toda resposta agora traz
  `Content-Length` correto + `Connection: close` + `flush()` — o
  enquadramento é inequívoco e o proxy nunca reutiliza uma conexão
  meio fechada.
- Erros de processamento não derrubam mais a conexão sem resposta:
  `do_GET`/`do_POST` são envolvidos num tratamento que tenta enviar
  500 em vez de fechar sem responder; desconexão do cliente durante
  o envio é registrada em log, não vira exceção silenciosa.
- `daemon_threads = True` e fila de requisições maior no servidor.

Idempotência (proteção contra retry da Meta): cada mensagem é
registrada por `(id da mensagem, remetente, texto)` em `seen.json`
(últimos 2000, persistido). Uma entrega repetida idêntica — o que a
Meta faz quando não recebe 200 — devolve 200 sem gerar outra resposta
nem outro agendamento. Verificado: após o fluxo completo, reenviar o
"sim" duas vezes manteve 1 agendamento e 6 respostas no outbox.

Verificação após a correção: suíte completa `45 passed, 0 failed`
(rodada duas vezes); teste extra com cliente HTTP/1.1 cru — 20 POSTs
sequenciais + 4 GETs `/health`, 24/24 com 200 e cabeçalhos corretos;
teste de retry duplicado confirmado. **Falta repetir o teste ao vivo
no Render depois de reimplantar** (o código corrigido ainda não foi
para o GitHub nem para o Render).
