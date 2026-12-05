# Markdown renderer

Source: `markdown.py` in `packages/term/src/ctx/term/`. Public surface:
`render(text, cols, *, streaming=False)`, `code_panel(body, language,
cols)`, `highlight_line(line, t=None)`, `RULE_WIDTH = 60`.

```python
from ctx.term import ansi, markdown

rows = markdown.render("# Title\n\n- one\n- two\n\n| A | B |\n|---|---|\n| 1 | 2 |", 40)
[ansi.strip_ansi(r) for r in rows]
# ['Title', '', '• one', '• two', '', 'A │ B', '──┼──', '1 │ 2']
```

`render` normalizes line endings, runs LaTeX preprocessing first (see
[latex.md](latex.md)), then lays out block by block. No gutter, no trailing
blank rows. Inline styling is cached per paint generation, so streaming
only re-renders changed paragraphs.

## Blocks

| Construct | Rendering |
|---|---|
| `#`–`######` headings (space after the `#`s required, closing `#`s stripped) | H1 bold+underlined, the rest bold. |
| Setext (`===`/`---` under a paragraph) | Level 1/2 heading. A `---` with no paragraph above it is a rule. |
| Paragraphs | Lines joined with single spaces, wrapped. |
| `- * + •` bullets | `•` marker, dim. Indent from leading whitespace, capped at 8. |
| `1.` / `1)` ordered (1–3 digits) | Marker shown as `N)`, padded to at least 4 wide. Your number is kept. |
| `- [ ]` / `- [x]` tasks | `☐`/`☑`, done items dimmed. |
| `>` quotes | Consecutive lines plus lazy continuations, rendered recursively at `cols - 2` behind a `│ ` rail. Stops at a blank line or a fence/heading/rule/list start. |
| ` ``` ` / `~~~` fences | Code panel below. First word of the info string is the language. Unclosed fences still render what's been collected. |
| 4-space indented code | Code panel, no language. Only when no paragraph is open. |
| `---`, `***`, `___`, `<hr>` | `─` rule, `min(cols, RULE_WIDTH)` wide. Narrower than the transcript on purpose. |
| Tables | See below. |
| `<br>` outside code spans | Hard break. A lone `<br>` line gives you a blank row. |

Lists are one line at a time. A continuation line under a bullet is a new
paragraph row with no indent — nesting only works because each line
carries its own indent.

## Tables

Needs a header row plus a delimiter row with a matching cell count. No
delimiter, or counts that disagree, and the lines are just prose, pipes
included. Orphan delimiters are prose too.

- Splitting skips escaped `\|` and pipes inside code spans, links,
  emphasis, autolinks, raw HTML, and inline math (`$a|b$`).
- Extra cells get merged into the last column with `" | "`. Missing cells
  pad out empty.
- Header is bold, rule under it. Cell text wraps inside its column —
  nothing gets ellipsized away. `<br>` in a cell starts a new segment;
  tabs expand in-cell.
- Columns shrink widest-first, floor 3. Below that the separator tightens
  from `" │ "` to `"│"` and the floor drops to 1. Below that, cells stack
  full-width with rules between them.
- `streaming=True`: widths come from the header row only, so they stop
  shifting as rows stream in.
- Indented tables keep their indent (max 3). Back-to-back tables split at
  each new header+delimiter pair; a separator-shaped row in the body is
  data.

## Inline

| Construct | Rendering |
|---|---|
| `` `code` `` (multi-backtick ok) | theme inline-code slots. One space stripped from each end if both are there. |
| `**x**`, `__x__` | bold. Closes at the next same marker — no delimiter stack. |
| `*x*`, `_x_` | italic. `_` won't open mid-word, so `snake_case` is safe. |
| `~~x~~` | strikethrough. |
| `[label](dest)` | OSC 8 link, `link_style` + underline. Dest can be bare (balanced parens ok) or `<angle bracketed>`; a `"title"` is eaten and ignored. |
| `![alt](dest)` | dim text `image: alt`. Dest isn't fetched or shown. |
| Bare `http://`/`https://` | OSC 8 link, trailing punctuation trimmed, balanced `)` kept. Not after a word char, `_`, `[`, or `(`. |
| `&amp;`, `&#65;`, `&#x41;` | decoded. |
| `\` escapes | before ``\ ` * _ { } [ ] ( ) # + - . ! \| > ~`` you get the literal char. |
| Raw HTML | tags dropped, inner text kept. Comments dropped. `<https://…>` is not a tag. |
| ESC bytes in source | dropped. Source text can't style itself. |
| `<br>` | hard break. |

Spans don't cross blank lines. Bracket matching is one stack pass and
dead emphasis markers are remembered, so star-heavy paragraphs don't go
quadratic (there are perf tests for this in `test_latex_perf.py`'s
siblings).

## `code_panel(body, language, cols)` (`markdown.py:1025`)

`` ─ zig ─── `` header, code, bottom rule. Panel width is
`min(cols, max(6, widest code line, label + 4))`. Code is tab-expanded,
hard-wrapped at `cols - 2`, highlighted. A `"\x00lang:…"` first line (the
fence carrier) is stripped. `cols <= 0` → `[]`.

## `highlight_line(line, t=None)` (`markdown.py:1126`)

Small highlighter. Comment-prefixed lines (`#`, `//`, `/*`, `*`, `--`,
`;;`) paint whole-line in `comment_style`. Otherwise strings, a fixed
keyword set (`def`, `fn`, `pub`, `go`, `defer`, `match`, `None`/`True`/
`False`, …) and numbers get their slots; everything else stays plain.
`t` defaults to `theme.current()`. The `function`/`variable`/`operator`
slots aren't used here.
