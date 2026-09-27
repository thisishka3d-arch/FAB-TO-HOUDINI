"""
fab_to_houdini.py
=================
Import FAB / Quixel Megascans assets into Houdini from their JSON metadata.

Design principle
----------------
The JSON's `uri` fields point at Quixel's CDN layout (EXR/JPG, tier_0..tier_3)
and almost never match what Bridge actually wrote to disk (e.g. it renames to
`Wild_Grass_vczndjqja_Mid_2K_BaseColor.jpg`). So we use the JSON only for
*semantics* -- which maps exist, their colour space, billboard-vs-main,
variation/LOD/tri counts -- and resolve real files by scanning the folder and
matching tokens. That works for any quality/format the user downloaded.

The parsing + resolution layer has no Houdini dependency, so it can be run and
unit-tested from plain Python. The `hou`-dependent builder is guarded at the
bottom and only imported when actually inside Houdini.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# --- Map role -> how Houdini should treat it ---------------------------------
# We trust the JSON `colorSpace` ('sRGB' | 'Linear') but force known data maps
# to raw, because a mislabelled normal/roughness wrecks the look.
DATA_MAPS = {
    "normal", "roughness", "gloss", "opacity", "translucency",
    "displacement", "bump", "cavity",
}
COLOR_MAPS = {"basecolor", "specular"}  # specular is an RGB map in Megascans


def colorspace_for(map_type: str, json_cs: str) -> str:
    """Return 'srgb' or 'raw' for a given map."""
    if map_type in DATA_MAPS:
        return "raw"
    if map_type in COLOR_MAPS:
        return "srgb"
    return "srgb" if (json_cs or "").lower() == "srgb" else "raw"


# --- Data model --------------------------------------------------------------
@dataclass
class TextureMap:
    map_type: str            # basecolor, normal, roughness, ...
    is_billboard: bool
    json_uri: str
    color_space: str         # 'srgb' | 'raw'  (resolved, Houdini-ready)
    resolution: str = ""
    file_path: Optional[Path] = None   # filled by the resolver


@dataclass
class MeshLOD:
    variation: int           # 1..8
    var_label: str           # VarA..VarH
    lod: int
    tris: int
    json_uri: str
    file_path: Optional[Path] = None


@dataclass
class FabAsset:
    asset_id: str
    name: str
    asset_type: str
    camera_facing_billboard: bool
    maps: list[TextureMap] = field(default_factory=list)
    meshes: list[MeshLOD] = field(default_factory=list)
    translucency_tint: Optional[tuple] = None
    base_color_controls: Optional[list] = None
    mesh_open: bool = False        # semanticTags 3d_mesh == "Open"
    needs_cutout: bool = False     # open mesh + opacity map -> wants a sprite cutout

    # convenience views -------------------------------------------------------
    def main_maps(self) -> dict[str, TextureMap]:
        return {m.map_type: m for m in self.maps if not m.is_billboard}

    def billboard_maps(self) -> dict[str, TextureMap]:
        return {m.map_type: m for m in self.maps if m.is_billboard}

    def variations(self) -> list[int]:
        return sorted({m.variation for m in self.meshes})

    def mesh(self, variation: int, lod: int = 0) -> Optional[MeshLOD]:
        cands = [m for m in self.meshes if m.variation == variation]
        if not cands:
            return None
        # exact lod if present, else the lowest available lod >= requested
        exact = [m for m in cands if m.lod == lod]
        if exact:
            return min(exact, key=lambda m: m.file_path is None)  # prefer resolved
        return min(cands, key=lambda m: abs(m.lod - lod))


VAR_LETTERS = "ABCDEFGH"


def _var_letter(n: int) -> str:
    return VAR_LETTERS[n - 1] if 1 <= n <= len(VAR_LETTERS) else f"Var{n}"


# --- Parsing (JSON -> data model) -------------------------------------------
def parse_fab_json(json_path: str | Path) -> FabAsset:
    data = json.loads(Path(json_path).read_text())

    asset = FabAsset(
        asset_id=data.get("id", ""),
        name=data.get("name", "asset"),
        asset_type=data.get("semanticTags", {}).get("asset_type", ""),
        camera_facing_billboard=bool(
            data.get("semanticTags", {}).get("3d_mesh")  # presence hint
            or any(m.get("key") == "cameraFacingBillboard" and m.get("value")
                   for m in data.get("meta", []))
        ),
    )

    # de-dupe map types (JSON lists every tier/format); keep one logical entry
    seen_main, seen_bb = set(), set()
    for m in data.get("maps", []):
        t = m.get("type")
        if t and t not in seen_main:
            seen_main.add(t)
            asset.maps.append(TextureMap(
                map_type=t, is_billboard=False, json_uri=m.get("uri", ""),
                color_space=colorspace_for(t, m.get("colorSpace", "")),
                resolution=m.get("resolution", ""),
            ))
    for m in data.get("billboards", []):
        t = m.get("type")
        if t and t not in seen_bb:
            seen_bb.add(t)
            asset.maps.append(TextureMap(
                map_type=t, is_billboard=True, json_uri=m.get("uri", ""),
                color_space=colorspace_for(t, m.get("colorSpace", "")),
                resolution=m.get("resolution", ""),
            ))

    # cutout detection: an "Open" mesh that ships an opacity map uses alpha
    # cards somewhere and wants a hard sprite cutout; a "Closed" solid (rock)
    # or anything without an opacity map does not.
    asset.mesh_open = (data.get("semanticTags", {})
                       .get("3d_mesh", "").lower() == "open")
    has_opacity = any(not m.is_billboard and m.map_type == "opacity"
                      for m in asset.maps)
    asset.needs_cutout = asset.mesh_open and has_opacity

    # meshes: 3D plants tag models type="lod" with variation+lod; 3D assets
    # (rocks, props) have none of those -- just one mesh per tier. Accept any
    # mesh payload by mimeType (skip ZBrush .ztl, gltf, etc). Default missing
    # variation/lod, and keep one logical entry per (variation, lod), preferring
    # the lowest tier (highest detail).
    best: dict[tuple, dict] = {}
    for mdl in data.get("models", []):
        mime = mdl.get("mimeType", "")
        if not any(fmt in mime for fmt in ("fbx", "obj", "alembic", "abc")):
            continue
        var = mdl.get("variation", 1)
        lod = mdl.get("lod", 0)
        key = (var, lod)
        if key not in best or mdl.get("tier", 99) < best[key].get("tier", 99):
            best[key] = mdl
    for (var, lod), mdl in sorted(best.items()):
        asset.meshes.append(MeshLOD(
            variation=var, var_label=_var_letter(var), lod=lod,
            tris=mdl.get("tris", 0), json_uri=mdl.get("uri", ""),
        ))

    # useful material params (tints) ------------------------------------------
    for grp in data.get("material_params", {}).get("material", []):
        if grp.get("Name") == "Translucency Tint":
            v = grp.get("Value", [])
            if len(v) >= 3:
                asset.translucency_tint = tuple(v[:3])
        if grp.get("Name") == "Base Color Controls":
            asset.base_color_controls = grp.get("Value")

    return asset


# --- Disk resolution (data model -> real files) ------------------------------
TEX_EXTS = (".exr", ".png", ".jpg", ".jpeg", ".tga", ".tiff", ".tif")
MESH_EXTS = (".fbx", ".obj", ".abc", ".usd", ".usdc", ".usda")

# tokens that identify each map type inside a filename (case-insensitive)
MAP_TOKENS = {
    "basecolor": ["basecolor", "albedo", "diffuse"],
    "normal": ["normal"],
    "roughness": ["roughness"],
    "gloss": ["gloss"],
    "opacity": ["opacity", "alpha"],
    "translucency": ["translucency"],
    "displacement": ["displacement", "height"],
    "bump": ["bump"],
    "specular": ["specular"],
    "cavity": ["cavity"],
    "ao": ["ao", "ambientocclusion", "occlusion"],
}


def _classify_texture(fname: str) -> Optional[tuple[str, bool]]:
    """Return (map_type, is_billboard) for a texture filename, or None."""
    low = fname.lower()
    is_bb = "billboard" in low
    # check longer/more-specific tokens first to avoid 'normal' matching inside
    for mtype, tokens in MAP_TOKENS.items():
        for tok in tokens:
            if re.search(rf"(?:^|[_\-]){re.escape(tok)}(?:[_\-.]|$)", low):
                return mtype, is_bb
    return None


def resolve_files(asset: FabAsset, download_dir: str | Path,
                  prefer_ext: Optional[list[str]] = None) -> None:
    """Match logical maps/meshes to real files on disk, in-place."""
    root = Path(download_dir)
    tex_files = [p for p in root.rglob("*") if p.suffix.lower() in TEX_EXTS]
    mesh_files = [p for p in root.rglob("*") if p.suffix.lower() in MESH_EXTS]

    def ext_rank(p: Path) -> int:
        if not prefer_ext:
            return 0
        s = p.suffix.lower().lstrip(".")
        return prefer_ext.index(s) if s in prefer_ext else len(prefer_ext)

    # textures
    bucket: dict[tuple[str, bool], list[Path]] = {}
    for p in tex_files:
        cls = _classify_texture(p.name)
        if cls:
            bucket.setdefault(cls, []).append(p)
    for tex in asset.maps:
        cands = bucket.get((tex.map_type, tex.is_billboard), [])
        if cands:
            tex.file_path = sorted(cands, key=ext_rank)[0]

    # meshes: match by whichever tokens the filenames actually carry. Multi-
    # variation plants have VarX + LODY; single rocks/props have neither, so
    # only filter on a token when it is actually present in the files, otherwise
    # fall back to the lone mesh file.
    def _tok(name, token):
        return re.search(rf"(?:^|[_\-.]){re.escape(token)}(?=[_\-.]|$)",
                         name, re.I) is not None
    multi_var = len(asset.variations()) > 1
    any_lod = any(re.search(r"(?:^|[_\-.])lod\d", p.name, re.I) for p in mesh_files)
    for mesh in asset.meshes:
        cands = list(mesh_files)
        if multi_var:
            cands = [p for p in cands if _tok(p.name, f"var{mesh.var_label}")]
        if any_lod:
            lodc = [p for p in cands if _tok(p.name, f"lod{mesh.lod}")]
            if lodc:
                cands = lodc
        if cands:
            mesh.file_path = sorted(cands, key=ext_rank)[0]


# --- Dry-run report (no Houdini needed) --------------------------------------
def report(asset: FabAsset) -> str:
    lines = [f"Asset: {asset.name}  (id={asset.asset_id}, type={asset.asset_type})",
             f"Mesh: {'Open' if asset.mesh_open else 'Closed'}  ->  "
             f"opacity cutout (sprite): {'ON' if asset.needs_cutout else 'off'}",
             f"Translucency tint: {asset.translucency_tint}", ""]
    lines.append("MAIN MAPS")
    for t, m in asset.main_maps().items():
        ok = m.file_path.name if m.file_path else "-- not found on disk --"
        lines.append(f"  {t:13} [{m.color_space:4}]  {ok}")
    lines.append("BILLBOARD MAPS")
    for t, m in asset.billboard_maps().items():
        ok = m.file_path.name if m.file_path else "-- not found on disk --"
        lines.append(f"  {t:13} [{m.color_space:4}]  {ok}")
    lines.append(f"MESHES ({len(asset.variations())} variations)")
    for v in asset.variations():
        m = asset.mesh(v, lod=0)
        ok = m.file_path.name if (m and m.file_path) else "-- not found --"
        tris = m.tris if m else "?"
        lines.append(f"  Var{_var_letter(v)} LOD0  ({tris} tris)  {ok}")
    return "\n".join(lines)


# =============================================================================
# Houdini builder (only runs inside Houdini)
# =============================================================================
# Node *type* names below are confirmed stable. Parameter / input names on
# StandardMaterial drift between Redshift builds, so every parm/connection goes
# through a defensive helper that records misses in BUILD_LOG instead of
# raising. After a run, inspect BUILD_LOG (or call dump_interface) and tell me
# what didn't bind so we can pin names to your exact Redshift version.

BUILD_LOG: list[str] = []

# OCIO colour-space name candidates, resolved against the *active* OCIO config
# at build time (see _resolve_colorspace). A bare "sRGB" is a valid role in
# Houdini's older default configs but not in the ACES-based config Houdini 22
# ships by default (there it's an alias: "sRGB - Texture" /
# "Utility - sRGB - Texture" / "srgb_texture", resolving to the real name
# "sRGB Encoded Rec.709 (sRGB)") -- Redshift otherwise warns
# 'Color Space "sRGB" was not found'. Add your own config's name/alias here if
# neither list matches.
CS_SRGB_CANDIDATES = ["sRGB", "sRGB - Texture", "Utility - sRGB - Texture", "srgb_texture"]
CS_RAW_CANDIDATES = ["Raw", "raw", "Utility - Raw"]

_colorspace_cache: dict[tuple, str] = {}


def _resolve_colorspace(candidates: list[str]) -> str:
    """Return the first candidate name/alias that exists in the session's
    active OCIO config (resolved to its canonical name), so Redshift doesn't
    warn about an unrecognized color space. Falls back to the first candidate
    unchanged if OCIO can't be queried (no $OCIO env, or PyOpenColorIO isn't
    available) -- same defensive spirit as the parm/input binding below."""
    key = tuple(candidates)
    if key in _colorspace_cache:
        return _colorspace_cache[key]
    result = candidates[0]
    try:
        import hou
        import PyOpenColorIO as OCIO
        ocio_path = hou.getenv("OCIO")
        if ocio_path:
            config = OCIO.Config.CreateFromFile(ocio_path)
            for name in candidates:
                cs = config.getColorSpace(name)
                if cs is not None:
                    result = cs.getName()
                    break
            else:
                BUILD_LOG.append(
                    f"none of {candidates} found in active OCIO config; using {result!r}")
    except Exception as e:
        BUILD_LOG.append(f"OCIO colour space resolution skipped ({e}); using {result!r}")
    _colorspace_cache[key] = result
    return result

# Material node type to build, keyed by the `material_type` argument.
# "auto" tries OpenPBRMaterial first -- Redshift's current ubershader (default
# for new material builders as of the 2026.x plugin line / Houdini 22) -- and
# falls back to the classic StandardMaterial on older Redshift installs where
# OpenPBRMaterial doesn't exist yet.
MATERIAL_TYPE_CANDIDATES = {
    "auto": ["redshift::OpenPBRMaterial", "redshift::StandardMaterial", "redshift::Material"],
    "openpbr": ["redshift::OpenPBRMaterial"],
    "standard": ["redshift::StandardMaterial", "redshift::Material"],
}

# Default LOD for an instancing library. LOD0 on this asset is up to ~200k tris
# per clump -- far too heavy to scatter in the thousands. LOD1/LOD2 are sane.
DEFAULT_SCATTER_LOD = 1

# Subsurface weight used for leaf translucency. Thin blades need this low or the
# multiple-scatter SSS reads as a flat blue cast. 0.0 disables it entirely.
TRANSLUCENCY_WEIGHT = 0.12

# Object-level uniform scale applied to the imported library. Megascans assets
# come in centimetre-ish scale; 0.01 brings them to a sane metres scene scale.
DEFAULT_OBJ_SCALE = 0.01

# RS Sprite opacity-cutout threshold: values below this in the stencil are
# clipped away. Lower keeps more of the leaf edge; 0.5 is Redshift's default.
SPRITE_THRESHOLD = 0.1


def _set_parm(node, names, value):
    """Set the first existing parm from `names`. Works through parmTuple so it
    handles vector/colour parms: a scalar is broadcast across all components,
    and a string form is tried if the parm type disagrees (RS menus etc.).
    Log on miss."""
    if isinstance(names, str):
        names = [names]
    for n in names:
        pt = node.parmTuple(n)
        if pt is None:
            continue
        ncomp = len(pt)
        if isinstance(value, (tuple, list)):
            candidates = [tuple(value)]
        else:
            candidates = [(value,) * ncomp, (str(value),) * ncomp]
        last = None
        for v in candidates:
            try:
                pt.set(v)
                return True
            except Exception as e:
                last = e
        BUILD_LOG.append(f"set {node.name()}.{n} failed: {last}")
        return False
    BUILD_LOG.append(f"no parm {names} on {node.type().name()} ({node.name()})")
    return False


def _connect(dst, input_names, src, src_out=0):
    """setNamedInput with fallbacks; log on miss."""
    if isinstance(input_names, str):
        input_names = [input_names]
    for name in input_names:
        try:
            dst.setNamedInput(name, src, src_out)
            return True
        except Exception:
            continue
    try:
        avail = list(dst.inputNames())
    except Exception:
        avail = "?"
    BUILD_LOG.append(
        f"no input {input_names} on {dst.type().name()} ({dst.name()}); "
        f"available inputs: {avail}")
    return False


def _create(parent, type_candidates, name):
    """Create the first node type that exists."""
    import hou
    if isinstance(type_candidates, str):
        type_candidates = [type_candidates]
    for t in type_candidates:
        try:
            return parent.createNode(t, name)
        except hou.OperationFailed:
            continue
    raise hou.OperationFailed(f"None of these node types exist: {type_candidates}")


def dump_interface(node) -> str:
    """Print a node's parm + input names -- paste this back to me to fix binds."""
    parms = ", ".join(sorted(p.name() for p in node.parms()))
    try:
        inputs = ", ".join(node.inputNames())
    except Exception:
        inputs = "?"
    return f"{node.type().name()}\nINPUTS: {inputs}\nPARMS: {parms}"


def build_redshift_material(asset: FabAsset, mat_context_path: str = "/mat",
                            use_opacity=None, material_type: str = "auto"):
    """Build an RS Material Builder wired from the maps.
    use_opacity: None = auto-detect from the asset (Open mesh + opacity map),
    True/False = force on/off.
    material_type: "auto" (OpenPBRMaterial if available, else StandardMaterial),
    "openpbr", or "standard" -- see MATERIAL_TYPE_CANDIDATES.
    Returns the redshift_vopnet."""
    import hou
    if use_opacity is None:
        use_opacity = asset.needs_cutout
    cs_srgb = _resolve_colorspace(CS_SRGB_CANDIDATES)
    cs_raw = _resolve_colorspace(CS_RAW_CANDIDATES)
    mat_ctx = hou.node(mat_context_path) or hou.node("/").createNode("matnet", "mat")

    safe = re.sub(r"\W+", "_", asset.name).strip("_") or asset.asset_id
    builder = mat_ctx.createNode("redshift_vopnet", f"{safe}_RS")

    # output node ('Redshift Material') is auto-created inside the vopnet
    out = next((c for c in builder.children()
                if c.type().name() in ("redshift_material", "redshift::Material")), None)
    if out is None:
        out = _create(builder, ["redshift_material"], "redshift_material1")

    candidates = MATERIAL_TYPE_CANDIDATES.get(material_type, MATERIAL_TYPE_CANDIDATES["auto"])
    std = _create(builder, candidates, "Material")
    # OpenPBRMaterial's layer parms follow the OpenPBR spec's own naming
    # (specular_roughness, subsurface_*, geometry_*) rather than StandardMaterial's
    # legacy names (refl_roughness, ms_*) -- branch on which type actually got made.
    is_openpbr = std.type().name().endswith("OpenPBRMaterial")

    mm = asset.main_maps()

    def texnode(map_type, colorspace):
        m = mm.get(map_type)
        if not (m and m.file_path):
            BUILD_LOG.append(f"skip {map_type}: no file on disk")
            return None
        t = _create(builder, ["redshift::TextureSampler"], f"tex_{map_type}")
        _set_parm(t, ["tex0"], str(m.file_path))
        _set_parm(t, ["tex0_colorSpace", "tex0_color_space"], colorspace)
        return t

    # base colour (same token, "base_color", on both StandardMaterial and
    # OpenPBRMaterial -- confirmed against the installed Redshift 2026 plugin)
    bc = texnode("basecolor", cs_srgb)
    if bc:
        _connect(std, ["base_color"], bc)

    # roughness (asset has a real roughness map; gloss also present if you'd
    # rather invert it -- both materials have a 'gloss->roughness' invert toggle)
    rg = texnode("roughness", cs_raw)
    if rg:
        rough_names = (["specular_roughness", "refl_roughness"] if is_openpbr
                       else ["refl_roughness", "specular_roughness"])
        _connect(std, rough_names, rg)

    # normal -> RS Bump Map (Input Map Type = Tangent-Space Normal) -> the
    # material's normal/bump input. This is Redshift's preferred route; the
    # standalone NormalMap node is the older back-compat path. Quixel ships
    # OpenGL-convention normals -- if the surface reads inverted, flip green on
    # the texture node.
    ntex = texnode("normal", cs_raw)
    if ntex:
        bump = _create(builder, ["redshift::BumpMap"], "bumpmap")
        _set_parm(bump, ["inputType", "input_map_type", "inputmaptype"], 1)  # 1 = Tangent-Space Normal
        _connect(bump, ["input", "bumpMap", "tex0"], ntex)
        bump_input_names = (["geometry_normal", "bump_input"] if is_openpbr
                            else ["bump_input", "geometry_normal"])
        _connect(std, bump_input_names, bump)

    # translucency -- leaf light transmission. Multiple-scatter subsurface is
    # built for thick solids, so on thin blades a high weight reads as a flat
    # blue SSS cast -- keep the weight low for a subtle backlit-leaf hint only.
    # StandardMaterial uses ms_color/ms_amount/ms_radius; OpenPBRMaterial uses
    # subsurface_color/subsurface_weight/subsurface_radius.
    if is_openpbr:
        sss_color_names = ["subsurface_color", "ms_color"]
        sss_amount_names = ["subsurface_weight", "ms_amount"]
        sss_radius_names = ["subsurface_radius", "ms_radius"]
        thin_names = ["geometry_thin_walled", "refr_thin_walled", "thin_walled"]
    else:
        sss_color_names = ["ms_color"]
        sss_amount_names = ["ms_amount"]
        sss_radius_names = ["ms_radius"]
        thin_names = ["refr_thin_walled", "thin_walled"]
    tl = texnode("translucency", cs_raw)
    if tl:
        _connect(std, sss_color_names, tl)
        _set_parm(std, sss_amount_names, TRANSLUCENCY_WEIGHT)
        _set_parm(std, sss_radius_names, 0.1)
    elif asset.translucency_tint:
        _set_parm(std, sss_color_names, asset.translucency_tint)
        _set_parm(std, sss_amount_names, TRANSLUCENCY_WEIGHT)
    _set_parm(std, thin_names, 1)

    # surface -> output, routed through an RS Sprite cutout when the asset needs
    # it. The Sprite does a hard alpha clip (no semi-transparency), so foliage
    # gaps read cleanly and no partial transparency can bleed the dome through.
    # It reads its own stencil from colour intensity, forced to gamma 1.0.
    surface = std
    if use_opacity:
        opm = mm.get("opacity")
        if opm and opm.file_path:
            sprite = _create(builder, ["redshift::Sprite"], "sprite_cutout")
            _set_parm(sprite, ["tex0"], str(opm.file_path))
            _set_parm(sprite, ["tex0_colorSpace", "tex0_color_space"], cs_raw)
            _set_parm(sprite, ["mode", "alphaSource"], 0)    # 0 = colour intensity
            _set_parm(sprite, ["threshold", "cutoff"], SPRITE_THRESHOLD)
            _connect(sprite, ["input", "Shader", "beauty", "shader"], std)
            surface = sprite
        else:
            BUILD_LOG.append("cutout wanted but no opacity map resolved on disk")

    try:
        out.setInput(0, surface)
    except Exception:
        _connect(out, ["Surface", "shader", "input"], surface)

    builder.layoutChildren()
    return builder


def build_geo_scatter_ready(asset: FabAsset, rs_builder=None,
                            lod: int = DEFAULT_SCATTER_LOD,
                            obj_scale: float = DEFAULT_OBJ_SCALE):
    """One geo object holding all variations as packed primitives, each tagged
    with a `variant` int + `name` string attribute -> ready to Copy-to-Points /
    instance onto scattered terrain points (use `variant` as the piece attr)."""
    import hou
    obj = hou.node("/obj")
    safe = re.sub(r"\W+", "_", asset.name).strip("_") or asset.asset_id
    geo = obj.createNode("geo", safe)

    merge = geo.createNode("merge", "ALL_VARIATIONS")
    for v in asset.variations():
        mesh = asset.mesh(v, lod)
        if not (mesh and mesh.file_path):
            BUILD_LOG.append(f"variation {v}: no LOD{lod} file on disk")
            continue
        fnode = geo.createNode("file", f"import_{mesh.var_label}")
        fnode.parm("file").set(str(mesh.file_path))

        # pack each variation into ONE packed primitive (default Pack behaviour)
        pack = fnode.createOutputNode("pack", f"pack_{mesh.var_label}")

        # tag the packed prim with variant id + name AS PRIMITIVE attributes,
        # so Copy-to-Points can use `variant` as the piece attribute
        tag = pack.createOutputNode("attribwrangle", f"tag_{mesh.var_label}")
        tag.parm("class").set(1)  # 1 = primitive
        tag.parm("snippet").set(
            f'i@variant = {v};\ns@name = "{mesh.var_label}";')

        merge.setNextInput(tag)

    # scale at SOP level, NOT object level. An object-level transform does not
    # travel through Object Merge or Copy to Points (both read SOP geometry), so
    # the scale is baked into the packed prims here and follows them everywhere.
    scale_sop = merge.createOutputNode("xform", "scale_to_scene")
    _set_parm(scale_sop, ["scale"], obj_scale)
    last = scale_sop

    # assign the single shared Redshift material to the whole library
    if rs_builder is not None:
        matsop = scale_sop.createOutputNode("material", "assign_material")
        _set_parm(matsop, ["shop_materialpath1", "shop_materialpath"],
                  rs_builder.path())
        last = matsop

    out = last.createOutputNode("null", "OUT_LIBRARY")
    out.setDisplayFlag(True)
    out.setRenderFlag(True)

    geo.layoutChildren()
    return geo


def build_separate_variants(asset: FabAsset, rs_builder=None,
                            lod: int = DEFAULT_SCATTER_LOD,
                            obj_scale: float = DEFAULT_OBJ_SCALE):
    """One geo container PER variation instead of a single merged library --
    each is standalone packed, scaled, and materialed. Use this when feeding an
    object-level instancer (e.g. Easy Instancing) that picks separate source
    containers. Returns the list of created geo objects."""
    import hou
    obj = hou.node("/obj")
    base = re.sub(r"\W+", "_", asset.name).strip("_") or asset.asset_id
    mat_path = rs_builder.path() if rs_builder is not None else None
    multi = len(asset.variations()) > 1
    geos = []
    for v in asset.variations():
        mesh = asset.mesh(v, lod)
        if not (mesh and mesh.file_path):
            BUILD_LOG.append(f"variation {v}: no LOD{lod} file on disk")
            continue
        name = "{}_Var{}".format(base, mesh.var_label) if multi else base
        geo = obj.createNode("geo", name)

        fnode = geo.createNode("file", f"import_{mesh.var_label}")
        fnode.parm("file").set(str(mesh.file_path))
        pack = fnode.createOutputNode("pack", f"pack_{mesh.var_label}")
        tag = pack.createOutputNode("attribwrangle", f"tag_{mesh.var_label}")
        tag.parm("class").set(1)
        tag.parm("snippet").set(
            f'i@variant = {v};\ns@name = "{mesh.var_label}";')
        scale_sop = tag.createOutputNode("xform", "scale_to_scene")
        _set_parm(scale_sop, ["scale"], obj_scale)
        last = scale_sop
        if mat_path:
            matsop = scale_sop.createOutputNode("material", "assign_material")
            _set_parm(matsop, ["shop_materialpath1", "shop_materialpath"],
                      mat_path)
            last = matsop
        out = last.createOutputNode("null", "OUT")
        out.setDisplayFlag(True)
        out.setRenderFlag(True)
        geo.layoutChildren()
        geos.append(geo)

    obj.layoutChildren()
    return geos


def import_asset(json_path: str, download_dir: str,
                 lod: int = DEFAULT_SCATTER_LOD, prefer_ext=None,
                 use_opacity=None,
                 obj_scale: float = DEFAULT_OBJ_SCALE,
                 separate_variants: bool = False,
                 material_type: str = "auto"):
    """Top-level entry: parse -> resolve -> build material + geo.
    Run from Houdini's Python shell:
        import fab_to_houdini as f
        f.import_asset(r"C:/.../vczndjqja.json", r"C:/.../WildGrass")
    separate_variants=True makes one geo container per variation (for object-
    level instancers); otherwise all variations merge into one packed library.
    material_type: "auto" (OpenPBRMaterial when the installed Redshift ships it,
    else StandardMaterial), "openpbr", or "standard" -- forces one or the other.
    Returns (geo_or_list_of_geos, rs_material)."""
    BUILD_LOG.clear()
    asset = parse_fab_json(json_path)
    resolve_files(asset, download_dir, prefer_ext=prefer_ext or ["exr", "png", "jpg"])
    print(report(asset))
    rs = build_redshift_material(asset, use_opacity=use_opacity, material_type=material_type)
    if separate_variants:
        result = build_separate_variants(asset, rs_builder=rs, lod=lod,
                                         obj_scale=obj_scale)
    else:
        result = build_geo_scatter_ready(asset, rs_builder=rs, lod=lod,
                                         obj_scale=obj_scale)
    if BUILD_LOG:
        print("\n--- BUILD LOG (paste this back if anything didn't bind) ---")
        print("\n".join(BUILD_LOG))
    else:
        print("\n--- BUILD LOG: clean, everything bound OK ---")
    return result, rs


def browse_and_import(lod: int = DEFAULT_SCATTER_LOD,
                      obj_scale: float = DEFAULT_OBJ_SCALE,
                      use_opacity=None,
                      separate_variants: bool = False,
                      material_type: str = "auto"):
    """Pop Houdini's file chooser, pick a FAB asset JSON, import everything.
    The asset folder is taken as the JSON's own folder. Bind this to a shelf
    tool or run from the Python Shell:  fab_to_houdini.browse_and_import()"""
    import hou
    path = hou.ui.selectFile(
        title="Select FAB / Megascans asset JSON",
        pattern="*.json",
        chooser_mode=hou.fileChooserMode.Read,
    )
    if not path:
        return None
    path = hou.expandString(path)
    folder = str(Path(path).parent)
    return import_asset(path, folder, lod=lod, use_opacity=use_opacity,
                        obj_scale=obj_scale,
                        separate_variants=separate_variants,
                        material_type=material_type)


# --- CLI for standalone testing ----------------------------------------------
if __name__ == "__main__":
    import sys
    json_path = sys.argv[1] if len(sys.argv) > 1 else "vczndjqja.json"
    dl_dir = sys.argv[2] if len(sys.argv) > 2 else "."
    a = parse_fab_json(json_path)
    resolve_files(a, dl_dir, prefer_ext=["exr", "png", "jpg"])
    print(report(a))
