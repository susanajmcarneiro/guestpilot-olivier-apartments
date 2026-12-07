# Integração da caixa de mensagens

Copie guest_api.py para a pasta pms_draft_api da aplicação existente, ao lado de pms_connection.py e draft_api.py da atualização para o Raspberry Pi. Este ZIP depende desses módulos. Para arrancar a aplicação com as três novas rotas, use o ambiente virtual e a configuração que já utiliza para o serviço.

```bash
python -m uvicorn guest_api:app --host 127.0.0.1 --port 8765 --workers 1
```

Se o serviço arrancar automaticamente no Pi, altere pms_connection:app para guest_api:app no comando de arranque e reinicie o serviço. O Swagger está em /docs. O servidor OutSystems usa o endereço HTTPS configurado para o Pi. Envie o mesmo cabeçalho Authorization com o valor Bearer seguido de um espaço e do token do serviço. Envie o corpo como application/json. Recomenda-se UTF-8. A API também lê os ficheiros históricos em Windows-1252.

## 1. POST /api/v1/pms/units

Envie a estrutura apartments do JSON de exemplo. A chave de cada entrada é o código do apartamento e o valor é um objeto com as características dessa unidade. Também pode enviar uma lista de objetos com apt_id. Se a folha online já contém as características, basta enviar os códigos nesta lista. O código deve corresponder exatamente ao da folha. A API aproveita os campos de alojamento autorizados em draft_api.APARTMENT_FIELDS, incluindo parking, apt_address, checkin_from e checkout_by. O inventário e os manuais continuam a ser consultados pelo gerador habitual.

## 2. POST /api/v1/pms/bookings

Envie a lista do ficheiro OlivierAptsBookings, mantendo booking_id, apt_id, arrival, departure e guests. As datas têm o formato AAAA-MM-DD. A API conta os hóspedes da lista e guarda o número, as datas e a ligação à unidade. Os nomes e as datas de nascimento ficam fora da base de dados de respostas.

Ambos os carregamentos devolvem processed com o número de registos aceites. Cada registo substitui os dados anteriores do mesmo identificador. Envie todos os campos atuais dos registos alterados. Os identificadores ausentes do lote conservam os seus dados. Um erro de validação rejeita o lote inteiro. A base de dados pms_inbox.sqlite3 fica junto de guest_api.py. Pode escolher outro caminho persistente com PMS_INBOX_DB.

## 3. POST /api/v1/pms/conversations/draft

Envie uma conversação do ficheiro OlivierAptsReservations, como objeto ou lista com um único objeto. Preserve conversation_id, booking_id e Messages (M maiúsculo). Cada mensagem mantém message_id, sender e text. G significa hóspede e H significa equipa. Envie as mensagens por ordem cronológica, terminando na pergunta do hóspede. Para simular um momento do histórico, corte a conversa imediatamente após essa pergunta. A API usa até às 30 mensagens com texto mais recentes. A última precisa de texto. O formato dos ficheiros enviados não contém dados de imagem. Para fotografias, a rota multipart anterior /api/v1/pms/draft-jobs/photo mantém o seu contrato próprio.

O servidor encontra a reserva pelo booking_id e o apartamento pelo apt_id da reserva. Devolve HTTP 200 com conversation_id, booking_id, reply_to_message_id, draft (objeto com sender igual a H e text) e staff_note em português de Portugal. Apresente draft.text na caixa de edição da conversa e staff_note apenas à equipa. Antes de inserir a proposta, verifique se a conversa aberta e a última mensagem ainda correspondem aos identificadores devolvidos.

O pedido fica aberto enquanto o gerador prepara a proposta. Configure o cliente e o encaminhamento HTTPS para aguardarem a geração. A interface pode mostrar “A preparar resposta…” entretanto. A equipa revê e envia pelo botão de envio habitual.

401 indica credencial inválida, 404 indica reserva ou unidade por carregar e 422 indica um pedido inválido. Consulte o campo detail da resposta. O gerador pode devolver 502, 503 ou 504 em caso de falha ou demora.
