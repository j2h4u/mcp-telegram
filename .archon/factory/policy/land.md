# Land policy

What decides is the cost of going back, not the size of the change. This service is not critical:
a version that does not work is replaced by the previous image. Such a change lands without an ask.

A ready change lands without an ask when every line holds:

- **checks**: our checks approved the commit at the head, and the project's CI is green there.
- **merges**: it merges with `main`, or only needs to be brought up to date.
- **reversible data**: it adds or edits no schema migration, does not change the format of data already
  stored in `sync.db`, `feedback.db` or the Telegram session, and does not delete stored data. Migrations
  go one way, so the previous image may not work after one.
- **reversible actions**: it does not add or widen anything the service does by itself in the Telegram
  account that cannot be undone, such as sending or deleting messages.
- **access**: it does not weaken authentication, open the service to a wider network or expose secrets.

Changes to MCP tools, their schemas, dependencies, CI and refactorings need no ask of their own.

When a line fails, ask, and say in one sentence what could not be undone.

Merge as one squashed commit.
