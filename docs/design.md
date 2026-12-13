# Terminal design system

Every colour, glyph and column width `fs` renders is defined in
[`src/fabricsensei/cli/tokens.py`](../src/fabricsensei/cli/tokens.py) and nowhere
else. `cli/render.py` is the renderer. A token changed in `tokens.py` changes
every table at once. This document says how the tokens are used.

The full-screen `fs` screens (start, Radar, Logs, and the Settings screens
Clients, Connect and Auth) draw in the site teal, from the **screens
palette** in `tokens.py`. Blip and Selftest are not screens: each is a locked
shape that is printed once (see "Tables"). The print commands draw in the same
`TEAL`, and the banner starts with the teal tag `fs · <command>`.

Teal replaced the old brand blue, and no token names the blue. A profile saved
by an early pre-release holds it as its stored default accent (`#498AEA`), and
`core/profiles.py` reads that value as teal. The file is not rewritten on read.

## Palette

| Token | Value | Use |
|---|---|---|
| `TEAL` | `#249D87` | the banner tag, table headers, hints, sign-in lines, the bottom line |
| `OK_GREEN` | `green` | healthy rows, `✓` success lines, a passed check |
| `WARN_AMBER` | `yellow` | warnings, inferred rows, the `writes enabled` word of the banner |
| `FAIL_RED` | `red` | failures |
| `DIM` | `dim` | footers, counts, provenance, the `read-only` word of the banner |
| `command_tag()` | `fs · <command>` | the mark: the tag at the start of the banner. Text only, no glyph |
| `TEAL_LIGHT` … `KPI_BAD` | see `cli/tokens.py` | the print mark's gradient, the failed share |
| `EDGE`, `MENU_FG`, `KPI_LABEL` | `dim`, `default`, `dim` | the screens: frame edges, menu words, the KPI words |
| `PILL_INK`, `SWEEP` | `black`, `bold default` | the screens: text on the teal pill, the title's sweep band |
| `CSS_GROUND`, `CSS_EDGE`, `CSS_HEADER`, `CSS_PILL_INK` | `ansi_default`, `ansi_bright_black`, `ansi_default` + `dim`, `ansi_black` | the screens' Textual CSS: ground, the pane border only, table headers, a focused cursor's text |

**The screens run on the terminal's own colours.** Every screen app runs with `ansi_color=True` and the Textual
theme `ansi-dark` (`cli/screens/app.py`). No screen paints a fixed background
or a fixed light foreground, so a light and a dark terminal each read it.
Teal is the one fixed colour on a screen: the pill, the mark, titles and
numbers, all in `TEAL`.

The tag names the command by its menu name: `fs · blip`,
`fs · logs`, `fs · clients`, `fs · auth`, `fs · connect`, `fs · selftest`. An
old command name draws no banner: it prints `renamed: fs <new>` and exits 2.
Bare `fs` prints no banner: it is the start screen, the help or the command
list, and none of the three is the output of a command. The start screen
carries its own tag on the lid of its frame, `fs · v<version>`. `TEAL_LIGHT`
is pale on a light terminal, so printed output uses it in one place only: the
gradient of the brush mark on the Blip receipt. Teal never signals status, so
a `✓` success line is `OK_GREEN`, not teal.

The three state colours (`OK_GREEN`, `WARN_AMBER`, `FAIL_RED`) are ANSI names,
never hex values, so the user's own theme picks the shade on a light and on a
dark terminal. No token names the old hex green: `FABRIC_GREEN`
is gone.

Per-profile accents (`accent_color`) colour a table *title* and the
client name in the banner. A profile with no accent falls back to teal. Headers
stay teal, so a fleet table spanning several accents still reads as one table.

## Screen widths

One width rule for every screen with columns. The breakpoints and the two narrow-screen rules live in
`cli/screens/layout.py` and nowhere else.

| Width | Shape |
|---|---|
| 140 columns or more | wide: the list, the table, the pane |
| 100 to 139 | medium: the list and the table; the pane opens over the table on `⏎` or `→`, `esc` closes it |
| under 100 | narrow: one level at a time. The list, the table (under a compact frame) or the pane takes the whole screen; `⏎`, `→` or a click goes in, `esc` or `←` goes back. The frame names `client › workspace`; under 60 it is two short lines. Nothing wraps, and `↑` on a first row goes up one level |

- The shape follows a resize at once. Nothing is mounted or removed: the
  screen carries a class, and CSS hides what the shape does not show.
- Every key works at every width: the strip moves with `↑↓` as the list did.
- A narrow table gives way in a fixed order (`layout.fit`, each screen's
  `DROP` and `SHRINK`): a column shrinks to its floor, then columns go, first
  one first. The name column is last, and the status mark never goes.
- The footer wraps between two keys (`layout.key_lines`), never inside one.
  Past two rows, the keys of `layout.SHORTER` use short words (`s/r sort`).
  On a narrow screen the hint line wraps too, up to two rows.
- A resize or a terminal that loses its focus leaves an open pane open: a
  typed confirm or a form keeps its item and its words.

## Glyphs are content, colour is style

Four glyphs, no fifth: `✓` pass, `✗` fail, `⚠` warn, `○` off.

`○` is the newest and the narrowest: it means "off, not scheduled", and it is
never a warning. A model whose refresh schedule somebody deliberately switched
off reads `○ schedule off`, because `⚠` is reserved for something an operator
must look at and a setting is not that. Nothing renders `○` for a degraded
read: that is still `⚠ unknown`.

`NO_COLOR` (any value) strips ANSI and nothing else, so an unstyled row still
carries its glyph and still says what it means. `--json` strips styling *and*
the banner: it is a machine contract, not a rendering.

**Stripping means the ANSI encoder is off, not just the colours.** Rich's
`no_color` drops colour and keeps the attribute codes, so a `NO_COLOR` terminal
still receives `bold` and `dim` escapes, which is exactly what the variable
exists to prevent. `cli/render.py` therefore passes `color_system=None` as well, and the
test that proves it runs against a **forced** terminal: off a TTY rich emits
nothing either way, so an unforced test proves nothing.

**No row expresses a status through colour alone.** A monochrome terminal, a
pipe and a colour-blind reader cannot read a row that is only red.

## Health states

`ok` · `warn` · `fail` · `unknown`. `unknown` is deliberately its own state, not
a shade of `warn`:

| State | Glyph | Style | Means |
|---|---|---|---|
| `ok` | `✓` | green | read it, and it is fine |
| `warn` | `⚠` | amber | read it, and it is a finding |
| `fail` | `✗` | red | read it, and it failed |
| `unknown` | `⚠` | dim | **could not read it** |

A column whose data source is absent (no journal rows, a `401` on the refresh
endpoint, a workspace that did not answer) renders `⚠ unknown`. It never
renders as healthy, as zero, or as an empty cell. An unknown is not a finding
and never produces exit `1`.

The dash glyph (`NONE_DASH` in `cli/tokens.py`, U+2014) is a fourth thing
again: "read it, and there is nothing there". A model with
no publish row in a journal that opened fine gets a dash, not `⚠ unknown`. A
model whose schedule is off gets a dash in DURATION for the same reason: the
tenant stamps a disabled row's start and end identically, and `0s` reads as
a refresh that took no time, not as the refresh that never ran.

`○ schedule off` is a **cell**, not a fifth health state. The row it sits on is
`ok`: the refresh column was read, understood, and holds nothing to act on.

## Two alphabets that are not status

The status vocabulary is four glyphs and stays four. Two more sets of marks
live in `cli/tokens.py` and none of them is a fifth status, because none says
whether anything is healthy.

`GLYPH_RUNNING`, `…`, is **progress**. A refresh that is still going has no
outcome yet, and a `⚠` there shows the wait as a problem. It appears in the
LAST RUN cell of the board and in the state cell of a Radar row, and
both draw the same character because it is defined once. The Blip receipt has
no running slot: it counts a running model as `⚠ unknown`, because it has no
answer yet.

`TYPE_GLYPH` is **what a row is**, one cell each, used by the board rows:

| Type | Glyph |
|---|---|
| SemanticModel | `◆` |
| Report | `▤` |
| PaginatedReport | `▥` |
| Dashboard | `▦` |
| Dataflow | `⇶` |
| anything else | `TYPE_GLYPH_OTHER`, `·` |

One cell each is a requirement, not a preference: the tree draws the mark in a
fixed column before the name, and a two-cell glyph shifts every name on the
screen by one. An item type with no mark of its own is listed with `·` and never
hidden: a tree that drops what it has no icon for teaches an operator that the
workspace is smaller than it is.

`core/board.py` imports both from `cli/tokens.py` rather than
re-declaring them. The palette is a leaf (no I/O, no command imports), so
drawing on it from the core does not put a front door underneath it, and a
second copy of `✓` anywhere in the tree is exactly the drift this module exists
to prevent.

## Sparklines

`▁▂▅█`, oldest to newest, scaled between the series' own minimum and maximum.

- An empty series renders empty. No data and a flat line are different claims.
- A series with no spread renders at the lowest step: "every value is the same"
  has no shape to draw.
- Refresh trends plot **successful runs only**. A failure that stopped after ten
  seconds is not a fast refresh, and plotting it as one draws a reassuring line
  out of an outage.
- The Radar pane's `runs` row draws the same series as the board's DURATION
  column. A history with runs but no success is the dash glyph; no runs at all read
  `never refreshed`.

## The detail pane

Eight pinned rows for a semantic model, three for a report, two
for anything else. Labels sit in a fixed column, so the values line up into one
column the eye can run down.

The order is locked: `state · started · runs · next · owner · reports · failure
· portal`. It changed once, from an earlier six rows, before any JSON consumer
existed. It froze when `fs show` shipped: rows are appended
below `portal` and nothing above them moves. The whole value of a pane that
never moves is that the eye learns where a fact sits and stops reading the
labels.

- `started` is what started the latest run: `schedule`, `api`, `on demand`,
  `xmla`, or the tenant's own word when this version cannot map it.
- A value too long for the pane is cut with `…`, never wrapped: a wrapped row
  moves every row under it.

## Column widths and truncation

Rich shrinks columns to fit a terminal, and a tenant id or an account UPN
crushed to `WORKSPA…` or `ops@h…` identifies nobody. So identity columns carry
a floor in `COLUMN_MIN_WIDTH` and are added through `tokens.add_column()`, which
applies it:

| Column | Floor |
|---|---|
| `TENANT` | 13 |
| `ACCOUNT` | 22 |
| `WORKSPACE` | 10 (capped at 22) |
| `MODEL` | 10 (capped at 28) |
| `OWNER` | 12 |
| `LAST ACTIVITY` | 16 |

Three rules go with the floor:

- **Truncate in the middle, not the tail.** `truncate_middle()` keeps both ends,
  because that is where the difference lives: workspace ids in one tenant share
  a prefix, accounts in one estate share a domain. A tenant id biases its split
  toward the head (`TENANT_HEAD`), which is the block a person recognises.
- **Measure in cells, not characters.** A CJK model name is two columns per
  character and an emoji can be more, so a slice by index overflows the column
  it was cut to fit and re-wraps every row on the board. `truncate_middle()`
  counts with rich's `cell_len`, and the caps (`ACCOUNT_MAX`, `WORKSPACE_MAX`,
  `MODEL_MAX`) are cell widths.
- **Identity columns do not wrap.** They truncate. Wrapping one splits an account
  over two lines and doubles the height of every row on the board.

Long values are cut by these helpers **before** rich sizes the column, so the
first thing lost is the least useful part. Under an extreme squeeze rich still
applies its own tail ellipsis on top; that is the floor being overrun, and the
full value is one `--json` away either way. No column truncation ever loses data
that cannot be recovered from the machine contract.

## Tables

`tokens.styled_table()` is the one table shape: `SIMPLE_HEAD` box, bold teal
header, no edge padding, sized to its content. Every list of rows uses it: the
board (`fs blip` with a filter), `fs logs`, `fs ws list`, `fs ws items`,
`fs ws audit` and `fs clients list`.

Three outputs build their own table. `fs selftest` is a locked print like
Blip (`cli/doctor.py`): the mini frame, one borderless row per
check, one fix line per finding and one summary line. `fs auth status` and
`fs clients show` print one client as a borderless list of label and value.

The third shape is the Blip receipt (`fs blip` with no filter, and the end
of `fs connect`,
`cli/screens/blip.py`). It is a locked screen, printed: the mini frame, two
small borderless tables that share their column widths, one summary line and
`more in radar › fs radar`. State is the ANSI names, numbers are plain bold,
and teal is only on the mark, the tag and the meter, so it reads on a light
terminal too. Every tenant value in it is a `Text`, never a markup string.

## Layout of a command's output

1. **Banner:** the teal tag `fs · <command>`, then the profile, tenant, account and write mode. Human mode only.
2. **Table:** the answer.
3. **Footer** (`dim`): counts, and where the answer came from (`live`,
   `painted from cache (2m ago)`, `revalidated behind the render`).
4. **Bottom line** (bold teal): `→` and the next command to run. The
   board always ends on one.
5. **Notes:** every degradation, on **stderr**, so stdout stays a clean
   contract in both modes.

## Adding a token

Add it to `cli/tokens.py`, document it here, and use it through the helpers. A
colour anywhere else in the tree is a bug: it is the thing this module exists
to prevent, and `tests/test_smoke.py` fails on one. The guard catches both
spellings: a hex literal anywhere in the source, and a rich style string naming
a colour (`"yellow"`, `"bold red"`). Attributes are not colours: `dim` and
`bold` say emphasis, not palette, and are left alone.

The one sanctioned exception is `core/profiles.py`, where `DEFAULT_ACCENT` is a
**stored** profile field with a schema default rather than a rendering choice.
