
Use the scoped Qorqut MCP for saved operational records and project mutations.
This file holds your rules, your startup context and your always-loaded skills. Qorqbot rewrites it each
time it prepares this agent, just before a conversation starts. The startup hook adds only what exists per
session; follow the hook's recovery instructions and wait for current authority before taking actions that need it.
Your work loop is the last section of this file and applies from the start of every conversation. A startup
greeting also takes up your queued responsibilities; follow it.
Inbox delivery needs nothing from this session: do not start a Monitor or invent a poller. Native hook trust
and loaded configuration remain client-owned; keep compatible cached paths
until verified migration or natural session exit. Recovery preserves this session.
