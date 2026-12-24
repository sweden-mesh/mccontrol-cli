# Test review: no change to the node list is undone or lost

Read by a reader who had not written the code, and read again after the fixes. 946 tests pass; coverage of the changed lines was judged by the breaks below (no coverage tool here).

- A new name, an add or a removal is stamped later than what it replaces, also when that came from a clock that was ahead.
- What the owner does while the list is published is kept and waits for the next write.
- A removal made while another screen saves waits for that save (one lock around read, change and save).
- A list cut to size is written once, not at every sync. One that cannot be cut is not written, and the change still waits.

Deliberate breaks caught: 7 of 7. Left open: rare cases with very long lists or odd data (BOOK-1 in the workspace backlog).

**Verdict:** approved.
