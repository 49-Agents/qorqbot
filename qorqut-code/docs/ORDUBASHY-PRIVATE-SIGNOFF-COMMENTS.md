# Standalone private Signoff comments

The installation owner's standalone Signoff comment uses its existing private
owner conversation, not the Signoff Submit endpoint. It remains one immutable
owner message linked to that Signoff. It is not mirrored into the card's shared
notes, into a second chat, or into `signoff_submissions`; it does not use the
canonical Submit claim/disposition protocol and does not grant action authority.

New private Signoff comments commit their normal `private_message` inbox event
with the message, even if there is no current Ordubashy. The event carries an
exact private message ID and sequence, not its text. The existing inbox nudge
reconciler checks every 30 seconds and adds or readdresses delivery of that
same event when the current configured Ordubashy can read the private channel
and its Signoff. The ordinary inbox read and wake visibility checks still
apply. Acknowledged deliveries are not reopened after a coordinator change.

This does not change other private source types or replay historical comments.
It does not turn comment text into a stop or an authorization at the action
boundary. Those controls are separate from private message delivery.
