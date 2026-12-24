Ask Ordubashy to connect Fastmail. You make one API token in Fastmail, with mail and sending access that is not read-only, and
he hands it to Qorqbot, which checks it with Fastmail and keeps it privately. Nothing is read or sent until then, and an email is
sent only after you approve it.

# Setting up Fastmail

Fastmail has no tools for anyone until it is connected; this set-up goes through `extensions_setup`.

1. Ask the owner whether they want their Fastmail mail connected. Check `extensions_setup` with action `status` first: it says
   whether Fastmail is already ready.
2. The token is made in Fastmail, under Settings, Privacy & Security, Integrations, as a new API token. It must allow mail and
   email submission and must not be read-only. Either the owner makes it and gives it to you, or you make it in the agent browser
   once the owner is signed in to Fastmail there. Ask the owner for nothing but the login or code Fastmail asks for.
3. Hand the token in with `extensions_setup`: action `give`, field `api_token`. Qorqbot checks it with Fastmail, keeps it in
   Fastmail's private folder and gives Ordubashy the Fastmail tools. A token Fastmail does not accept, or one that is read-only, is
   refused with one sentence; make a new token and give it again.
4. Check `extensions_setup` with action `status`. Say Fastmail is connected only when it says so, in one line.
5. Never repeat the token in chat, notes, tasks or files. Disconnecting removes it from Qorqbot; it stays valid at Fastmail until
   the owner deletes it there, so tell them to.
