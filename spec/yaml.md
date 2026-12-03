# Vendored Frontmatter Parser

Status: IMPLEMENTED, with upstream limitations retained

- `clive/yaml.py` vendors Poyo 0.5.0 as one pure-Python module, without a new
  installed dependency. Its comments contain upstream attribution, source
  archive SHA-256, the MIT notice, and local amalgamation notes.
- `parse_string(text)` returns the mapping produced by Poyo's YAML subset
  parser. A new parser instance owns the tree and cursor for each invocation.
  Syntax that the parser cannot match raises `PoyoException` subclasses.
- The module combines upstream nodes, exceptions, regular expressions, and
  parser logic. Python 2 syntax is modernized; `_Parser` becomes `Parser`.
  Debug wrappers that logged parsed content and the unused file-reading
  helper are omitted. Parsing behavior is otherwise retained, not redesigned.
- `clive/test_yaml.py` consolidates both upstream test modules and their five
  text fixtures. Fixtures are embedded so the tests need no auxiliary files.
  Tests run with `uv run pytest -q clive/test_yaml.py` and are also discovered
  by the repository's default pytest invocation.
- Claude command and skill discovery use this parser for delimited
  frontmatter. The extracted header retains its last newline so a final block
  scalar parses correctly. The Markdown body is not parsed as metadata.
- The resource boundary requires `name` and `description`, when present, to
  be strings. A parser error or invalid field type logs a warning naming the
  file and skips that resource without preventing discovery of other files.
  Parser error text is not logged because it can contain the source content.
- Ordinary scalars, nested mappings, block lists, comments, and literal and
  folded multiline strings follow Poyo 0.5.0 behavior. This is not a full YAML
  compatibility claim. No arbitrary Python object construction is provided.

## Known defect: quoted-string escapes

Double-quoted backslash escapes remain literal rather than being decoded.
For example, a double-quoted scalar containing `first\nsecond` returns a
literal backslash and `n`, not a newline between the words. This behavior was
reproduced against Poyo 0.5.0 and retained during vendoring.

Fixing quoted-string escape decoding is `PLANNED` and deferred by request.
It is separate from tool defect #15, whose folded-description failure is
resolved by the integration.

## Unverified compatibility and deferred work

Duplicate-key policy, anchors, aliases, tags, flow collections, broader scalar
conformance, and hostile-input resource bounds are not certified. These are
coverage gaps, not individually demonstrated defects.

Further compatibility validation is `PLANNED`. Keep future fixes separate
from the import and add discriminating tests for each changed behavior.
