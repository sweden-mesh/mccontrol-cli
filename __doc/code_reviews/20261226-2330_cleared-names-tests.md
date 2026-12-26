# A cleared name stays cleared, test report

Scope: the command line and the web tool (the web repository has the same report). A name the owner clears in one
tool does not come back from another, and a name given later wins everywhere.

## [QA Architect] First review

Run: `pytest tests` in five parallel parts, `node --test web/test/*.test.js`, 20 deliberate faults in a copy.
- Gap: nine faults were missed. Four of them were in code that took the time of a clearing from the shared list. The
  list that each tool keeps already holds it, so that code was removed instead of tested.
- Gap: a name from before the list had times, cleared in another tool, was not tried. It is now one of nine cases that
  the command line, the web and the Home Assistant integration all run (`book.names` in the shared vectors).

## [QA Architect] Second review, by an independent reader

| Issue | Severity | Fix | Status |
|---|---|---|---|
| A name the owner gave to one node was held up by another node that showed the same name as its own | High | The other node gives way | Fixed |
| The owner could not make the node's own name theirs by typing it | Low | The stores accept it; the forms still leave out an unchanged field | Backlog |
| Web: a node that is kept out here could still move another aside | Low | It is skipped first | Fixed |
| Web: a name that was taken made a scan drop the version too | Medium | Only the name is left out | Fixed |
| A time near the year 3000 in the list gives repeated writes | Low | None, only with damaged data, older than this change | Accepted |

## [Senior Test Engineer] Changes

17 more deliberate faults after the fixes. Seven were missed at first and are caught after sharper tests. The reader read all fixes again
and found nothing more.

## [QA Architect] Verdict

Approved. Command line 1,022 passed, 2 skipped. Web 750 passed. Home Assistant integration 488 passed. Line coverage was
not measured, each new branch has a deliberate fault instead.
