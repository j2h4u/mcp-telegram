# Host policy

`main` accepts a pull request only when every review conversation is resolved.

Before ending `ready`, look at the unresolved conversations the factory itself opened:

- one that asked for a change is resolved when the fix is in the head commit; check it in the code;
- one that is only a note is resolved as it is.

Leave a conversation open when a person wrote anything in it, or when its fix is missing, and return the
change in the second case. `gh api graphql` with `resolveReviewThread` resolves one.
