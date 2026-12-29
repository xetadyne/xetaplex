# Code Style

## Kernel sources

For Direct, edit a [prepared copy](components/xetafs-direct/patches/README.md)
and refresh the patch. Keep `upstream/` pristine. Edit the Synchronized
module directly.

Follow Linux kernel conventions in both components. Use tabs with
eight-column tab stops for indentation. Keep upstream formatting and notices
intact. Limit changes to the lines required by the patch.

## Other code

- Aim for line lengths of 80 characters or fewer. You may exceed this limit for
  lines that would otherwise become less readable, such as long literals, URLs,
  generated identifiers, or declarations whose meaning is clearer on one line.
  Exception: Rust code follows `rustfmt`'s default formatting, and the
  repository intentionally does not configure a narrower `max_width`. For Rust,
  treat the 80-column target as aspirational for hand-written prose (doc and
  inline comments) and accept `rustfmt`'s default code width as authoritative
  rather than adding a `rustfmt.toml` to force reflow.
- Aim for file lengths of 1000 lines or fewer, with an eye toward modularity.
  Some files may naturally and acceptably exceed 1000 lines, including tests,
  Markdown, generated code, and code with large static map or table literals.
- Respect repository formatting configuration, including `.editorconfig`,
  `.gitattributes`, and language-specific formatters. Low-level defaults such
  as line endings, final newlines, character encoding, and indentation should
  come from those files.
- Document all code constructs according to language conventions, not just
  exported or public APIs. This includes packages, namespaces, files where the
  language convention supports file-level comments, types, functions, methods,
  constructors, destructors, constants, variables, enum values, fields,
  members, accessors, properties, test fixtures, test helpers, and comparable
  constructs. If a construct could reasonably appear in generated
  documentation, write documentation for it.
- Break non-trivial function bodies and code blocks into logical steps.
  Precede each step with a full-sentence inline comment, and separate steps
  with blank lines between those steps. Do not add blank lines merely to pad
  the beginning or end of a code block. These comments should describe the
  purpose of the block, not merely repeat individual statements. Very short
  functions, such as simple accessors or two- to three-line helpers, may rely
  on the function's documentation comment when additional inline comments would
  add no clarity.
- Use comments to explain behavior, invariants, algorithms, concurrency
  assumptions, ownership rules, error-handling decisions, platform assumptions,
  cross-module contracts, and the intent of logical code blocks.
- Keep comments synchronized with the code they describe. Update comments in
  the same change as the code, and treat stale comments as defects.
- Avoid comments that only restate a single self-evident statement without
  adding purpose, context, or structure.
- Code should be modular and well-documented. Avoid high cyclomatic complexity.
- Avoid large memory allocations. Prefer streaming or on-disk buffering when
  data may be large.
- Always format Rust with `cargo fmt` and run `cargo clippy -p <crate>
  --all-targets -- -D warnings` per changed crate, or `--workspace` for shared
  crates, workspace build settings or cross-crate contracts.
- When writing Go code, always use `go fmt`.

## Local tools

Run `task fmt`, `task lint` and `task test` from the repository root.
[Contributing](CONTRIBUTING.md) covers prerequisites, individual checks and
the optional `task hooks:install` command. Leave hook installation to the
person who owns the clone unless they request it.
