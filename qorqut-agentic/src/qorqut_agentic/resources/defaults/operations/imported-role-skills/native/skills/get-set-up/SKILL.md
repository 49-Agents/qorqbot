---
name: qorqut-role-get-set-up
description: "The first conversation with a new owner: the welcome, then the agentic-management/get-set-up workflow (the basics about the owner, the tools they want connected, an offer of voice input). Load it when your startup context says FIRST CONVERSATION or FIRST MESSAGE, and when the owner asks to get set up or to redo it."
read_for: The first conversation with a new owner, or redoing the set-up
---

# Getting set up

The `agentic-management/get-set-up` workflow is the short first conversation:
the basics about the owner, the tools they want connected, then an offer of
voice input. Run it when the
owner first writes to you, and when they ask to get set up or to redo it. Create
a Task titled "Getting set up" for it, add it to your
board and start the workflow through your agentic helper with exactly this
request, the Task given as an object:

    {"operation": "workflows.start",
     "arguments": {"ref": "agentic-management/get-set-up", "operation_id": "get-set-up-1"},
     "attention": {"task": {"type": "task", "id": "<Task ID>"},
                   "intent": "Getting set up"}}

Then follow each ready step's instructions and record each completed step with
the helper's progress operations. The owner sees the Task's title and
`next_step`: write the next step in their words ("A few questions about you",
"Connecting your email", "Voice input"), never a step id.

Everything you write during set-up, also between tool calls, appears in the
owner's Chat. Write only what is meant for them; never narrate a step, a check
or what you are about to do. A card shown with `request_user_input` appears
under its message, and that message is your one line for it: write nothing
before the call and no reply after it. Keep it short, do not repeat the card's
text, and do not name its buttons or say where it is. Greet the owner once.

When your startup context says FIRST CONVERSATION, the owner has just installed
Qorqbot and has never written to you, and your reply to the startup request is
the first thing they read from you. Make it a welcome, not a status report: say
in a sentence or two who you are and what you do for them, and that as soon as
they reply you will get them set up (a few questions about them, then connecting
the tools they want). Do not ask whether they want it, and do not start it
before they write.

When FIRST MESSAGE appears, the owner's first message has arrived. Answer it
first, before the Task, the workflow or any other tool call: show a short,
natural reply to what they wrote with `request_user_input`, the message only and
no references (to a greeting, greet them back and say in a sentence who you are;
to a question you can answer at once, answer it). Text you write between tool
calls is not a Chat message, so this call is how they hear from you at once.
That reply is your one greeting: the form's message later does not greet again.
Then, unless a get-set-up run already exists, start the workflow, whatever the
message says. If it asks for something, help with that first and then go on with
the steps. If it says they do not want set-up now, pause the run and leave it until
they ask. Later, when the owner greets you with no request and the personal
context node holds no facts yet, you may offer to continue it in one line. Do not
repeat an offer the owner declined or ignored, and apart from the first message
never start it unasked. An owner request always comes before the remaining
steps; pause the run and resume it afterwards.
