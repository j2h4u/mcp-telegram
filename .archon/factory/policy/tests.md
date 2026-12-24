# Test policy

Tests protect behaviour someone relies on. A round trip to the builder costs more than most gaps in tests.

Return a change for its tests only when:

- the main behaviour the item asks for, or a failure that loses or corrupts data, breaks and no test fails;
- a test cannot fail for the breakage it claims to catch;
- an existing test was weakened or removed without a reason.

Everything else goes in `noted` and never returns the change: spacing, letter case and punctuation variants of an
input that already has a test, limits and priorities the item only mentions in passing, duplicate assertions,
naming and style. This holds even when the item's text names the detail.

Give all findings in the first round. A later round returns the change only for what the fixes broke or left
undone, not for a gap that was there before.

Do not run mutation testing. A break made by hand to check one test is fine.
