---
name: agenda
description: Your own todo list that lasts across sessions and agents. Use at the start of a session to see what's due, and whenever something comes up that you or the user must do later.
---

You have an `agenda` tool backed by a list that outlives this session and is shared with the user's other agents.

- At the start of a session, call `agenda` with `action: list` once and mention anything overdue or due today at a natural break.
- When you promise something for later, or the user asks to be reminded, `add` it with a `when` and a one-line `context` (why it matters, where it came from, the next step).
- When something is resolved, `done` or `drop` it with a short `note`. If the user defers, `snooze` it.
- Some agents show you the due items automatically each turn as an `[agenda]` block; if you see one, you don't need to call `list` again.
- In a code project you see only that project's items, and new items go to it. Pass `project` only when the tool description asks for it, or to use another list (`personal`, `all`, a name or a path).
