# Whose name a node keeps, test report

Scope: the command line and the web tool (the web repository has the same report). A name the
owner gave, with a date or without, is never replaced by the name a node gave itself.

## [QA Architect] First review

Run: `pytest tests` in five parallel parts, `node --test web/test/*.test.js`.
- Gap: nothing showed what happens to a name without a date (given before the shared list existed). New tests failed first.
- Gap: a name typed for a found node was treated as the node's own. Every caller was then listed and checked.

## [Senior Test Engineer] First changes

Three times are used: 1 for a node's own name, 1,000,000,000 for an owner's name without a date, the real time otherwise.
Tests go through every path that names a node: discovery, adding by hand, reading `get name`, first key, the three windows.

## [QA Architect] Second review, by an independent reader

| Issue | Severity | Fix | Status |
|---|---|---|---|
| Refresh and `get name` used a device read before the answer, so the owner's new name was replaced | High | The store itself refuses to put a node's own name over an existing one | Fixed |
| One window added found nodes without saying that the name was the node's own | High | It says so, with a test | Fixed |
| A first key without a name gave the node its 8-character id as a name | Medium | The node is added without a name, in both tools | Fixed |
| An undated name in the kept list was not dated | Low | Dated when it is read | Fixed |
| An edit form saved the name it opened with, although only the notes were changed | Medium | Only changed fields are sent | Fixed |
| The third window still saved an unchanged name, and refused edits of a node without a region | Medium | The same rule, with a test | Fixed |
| Two writes to the same node in the same instant in the browser can lose one | Low | None, older than this change, a tiny window | Accepted |

## [Senior Test Engineer] Second changes

Each fix has a test that fails without it.

## [QA Architect] Verdict

- Command line: 999 passed, 2 skipped (983 before). Web tool: 733 passed, 2 skipped (719 before).
- Deliberate faults, in a copy: 45 of 45 caught.
- The reader's random runs: 944 with up to five tools (browser, command line, Home Assistant) and one or two nodes, no
  owner's name lost and no endless rewriting. Runs with an emptied name or clashing names checked only that they settle.
- Coverage in percent is not measured, the paths that set a name were listed instead, and each has a test.
- Older versions of the tools still date a node's own name with the time now, and can still win until they are updated.
