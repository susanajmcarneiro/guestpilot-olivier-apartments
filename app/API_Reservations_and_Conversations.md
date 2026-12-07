# Draft reply API for OutSystems

The Draft reply button sends one conversation and the booking facts needed to answer the guest. The Raspberry Pi runs the same reply generator as the local app. OutSystems displays the returned draft in the reply box for staff to review and send.

## Create a job

Send a POST request to `/api/v1/pms/draft-jobs` with these headers.

```http
Authorization: Bearer <shared-secret>
Content-Type: application/json
```

All examples use fictional data. Keep the capital M in `Messages` to match the historical export.

```json
{
  "conversation_id": 1001,
  "booking_id": 2001,
  "booking": {
    "apt_id": "LxAug5",
    "arrival": "2027-01-11",
    "departure": "2027-01-15",
    "n_guests": 2,
    "n_children": 0
  },
  "Messages": [
    {"message_id": "msg-01", "sender": "H", "text": "Let us know if you have any questions."},
    {"message_id": "msg-02", "sender": "G", "text": "Does the apartment have a washing machine?"}
  ]
}
```

| Field | Rule |
|---|---|
| `conversation_id`, `booking_id`, `message_id` | Reuse the stable IDs in OutSystems. The API accepts integers and strings up to 200 characters. Keep the representation consistent. |
| `booking.apt_id` | Use the apartment code from the inventory. |
| `booking.arrival`, `booking.departure` | Required local dates, YYYY-MM-DD. |
| `booking.n_guests`, `booking.n_children` | Optional counts. `n_guests` includes the children. Omit unknown counts. |
| `Messages` | Send up to 30 messages in chronological order through the latest guest message. `G` is the guest and `H` is the host. The last sender must be `G`. Send unique IDs within the conversation. |
| `Messages[].text` | Original text, up to 4,000 characters per message. Omit empty messages unless they correspond to the final guest photo being submitted. |

Send the apartment code and booking facts for the stay. The Pi queries the apartment inventory. Reserve guest names and dates of birth from the booking export for workflows that require them.

For a photo, POST to `/api/v1/pms/draft-jobs/photo` with the same authorization header and a multipart body. Use the field `request_json` for the JSON above and `photo` for the actual JPEG, PNG or WebP file from the final guest message. Limit the photo to 10 MiB and 32 megapixels. The final guest message can have a caption or omit `text`. This route supports one photo per draft request.

## Retrieve the draft

A successful POST returns HTTP 202. Save the `job_id`.

```json
{
  "job_id": "b9cbbd77-4ee9-471d-8890-b52d4c589f02",
  "conversation_id": 1001,
  "booking_id": 2001,
  "reply_to_message_id": "msg-02",
  "status": "queued"
}
```

Poll `GET /api/v1/pms/draft-jobs/{job_id}` using the same bearer token. A five-second interval is a reasonable starting point. Use a timer or background action so the screen can remain responsive. Keep the button disabled for that conversation while it has a pending job.

When the status is `completed`, take `draft.text` and place it in the host reply box. Check that the open conversation and latest message still match `conversation_id` and `reply_to_message_id` before inserting it. Display `staff_note` separately to staff if the screen has room.

```json
{
  "job_id": "b9cbbd77-4ee9-471d-8890-b52d4c589f02",
  "conversation_id": 1001,
  "booking_id": 2001,
  "reply_to_message_id": "msg-02",
  "status": "completed",
  "draft": {"sender": "H", "text": "Yes, there’s a washing machine in the apartment."},
  "staff_note": "Foram consultados dados da folha de cálculo do apartamento."
}
```

| Result | Handling |
|---|---|
| `queued`, `running` | Keep polling. |
| `failed` | Stop polling and allow the staff member to retry. The response includes `error_code`. |
| GET HTTP 404 | The job is no longer available. Let the staff member start a new draft. |
| HTTP 401 | Check the bearer secret in the OutSystems server configuration. |
| HTTP 422 | Check the IDs, dates, message text, and final sender. |
| HTTP 429 | The Pi is busy. Wait before enabling another attempt. |

Store the shared secret on the OutSystems server and call both routes from the server. The Pi processes one draft at a time and retains completed jobs in memory for up to one hour. Restarting the process clears outstanding jobs and results. A draft can be requested again after a restart. Validate the integration using requests sent from the OutSystems server.
