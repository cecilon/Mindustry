#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import math
import sys
import os
import argparse
import string
import random
import signal
import threading
import gc
from functools import lru_cache
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import List, Tuple, Set, Optional
from collections import defaultdict, deque
from itertools import islice, combinations

SEUIL_LOGISTIQUE = 0.99
TOLERANCE_FLOTTANTE = 0.01
CAPACITES_SPECIALES = {"energy", "liquids", "utilities"}
TAILLE_MAX_CACHE_EVAL = 4096

CHAR_RESERVOIR = [
    ch for ch in (
        string.ascii_uppercase +
        string.ascii_lowercase +
        string.digits +
        "!@#$%^&()-_=+[]{}|;:,.<>?/"
    ) if ch not in ('*', ' ', '"', "'", '\\')
]

PORTES_DEFAUT = {
    "duo": 20.0, "scatter": 22.5, "scorch": 7.5, "hail": 29.375, "arc": 11.25,
    "wave": 13.75, "lancer": 20.625, "salvo": 19.0, "swarmer": 30.0,
    "ripple": 36.25, "cyclone": 25.0, "fuse": 11.25, "spectre": 32.5,
    "meltdown": 24.375, "foreshadow": 62.5, "tsunami": 23.75, "parallax": 28.75,
}

PORTES_SOIN_DEFAUT = {
    "mender": 8.5,
    "mend-projector": 16.25,
    "force-projector": 17.7,
    "overdrive-projector": 16.875,
    "overdrive-dome": 17.7,
}

POTENTIEL_TACTIQUE = {
    "meltdown": 1.45,
    "foreshadow": 1.50,
    "spectre": 1.25,
    "ripple": 1.15,
    "cyclone": 1.15,
    "fuse": 1.15,
    "tsunami": 1.15,
}

GROUPE_AA_PUR = {"scatter", "parallax"}
GROUPE_AA_TOUS = {"scatter", "parallax", "swarmer", "cyclone", "meltdown", "foreshadow"}
SYNONYMES_MAT = {"plastinum": "plastanium", "plastinium": "plastanium"}

TOURELLES_OVERRANGE_BONUS = {
    "swarmer": 5.0,
    "cyclone": 4.5,
    "spectre": 4.0,
    "salvo": 3.5,
    "scatter": 3.5,
    "duo": 3.0,
    "meltdown": 2.5,
}


def _processeur_compatible_case(pr_proc, py_p: int, mode_liq: bool, ens_liq: set) -> bool:
    """Un hyper-processeur exige du liquide et doit donc toucher physiquement un couloir liquide."""
    if pr_proc is None:
        return False
    if "liquids" in pr_proc.capacites or pr_proc.id == "hyper-processor":
        return bool(mode_liq and ens_liq and _couloir_proche(pr_proc, py_p, ens_liq) != -1)
    return True


def _compiler_mlog_labels(lignes_symboliques: List[str]) -> str:
    """Resout les labels symboliques (ex: 'loop:') en numeros de lignes exacts pour Mindustry .mlog."""
    labels = {}
    instructions = []
    for brut in lignes_symboliques:
        lig = brut.strip()
        if not lig:
            continue
        if lig.endswith(":"):
            labels[lig[:-1]] = len(instructions)
        else:
            instructions.append(lig)
    resultat = []
    for inst in instructions:
        if inst.startswith("jump "):
            morceaux = inst.split()
            cible = morceaux[1]
            if cible in labels:
                morceaux[1] = str(labels[cible])
            resultat.append(" ".join(morceaux))
        else:
            resultat.append(inst)
    return "\n".join(resultat) + "\n"


def _generer_mlog_overrange(radar_name: str, bonus_tiles: float, has_air_only: bool = False) -> str:
    """
    Genere un programme .mlog de tir anticipe hors-portee (Over-Range Targeting) :
      - Utilise la tourelle radar la plus avancee / longue portee (ex: foreshadow1).
      - Si aucune cible : coupe proprement tout tir encore pilote par ce processeur (zero gaspillage).
      - Si cible dans la portee normale (dist <= r) : n'envoie aucune commande -> tir auto natif !
      - Si cible entre r et r + bonus : verifie que la tourelle ne tire pas deja en auto sur un ennemi
        plus proche, puis commande 'control shootp' (tir anticipe avec prediction de vitesse).
    """
    b_str = f"{bonus_tiles:.1f}".rstrip("0").rstrip(".")
    lignes = [
        "start:",
        f"radar enemy any any distance {radar_name} 1 target",
        "jump clear_init equal target null",
        "sensor tx target @x",
        "sensor ty target @y",
        "set i 0",
        "loop:",
        "getlink tur i",
        f"jump next equal tur {radar_name}",
        "sensor r tur @range",
        "jump next lessThanEq r 0",
        "sensor bx tur @x",
        "sensor by tur @y",
        "op sub dx tx bx",
        "op sub dy ty by",
        "op len dist dx dy",
        "jump next lessThanEq dist r",
        f"op add rMax r {b_str}",
        "jump next greaterThan dist rMax",
        "sensor ct tur @controlled",
        "sensor sh tur @shooting",
        "jump shoot_check equal ct @ctrlProcessor",
        "jump next equal sh 1",
        "shoot_check:",
    ]
    if has_air_only:
        lignes.extend([
            "sensor tType tur @type",
            "jump do_shoot notEqual tType @scatter",
            "sensor isAir target @flying",
            "jump next equal isAir 0",
            "do_shoot:",
        ])
    lignes.extend([
        "control shootp tur target 1",
        "next:",
        "op add i i 1",
        "jump loop lessThan i @links",
        "jump start always 0 0",
        "clear_init:",
        "set i 0",
        "clear_loop:",
        "getlink tur i",
        f"jump clear_next equal tur {radar_name}",
        "sensor ct tur @controlled",
        "jump clear_next notEqual ct @ctrlProcessor",
        "sensor sh tur @shooting",
        "jump clear_next equal sh 0",
        "sensor bx tur @x",
        "sensor by tur @y",
        "control shoot tur bx by 0",
        "clear_next:",
        "op add i i 1",
        "jump clear_loop lessThan i @links",
        "jump start always 0 0",
    ])
    return _compiler_mlog_labels(lignes)


def _portee_effective_kill_zone(elem_t, pos_y: int, lim_cible_y: int) -> float:
    prof = max(0.0, min(60.0, elem_t.portee - (pos_y + elem_t.hauteur / 2.0)))
    if prof <= 0.0:
        return 0.0
    return (prof + 20.0 * (1.0 - math.exp(-prof / 14.0))) / 65.0


def _multiplicateur_aoe_positionnel(elem_t, pos_y: int, touche_liq: bool = True, front_meltdown: int = 1) -> float:
    if elem_t.id == "meltdown":
        if front_meltdown and pos_y <= 6 and touche_liq:
            return 3.85
        if pos_y <= 14 and touche_liq:
            return 1.85
        return 1.35
    if elem_t.id == "foreshadow":
        return 1.05 if (front_meltdown and pos_y <= 6) else 1.45
    return 1.0


def _score_tourelle_ligne(elem_t, pos_y: int, lim_cible_y: int, mode_gabarit: int = 0,
                          haut_disp: int = 4, touche_liq: bool = True,
                          front_meltdown: int = 1) -> Tuple[float, float, float]:
    kz = _portee_effective_kill_zone(elem_t, pos_y, lim_cible_y)
    fact_boost_liq = 1.20 if (elem_t.consomme_liquide and touche_liq) else (0.90 if elem_t.consomme_liquide else 1.0)
    rempl_h = (elem_t.hauteur / float(haut_disp)) if (haut_disp in (3, 4) and elem_t.hauteur <= haut_disp) else 1.0
    mult_pos = _multiplicateur_aoe_positionnel(elem_t, pos_y, touche_liq, front_meltdown)
    val = elem_t.dps_par_surface * mult_pos * (0.50 + 0.50 * kz) * fact_boost_liq * (0.30 + 0.70 * rempl_h)
    return (elem_t.taille() if mode_gabarit == 1 else (1 if elem_t.hauteur == haut_disp else 0), round(val, 3), elem_t.dps_reel)


@dataclass(slots=True)
class Bloc:
    id: str
    nom: str
    largeur: int = 1
    hauteur: int = 1
    rotation: int = 0
    type: str = "generique"
    kind: str = ""
    materiaux: dict = field(default_factory=dict)
    capacites: set = field(default_factory=set)
    dps_brut: float = 0.0
    portee: float = 0.0
    rate: float = 1.0
    speed_boost: float = 1.0
    consomme_energie: bool = False
    energy_consume_rate: float = 0.0
    energy_stored: float = 0.0
    consomme_liquide: bool = False
    targets_air: bool = False
    targets_ground: bool = True
    laser_range: float = 6.0
    max_links: int = 10
    ammo_type: str = ""
    best_ammo: str = ""
    ammo_optional: bool = True
    ammo_dps: dict = field(default_factory=dict)
    health: float = 0.0
    vitesse_transport: float = 0.0
    dps_par_taille: float = 0.0
    dps_par_cout: float = 0.0
    dps_reel: float = 0.0
    dps_par_surface: float = 0.0
    x: int = 0
    y: int = 0
    char: str = ""
    pair_char: str = ""

    def taille(self) -> int:
        return self.largeur * self.hauteur

    def cout_total(self) -> float:
        total_mat = sum(self.materiaux.values())
        return total_mat if total_mat > 0 else 1.0

    def cloner(self, x: int = 0, y: int = 0, rotation: int = None, best_ammo: str = None, kind: str = None):
        return Bloc(
            id=self.id, nom=self.nom, largeur=self.largeur, hauteur=self.hauteur,
            rotation=self.rotation if rotation is None else rotation,
            type=self.type, kind=self.kind if kind is None else kind,
            materiaux=self.materiaux, capacites=self.capacites,
            dps_brut=self.dps_brut, portee=self.portee, rate=self.rate,
            speed_boost=self.speed_boost, consomme_energie=self.consomme_energie,
            energy_consume_rate=self.energy_consume_rate, energy_stored=self.energy_stored,
            consomme_liquide=self.consomme_liquide, targets_air=self.targets_air,
            targets_ground=self.targets_ground, laser_range=self.laser_range,
            max_links=self.max_links, ammo_type=self.ammo_type,
            best_ammo=self.best_ammo if best_ammo is None else best_ammo,
            ammo_optional=self.ammo_optional, ammo_dps=self.ammo_dps,
            health=self.health, vitesse_transport=self.vitesse_transport,
            dps_par_taille=self.dps_par_taille, dps_par_cout=self.dps_par_cout,
            dps_reel=self.dps_reel, dps_par_surface=self.dps_par_surface,
            x=x, y=y, char=self.char, pair_char=self.pair_char
        )


class Grille:
    __slots__ = ("largeur", "hauteur", "cellules", "meta")

    def __init__(self, largeur: int, hauteur: int):
        self.largeur = largeur
        self.hauteur = hauteur
        self.cellules = [[None] * largeur for _ in range(hauteur)]
        self.meta = {}

    def cloner_rapide(self):
        nouv = Grille(self.largeur, self.hauteur)
        nouv.meta = dict(self.meta)
        vus = {}
        for py in range(self.hauteur):
            lig_src = self.cellules[py]
            lig_dst = nouv.cellules[py]
            for px in range(self.largeur):
                occ = lig_src[px]
                if occ is not None:
                    id_o = id(occ)
                    if id_o not in vus:
                        vus[id_o] = occ.cloner(x=occ.x, y=occ.y)
                    lig_dst[px] = vus[id_o]
        return nouv

    def peut_placer(self, elem: Bloc, pos_x: int, pos_y: int) -> bool:
        if pos_x < 0 or pos_y < 0 or pos_x + elem.largeur > self.largeur or pos_y + elem.hauteur > self.hauteur:
            return False
        for dec_y in range(elem.hauteur):
            lig = self.cellules[pos_y + dec_y]
            for dec_x in range(elem.largeur):
                if lig[pos_x + dec_x] is not None:
                    return False
        return True

    def placer(self, elem: Bloc, pos_x: int, pos_y: int):
        elem.x = pos_x
        elem.y = pos_y
        for dec_y in range(elem.hauteur):
            lig = self.cellules[pos_y + dec_y]
            for dec_x in range(elem.largeur):
                lig[pos_x + dec_x] = elem

    def retirer(self, elem: Bloc):
        for dec_y in range(elem.hauteur):
            cy = elem.y + dec_y
            if 0 <= cy < self.hauteur:
                lig = self.cellules[cy]
                for dec_x in range(elem.largeur):
                    cx = elem.x + dec_x
                    if 0 <= cx < self.largeur and lig[cx] is elem:
                        lig[cx] = None

    def liberer_zone(self, x_deb: int, y_deb: int, larg: int, haut: int, registre: list = None):
        deja_vus = set()
        for cy in range(max(0, y_deb), min(self.hauteur, y_deb + haut)):
            lig = self.cellules[cy]
            for cx in range(max(0, x_deb), min(self.largeur, x_deb + larg)):
                occ = lig[cx]
                if occ is not None and id(occ) not in deja_vus:
                    deja_vus.add(id(occ))
                    self.retirer(occ)
                    if registre is not None and occ in registre:
                        registre.remove(occ)


def phase0_validation(larg_g: int, haut_g: int, liste_res: list, chemin_json: str) -> Tuple[set, set]:
    if not (5 <= larg_g <= 100 and 5 <= haut_g <= 100):
        raise ValueError(f"Dimensions hors bornes: {larg_g}x{haut_g}")
    if not os.path.isfile(chemin_json):
        raise FileNotFoundError(f"Introuvable: {chemin_json}")
    normees = [SYNONYMES_MAT.get(r.lower(), r.lower()) for r in liste_res]
    ens_mat = {r for r in normees if r not in CAPACITES_SPECIALES}
    ens_cap = {r for r in normees if r in CAPACITES_SPECIALES}
    return ens_mat, ens_cap


def fabricable(elem: Bloc, ens_mat: set, ens_cap: set) -> bool:
    return (set(elem.materiaux.keys()) <= ens_mat and elem.capacites <= ens_cap)


def ammo_autorisee(elem: Bloc, ens_ammo: set) -> bool:
    if not ens_ammo or elem.ammo_optional or not elem.ammo_type or elem.ammo_type == "power":
        return True
    if elem.ammo_dps:
        if "power" in elem.ammo_dps:
            return True
        return bool(set(elem.ammo_dps.keys()) & ens_ammo)
    return elem.ammo_type in ens_ammo


def parse_bloc(info: dict, cat_bloc: str, ens_cap: set) -> Bloc:
    ident = info.get("id", info.get("nom", "unknown"))
    couts_mat = {
        cle[5:]: val for cle, val in info.items()
        if cle.startswith("cost_") and isinstance(val, (int, float)) and val > 0
    }
    conso_elec = float(info.get("energy_consume", 0.0) or 0.0)
    stock_elec = float(info.get("stored", 0.0) or 0.0)
    besoin_elec = conso_elec > 0
    req_cap = set(info.get("capacites", []))
    liste_boost = info.get("boosters", [])
    prend_liq = (bool(liste_boost) or "liquids" in req_cap) and ("liquids" in ens_cap)
    debit = float(info.get("speed", info.get("flow", info.get("vitesse_transport", 0.0))) or 0.0)
    portee_laser = float(info.get("laser_range", 6.0) or 6.0)
    liens_max = int(info.get("laser_links", 10) or 10)
    mult_vit = float(info.get("speed_boost", 1.0) or 1.0)
    cible_air = info.get("targets_air", ident in GROUPE_AA_TOUS)
    cible_sol = info.get("targets_ground", ident not in GROUPE_AA_PUR)

    if cat_bloc == "soin":
        portee_tir = info.get("range_phase_boost", info.get("range", PORTES_SOIN_DEFAUT.get(ident, 10.0)))
    elif cat_bloc == "logique":
        portee_tir = info.get("range", 10.0)
    else:
        portee_tir = info.get("range", info.get("portee", PORTES_DEFAUT.get(ident, 0.0)))

    return Bloc(
        id=ident, nom=info.get("name_fr", info.get("nom", ident)),
        largeur=info.get("width", info.get("largeur", 1)),
        hauteur=info.get("height", info.get("hauteur", 1)),
        rotation=info.get("rotation", 0), type=cat_bloc,
        kind=info.get("kind", info.get("role", "")), materiaux=couts_mat,
        capacites=req_cap, dps_brut=float(info.get("dps", info.get("dps_brut", 0.0))),
        portee=float(portee_tir), rate=float(info.get("rate", 1.0) or 1.0),
        speed_boost=mult_vit, consomme_energie=besoin_elec,
        energy_consume_rate=conso_elec, energy_stored=stock_elec,
        consomme_liquide=prend_liq, targets_air=bool(cible_air),
        targets_ground=bool(cible_sol), laser_range=portee_laser,
        max_links=liens_max, ammo_type=info.get("ammo_type", ""),
        ammo_optional=info.get("ammo_optional", False if cat_bloc == "turret" else True),
        ammo_dps=info.get("ammo_dps", {}), health=float(info.get("health", 0.0)),
        vitesse_transport=debit,
    )


def calculer_dps_reel(elem: Bloc, ens_ammo: set) -> Tuple[float, str]:
    if elem.ammo_dps and ens_ammo:
        options = [(v_dps, nom_a) for nom_a, v_dps in elem.ammo_dps.items() if nom_a in ens_ammo or nom_a == "power"]
        if options:
            options.sort(reverse=True)
            meilleur_dps, meilleure_ammo = next(iter(options))
            return float(meilleur_dps), str(meilleure_ammo)
    if elem.ammo_dps:
        options = [(v_dps, nom_a) for nom_a, v_dps in elem.ammo_dps.items()]
        options.sort(reverse=True)
        if options:
            meilleur_dps, meilleure_ammo = next(iter(options))
            return float(meilleur_dps), str(meilleure_ammo)
    return float(elem.dps_brut), str(elem.ammo_type or "")


def calculer_zone_tourelles(larg_g: int, haut_g: int, sans_mur: bool) -> Tuple[Tuple[int, int, int, int], int, str]:
    if sans_mur:
        return (0, larg_g, 0, haut_g), 0, "none"
    dim_m = max(larg_g, haut_g)
    if dim_m < 10:
        return (0, larg_g, 0, haut_g - 1), 1, "simple_rear_line"
    elif dim_m <= 12:
        return (1, larg_g - 1, 1, haut_g - 1), 1, "small_lateral_loop"
    else:
        return (2, larg_g - 2, 2, haut_g - 2), 2, "large_2x2_loop"


@lru_cache(maxsize=8)
def _lire_json_brut(chemin_json: str) -> dict:
    with open(chemin_json, "r", encoding="utf-8") as flux_f:
        return json.load(flux_f)


@lru_cache(maxsize=64)
def _phase1_chargement_cache(chemin_json: str, tup_mat: tuple, tup_cap: tuple, tup_ammo: tuple):
    ens_mat = set(tup_mat)
    ens_cap = set(tup_cap)
    ens_ammo = set(tup_ammo)
    donnees = _lire_json_brut(chemin_json)

    cat_tourelles, cat_logistique, cat_liquides, cat_protection, cat_energie, cat_soin, cat_logique = [], [], [], [], [], [], []
    brut_off = dict(donnees.get("turrets_offense", {}))
    brut_off.setdefault("scatter", {
        "name_fr": "Eparpilleur", "dps": 90, "ammo_type": "lead", "rate": 6.6, "range": 22.5,
        "ammo_dps": {"scrap": 45, "lead": 65, "metaglass": 90},
        "cost_copper": 85, "cost_lead": 45, "width": 2, "height": 2,
        "targets_air": True, "targets_ground": False, "boosters": ["water", "cryofluid"]
    })

    for cle_id, desc in brut_off.items():
        if not isinstance(desc, dict):
            continue
        desc = dict(desc, id=cle_id)
        if cle_id in ("meltdown", "spectre", "foreshadow"):
            desc.setdefault("width", 4)
            desc.setdefault("height", 4)
        elif cle_id in ("wave", "parallax", "scatter"):
            desc.setdefault("width", 2)
            desc.setdefault("height", 2)
        obj_b = parse_bloc(desc, "turret", ens_cap)
        if not fabricable(obj_b, ens_mat, ens_cap) or not ammo_autorisee(obj_b, ens_ammo):
            continue
        if obj_b.dps_brut <= 0 or obj_b.portee <= 0 or (obj_b.consomme_energie and "energy" not in ens_cap):
            continue
        obj_b.dps_reel, obj_b.best_ammo = calculer_dps_reel(obj_b, ens_ammo)
        mult_tact = POTENTIEL_TACTIQUE.get(cle_id, 1.0)
        obj_b.dps_par_taille = (obj_b.dps_reel * mult_tact) / obj_b.taille()
        obj_b.dps_par_cout = obj_b.dps_reel / obj_b.cout_total()
        obj_b.dps_par_surface = obj_b.dps_par_taille
        cat_tourelles.append(obj_b)

    brut_dist = dict(donnees.get("distribution_blocks", {}))
    brut_dist.setdefault("container", {"width": 2, "height": 2, "kind": "storage", "cost_titanium": 100})
    brut_dist.setdefault("vault", {"width": 3, "height": 3, "kind": "storage", "cost_titanium": 250, "cost_thorium": 125})
    brut_dist.setdefault("mass-driver", {"width": 3, "height": 3, "kind": "mass_driver", "range": 55.0, "speed": 35.0, "energy_consume": 105.0, "capacites": ["energy"], "cost_lead": 125, "cost_titanium": 125, "cost_thorium": 50, "cost_silicon": 75})
    for cle_id, desc in brut_dist.items():
        obj_b = parse_bloc(dict(desc, id=cle_id), "logistique", ens_cap)
        if fabricable(obj_b, ens_mat, ens_cap):
            cat_logistique.append(obj_b)

    brut_liq = dict(donnees.get("liquid_blocks", {}))
    brut_liq.setdefault("pulse-conduit", {"width": 1, "height": 1, "kind": "conduit", "flow": 16, "cost_titanium": 2, "cost_metaglass": 1})
    brut_liq.setdefault("liquid-router", {"width": 1, "height": 1, "kind": "router", "flow": 20, "cost_graphite": 4, "cost_metaglass": 2})
    brut_liq.setdefault("bridge-conduit", {"width": 1, "height": 1, "kind": "bridge", "flow": 16, "range": 4, "cost_graphite": 4, "cost_metaglass": 8})
    brut_liq.setdefault("liquid-container", {"width": 2, "height": 2, "kind": "storage", "flow": 0, "cost_titanium": 10, "cost_metaglass": 15})
    for cle_id, desc in brut_liq.items():
        if "pump" in cle_id.lower() or "extractor" in cle_id.lower():
            continue
        obj_b = parse_bloc(dict(desc, id=cle_id), "liquide", ens_cap)
        if not obj_b.kind:
            obj_b.kind = "bridge" if "bridge" in cle_id else ("storage" if ("tank" in cle_id or "container" in cle_id) else ("router" if "router" in cle_id else "conduit"))
        if fabricable(obj_b, ens_mat, ens_cap):
            cat_liquides.append(obj_b)

    for cle_id, desc in donnees.get("walls", {}).items():
        obj_b = parse_bloc(dict(desc, id=cle_id), "protection", ens_cap)
        if fabricable(obj_b, ens_mat, ens_cap):
            cat_protection.append(obj_b)

    brut_en = dict(donnees.get("energy_sources", {}))
    brut_en.setdefault("power-node", {"role": "node", "laser_links": 10, "laser_range": 6.0, "width": 1, "height": 1, "cost_copper": 1, "cost_lead": 3})
    brut_en.setdefault("power-node-large", {"role": "node", "laser_links": 15, "laser_range": 15.0, "width": 2, "height": 2, "cost_titanium": 5, "cost_lead": 10, "cost_silicon": 3})
    brut_en.setdefault("surge-tower", {"role": "node", "laser_links": 2, "laser_range": 30.0, "width": 2, "height": 2, "cost_titanium": 7, "cost_lead": 10, "cost_silicon": 15, "cost_surge-alloy": 15})
    brut_en.setdefault("battery", {"role": "battery", "stored": 4000, "width": 1, "height": 1, "cost_copper": 5, "cost_lead": 20})
    brut_en.setdefault("battery-large", {"role": "battery", "stored": 50000, "width": 3, "height": 3, "cost_titanium": 20, "cost_lead": 50, "cost_silicon": 30})
    for cle_id, desc in brut_en.items():
        desc = dict(desc, id=cle_id)
        if "battery" in cle_id:
            desc["kind"] = "battery"
            if cle_id == "battery" and desc.get("stored", 0) < 4000:
                desc["stored"] = 4000
        elif "node" in cle_id or "tower" in cle_id:
            desc["kind"] = "node"
        else:
            desc["kind"] = "generator"
        obj_b = parse_bloc(desc, "energie", ens_cap)
        if fabricable(obj_b, ens_mat, ens_cap):
            cat_energie.append(obj_b)

    brut_prot = dict(donnees.get("turrets_protection", {}))
    brut_prot.setdefault("force-projector", {"width": 3, "height": 3, "kind": "shield", "range": 12.7, "range_phase_boost": 17.7, "energy_consume": 240, "cost_lead": 100, "cost_titanium": 75, "cost_silicon": 125, "boosters": ["water", "cryofluid"]})
    brut_prot.setdefault("overdrive-projector", {"width": 2, "height": 2, "kind": "overdrive", "range": 10.0, "range_phase_boost": 16.875, "speed_boost": 2.25, "energy_consume": 210, "cost_lead": 100, "cost_titanium": 75, "cost_silicon": 75, "cost_plastanium": 30})
    brut_prot.setdefault("overdrive-dome", {"width": 3, "height": 3, "kind": "overdrive", "range": 17.7, "range_phase_boost": 17.7, "speed_boost": 2.5, "energy_consume": 450, "cost_lead": 200, "cost_titanium": 130, "cost_silicon": 130, "cost_plastanium": 80, "cost_surge-alloy": 120})
    for cle_id, desc in brut_prot.items():
        desc = dict(desc, id=cle_id)
        if not desc.get("kind"):
            desc["kind"] = "shield" if "force" in cle_id else ("overdrive" if "overdrive" in cle_id else "healer")
        obj_b = parse_bloc(desc, "soin", ens_cap)
        if (not obj_b.consomme_energie or "energy" in ens_cap) and fabricable(obj_b, ens_mat, ens_cap):
            cat_soin.append(obj_b)

    brut_logic = dict(donnees.get("logic_blocks", {}))
    brut_logic.setdefault("micro-processor", {"name_fr": "Micro-processeur", "width": 1, "height": 1, "kind": "processor", "range": 10.0, "cost_copper": 90, "cost_lead": 50, "cost_silicon": 50})
    brut_logic.setdefault("logic-processor", {"name_fr": "Processeur logique", "width": 2, "height": 2, "kind": "processor", "range": 22.0, "cost_lead": 320, "cost_silicon": 80, "cost_graphite": 60, "cost_thorium": 50})
    brut_logic.setdefault("hyper-processor", {"name_fr": "Hyper-processeur", "width": 3, "height": 3, "kind": "processor", "range": 42.0, "capacites": ["liquids"], "cost_lead": 450, "cost_silicon": 150, "cost_thorium": 75, "cost_surge-alloy": 50})
    for cle_id, desc in brut_logic.items():
        obj_b = parse_bloc(dict(desc, id=cle_id), "logique", ens_cap)
        if fabricable(obj_b, ens_mat, ens_cap):
            cat_logique.append(obj_b)

    cat_tourelles.sort(key=lambda t: (-t.dps_par_surface, -t.dps_reel))
    cat_logistique.sort(key=lambda l: (0 if l.kind == "conveyor" else 1, -l.vitesse_transport))
    cat_liquides.sort(key=lambda lq: (0 if lq.kind == "conduit" else 1, -lq.vitesse_transport))
    cat_protection.sort(key=lambda w: (-w.health, w.cout_total()))
    cat_logique.sort(key=lambda p: p.portee)
    return cat_tourelles, cat_logistique, cat_liquides, cat_protection, cat_energie, cat_soin, cat_logique


def phase1_chargement(chemin_json: str, ens_mat: set, ens_cap: set, ens_ammo: set):
    return _phase1_chargement_cache(
        chemin_json,
        tuple(sorted(ens_mat)),
        tuple(sorted(ens_cap)),
        tuple(sorted(ens_ammo))
    )


def _activer_architecture_laterale(cadre_z: Tuple[int, int, int, int], cat_log: list) -> Tuple[bool, bool, bool]:
    """
    Active l'architecture laterale (bande gauche cols 0..7 + bande droite 6 dernieres cols)
    des que la grille a assez de place et qu'au moins mass-driver ou vault/container est fabricable.
    Retourne (use_side_bus, has_mass_driver, has_vault).
    """
    bx_min, bx_max, by_min, by_max = cadre_z
    has_md = any(b.id == "mass-driver" for b in cat_log)
    has_vault = any(b.id == "vault" for b in cat_log)
    has_cont = any(b.id == "container" for b in cat_log)
    has_storage = has_vault or has_cont
    # Largeur utile = bx_max - bx_min. Bande gauche = 6 cols (bx_min..bx_min+5), droite = 4 cols (bx_max-4..bx_max-1).
    # Il faut au moins 12 colonnes de tourelles au centre -> largeur utile >= 22 et hauteur utile >= 16.
    use_side = ((bx_max - bx_min) >= 22 and (by_max - by_min) >= 16 and (has_md or has_storage))
    return use_side, has_md, has_vault


def _lignes_couloirs_internes(cadre_z: Tuple[int, int, int, int], larg_g: int,
                              haut_g: int, mode_liq: bool = False,
                              pas_force: int = 0, shift_3x3: int = 0) -> Tuple[Set[int], Set[int]]:
    bx_min, bx_max, by_min, by_max = cadre_z
    if min(larg_g, haut_g) < 10:
        return {max(by_min, by_max - 1)}, set()

    ens_ammo = {by_min, by_max - 1}
    ens_liq = set()

    if mode_liq and (by_max - by_min) >= 14:
        yl_bas = by_max - 2
        ens_liq.add(yl_bas)
        ya_bas = yl_bas - (4 if pas_force == 4 else 5)
        if ya_bas > by_min + 5:
            ens_ammo.add(ya_bas)
        else:
            ya_bas = yl_bas - 1

        cur_y = by_min
        est_liq = True
        idx_saut = 0
        a_mis_travee_3_centrale = False
        mil_y = (by_min + by_max) // 2 + int(shift_3x3) * 4
        while True:
            if pas_force == 4:
                saut = 4
            elif pas_force == 5:
                if (not est_liq) and (not a_mis_travee_3_centrale) and cur_y >= mil_y - 3 and (ya_bas - cur_y) >= 8:
                    saut = 4
                    a_mis_travee_3_centrale = True
                else:
                    saut = 5
            elif pas_force == 6:
                saut = 5 if idx_saut % 2 == 0 else 4
            else:
                saut = 5 if cur_y < 15 else 4

            if cur_y + saut > ya_bas - 3:
                reste = ya_bas - cur_y
                if est_liq and reste >= 6:
                    if pas_force == 5 and a_mis_travee_3_centrale and reste >= 8:
                        saut_fin = 5
                    elif pas_force == 5 and reste >= 7:
                        saut_fin = 4
                    else:
                        saut_fin = reste // 2
                    cur_y += saut_fin
                    ens_liq.add(cur_y)
                break
            cur_y += saut
            if est_liq:
                ens_liq.add(cur_y)
            else:
                ens_ammo.add(cur_y)
            est_liq = not est_liq
            idx_saut += 1
    else:
        pas_a = 4 if pas_force == 4 else 5
        cur_y = by_min + pas_a
        while cur_y < by_max - 3:
            ens_ammo.add(cur_y)
            cur_y += pas_a

    return ens_ammo, ens_liq


def _zone_interieure_tourelles(cadre_z: Tuple[int, int, int, int], larg_g: int,
                               haut_g: int, mode_liq: bool = False,
                               use_side_bus: bool = False) -> Tuple[int, int, int, int]:
    bx_min, bx_max, by_min, by_max = cadre_z
    if use_side_bus:
        # Bande gauche: bx_min..bx_min+5 (6 cols: cols 2..7 avec murs 2x2 -> tourelles a partir de col 8!)
        # Bande droite: bx_max-4..bx_max-1 (4 cols: x_R_bus + 3x3 R/Vaults -> tourelles jusqu'a bx_max-5 inclus!)
        return (bx_min + 6, bx_max - 4, by_min + 1, by_max - 1)
    if min(larg_g, haut_g) >= 14:
        return (bx_min + 2, bx_max - 1, by_min + 1, by_max - 1)
    return (bx_min + 1, max(bx_min + 2, bx_max - 1), by_min + 1, max(by_min + 2, by_max - 1))


def distance_a_cible(elem_t: Bloc, pos_x: int, pos_y: int, lim_cible_y: int) -> float:
    return abs((pos_y + elem_t.hauteur / 2.0) - lim_cible_y)


def peut_couvrir_cible(elem_t: Bloc, pos_x: int, pos_y: int, lim_cible_y: int) -> bool:
    cible_eff = -1.5 if pos_y <= 11 else min(6, pos_y - 14)
    return distance_a_cible(elem_t, pos_x, pos_y, cible_eff) <= elem_t.portee


def _couloir_proche(elem_t: Bloc, pos_y: int, ens_lignes: set) -> int:
    for lig_c in sorted(ens_lignes):
        if lig_c == pos_y - 1 or lig_c == pos_y + elem_t.hauteur:
            return lig_c
    return -1


def _couloir_a_besoin_ammo(plan_g: Grille, lig_y: int, x_deb: int, x_fin: int,
                           duo_ammo: List[str] = None) -> Tuple[str, bool]:
    mun_vues = set()
    touche_st = False
    for px in range(x_deb, x_fin):
        for adj_y in (lig_y - 1, lig_y + 1):
            if 0 <= adj_y < plan_g.hauteur:
                occ = plan_g.cellules[adj_y][px]
                if occ is not None:
                    if occ.type == "turret" and occ.best_ammo and occ.best_ammo != "power":
                        mun_vues.add(occ.best_ammo)
                    if occ.kind in ("storage", "storage_io"):
                        touche_st = True
    if len(mun_vues) > 1 or (touche_st and duo_ammo):
        return (next(iter(mun_vues)) if mun_vues else next(iter(duo_ammo), "")), True
    if len(mun_vues) == 1:
        return next(iter(mun_vues)), False
    return "", False


def selectionner_top_2_munitions(liste_t: list, ens_ammo: set, lim_cible_y: int,
                                 y_dep: int, y_arr: int = 30,
                                 paire_imposee: Tuple[str, str] = None) -> Tuple[List[str], List[Bloc]]:
    val_poly = defaultdict(float)
    val_lourd = defaultdict(float)
    a_haute_tech = any(a in ens_ammo for a in ("surge-alloy", "thorium", "plastanium", "silicon", "graphite"))
    for obj_t in liste_t:
        for nom_a, v_dps in (obj_t.ammo_dps or {}).items():
            if nom_a == "power" or (ens_ammo and nom_a not in ens_ammo):
                continue
            if nom_a in ("copper", "lead") and a_haute_tech and obj_t.id != "scatter":
                continue
            mult_t = POTENTIEL_TACTIQUE.get(obj_t.id, 1.0)
            ratio_d = (float(v_dps) * mult_t) / obj_t.taille()
            if ratio_d > val_poly[nom_a]:
                val_poly[nom_a] = ratio_d
            if obj_t.portee >= 29.0 or obj_t.largeur >= 4:
                val_lourd[nom_a] += ratio_d * (1.5 if obj_t.portee >= 32.0 else 1.0)

    if paire_imposee:
        duo_ammo = list(paire_imposee)
    else:
        nb_max_am = 3 if y_arr > 20 else 2
        duo_ammo = list(islice(sorted(val_poly.keys(), key=lambda a: (-val_poly[a], a)), 0, nb_max_am))
        if y_arr > 24 and "graphite" in val_lourd and "graphite" not in duo_ammo:
            if len(duo_ammo) < nb_max_am:
                duo_ammo.append("graphite")
            else:
                duo_ammo[-1] = "graphite"
        elif val_lourd and not any(a in val_lourd for a in duo_ammo):
            meill_l = max(val_lourd.keys(), key=lambda a: val_lourd[a])
            if len(duo_ammo) < nb_max_am:
                duo_ammo.append(meill_l)
            else:
                duo_ammo[-1] = meill_l

    ens_duo = set(duo_ammo)
    retenues = []
    for obj_t in liste_t:
        copie_t = obj_t.cloner()
        mult_t = POTENTIEL_TACTIQUE.get(copie_t.id, 1.0)
        if copie_t.ammo_type == "power" or "power" in copie_t.ammo_dps:
            copie_t.best_ammo = "power"
            copie_t.dps_par_taille = (copie_t.dps_reel * mult_t) / copie_t.taille()
            copie_t.dps_par_surface = copie_t.dps_par_taille
            retenues.append(copie_t)
            continue
        paires_v = sorted([(v_dps, nom_a) for nom_a, v_dps in copie_t.ammo_dps.items() if nom_a in ens_duo], reverse=True)
        for v_opt, n_opt in paires_v:
            var_t = obj_t.cloner()
            var_t.dps_reel = float(v_opt)
            var_t.best_ammo = str(n_opt)
            var_t.dps_par_taille = (var_t.dps_reel * mult_t) / var_t.taille()
            var_t.dps_par_surface = var_t.dps_par_taille
            var_t.dps_par_cout = var_t.dps_reel / var_t.cout_total()
            retenues.append(var_t)
    return duo_ammo, retenues


def remplir_glouton_stratifie(plan_g: Grille, liste_t: list, cadre_z: Tuple[int, int, int, int],
                              lim_cible_y: int, mode_liq: bool, quota_aa: float = 0.15,
                              dict_gene_ammo: dict = None, mode_gabarit: int = 0,
                              pas_force: int = 0, use_side_bus: bool = False,
                              shift_3x3: int = 0, front_meltdown: int = 1) -> list:
    bornes_i = _zone_interieure_tourelles(cadre_z, plan_g.largeur, plan_g.hauteur, mode_liq, use_side_bus)
    ix_g, ix_d, iy_h, iy_b = bornes_i
    ens_ammo, ens_liq = _lignes_couloirs_internes(cadre_z, plan_g.largeur, plan_g.hauteur, mode_liq, pas_force, shift_3x3)
    lignes_toutes = sorted(ens_ammo | ens_liq)
    yl_top = min(ens_liq) if (mode_liq and ens_liq) else iy_b

    toutes_lourdes_4x4 = [t for t in liste_t if t.largeur == 4]
    toutes_offensives_sol = [t for t in liste_t if t.targets_ground and t.taille() >= 4 and t.id not in ("tsunami", "wave")]
    if not toutes_offensives_sol:
        toutes_offensives_sol = [t for t in liste_t if t.targets_ground and t.taille() >= 4]
    elec_sans_ammo = sorted(
        [t for t in liste_t if t.best_ammo == "power" and t.taille() >= 4 and t.id not in ("parallax", "tsunami", "wave") and "liquids" not in t.capacites],
        key=lambda t: (-t.dps_par_surface, -t.portee)
    )

    marqueur_res = Bloc(id="__res__", nom="Res", largeur=1, hauteur=1)
    coords_res = []
    for py in range(iy_h, iy_b):
        for px in range(max(cadre_z[0], ix_g - 1), ix_d):
            if (py in ens_ammo or py in ens_liq) and plan_g.cellules[py][px] is None:
                plan_g.cellules[py][px] = marqueur_res
                coords_res.append((px, py))

    liste_posees = []
    map_ammo_yc = dict(dict_gene_ammo) if dict_gene_ammo else {}

    for py in range(iy_h, iy_b):
        if py in ens_ammo or py in ens_liq:
            continue
        proch_c = next((cy for cy in lignes_toutes if cy > py), iy_b)
        haut_disp = proch_c - py
        # En architecture laterale, au-dessus de la 1ere ligne de liquide (y < yl_top), col 7 (ix_g - 1) est recuperee pour la ligne avant !
        x_deb_ligne = (ix_g - 1) if (use_side_bus and py + haut_disp <= yl_top) else ix_g
        touche_liq_seul = ((py - 1) in ens_liq or (py + 2) in ens_liq) and ((py - 1) not in ens_ammo)
        touche_liq_py = bool(ens_liq and ((py - 1) in ens_liq or (py + min(4, haut_disp)) in ens_liq))

        lourdes_4x4_py = sorted(
            toutes_lourdes_4x4,
            key=lambda t: _score_tourelle_ligne(t, py, lim_cible_y, 0, haut_disp, touche_liq_py, front_meltdown),
            reverse=True
        )
        offensives_sol_py = sorted(
            toutes_offensives_sol,
            key=lambda t: _score_tourelle_ligne(t, py, lim_cible_y, mode_gabarit, haut_disp, touche_liq_py, front_meltdown),
            reverse=True
        )
        if haut_disp == 4:
            seq_cand = lourdes_4x4_py + [t for t in offensives_sol_py if t.largeur < 4]
        elif touche_liq_seul and haut_disp <= 2:
            seq_cand = elec_sans_ammo + offensives_sol_py
        else:
            seq_cand = offensives_sol_py

        for px in range(x_deb_ligne, ix_d):
            if plan_g.cellules[py][px] is not None:
                continue
            for proto_t in seq_cand:
                if px + proto_t.largeur > ix_d or py + proto_t.hauteur > iy_b:
                    continue
                if not peut_couvrir_cible(proto_t, px, py, lim_cible_y):
                    continue
                yc_adj = _couloir_proche(proto_t, py, ens_ammo)
                ya_bas_bi = max(ens_ammo - {cadre_z[3] - 1}) if len(ens_ammo) > 2 else -1
                if proto_t.best_ammo and proto_t.best_ammo != "power":
                    if yc_adj == -1 or (yc_adj != ya_bas_bi and yc_adj in map_ammo_yc and map_ammo_yc[yc_adj] != proto_t.best_ammo):
                        continue
                if "liquids" in proto_t.capacites:
                    if not mode_liq or not ens_liq or _couloir_proche(proto_t, py, ens_liq) == -1:
                        continue
                if plan_g.peut_placer(proto_t, px, py):
                    inst_t = proto_t.cloner(x=px, y=py)
                    plan_g.placer(inst_t, px, py)
                    liste_posees.append(inst_t)
                    if yc_adj != -1 and inst_t.best_ammo and inst_t.best_ammo != "power":
                        map_ammo_yc[yc_adj] = inst_t.best_ammo
                    break

    for rx, ry in coords_res:
        if plan_g.cellules[ry][rx] is marqueur_res:
            plan_g.cellules[ry][rx] = None
    return liste_posees


def _collecter_cibles_completes(plan_g: Grille, liste_posees: list,
                                cadre_z: Tuple[int, int, int, int], sans_mur: bool) -> List[Tuple[int, float, float]]:
    cibles = [(id(t), t.x + t.largeur / 2.0, t.y + t.hauteur / 2.0) for t in liste_posees]
    if not sans_mur:
        bx_min, bx_max, by_min, by_max = cadre_z
        idx_m = 1000000
        for py in range(0, plan_g.hauteur, 2):
            for px in range(0, plan_g.largeur, 2):
                if py < by_min or py >= by_max or px < bx_min or px >= bx_max:
                    idx_m += 1
                    cibles.append((idx_m, min(plan_g.largeur - 0.5, px + 1.0), min(plan_g.hauteur - 0.5, py + 1.0)))
    return cibles


def _remplir_quadrants_2x2(plan_g: Grille, x_zone: int, y_zone: int, w_zone: int, h_zone: int,
                           dispo_t: list, ens_ammo: set, ens_liq: set, lim_cible_y: int,
                           liste_posees: list):
    if not dispo_t or liste_posees is None:
        return
    cand_2x2 = sorted(
        [t for t in dispo_t if t.largeur == 2 and t.hauteur == 2 and t.targets_ground and t.id not in ("wave", "tsunami")],
        key=lambda t: (-t.dps_reel, -t.portee)
    )
    for qy in range(y_zone, y_zone + h_zone - 1, 2):
        for qx in range(x_zone, x_zone + w_zone - 1, 2):
            for pr_t in cand_2x2:
                if not plan_g.peut_placer(pr_t, qx, qy):
                    continue
                if not peut_couvrir_cible(pr_t, qx, qy, lim_cible_y):
                    continue
                if pr_t.best_ammo and pr_t.best_ammo != "power":
                    if _couloir_proche(pr_t, qy, ens_ammo) == -1:
                        continue
                if "liquids" in pr_t.capacites and _couloir_proche(pr_t, qy, ens_liq) == -1:
                    continue
                inst_t = pr_t.cloner(x=qx, y=qy)
                plan_g.placer(inst_t, qx, qy)
                liste_posees.append(inst_t)
                break


def _position_tampon_centree(cadre_z: Tuple[int, int, int, int], larg_g: int, haut_g: int,
                             ens_ammo: set, ens_liq: set):
    bx_min, bx_max, by_min, by_max = cadre_z
    ix_g = bx_min + 2
    ix_d = bx_max - 1
    couples_h3 = [
        (ya_c, yl_c) for ya_c in sorted(ens_ammo - {by_max - 1}) for yl_c in sorted(ens_liq)
        if abs(yl_c - ya_c) == 4
    ]
    if couples_h3:
        ya_sel, yl_sel = couples_h3[len(couples_h3) // 2]
        pos_vy = min(ya_sel, yl_sel) + 1
    else:
        couples_al = [
            (ya_c, yl_c) for ya_c in sorted(ens_ammo - {by_max - 1}) for yl_c in sorted(ens_liq)
            if 3 <= abs(yl_c - ya_c) <= 5
        ]
        if not couples_al:
            return None
        ya_sel, yl_sel = couples_al[len(couples_al) // 2]
        pos_vy = (ya_sel + 1) if yl_sel > ya_sel else (ya_sel - 3)

    marge_g = (((ix_d - ix_g - 13) // 2 + 1) // 3) * 3
    col_exit = ix_g + max(0, marge_g)
    pos_vx = col_exit + 3
    return pos_vx, pos_vy, ya_sel, yl_sel


def _zones_reservees_tampons(cadre_z: Tuple[int, int, int, int], larg_g: int, haut_g: int,
                             ens_ammo: set, ens_liq: set, mode_liq: bool,
                             use_side_bus: bool = False) -> list:
    # Avec les bandes laterales (Vaults + Mass Drivers sur les cotes), aucun vault au coeur du complexe !
    if use_side_bus or larg_g < 28 or haut_g < 28:
        return []
    info_t = _position_tampon_centree(cadre_z, larg_g, haut_g, ens_ammo, ens_liq)
    if not info_t:
        return []
    pos_vx, pos_vy, _, _ = info_t
    return [(pos_vx - 3, pos_vy, 13, 3)]


def _resoudre_couverture_minimale_90(plan_g: Grille, liste_posees: list, proto_b: Bloc,
                                     ens_ammo: set, ens_liq: set, lignes_toutes: list,
                                     ix_g: int, ix_d: int, iy_h: int, iy_b: int,
                                     exige_liq: bool = False, ratio_cible: float = 0.90,
                                     zones_excl: list = None, deja_poses: list = None,
                                     points_cibles_ext: list = None) -> List[Tuple[int, int]]:
    points_cibles = points_cibles_ext if points_cibles_ext is not None else [
        (id(t), t.x + t.largeur / 2.0, t.y + t.hauteur / 2.0) for t in liste_posees
    ]
    if not points_cibles or proto_b is None:
        return []
    larg_b, haut_b, ray_b = proto_b.largeur, proto_b.hauteur, proto_b.portee
    r_sq = ray_b * ray_b
    cx_grid = (ix_g + ix_d) / 2.0
    cy_grid = (iy_h + iy_b) / 2.0
    zones_excl = zones_excl or []
    deja_poses = deja_poses or []

    tous_ids = {cid for cid, _, _ in points_cibles}
    ens_cov_init = set()
    for b_ex in deja_poses:
        mx_e, my_e = b_ex.x + b_ex.largeur / 2.0, b_ex.y + b_ex.hauteur / 2.0
        r_e_sq = b_ex.portee * b_ex.portee
        for cid, tx, ty in points_cibles:
            if (tx - mx_e) ** 2 + (ty - my_e) ** 2 <= r_e_sq:
                ens_cov_init.add(cid)

    if len(ens_cov_init) >= math.ceil(ratio_cible * len(tous_ids)):
        return []

    cands = []
    y_deb_scan = iy_h + (4 if (larg_b >= 3 and ens_liq) else 0)
    for py in range(y_deb_scan, iy_b - haut_b + 1):
        if any((py + dy) in lignes_toutes for dy in range(haut_b)):
            continue
        touche_l = (_couloir_proche(proto_b, py, ens_liq) != -1)
        if exige_liq and ens_liq and not touche_l:
            continue
        prec_c = max((cy for cy in lignes_toutes if cy < py), default=iy_h - 1)
        proch_c = next((cy for cy in lignes_toutes if cy > py), iy_b)
        haut_travee = proch_c - (prec_c + 1)
        est_travee_exacte = (haut_travee == haut_b and py == prec_c + 1)

        if larg_b == 2 and haut_travee == 4 and (py - (prec_c + 1)) % 2 != 0:
            continue
        if larg_b == 3 and haut_travee == 3 and py != prec_c + 1:
            continue

        if larg_b == 2:
            abscisses = list(range(ix_g, ix_d - larg_b + 1, 2))
            if (ix_d - larg_b) not in abscisses and (ix_d - larg_b) >= ix_g:
                abscisses.append(ix_d - larg_b)
        else:
            abscisses = list(range(ix_g, ix_d - larg_b + 1, 1))

        for px in abscisses:
            if any(not (px + larg_b <= zx or px >= zx + zw or py + haut_b <= zy or py >= zy + zh)
                   for zx, zy, zw, zh in zones_excl):
                continue
            if any(plan_g.cellules[py + dy][px + dx] is not None and plan_g.cellules[py + dy][px + dx].type != "turret"
                   for dy in range(haut_b) for dx in range(larg_b)):
                continue
            if any(plan_g.cellules[py + dy][px + dx] is not None and plan_g.cellules[py + dy][px + dx].id in ("tsunami", "wave")
                   for dy in range(haut_b) for dx in range(larg_b)):
                continue
            mx, my = px + larg_b / 2.0, py + haut_b / 2.0
            ecrasees_obj = [
                t for t in liste_posees
                if not (t.x + t.largeur <= px or t.x >= px + larg_b or t.y + t.hauteur <= py or t.y >= py + haut_b)
            ]
            ecrasees = {id(t) for t in ecrasees_obj}
            nb_4x4_ecrasees = sum(1 for t in ecrasees_obj if t.largeur == 4)
            cov = {
                cid for cid, tx, ty in points_cibles
                if cid not in ecrasees and (tx - mx) ** 2 + (ty - my) ** 2 <= r_sq
            }
            if not cov:
                continue
            perte_dps = sum(t.dps_reel for t in ecrasees_obj)
            penalite_4x4 = (nb_4x4_ecrasees * 8000.0) if larg_b == 3 else (nb_4x4_ecrasees * 1200.0 if nb_4x4_ecrasees > 1 else 0.0)
            bonus_geom = (
                (1400.0 if est_travee_exacte else 0.0) +
                (600.0 if px >= ix_d - 3 else 0.0) +
                (45.0 if touche_l else 0.0)
            )
            dist_centre = math.hypot(mx - cx_grid, my - cy_grid)
            cands.append({
                "px": px, "py": py, "mx": mx, "my": my,
                "cov": cov, "ecrasees": ecrasees,
                "cout_net": perte_dps + penalite_4x4 - bonus_geom + dist_centre * 3.5
            })

    if not cands:
        return []

    nb_tot = len(tous_ids)
    ratio_initial = min(1.0, ratio_cible + 0.05) if (not deja_poses and ratio_cible < 0.99) else ratio_cible

    for r_test in ([ratio_initial, ratio_cible] if ratio_initial != ratio_cible else [ratio_cible]):
        valid_1 = [
            c for c in cands
            if len((ens_cov_init | c["cov"]) - c["ecrasees"]) >= math.ceil(r_test * (nb_tot - len(c["ecrasees"])))
        ]
        if valid_1:
            best_1 = min(valid_1, key=lambda c: (c["cout_net"] - len(c["cov"] - ens_cov_init) * 45.0, -len(c["cov"] - ens_cov_init)))
            return [(best_1["px"], best_1["py"])]

    top_cands = sorted(cands, key=lambda c: (c["cout_net"], -len(c["cov"] - ens_cov_init)))[:70]
    for r_test in ([ratio_initial, ratio_cible] if ratio_initial != ratio_cible else [ratio_cible]):
        best_pair = None
        best_pair_sc = (1e18, 0)
        for i in range(len(top_cands)):
            c1 = top_cands[i]
            for j in range(i + 1, len(top_cands)):
                c2 = top_cands[j]
                if abs(c1["px"] - c2["px"]) < larg_b and abs(c1["py"] - c2["py"]) < haut_b:
                    continue
                ecr_12 = c1["ecrasees"] | c2["ecrasees"]
                cov_12 = (ens_cov_init | c1["cov"] | c2["cov"]) - ecr_12
                if len(cov_12) >= math.ceil(r_test * (nb_tot - len(ecr_12))):
                    ov_12 = len(c1["cov"] & c2["cov"])
                    sc = (c1["cout_net"] + c2["cout_net"] - len(cov_12) * 80.0 - ov_12 * 5.0, -len(cov_12))
                    if sc < best_pair_sc:
                        best_pair_sc = sc
                        best_pair = [(c1["px"], c1["py"]), (c2["px"], c2["py"])]
        if best_pair is not None:
            return best_pair

    choisis = []
    ens_cov = set(ens_cov_init)
    ens_ecr = set()
    while len(ens_cov) < math.ceil(ratio_cible * (nb_tot - len(ens_ecr))):
        restants = tous_ids - ens_cov - ens_ecr
        dispo_c = [
            c for c in cands
            if all(abs(c["px"] - x0) >= larg_b or abs(c["py"] - y0) >= haut_b for x0, y0 in choisis)
        ]
        if not dispo_c:
            break
        finishers = [
            c for c in dispo_c
            if len((ens_cov | c["cov"]) - (ens_ecr | c["ecrasees"])) >= math.ceil(ratio_cible * (nb_tot - len(ens_ecr | c["ecrasees"])))
        ]
        if finishers:
            best_f = min(finishers, key=lambda c: (c["cout_net"], -len(c["cov"] & restants)))
            choisis.append((best_f["px"], best_f["py"]))
            break

        top_d = sorted(dispo_c, key=lambda c: (-len(c["cov"] & restants), c["cout_net"]))[:45]
        best_2step = None
        best_2step_sc = (1e18, 0)
        for i in range(len(top_d)):
            c1 = top_d[i]
            for j in range(i + 1, len(top_d)):
                c2 = top_d[j]
                if abs(c1["px"] - c2["px"]) < larg_b and abs(c1["py"] - c2["py"]) < haut_b:
                    continue
                ecr_2 = ens_ecr | c1["ecrasees"] | c2["ecrasees"]
                cov_2 = (ens_cov | c1["cov"] | c2["cov"]) - ecr_2
                if len(cov_2) >= math.ceil(ratio_cible * (nb_tot - len(ecr_2))):
                    sc = (c1["cout_net"] + c2["cout_net"], -len(cov_2))
                    if sc < best_2step_sc:
                        best_2step_sc = sc
                        best_2step = (c1, c2)
        if best_2step is not None:
            c1, c2 = best_2step
            choisis.append((c1["px"], c1["py"]))
            choisis.append((c2["px"], c2["py"]))
            break

        best_c = max(
            top_d,
            key=lambda c: (
                len(c["cov"] & restants) +
                0.65 * max((len((c2["cov"] & restants) - c["cov"]) for c2 in top_d if abs(c["px"] - c2["px"]) >= larg_b or abs(c["py"] - c2["py"]) >= haut_b), default=0) -
                c["cout_net"] / 400.0
            )
        )
        if len(best_c["cov"] & restants) == 0:
            break
        choisis.append((best_c["px"], best_c["py"]))
        ens_ecr |= best_c["ecrasees"]
        ens_cov = (ens_cov | best_c["cov"]) - ens_ecr

    return choisis


def placer_soin_minimal_avant(plan_g: Grille, liste_soin: list,
                              cadre_z: Tuple[int, int, int, int], larg_g: int,
                              haut_g: int, sans_mur: bool, mode_liq: bool = False,
                              pas_force: int = 0, liste_posees: list = None,
                              dispo_t: list = None, lim_cible_y: int = -8,
                              use_side_bus: bool = False, shift_3x3: int = 0) -> list:
    soigneurs = sorted(
        [s for s in liste_soin if s.kind == "healer" or s.id in ("mender", "mend-projector")],
        key=lambda s: (-s.taille(), -s.portee)
    )
    if not soigneurs:
        return []

    ix_g, ix_d, iy_h, iy_b = _zone_interieure_tourelles(cadre_z, larg_g, haut_g, mode_liq, use_side_bus)
    ens_ammo, ens_liq = _lignes_couloirs_internes(cadre_z, larg_g, haut_g, mode_liq, pas_force, shift_3x3)
    lignes_toutes = sorted(ens_ammo | ens_liq)
    zones_st = _zones_reservees_tampons(cadre_z, larg_g, haut_g, ens_ammo, ens_liq, mode_liq, use_side_bus)

    vus_t = set()
    t_actuelles = list(liste_posees) if liste_posees is not None else []
    if not t_actuelles:
        for py in range(plan_g.hauteur):
            for px in range(plan_g.largeur):
                occ = plan_g.cellules[py][px]
                if occ is not None and occ.type == "turret" and id(occ) not in vus_t:
                    vus_t.add(id(occ))
                    t_actuelles.append(occ)

    cibles_100 = _collecter_cibles_completes(plan_g, t_actuelles, cadre_z, sans_mur)
    if not cibles_100:
        return []

    vus_h = set()
    healers_existants = []
    for py in range(plan_g.hauteur):
        for px in range(plan_g.largeur):
            occ = plan_g.cellules[py][px]
            if occ is not None and occ.type == "soin" and occ.kind == "healer" and id(occ) not in vus_h:
                vus_h.add(id(occ))
                healers_existants.append(occ)

    blocs_poses = []
    pr_proj = next((s for s in soigneurs if s.id == "mend-projector"), None)
    if pr_proj and larg_g >= 14 and haut_g >= 14:
        coords_mp = _resoudre_couverture_minimale_90(
            plan_g, t_actuelles, pr_proj, ens_ammo, ens_liq, lignes_toutes,
            ix_g, ix_d, iy_h, iy_b, exige_liq=False, ratio_cible=1.00,
            zones_excl=zones_st, deja_poses=healers_existants,
            points_cibles_ext=cibles_100
        )
        for cx, cy in coords_mp:
            occ_4x4 = [
                (t.x, t.y, t.largeur, t.hauteur) for t in (liste_posees or [])
                if t.largeur == 4 and not (t.x + t.largeur <= cx or t.x >= cx + pr_proj.largeur or t.y + t.hauteur <= cy or t.y >= cy + pr_proj.hauteur)
            ]
            plan_g.liberer_zone(cx, cy, pr_proj.largeur, pr_proj.hauteur, liste_posees)
            inst_mp = pr_proj.cloner(x=cx, y=cy)
            plan_g.placer(inst_mp, cx, cy)
            blocs_poses.append(inst_mp)
            healers_existants.append(inst_mp)
            for zx, zy, zw, zh in occ_4x4:
                _remplir_quadrants_2x2(plan_g, zx, zy, zw, zh, dispo_t, ens_ammo, ens_liq, lim_cible_y, liste_posees)

    cibles_100 = _collecter_cibles_completes(plan_g, liste_posees if liste_posees is not None else t_actuelles, cadre_z, sans_mur)
    couverts_ids = set()
    for h_ex in healers_existants:
        mx_h, my_h = h_ex.x + h_ex.largeur / 2.0, h_ex.y + h_ex.hauteur / 2.0
        r_sq = h_ex.portee * h_ex.portee
        for cid, tx, ty in cibles_100:
            if (tx - mx_h) ** 2 + (ty - my_h) ** 2 <= r_sq:
                couverts_ids.add(cid)

    if len(couverts_ids) < len(cibles_100):
        for proto_s in soigneurs:
            r_sq = proto_s.portee * proto_s.portee
            while len(couverts_ids) < len(cibles_100):
                manquants = [(cid, tx, ty) for cid, tx, ty in cibles_100 if cid not in couverts_ids]
                opt_pos = None
                opt_ens = set()
                for py in range(iy_h, iy_b - proto_s.hauteur + 1):
                    if any((py + dy) in lignes_toutes for dy in range(proto_s.hauteur)):
                        continue
                    for px in range(ix_g, ix_d - proto_s.largeur + 1):
                        if not plan_g.peut_placer(proto_s, px, py):
                            continue
                        mx_s, my_s = px + proto_s.largeur / 2.0, py + proto_s.hauteur / 2.0
                        ens_loc = {cid for cid, tx, ty in manquants if (tx - mx_s) ** 2 + (ty - my_s) ** 2 <= r_sq}
                        if len(ens_loc) > len(opt_ens):
                            opt_ens = ens_loc
                            opt_pos = (px, py)
                if opt_pos is None or not opt_ens:
                    break
                inst_s = proto_s.cloner(x=opt_pos[0], y=opt_pos[1])
                plan_g.placer(inst_s, opt_pos[0], opt_pos[1])
                blocs_poses.append(inst_s)
                healers_existants.append(inst_s)
                couverts_ids.update(opt_ens)

    return blocs_poses


def _placer_boucliers_et_accelerants(plan_g: Grille, liste_posees: list, liste_soin: list,
                                     cadre_z: Tuple[int, int, int, int], larg_g: int, haut_g: int,
                                     lim_cible_y: int, mode_liq: bool, pas_force: int = 0,
                                     dispo_t: list = None, sans_mur: bool = False,
                                     use_side_bus: bool = False, shift_3x3: int = 0) -> list:
    if len(liste_posees) <= 12:
        return []
    ix_g, ix_d, iy_h, iy_b = _zone_interieure_tourelles(cadre_z, larg_g, haut_g, mode_liq, use_side_bus)
    ens_ammo, ens_liq = _lignes_couloirs_internes(cadre_z, larg_g, haut_g, mode_liq, pas_force, shift_3x3)
    lignes_toutes = sorted(ens_ammo | ens_liq)
    zones_st = _zones_reservees_tampons(cadre_z, larg_g, haut_g, ens_ammo, ens_liq, mode_liq, use_side_bus)
    ajouts_soin = []

    vus_s = set()
    sh_existants = []
    od_existants = []
    ext_existants = []
    for py in range(plan_g.hauteur):
        for px in range(plan_g.largeur):
            occ = plan_g.cellules[py][px]
            if occ is not None and id(occ) not in vus_s:
                vus_s.add(id(occ))
                if occ.type == "soin":
                    if occ.kind == "shield" or occ.id == "force-projector":
                        sh_existants.append(occ)
                    elif occ.kind == "overdrive" or "overdrive" in occ.id:
                        od_existants.append(occ)
                elif occ.id in ("tsunami", "wave"):
                    ext_existants.append(occ)

    if mode_liq and ens_liq and dispo_t:
        pompiers = sorted(
            [t for t in dispo_t if t.id in ("tsunami", "wave")],
            key=lambda t: (-t.portee, -t.taille())
        )
        if pompiers:
            pr_pompier = next(iter(pompiers))
            cibles_feu = _collecter_cibles_completes(plan_g, liste_posees, cadre_z, sans_mur)
            coords_feu = _resoudre_couverture_minimale_90(
                plan_g, liste_posees, pr_pompier, ens_ammo, ens_liq, lignes_toutes,
                ix_g, ix_d, iy_h, iy_b, exige_liq=True, ratio_cible=1.00,
                zones_excl=zones_st, deja_poses=ext_existants,
                points_cibles_ext=cibles_feu
            )
            for cx, cy in coords_feu:
                plan_g.liberer_zone(cx, cy, pr_pompier.largeur, pr_pompier.hauteur, liste_posees)
                inst_f = pr_pompier.cloner(x=cx, y=cy)
                plan_g.placer(inst_f, cx, cy)
                liste_posees.append(inst_f)
                ext_existants.append(inst_f)

    dispo_boucliers = [s for s in liste_soin if s.kind == "shield" or s.id == "force-projector"]
    if dispo_boucliers and larg_g > 16 and haut_g > 16:
        proto_sh = next(iter(dispo_boucliers))
        coords_sh = _resoudre_couverture_minimale_90(
            plan_g, liste_posees, proto_sh, ens_ammo, ens_liq, lignes_toutes,
            ix_g, ix_d, iy_h, iy_b, exige_liq=mode_liq, ratio_cible=0.90,
            zones_excl=zones_st, deja_poses=sh_existants
        )
        for cx, cy in coords_sh:
            plan_g.liberer_zone(cx, cy, proto_sh.largeur, proto_sh.hauteur, liste_posees)
            inst_sh = proto_sh.cloner(x=cx, y=cy)
            plan_g.placer(inst_sh, cx, cy)
            ajouts_soin.append(inst_sh)
            sh_existants.append(inst_sh)

    dispo_od = sorted([s for s in liste_soin if s.kind == "overdrive" or "overdrive" in s.id], key=lambda s: -s.speed_boost)
    if dispo_od and larg_g > 14 and haut_g > 14:
        proto_od = next(iter(dispo_od))
        coords_od = _resoudre_couverture_minimale_90(
            plan_g, liste_posees, proto_od, ens_ammo, ens_liq, lignes_toutes,
            ix_g, ix_d, iy_h, iy_b, exige_liq=False, ratio_cible=0.90,
            zones_excl=zones_st, deja_poses=od_existants
        )
        for cx, cy in coords_od:
            plan_g.liberer_zone(cx, cy, proto_od.largeur, proto_od.hauteur, liste_posees)
            inst_od = proto_od.cloner(x=cx, y=cy)
            plan_g.placer(inst_od, cx, cy)
            ajouts_soin.append(inst_od)
            od_existants.append(inst_od)

    ajouts_soin += placer_soin_minimal_avant(
        plan_g, liste_soin, cadre_z, larg_g, haut_g, sans_mur, mode_liq, pas_force,
        liste_posees, dispo_t, lim_cible_y, use_side_bus, shift_3x3
    )
    return ajouts_soin


def phase3_optimisation_dps(plan_g: Grille, liste_t: list, liste_soin: list,
                            cadre_z: Tuple[int, int, int, int], larg_g: int,
                            haut_g: int, lim_cible_y: int, ens_cap: set,
                            ens_ammo: set, quota_aa: float = 0.15,
                            genome_ext: dict = None, use_side_bus: bool = False,
                            sans_mur: bool = False):
    mode_liq = "liquids" in ens_cap
    _, _, by_min, by_max = cadre_z
    paire_f = tuple(genome_ext["ammo_pair"]) if (genome_ext and genome_ext.get("ammo_pair")) else None
    pas_f = int(genome_ext.get("pas_travees", 5)) if genome_ext else 5
    shift_3x3 = int(genome_ext.get("shift_3x3", 0)) if genome_ext else 0
    front_melt = int(genome_ext.get("front_meltdown", 1)) if genome_ext else 1

    duo_ammo, t_filtrees = selectionner_top_2_munitions(liste_t, ens_ammo, lim_cible_y, by_min + 1, by_max - 2, paire_f)
    if genome_ext and genome_ext.get("turret_weights"):
        map_w = genome_ext["turret_weights"]
        for t_f in t_filtrees:
            if t_f.id in map_w:
                t_f.dps_par_surface *= float(map_w[t_f.id])

    ens_a_lignes, ens_liq_lignes = _lignes_couloirs_internes(cadre_z, larg_g, haut_g, mode_liq, pas_f, shift_3x3)
    lignes_a_tri = sorted(ens_a_lignes - {by_max - 1})

    if genome_ext and "gene_ammo" in genome_ext:
        g_map = {int(k): v for k, v in genome_ext["gene_ammo"].items()}
        g_tail = int(genome_ext.get("gene_taille", 1))
        essais_genes = [(g_map, g_tail)]
    else:
        essais_genes = [({}, 1), ({}, 0)]
        if len(duo_ammo) >= 2 and lignes_a_tri:
            am_p = next(iter(duo_ammo))
            am_s = next(islice(duo_ammo, 1, 2))
            essais_genes.append(({yc: (am_p if idx % 2 == 0 else am_s) for idx, yc in enumerate(lignes_a_tri)}, 1))
            essais_genes.append(({yc: (am_s if idx >= len(lignes_a_tri) - 2 else am_p) for idx, yc in enumerate(lignes_a_tri)}, 1))

    meilleur_fit = -1e12
    meilleur_etat = None
    for map_a, mod_t in essais_genes:
        copie_plan = plan_g.cloner_rapide()
        posees_t = remplir_glouton_stratifie(
            copie_plan, t_filtrees, cadre_z, lim_cible_y, mode_liq,
            quota_aa, map_a, mod_t, pas_f, use_side_bus, shift_3x3, front_melt
        )
        posees_s = _placer_boucliers_et_accelerants(
            copie_plan, posees_t, liste_soin, cadre_z, larg_g, haut_g,
            lim_cible_y, mode_liq, pas_f, t_filtrees, sans_mur, use_side_bus, shift_3x3
        )
        ods_p3 = [s_cur for s_cur in posees_s if s_cur.kind == "overdrive"]
        somme_dps = 0.0
        for t_cur in posees_t:
            mult_od = 1.0
            tx_c, ty_c = t_cur.x + t_cur.largeur / 2.0, t_cur.y + t_cur.hauteur / 2.0
            for od in ods_p3:
                if ((od.x + od.largeur / 2.0) - tx_c) ** 2 + ((od.y + od.hauteur / 2.0) - ty_c) ** 2 <= od.portee ** 2:
                    if od.speed_boost > mult_od:
                        mult_od = od.speed_boost
            touche_l = bool(ens_liq_lignes and _couloir_proche(t_cur, t_cur.y, ens_liq_lignes) != -1)
            mult_liq = 1.20 if (t_cur.consomme_liquide and touche_l) else 1.0
            fact_kz = _portee_effective_kill_zone(t_cur, t_cur.y, lim_cible_y)
            mult_pos = _multiplicateur_aoe_positionnel(t_cur, t_cur.y, touche_l, front_melt)
            somme_dps += t_cur.dps_reel * mult_od * mult_liq * POTENTIEL_TACTIQUE.get(t_cur.id, 1.0) * mult_pos * (0.65 + 0.35 * fact_kz)
        if somme_dps > meilleur_fit:
            meilleur_fit = somme_dps
            meilleur_etat = (copie_plan, posees_t, sum(t_cur.dps_reel for t_cur in posees_t))

    plan_opt, t_retenues, dps_final = meilleur_etat
    plan_g.cellules = plan_opt.cellules
    return plan_g, t_retenues, t_filtrees, duo_ammo, dps_final


def _choisir_distributeurs(ens_blocs: list, role_base: str):
    voies = [b for b in ens_blocs if b.kind == role_base and b.id != "plastanium-conveyor"]
    if not voies:
        voies = [b for b in ens_blocs if b.kind == role_base]
    b_princ = next(iter(voies), next(iter(ens_blocs), None))
    b_tri = next((b for b in ens_blocs if b.id == "sorter"), b_princ)
    b_rep = (
        next((b for b in ens_blocs if b.id == "underflow-gate"), None)
        or next((b for b in ens_blocs if b.id == "liquid-router"), None)
        or next((b for b in ens_blocs if b.kind in ("gate", "router")), b_princ)
    )
    b_rout = (
        next((b for b in ens_blocs if b.id in ("router", "liquid-router")), None)
        or next((b for b in ens_blocs if b.kind == "router"), b_princ)
    )
    l_ponts = [b for b in ens_blocs if b.kind == "bridge" or "bridge" in b.id.lower()]
    l_ponts.sort(key=lambda b: -b.vitesse_transport)
    b_pont = next(iter(l_ponts), None)
    return b_princ, b_tri, b_rep, b_rout, b_pont


def _densifier_par_ponts(plan_g: Grille, ens_lignes: set, x_start: int, x_end: int,
                         pr_pont: Bloc, registre: list):
    if pr_pont is None or x_start >= x_end:
        return
    for lig_y in sorted(ens_lignes):
        dir_l = 2
        for xs in range(x_start, x_end + 1):
            occ = plan_g.cellules[lig_y][xs]
            if occ is not None and occ.kind in ("conveyor", "conduit") and occ.rotation in (0, 2):
                dir_l = occ.rotation
                break
        if dir_l == 2:
            cur_x = x_end
            while cur_x - 1 >= x_start:
                b1, b2 = plan_g.cellules[lig_y][cur_x], plan_g.cellules[lig_y][cur_x - 1]
                if (b1 and b2 and b1.kind in ("conveyor", "conduit") and b2.kind == b1.kind and
                        b1.rotation == 2 and b2.rotation == 2):
                    plan_g.retirer(b1)
                    plan_g.retirer(b2)
                    if b1 in registre:
                        registre.remove(b1)
                    if b2 in registre:
                        registre.remove(b2)
                    pa, pb = pr_pont.cloner(rotation=2), pr_pont.cloner(rotation=2)
                    plan_g.placer(pa, cur_x, lig_y)
                    plan_g.placer(pb, cur_x - 1, lig_y)
                    registre.extend([pa, pb])
                    cur_x -= 2
                else:
                    cur_x -= 1
        else:
            cur_x = x_start
            while cur_x + 1 <= x_end:
                b1, b2 = plan_g.cellules[lig_y][cur_x], plan_g.cellules[lig_y][cur_x + 1]
                if (b1 and b2 and b1.kind in ("conveyor", "conduit") and b2.kind == b1.kind and
                        b1.rotation == 0 and b2.rotation == 0):
                    plan_g.retirer(b1)
                    plan_g.retirer(b2)
                    if b1 in registre:
                        registre.remove(b1)
                    if b2 in registre:
                        registre.remove(b2)
                    pa, pb = pr_pont.cloner(rotation=0), pr_pont.cloner(rotation=0)
                    plan_g.placer(pa, cur_x, lig_y)
                    plan_g.placer(pb, cur_x + 1, lig_y)
                    registre.extend([pa, pb])
                    cur_x += 2
                else:
                    cur_x += 1


def _construire_bandes_laterales(plan_g: Grille, liste_posees: list, cadre_z: Tuple[int, int, int, int],
                                 larg_g: int, haut_g: int, mode_liq: bool, ens_ammo: set,
                                 ens_liq: set, yc_actifs: set, map_ammo_yc: dict, duo_ammo: List[str],
                                 liste_log: list, liste_liq: list, liste_en: list,
                                 liste_logique: list, registre_infra: list):
    """
    Construit dynamiquement pour TOUTE hauteur H et largeur W :
      - Bande gauche (bx_min .. bx_min+5 = cols 2..7 avec murs 2x2) :
          * Mass Drivers emetteurs L1..LK (en cols 3..5) quand mass-driver est fabricable
          * Vaults tampons (en cols 2..4) + motif ZIGZAG face-a-face (cols 5..6 + detour col 7)
            garantissant fluidite et stockage (conserve integralement meme sans mass-driver !)
          * Colonne de liquide verticale en col 7 avec bridge-conduit sautant tous les croisements.
      - Bande droite (bx_max-4 .. bx_max-1 = cols W-6..W-3 avec murs 2x2) :
          * R1 en haut-droite -> patch Q1 (7 batteries + 2 convoyeurs sortie R1 / vanne R2) -> R2 (export surplus)
            -> alternance dynamique Recepteurs R3..RM et Vaults jusqu'en bas-droite
            (ou pile de Vaults + sortie trop-plein murale si sans mass-driver)
          * Colonne montante x_R_bus (col W-6) : entree pont externe en bas-droite, tete de pont temoin,
            chaines Q3 (junction + underflow + conv + 4 bridges + conv) devant Vaults et Q2 (3 junction + underflow + 3 junction) devant R3/R2.
      - Couplage croise homogene L1->R_last, L2->R_last-1, ..., LK->R1 (ou R3 si ligne haute 100% energie).
      - Processeur de regulation de trop-plein relie au pont temoin et au convoyeur vanne.
    """
    bx_min, bx_max, by_min, by_max = cadre_z
    pr_conv, pr_tri, pr_uf, pr_rout, pr_pont = _choisir_distributeurs(liste_log, "conveyor")
    pr_ov = next((b for b in liste_log if b.id == "overflow-gate"), pr_uf)
    pr_junc = next((b for b in liste_log if b.id == "junction"), pr_conv)
    pr_arm = next((b for b in liste_log if b.id == "armored-conveyor"), pr_conv)
    pr_unl = next((b for b in liste_log if b.id == "unloader"), None)
    pr_vault = next((b for b in liste_log if b.id == "vault"), next((b for b in liste_log if b.id == "container"), None))
    pr_md = next((b for b in liste_log if b.id == "mass-driver"), None)
    pr_bat1 = next((b for b in liste_en if b.id == "battery" and b.taille() == 1), None)
    pr_node1 = next((b for b in liste_en if b.id == "power-node" and b.taille() == 1), None)

    if mode_liq and liste_liq:
        pr_cond, _, pr_lrt, _, pr_lpont = _choisir_distributeurs(liste_liq, "conduit")
    else:
        pr_cond, pr_lrt, pr_lpont = None, None, None
    pont_l_eff = pr_lpont if pr_lpont else pr_pont

    has_md = pr_md is not None

    def force_pose(px: int, py: int, pr_b: Bloc, dir_r: int = 0, val_cfg: str = "", role_f: str = ""):
        if pr_b is None or not (0 <= px < larg_g and 0 <= py < haut_g):
            return None
        plan_g.liberer_zone(px, py, pr_b.largeur, pr_b.hauteur, liste_posees)
        for dy in range(pr_b.hauteur):
            for dx in range(pr_b.largeur):
                occ = plan_g.cellules[py + dy][px + dx]
                if occ is not None:
                    if occ in registre_infra:
                        registre_infra.remove(occ)
                    plan_g.retirer(occ)
        inst = pr_b.cloner(x=px, y=py, rotation=dir_r, best_ammo=val_cfg, kind=role_f if role_f else pr_b.kind)
        plan_g.placer(inst, px, py)
        registre_infra.append(inst)
        return inst

    # Coordonnees cles des deux bandes laterales
    x_L_vault = bx_min          # col 2 (Vaults 3x3 en cols 2..4)
    x_L_md = bx_min + 1         # col 3 (Mass Drivers L1..LK 3x3 en cols 3..5)
    x_L_buf = bx_min + 3        # col 5 (zigzag feeder devant les Vaults)
    x_L_bus = bx_min + 4        # col 6 (bus vertical descendant)
    x_L_liq = bx_min + 5        # col 7 (colonne liquide montante + detours zigzag)

    x_R_bus = bx_max - 4        # col W-6 (bus vertical montant)
    x_R_store = bx_max - 3      # col W-5 (R1, Q1, R2, R3..RM, Vaults en cols W-5..W-3)

    yl_top = min(ens_liq) if (mode_liq and ens_liq) else by_max
    yl_bas = max(ens_liq) if (mode_liq and ens_liq) else (by_max - 2)

    # =========================================================================
    # 1. BANDE GAUCHE (cols 2..7) : Mass Drivers L1..LK + Vaults + Zigzag
    # =========================================================================
    left_mds = []
    left_vaults = []
    zigzag_detour_rows = set()

    # Haut-gauche (rows by_min .. by_min+3)
    if has_md:
        # L1 en (col 3..5, rows 2..4) + batteries/node en col 2 + batteries en row 5
        inst_l1 = force_pose(x_L_md, by_min, pr_md, 0, "", "mass_driver")
        if inst_l1:
            left_mds.append(inst_l1)
        if pr_bat1:
            force_pose(x_L_vault, by_min, pr_bat1, 0, "", "battery")
            force_pose(x_L_vault, by_min + 1, pr_bat1, 0, "", "battery")
            force_pose(x_L_vault, by_min + 2, pr_node1 or pr_bat1, 0, "", "node" if pr_node1 else "battery")
            for cx_b in range(x_L_vault, x_L_buf + 1):
                force_pose(cx_b, by_min + 3, pr_bat1, 0, "", "battery")
        # Entree dans L1 via overflow-gate en haut a droite de L1 (col 6, by_min)
        force_pose(x_L_bus, by_min, pr_ov or pr_conv, 3, "", "side_bus")
        # Col 6 descendante en armored-conveyor le long de la 1ere ligne (evite blocage lateral)
        for py_a in range(by_min + 1, min(yl_top, by_min + 5)):
            force_pose(x_L_bus, py_a, pr_arm, 3, "", "side_bus")
        cur_y_L = by_min + 4
    else:
        cur_y_L = by_min

    # Empilement dynamique de haut en bas jusqu'a by_max - 1 (pour TOUTE hauteur H)
    # Schema de repetition : Vault (+ zigzag 4 lignes) puis Mass Driver (3 lignes) si has_md,
    # ou Vault (+ zigzag 4 lignes) en continu si pas de mass-driver !
    # Sur H=38 (by_min=2, by_max=36) : on obtient exactement L1 (2..4), V (6..8), V (10..12), L2 (13..15),
    # V (16..18), V (20..22), L3 (24..26), V (27..29), L4 (31..33) !
    nb_v_consec = 0
    while cur_y_L + 2 < by_max:
        # Decide si on pose un Mass Driver gauche L_k ou un Vault (+ zigzag)
        pose_md_ici = False
        if has_md:
            # Aligne un MD gauche tous les ~9-11 lignes (pres des couloirs / intervalles reguliers)
            derniere_y_md = left_mds[-1].y if left_mds else -99
            reste_bas = (by_max - 1) - cur_y_L
            if (cur_y_L - derniere_y_md >= 10) or (reste_bas <= 5 and cur_y_L - derniere_y_md >= 7):
                pose_md_ici = True

        if pose_md_ici and cur_y_L + 3 <= by_max - 1:
            inst_lm = force_pose(x_L_md, cur_y_L, pr_md, 0, "", "mass_driver")
            if inst_lm:
                left_mds.append(inst_lm)
            if pr_bat1:
                for dy_b in range(3):
                    force_pose(x_L_vault, cur_y_L + dy_b, pr_bat1, 0, "", "battery")
            # Col 6 devant le Mass Driver (Q6 exact) : underflow-gate en haut + 2 jonctions
            force_pose(x_L_bus, cur_y_L, pr_uf or pr_conv, 3, "", "side_bus")
            force_pose(x_L_bus, cur_y_L + 1, pr_junc, 3, "", "side_bus")
            force_pose(x_L_bus, cur_y_L + 2, pr_junc, 3, "", "side_bus")
            cur_y_L += 3
            nb_v_consec = 0
        elif pr_vault and cur_y_L + pr_vault.hauteur <= by_max - 1:
            h_v = pr_vault.hauteur
            inst_vl = force_pose(x_L_vault, cur_y_L, pr_vault, 0, "", "storage")
            if inst_vl:
                left_vaults.append(inst_vl)
            # Motif ZIGZAG EXACT (Q6) garantissant la fluidite en face-a-face (BAC -> A) :
            #  - Row yv     : col5 = conv(<-), col6 = overflow-gate(v)
            #  - Row yv + 1 : col5 = unloader, col6 = junction
            #  - Row yv + 2 : col5 = conv(v),  col6 = conv(->), col7 = conv(v)
            #  - Row yv + 3 : col5 = conv(->), col6 = conv(v) [BAC->A!], col7 = conv(<-)
            if pr_unl and cur_y_L + h_v < by_max - 1 and h_v >= 3:
                force_pose(x_L_buf, cur_y_L, pr_conv, 2, "", "storage_io")
                force_pose(x_L_bus, cur_y_L, pr_ov or pr_conv, 3, "", "side_bus")

                force_pose(x_L_buf, cur_y_L + 1, pr_unl, 3, "", "storage_io")
                force_pose(x_L_bus, cur_y_L + 1, pr_junc, 3, "", "side_bus")

                force_pose(x_L_buf, cur_y_L + 2, pr_conv, 3, "", "storage_io")
                force_pose(x_L_bus, cur_y_L + 2, pr_conv, 0, "", "side_bus")
                # Detour 2 cases en col 7 (uniquement si pas sur un couloir de liquide ou muni d'un bridge-conduit)
                obs_tmp = (yc_actifs - {by_min, by_max - 1}) | zigzag_detour_rows | {cur_y_L + 2, cur_y_L + 3}
                run_obs = 0
                for dy_chk in range(-3, 5):
                    if (cur_y_L + 2 + dy_chk) in obs_tmp:
                        run_obs += 1
                    else:
                        if run_obs >= 4:
                            break
                        run_obs = 0
                if (cur_y_L + 2) not in (ens_liq | yc_actifs) and (cur_y_L + 3) not in (ens_liq | yc_actifs) and run_obs < 4:
                    force_pose(x_L_liq, cur_y_L + 2, pr_conv, 3, "", "side_bus")
                    force_pose(x_L_liq, cur_y_L + 3, pr_conv, 2, "", "side_bus")
                    zigzag_detour_rows.add(cur_y_L + 2)
                    zigzag_detour_rows.add(cur_y_L + 3)
                else:
                    force_pose(x_L_bus, cur_y_L + 2, pr_conv, 3, "", "side_bus")

                force_pose(x_L_buf, cur_y_L + 3, pr_conv, 0, "", "storage_io")
                force_pose(x_L_bus, cur_y_L + 3, pr_conv, 3, "", "side_bus")
                # Batteries sous le vault en cols 2..4 sur la ligne yv+3
                if pr_bat1:
                    for cx_b in range(x_L_vault, x_L_buf):
                        force_pose(cx_b, cur_y_L + 3, pr_bat1, 0, "", "battery")
                cur_y_L += 4
            else:
                for dy_v in range(h_v):
                    force_pose(x_L_bus, cur_y_L + dy_v, pr_ov if dy_v == 0 else pr_conv, 3, "", "side_bus")
                cur_y_L += h_v
            nb_v_consec += 1
        else:
            force_pose(x_L_bus, cur_y_L, pr_conv, 3, "", "side_bus")
            cur_y_L += 1

    # Completer la colonne x_L_bus jusqu'a la ligne de retour bas (by_max - 1)
    for py_b in range(by_min, by_max - 1):
        if plan_g.cellules[py_b][x_L_bus] is None:
            force_pose(x_L_bus, py_b, pr_conv, 3, "", "side_bus")
    # Coin bas-gauche : tourne vers la droite (rot=0) sur by_max - 1
    force_pose(x_L_bus, by_max - 1, pr_conv, 0, "", "side_bus")

    explicit_bridge_links = []

    # =========================================================================
    # 2. COLONNE LIQUIDE GAUCHE (col 7 = x_L_liq) avec ponts par-dessus les croisements
    # =========================================================================
    if mode_liq and ens_liq and pr_cond:
        # Entree liquide externe en bas a travers le mur (Q4C)
        if haut_g > by_max and pont_l_eff:
            force_pose(x_L_liq, haut_g - 1, pont_l_eff, 1, "", "bridge_io")
            force_pose(x_L_liq, yl_bas, pont_l_eff, 1, "", "bridge_io")
            explicit_bridge_links.append({
                "id": pont_l_eff.id, "rotation": 1,
                "from_xy": [x_L_liq, haut_g - 1], "to_xy": [x_L_liq, yl_bas]
            })

        obstacles_liq = (yc_actifs - {by_min, by_max - 1}) | zigzag_detour_rows
        py_l = yl_bas
        while py_l >= yl_top:
            if py_l in obstacles_liq:
                py_l -= 1
                continue
            # Si la case juste au-dessus est un obstacle (1 a 3 cases), saute avec bridge-conduit -> bridge-conduit
            # Note : la case d'atterrissage reste toujours un bridge-conduit (qui alimente aussi le couloir liquide lateral)
            # et peut immediatement servir de point de depart si un autre obstacle suit juste au-dessus !
            if py_l - 1 >= yl_top and (py_l - 1) in obstacles_liq and pont_l_eff:
                y_atterr = py_l - 1
                while y_atterr >= yl_top and y_atterr in obstacles_liq:
                    y_atterr -= 1
                if y_atterr >= yl_top and (py_l - y_atterr) <= 4:
                    force_pose(x_L_liq, py_l, pont_l_eff, 1, "", "bridge_io")
                    force_pose(x_L_liq, y_atterr, pont_l_eff, 1, "", "bridge_io")
                    explicit_bridge_links.append({
                        "id": pont_l_eff.id, "rotation": 1,
                        "from_xy": [x_L_liq, py_l], "to_xy": [x_L_liq, y_atterr]
                    })
                    py_l = y_atterr if (y_atterr - 1 >= yl_top and (y_atterr - 1) in obstacles_liq) else (y_atterr - 1)
                    continue
            if py_l in ens_liq:
                if plan_g.cellules[py_l][x_L_liq] is None or plan_g.cellules[py_l][x_L_liq].kind != "bridge_io":
                    force_pose(x_L_liq, py_l, pr_lrt or pr_cond, 1, "", "liquid_trunk")
            else:
                if plan_g.cellules[py_l][x_L_liq] is None:
                    force_pose(x_L_liq, py_l, pr_cond, 1, "", "liquid_trunk")
            py_l -= 1

        # Couloirs horizontaux de liquide de x_L_liq+1 jusqu'a x_R_bus-1
        for lig_l in sorted(ens_liq):
            for px_l in range(x_L_liq + 1, x_R_bus):
                if plan_g.cellules[lig_l][px_l] is None:
                    force_pose(px_l, lig_l, pr_cond, 0, "", "conduit")
            _densifier_par_ponts(plan_g, {lig_l}, x_L_liq + 1, x_R_bus - 1, pont_l_eff, registre_infra)

    # =========================================================================
    # 3. BANDE DROITE (cols W-6 .. W-3) : R1, Q1, R2 (export), R3..RM, Vaults & Bus montant
    # =========================================================================
    right_receivers = []  # R1 (si present), R3, R4, ..., RM (tous sauf R2)
    r1_block = None
    r2_export_block = None
    r3_block = None
    valve_conveyor = None
    bridge_temoin = None

    # Haut-droite : R1 (by_min+1..by_min+3), Q1 (by_min+4..by_min+6), R2 export (by_min+7..by_min+9)
    y_r1 = by_min + 1
    y_q1 = y_r1 + 3
    y_r2 = y_q1 + 3

    if has_md and y_r2 + 3 <= by_max - 2:
        r1_block = force_pose(x_R_store, y_r1, pr_md, 2, "", "mass_driver")
        if r1_block:
            right_receivers.append(r1_block)

        # Patch Q1 (3x3 entre R1 et R2) : 2 convoyeurs a gauche + 7 batteries (Q1 confirme !)
        force_pose(x_R_store, y_q1, pr_conv, 2, "", "side_bus")                     # sortie R1 vers x_R_bus
        valve_conveyor = force_pose(x_R_store, y_q1 + 2, pr_conv, 0, "", "valve")   # vanne vers R2 (pilotee par processeur)
        if pr_bat1:
            for dy_q in range(3):
                for dx_q in range(3):
                    if not (dx_q == 0 and dy_q in (0, 2)):
                        force_pose(x_R_store + dx_q, y_q1 + dy_q, pr_bat1, 0, "", "battery")

        # R2 (exportateur de surplus)
        r2_export_block = force_pose(x_R_store, y_r2, pr_md, 0, "", "mass_driver_export")
        cur_y_R = y_r2 + 4  # 1 ligne libre pour couloir horizontal y_r2+3 si besoin
    else:
        # Mode sans mass-driver : Vaults empiles a droite + sortie trop-plein murale pilotee par processeur !
        if pr_vault and y_r1 + pr_vault.hauteur <= by_max - 4:
            force_pose(x_R_store, y_r1, pr_vault, 0, "", "storage")
        max_proc_range = max((p.portee for p in liste_logique), default=0.0)
        if 0.0 < max_proc_range < 15.0:
            # Si seul micro-processor (portee 10) est fabricable, rapproche la vanne murale du pont temoin !
            y_valve_alt = max(by_min + 4, by_max - 10)
        else:
            y_valve_alt = min(by_max - 5, y_q1 + 2)
        valve_conveyor = force_pose(x_R_store, y_valve_alt, pr_conv, 0, "", "valve")
        if pr_pont:
            force_pose(x_R_store + 1, y_valve_alt, pr_pont, 0, "", "bridge_io")
            if larg_g - 1 > x_R_store + 1:
                force_pose(larg_g - 1, y_valve_alt, pr_pont, 0, "", "bridge_io")
                explicit_bridge_links.append({
                    "id": pr_pont.id, "rotation": 0,
                    "from_xy": [x_R_store + 1, y_valve_alt], "to_xy": [larg_g - 1, y_valve_alt]
                })
        cur_y_R = y_valve_alt + 2

    # Empilement dynamique sous R2 (de cur_y_R jusqu'a by_max - 1) : R3, Vaults, R4, ..., R_last
    if has_md and cur_y_R + 3 <= by_max - 1:
        r3_block = force_pose(x_R_store, cur_y_R, pr_md, 2, "", "mass_driver")
        if r3_block:
            right_receivers.append(r3_block)
        # Chaine Q2 exacte en col x_R_bus devant R2 et R3 : 3 jonctions haut, 1 underflow milieu, 3 jonctions bas !
        for py_j in range(y_r2, y_r2 + 3):
            force_pose(x_R_bus, py_j, pr_junc, 1, "", "side_bus")
        force_pose(x_R_bus, y_r2 + 3, pr_uf or pr_ov, 1, "", "side_bus")
        for py_j in range(cur_y_R, cur_y_R + 3):
            force_pose(x_R_bus, py_j, pr_junc, 1, "", "side_bus")
        cur_y_R += 3

    # Reserve le bas-droite (rows by_max-4 .. by_max-2) pour R_last si has_md
    y_r_last = (by_max - 4) if (has_md and (by_max - 4) >= cur_y_R + 3) else by_max
    if has_md and y_r_last < by_max:
        r_last_inst = force_pose(x_R_store, y_r_last, pr_md, 2, "", "mass_driver")
    else:
        r_last_inst = None

    # Entre cur_y_R et y_r_last : alterne Vaults (3x3) + chaine Q3 et Mass Drivers recepteurs intermediaires (R4...)
    nb_vault_r_depuis_md = 0
    while cur_y_R + 3 <= y_r_last:
        reste_avant_last = y_r_last - cur_y_R
        if has_md and nb_vault_r_depuis_md >= 2 and reste_avant_last >= 6:
            inst_rm = force_pose(x_R_store, cur_y_R, pr_md, 2, "", "mass_driver")
            if inst_rm:
                right_receivers.append(inst_rm)
            for dy_r in range(3):
                force_pose(x_R_bus, cur_y_R + dy_r, pr_junc if dy_r != 1 else (pr_uf or pr_junc), 1, "", "side_bus")
            cur_y_R += 3
            nb_vault_r_depuis_md = 0
        elif pr_vault and cur_y_R + pr_vault.hauteur <= y_r_last:
            force_pose(x_R_store, cur_y_R, pr_vault, 0, "", "storage")
            cur_y_R += pr_vault.hauteur
            nb_vault_r_depuis_md += 1
        else:
            break

    if r_last_inst:
        right_receivers.append(r_last_inst)

    # Chaine Q3 exacte (de bas en haut) devant les Vaults de droite en x_R_bus :
    # junction -> underflow-gate -> conv(↑) -> 4 bridge-conveyor(↑) -> conv(↑)
    y_q3_top = (r3_block.y + 3) if r3_block else (y_r2 + 2)
    y_q3_bot = y_r_last - 1
    if y_q3_bot - y_q3_top >= 7 and pr_pont:
        # Aligne Q3 pour qu'aucun couloir horizontal ne soit bloque par un simple convoyeur :
        # de bas en haut : junction, underflow-gate, conv(↑), 4x bridge-conveyor(↑), conv(↑)
        if (y_q3_bot - 2) in yc_actifs and (y_q3_bot - 1) > y_q3_top + 6:
            y_q3_bot -= 1
        force_pose(x_R_bus, y_q3_bot, pr_junc, 1, "", "side_bus")
        force_pose(x_R_bus, y_q3_bot - 1, pr_uf or pr_ov, 1, "", "side_bus")
        force_pose(x_R_bus, y_q3_bot - 2, pr_conv, 1, "", "side_bus")
        q3_br_ys = []
        for k_br in range(4):
            y_b = y_q3_bot - 3 - k_br
            if y_b >= y_q3_top:
                force_pose(x_R_bus, y_b, pr_pont, 1, "", "side_bus")
                q3_br_ys.append(y_b)
        for idx_qb in range(len(q3_br_ys) - 1):
            explicit_bridge_links.append({
                "id": pr_pont.id, "rotation": 1,
                "from_xy": [x_R_bus, q3_br_ys[idx_qb]], "to_xy": [x_R_bus, q3_br_ys[idx_qb + 1]]
            })
        if y_q3_bot - 7 >= y_q3_top:
            force_pose(x_R_bus, y_q3_bot - 7, pr_conv, 1, "", "side_bus")

    # Entree externe en bas-droite a travers le mur (Q4) + Tete de pont temoin (fleche rouge de l'utilisateur)
    if haut_g > by_max and pr_pont:
        force_pose(x_R_bus, haut_g - 1, pr_pont, 1, "", "bridge_io")
        bridge_temoin = force_pose(x_R_bus, by_max - 1, pr_pont, 1, "", "bridge_temoin")
        explicit_bridge_links.append({
            "id": pr_pont.id, "rotation": 1,
            "from_xy": [x_R_bus, haut_g - 1], "to_xy": [x_R_bus, by_max - 1]
        })
        if y_r_last < by_max:
            force_pose(x_R_bus, by_max - 2, pr_conv, 1, "", "side_bus")
            force_pose(x_R_bus, by_max - 3, pr_uf or pr_conv, 1, "", "side_bus")
    else:
        bridge_temoin = force_pose(x_R_bus, by_max - 1, pr_pont or pr_conv, 1, "", "bridge_temoin")

    # Completer la colonne montante x_R_bus de by_max-2 jusqu'a by_min
    for py_r in range(by_max - 2, by_min, -1):
        if plan_g.cellules[py_r][x_R_bus] is None:
            est_couloir = (py_r in yc_actifs)
            force_pose(x_R_bus, py_r, (pr_ov or pr_uf) if est_couloir else pr_conv, 1, "", "side_bus")
    # Coin haut-droite : tourne a gauche (rot=2) sur la ligne by_min
    force_pose(x_R_bus, by_min, pr_conv, 2, "", "side_bus")

    # =========================================================================
    # 4. COULOIRS HORIZONTAUX DE MUNITIONS (de x_R_bus-1 vers x_L_bus, sautant x_L_liq)
    # =========================================================================
    plusieurs_a = len(set(map_ammo_yc.values())) > 1 or len(duo_ammo) > 1
    for lig_a in sorted(yc_actifs):
        if lig_a == by_max - 1:
            # Ligne basse de retour : de x_L_bus+1 jusqu'a x_R_bus-1 (vers la droite rot=0 -> rejoint le pont d'entree)
            # Note : le pont de liquide (x_L_liq, haut_g-1) -> (x_L_liq, yl_bas=by_max-2) saute proprement par-dessus by_max-1 !
            for px_a in range(x_L_bus + 1, x_R_bus):
                if plan_g.cellules[lig_a][px_a] is None:
                    force_pose(px_a, lig_a, pr_conv, 0, "", "conveyor")
            _densifier_par_ponts(plan_g, {lig_a}, x_L_bus + 1, x_R_bus - 1, pr_pont, registre_infra)
            continue

        # Couloir standard droite -> gauche (rot=2)
        doit_filtrer = (lig_a != by_min and plusieurs_a and lig_a in map_ammo_yc and pr_tri is not None)
        x_depart_h = x_R_bus - 1
        if doit_filtrer:
            force_pose(x_depart_h, lig_a, pr_tri, 2, map_ammo_yc[lig_a], "storage_io")
            x_depart_h -= 1
        x_fin_h = (x_L_bus + 1) if lig_a == by_min else (x_L_liq + 1)
        for px_a in range(x_depart_h, x_fin_h - 1, -1):
            if plan_g.cellules[lig_a][px_a] is None:
                force_pose(px_a, lig_a, pr_conv, 2, "", "conveyor")
        _densifier_par_ponts(plan_g, {lig_a}, x_fin_h, x_depart_h, pr_pont, registre_infra)

        # Sur lig_a >= yl_top, la colonne liquide col 7 saute par-dessus lig_a via bridge-conduit :
        # on pose donc un convoyeur (<-) en (x_L_liq, lig_a) pour entrer proprement dans col 6 (x_L_bus) sans aucune coupure !
        if mode_liq and ens_liq and lig_a >= yl_top:
            force_pose(x_L_liq, lig_a, pr_conv, 2, "", "conveyor")

    # =========================================================================
    # 5. CALCUL DES LIAISONS CROISEES HOMOGENES DES MASS DRIVERS (L1..LK -> R_last..R1/R3)
    # =========================================================================
    # Verifie si la travée du haut (adjacente a by_min) consomme des munitions solides (ex: pas que des meltdown)
    top_row_needs_ammo = False
    for px_t in range(x_L_liq, x_R_bus):
        occ_top = plan_g.cellules[by_min + 1][px_t] if (by_min + 1) < haut_g else None
        if occ_top is not None and occ_top.type == "turret" and occ_top.best_ammo not in ("", "power"):
            top_row_needs_ammo = True
            break

    md_links = []
    if has_md and left_mds and right_receivers:
        receivers_eligibles = list(right_receivers)
        if not top_row_needs_ammo and r1_block in receivers_eligibles and len(receivers_eligibles) > 1:
            receivers_eligibles = [r for r in receivers_eligibles if r is not r1_block]
        # Ordre inverse : L1 -> R_last, L2 -> R_last-1, ..., LK -> R1 (ou R3 si top row power-only)
        n_L = len(left_mds)
        n_R = len(receivers_eligibles)
        for idx_l, md_src in enumerate(left_mds):
            if idx_l == n_L - 1 and not top_row_needs_ammo and r3_block is not None:
                md_dst = r3_block
            elif idx_l < n_R:
                md_dst = receivers_eligibles[n_R - 1 - idx_l]
            else:
                md_dst = receivers_eligibles[idx_l % n_R]
            md_links.append({
                "from_label": f"L{idx_l + 1}",
                "from_xy": [md_src.x, md_src.y],
                "to_xy": [md_dst.x, md_dst.y],
                "top_row_needs_ammo": top_row_needs_ammo,
            })

    # =========================================================================
    # 6. PLACEMENT DU PROCESSEUR DE REGULATION DE TROP-PLEIN (bridge_temoin -> valve_conveyor)
    #    Strictement conditionne aux processeurs fabricables (liste_logique) + liquide pour hyper-processor !
    # =========================================================================
    proc_info = None
    if liste_logique and valve_conveyor is not None and bridge_temoin is not None:
        vx_c, vy_c = valve_conveyor.x + 0.5, valve_conveyor.y + 0.5
        bx_c, by_c = bridge_temoin.x + 0.5, bridge_temoin.y + 0.5
        mid_x, mid_y = (vx_c + bx_c) / 2.0, (vy_c + by_c) / 2.0
        dist_req = max(math.hypot(mid_x - vx_c, mid_y - vy_c), math.hypot(mid_x - bx_c, mid_y - by_c))

        # Essaie uniquement les processeurs fabricables ayant une portee suffisante (du plus compact au plus grand)
        cands_proc = sorted(
            [p for p in liste_logique if p.portee >= dist_req + 0.5],
            key=lambda p: (0 if p.id == "micro-processor" else (1 if p.id == "logic-processor" else 2), p.portee)
        )
        ix_g, ix_d, iy_h, iy_b = _zone_interieure_tourelles(cadre_z, larg_g, haut_g, mode_liq, True)
        lignes_interdites = yc_actifs | ens_liq

        meill_choix = None
        for pr_proc in cands_proc:
            meill_pos = None
            meill_pen = 1e18
            for py_p in range(iy_h, iy_b - pr_proc.hauteur + 1):
                if any((py_p + dy) in lignes_interdites for dy in range(pr_proc.hauteur)):
                    continue
                if not _processeur_compatible_case(pr_proc, py_p, mode_liq, ens_liq):
                    continue
                for px_p in range(max(ix_g, ix_d - 18), ix_d - pr_proc.largeur + 1):
                    mx_p, my_p = px_p + pr_proc.largeur / 2.0, py_p + pr_proc.hauteur / 2.0
                    if math.hypot(mx_p - vx_c, my_p - vy_c) > pr_proc.portee - 0.5:
                        continue
                    if math.hypot(mx_p - bx_c, my_p - by_c) > pr_proc.portee - 0.5:
                        continue
                    pen = 0.0
                    interdit = False
                    vus_ec = set()
                    for dy_p in range(pr_proc.hauteur):
                        for dx_p in range(pr_proc.largeur):
                            occ = plan_g.cellules[py_p + dy_p][px_p + dx_p]
                            if occ is not None:
                                if occ.type in ("soin", "logistique", "liquide", "protection", "logique") or occ.kind in ("node", "mass_driver", "storage"):
                                    interdit = True
                                    break
                                if id(occ) not in vus_ec:
                                    vus_ec.add(id(occ))
                                    if occ.type == "turret":
                                        pen += (5000.0 if occ.largeur == 4 else occ.dps_reel)
                                    else:
                                        pen += 5.0
                        if interdit:
                            break
                    if not interdit:
                        pen += math.hypot(mx_p - mid_x, my_p - mid_y) * 2.0
                        if pen < meill_pen:
                            meill_pen = pen
                            meill_pos = (px_p, py_p)
            if meill_pos is not None:
                meill_choix = (pr_proc, meill_pos)
                break

        if meill_choix is not None:
            pr_proc, meill_pos = meill_choix
            inst_proc = force_pose(meill_pos[0], meill_pos[1], pr_proc, 0, "", "processor")
            if inst_proc:
                proc_info = {
                    "processor_id": inst_proc.id,
                    "processor_xy": [inst_proc.x, inst_proc.y],
                    "links": [
                        {"name": "bridge1", "id": bridge_temoin.id, "xy": [bridge_temoin.x, bridge_temoin.y]},
                        {"name": "conveyor1", "id": valve_conveyor.id, "xy": [valve_conveyor.x, valve_conveyor.y]},
                    ],
                    "threshold_items": 6,
                    "mlog": (
                        "sensor count bridge1 @totalItems\n"
                        "op greaterThanEq open count 6\n"
                        "control enabled conveyor1 open 0 0 0\n"
                    ),
                }

    plan_g.meta["side_bus_mode"] = True
    plan_g.meta["has_mass_driver"] = has_md
    plan_g.meta["mass_driver_links"] = md_links
    plan_g.meta["overflow_exporter_xy"] = [r2_export_block.x, r2_export_block.y] if r2_export_block else None
    plan_g.meta["overflow_processor"] = proc_info
    plan_g.meta["explicit_bridge_links"] = explicit_bridge_links


def _placer_processeurs_overrange(plan_g: Grille, liste_posees: list, liste_logique: list,
                                  cadre_z: Tuple[int, int, int, int], larg_g: int, haut_g: int,
                                  mode_liq: bool, yc_actifs: set, ens_liq: set,
                                  use_side_bus: bool, registre_infra: list) -> list:
    """
    Place 1 a 3 processeurs dedies au tir anticipe hors-portee (Over-Range Targeting) :
      - Strictement conditionne aux processeurs fabricables (liste_logique filtre par les ressources en parametre).
      - Privilegie logic-processor (2x2, portee 22, sans cryofluide) par defaut,
        bascule sur hyper-processor (3x3, portee 42, colle a un couloir liquide) sur tres grandes grilles si fabricable,
        ou sur micro-processor (1x1, portee 10) si seul ce dernier est fabricable.
      - Choisit pour chaque processeur la tourelle radar ayant la portee nord maximale (ex: foreshadow),
        et lie uniquement les tourelles balistiques eligibles que ce radar peut detecter en avance.
      - Ne detruit JAMAIS de bloc de soin, logistique, liquide, energie ou tourelle >= 3x3.
    """
    plan_g.meta["fabricable_processors"] = [p.id for p in liste_logique]
    plan_g.meta["overrange_processors"] = []
    if not liste_logique or not liste_posees:
        return []

    eligibles = [t for t in liste_posees if t.id in TOURELLES_OVERRANGE_BONUS]
    if len(eligibles) < 2:
        return []

    ix_g, ix_d, iy_h, iy_b = _zone_interieure_tourelles(cadre_z, larg_g, haut_g, mode_liq, use_side_bus)
    lignes_interdites = yc_actifs | ens_liq

    if max(larg_g, haut_g) >= 48 and mode_liq and ens_liq:
        ordre_pref = ["hyper-processor", "logic-processor", "micro-processor"]
    else:
        ordre_pref = ["logic-processor", "micro-processor", "hyper-processor"]
    procs_tries = [p for pid in ordre_pref for p in liste_logique if p.id == pid]
    if not procs_tries:
        return []

    seul_micro = (len(procs_tries) == 1 and procs_tries[0].id == "micro-processor")
    max_procs = 3 if (seul_micro and max(larg_g, haut_g) >= 34) else 2
    min_couv_proc = 2 if seul_micro else 3

    couvertes_ids = set()
    procs_poses_meta = []
    ajouts = []

    for _ in range(max_procs):
        restantes = [t for t in eligibles if id(t) not in couvertes_ids]
        if len(restantes) < min_couv_proc:
            break
        if len(couvertes_ids) >= math.ceil(0.85 * len(eligibles)):
            break

        meill_cand = None
        meill_score = -1e18

        for pr_proc in procs_tries:
            pw, ph = pr_proc.largeur, pr_proc.hauteur
            ray_p = pr_proc.portee - 0.5
            ray_sq = ray_p * ray_p
            pas_x = 1 if pw == 1 else 2

            for py_p in range(iy_h, iy_b - ph + 1):
                if any((py_p + dy) in lignes_interdites for dy in range(ph)):
                    continue
                if not _processeur_compatible_case(pr_proc, py_p, mode_liq, ens_liq):
                    continue
                for px_p in range(ix_g, ix_d - pw + 1, pas_x):
                    interdit = False
                    ecrasees = []
                    vus_ec = set()
                    pen_ecrase = 0.0
                    for dy_p in range(ph):
                        for dx_p in range(pw):
                            occ = plan_g.cellules[py_p + dy_p][px_p + dx_p]
                            if occ is not None:
                                if (occ.type in ("soin", "logistique", "liquide", "protection", "logique")
                                        or occ.kind in ("node", "mass_driver", "storage")
                                        or occ.id in ("tsunami", "wave")
                                        or (occ.type == "turret" and occ.largeur >= 3)):
                                    interdit = True
                                    break
                                if id(occ) not in vus_ec:
                                    vus_ec.add(id(occ))
                                    ecrasees.append(occ)
                                    if occ.type == "turret":
                                        pen_ecrase += 1400.0 + occ.dps_reel
                                    else:
                                        pen_ecrase += 10.0
                        if interdit:
                            break
                    if interdit:
                        continue

                    mx_p, my_p = px_p + pw / 2.0, py_p + ph / 2.0
                    ids_ec = {id(o) for o in ecrasees}

                    t_a_portee = [
                        t for t in liste_posees
                        if id(t) not in ids_ec
                        and ((t.x + t.largeur / 2.0) - mx_p) ** 2 + ((t.y + t.hauteur / 2.0) - my_p) ** 2 <= ray_sq
                    ]
                    if len(t_a_portee) < min_couv_proc + 1:
                        continue
                    radar_t = min(
                        t_a_portee,
                        key=lambda t: (0 if (t.targets_air and t.targets_ground) else 1, round((t.y + t.hauteur / 2.0) - t.portee, 2), -t.portee)
                    )
                    radar_north = (radar_t.y + radar_t.hauteur / 2.0) - radar_t.portee

                    t_liees = [
                        t for t in restantes
                        if id(t) not in ids_ec and t is not radar_t
                        and ((t.x + t.largeur / 2.0) - mx_p) ** 2 + ((t.y + t.hauteur / 2.0) - my_p) ** 2 <= ray_sq
                        and (radar_t.portee > t.portee + 0.5 or radar_north < ((t.y + t.hauteur / 2.0) - t.portee) - 1.5)
                    ]
                    if len(t_liees) < min_couv_proc:
                        continue
                    if any(o.type == "turret" for o in ecrasees) and len(t_liees) < 5:
                        continue

                    bonus_type = 180.0 if pr_proc.id == "logic-processor" else (120.0 if pr_proc.id == "micro-processor" else 90.0)
                    sc = len(t_liees) * 420.0 + bonus_type - pen_ecrase - (pw * ph) * 25.0
                    if sc > meill_score:
                        meill_score = sc
                        meill_cand = (pr_proc, px_p, py_p, radar_t, t_liees, ecrasees)

            if meill_cand is not None and not any(o.type == "turret" for o in meill_cand[5]):
                break

        if meill_cand is None:
            break

        pr_proc, px_p, py_p, radar_t, t_liees, ecrasees = meill_cand
        for occ_e in ecrasees:
            plan_g.retirer(occ_e)
            if occ_e in liste_posees:
                liste_posees.remove(occ_e)
            if occ_e in registre_infra:
                registre_infra.remove(occ_e)
        inst_p = pr_proc.cloner(x=px_p, y=py_p, rotation=0, kind="processor_overrange")
        plan_g.placer(inst_p, px_p, py_p)
        registre_infra.append(inst_p)
        ajouts.append(inst_p)

        for t_ok in t_liees:
            couvertes_ids.add(id(t_ok))

        radar_link_name = f"{radar_t.id.replace('-', '')}1"
        bonus_max = max(TOURELLES_OVERRANGE_BONUS.get(t.id, 3.5) for t in t_liees)
        has_air_only = any(t.id == "scatter" for t in t_liees)
        mlog_code = _generer_mlog_overrange(radar_link_name, bonus_max, has_air_only)

        compteur_noms = defaultdict(int)
        compteur_noms[radar_t.id] += 1
        liens_export = [{
            "role": "radar",
            "name": radar_link_name,
            "id": radar_t.id,
            "xy": [radar_t.x, radar_t.y],
            "range": radar_t.portee,
        }]
        for t_l in t_liees:
            compteur_noms[t_l.id] += 1
            liens_export.append({
                "role": "turret",
                "name": f"{t_l.id.replace('-', '')}{compteur_noms[t_l.id]}",
                "id": t_l.id,
                "xy": [t_l.x, t_l.y],
                "range": t_l.portee,
                "overrange_bonus": TOURELLES_OVERRANGE_BONUS.get(t_l.id, 3.5),
            })

        procs_poses_meta.append({
            "index": len(procs_poses_meta) + 1,
            "processor_id": inst_p.id,
            "processor_xy": [inst_p.x, inst_p.y],
            "processor_range": inst_p.portee,
            "radar": {"id": radar_t.id, "xy": [radar_t.x, radar_t.y], "range": radar_t.portee},
            "nb_linked_turrets": len(t_liees),
            "max_bonus_tiles": bonus_max,
            "links": liens_export,
            "mlog": mlog_code,
        })

    plan_g.meta["overrange_processors"] = procs_poses_meta
    return ajouts


def _placer_batteries_4s(plan_g: Grille, liste_en: list, cadre_z: Tuple[int, int, int, int],
                         liste_posees: list, lig_exclues: set, ix_g: int, ix_d: int) -> list:
    pr_bat1 = next((b for b in liste_en if b.kind == "battery" and b.taille() == 1), None)
    if not pr_bat1:
        return []
    bx_min, bx_max, by_min, by_max = cadre_z
    ajouts_b = []
    for py in range(by_max - 2, by_min + 4, -1):
        if py in lig_exclues:
            continue
        for px in range(ix_g, ix_d):
            if plan_g.peut_placer(pr_bat1, px, py):
                inst_b1 = pr_bat1.cloner(x=px, y=py, kind="battery")
                plan_g.placer(inst_b1, px, py)
                ajouts_b.append(inst_b1)
    return ajouts_b


def _placer_energie_connectee(plan_g: Grille, liste_en: list,
                              cadre_z: Tuple[int, int, int, int], liste_posees: list,
                              dispo_t: list, lig_exclues: set,
                              lim_cible_y: int = -8, use_side_bus: bool = False) -> list:
    dispo_nodes = [e for e in liste_en if e.kind == "node"]
    if not dispo_nodes:
        return []
    pr_petit = next((e for e in dispo_nodes if e.id == "power-node"), next(iter(dispo_nodes)))
    pr_grand = next((e for e in dispo_nodes if e.id == "power-node-large"), pr_petit)
    pr_tour = next((e for e in dispo_nodes if e.id == "surge-tower"), pr_grand)
    pr_bat1 = next((e for e in liste_en if e.id == "battery"), None)
    bx_min, bx_max, by_min, by_max = cadre_z
    cols_excl = {bx_min + 4, bx_min + 5, bx_max - 4} if use_side_bus else {bx_min, bx_min + 1, bx_max - 1}
    ajouts_n = []

    def tenter_pose_node(pr_n: Bloc, px: int, py: int, niv_ecrase: int = 0):
        larg_n, haut_n = pr_n.largeur, pr_n.hauteur
        if px < bx_min or px + larg_n > bx_max or py < by_min or py + haut_n > by_max:
            return None
        if any((py + dy) in lig_exclues for dy in range(haut_n)) or any((px + dx) in cols_excl for dx in range(larg_n)):
            return None
        if plan_g.peut_placer(pr_n, px, py):
            inst_n = pr_n.cloner(x=px, y=py, kind="node")
            plan_g.placer(inst_n, px, py)
            return inst_n
        if niv_ecrase >= 1:
            cibles_ecr = []
            vus_ecr = set()
            for dy in range(haut_n):
                for dx in range(larg_n):
                    occ = plan_g.cellules[py + dy][px + dx]
                    if occ is not None:
                        est_bat1 = (occ.kind == "battery" and occ.taille() == 1)
                        if not est_bat1:
                            if occ.type != "turret" or occ.targets_air or occ.taille() > 1 or niv_ecrase == 1:
                                return None
                        if id(occ) not in vus_ecr:
                            vus_ecr.add(id(occ))
                            cibles_ecr.append(occ)
            for v in cibles_ecr:
                plan_g.retirer(v)
                if v in liste_posees:
                    liste_posees.remove(v)
            inst_n = pr_n.cloner(x=px, y=py, kind="node")
            plan_g.placer(inst_n, px, py)
            return inst_n
        return None

    clients_elec = []
    liste_bats = []
    sources_n = []
    vus_id = set()
    for py in range(plan_g.hauteur):
        for px in range(plan_g.largeur):
            occ = plan_g.cellules[py][px]
            if occ is not None and id(occ) not in vus_id:
                vus_id.add(id(occ))
                if occ.kind == "node":
                    sources_n.append(occ)
                elif occ.consomme_energie or occ.type == "soin":
                    clients_elec.append(occ)
                elif occ.kind == "battery":
                    liste_bats.append(occ)

    bats_vues = set()
    for idx_i, b_a in enumerate(liste_bats):
        if idx_i not in bats_vues:
            clients_elec.append(b_a)
            file_q = [idx_i]
            bats_vues.add(idx_i)
            while file_q:
                id_cur = file_q.pop(0)
                b_cur = liste_bats[id_cur]
                for idx_j, b_b in enumerate(liste_bats):
                    if idx_j not in bats_vues and (abs(b_cur.x - b_b.x) + abs(b_cur.y - b_b.y) <= max(b_cur.largeur, b_b.largeur)):
                        bats_vues.add(idx_j)
                        file_q.append(idx_j)

    cpt_liens = defaultdict(int)
    for cl in clients_elec:
        mil_x = cl.x + cl.largeur / 2.0
        mil_y = cl.y + cl.hauteur / 2.0
        n_dispo = next((nd for nd in sources_n if cpt_liens[id(nd)] < nd.max_links - 2 and ((nd.x + nd.largeur / 2.0) - mil_x) ** 2 + ((nd.y + nd.hauteur / 2.0) - mil_y) ** 2 <= nd.laser_range ** 2), None)
        if n_dispo:
            cpt_liens[id(n_dispo)] += 1
            continue
        est_pose = False
        for niv in (0, 1, 2):
            for pr_n in (pr_petit, pr_grand):
                ray_n = pr_n.laser_range
                r_sq = ray_n * ray_n
                for py in range(max(by_min, int(mil_y - ray_n)), min(by_max, int(mil_y + ray_n) + 1)):
                    for px in range(max(bx_min, int(mil_x - ray_n)), min(bx_max, int(mil_x + ray_n) + 1)):
                        if ((px + pr_n.largeur / 2.0) - mil_x) ** 2 + ((py + pr_n.hauteur / 2.0) - mil_y) ** 2 <= r_sq:
                            nouv_n = tenter_pose_node(pr_n, px, py, niv)
                            if nouv_n:
                                sources_n.append(nouv_n)
                                ajouts_n.append(nouv_n)
                                cpt_liens[id(nouv_n)] += 1
                                est_pose = True
                                break
                    if est_pose:
                        break
                if est_pose:
                    break
            if est_pose:
                break

    for _ in range(30):
        if len(sources_n) <= 1:
            break
        graphe_n = {idx: [] for idx in range(len(sources_n))}
        for i_a, na in enumerate(sources_n):
            for i_b, nb in enumerate(sources_n):
                if i_a < i_b and ((na.x + na.largeur / 2.0) - (nb.x + nb.largeur / 2.0)) ** 2 + ((na.y + na.hauteur / 2.0) - (nb.y + nb.hauteur / 2.0)) ** 2 <= max(na.laser_range, nb.laser_range) ** 2:
                    graphe_n[i_a].append(i_b)
                    graphe_n[i_b].append(i_a)
        visites = set()
        groupes = []
        for idx in range(len(sources_n)):
            if idx not in visites:
                grp = []
                file_q = [idx]
                visites.add(idx)
                while file_q:
                    sommet = file_q.pop(0)
                    grp.append(sommet)
                    for vois in graphe_n[sommet]:
                        if vois not in visites:
                            visites.add(vois)
                            file_q.append(vois)
                groupes.append(grp)
        if len(groupes) <= 1:
            break
        dist_min = 999999.0
        duo_opt = None
        grp_init = groupes[0]
        for i_a in grp_init:
            for grp_autre in groupes[1:]:
                for i_b in grp_autre:
                    na, nb = sources_n[i_a], sources_n[i_b]
                    ecart = math.hypot(na.x - nb.x, na.y - nb.y)
                    if ecart < dist_min:
                        dist_min = ecart
                        duo_opt = (na, nb)
        if not duo_opt:
            break
        na, nb = duo_opt
        pont_relais = None
        for niv in (0, 1, 2):
            for pr_n in (pr_grand, pr_tour, pr_petit):
                frac = min(pr_n.laser_range - 0.5, dist_min * 0.5) / max(dist_min, 1.0)
                cible_x = int(round(na.x + (nb.x - na.x) * frac))
                cible_y = int(round(na.y + (nb.y - na.y) * frac))
                r_max_sq = max(pr_n.laser_range, na.laser_range) ** 2
                r_nb_sq = max(pr_n.laser_range, nb.laser_range) ** 2
                for dy in (0, -1, 1, -2, 2, -3, 3, -4, 4, -5, 5, -6, 6):
                    for dx in (0, -1, 1, -2, 2, -3, 3, -4, 4, -5, 5, -6, 6):
                        rx, ry = cible_x + dx, cible_y + dy
                        mx_n, my_n = rx + pr_n.largeur / 2.0, ry + pr_n.hauteur / 2.0
                        if (mx_n - (na.x + na.largeur / 2.0)) ** 2 + (my_n - (na.y + na.hauteur / 2.0)) ** 2 <= r_max_sq and (mx_n - (nb.x + nb.largeur / 2.0)) ** 2 + (my_n - (nb.y + nb.hauteur / 2.0)) ** 2 <= r_nb_sq:
                            pont_relais = tenter_pose_node(pr_n, rx, ry, niv)
                            if pont_relais:
                                break
                    if pont_relais:
                        break
                if pont_relais:
                    break
            if pont_relais:
                break
        if pont_relais:
            sources_n.append(pont_relais)
            ajouts_n.append(pont_relais)
        else:
            break
    return ajouts_n


def _tracer_peignes_compacts(plan_g: Grille, cadre_z: Tuple[int, int, int, int], mode_liq: bool,
                             ens_liq: set, yc_actifs: set, map_ammo_yc: dict, duo_ammo: List[str],
                             pr_conv: Bloc, pr_tri: Bloc, pr_rout: Bloc, pr_ov: Bloc, pr_pont: Bloc,
                             pr_cond: Bloc, pr_lrt: Bloc, pr_lpont: Bloc, fn_pose, registre_infra: list):
    """Mode compact de secours pour petites grilles (W < 26 ou H < 20)."""
    bx_min, bx_max, by_min, by_max = cadre_z
    if mode_liq and ens_liq:
        yl_bas, yl_haut = max(ens_liq), min(ens_liq)
        col_lq_g = bx_min + 1
        for py in range(yl_bas, yl_haut - 1, -1):
            fn_pose(col_lq_g, py, pr_lrt if py in ens_liq else pr_cond, 1)
        for lig_l in sorted(ens_liq):
            x_fin_l = (bx_max - 3) if lig_l == yl_bas else (bx_max - 2)
            for px in range(col_lq_g + 1, x_fin_l + 1):
                fn_pose(px, lig_l, pr_cond, 0)
            _densifier_par_ponts(plan_g, {lig_l}, col_lq_g + 1, x_fin_l, pr_lpont, registre_infra)

    if pr_conv:
        plusieurs_a = len(set(map_ammo_yc.values())) > 1 or len(duo_ammo) > 1
        pr_distrib_d = pr_ov if pr_ov else pr_rout
        y_deb_col_d = (by_max - 3) if (plan_g.cellules[by_max - 1][bx_max - 2] is not None and plan_g.cellules[by_max - 1][bx_max - 2].kind == "bridge_io") else (by_max - 1)
        for py in range(y_deb_col_d, by_min, -1):
            fn_pose(bx_max - 1, py, pr_distrib_d if (py in yc_actifs and py != by_max - 1) else pr_conv, 1)
        fn_pose(bx_max - 1, by_min, pr_conv, 2)
        for py in range(by_min, by_max - 1):
            fn_pose(bx_min, py, pr_conv, 3)
        for px in range(bx_min, bx_max - 2):
            fn_pose(px, by_max - 1, pr_conv, 0)

        for lig_a in sorted(yc_actifs - {by_max - 1}):
            doit_filtrer = (lig_a != by_min and plusieurs_a and lig_a in map_ammo_yc)
            x_deb_l = (bx_min + 2) if (mode_liq and ens_liq and lig_a >= min(ens_liq)) else (bx_min + 1)
            for px in range(bx_max - 2, x_deb_l - 1, -1):
                fn_pose(px, lig_a, pr_conv, 2)
            if doit_filtrer:
                fn_pose(bx_max - 2, lig_a, pr_tri, 2, map_ammo_yc[lig_a], "storage_io")
            _densifier_par_ponts(plan_g, {lig_a}, x_deb_l, bx_max - 3 if doit_filtrer else bx_max - 2, pr_pont, registre_infra)
        _densifier_par_ponts(plan_g, {by_max - 1}, bx_min + 2, bx_max - 4, pr_pont, registre_infra)


def phase4_infrastructure(plan_g: Grille, liste_posees: list, dispo_t: list,
                          liste_soin: list, liste_log: list, liste_liq: list,
                          liste_en: list, liste_logique: list, cadre_z: Tuple[int, int, int, int],
                          larg_g: int, haut_g: int, lim_cible_y: int,
                          sans_mur: bool, ens_cap: set, duo_ammo: List[str],
                          quota_aa: float = 0.15, pas_force: int = 5,
                          use_side_bus: bool = False, shift_3x3: int = 0,
                          front_meltdown: int = 1):
    bx_min, bx_max, by_min, by_max = cadre_z
    mode_liq = "liquids" in ens_cap and bool(liste_liq)
    ens_ammo, ens_liq = _lignes_couloirs_internes(cadre_z, larg_g, haut_g, mode_liq, pas_force, shift_3x3)
    ix_g, ix_d, iy_h, iy_b = _zone_interieure_tourelles(cadre_z, larg_g, haut_g, mode_liq, use_side_bus)
    registre_infra = []

    pr_conv, pr_tri, pr_rep, pr_rout, pr_pont = _choisir_distributeurs(liste_log, "conveyor")
    pr_ov = next((b for b in liste_log if b.id == "overflow-gate"), pr_rep)
    if mode_liq:
        pr_cond, _, pr_lrt, _, pr_lpont = _choisir_distributeurs(liste_liq, "conduit")
    else:
        pr_cond, pr_lrt, pr_lpont = None, None, None
    pont_l_eff = pr_lpont if pr_lpont else pr_pont

    def poser_elem(px: int, py: int, pr_b: Bloc, dir_r: int, val_cfg: str = "", role_f: str = ""):
        if pr_b is None or not (0 <= px < larg_g and 0 <= py < haut_g):
            return
        occ = plan_g.cellules[py][px]
        if occ is not None:
            if occ.type in ("turret", "soin", "energie", "logique") or occ.kind in ("storage", "storage_io", "bridge_io", "mass_driver", "side_bus", "valve", "bridge_temoin"):
                return
            if occ in registre_infra:
                registre_infra.remove(occ)
            plan_g.retirer(occ)
        inst_b = pr_b.cloner(x=px, y=py, rotation=dir_r, best_ammo=val_cfg, kind=role_f if role_f else pr_b.kind)
        plan_g.placer(inst_b, px, py)
        registre_infra.append(inst_b)

    mun_utiles = sorted({t.best_ammo for t in liste_posees if t.best_ammo and t.best_ammo != "power"})
    if mun_utiles:
        duo_ammo = list(mun_utiles)

    yc_actifs = {by_min, by_max - 1}
    map_ammo_yc = {}
    for lig_a in sorted(ens_ammo - {by_max - 1}):
        nom_a, _ = _couloir_a_besoin_ammo(plan_g, lig_a, ix_g, ix_d, duo_ammo)
        if nom_a:
            yc_actifs.add(lig_a)
            map_ammo_yc[lig_a] = nom_a
    lig_exclues = yc_actifs | ens_liq

    if use_side_bus:
        _construire_bandes_laterales(
            plan_g, liste_posees, cadre_z, larg_g, haut_g, mode_liq,
            ens_ammo, ens_liq, yc_actifs, map_ammo_yc, duo_ammo,
            liste_log, liste_liq, liste_en, liste_logique, registre_infra
        )
    else:
        # Mode compact de secours (petites grilles < 26x20)
        if haut_g > by_max and pr_pont and pr_conv:
            poser_elem(bx_max - 1, haut_g - 1, pr_pont, 1, "", "bridge_io")
            if haut_g - 2 >= by_max:
                poser_elem(bx_max - 1, by_max, pr_pont, 1, "", "bridge_io")
                poser_elem(bx_max - 1, by_max - 1, pr_conv, 2, "", "bridge_io")
            else:
                poser_elem(bx_max - 1, by_max - 1, pr_pont, 2, "", "bridge_io")
            poser_elem(bx_max - 3, by_max - 1, pr_conv, 0, "", "bridge_io")
            poser_elem(bx_max - 2, by_max - 1, pr_conv, 1, "", "bridge_io")
            poser_elem(bx_max - 2, by_max - 2, pr_conv, 1, "", "bridge_io")
            if by_max - 3 > by_min:
                poser_elem(bx_max - 2, by_max - 3, pr_conv, 0, "", "bridge_io")
                poser_elem(bx_max - 1, by_max - 3, pr_conv, 1, "", "bridge_io")
        if haut_g > by_max and mode_liq and ens_liq and pont_l_eff:
            poser_elem(bx_min + 1, haut_g - 1, pont_l_eff, 1, "", "bridge_io")
            poser_elem(bx_min + 1, max(ens_liq), pont_l_eff, 1, "", "bridge_io")
        _tracer_peignes_compacts(
            plan_g, cadre_z, mode_liq, ens_liq, yc_actifs, map_ammo_yc, duo_ammo,
            pr_conv, pr_tri, pr_rout, pr_ov, pr_pont, pr_cond, pr_lrt, pr_lpont, poser_elem, registre_infra
        )

    # Remplissage des tourelles opportunistes dans les creneaux encore vides de la zone combat
    tri_cand_fin = sorted(
        [t for t in dispo_t if t.taille() >= 4 and t.id not in ("tsunami", "wave")],
        key=lambda t: (-t.taille(), -t.dps_par_surface, -t.portee)
    )
    for py in range(iy_h, iy_b):
        if py in lig_exclues:
            continue
        for px in range(ix_g, ix_d):
            if plan_g.cellules[py][px] is not None:
                continue
            for pr_t in tri_cand_fin:
                if px + pr_t.largeur > ix_d or py + pr_t.hauteur > iy_b:
                    continue
                if any((py + dy) in lig_exclues for dy in range(pr_t.hauteur)):
                    continue
                if not peut_couvrir_cible(pr_t, px, py, lim_cible_y):
                    continue
                if pr_t.best_ammo and pr_t.best_ammo != "power":
                    yc_adj = _couloir_proche(pr_t, py, yc_actifs)
                    if yc_adj == -1 or (yc_adj in map_ammo_yc and map_ammo_yc[yc_adj] != pr_t.best_ammo):
                        continue
                if "liquids" in pr_t.capacites and (not mode_liq or not ens_liq or _couloir_proche(pr_t, py, ens_liq) == -1):
                    continue
                if plan_g.peut_placer(pr_t, px, py):
                    inst_t = pr_t.cloner(x=px, y=py)
                    plan_g.placer(inst_t, px, py)
                    liste_posees.append(inst_t)
                    break

    # Processeurs de tir anticipe hors-portee (Over-Range Targeting, strictement conditionnes aux ressources)
    _placer_processeurs_overrange(
        plan_g, liste_posees, liste_logique, cadre_z, larg_g, haut_g,
        mode_liq, yc_actifs, ens_liq, use_side_bus, registre_infra
    )

    # Energie connectee + batteries sur les cases residuelles
    if "energy" in ens_cap and liste_en:
        registre_infra += _placer_batteries_4s(plan_g, liste_en, cadre_z, liste_posees, lig_exclues, ix_g, ix_d)
        registre_infra += _placer_energie_connectee(plan_g, liste_en, cadre_z, liste_posees, dispo_t, lig_exclues, lim_cible_y, use_side_bus)

    pr_bat_fin = next((b for b in liste_en if b.kind == "battery" and b.taille() == 1), None)
    if pr_bat_fin:
        for py in range(by_min, by_max):
            for px in range(bx_min, bx_max):
                if plan_g.cellules[py][px] is None:
                    inst_bf = pr_bat_fin.cloner(x=px, y=py, kind="battery")
                    plan_g.placer(inst_bf, px, py)
                    registre_infra.append(inst_bf)

    return registre_infra, pr_conv


def _verifier_flux_bfs(plan_g: Grille, liste_posees: list) -> Tuple[float, int, int]:
    """
    Verificateur reel BFS sur la grille :
    Parcourt le reseau logistique depuis les entrees externes (bridge_io / bridge_temoin)
    et les Mass Drivers recepteurs jusqu'a chaque tourelle consommant des munitions.
    Retourne (ratio_connectivite, nb_tourelles_alimentees, nb_tourelles_ammo).
    """
    t_ammo = [t for t in liste_posees if t.best_ammo and t.best_ammo != "power"]
    if not t_ammo:
        return 1.0, 0, 0

    types_transport = {"logistique"}
    file_bfs = deque()
    visites = set()

    # Sources : entrees sur le bord bas/droit, pont temoin, mass-drivers recepteurs, vaults
    for py in range(plan_g.hauteur):
        for px in range(plan_g.largeur):
            occ = plan_g.cellules[py][px]
            if occ is None:
                continue
            est_source = (
                occ.kind in ("bridge_temoin", "mass_driver") or
                (occ.kind == "bridge_io" and (py == plan_g.hauteur - 1 or px == plan_g.largeur - 1))
            )
            if est_source and (px, py) not in visites:
                visites.add((px, py))
                file_bfs.append((px, py))

    # Si aucune source explicite (ex: grille sans mur), prend tous les convoyeurs sur la bordure basse/droite
    if not file_bfs:
        for py in range(plan_g.hauteur):
            for px in range(plan_g.largeur):
                occ = plan_g.cellules[py][px]
                if occ is not None and occ.type == "logistique" and (py >= plan_g.hauteur - 3 or px >= plan_g.largeur - 3):
                    visites.add((px, py))
                    file_bfs.append((px, py))

    # BFS sur les blocs logistiques (avec saut de pont jusqu'a portee 4)
    while file_bfs:
        cx, cy = file_bfs.popleft()
        occ = plan_g.cellules[cy][cx]
        if occ is None:
            continue
        # Voisins orthogonaux
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < plan_g.largeur and 0 <= ny < plan_g.hauteur and (nx, ny) not in visites:
                voisin = plan_g.cellules[ny][nx]
                if voisin is not None and voisin.type in types_transport:
                    visites.add((nx, ny))
                    file_bfs.append((nx, ny))
        # Saut de bridge-conveyor (portee 4 dans sa direction ou orthogonalement)
        if occ.id in ("bridge-conveyor", "phase-conveyor"):
            portee_p = 12 if occ.id == "phase-conveyor" else 4
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                for dist in range(1, portee_p + 1):
                    nx, ny = cx + dx * dist, cy + dy * dist
                    if 0 <= nx < plan_g.largeur and 0 <= ny < plan_g.hauteur:
                        voisin = plan_g.cellules[ny][nx]
                        if voisin is not None and voisin.id == occ.id and (nx, ny) not in visites:
                            visites.add((nx, ny))
                            file_bfs.append((nx, ny))

    # Compte combien de tourelles a munitions touchent au moins un bloc logistique atteint par le BFS
    alimentees = 0
    for t in t_ammo:
        touche = False
        for px in range(t.x, t.x + t.largeur):
            for ny in (t.y - 1, t.y + t.hauteur):
                if (px, ny) in visites:
                    touche = True
                    break
            if touche:
                break
        if not touche:
            for py in range(t.y, t.y + t.hauteur):
                for nx in (t.x - 1, t.x + t.largeur):
                    if (nx, py) in visites:
                        touche = True
                        break
                if touche:
                    break
        if touche:
            alimentees += 1

    ratio = alimentees / float(len(t_ammo))
    return ratio, alimentees, len(t_ammo)


def phase6_logistique_finale(plan_g: Grille, liste_posees: list, registre_infra: list,
                             pr_conv: Bloc, larg_g: int, haut_g: int):
    vus_id = set()
    t_effectives = []
    for py in range(plan_g.hauteur):
        for px in range(plan_g.largeur):
            occ = plan_g.cellules[py][px]
            if occ is not None and occ.type == "turret" and id(occ) not in vus_id:
                vus_id.add(id(occ))
                t_effectives.append(occ)
    liste_posees[:] = t_effectives
    ratio_bfs, nb_ok, nb_tot_ammo = _verifier_flux_bfs(plan_g, liste_posees)
    plan_g.meta["bfs_ammo_connected"] = f"{nb_ok}/{nb_tot_ammo}"
    dps_cumul = sum(t.dps_reel for t in liste_posees)
    return dps_cumul, ratio_bfs, registre_infra


def phase7_protection_compaction(plan_g: Grille, liste_murs: list,
                                 cadre_z: Tuple[int, int, int, int], larg_g: int,
                                 haut_g: int, sans_mur: bool, ens_mat: set, ens_cap: set) -> list:
    if sans_mur:
        return []
    bx_min, bx_max, by_min, by_max = cadre_z
    murs_poses = []
    murs_dispo = [b for b in liste_murs if fabricable(b, ens_mat, ens_cap)]
    for pr_mur in murs_dispo:
        larg_m, haut_m = pr_mur.largeur, pr_mur.hauteur
        for py in range(0, haut_g - haut_m + 1):
            for px in range(0, larg_g - larg_m + 1):
                en_bordure = (
                    (py + haut_m <= by_min) or (py >= by_max) or
                    (px + larg_m <= bx_min) or (px >= bx_max)
                )
                if en_bordure and plan_g.peut_placer(pr_mur, px, py):
                    inst_m = pr_mur.cloner(x=px, y=py)
                    plan_g.placer(inst_m, px, py)
                    murs_poses.append(inst_m)
    return murs_poses


@lru_cache(maxsize=32)
def _resoudre_nom_item_msch(cfg_brut: str) -> str:
    if not cfg_brut:
        return ""
    table_alias = {
        "surge-alloy": ("surge_alloy", "surge", "surge-alloy", "surgealloy", "SurgeAlloy"),
        "phase-fabric": ("phase_fabric", "phase", "phase-fabric", "phasefabric", "PhaseFabric"),
        "blast-compound": ("blast_compound", "blast", "blast-compound", "blastcompound"),
        "spore-pod": ("spore_pod", "spore", "spore-pod", "sporepod"),
    }
    if cfg_brut not in table_alias:
        return cfg_brut
    variantes = table_alias.get(cfg_brut)
    rep_app = os.environ.get("APPDATA", "")
    rep_build = os.path.join(rep_app, "npm", "node_modules", "msch-generate", "build")
    if os.path.isdir(rep_build):
        code_js = ""
        for nom_f in os.listdir(rep_build):
            if nom_f.endswith(".js"):
                try:
                    with open(os.path.join(rep_build, nom_f), "r", encoding="utf-8", errors="ignore") as flux_j:
                        code_js += flux_j.read() + "\n"
                except OSError:
                    pass
        for var_c in variantes:
            if f'"{var_c}"' in code_js or f"'{var_c}'" in code_js or f"{var_c}:" in code_js:
                return var_c
        for repli in ("thorium", "plastanium", "titanium", "silicon", "graphite", "copper"):
            if f'"{repli}"' in code_js or f"'{repli}'" in code_js or f"{repli}:" in code_js:
                return repli
    return next(iter(variantes))


def phase8_generer_fichiers(plan_g: Grille, rep_sortie: str = "."):
    os.makedirs(rep_sortie, exist_ok=True)
    dict_legende = {}
    map_symbole = {}
    iter_symbole = iter(CHAR_RESERVOIR)

    blocs_uniques = []
    vus_id = set()
    for py in range(plan_g.hauteur):
        for px in range(plan_g.largeur):
            occ = plan_g.cellules[py][px]
            if occ is not None and id(occ) not in vus_id:
                vus_id.add(id(occ))
                blocs_uniques.append(occ)

    for occ in blocs_uniques:
        cfg_b = occ.best_ammo if (occ.id in ("sorter", "inverted-sorter", "unloader") and getattr(occ, "best_ammo", "")) else ""
        cfg_ok = _resoudre_nom_item_msch(cfg_b)
        cle_u = (occ.id, occ.rotation, cfg_ok)
        if cle_u not in map_symbole:
            map_symbole[cle_u] = next(iter_symbole, "?")
        occ.char = map_symbole[cle_u]
        entree_l = {"id": occ.id, "width": occ.largeur, "height": occ.hauteur, "rotation": occ.rotation}
        if cfg_ok:
            entree_l["config"] = cfg_ok
        dict_legende[occ.char] = entree_l

    mat_ascii = [[" " for _ in range(plan_g.largeur)] for _ in range(plan_g.hauteur)]
    for occ in blocs_uniques:
        mat_ascii[occ.y][occ.x] = occ.char
        for dy in range(occ.hauteur):
            for dx in range(occ.largeur):
                if (dy != 0 or dx != 0) and 0 <= occ.y + dy < plan_g.hauteur and 0 <= occ.x + dx < plan_g.largeur:
                    mat_ascii[occ.y + dy][occ.x + dx] = "*"

    texte_schema = "\n".join("".join(lig) for lig in mat_ascii)
    with open(os.path.join(rep_sortie, "schema.txt"), "w", encoding="utf-8") as f_out:
        f_out.write(texte_schema)
    with open(os.path.join(rep_sortie, "legend.json"), "w", encoding="utf-8") as f_out:
        json.dump(dict_legende, f_out, ensure_ascii=False, indent=2)

    rep_dps = {
        "score_global": sum(b.dps_reel for b in blocs_uniques if b.type == "turret"),
        "dps_par_taille": sum((b.dps_par_taille for b in blocs_uniques if b.type == "turret"), 0.0),
        "dps_par_cout": sum((b.dps_par_cout for b in blocs_uniques if b.type == "turret"), 0.0),
        "tourelles": [b.id for b in blocs_uniques if b.type == "turret"],
    }
    with open(os.path.join(rep_sortie, "dps_report.txt"), "w", encoding="utf-8") as f_out:
        json.dump(rep_dps, f_out, ensure_ascii=False, indent=2)

    rep_infra = {
        "logistique": [b.id for b in blocs_uniques if b.type == "logistique"],
        "liquides": [b.id for b in blocs_uniques if b.type == "liquide"],
        "energie": [b.id for b in blocs_uniques if b.type == "energie"],
        "protection": [b.id for b in blocs_uniques if b.type == "protection"],
        "soin": [b.id for b in blocs_uniques if b.type == "soin"],
        "logique": [b.id for b in blocs_uniques if b.type == "logique"],
    }
    with open(os.path.join(rep_sortie, "infrastructure_report.txt"), "w", encoding="utf-8") as f_out:
        json.dump(rep_infra, f_out, ensure_ascii=False, indent=2)

    rep_val = {
        "nb_tourelles": len([b for b in blocs_uniques if b.type == "turret"]),
        "nb_tourelles_anti_air": len([b for b in blocs_uniques if b.type == "turret" and b.targets_air]),
        "nb_infra": len([b for b in blocs_uniques if b.type != "turret"]),
        "surface_blocs": sum(b.taille() for b in blocs_uniques),
        "bfs_ammo_connected": plan_g.meta.get("bfs_ammo_connected", "n/a"),
        "side_bus_mode": plan_g.meta.get("side_bus_mode", False),
        "nb_processeurs_overflow": 1 if plan_g.meta.get("overflow_processor") else 0,
        "nb_processeurs_overrange": len(plan_g.meta.get("overrange_processors", [])),
    }
    with open(os.path.join(rep_sortie, "validation_report.txt"), "w", encoding="utf-8") as f_out:
        json.dump(rep_val, f_out, ensure_ascii=False, indent=2)

    munitions_entrantes = sorted({
        b.best_ammo for b in blocs_uniques
        if b.type == "turret" and getattr(b, "best_ammo", "") and b.best_ammo != "power"
    } | {
        b.best_ammo for b in blocs_uniques
        if b.id in ("sorter", "inverted-sorter", "unloader") and getattr(b, "best_ammo", "")
    })
    with open(os.path.join(rep_sortie, "ammo_report.json"), "w", encoding="utf-8") as f_out:
        json.dump({"munitions_entrantes": munitions_entrantes}, f_out, ensure_ascii=False, indent=2)

    # Export des metadonnees Mass Drivers + Processeurs (trop-plein + tir anticipe hors-portee)
    overrange_list = plan_g.meta.get("overrange_processors", [])
    logic_cfg = {
        "side_bus_mode": plan_g.meta.get("side_bus_mode", False),
        "has_mass_driver": plan_g.meta.get("has_mass_driver", False),
        "fabricable_processors": plan_g.meta.get("fabricable_processors", []),
        "explicit_bridge_links": plan_g.meta.get("explicit_bridge_links", []),
        "mass_driver_links": plan_g.meta.get("mass_driver_links", []),
        "overflow_exporter_xy": plan_g.meta.get("overflow_exporter_xy"),
        "overflow_processor": plan_g.meta.get("overflow_processor"),
        "overrange_processors": overrange_list,
    }
    with open(os.path.join(rep_sortie, "logic_and_links.json"), "w", encoding="utf-8") as f_out:
        json.dump(logic_cfg, f_out, ensure_ascii=False, indent=2)

    proc_meta = plan_g.meta.get("overflow_processor")
    if proc_meta and proc_meta.get("mlog"):
        with open(os.path.join(rep_sortie, "processor_overflow.mlog"), "w", encoding="utf-8") as f_out:
            f_out.write(proc_meta["mlog"])

    for ov_p in overrange_list:
        if ov_p.get("mlog"):
            idx_ov = ov_p.get("index", 1)
            with open(os.path.join(rep_sortie, f"processor_overrange_{idx_ov}.mlog"), "w", encoding="utf-8") as f_out:
                f_out.write(ov_p["mlog"])

    return dict_legende, texte_schema


# =============================================================================
# CERVEAU NEURONAL & CONVERGENCE REELLE (v18 : sans pollution, recuit + elite)
# =============================================================================

BRAIN_VERSION = "19.0-sidebus-bfs-overrange"


def _cle_signature_cerveau(larg_g: int, haut_g: int, ens_mat: set, ens_cap: set,
                           ens_ammo: set, sans_mur: bool, quota_aa: float) -> str:
    str_mat = ",".join(sorted(ens_mat | ens_cap))
    str_am = ",".join(sorted(ens_ammo)) if ens_ammo else "all"
    str_m = "nowall" if sans_mur else "wall"
    return f"{larg_g}x{haut_g}|{str_mat}|{str_am}|{str_m}|aa{int(round(quota_aa * 100))}"


def _charger_cerveau(chemin_cerveau: str) -> dict:
    defaut_c = {
        "version": BRAIN_VERSION,
        "total_episodes": 0,
        "universal_episodes": 0,
        "global_stagnation": 0,
        "neural_policy": {
            "pas_weights": {"0": [0.3, 0.2, 0.2], "4": [0.2, 0.2, 0.1], "5": [0.85, 0.75, 0.70], "6": [0.3, 0.25, 0.25]},
            "taille_weights": {"0": [0.25, 0.2, 0.2], "1": [0.80, 0.70, 0.65]},
            "shift_weights": {"-1": [0.2, 0.2, 0.2], "0": [0.75, 0.65, 0.65], "1": [0.2, 0.2, 0.2]},
            "ammo_synergy": {},
            "corridor_ammo": {},
            "learned_turret_weights": {
                "foreshadow": 1.25,
                "meltdown": 1.22,
                "swarmer": 1.10,
                "cyclone": 1.08,
                "spectre": 1.05,
                "tsunami": 1.12,
            },
        },
        "hall_of_fame": {},
    }
    if not os.path.isfile(chemin_cerveau):
        return defaut_c
    try:
        with open(chemin_cerveau, "r", encoding="utf-8") as f_in:
            lu = json.load(f_in)
            if isinstance(lu, dict) and lu.get("version") == BRAIN_VERSION:
                return lu
    except (OSError, ValueError):
        pass
    return defaut_c


def _sauvegarder_cerveau_atomique(chemin_cerveau: str, etat_cerveau: dict):
    chemin_tmp = chemin_cerveau + ".tmp"
    try:
        with open(chemin_tmp, "w", encoding="utf-8") as f_tmp:
            json.dump(etat_cerveau, f_tmp, ensure_ascii=False, indent=2)
            f_tmp.flush()
            os.fsync(f_tmp.fileno())
        os.replace(chemin_tmp, chemin_cerveau)
    except OSError:
        pass


def _extraire_vecteur_contexte(larg_g: int, haut_g: int, ens_mat: set, ens_cap: set) -> List[float]:
    v_prof = min(1.0, haut_g / 45.0)
    v_surf = min(1.0, (larg_g * haut_g) / 2500.0)
    v_tech = 1.0 if ("surge-alloy" in ens_mat or "thorium" in ens_mat) else 0.3
    return [1.0, v_prof, v_surf * v_tech]


def _predire_genome_neuronal(etat_cerveau: dict, larg_g: int, haut_g: int,
                             cadre_z: Tuple[int, int, int, int], ens_mat: set,
                             ens_cap: set, ens_ammo: set, cat_t: list,
                             exploration: float = 0.0) -> dict:
    pol = etat_cerveau.get("neural_policy", {})
    vec_x = _extraire_vecteur_contexte(larg_g, haut_g, ens_mat, ens_cap)
    a_tres_haute_tech = any(a in (ens_ammo or ens_mat) for a in ("surge-alloy", "plastanium", "thorium"))
    a_haute_tech = a_tres_haute_tech or any(a in (ens_ammo or ens_mat) for a in ("silicon", "graphite"))
    mun_dispo = sorted({
        am for t in cat_t for am in (t.ammo_dps or {}).keys()
        if am != "power" and (not ens_ammo or am in ens_ammo)
        and not (a_haute_tech and am in ("copper", "lead"))
        and not (a_tres_haute_tech and am in ("silicon", "graphite", "titanium"))
    })
    if not mun_dispo:
        mun_dispo = sorted({am for t in cat_t for am in (t.ammo_dps or {}).keys() if am != "power"})
    paires_m = list(combinations(mun_dispo, 2)) if len(mun_dispo) >= 2 else [(next(iter(mun_dispo), "copper"),)]
    if haut_g >= 24 and len(mun_dispo) >= 3:
        paires_m.extend(combinations(mun_dispo, 3))
    syn_map = pol.get("ammo_synergy", {})
    cle_prof = "deep" if haut_g >= 30 else ("mid" if haut_g >= 18 else "small")

    if random.random() < exploration:
        paire_sel = list(random.choice(paires_m))
        pas_sel = random.choice([0, 4, 5, 6])
        tail_sel = random.choice([0, 1])
        shift_sel = random.choice([-1, 0, 1])
    else:
        def score_paire(p_cand):
            cle_p = f"{cle_prof}:{'+'.join(sorted(p_cand))}"
            ens_p = set(p_cand)
            val_cat = sum(
                max((float(v) / t.taille() for a, v in (t.ammo_dps or {}).items() if a in ens_p), default=0.0)
                for t in cat_t if t.largeur >= 2
            )
            return float(syn_map.get(cle_p, 0.0)) + val_cat * 4.0

        paire_sel = list(max(paires_m, key=score_paire))
        w_pas = pol.get("pas_weights", {"0": [0.3, 0.2, 0.2], "4": [0.2, 0.2, 0.1], "5": [0.85, 0.75, 0.70], "6": [0.3, 0.25, 0.25]})
        pas_sel = int(max(["0", "4", "5", "6"], key=lambda k: sum(w * x for w, x in zip(w_pas.get(k, [0, 0, 0]), vec_x))))
        w_tail = pol.get("taille_weights", {"0": [0.25, 0.2, 0.2], "1": [0.80, 0.70, 0.65]})
        tail_sel = int(max(["0", "1"], key=lambda k: sum(w * x for w, x in zip(w_tail.get(k, [0, 0, 0]), vec_x))))
        w_sh = pol.get("shift_weights", {"-1": [0.2, 0.2, 0.2], "0": [0.75, 0.65, 0.65], "1": [0.2, 0.2, 0.2]})
        shift_sel = int(max(["-1", "0", "1"], key=lambda k: sum(w * x for w, x in zip(w_sh.get(k, [0, 0, 0]), vec_x))))

    paire_sel.sort(
        key=lambda am: max((float(t.ammo_dps.get(am, 0.0)) for t in cat_t if t.ammo_dps), default=0.0),
        reverse=True
    )
    ens_a_tmp, _ = _lignes_couloirs_internes(cadre_z, larg_g, haut_g, "liquids" in ens_cap, pas_sel, shift_sel)
    lignes_tri = sorted(ens_a_tmp - {cadre_z[3] - 1})
    map_a = {}
    corr_pref = pol.get("corridor_ammo", {})
    for idx_l, yc in enumerate(lignes_tri):
        if exploration > 0.0 and random.random() < max(0.25, exploration):
            map_a[str(yc)] = random.choice(paire_sel)
        else:
            cle_c = f"{cle_prof}:{'+'.join(sorted(paire_sel))}:L{idx_l}"
            pref_a = corr_pref.get(cle_c, "")
            map_a[str(yc)] = pref_a if pref_a in paire_sel else paire_sel[0]

    appris_w = pol.get("learned_turret_weights", {})
    poids_t = {
        "foreshadow": round(float(appris_w.get("foreshadow", 1.25)), 2),
        "meltdown": round(float(appris_w.get("meltdown", 1.22)), 2),
    }
    for k_id, v_w in appris_w.items():
        poids_t.setdefault(k_id, round(float(v_w), 2))
    if exploration > 0.0:
        for t_cand in cat_t:
            if random.random() < exploration:
                bornes_w = (1.05, 1.50) if t_cand.id in ("foreshadow", "meltdown") else (0.80, 1.25)
                poids_t[t_cand.id] = round(random.uniform(*bornes_w), 2)

    return {
        "ammo_pair": paire_sel,
        "pas_travees": pas_sel,
        "gene_taille": tail_sel,
        "shift_3x3": shift_sel,
        "front_meltdown": 1,
        "gene_ammo": map_a,
        "turret_weights": poids_t,
    }


def _muter_genome_champion(gen_base: dict, etat_cerveau: dict, larg_g: int, haut_g: int,
                           cadre_z: Tuple[int, int, int, int], ens_mat: set,
                           ens_cap: set, ens_ammo: set, cat_t: list,
                           intensite: float = 1.0) -> dict:
    """Mutation centree (sans derive asymetrique) + recuit d'intensite."""
    if not gen_base:
        return _predire_genome_neuronal(etat_cerveau, larg_g, haut_g, cadre_z, ens_mat, ens_cap, ens_ammo, cat_t, 0.35)
    cand = {
        "ammo_pair": list(gen_base.get("ammo_pair", [])),
        "pas_travees": int(gen_base.get("pas_travees", 5)),
        "gene_taille": int(gen_base.get("gene_taille", 1)),
        "shift_3x3": int(gen_base.get("shift_3x3", 0)),
        "front_meltdown": int(gen_base.get("front_meltdown", 1)),
        "gene_ammo": dict(gen_base.get("gene_ammo", {})),
        "turret_weights": dict(gen_base.get("turret_weights", {})),
    }
    if random.random() < 0.25 * intensite:
        cand["pas_travees"] = random.choice([0, 4, 5, 6])
    if random.random() < 0.25 * intensite:
        cand["shift_3x3"] = random.choice([-1, 0, 1])
    if random.random() < 0.20 * intensite:
        cand["gene_taille"] = random.choice([0, 1])
    if random.random() < 0.22 * intensite:
        a_tht = any(a in (ens_ammo or ens_mat) for a in ("surge-alloy", "plastanium", "thorium"))
        a_ht = a_tht or any(a in (ens_ammo or ens_mat) for a in ("silicon", "graphite"))
        m_disp = sorted({
            am for t in cat_t for am in (t.ammo_dps or {}).keys()
            if am != "power" and (not ens_ammo or am in ens_ammo)
            and not (a_ht and am in ("copper", "lead"))
            and not (a_tht and am in ("silicon", "graphite", "titanium"))
        })
        if len(m_disp) >= 2:
            combos = list(combinations(m_disp, 2)) + (list(combinations(m_disp, 3)) if (haut_g >= 24 and len(m_disp) >= 3) else [])
            if "surge-alloy" in m_disp:
                combos = [c for c in combos if "surge-alloy" in c] or combos
            cand["ammo_pair"] = list(random.choice(combos))
            cand["ammo_pair"].sort(
                key=lambda am: max((float(t.ammo_dps.get(am, 0.0)) for t in cat_t if t.ammo_dps), default=0.0),
                reverse=True
            )

    paire_act = cand["ammo_pair"]
    ens_a_m, _ = _lignes_couloirs_internes(cadre_z, larg_g, haut_g, "liquids" in ens_cap, cand["pas_travees"], cand["shift_3x3"])
    nouv_ga = {}
    for yc_m in sorted(ens_a_m - {cadre_z[3] - 1}):
        k_yc = str(yc_m)
        v_cur = cand["gene_ammo"].get(k_yc, "")
        if v_cur not in paire_act or random.random() < 0.25 * intensite:
            nouv_ga[k_yc] = random.choice(paire_act) if paire_act else ""
        else:
            nouv_ga[k_yc] = v_cur
    cand["gene_ammo"] = nouv_ga

    # Facteur log-uniforme symetrique (mediane exactement 1.0 -> zero derive) et quantifie a 2 decimales pour le cache
    amp = 0.12 * intensite
    for t_cand in cat_t:
        if random.random() < 0.30 * intensite:
            def_w = 1.22 if t_cand.id in ("foreshadow", "meltdown") else 1.0
            min_w = 1.05 if t_cand.id in ("foreshadow", "meltdown") else 0.70
            v_anc = float(cand["turret_weights"].get(t_cand.id, def_w))
            fact_sym = math.exp(random.uniform(-amp, amp))
            cand["turret_weights"][t_cand.id] = round(max(min_w, min(1.60, v_anc * fact_sym)), 2)
    return cand


def _calculer_pourcentages_convergence(etat_cerveau: dict, cle_sig: str) -> Tuple[float, float]:
    """
    Convergence REELLE combinant :
      - Couverture d'exploration sur la cible (nb d'evaluations)
      - Stabilite reelle sur un plateau (nb d'evaluations sans nouveau record)
    Si des records tombent encore, la convergence reste volontairement sous 90 % jusqu'a stabilisation.
    """
    univ_ep = int(etat_cerveau.get("universal_episodes", 0))
    tot_ep = int(etat_cerveau.get("total_episodes", 0))
    g_stag = int(etat_cerveau.get("global_stagnation", 0))
    hof = etat_cerveau.get("hall_of_fame", {})
    nb_hof = len(hof)
    entree_c = hof.get(cle_sig, {})
    evals_cible = int(entree_c.get("target_evals", 0))
    stag_cible = int(entree_c.get("stagnation_evals", 0))

    cov_cible = 1.0 - math.exp(-evals_cible / 350.0)
    stab_cible = 1.0 - math.exp(-stag_cible / 160.0)
    conv_input_pct = min(99.9999, 100.0 * (0.45 * cov_cible + 0.55 * stab_cible) * cov_cible)

    cov_glob = 1.0 - math.exp(-(univ_ep + nb_hof * 20.0 + tot_ep * 0.25) / 12000.0)
    stab_glob = 1.0 - math.exp(-g_stag / 800.0)
    conv_globale_pct = min(99.9999, 100.0 * (0.55 * cov_glob + 0.45 * stab_glob) * cov_glob)
    return conv_globale_pct, conv_input_pct


def _apprendre_politique_neuronale(etat_cerveau: dict, larg_g: int, haut_g: int,
                                   ens_mat: set, ens_cap: set, gen_gagnant: dict,
                                   gain_relatif: float):
    if not gen_gagnant or gain_relatif <= 0:
        return
    pol = etat_cerveau.setdefault("neural_policy", {})
    vec_x = _extraire_vecteur_contexte(larg_g, haut_g, ens_mat, ens_cap)
    lr = min(0.08, max(0.01, gain_relatif / 12000.0))

    cle_pas = str(gen_gagnant.get("pas_travees", 5))
    w_pas = pol.setdefault("pas_weights", {"0": [0.3, 0.2, 0.2], "4": [0.2, 0.2, 0.1], "5": [0.85, 0.75, 0.70], "6": [0.3, 0.25, 0.25]})
    for k_p in ("0", "4", "5", "6"):
        if k_p in w_pas:
            sens = 1.0 if k_p == cle_pas else -0.35
            w_pas[k_p] = [round(max(-2.0, min(2.0, w + sens * lr * x)), 5) for w, x in zip(w_pas[k_p], vec_x)]

    cle_t = str(gen_gagnant.get("gene_taille", 1))
    w_tail = pol.setdefault("taille_weights", {"0": [0.25, 0.2, 0.2], "1": [0.80, 0.70, 0.65]})
    for k_t in ("0", "1"):
        if k_t in w_tail:
            sens = 1.0 if k_t == cle_t else -0.5
            w_tail[k_t] = [round(max(-2.0, min(2.0, w + sens * lr * x)), 5) for w, x in zip(w_tail[k_t], vec_x)]

    cle_sh = str(gen_gagnant.get("shift_3x3", 0))
    w_sh = pol.setdefault("shift_weights", {"-1": [0.2, 0.2, 0.2], "0": [0.75, 0.65, 0.65], "1": [0.2, 0.2, 0.2]})
    for k_s in ("-1", "0", "1"):
        if k_s in w_sh:
            sens = 1.0 if k_s == cle_sh else -0.4
            w_sh[k_s] = [round(max(-2.0, min(2.0, w + sens * lr * x)), 5) for w, x in zip(w_sh[k_s], vec_x)]

    # EMA bornee pour ammo_synergy (evite la saturation monotone)
    paire_g = gen_gagnant.get("ammo_pair", [])
    if paire_g:
        cle_prof = "deep" if haut_g >= 30 else ("mid" if haut_g >= 18 else "small")
        cle_syn = f"{cle_prof}:{'+'.join(sorted(paire_g))}"
        syn_map = pol.setdefault("ammo_synergy", {})
        cible_s = min(120.0, 40.0 + gain_relatif * 0.02)
        anc_v = float(syn_map.get(cle_syn, 0.0))
        syn_map[cle_syn] = round((1.0 - lr) * anc_v + lr * cible_s, 2)

    map_g = gen_gagnant.get("gene_ammo", {})
    if map_g and paire_g:
        cle_prof = "deep" if haut_g >= 30 else ("mid" if haut_g >= 18 else "small")
        cle_p_str = "+".join(sorted(paire_g))
        corr_pref = pol.setdefault("corridor_ammo", {})
        for idx_l, (_, am_v) in enumerate(sorted((int(k), v) for k, v in map_g.items())):
            corr_pref[f"{cle_prof}:{cle_p_str}:L{idx_l}"] = am_v

    tw_g = gen_gagnant.get("turret_weights", {})
    if tw_g:
        appris_w = pol.setdefault("learned_turret_weights", {"foreshadow": 1.25, "meltdown": 1.22})
        for k_id, v_w in tw_g.items():
            anc_tw = float(appris_w.get(k_id, 1.0))
            borne_inf = 1.05 if k_id in ("foreshadow", "meltdown") else 0.70
            appris_w[k_id] = round(max(borne_inf, min(1.60, (1.0 - lr) * anc_tw + lr * float(v_w))), 3)


_CACHE_EVAL_SCORES = {}


def _evaluer_complexe_complet(larg_g: int, haut_g: int, sans_mur: bool, lim_cible_y: int,
                              cadre_z: Tuple[int, int, int, int], ens_mat: set, ens_cap: set,
                              ens_ammo: set, quota_aa: float, cat_tourelles: list,
                              cat_soin: list, cat_log: list, cat_liq: list,
                              cat_en: list, cat_murs: list, cat_logique: list,
                              genome_cand: dict, retourner_plan: bool = True):
    sig_cache = (
        larg_g, haut_g, sans_mur, tuple(sorted(ens_mat)),
        tuple(sorted(ens_cap)), tuple(sorted(ens_ammo)),
        json.dumps(genome_cand, sort_keys=True)
    )
    if not retourner_plan and sig_cache in _CACHE_EVAL_SCORES:
        fit_m, dps_m, duo_m = _CACHE_EVAL_SCORES[sig_cache]
        return fit_m, dps_m, None, [], duo_m

    plan_cand = Grille(larg_g, haut_g)
    mode_liq = "liquids" in ens_cap
    pas_f = int(genome_cand.get("pas_travees", 5)) if genome_cand else 5
    shift_3x3 = int(genome_cand.get("shift_3x3", 0)) if genome_cand else 0
    front_melt = int(genome_cand.get("front_meltdown", 1)) if genome_cand else 1
    use_side_bus, _, _ = _activer_architecture_laterale(cadre_z, cat_log)

    plan_cand, t_posees, t_top2, duo_ammo, _ = phase3_optimisation_dps(
        plan_cand, cat_tourelles, cat_soin, cadre_z, larg_g, haut_g,
        lim_cible_y, ens_cap, ens_ammo, quota_aa, genome_cand, use_side_bus, sans_mur
    )
    reg_infra, conv_opt = phase4_infrastructure(
        plan_cand, t_posees, t_top2, cat_soin, cat_log, cat_liq, cat_en, cat_logique,
        cadre_z, larg_g, haut_g, lim_cible_y, sans_mur, ens_cap, duo_ammo, quota_aa,
        pas_f, use_side_bus, shift_3x3, front_melt
    )
    dps_brut_tot, ratio_bfs, _ = phase6_logistique_finale(
        plan_cand, t_posees, reg_infra, conv_opt, larg_g, haut_g
    )
    phase7_protection_compaction(plan_cand, cat_murs, cadre_z, larg_g, haut_g, sans_mur, ens_mat, ens_cap)

    vus_u = set()
    ods_poses = []
    nb_bat_1x1 = 0
    cases_vides_int = 0
    ix_g, ix_d, iy_h, iy_b = _zone_interieure_tourelles(cadre_z, larg_g, haut_g, mode_liq, use_side_bus)

    for py in range(iy_h, iy_b):
        for px in range(ix_g, ix_d):
            occ = plan_cand.cellules[py][px]
            if occ is None:
                cases_vides_int += 1
            elif id(occ) not in vus_u:
                vus_u.add(id(occ))
                if occ.type == "soin" and occ.kind == "overdrive":
                    ods_poses.append(occ)
                elif occ.kind == "battery" and occ.taille() == 1:
                    nb_bat_1x1 += 1

    _, ens_liq_eval = _lignes_couloirs_internes(cadre_z, larg_g, haut_g, mode_liq, pas_f, shift_3x3)
    dps_effectif = 0.0
    for t_cur in t_posees:
        if not peut_couvrir_cible(t_cur, t_cur.x, t_cur.y, lim_cible_y):
            continue
        mult_od = 1.0
        tx_c, ty_c = t_cur.x + t_cur.largeur / 2.0, t_cur.y + t_cur.hauteur / 2.0
        for od in ods_poses:
            if ((od.x + od.largeur / 2.0) - tx_c) ** 2 + ((od.y + od.hauteur / 2.0) - ty_c) ** 2 <= od.portee ** 2:
                if od.speed_boost > mult_od:
                    mult_od = od.speed_boost
        touche_l = bool(ens_liq_eval and _couloir_proche(t_cur, t_cur.y, ens_liq_eval) != -1)
        mult_liq = 1.20 if (t_cur.consomme_liquide and touche_l) else 1.0
        fact_kz = _portee_effective_kill_zone(t_cur, t_cur.y, lim_cible_y)
        mult_tact_e = POTENTIEL_TACTIQUE.get(t_cur.id, 1.0) * _multiplicateur_aoe_positionnel(t_cur, t_cur.y, touche_l, front_melt)
        dps_effectif += t_cur.dps_reel * mult_od * mult_liq * mult_tact_e * (0.65 + 0.35 * fact_kz)

    # Fitness unifiee : ponderee par la vraie connectivite BFS (penalite severe si une tourelle est coupee du reseau)
    fit_global = (dps_effectif * (ratio_bfs ** 2)) - min(nb_bat_1x1 * 35.0, dps_effectif * 0.25) - (cases_vides_int * 150.0)
    if len(_CACHE_EVAL_SCORES) >= TAILLE_MAX_CACHE_EVAL:
        _CACHE_EVAL_SCORES.clear()
    _CACHE_EVAL_SCORES[sig_cache] = (fit_global, dps_brut_tot, list(duo_ammo))

    if not retourner_plan:
        return fit_global, dps_brut_tot, None, [], duo_ammo
    return fit_global, dps_brut_tot, plan_cand, t_posees, duo_ammo


def _init_worker_pool():
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _worker_evaluer_leger(est_cible: bool, cle_sig: str, chemin_json: str,
                          larg_g: int, haut_g: int, sans_mur: bool,
                          lim_cible_y: int, cadre_z: Tuple[int, int, int, int],
                          ens_mat: set, ens_cap: set, ens_ammo: set,
                          quota_aa: float, genome_cand: dict):
    cat_t, cat_log, cat_liq, cat_murs, cat_en, cat_soin, cat_logique = phase1_chargement(
        chemin_json, ens_mat, ens_cap, ens_ammo
    )
    if not cat_t:
        return est_cible, cle_sig, larg_g, haut_g, ens_mat, ens_cap, -1e9, 0.0, genome_cand
    fit_c, dps_c, _, _, _ = _evaluer_complexe_complet(
        larg_g, haut_g, sans_mur, lim_cible_y, cadre_z, ens_mat, ens_cap,
        ens_ammo, quota_aa, cat_t, cat_soin, cat_log, cat_liq, cat_en, cat_murs,
        cat_logique, genome_cand, retourner_plan=False
    )
    return est_cible, cle_sig, larg_g, haut_g, ens_mat, ens_cap, fit_c, dps_c, genome_cand


def _tirer_scenario_universel():
    paliers_mat = (
        {"copper", "lead", "graphite", "silicon", "titanium"},
        {"copper", "lead", "graphite", "silicon", "titanium", "metaglass", "thorium"},
        {"copper", "lead", "graphite", "silicon", "titanium", "metaglass", "thorium", "plastanium"},
        {"copper", "lead", "graphite", "silicon", "titanium", "metaglass", "thorium", "plastanium", "surge-alloy"},
    )
    paliers_cap = ({"energy"}, {"energy", "liquids"}, {"energy", "liquids"})
    # Tailles canoniques + variees pour revisiter les memes signatures et permettre un vrai apprentissage sans bruit
    tailles_ref = [(24, 24), (30, 28), (35, 35), (42, 38), (49, 38), (54, 46), (60, 60)]
    if random.random() < 0.70:
        w_rnd, h_rnd = random.choice(tailles_ref)
    else:
        w_rnd = random.randrange(20, 62, 4)
        h_rnd = random.randrange(20, 58, 4)
    mat_rnd = set(random.choice(paliers_mat))
    cap_rnd = set(random.choice(paliers_cap))
    am_rnd = {m for m in mat_rnd if m in ("copper", "lead", "graphite", "silicon", "thorium", "plastanium", "surge-alloy", "metaglass")}
    return w_rnd, h_rnd, mat_rnd, cap_rnd, am_rnd


def meil_fit_maj(cerveau: dict, cle: str, fit_act: float) -> bool:
    ancien = cerveau.get("hall_of_fame", {}).get(cle, {}).get("best_fitness", -1e12)
    return fit_act > ancien


def main():
    analyseur = argparse.ArgumentParser()
    analyseur.add_argument("largeur", type=int)
    analyseur.add_argument("hauteur", type=int)
    analyseur.add_argument("ressources", nargs="+")
    analyseur.add_argument("--data", default=None)
    analyseur.add_argument("--no-wall", action="store_true")
    analyseur.add_argument("--duree", type=float, default=30.0)
    analyseur.add_argument("--anti-air", type=float, default=15.0)
    analyseur.add_argument("--out", default=".")
    analyseur.add_argument("--ammo", nargs="*", default=[])
    analyseur.add_argument("--train", action="store_true")
    analyseur.add_argument("--brain", default=None)
    args_cli = analyseur.parse_args()

    larg_g, haut_g, liste_res = args_cli.largeur, args_cli.hauteur, args_cli.ressources
    ens_ammo = set(args_cli.ammo) if args_cli.ammo else set()
    chemin_json = liste_res.pop() if (liste_res and liste_res[-1].lower().endswith(".json")) else args_cli.data
    quota_aa = max(0.0, min(100.0, args_cli.anti_air)) / 100.0
    rep_script = os.path.dirname(os.path.abspath(__file__))
    chemin_cerveau = args_cli.brain or os.path.join(rep_script, "mindustry_brain.json")

    ens_mat, ens_cap = phase0_validation(larg_g, haut_g, liste_res, chemin_json)
    cat_t, cat_log, cat_liq, cat_murs, cat_en, cat_soin, cat_logique = phase1_chargement(chemin_json, ens_mat, ens_cap, ens_ammo)
    cadre_z, _, _ = calculer_zone_tourelles(larg_g, haut_g, args_cli.no_wall)
    lim_cible_y = -8

    etat_cerveau = _charger_cerveau(chemin_cerveau)
    cle_sig = _cle_signature_cerveau(larg_g, haut_g, ens_mat, ens_cap, ens_ammo, args_cli.no_wall, quota_aa)
    entree_hof = etat_cerveau["hall_of_fame"].get(cle_sig, {})
    meilleur_gen = entree_hof.get("best_genome") or _predire_genome_neuronal(
        etat_cerveau, larg_g, haut_g, cadre_z, ens_mat, ens_cap, ens_ammo, cat_t, 0.0
    )

    meilleur_fit, meilleur_dps, meilleur_plan, meilleures_t, meilleur_duo = _evaluer_complexe_complet(
        larg_g, haut_g, args_cli.no_wall, lim_cible_y, cadre_z, ens_mat, ens_cap,
        ens_ammo, quota_aa, cat_t, cat_soin, cat_log, cat_liq, cat_en, cat_murs,
        cat_logique, meilleur_gen, retourner_plan=True
    )

    arret_demande = False
    evals_cible_cumul = int(entree_hof.get("target_evals", 0)) + 1
    stag_cible_cumul = int(entree_hof.get("stagnation_evals", 0))
    elite_pool = [(meilleur_fit, meilleur_gen)]

    def _maj_hof_cible(sig_s, fit_s, dps_s, gen_s, evals_s, stag_s):
        ent_act = etat_cerveau["hall_of_fame"].get(sig_s, {})
        if meil_fit_maj(etat_cerveau, sig_s, fit_s) or not ent_act:
            etat_cerveau["hall_of_fame"][sig_s] = {
                "best_fitness": fit_s,
                "best_dps": dps_s,
                "best_genome": gen_s or {},
                "target_evals": max(evals_s, int(ent_act.get("target_evals", 0))),
                "stagnation_evals": stag_s,
            }
        else:
            ent_act["target_evals"] = max(evals_s, int(ent_act.get("target_evals", 0)))
            ent_act["stagnation_evals"] = stag_s

    def _sauvegarde_urgente(sig_s, fit_s, dps_s, plan_s, gen_s):
        _maj_hof_cible(sig_s, fit_s, dps_s, gen_s, evals_cible_cumul, stag_cible_cumul)
        _sauvegarder_cerveau_atomique(chemin_cerveau, etat_cerveau)
        if plan_s is not None:
            phase8_generer_fichiers(plan_s, args_cli.out)
        cg_p, ci_p = _calculer_pourcentages_convergence(etat_cerveau, sig_s)
        print(
            f"\n[SAUVEGARDE URGENTE] Cerveau et schema sauvegardes | "
            f"Convergence Globale: {cg_p:07.3f}% | "
            f"Convergence Input ({larg_g}x{haut_g}): {ci_p:07.3f}%",
            flush=True
        )

    def signal_handler(sig, frame):
        nonlocal arret_demande
        if arret_demande:
            return
        arret_demande = True
        print("\n[INTERRUPTION] Signal d'arret recu. Sauvegarde de securite en cours...", flush=True)
        _sauvegarde_urgente(cle_sig, meilleur_fit, meilleur_dps, meilleur_plan, meilleur_gen)
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal_handler)

    def surveillance_batterie():
        while not arret_demande:
            try:
                import psutil
                battery = psutil.sensors_battery()
                if battery and (battery.percent < 3.0 or (not battery.power_plugged and battery.percent < 4.0)):
                    print(f"\n[ALERTE BATTERIE] Niveau critique ({battery.percent}%). Sauvegarde d'urgence...", flush=True)
                    _sauvegarde_urgente(cle_sig, meilleur_fit, meilleur_dps, meilleur_plan, meilleur_gen)
                    os._exit(0)
            except Exception:
                pass
            import time
            time.sleep(10)

    thread_batt = threading.Thread(target=surveillance_batterie, daemon=True)
    thread_batt.start()

    _maj_hof_cible(cle_sig, meilleur_fit, meilleur_dps, meilleur_gen, evals_cible_cumul, stag_cible_cumul)
    if args_cli.train:
        cg_init, ci_init = _calculer_pourcentages_convergence(etat_cerveau, cle_sig)
        print(
            f"[TRAIN V19 SIDE-BUS + BFS + OVERRANGE] Cible: {cle_sig} | Fit initial: {meilleur_fit:.0f} | "
            f"Conv Globale: {cg_init:07.3f}% | Conv Input ({larg_g}x{haut_g}): {ci_init:07.3f}%",
            flush=True
        )
        nb_workers = max(1, (os.cpu_count() or 4) - 1)
        try:
            with ProcessPoolExecutor(max_workers=nb_workers, initializer=_init_worker_pool) as executor:
                ep_loc = 0
                while not arret_demande:
                    ep_loc += 1
                    # Recuit d'exploration : decroit de 0.50 vers 0.10 avec les evaluations
                    expl_cur = max(0.10, 0.50 * math.exp(-evals_cible_cumul / 350.0))
                    intens_mut = max(0.35, 1.15 * math.exp(-evals_cible_cumul / 500.0))
                    futurs = []
                    for idx_w in range(nb_workers):
                        # 75% des workers sur la cible (50% mutation elite + 25% neuronal recuit), 25% universel
                        if idx_w % 4 in (0, 1):
                            parent_gen = random.choice(elite_pool)[1]
                            g_t = _muter_genome_champion(parent_gen, etat_cerveau, larg_g, haut_g, cadre_z, ens_mat, ens_cap, ens_ammo, cat_t, intens_mut)
                            futurs.append(executor.submit(
                                _worker_evaluer_leger, True, cle_sig, chemin_json,
                                larg_g, haut_g, args_cli.no_wall, lim_cible_y, cadre_z,
                                ens_mat, ens_cap, ens_ammo, quota_aa, g_t
                            ))
                        elif idx_w % 4 == 2:
                            g_t = _predire_genome_neuronal(etat_cerveau, larg_g, haut_g, cadre_z, ens_mat, ens_cap, ens_ammo, cat_t, expl_cur)
                            futurs.append(executor.submit(
                                _worker_evaluer_leger, True, cle_sig, chemin_json,
                                larg_g, haut_g, args_cli.no_wall, lim_cible_y, cadre_z,
                                ens_mat, ens_cap, ens_ammo, quota_aa, g_t
                            ))
                        else:
                            w_u, h_u, m_u, c_u, a_u = _tirer_scenario_universel()
                            ct_u, _, _, _, _, _, _ = phase1_chargement(chemin_json, m_u, c_u, a_u)
                            if ct_u:
                                cz_u, _, _ = calculer_zone_tourelles(w_u, h_u, False)
                                sig_u = _cle_signature_cerveau(w_u, h_u, m_u, c_u, a_u, False, 0.15)
                                deja_connu = sig_u in etat_cerveau["hall_of_fame"]
                                # Baseline propre (exploration=0.0) lors de la premiere visite pour eviter toute pollution !
                                g_u = _predire_genome_neuronal(etat_cerveau, w_u, h_u, cz_u, m_u, c_u, a_u, ct_u, expl_cur if deja_connu else 0.0)
                                futurs.append(executor.submit(
                                    _worker_evaluer_leger, False, sig_u, chemin_json,
                                    w_u, h_u, False, lim_cible_y, cz_u,
                                    m_u, c_u, a_u, 0.15, g_u
                                ))

                    for fut in as_completed(futurs):
                        if arret_demande:
                            break
                        try:
                            est_cible, sig_ev, w_ev, h_ev, m_ev, c_ev, fit_c, dps_c, gen_ev = fut.result()
                            etat_cerveau["total_episodes"] = int(etat_cerveau.get("total_episodes", 0)) + 1
                            if est_cible:
                                evals_cible_cumul += 1
                                if fit_c > meilleur_fit + 1.0:
                                    gain = fit_c - meilleur_fit
                                    stag_cible_cumul = 0
                                    etat_cerveau["global_stagnation"] = 0
                                    meilleur_gen = gen_ev
                                    meilleur_fit, meilleur_dps, meilleur_plan, meilleures_t, meilleur_duo = _evaluer_complexe_complet(
                                        larg_g, haut_g, args_cli.no_wall, lim_cible_y, cadre_z, ens_mat, ens_cap,
                                        ens_ammo, quota_aa, cat_t, cat_soin, cat_log, cat_liq, cat_en, cat_murs,
                                        cat_logique, meilleur_gen, retourner_plan=True
                                    )
                                    elite_pool.append((meilleur_fit, meilleur_gen))
                                    elite_pool.sort(key=lambda x: -x[0])
                                    elite_pool = elite_pool[:4]
                                    _apprendre_politique_neuronale(etat_cerveau, larg_g, haut_g, ens_mat, ens_cap, meilleur_gen, gain)
                                    _maj_hof_cible(cle_sig, meilleur_fit, meilleur_dps, meilleur_gen, evals_cible_cumul, stag_cible_cumul)
                                    _sauvegarder_cerveau_atomique(chemin_cerveau, etat_cerveau)
                                    phase8_generer_fichiers(meilleur_plan, args_cli.out)
                                    cg_r, ci_r = _calculer_pourcentages_convergence(etat_cerveau, cle_sig)
                                    print(
                                        f"[RECORD CIBLE Ep {ep_loc:05d}] "
                                        f"Conv Globale: {cg_r:07.3f}% | Conv Input ({larg_g}x{haut_g}): {ci_r:07.3f}% | "
                                        f"Fit: {meilleur_fit:.0f} | DPS: {meilleur_dps:.0f} | "
                                        f"Tourelles: {len(meilleures_t)} | BFS: {meilleur_plan.meta.get('bfs_ammo_connected')}",
                                        flush=True
                                    )
                                else:
                                    stag_cible_cumul += 1
                                    etat_cerveau["global_stagnation"] = int(etat_cerveau.get("global_stagnation", 0)) + 1
                                    if len(elite_pool) < 4 or fit_c > elite_pool[-1][0]:
                                        elite_pool.append((fit_c, gen_ev))
                                        elite_pool.sort(key=lambda x: -x[0])
                                        elite_pool = elite_pool[:4]
                                    _maj_hof_cible(cle_sig, meilleur_fit, meilleur_dps, meilleur_gen, evals_cible_cumul, stag_cible_cumul)
                            else:
                                etat_cerveau["universal_episodes"] = int(etat_cerveau.get("universal_episodes", 0)) + 1
                                ent_u = etat_cerveau["hall_of_fame"].get(sig_ev)
                                if ent_u is None:
                                    # Premiere visite : enregistre la baseline sans polluer la politique neuronale !
                                    etat_cerveau["hall_of_fame"][sig_ev] = {
                                        "best_fitness": fit_c, "best_dps": dps_c,
                                        "best_genome": gen_ev, "target_evals": 1, "stagnation_evals": 0
                                    }
                                elif fit_c > float(ent_u.get("best_fitness", -1e12)) + 1.0:
                                    gain_u = fit_c - float(ent_u["best_fitness"])
                                    etat_cerveau["global_stagnation"] = 0
                                    _apprendre_politique_neuronale(etat_cerveau, w_ev, h_ev, m_ev, c_ev, gen_ev, gain_u)
                                    etat_cerveau["hall_of_fame"][sig_ev] = {
                                        "best_fitness": fit_c, "best_dps": dps_c, "best_genome": gen_ev,
                                        "target_evals": int(ent_u.get("target_evals", 0)) + 1, "stagnation_evals": 0
                                    }
                                else:
                                    ent_u["target_evals"] = int(ent_u.get("target_evals", 0)) + 1
                                    ent_u["stagnation_evals"] = int(ent_u.get("stagnation_evals", 0)) + 1
                                    etat_cerveau["global_stagnation"] = int(etat_cerveau.get("global_stagnation", 0)) + 1
                        except Exception:
                            pass

                    if ep_loc % 5 == 0:
                        tot_ep = int(etat_cerveau.get("total_episodes", 0))
                        nb_hof = len(etat_cerveau.get("hall_of_fame", {}))
                        cg_p, ci_p = _calculer_pourcentages_convergence(etat_cerveau, cle_sig)
                        print(
                            f"[CONV Ep {ep_loc:05d} | Evals: {tot_ep:07d}] "
                            f"Conv Globale: {cg_p:07.3f}% | Conv Input ({larg_g}x{haut_g}): {ci_p:07.3f}% | "
                            f"Fit: {meilleur_fit:.0f} | DPS: {meilleur_dps:.0f} | "
                            f"Stag: {stag_cible_cumul} | Expl: {expl_cur:.2f} | HoF: {nb_hof}",
                            flush=True
                        )
                    if ep_loc % 20 == 0:
                        _sauvegarder_cerveau_atomique(chemin_cerveau, etat_cerveau)
                    if ep_loc % 100 == 0:
                        if len(_CACHE_EVAL_SCORES) >= TAILLE_MAX_CACHE_EVAL:
                            _CACHE_EVAL_SCORES.clear()
                        gc.collect()
        except Exception:
            _sauvegarde_urgente(cle_sig, meilleur_fit, meilleur_dps, meilleur_plan, meilleur_gen)

    _maj_hof_cible(cle_sig, meilleur_fit, meilleur_dps, meilleur_gen, evals_cible_cumul, stag_cible_cumul)
    _sauvegarder_cerveau_atomique(chemin_cerveau, etat_cerveau)

    phase8_generer_fichiers(meilleur_plan, args_cli.out)
    nb_aa = sum(1 for t in meilleures_t if t.targets_air)
    pct_aa = (100.0 * nb_aa / max(1, len(meilleures_t)))
    cg_fin, ci_fin = _calculer_pourcentages_convergence(etat_cerveau, cle_sig)
    print(
        f"\n[OK V19] Tourelles: {len(meilleures_t)} | Anti-Air: {pct_aa:.0f}% | "
        f"Ammo: {meilleur_duo} | DPS: {meilleur_dps:.0f} | "
        f"BFS: {meilleur_plan.meta.get('bfs_ammo_connected')} | "
        f"SideBus: {meilleur_plan.meta.get('side_bus_mode')} (MD={meilleur_plan.meta.get('has_mass_driver')}) | "
        f"Conv Globale: {cg_fin:07.3f}% | Conv Input ({larg_g}x{haut_g}): {ci_fin:07.3f}%",
        flush=True
    )


if __name__ == "__main__":
    main()
