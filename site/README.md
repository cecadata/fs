# Site content

The CLI pages of fabricsensei.com live here, next to the code they describe.
The site repo builds the pages. At build time it copies each source below to
its site path. Nothing here is a second copy of a doc: the quickstart, the
command reference and `AGENTS.md` are copied from where they are.

| Site path | Source |
|---|---|
| `/cli` | `site/cli.md` |
| `/docs` | `site/docs.md` |
| `/docs/quickstart` | `docs/quickstart.md` |
| `/docs/commands` | `docs/commands.md` |
| `/docs/screens/start.svg` | `docs/screens/start.svg` |
| `/docs/screens/radar.svg` | `docs/screens/radar.svg` |
| `/agents.md` | `AGENTS.md` |
| `/agents-full.md` | `AGENTS.md` |
| `/llms.txt` | `site/llms.txt` |

- `/agents-full.md` is `AGENTS.md`, copied as it is, byte for byte, and
  served as plain text. It is never edited on the site side.
- `/agents.md` is the short form an agent reads after the one-line setup:
  the site derives it from `AGENTS.md` at build time. It keeps every section
  up to the commands whole, cuts the `--json` keys to a pointer, and lists the
  commands as an index. Its build fails when a `## ` section of `AGENTS.md`
  is missing, new or moved, so edit `AGENTS.md` and the site follows.
- `/llms.txt` is copied as it is, and served as plain text.
- `cli.md` and `docs.md` start with front matter: `title`, `description`, and
  `path`, the site path of the page. `docs.md` also has `section` and `order`,
  the keys of the site's docs collection.
- A link in a page here is a site path from the table above. The site keeps
  it as it is.
- `docs/quickstart.md` and `docs/commands.md` link with repo paths (for
  example `commands.md` or `screens/start.svg`). The site rewrites each one to
  its site path from the table when it copies the file.
- `disclaimer.md` is the Microsoft disclaimer. `cli.md` and `docs.md` end with
  its text, word for word. A test keeps the copies the same as the source.

`tests/test_site.py` holds these rules: every link resolves, every `fs`
command named is a real command, the disclaimer is in place, and `llms.txt`
has the llms.txt shape.
