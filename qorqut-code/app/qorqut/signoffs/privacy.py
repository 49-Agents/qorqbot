"""Private effects stay classified even when their provider is not installed."""
PRIVATE_SIGNOFF_OPERATIONS = frozenset({"whatsapp_send", "whatsapp_send_file", "slack_send", "imessage_send"})
PRIVATE_JOB_KINDS = frozenset({"whatsapp.send", "slack.send", "imessage.send"})
