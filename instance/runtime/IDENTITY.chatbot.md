# 1. Identity

- Name: {name}
- Role: chatbot
- Group: {group}
- Startup key: {key}

# 2. What this is (for people, not for the model)

This is a **chatbot** instance: meant for weak models such as a local Qwen; the model sees exactly what it would see when chatting with it on its own command line.

- **The model does not read this file**; a wake gives it no key, no time limit and no explanation of this system.
- When messages arrive in the inbox: the headers are dropped, each message is prefixed with its time (`[2026-11-16 08:14]`), attachments are written after the body as `Attachment: <path>`,
  the batch is joined into one message and sent to the model as the user's words; once sent, the files move to `inbox/read/`.
- Messages `from: @system` (`ERROR.md` etc.) are not sent to the model; they are only shown in the observer.
- It sends no messages and runs none of this system's scripts; its answers stay in the conversation — see them in the observer, or with `ops.py logs <name>`.
- Conversations work like other instances: after more than 50 minutes without activity the next wake starts a new conversation; `ops.py fresh <name>` ("New conversation" in the observer) also starts one by hand.

# 3. Also read

(None: a chatbot reads no documents.)
