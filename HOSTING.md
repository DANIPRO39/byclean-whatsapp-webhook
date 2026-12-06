# Byclean — hospedagem do webhook (opção hospedada, sem túnel)

Alternativa ao túnel local: hospedar o servidor do webhook num host com
HTTPS público. Host escolhido: **Render — Web Service gratuito**.
Nada foi criado, nenhuma conta foi aberta e nada foi implantado aqui:
estes arquivos só deixam o deploy pronto para ser feito.

## Por que o Render

- Deploy direto de um repositório Git, com URL pública HTTPS gerenciada
  (`https://byclean-whatsapp-webhook.onrender.com` — o nome exato é
  confirmado na criação do serviço).
- Plano gratuito, sem cartão, para testar com o número de teste.
- O servidor é Python 3 puro, sem dependências — o build é só
  `pip install -r requirements.txt` e o start é `python3 server.py`.
- O Render atribui a porta em runtime pela variável `PORT` e o servidor
  precisa ouvir em `0.0.0.0` — por isso `server.py` agora lê `HOST`
  (padrão local `127.0.0.1`; no Render, `HOST=0.0.0.0` via `render.yaml`).

## Arquivos preparados (nesta pasta `backend/`)

| Arquivo | O quê |
|---|---|
| `render.yaml` | Blueprint do Render: serviço web, plano free, build/start, health check em `/health`, variáveis não secretas. Segredos marcados com `sync: false` — **nunca** vão no arquivo, só no painel. |
| `requirements.txt` | Vazio de propósito (só stdlib). Existe para o comando de build do Render. |
| `.gitignore` | Impede commitar `.env`, `state.json`, `bookings.jsonl`, `outbox.jsonl` e `bin/`. |
| `server.py` | Alteração mínima: agora lê `HOST` do ambiente (antes só `127.0.0.1`, o que não funcionaria no Render). |
| `HOSTING.md` | Este guia. |

## Limites do plano gratuito — leia antes de ir ao ar

- **O serviço dorme após 15 minutos sem tráfego e leva cerca de 1 minuto
  para acordar.** A primeira mensagem de um cliente depois de um período
  parado pode demorar ou a Meta pode tentar reenviar o webhook.
  O próprio Render diz para não usar o plano gratuito em produção.
- **Disco efêmero:** `state.json` (conversas em andamento),
  `bookings.jsonl` (agendamentos) e `outbox.jsonl` são apagados a cada
  redeploy, reinício ou "acordar" do serviço. No plano gratuito não há
  disco persistente. Ou seja: **não confie só no arquivo de agendamentos
  no Render** — os agendamentos precisam ser conferidos no WhatsApp /
  no Google Calendar por Daniel ou pelo Muso, e um armazenamento
  persistente (banco de dados) é um passo futuro antes de uso em larga
  escala.
- **750 horas de instância por mês** por workspace (suficiente para um
  serviço; tempo parado não consome).
- **Sem checagem de calendário no Render:** o servidor usa o CLI
  `hatch_gws_cli`, que só existe na VM do Muso. Por isso o `render.yaml`
  já vem com `CALENDAR_ENABLED=0`: o servidor **só registra** o
  agendamento; a disponibilidade no Google Calendar precisa ser
  confirmada separadamente (por Daniel ou pelo Muso) até que uma
  integração de calendário via API seja adicionada. Não ligue
  `CALENDAR_ENABLED=1` no Render — a checagem falharia e os agendamentos
  ficariam como `PENDING_CALENDAR`.
- **Para produção, o passo recomendado é o plano Starter (US$ 7/mês)**,
  que não dorme. O gratuito serve para testar o webhook com o número
  de teste e validar o fluxo de ponta a ponta.

## Passo a passo — o que Daniel (ou o agente) precisa fazer

### 1. Colocar o código num repositório Git

O Render só implanta a partir de um repositório Git (GitHub ou GitLab).

1. Criar um repositório novo no GitHub (pode ser privado), por exemplo
   `byclean-whatsapp-webhook`.
2. Subir **só a pasta `backend/`** como raiz do repositório:
   `server.py`, `test_server.py`, `render.yaml`, `requirements.txt`,
   `.gitignore`, `README.md`, `HOSTING.md`.
3. **Nunca** subir o `.env` (ele tem o `VERIFY_TOKEN` gerado
   localmente), nem `state.json`, `bookings.jsonl`, `outbox.jsonl`.
   O `.gitignore` desta pasta já bloqueia esses arquivos — confira com
   `git status` antes do primeiro commit.

### 2. Criar a conta e o serviço no Render

1. Abrir [dashboard.render.com](https://dashboard.render.com) e criar
   uma conta (e-mail + senha, ou login com GitHub). O plano gratuito
   não pede cartão.
2. Clicar em **New → Web Service** (ou **New → Blueprint** para usar o
   `render.yaml` — o Blueprint lê o arquivo e já preenche quase tudo).
3. Conectar o repositório do passo 1 e escolher a branch (ex.: `main`).
4. Se for criação manual (sem Blueprint), preencher:
   - **Name:** `byclean-whatsapp-webhook`
   - **Region:** Oregon (ou a mais próxima)
   - **Branch:** `main`
   - **Runtime:** Python 3
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python3 server.py`
   - **Instance Type:** Free
5. Clicar em **Create Web Service** e aguardar o primeiro deploy
   (o log mostra o servidor subindo). A URL pública aparece no topo
   do painel do serviço, algo como
   `https://byclean-whatsapp-webhook.onrender.com`.

### 3. Configurar as variáveis de ambiente no Render

No painel do serviço, aba **Environment → Add Environment Variable**:

| Variável | Valor |
|---|---|
| `VERIFY_TOKEN` | O token já gerado localmente no `.env` da VM (copiar o valor do arquivo `backend/.env` — **não** compartilhar por chat nem commitar). O mesmo valor vai no painel da Meta no passo 4. |
| `WHATSAPP_TOKEN` | Token permanente de usuário do sistema — **ainda não existe**. Deixar vazio enquanto testa em dry-run; preencher só quando o token for criado no Meta Business Settings. Sem ele, o servidor não envia nada de verdade. |
| `PHONE_NUMBER_ID` | `1549699304885003` (número de teste; já está no `render.yaml`). Trocar pelo ID do número real **só depois** que o (81) 98117-2759 for registrado na API. |
| `WABA_ID` | `1759861429480256` (já está no `render.yaml`). |
| `CALENDAR_ENABLED` | `0` (já está no `render.yaml` — ver limites acima). |
| `DRY_RUN` | `1` enquanto testa (já está no `render.yaml`). Mudar para `0` no painel só depois do passo 4 e com `WHATSAPP_TOKEN` preenchido. |
| `HOST` | `0.0.0.0` (já está no `render.yaml`). |
| `TZ` | `America/Recife` (já está no `render.yaml`). |

Salvar as variáveis — cada salvamento reinicia/reimplanta o serviço.

### 4. Verificar a URL pública (antes de tocar na Meta)

```bash
# 1. Saúde do serviço (deve responder "ok"):
curl https://byclean-whatsapp-webhook.onrender.com/health

# 2. Verificação do webhook com o token CORRETO
#    (use o mesmo VERIFY_TOKEN do painel; o challenge é devolvido):
curl "https://byclean-whatsapp-webhook.onrender.com/webhook?hub.mode=subscribe&hub.verify_token=<SEU_VERIFY_TOKEN>&hub.challenge=abc123"
# -> responde "abc123"

# 3. Verificação com token ERRADO (deve dar 403):
curl "https://byclean-whatsapp-webhook.onrender.com/webhook?hub.mode=subscribe&hub.verify_token=token-errado&hub.challenge=abc123"
# -> 403 "verification failed"
```

Se o passo 2 não devolver o challenge, confira no log do Render se o
serviço subiu e se o `VERIFY_TOKEN` do painel é o mesmo usado no `curl`.
Na primeira chamada após 15 minutos parado, espere ~1 minuto (cold start
do plano gratuito) e tente de novo.

### 5. Inscrever o webhook na Meta

No Meta for Developers, app **"Byclean"** → WhatsApp → API Setup →
**Webhook** (Etapa 3):

1. **Callback URL:** `https://byclean-whatsapp-webhook.onrender.com/webhook`
2. **Verify token:** o mesmo `VERIFY_TOKEN` do passo 3.
3. Clicar em **Verify and save** — a Meta faz o GET de verificação
   (igual ao teste do passo 4). Se der erro, volte ao passo 4.
4. Depois de verificado, clicar em **Manage** e inscrever o campo
   **`messages`** (é ele que entrega as mensagens de clientes).
5. Testar com o número de teste (+1 555 640 0478): enviar uma mensagem
   para ele e conferir a resposta do fluxo (em `DRY_RUN=1`, nada é
   enviado de verdade — as respostas ficam registradas; para enviar de
   verdade, preencha `WHATSAPP_TOKEN` e mude `DRY_RUN` para `0`).

### 6. Só depois: o número real

Nada muda no deploy para o número real, exceto a variável
`PHONE_NUMBER_ID` no painel do Render (passa a ser o ID do
(81) 98117-2759, que só aparece quando ele for registrado). O registro
do número real continua dependendo de Daniel: backup das conversas no
app WhatsApp Business do celular, exclusão da conta no app, esperar
~3 minutos e registrar na Etapa 5 do API Setup. Ver `README.md`.

## Opção reserva (fallback): Fly.io

Se o Render não servir (ex.: o cold start de 1 minuto for inaceitável
mesmo para teste), a alternativa simples é o **Fly.io**: também aceita
deploy de um app Python com HTTPS público (`fly launch` + `fly deploy`),
tem volume persistente pequeno e máquinas que podem ficar sempre ligadas
— mas o menor app sempre ligado custa a partir de ~US$ 2/mês e o fluxo
de deploy é por CLI, menos amigável que o painel do Render. Não foi
preparado nenhum arquivo para o Fly.io aqui; seria um segundo passo se
o Render for descartado.

## O que ainda falta (não depende da hospedagem)

1. **Token permanente (`WHATSAPP_TOKEN`)** — criar no Meta Business
   Settings (usuário do sistema). Sem ele, nada é enviado de verdade.
2. **Inscrição do webhook na Meta** (passo 5 acima) e teste com o
   número de teste.
3. **Registro do (81) 98117-2759** — só após backup + exclusão da conta
   no app do celular (ver `README.md`).
4. **Preço das poltronas** — ainda sem resposta de Daniel (colchão
   solteiro R$ 100 e cadeiras de mesa R$ 20 cada foram confirmados
   em 2026-12-06 e já estão no robô).
5. **Verificação da empresa** no portfólio "Byclean" (hoje "não
   verificado") — pode ser exigida para uso em larga escala.
6. **Persistência + calendário na nuvem** (futuro): banco de dados para
   agendamentos/conversas e integração de calendário via API do Google,
   para o servidor hospedado não depender da VM do Muso.
