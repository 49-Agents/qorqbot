# Setting up WhatsApp

Ask Ordubashy to link WhatsApp, or press Link a phone here. Then scan the code with WhatsApp on your phone: Settings, Linked devices, Link a device.

WhatsApp is linked to the owner's phone like WhatsApp on a second device. Everything runs on this computer.

1. Start it with `extensions_setup` (action `start`). Nothing is linked yet and nothing contacts WhatsApp until the owner
   scans the code.
2. Ask the owner to open Settings, Connections and find WhatsApp. They press Link a phone, and the card shows a code that
   changes every few seconds and stops after a few minutes.
3. On their phone the owner opens WhatsApp, then Settings, then Linked devices, then Link a device, and points the phone at
   the code. Scanning is the owner's own step: you cannot do it for them. Never ask for the code or a screenshot of it.
4. After the scan Qorqbot finishes by itself. You get a message when WhatsApp is linked; then `whatsapp_read` is available
   to you, and any message you propose with `whatsapp_send` is sent only after the owner approves it.
5. If the code ran out before it was scanned, the card says so. Start again with `extensions_setup`, or ask the owner to
   press Link a phone again.
