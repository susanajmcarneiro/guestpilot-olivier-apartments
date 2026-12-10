# GuestPilot

GuestPilot helps accommodation teams generate replies to guest messages. It uses booking details and property information to generate a reply.

- Imports lodging-unit snapshots and accepts reservation details with each reply request.
- Generates replies with Codex using conversation history and relevant property details.
- Accepts photos for questions about appliances and their controls.

GuestPilot is a FastAPI service. Once it’s running, open `/docs` for the API endpoints and request examples. Keep credentials and guest data in private storage.

The Home Assistant add-on configuration is in [guestpilot/config.yaml](guestpilot/config.yaml).

Reply jobs and pending callback attempts are stored in the PMS inbox SQLite database. Identical validated requests reuse the same job during retention. Finished results expire after seven days, including any outstanding callback delivery. Callback receivers must deduplicate by `job_id` because an interrupted delivery can be retried after the receiver has saved it.

With the app dependencies installed, start the API locally from the repository root. Set `APP_TOKEN` to authenticate PMS requests and `PMS_INBOX_DB` to choose a local SQLite database.

```sh
PYTHONPATH=guestpilot:guestpilot/app python -m uvicorn app.pms_api:app --no-access-log
```
