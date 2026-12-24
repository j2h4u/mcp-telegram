# Triage policy

Before judging, answer this in order, and put the answers first in `why`:

1. Run `git fetch origin`, then `git log origin/main --oneline -30` and `git log origin/main --oneline --grep "<item key>" -i`.
   The checkout may be older than `origin/main`; `origin/main` decides, not the checkout.
2. For each thing the item asks for, look at the named files with `git show origin/main:<path>` and say: done there, or not done.
3. If every point is done on `origin/main`, the verdict is `close`; name the commit. If even one is not done, go on and judge as usual.
