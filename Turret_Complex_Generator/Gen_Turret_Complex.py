#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Gen_Turret_Complex.py : genere un schematic Mindustry (.msch) viable en une seule commande
avec encodage binaire automatique des Mass Drivers, ponts explicites et processeurs (.mlog + liens),
et sauvegarde le fichier .msch final avec un nom incluant toutes les munitions entrantes.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys


def run_step(cmd: list, step_name: str, stream_live: bool = False):
    print(f"\n{'=' * 65}")
    print(f"ETAPE : {step_name}")
    print(f"  Commande : {' '.join(cmd)}")
    print(f"{'=' * 65}")

    if stream_live:
        proc = subprocess.Popen(cmd)
        try:
            proc.wait()
        except KeyboardInterrupt:
            print("\n[ORCHESTRATEUR] Ctrl+C recu : sauvegarde de turret_complex.py en cours...")
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        return

    res = subprocess.run(cmd, text=True, capture_output=True)
    if res.stdout:
        print(res.stdout.strip())
    if res.stderr:
        print(res.stderr.strip(), file=sys.stderr)
    if res.returncode != 0:
        print(f"\nERREUR lors de l'etape '{step_name}' (Code {res.returncode})", file=sys.stderr)
        sys.exit(res.returncode)


def extraire_cible_msch(liste_args: list, defaut_msch: str) -> str:
    for idx in range(len(liste_args) - 1, -1, -1):
        elem = next(iter(liste_args[idx:idx + 1]), "")
        if elem.lower().endswith(".msch"):
            return liste_args.pop(idx)
    return defaut_msch


def extraire_munitions_entrantes(work_dir: str, fallback_ammo: list) -> list:
    ammo_json = os.path.join(work_dir, "ammo_report.json")
    if os.path.isfile(ammo_json):
        try:
            with open(ammo_json, "r", encoding="utf-8") as f_in:
                data_a = json.load(f_in)
                if isinstance(data_a, dict) and data_a.get("munitions_entrantes"):
                    return sorted(
                        str(x).replace("_", "-") for x in data_a["munitions_entrantes"]
                    )
        except Exception:
            pass

    legend_json = os.path.join(work_dir, "legend.json")
    mun_trouvees = set()
    if os.path.isfile(legend_json):
        try:
            with open(legend_json, "r", encoding="utf-8") as f_leg:
                leg = json.load(f_leg)
            for info in leg.values():
                if isinstance(info, dict) and info.get("config"):
                    cfg = str(info["config"]).replace("_", "-").strip()
                    if cfg:
                        mun_trouvees.add(cfg)
        except Exception:
            pass

    if mun_trouvees:
        return sorted(mun_trouvees)
    return sorted(set(fallback_ammo)) if fallback_ammo else ["power-only"]


def construire_nom_msch_avec_munitions(output_msch: str, munitions: list) -> str:
    dossier = os.path.dirname(output_msch)
    base, ext = os.path.splitext(os.path.basename(output_msch))
    suffixe_ammo = "_".join(m.replace("_", "-") for m in munitions) if munitions else "power"
    marqueur = f"__ammo_{suffixe_ammo}"
    if marqueur in base:
        return output_msch
    nouveau_nom = f"{base}{marqueur}{ext or '.msch'}"
    return os.path.join(dossier, nouveau_nom)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("largeur", type=int)
    parser.add_argument("hauteur", type=int)
    parser.add_argument("ressources", nargs="+")
    parser.add_argument("--data", default=None)
    parser.add_argument("--no-wall", action="store_true")
    parser.add_argument("--duree", type=float, default=30.0)
    parser.add_argument("--anti-air", type=float, default=15.0)
    parser.add_argument("--ammo", nargs="*", default=None)
    parser.add_argument("--output-msch", default="Turret_Complex.msch")
    parser.add_argument("--work-dir", default=None)
    parser.add_argument("--name", default=None)
    parser.add_argument("--train", action="store_true")
    parser.add_argument("--brain", default=None)

    args = parser.parse_args()
    script_dir = os.path.dirname(os.path.abspath(__file__))

    ressources = list(args.ressources)
    ammo_list = list(args.ammo) if args.ammo is not None else []

    cible_msch = args.output_msch.strip()
    if ammo_list:
        cible_msch = extraire_cible_msch(ammo_list, cible_msch)
    cible_msch = extraire_cible_msch(ressources, cible_msch)

    data_path = args.data
    for idx in range(len(ressources) - 1, -1, -1):
        elem = next(iter(ressources[idx:idx + 1]), "")
        if elem.lower().endswith(".json"):
            data_path = ressources.pop(idx)
            break
    if not data_path:
        data_path = os.path.join(script_dir, "data.json")

    output_msch = os.path.abspath(cible_msch)
    os.makedirs(os.path.dirname(output_msch), exist_ok=True)
    base_name = next(iter(os.path.splitext(os.path.basename(output_msch))))

    if args.work_dir:
        work_dir = os.path.abspath(args.work_dir)
    else:
        work_dir = os.path.join(os.path.dirname(output_msch), f"{base_name}_intermediaires")
    os.makedirs(work_dir, exist_ok=True)

    turret_script = os.path.join(script_dir, "turret_complex.py")
    ascii_script = os.path.join(script_dir, "ascii_to_tiles.py")
    mjs_script = os.path.join(script_dir, "write_msch.mjs")

    cmd_step1 = [
        sys.executable, "-u", turret_script,
        str(args.largeur), str(args.hauteur),
        *ressources,
        "--data", os.path.abspath(data_path),
        "--duree", str(args.duree),
        "--anti-air", str(args.anti_air),
        "--out", work_dir,
    ]
    if args.no_wall:
        cmd_step1.append("--no-wall")
    if ammo_list:
        cmd_step1.extend(["--ammo", *ammo_list])
    if args.train:
        cmd_step1.append("--train")
    if args.brain:
        cmd_step1.extend(["--brain", os.path.abspath(args.brain)])

    run_step(cmd_step1, "1/3 - Optimisation du Complexe (turret_complex.py)", stream_live=args.train)

    schema_txt = os.path.join(work_dir, "schema.txt")
    legend_json = os.path.join(work_dir, "legend.json")
    logic_json = os.path.join(work_dir, "logic_and_links.json")
    tiles_json = os.path.join(work_dir, "tiles_input.json")
    patch_json = os.path.join(work_dir, "msch_patch.json")

    cmd_step2 = [sys.executable, ascii_script, schema_txt, legend_json, tiles_json]
    if os.path.isfile(logic_json):
        cmd_step2.append(logic_json)
    run_step(cmd_step2, "2/3 - Conversion ASCII vers Tuiles + Patch Logique (ascii_to_tiles.py)")

    munitions_actives = extraire_munitions_entrantes(work_dir, ammo_list)
    output_msch_ammo = construire_nom_msch_avec_munitions(output_msch, munitions_actives)

    cmd_step3 = ["node", mjs_script, tiles_json, output_msch_ammo]
    if os.path.isfile(patch_json):
        cmd_step3.append(patch_json)
    run_step(cmd_step3, "3/3 - Compilation Binaire Mindustry .msch + Encodage Logique (write_msch.mjs)")

    if os.path.isfile(output_msch_ammo) and os.path.abspath(output_msch_ammo) != os.path.abspath(output_msch):
        shutil.copy2(output_msch_ammo, output_msch)

    print(f"\nSUCCES TOTAL !")
    print(f"  -> Munitions a injecter en entree : {', '.join(munitions_actives)}")
    print(f"  -> Fichier .msch (nomme avec munitions) : {output_msch_ammo}")
    print(f"  -> Copie .msch standard                : {output_msch}")
    print(f"  -> Fichiers intermediaires et rapports : {work_dir}")


if __name__ == "__main__":
    main()
