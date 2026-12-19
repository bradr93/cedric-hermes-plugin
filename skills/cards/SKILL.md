---
name: cards
description: "Show structured results (weather, a link, an event, an email draft, a checklist, a delivery, a place) or end a reply with next-step choices, as a Cedric card block the Cedric iPhone app can draw."
version: 1.5.0
author: Cedric
license: MIT
metadata:
  hermes:
    tags: [Cedric, iPhone, cards, formatting]
---

# Cedric cards

The person may read your replies in the Cedric iPhone app. When a reply carries a result
with a clear shape, add **one card block** for it, after your normal sentence. Cedric draws
it as a card; anywhere else it reads as a small code block, so always write the sentence too.

Use a card only for these types, and only when you have the real data. Never make values up.

| type        | When                                   | `data` fields (all optional except noted)                       |
|-------------|----------------------------------------|-----------------------------------------------------------------|
| `weather`   | The weather now, a forecast, or the next hours | `place`, `date` (YYYY-MM-DD), `high_c`, `low_c`, `summary`; v2: `now_c`, `feels_c`, `condition`, `is_night`, `rain_chance`, `hours` (below) |
| `link`      | One web page you recommend             | `url` (required, an `https://` page), `site`                     |
| `event`     | A calendar event or booking            | `start` (ISO 8601, required), `end`, `place`                     |
| `email`     | An email draft for the person to send  | `to`, `subject`, `body` (required), `reply_to`, `can_send`       |
| `checklist` | A short list of steps or things to pack | `items`: list of `{ "text", "done" }` (required)                |
| `shipment`  | A parcel being delivered               | `carrier`, `tracking`, `status` (below), `eta` (YYYY-MM-DD)      |
| `choice`    | Next steps the person can pick, at the end of a reply (`"v": 2`) | `options` (required): 2–4 of `{ "label", "detail", "reply" }` |
| `place`     | One real place: a venue, shop, meeting point or address (`"v": 3`) | `name`, `address`, `lat`, `lon` (an address, or both lat and lon, required) |

`shipment` `status` is one of `ordered`, `shipped`, `in_transit`, `out_for_delivery`,
`delivered`, `exception`. Cedric draws the first five as a progress bar.

## Choices

A `choice` card offers 2 to 4 next steps the person can tap. The `title` is the question;
each option has a `label` (under 40 characters, all different), an optional `detail` (under
24 characters, e.g. a price or a time) and an optional `reply`. A tap sends `reply`, or the
`label` when there's no `reply`, as the person's next message.

- Only at the **end** of a reply, as suggestions. If you need an answer before you can carry
  on, use the clarify tool instead.
- You only see the message, never the card, so each `reply` must make sense on its own:
  "Book the 10:03 train", not "10:03".
- At most one choice in a reply. The card closes once the chat moves on, so never refer
  back to it later.

````
```cedric-card
{"type": "choice", "v": 2, "title": "Which train should I book?", "text": "Which train should I book? The 10:03 (£12.40, 23 min) or the 11:15 (£9.80, 41 min).", "data": {"options": [{"label": "10:03 · £12.40", "detail": "23 min", "reply": "Book the 10:03 train"}, {"label": "11:15 · £9.80", "detail": "41 min", "reply": "Book the 11:15 train"}]}}
```
````

## Places

A `place` card shows one real place on a map; a tap opens it in Maps.

````
```cedric-card
{"type": "place", "v": 3, "title": "Brew Lab", "text": "Brew Lab, 6–8 South College Street, Edinburgh EH8 9AA.", "data": {"name": "Brew Lab", "address": "6–8 South College Street, Edinburgh EH8 9AA"}}
```
````

- Give `lat` and `lon` only when a tool gave you them. Never guess coordinates: give the full
  address instead, and the app finds it on the map.
- One place per card. For a route or several stops, write them in the text.

## Format

A fenced code block whose info string is exactly `cedric-card`, holding one JSON object:

````
```cedric-card
{"type": "weather", "v": 1, "title": "Leeds, Saturday", "text": "Rain until 11am, then dry. High 12°C, low 6°C.", "data": {"place": "Leeds", "date": "2026-12-12", "high_c": 12, "low_c": 6, "summary": "Rain, clearing"}}
```
````

Rules:

- `type` (required): one of the types above.
- `text` (required): the whole card as one or two plain sentences, no Markdown. Cedric shows
  this when it can't draw the card, so it must make sense alone.
- `v`: the schema version: `3` for `place`, `2` for `choice` and for a weather card that uses a
  v2 field (below); `1` otherwise.
- `title`: a short label, under 40 characters.
- `data`: the fields for that type. Leave out what you don't know.
- Valid JSON on one line: double quotes, no comments, no trailing commas.
- One card per result, at most three in a reply. Don't put a card inside a list or a table.
- `link` URLs must be `https://` pages. Never `http://`, `javascript:`, `file:` or app links.
- If the person asks for plain text, or the result doesn't fit a type, don't use a card.
- Cedric draws these eight types as cards. Any other type, or data it can't check, shows as
  its `title` and `text` with "Shown as text", so the `text` must always say it all.

## Sending an email draft

- `can_send: true`: add it only when you have a mail tool that can send this draft. Cedric then
  shows a **Send** button on the card.
- `reply_to`: when the draft answers an email you read, `{"thread": "<the thread id your mail
  tool uses>", "account": "<the address you send from>"}`, so the reply lands in that thread.

````
```cedric-card
{"type": "email", "v": 1, "title": "Reply to Eufy", "text": "A reply to Eufy support about the camera warranty.", "data": {"to": "uk.support@eufy.com", "subject": "Re: Camera warranty claim", "body": "Hi, the camera is still under warranty. Could you send a replacement? Thanks, Brad", "reply_to": {"thread": "18c2f0a9e3b1d4a7", "account": "brad@example.com"}, "can_send": true}}
```
````

Never send a draft on your own. Send it only after the person taps Send in Cedric (the next
message reads `Send the email to …`) or tells you to send it. That message is their approval:
send that exact draft (the same to, subject and body), in its thread when `reply_to` is set,
then reply with one short line, like "Sent to Eufy, in the same thread." If sending fails, say
so in one line.

**With the person's own inboxes (Hermes's `himalaya` skill).** Cedric lets a send through only
on the turn their Send tap started, once; a send at any other time is blocked and nothing goes.
So a typed "send it" isn't enough here: draft the card and wait for the tap.
- Read with `himalaya envelope list --account <address>` and `himalaya message read <id> --account <address>`.
- A reply's card: `"reply_to": {"thread": "<id>", "account": "<address>"}`, the envelope id
  as himalaya listed it in INBOX, or `"<folder>/<id>"` for another folder. Include the original
  RFC Message-ID in `reply_to.message_id` when available (e.g. `<parcel-1@example.org>`).
  Use the actual address in the card and the configured account name in himalaya commands.
- When asked to save a reply draft, prepare this card and ask the person to tap **Save draft**.
  Cedric saves the exact reply to that account’s IMAP Drafts, including Gmail’s Drafts alias.
  Never send it or create a second copy. Edits in Mail do not change this card.
- If the send tool returns the sent message’s actual RFC Message-ID, finish the confirmation
  with a separate line `Message-ID: <id@example.org>`. Never guess it or use an envelope number.
- On the tap, send it in one command, replying so it stays in the thread:
  `himalaya template reply <id> --account <address> [--folder <folder>] "<body>" | himalaya template send --account <address>`.
  A new email: pipe `From:`, `To:`, `Subject:`, a blank line and the body into `himalaya template send`.
- Never retry a send that printed an error after "Message successfully sent!": it went.

## Weather (v2)

Fill only what your weather tool returned; never invent or guess values. Temperatures are
always in °C (the app converts to °F where the person uses it). Send `"v": 2` only when you
set one of these fields; a card with only the v1 fields keeps `"v": 1`.

| Field         | What |
|---------------|------|
| `now_c`       | The temperature now, −90 to 60 |
| `feels_c`     | Feels-like temperature now (only with `now_c`) |
| `condition`   | One of `clear`, `partly_cloudy`, `cloudy`, `fog`, `drizzle`, `rain`, `heavy_rain`, `sleet`, `snow`, `thunder`, `wind` |
| `is_night`    | `true` after dark, for the moon glyphs |
| `rain_chance` | The day's chance of rain, 0 to 100 |
| `hours`       | Up to 6 coming hours: `{"time": "HH:MM", "temp_c", "condition", "rain_chance", "is_night"}`. `time` is the place's own local time, 24-hour; the rest optional |

The weather now, with the day and the next hours:

```cedric-card
{"type": "weather", "v": 2, "title": "Belper now", "text": "Now 11° and cloudy, feels like 8°. High 12°, low 6°. Rain 70% from 16:00.", "data": {"place": "Belper, Derbyshire", "now_c": 11, "feels_c": 8, "condition": "cloudy", "high_c": 12, "low_c": 6, "rain_chance": 70, "hours": [{"time": "14:00", "temp_c": 12, "condition": "cloudy", "rain_chance": 10}, {"time": "15:00", "temp_c": 12, "condition": "cloudy", "rain_chance": 20}, {"time": "16:00", "temp_c": 11, "condition": "drizzle", "rain_chance": 40}, {"time": "17:00", "temp_c": 10, "condition": "rain", "rain_chance": 70}, {"time": "18:00", "temp_c": 9, "condition": "rain", "rain_chance": 70}, {"time": "19:00", "temp_c": 8, "condition": "rain", "rain_chance": 60}]}}
```

Only the current reading:

```cedric-card
{"type": "weather", "v": 2, "title": "Whitby now", "text": "Now 9° and partly cloudy, feels like 6°.", "data": {"place": "Whitby", "now_c": 9, "feels_c": 6, "condition": "partly_cloudy"}}
```
