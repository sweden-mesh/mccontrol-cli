# A name the node gave itself becomes the owner's by typing it, test report

Scope: the edit forms of the command line's three interfaces and of the web tool (both repositories have this report).

## [QA Architect] First review

Four forms showed the node's own name as if the owner had given it, and left an unchanged field out, so typing the same name did
nothing. No test tried that. What the store does with a confirmed name was tested already.

## [Senior Test Engineer] What was added

- One test per interface, in a real terminal: the form opened and saved untouched (the name stays the node's own), and the same name
  typed (it is the owner's, with a time).
- One test of the web form on plain page objects: the four cases of own or owner's name, untouched, typed and cleared.
- One test of the shared helper, from the form to the stored time.

## [QA Architect] Second review

Nine deliberate faults, one or more per form: all caught. Looked for and not found: a cleared owner's name that the form would no
longer send, and a node without a stored time being taken for one with its own name.

## Result

| Check | Result |
| --- | --- |
| Command line | 1,026 passed, 2 skipped |
| Web | 751 passed |
| Home Assistant integration (unchanged) | 488 passed |
| Coverage | Not measured, each new branch has a deliberate fault instead |

Verdict: approved.
