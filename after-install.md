**Cedric plugin installed.** Next:

1. Turn it on for your other bots too: `hermes cedric enable-all`
2. Restart Hermes: `hermes gateway restart`
3. Open Cedric on your iPhone. It tells this plugin which address it uses, so there's nothing to type.

**Why step 1:** Hermes turns plugins on per bot (each bot is a profile), so this install covers
only the profile it ran in. `enable-all` copies this same version into every other bot. The app
can do it for you too: a bot's Made tab offers "Turn on for all bots". See which bots have it
with `hermes cedric status`.

To let bots read your own inboxes, open Cedric → Settings → Email → Let bots work in my inbox.
It installs himalaya and keeps the app password as a Hermes secret.

To add another iPhone, run `hermes cedric pair` and scan the QR code.
