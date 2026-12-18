# GuestPilot

GuestPilot helps accommodation teams generate replies to guest messages. It uses booking details and property information to generate a reply.

- Imports lodging-unit snapshots and accepts reservation details with each reply request.
- Generates replies with Codex using conversation history and relevant property details.
- Accepts photos for questions about appliances and their controls.

GuestPilot is a FastAPI service. Once it’s running, open `/docs` for the API endpoints and request examples. Keep credentials and guest data in private storage.

The Home Assistant add-on configuration is in [guestpilot/config.yaml](guestpilot/config.yaml).

Replies and callback attempts survive restarts. Identical requests reuse the same reply ID during retention. Finished results expire after seven days, including any outstanding callback delivery. Callback receivers must deduplicate by `reply_id` because an interrupted delivery can be retried after the receiver has saved it.

The API rejects invalid credentials before reading request bodies. The total JSON limit defaults to 32 MiB for `Chatbot_CreateReply` and stays at 8 MiB for `SetLodgingUnits`. Configure the reply limit with `reply_body_limit_mib` in the Home Assistant add-on or `GUESTPILOT_REPLY_BODY_MIB` when running directly. Both settings take a positive integer in MiB and apply when GuestPilot starts. Declared and streamed bodies above the limit return HTTP 413.

Keep 32 MiB as the starting point on the Raspberry Pi. The API accepts up to 20 MiB of decoded photos per reply, which needs about 26.7 MiB as Base64. That leaves roughly 5.3 MiB for JSON and text at the default. Increase the limit only if measured valid requests need it, and check the reverse-proxy limit and memory usage with concurrent uploads. The server buffers accepted JSON and can hold several representations of it while parsing and processing. The limit caps one request's wire bytes.

Conversation history has no fixed message count. Image limits apply independently: 30 photos per request, 10 MiB and 32 megapixels per individual photo, and 20 MiB of decoded photos in total. The reply receives every accepted message with text or a photo, and the model has its own context limit. Dashboard transcripts expire with completed results after seven days.

## Test locally on a Mac

From the repository root, use Python 3.13 and the project virtual environment. The commands below create a temporary configuration, fresh SQLite databases, and separate Codex credentials. The local server binds to loopback on port 8765.

```sh
test -x .venv/bin/python || python3.13 -m venv .venv
.venv/bin/python -m pip install -r guestpilot/requirements.txt

GP_TEST_DIR="$(mktemp -d /tmp/guestpilot-mac.XXXXXX)"
mkdir -p "$GP_TEST_DIR/codex"
chmod 700 "$GP_TEST_DIR/codex"
printf '%s\n' 'cli_auth_credentials_store = "file"' > "$GP_TEST_DIR/codex/config.toml"
(
  umask 077
  cat > "$GP_TEST_DIR/test.env" <<EOF
export CODEX_HOME='$GP_TEST_DIR/codex'
export PMS_INBOX_DB='$GP_TEST_DIR/inbox.sqlite3'
export PMS_INFO_DB='$GP_TEST_DIR/apartment_info.sqlite3'
export PMS_GUIDES_DB='$GP_TEST_DIR/apartment_guides.sqlite3'
export PLAYWRIGHT_BROWSERS_PATH='$GP_TEST_DIR/browsers'
export APP_TOKEN='$(.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))")'
export GUESTPILOT_DASHBOARD_TOKEN='$(.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))")'
export PMS_CALLBACK_URL='' PMS_CALLBACK_TOKEN=''
export GOOGLE_APPLICATION_CREDENTIALS='' PMS_GOOGLE_SHEET_ID='' PMS_SYNC_GOOGLE_SHEET=0
export PMS_OLLAMA_URL='' PMS_CHROMIUM=''
EOF
)
. "$GP_TEST_DIR/test.env"
printf 'Test configuration: %s/test.env\nDashboard token: %s\n' "$GP_TEST_DIR" "$GUESTPILOT_DASHBOARD_TOKEN"
PYTHONPATH=guestpilot:guestpilot/app .venv/bin/python -m uvicorn app.pms_api:app --host 127.0.0.1 --port 8765 --no-access-log
```

Open [the local dashboard](http://127.0.0.1:8765/ops) and paste the printed dashboard token into **Token do painel**. The browser sends the bearer header for you. The separately generated `APP_TOKEN` is for the integration API and Swagger **Authorize**.

The panel and validation work before signing in to Codex. For real reply generation, source the printed `test.env` path in a second terminal and sign in with ChatGPT using the Codex CLI. The same terminal can import a synthetic lodging unit and submit a synthetic message. The reply appears under **Conversas e respostas**, where **Atualizar** refreshes its status.

```sh
. /tmp/guestpilot-mac.XXXXXX/test.env  # Replace with the printed path
codex login
codex login status

curl --fail-with-body -sS http://127.0.0.1:8765/api/v1/SetLodgingUnits \
  -H "Authorization: Bearer $APP_TOKEN" -H 'Content-Type: application/json' \
  --data '[{"PropertyCode":"MAC-01","CheckInHour":"15:00:00","CheckOutHour":"11:00:00","Parking_IsAvailableFrom":null,"Parking_IsAvailableTo":null,"Address":"Rua de Exemplo","AddressApt":"","PostCode":"1000-001"}]'

curl --fail-with-body -sS 'http://127.0.0.1:8765/api/v1/Chatbot_CreateReply?conversation_id=mac-test&booking_id=test-booking&apt_id=MAC-01&n_guests=2&arrival=2027-01-02T00:00:00Z&departure=2027-01-04T00:00:00Z' \
  -H "Authorization: Bearer $APP_TOKEN" -H 'Content-Type: application/json' \
  --data '{"Messages":[{"message_id":"M1","sender":"G","text":"What time is check-in?"}]}'
```

The test configuration disables callback delivery and Google Sheets sync. Stop the local server with Ctrl+C. To use the same test data again, source the same `test.env` before restarting the server.

## Run the regression tests

From the repository root, with the dependencies installed in `.venv`:

```sh
PYTHONPATH=guestpilot:guestpilot/app .venv/bin/python -m unittest discover -s guestpilot/tests -v
```

The tests use temporary databases and simulated replies. They do not need a Codex login or a connection to the PMS.

## Painel de operação

Na configuração do add-on, define `dashboard_token` com um segredo exclusivo de pelo menos 32 caracteres. Abre `/ops` no endereço HTTPS do GuestPilot e cola esse token no campo **Token do painel**. No Mac, a opção equivalente é a variável `GUESTPILOT_DASHBOARD_TOKEN`. Para pedidos diretos aos endpoints do painel, usa `Authorization: Bearer <dashboard_token>`.

Em **Conversas e respostas**, abre uma conversa para veres as mensagens do hóspede e do anfitrião, a resposta gerada e as notas da equipa. O painel indica o número de fotos enviadas. Os ficheiros das fotos seguem o ciclo de processamento da resposta. O texto fica disponível para novos pedidos e expira juntamente com o resultado ao fim de sete dias após a conclusão.

Escolhe as últimas 24 horas ou os últimos 7 dias. Clica em **Falhas** para ver os pedidos rejeitados, as falhas de geração e as falhas finais de envio. Cada tentativa de envio fica no **Diagnóstico técnico**, sem aumentar o total se o envio acabar por ter sucesso. **Enviadas ao OutSystems** indica confirmação por callback. O envio ao hóspede é uma etapa separada.

### Inspecionar pedidos rejeitados

- Em **Falhas**, clica em **Ver detalhes**. No diagnóstico técnico, usa **Ver pedido**. Clica em **Recolher** para fechar.
- Em **Pedido original do PMS**, consulta os parâmetros da URL, o corpo JSON e até oito erros de validação. Usa **Copiar JSON** em cada bloco. A cópia preserva os nomes e tipos recebidos antes da validação. O painel substitui as fotos em Base64 pelo seu tamanho e assinala cortes. Para JSON ilegível mostra apenas a estrutura dos primeiros 8192 bytes, com valores ocultos.
- A lista conserva a ordem e as datas enviadas. O destaque final indica a última posição da lista. Se a validação identificar um anfitrião como autor da mensagem mais recente, o painel assinala também essa posição.
- **Privacidade** · Só o detalhe autenticado mostra a conversa. O painel oculta ligações, credenciais reconhecidas e contactos detetados. A filtragem automática não garante a remoção de todos os dados pessoais. Não envies credenciais nas mensagens.
- **Anexos** · Até quatro miniaturas JPEG por pedido, com 160 píxeis de lado máximo. Só se processam imagens locais até 512 KiB de Base64, 2 megapíxeis e 4096 píxeis por lado. As restantes contam como anexos sem miniatura.
- **Limites do diagnóstico** · Até 1000 mensagens, 65 536 caracteres por texto e 512 KiB por pedido. O painel indica omissões e conserva a posição final. Estes limites não restringem a API.
- **Retenção** · Até sete dias ou 10 000 eventos. As conversas rejeitadas ocupam até 32 MiB no total. Ao atingir o limite, as mais antigas deixam de estar disponíveis.
- **Sem histórico** · A cópia do pedido só existe para novas falhas autenticadas de Chatbot_CreateReply a partir da versão 1.0.18. Respostas 401, 403 e 413 ficam sem cópia. Se usares um painel assinado anterior, abre `/ops?bundled=true` para ver o painel incluído na versão.

Consulta o [guia de atualização do painel no Mac](DASHBOARD.md) para publicar uma interface assinada sem reconstruir a imagem.

As notas da equipa podem incluir sugestões de tarefas. A confirmação, atribuição e execução cabem à equipa.
