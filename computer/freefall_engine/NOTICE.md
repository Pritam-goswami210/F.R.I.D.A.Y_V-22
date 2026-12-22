# Vendored Freefall engine subset

This package contains **adapted** components of the Freefall desktop agent
(<https://github.com/walidboulanouar/freefall>), used under the MIT License.

- Upstream commit: `67d375713405aab12cea4bc5eadab121d822af71` (main, pyproject v0.3.0)
- License: MIT — full text in `LICENSE` below.
- Copyright (c) 2026 Freefall contributors.

## Vendored files (unchanged unless noted)

`_win32.py`, `types.py`, `clock.py`, `commands.py`, `draw.py`,
`open_links.py`, `tlds.py`, `platforms.py`,
`act/{backend,events,executor,interrupt,interrupt_win,keys,mapping,quartz,windows}.py`,
`capture/{gate,displays,displays_win}.py`,
`safety/{gate,killswitch,acting,terminal}.py`,
`decide/{base,local}.py`

## Adaptations (Friday-side)

1. `capture/__init__.py` — upstream also exports `FrameRing` (background
   capture thread); Friday samples the screen **on demand**, so `ring.py`,
   `capturer.py` and `backends.py` (mss) are not vendored. The PIL ImageGrab
   grab lives in `computer/desktop_engine.py`.
2. `decide/__init__.py` — upstream version registers remote decider vendors and
   imports `config`/`providers`; Friday only uses the offline `LocalDecider`,
   so the package init exports the base types only.
3. `act/__init__.py`, `safety/__init__.py`, `capture/__init__.py` — trimmed
   package inits as above (`safety/__init__.py` kept upstream-identical).

Everything else is byte-identical to upstream at the commit above. The
Friday-owned façade (`computer/desktop_engine.py`) is new code and is not part
of this package.

## LICENSE

MIT License

Copyright (c) 2026 Freefall contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
