#!/usr/bin/env python3
"""Génère un calendrier Markdown, semaine par semaine, à partir de horaires.txt.

Usage:
    python3 horaires2md.py [HORAIRES] [-o SORTIE]

HORAIRES (par défaut : horaires.txt à côté du script) est un CSV :
    cours, excel[, feuille]
    Mégadonnées, /chemin/vers/horaire.xlsx
    Support technique, /chemin/vers/horaire.xlsx, groupe1

Pour chaque fichier Excel, la feuille utilisée est celle indiquée dans la
3e colonne, sinon la première feuille qui contient une colonne « Date ».
Les colonnes Semaine, Cours et Date servent au classement ; toutes les autres
colonnes (Sujet, Théorie, Exercice, Évaluation, ...) forment le détail.

Les cours sont regroupés par semaine de calendrier (lundi au dimanche), puis
par jour et par heure. Les liens Markdown relatifs (ex. lecons/x.md) sont
réécrits pour pointer vers le dossier wiki/ du cours, s'il existe.

Requires: pip install openpyxl
"""
import argparse
import csv
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import openpyxl

JOURS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]
COLONNES_CLES = {"semaine", "cours", "date"}
VALEURS_VIDES = {"", "#REF!", "#N/A", "#VALUE!", "None"}
LIEN = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
BR = re.compile(r"<br\s*/?>", re.IGNORECASE)


def lire_horaires(chemin):
    with open(chemin, newline="", encoding="utf-8") as f:
        lignes = [[c.strip() for c in l] for l in csv.reader(f) if any(c.strip() for c in l)]
    if lignes and lignes[0][0].lower() == "cours":
        lignes = lignes[1:]
    return [(l[0], Path(l[1]).expanduser(), l[2] if len(l) > 2 and l[2] else None)
            for l in lignes]


def parse_date(valeur):
    if isinstance(valeur, datetime):
        return valeur
    if isinstance(valeur, date):
        return datetime(valeur.year, valeur.month, valeur.day)
    if isinstance(valeur, str) and valeur.strip():
        try:
            return datetime.fromisoformat(" ".join(valeur.split()))
        except ValueError:
            return None
    return None


def choisir_feuille(wb, nom, fichier):
    if nom:
        if nom not in wb.sheetnames:
            sys.exit(f"{fichier} : feuille « {nom} » introuvable ({', '.join(wb.sheetnames)})")
        return wb[nom]
    for ws in wb:
        entete = next(ws.iter_rows(max_row=1, values_only=True), ())
        if any(str(c).strip().lower() == "date" for c in entete if c):
            return ws
    sys.exit(f"{fichier} : aucune feuille avec une colonne « Date »")


def reecrire_liens(texte, wiki, dossier_sortie):
    if not wiki:
        return texte

    def remplace(m):
        cible = m.group(2)
        if re.match(r"^[a-z]+:|^/|^#", cible):
            return m.group(0)
        chemin = wiki / cible
        # Chemin relatif seulement si la sortie est dans la même arborescence
        if os.path.commonpath([wiki, dossier_sortie]) not in ("/", str(Path.home())):
            chemin = os.path.relpath(chemin, dossier_sortie)
        return f"[{m.group(1)}](<{chemin}>)"

    return LIEN.sub(remplace, texte)


def elements(valeur):
    """Découpe une cellule en éléments (séparés par <br/> ou des retours de ligne)."""
    if valeur is None:
        return []
    morceaux = [m.strip() for m in re.split(r"\n", BR.sub("\n", str(valeur)))]
    return [m for m in morceaux if m not in VALEURS_VIDES]


def lire_cours(nom, fichier, feuille, dossier_sortie):
    wb = openpyxl.load_workbook(fichier, data_only=True, read_only=True)
    ws = choisir_feuille(wb, feuille, fichier)
    rangees = ws.iter_rows(values_only=True)
    entete = [str(c).strip() if c is not None else "" for c in next(rangees)]
    index = {c.lower(): i for i, c in enumerate(entete)}
    if "date" not in index:
        sys.exit(f"{fichier} [{ws.title}] : pas de colonne « Date »")
    wiki = fichier.parent.parent / "wiki"
    wiki = wiki if wiki.is_dir() else None

    seances, ignorees = [], 0
    for r in rangees:
        if all(c is None or str(c).strip() == "" for c in r):
            continue
        quand = parse_date(r[index["date"]])
        if not quand:
            ignorees += 1
            continue
        details = []
        for i, col in enumerate(entete):
            if not col or col.lower() in COLONNES_CLES or i >= len(r):
                continue
            items = [reecrire_liens(t, wiki, dossier_sortie) for t in elements(r[i])]
            if items:
                details.append((col, items))
        get = lambda k: r[index[k]] if k in index and index[k] < len(r) else None
        seances.append({
            "nom": nom, "quand": quand, "semaine": get("semaine"),
            "numero": get("cours"), "details": details,
        })
    wb.close()
    if ignorees:
        print(f"{nom} : {ignorees} ligne(s) sans date valide ignorée(s)", file=sys.stderr)
    return ws.title, seances


def fmt_jour(d):
    return f"{JOURS[d.weekday()]} {d.day} {MOIS[d.month - 1]}"


def fmt_plage(lundi):
    fin = lundi + timedelta(days=4)
    if lundi.month == fin.month:
        return f"{lundi.day} au {fin.day} {MOIS[fin.month - 1]} {fin.year}"
    if lundi.year == fin.year:
        return f"{lundi.day} {MOIS[lundi.month - 1]} au {fin.day} {MOIS[fin.month - 1]} {fin.year}"
    return f"{lundi.day} {MOIS[lundi.month - 1]} {lundi.year} au {fin.day} {MOIS[fin.month - 1]} {fin.year}"


def fmt_heure(d):
    return f"{d.hour} h {d.minute:02d}"


def generer(seances, sources):
    par_semaine = defaultdict(list)
    for s in seances:
        lundi = s["quand"].date() - timedelta(days=s["quand"].weekday())
        par_semaine[lundi].append(s)

    out = ["# Calendrier", ""]
    out += [f"- **{nom}** : `{fichier}` (feuille *{feuille}*)" for nom, fichier, feuille in sources]
    out.append("")

    for n, lundi in enumerate(sorted(par_semaine), 1):
        out += [f"## Semaine {n} — du {fmt_plage(lundi)}", ""]
        par_jour = defaultdict(list)
        for s in par_semaine[lundi]:
            par_jour[s["quand"].date()].append(s)
        for jour in sorted(par_jour):
            out += [f"### {fmt_jour(jour)}", ""]
            for s in sorted(par_jour[jour], key=lambda s: (s["quand"], s["nom"])):
                info = ", ".join(x for x in (
                    f"cours {s['numero']}" if s["numero"] is not None else "",
                    f"semaine {s['semaine']}" if s["semaine"] is not None else "",
                ) if x)
                out.append(f"#### {fmt_heure(s['quand'])} — {s['nom']}" + (f" ({info})" if info else ""))
                out.append("")
                if not s["details"]:
                    out += ["*Aucun détail.*", ""]
                    continue
                for col, items in s["details"]:
                    if len(items) == 1:
                        out.append(f"- **{col}** : {items[0]}")
                    else:
                        out.append(f"- **{col}** :")
                        out += [f"  - {t}" for t in items]
                out.append("")
    return "\n".join(out).rstrip() + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("horaires", nargs="?", default=Path(__file__).with_name("horaires.txt"), type=Path)
    p.add_argument("-o", "--sortie", default=Path("calendrier.md"), type=Path,
                   help="fichier Markdown à créer (défaut : calendrier.md)")
    args = p.parse_args()

    dossier_sortie = args.sortie.resolve().parent
    seances, sources = [], []
    for nom, fichier, feuille in lire_horaires(args.horaires):
        if not fichier.exists():
            print(f"{nom} : fichier introuvable : {fichier}", file=sys.stderr)
            continue
        titre, s = lire_cours(nom, fichier, feuille, dossier_sortie)
        sources.append((nom, fichier, titre))
        seances += s

    if not seances:
        sys.exit("Aucune séance trouvée.")
    args.sortie.write_text(generer(seances, sources), encoding="utf-8")
    print(f"{len(seances)} séances écrites dans {args.sortie}")


if __name__ == "__main__":
    main()
