# ascii_to_tiles.py
import json
import sys
from pathlib import Path

if len(sys.argv) not in (4, 5):
    sys.exit("Usage : python ascii_to_tiles.py grille.txt legende.json tiles.json [logic_and_links.json]")

grid_path = Path(sys.argv[1])
legend_path = Path(sys.argv[2])
output_path = Path(sys.argv[3])
logic_path = Path(sys.argv[4]) if len(sys.argv) == 5 else (grid_path.parent / "logic_and_links.json")

try:
    rows = grid_path.read_text(encoding="utf-8").splitlines()
    legend = json.loads(legend_path.read_text(encoding="utf-8"))
except OSError as exc:
    sys.exit(f"Erreur de lecture : {exc}")
except json.JSONDecodeError as exc:
    sys.exit(f"JSON de légende invalide : {exc}")

logic_data = {}
if logic_path.is_file():
    try:
        logic_data = json.loads(logic_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Avertissement : impossible de lire {logic_path} ({exc})")

while rows and next(iter(rows)) == "":
    rows.pop(0)
while rows and next(reversed(rows)) == "":
    rows.pop()

if not rows:
    sys.exit("Erreur : grille vide.")

width = len(next(iter(rows)))
height = len(rows)

if width == 0 or any(len(row) != width for row in rows):
    sys.exit("Erreur : la grille doit être rectangulaire et sans lignes vides.")

allowed = set(legend) | {"*", " "}
unknown = sorted({ch for row in rows for ch in row if ch not in allowed})
if unknown:
    sys.exit(f"Erreur : caractères absents de la légende : {unknown!r}")

grid_names = [["air" for _ in range(width)] for _ in range(height)]
blocks = {"air": {"id": "air"}}
covered = set()
bridge_positions = []
# Map (top_left_x, top_left_y) -> (anchor_cx, anchor_cy, block_id, w_bloc, h_bloc, rotation)
placed_by_tl = {}
# Map (any_occupied_x, any_occupied_y) -> (anchor_cx, anchor_cy, block_id, w_bloc, h_bloc, rotation)
placed_by_cell = {}

for y, row in enumerate(rows):
    for x, char in enumerate(row):
        if char in (" ", "*"):
            continue
        entry = legend.get(char)
        if isinstance(entry, str):
            entry = {"id": entry}
        block_id = entry.get("id", "air")
        if block_id == "air":
            continue

        rotation = entry.get("rotation", 0)
        w_bloc = entry.get("width", 1)
        h_bloc = entry.get("height", 1)
        cfg = entry.get("config", None)

        suffix_r = f"_r{rotation}" if rotation != 0 else ""
        suffix_c = f"_{cfg}" if cfg else ""
        name = f"{block_id}{suffix_r}{suffix_c}"

        if "bridge" in block_id or block_id in ("phase-conveyor", "phase-conduit"):
            bridge_positions.append((x, y, block_id, rotation))

        if name not in blocks:
            b_def = {"id": block_id, "rotation": rotation}
            if cfg:
                b_def.update({"config": {"type": "item", "value": cfg}})
            blocks.update({name: b_def})

        cx = x + (w_bloc - 1) // 2
        cy = y + (h_bloc // 2)
        meta_b = (cx, cy, block_id, w_bloc, h_bloc, rotation)
        placed_by_tl[(x, y)] = meta_b

        for dy in range(h_bloc):
            for dx in range(w_bloc):
                px, py = x + dx, y + dy
                if px >= width or py >= height:
                    sys.exit(f"Erreur : l'empreinte de {char!r} en ({x},{y}) dépasse la grille.")
                if (px, py) in covered:
                    sys.exit(f"Erreur : chevauchement en ({px},{py}).")
                covered.add((px, py))
                placed_by_cell[(px, py)] = meta_b

        grid_names[cy][cx] = name


def ascii_to_msch_xy(cx: int, cy: int):
    """Convertit une ancre ASCII (y=0 en haut) en coordonnée Mindustry .msch (y=0 en bas)."""
    return cx, (height - 1) - cy


def resolve_anchor(xy_list):
    """Retrouve l'ancre Mindustry (cx, cy, block_id, mx, my) depuis des coordonnées top-left ASCII."""
    tx, ty = int(xy_list[0]), int(xy_list[1])
    meta = placed_by_tl.get((tx, ty)) or placed_by_cell.get((tx, ty))
    if meta is None:
        return None
    cx, cy, bid, _, _, _ = meta
    mx, my = ascii_to_msch_xy(cx, cy)
    return cx, cy, bid, mx, my


def cle_x(b):
    x, y, bid, rot = b
    return x


def cle_y(b):
    x, y, bid, rot = b
    return y


def relier_pont(x_in, y_in, bid_in, rot_in, x_out, y_out):
    dx_link = x_out - x_in
    dy_link = y_in - y_out
    name_in = f"{bid_in}_r{rot_in}_dx{dx_link}_dy{dy_link}"
    blocks.update({
        name_in: {
            "id": bid_in,
            "rotation": rot_in,
            "config": {"type": "point", "value": f"{dx_link}, {dy_link}"}
        }
    })
    grid_names[y_in][x_in] = name_in
    return dx_link, dy_link


point2_patches = []
processor_patches = []
handled_bridges = set()

# 0. Ponts explicites issus de turret_complex.py (colonne liquide col 7, Q3, pont témoin, vanne murale)
for br in logic_data.get("explicit_bridge_links", []):
    src_r = resolve_anchor(br["from_xy"])
    dst_r = resolve_anchor(br["to_xy"])
    if src_r is None or dst_r is None:
        continue
    cx1, cy1, bid1, mx1, my1 = src_r
    cx2, cy2, bid2, mx2, my2 = dst_r
    if bid1 != bid2:
        continue
    rot_br = int(br.get("rotation", 1))
    dx_l, dy_l = relier_pont(cx1, cy1, bid1, rot_br, cx2, cy2)
    handled_bridges.add((cx1, cy1))
    handled_bridges.add((cx2, cy2))
    point2_patches.append({
        "block": bid1,
        "label": f"bridge({cx1},{cy1})->({cx2},{cy2})",
        "tile_x": mx1,
        "tile_y": my1,
        "dx": dx_l,
        "dy": dy_l,
    })

# 1. Paires verticales automatiques (hors ponts déjà reliés explicitement)
par_colonne = {}
for b in bridge_positions:
    x, y, bid, rot = b
    if (x, y) in handled_bridges:
        continue
    if rot in (1, 3):
        par_colonne.setdefault((x, bid, rot), []).append(b)

for (x, bid, rot), liste_b in par_colonne.items():
    liste_b.sort(key=cle_y, reverse=(rot == 1))
    it = iter(liste_b)
    for b1 in it:
        b2 = next(it, None)
        if b2 is None:
            break
        x1, y1, bid1, rot1 = b1
        x2, y2, _, _ = b2
        if 1 <= abs(y1 - y2) <= 4:
            relier_pont(x1, y1, bid1, rot1, x2, y2)

# 2. Paires horizontales automatiques dans les couloirs (hors ponts déjà reliés explicitement)
par_ligne = {}
for b in bridge_positions:
    x, y, bid, rot = b
    if (x, y) in handled_bridges:
        continue
    if rot in (0, 2):
        par_ligne.setdefault((y, bid, rot), []).append(b)

for (y, bid, rot), liste_b in par_ligne.items():
    liste_b.sort(key=cle_x, reverse=(rot == 2))
    it = iter(liste_b)
    for b1 in it:
        b2 = next(it, None)
        if b2 is None:
            break
        x1, y1, bid1, rot1 = b1
        x2, y2, _, _ = b2
        if 1 <= abs(x1 - x2) <= 4:
            relier_pont(x1, y1, bid1, rot1, x2, y2)

# 3. Liaisons Mass Drivers (L1..LK -> R_last..R1/R3) encodées pour write_msch.mjs (TypeIO Point2)
for md in logic_data.get("mass_driver_links", []):
    src_r = resolve_anchor(md["from_xy"])
    dst_r = resolve_anchor(md["to_xy"])
    if src_r is None or dst_r is None:
        continue
    cx1, cy1, bid1, mx1, my1 = src_r
    cx2, cy2, bid2, mx2, my2 = dst_r
    if bid1 != "mass-driver" or bid2 != "mass-driver":
        continue
    point2_patches.append({
        "block": "mass-driver",
        "label": md.get("from_label", "MD"),
        "tile_x": mx1,
        "tile_y": my1,
        "dx": mx2 - mx1,
        "dy": my2 - my1,
    })

# 4. Processeurs (trop-plein + tir anticipé hors-portée) encodés pour write_msch.mjs (TypeIO byte[])
def ajouter_patch_processeur(role_name: str, proc_obj: dict):
    if not proc_obj or not proc_obj.get("processor_xy") or not proc_obj.get("mlog"):
        return
    pr_r = resolve_anchor(proc_obj["processor_xy"])
    if pr_r is None:
        return
    _, _, bid_p, proc_mx, proc_my = pr_r
    liens_resolus = []
    for lk in proc_obj.get("links", []):
        tgt_r = resolve_anchor(lk["xy"])
        if tgt_r is None:
            continue
        _, _, _, tgt_mx, tgt_my = tgt_r
        liens_resolus.append({
            "name": str(lk["name"]),
            "dx": int(tgt_mx - proc_mx),
            "dy": int(tgt_my - proc_my),
        })
    processor_patches.append({
        "role": role_name,
        "block": bid_p,
        "tile_x": proc_mx,
        "tile_y": proc_my,
        "mlog": str(proc_obj["mlog"]),
        "links": liens_resolus,
    })


ajouter_patch_processeur("overflow", logic_data.get("overflow_processor"))
for ovr in logic_data.get("overrange_processors", []):
    ajouter_patch_processeur(f"overrange_{ovr.get('index', 1)}", ovr)

output = {
    "$schema": "https://githubusercontent.com",
    "info": {
        "name": "turret_complex",
        "description": "Generated by turret_complex.py",
        "authors": ["turret_complex"],
        "version": "1.0.0"
    },
    "tiles": {"grid": grid_names, "blocks": blocks, "programs": {}},
    "consts": {}
}

output_path.write_text(json.dumps(output, indent=2, ensure_ascii=True), encoding="utf-8")

patch_path = output_path.parent / "msch_patch.json"
patch_payload = {
    "width": width,
    "height": height,
    "point2_patches": point2_patches,
    "processor_patches": processor_patches,
}
patch_path.write_text(json.dumps(patch_payload, indent=2, ensure_ascii=False), encoding="utf-8")

print(
    f"Description créée : {output_path} | Patch binaire préparé : {patch_path} "
    f"(Point2={len(point2_patches)}, Processeurs={len(processor_patches)})"
)
