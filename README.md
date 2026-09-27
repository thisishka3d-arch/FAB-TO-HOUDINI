# FAB to Houdini (Redshift)

A one-click importer that brings **FAB Format** assets into Houdini
with a ready-to-render **Redshift** material. Point it at the asset's `.json`
file and it builds the geometry and material for you — surviving FAB's file
renaming, color spaces, multiple mesh variations, and the usual Redshift node
quirks.

Built for and tested in **Houdini 21.0 (Python 3.11)** with **Redshift**;
now also verified against **Houdini 22.0 (Python 3.13)** with the
**Redshift 2026.9+** plugin, including its new **OpenPBR Material**.

<!-- Replace docs/example.jpg with a screenshot of your own result, or remove this line. -->

---
## What it does

- **Reads the FAB/Megascans JSON** for an asset and figures out its maps,
  meshes, color spaces, and material tints.
- **Finds the real files on disk** by matching filenames, instead of trusting
  the JSON's internal paths (FAB renames everything on download). Works
  whatever quality/format you downloaded.
- **Builds a Redshift material**: base color, roughness, normal (via a
  Bump Map node set to tangent-space normal), and subtle leaf translucency
  through subsurface. Defaults to the new **OpenPBR Material** on Redshift
  builds that ship it (Houdini 22 / Redshift 2026.x+), falling back to the
  classic **StandardMaterial** otherwise -- see **Material type** below.
- **Automatic opacity cutout.** If the asset is an *Open* mesh that ships an
  opacity map (foliage), it wires an **RS Sprite** hard-clip cutout. *Closed*
  solids (rocks, props) get a plain material. No dome-bleed, no guesswork.
- **Handles every asset shape:** multi-variation 3D plants *and* single-mesh
  3D assets; merged into one scatter-ready packed library, or split into one
  geo container per variation for object-level instancers.
- **Scene-scale on import** via a SOP-level transform (default `0.01`) that
  travels correctly through Object Merge and Copy to Points.

---

## Requirements

- Houdini (developed on 21.0, also verified on 22.0; should work on 20.x —
  match the `python3.Xlibs` folder to your Houdini's Python version:
  Houdini 22.0 ships Python 3.13, 21.0/20.5 ship Python 3.11, 20.0 ships 3.9/3.10).
- Redshift for Houdini (2026.9+ recommended on Houdini 22, for OpenPBR Material
  and USD Procedural support).

Check your Python version in Houdini's Python Shell with
`import sys; print(sys.version)` — the folder name below must match it.

---

## Install

Find your Houdini user prefs folder (run `hou.expandString("$HOUDINI_USER_PREF_DIR")`
in the Python Shell — e.g. `C:/Users/<you>/Documents/houdini22.0`).

1. **Library** — put `fab_to_houdini.py` in the `python3.Xlibs` subfolder for
   your Houdini's Python version (create it if missing):
   ```
   .../houdini22.0/python3.13libs/fab_to_houdini.py   (Houdini 22.x)
   .../houdini21.0/python3.11libs/fab_to_houdini.py   (Houdini 21.x)
   ```
2. **Panel** — put `fab_importer.pypanel` in the `python_panels` subfolder:
   ```
   .../houdini22.0/python_panels/fab_importer.pypanel
   ```
3. Restart Houdini.

---

## Usage

### Panel
On any pane: **+ ▸ New Pane Tab Type ▸ Misc ▸ Python Panel**, then pick
**FAB Importer** from the interface dropdown. Browse to the asset's `.json`,
set the options, and hit **Import Asset**.

Options:
- **LOD** — mesh LOD to import (`0` = heaviest).
- **Scale** — SOP-level uniform scale (default `0.01`).
- **Cutout** — `Auto` decides from the JSON (Open mesh + opacity map → sprite);
  `On`/`Off` force it.
- **Separate variants** — one geo container per variation instead of one merged
  library.
- **Material** — `Auto` builds an **OpenPBR Material** on Redshift builds that
  ship it (Houdini 22 / Redshift 2026.x+), falling back to the classic
  **StandardMaterial** otherwise; `OpenPBR`/`Standard` force one or the other.

### Shelf tool / Python Shell
```python
import fab_to_houdini
fab_to_houdini.browse_and_import()                       # file picker, auto everything
fab_to_houdini.browse_and_import(separate_variants=True) # split per variation
```

Or fully scripted:
```python
import fab_to_houdini
fab_to_houdini.import_asset(
    r"C:/path/to/asset.json",
    r"C:/path/to/asset_folder",
    lod=1,                  # mesh LOD
    obj_scale=0.01,         # SOP-level scale
    use_opacity=None,       # None = auto, True/False = force the sprite cutout
    separate_variants=False,
    material_type="auto",  # "auto" | "openpbr" | "standard"
)
```

---

## Scattering the merged library

The merged library (`OUT_LIBRARY`) is packed primitives, each tagged with a
`variant` int. To carpet a terrain:

1. **Scatter** points on your ground geo.
2. **Attribute Wrangle** on the points to randomize variation and transforms:
   ```vex
   int n = 6;                                       // number of variations
   i@variant = int(rand(@ptnum) * n) + 1;           // matches the source 1..n
   f@pscale  = fit01(rand(@ptnum * 1.7), 0.8, 1.3);
   p@orient  = quaternion(rand(@ptnum * 3.1) * 2 * $PI, {0,1,0});
   ```
3. **Copy to Points** — input 1 = `OUT_LIBRARY`, input 2 = the points, set
   **Piece Attribute** to `variant`.

Or use the **Separate variants** mode and feed the per-variation containers to
your own object-level instancer.

---

## Notes

- Redshift parameter and input names differ slightly between builds. The tool
  sets everything defensively and prints a **BUILD LOG** of anything it
  couldn't bind — if you see entries there on your version, they're easy to map
  to the correct names.
- **OCIO color space names are resolved live**, not hardcoded. Houdini 22's
  default project OCIO config is ACES-based and has no bare `"sRGB"` color
  space (Redshift warns `Color Space "sRGB" was not found` if you hardcode
  it) — the real name there is `"sRGB Encoded Rec.709 (sRGB)"`, aliased as
  `"sRGB - Texture"` / `"Utility - sRGB - Texture"` / `"srgb_texture"`. The
  tool now looks up the first matching alias in the *active* `$OCIO` config at
  build time and uses its canonical name, so this works whether you're on
  Houdini 21's old default config (plain `"sRGB"`) or Houdini 22's ACES one.
- **OpenPBR Material** (`redshift::OpenPBRMaterial`) and all the input names
  this tool wires on it (`base_color`, `specular_roughness`, `specular_color`,
  `specular_ior`, `transmission_weight`, `emission_color`/`emission_luminance`,
  `subsurface_color`/`subsurface_weight`/`subsurface_radius`, `geometry_normal`,
  `geometry_thin_walled`) were verified directly against the installed
  Redshift 2026.9.0 / Houdini 22.0.368 plugin (`hython`, node introspection) —
  not guessed. Future Redshift releases may still rename things; the BUILD LOG
  will tell you if anything stops binding.
- Surfaces and decals (texture-only, no mesh) aren't handled yet — these would
  want a material on a grid or as a tri-planar.

---

## License

See [LICENSE](LICENSE).
