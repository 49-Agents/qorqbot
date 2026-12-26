"""Every fixed text of the Google set-up: tool descriptions, the Signoff card, the instructions Ordubashy follows, the notices.

Existing installations do not receive changed seed text on an update, so everything Ordubashy needs to run the set-up is in
the two tool descriptions and in ``INSTRUCTIONS`` (returned after the owner's approval and by ``google_setup`` ``status``
while set-up is open); the set-up skill is only a pointer. No text here names a click path inside Google's pages: Ordubashy
works those out. None carries an app id, a secret or a code; only the card's own lines name the owner's connected addresses.
"""

START_TOOL = "google_setup_start"
SETUP_TOOL = "google_setup"

START_DESCRIPTION = (
    "Ordubashy only. Ask the owner, once, to approve setting up Google: you make a Google app in the owner's Google "
    "account, accept Google's API terms for it and give Qorqbot access to read and send Gmail and to read and change "
    "Google Calendar. The owner decides on one card; nothing else is asked during set-up. After approval the result "
    "says what to do next (also in google_setup status). Another Google account is added the same way; the connected ones "
    "stay. Takes no arguments.")

SETUP_DESCRIPTION = (
    "Ordubashy only. Connect the owner's Google when the owner asks. status: where set-up stands, and what to do next "
    "while it is open. After google_setup_start is approved, make the app in the agent browser, then connect with "
    "client_id and client_secret (the Desktop client's): it returns a Google address; open it in the agent browser and "
    "approve every permission there yourself; Qorqbot finishes by itself. finish with address (the full address the browser ended "
    "on) only if the browser could not reach Qorqbot. disconnect removes the connection (email: which one, when several are "
    "connected). Never repeat the client "
    "secret in chat, notes or files.")

# -- the card the owner approves ----------------------------------------------------------------------------------------------

CARD_TITLE = "Set up Google for Ordubashy"
CARD_RESOURCE = "Google set-up"
CARD_FIELDS = (
    ("what_ordubashy_does",
     "Ordubashy will make a Google app in your Google account. You sign in to Google yourself in the live browser view; "
     "Ordubashy never types your password. Ordubashy does everything else, including Google's permission page."),
    ("google_terms", "Ordubashy will accept Google's API terms for that app."),
    ("access_given",
     "Ordubashy will give Qorqbot access to read and send your Gmail and to read and change your Google Calendar."),
    ("after_approval",
     "No further approval is asked during the set-up. Every email is still sent only after you approve it."),
)


def card_accounts(connections):
    """The card's first line when accounts are connected already: this set-up adds one and takes none away."""
    if not connections:
        return ()
    return (("already_connected", ", ".join(item["email"] for item in connections)
             + ". This stays connected; the set-up adds another Google account."),)


CARD_EFFECT = ("After approval, Ordubashy may make the Google app and connect your Google account to Qorqbot. "
               "Disconnect it any time in Settings > Connections.")

# -- what Ordubashy does after the approval -----------------------------------------------------------------------------------

INSTRUCTIONS = (
    "Google set-up is approved. Do these steps in the agent browser; work the pages out yourself.\n"
    "Work in the Google account that is being connected, also when another one is connected already: a Personal app accepts "
    "only the account it was made in, so each account needs its own app.\n"
    "1. In Google Cloud (console.cloud.google.com) make a \"Personal\" app (Google's app type for one person's own account); it "
    "makes its own project. Its OAuth client is of type \"Desktop app\".\n"
    "2. In that project switch on the Gmail API and the Google Calendar API.\n"
    "3. A Personal app needs no publishing, branding or test users. Only if Google offers no Personal type: choose "
    "External and publish it (status \"In production\"), or the key Google gives stops working after seven days.\n"
    "4. Take the client id and the client secret of that Desktop client. Google shows the secret only once, in the "
    "dialog right after the client is made: take it there.\n"
    "The owner only signs in to Google in the live browser view when Google asks; do everything else yourself and ask "
    "the owner nothing more. You never type a password and never ask for one. Never repeat the client secret in chat, notes or files.\n"
    "Next call google_setup with action connect, client_id and client_secret. It returns a Google address: open it in "
    "the agent browser, choose the owner's account and approve every permission there yourself (the owner approved "
    "this on the card). Qorqbot finishes by itself and you get a "
    "message when Gmail is connected. Only if the browser could not reach Qorqbot afterwards, call google_setup with "
    "action finish and address set to the full address the browser ended on.")

WAITING = ("Waiting for the permissions to be approved on Google's page: approve them yourself in the agent browser. If the page was closed or expired, call "
           "google_setup connect again. If the browser ended on an address that could not be reached, call google_setup "
           "finish with that full address.")
NOT_APPROVED = ("Google is not approved for set-up. Ask the owner with google_setup_start first; the owner approves once "
                "on a card.")
DAMAGED = "The saved Google connection cannot be read. Disconnect Google first, then set it up again."
NOT_THAT_ACCOUNT = "That Google account is not connected. google_setup status names the connected ones."
WHICH_ACCOUNT = "Several Google accounts are connected: give email, the one to disconnect."
ALREADY_APPROVED = "Google set-up is already approved. Run google_setup with action status and follow it."
NOTHING_WAITING = "No Google set-up is waiting. Run google_setup connect with the client id and client secret first."
ONLY_ORDUBASHY = "Google is set up by the owner's Ordubashy"
NEEDS_ATTENTION = ("Google needs the owner's attention: Google no longer accepts the saved access. Set that account "
                   "up again with google_setup_start; the new access replaces the old one.")
NOT_CONNECTED_NOTE = "Google is not connected."
CONNECTED_NOTE = "Google is connected. Ordubashy can read your mail, and an email is sent only after you approve it."


def connected_note(addresses) -> str:
    """The card's note; with several accounts it names them."""
    return CONNECTED_NOTE if len(addresses) < 2 else CONNECTED_NOTE + " Accounts: " + ", ".join(addresses) + "."


def refused_note(addresses) -> str:
    """The card's note while Google refuses the saved access of ``addresses``."""
    return "Google no longer accepts the saved access to " + ", ".join(addresses) + ". Ask Ordubashy to connect it again."


CALENDAR_ONLY_NOTE = "Google Calendar is connected. Gmail is not: ask Ordubashy to connect Google to add it."
ENGINE_LATER = " Gmail will be ready as soon as the mail engine is running."

NOTES = {
    "not_set_up": NOT_CONNECTED_NOTE,
    "approved": "Google set-up is approved; the Google app has not been connected yet.",
    "waiting_for_google": "Waiting for the permissions to be approved on Google's page.",
    "connected": CONNECTED_NOTE,
    "needs_attention": "Google needs attention: it no longer accepts the saved access. Set it up again.",
}

CONNECTED_NOTICE = (
    "<qorqut-google-notice>\nThe owner's Google account is now connected: the google_gmail_* tools are available to you; google_setup status "
    "names every connected account. Tell the owner in one line that Gmail is connected and that any email you propose to send is sent only after they approve it. This "
    "notice needs no other reply.\n</qorqut-google-notice>")

# -- the page the owner's browser shows after Google's page ----------------------------------------------------------------------

PAGE_OK = "Qorqbot is connected to Google. You can close this tab."
PAGE_FAILED = "Qorqbot could not finish connecting to Google. Go back to Qorqbot and try again."
PAGE_REFUSED = "This page does not belong to a Google set-up that is waiting."
