Ask Ordubashy to connect Google. You approve one card, he makes a Google app in your own Google account, and you sign in to
Google yourself in the live browser view; nobody types a password. Gmail and Google Calendar both come with it, and an email
is sent only after you approve it.

# Setting up Google

The two set-up tools, `google_setup_start` and `google_setup`, are yours from the start, before Google is ready; the Gmail tools
come once it is connected.

1. Ask the owner whether they want Gmail and Google Calendar connected. Check `google_setup` with action `status` first: it
   says whether set-up is already under way and what to do next.
2. Call `google_setup_start`. The owner approves the one card. Nothing is made in Google before that.
3. Follow the steps in its result in the agent browser: a Personal Google Cloud app, a Desktop OAuth client, the Gmail API
   and the Google Calendar API switched on, and the client id and secret taken from the dialog Google shows once. Work the
   pages out yourself and ask the owner nothing more than to sign in to Google when Google asks.
4. Call `google_setup` with action `connect`, the client id and the client secret. Open the Google address it returns in the
   agent browser and approve every permission yourself; the owner approved this on the card. Qorqbot finishes by itself.
5. Check `google_setup` with action `status`. Say Google is connected only when it says so, in one line with the address.
6. For another Google account do the same again from step 2, signed in to that account in the agent browser: it needs its own
   Google app. The accounts that are connected already go on working.
7. Never repeat the client secret in chat, notes or files. If the owner cannot make a Google app, or their organisation blocks
   it, say so in one line and do not look for a way round.
