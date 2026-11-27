# Lookup User

A test extension that buys one outside lookup through Qorqbot's paid-lookup door (`runtime.paid_lookups`), without ever
holding treg's key. Its one tool, `lookupuser_fetch`, takes a treg tool id and its inputs, buys one lookup as the calling
agent, and answers the tool id, whether it worked and what it cost.

It exists to prove the door's path in tests. It sends nothing to outside services itself and stores nothing; the
provider records the call in its own table.