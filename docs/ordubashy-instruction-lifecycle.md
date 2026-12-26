# How preferences reach future work

Ordubashy proposes preferences with `preference_set`; the owner approves the diff on a Signoff. Other agents relay the owner's words to Ordubashy.

| Input | Where to keep it |
|---|---|
| A personal fact | Update the relevant Context field through `personal_set`. |
| A preference about one Project or Task | File a `decision` on its timeline. |
| A preference about one skill | Read `preferences_list` with the skill key, then propose its complete new text with `preference_set`. |
| A preference for all agents | Read `preferences_list` with target `all`, then propose its complete new body with `preference_set`. |
| An error, tool failure or complaint | Raise a flare for investigation. |

Keep preferences short, general and free of private facts. The owner approves the diff and it applies to each agent from its next message. If the owner answers with a note, propose corrected text. An empty skill text removes its preferences; an empty `all` text restores the shipped default body.

The Learning Applier's existing workflow continues for accepted agentic changes. Historical records remain readable. Never replace the installed universal preferences with the seed during upgrade.
