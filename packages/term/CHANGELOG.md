# Changelog

All notable changes to ctx-term are documented in this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.1] - 2026-12-10

### Changed

- **Incremental streaming GenUI rendering** — parses only changed source lines
  and reuses painted rows when the definition tree is unchanged, reducing work
  on successive streamed frames.
- **Terminal mouse drag reporting** — enables button-motion tracking so hosts can
  respond to held-drag events.


### Changed

- **Silent `except Exception: pass` now logs** — the GenUI parser/painter's
  best-effort catches (a bad component argument making a call null, a failed
  clipboard copy) report at debug level with `exc_info=True` instead of being
  swallowed. `ruff`'s `S110`/`S112` reject silent handlers, and `BLE001` marks
  the remaining intentional broad catches (genui, keys, latex, terminal) with an
  explicit `# noqa` reason.
- **Mouse reporting now includes drag** — the terminal enables button-motion
  tracking (`?1002h`) alongside the click mode, so a held-drag arrives as
  `mouse:move:...` events a host can drive resizing and other direct
  manipulation with.
- **Streaming `GenUI` renders incrementally** — parse results are memoized per
  source line and the painted rows are cached against the definition tree, so a
  streamed chunk only re-parses the lines that changed and a frame whose tree is
  unchanged reuses its rows instead of re-evaluating and repainting the page. On
  the demo program, late-stream frames drop from ~10 ms to under 1 ms; only
  complete lines are memoized, so a half-written streaming tail cannot bloat the
  cache.
