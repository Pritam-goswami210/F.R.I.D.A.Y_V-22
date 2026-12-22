# Third-party notices

## Roamies — weather rendering adaptation

F.R.I.D.A.Y.'s weather visualisation is adapted from **Roamies**:
<https://github.com/KenKaiii/Roamies>

Roamies is licensed under the **GNU Affero General Public License, version 3
(AGPL-3.0)**. A verbatim copy of that license is at
`static/vendor/roamies/LICENSE`.

### Files taken or adapted

| Friday file | Upstream source | What was used |
| --- | --- | --- |
| `static/vendor/roamies/world.js` | `showcase/roamies/world.js` | Copied verbatim. Natural Earth 110m country outlines (public-domain data), stored as `window.Roamie.world`. |
| `static/js/weather_visual.js` | `showcase/roamies/ink.js` (`drawMap`, `drawBars`, `card`/`cardHeader`), `showcase/roamies/glass.js` (`surface`, `chrome`, `typed`, `wrapRows`, `pen`, palette) | Adapted. See the file header for the modifications. |

### Modifications

- Rendering is driven by Friday's structured Open-Meteo payload instead of
  Roamies' "marks" and sidecar.
- Random hand-wobble was removed so a frame is deterministic.
- Cards are static; drag, close, pin, resize, save, and hit-testing were
  removed.
- The map is fixed to a window around the requested city, with one pin and a
  name plate.
- Bars use a real temperature axis that supports negative values.
- Text uses Friday's installed monospace stack instead of the Martian Mono
  font (not bundled here).
- Weather rows are built only from fields the weather service returned;
  missing values are omitted.
- Screen-reader text is produced by `static/js/app.js`.

### License obligations

This adaptation is a modified work distributed under AGPL-3.0. The applicable
obligations include:

- **Preserve notices.** The copyright and license notices in
  `static/vendor/roamies/` and the header of `static/js/weather_visual.js`
  must stay.
- **Source distribution.** If you distribute Friday or a build of it, you must
  provide the complete corresponding source of the adapted files (and the
  AGPL-covered work they form) under AGPL-3.0.
- **Network use (AGPL section 13).** If you let users interact with a modified
  version over a network, you must offer those users the corresponding source
  code of the version they are using. Friday is a local desktop app, but this
  applies if it is ever hosted or exposed remotely.
- **No relicensing.** The adapted files may not be presented as original
  Friday code or relicensed under different terms. This notice does not change
  the license of the rest of Friday; it applies only to the adapted files and
  the combined work as AGPL requires.

No other Roamies functionality was imported: no screen control, agents, voice,
3D, quizzes, or general drawing tools.
