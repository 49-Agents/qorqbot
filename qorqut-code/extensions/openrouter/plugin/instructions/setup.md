# Setting up OpenRouter

OpenRouter (https://openrouter.ai) turns the owner's recorded speech into text for the Chat message box. Each owner uses
their own OpenRouter account and pays OpenRouter for each recording, usually a fraction of a cent.

1. Call `openrouter_status`. If it says the key is saved and accepted, there is nothing to do.
2. Tell the owner to open Settings, Connections and find OpenRouter. They press Sign in, OpenRouter opens in the same tab,
   they sign in or create an account there and approve, and they come back with it connected. Signing in is the owner's own
   step: you cannot do it for them. If the dashboard is opened on another computer without https, Sign in is refused and
   the owner presses Paste a key instead.
3. With a key already in hand, the owner pastes it on the card. If it is in Global Settings under a name such as
   OPENROUTER_API_KEY, connect it with `settings_set` (setting extension_key, extension openrouter, environment_key the
   name) or hand it in with `extensions_setup` (action give, field key). Never ask for the key in Chat.
4. OpenRouter checks the key before it is saved. If it is refused, tell the owner and ask for a new key.
5. The owner's account may need a small balance at openrouter.ai before recordings work.
