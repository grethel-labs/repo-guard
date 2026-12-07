# Branding

The files in [`assets/brand/`](../assets/brand/) are the marks of repo-guard. They belong
to one family with the other Grethel Labs services and with
[OpsTend](https://github.com/grethel-labs/opstend). Every mark of the family follows the
same rules:

- **Tile.** A 64-unit square with corner radius 13 and a 2-unit edge.
- **Space.** The drawing keeps at least 10 units from the edge of the tile.
- **Drawing.** Dark solid bodies and one teal gesture: a stroke with round caps. At most
  two mint accents. No detail is smaller than 4 units, so the mark still reads at 16 px.
- **Light and dark.** `prefers-color-scheme` classes inside the SVG switch the colours;
  `logo-light.svg` and `logo-dark.svg` carry one scheme each.
- **Colours:** ink `#111827`, off-white `#F7F8FA`, teal `#0B7168` on light and `#2DB8A8`
  on dark backgrounds, mint `#A4F2E3`.
- **Wordmark.** The tile, then the name in lowercase in Inter ExtraBold (800) with
  letter-spacing −1, and under it "BY GRETHEL LABS" in Inter SemiBold (600) with
  letter-spacing 2. Text is Inter (SIL Open Font License 1.1), converted to paths with its
  kerning; no font is loaded.

The idea of this mark: a shield with a check, held in the cycle that keeps it current. The
cycle is a teal ring with an arrow head, drawn as a filled triangle so that it stays
readable at small sizes.

| File | Use |
| --- | --- |
| `icon.svg` | the tile alone; follows the colour scheme of the viewer; the web app's icon |
| `logo.svg` | tile and wordmark; follows the colour scheme |
| `logo-light.svg`, `logo-dark.svg` | for light and dark backgrounds |
| `banner.svg` | 1600 × 440: tile, name, one line and byline |

The diagrams in `docs/diagrams/` are drawn from `.puml` sources with
[excaliplant](https://github.com/grethel-labs/excaliplant) in the family's themes
(`scripts/render-diagrams.sh`).

Apache-2.0 does not grant trademark rights. Ask Grethel Labs before using the marks
outside this project.
