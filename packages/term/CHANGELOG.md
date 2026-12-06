# Changelog

All notable changes to ctx-term are documented in this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
