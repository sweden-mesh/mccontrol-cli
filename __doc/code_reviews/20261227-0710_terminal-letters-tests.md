# Letters outside ASCII in the three terminal interfaces: tests

Scope: `character` and `typed` in `apiclient.py`, the key readers and the fields of Monolith, MeshcoreCommander and IBMi, `printable` in `mcc3.py`, and the
name an edit form tells. Coverage was not measured with a tool, it is judged by planted faults.

## [QA Architect] First review

Every key that is not ASCII was dropped, so "Fagerslätt" was saved as "Fagersltt". The three interfaces are now driven in a terminal, and the store is read afterwards.
28 faults were planted, 21 were caught. The seven that got through: the command line of two interfaces, the filter of a list, a field's width, and the three roads by which a
node's name comes in (its alive message, its announce, its answer to `get name`).

## [Senior Test Engineer] What was added

A test for each of the seven. The key reader has its own tests with bytes that are cut off, bytes that are no letter, and an Enter or an arrow key after them: the key
that comes after must still count.

## [QA Architect] Second review

A reader who did not write the change drove the interfaces and found six faults, then three more in the mends.

| Issue | Severity | What was done | Status |
|---|---|---|---|
| A zero byte in a node's version or in an Observer's name stopped two of the interfaces | High | every row is cleaned where it is drawn (`on_screen`), and the version, the found list and the Observer's name are cleaned where they come in | fixed |
| The form told an old name, or the first 16 bytes of one | Medium | mended once, then designed anew: the store keeps what the node last said, in the one function that stores an alive message, and a name that may be cut off is told with "…" | fixed |
| The joiner inside an emoji was dropped when typed | Low | kept | fixed |
| A letter whose bytes came more than 50 ms apart was lost | Low | 300 ms | fixed |
| Two name fields could go back to 30 characters without a test noticing | Low | both are tested with 32 | fixed |

A zero byte stays in what was stored before, the screens show it as a space.

## [QA Architect] Verdict

1,063 tests pass, 2 are skipped. Every planted fault in the final code is caught. The reader's last run of the name rule, after its redesign, found nothing wrong.

Known limits: a node adopted from the found list tells the first 16 bytes of its name until the next discover, and an alive message from before a `get name`
counts until the next one, 15 minutes later.
