#!/usr/bin/env python3
"""
copy-xcode-project.py - Copie un projet Xcode dans un autre dossier pour qu'il
compile à son nouvel emplacement.

Ce que le script fait :
  1. Copie le dossier du projet en excluant ce qui est propre à l'ancien
     emplacement (build/, DerivedData/, .build/, *.xcuserstate, .DS_Store).
  2. Remplace le chemin absolu de l'ancien dossier par le nouveau dans les
     fichiers de configuration Xcode (.pbxproj, .xcproj, .xcworkspacedata, .xcscheme,
     .xcconfig, .xctestplan).
  3. Recalcule les chemins relatifs qui sortent du dossier du projet
     (ex. « ../PartageCommun/Utils.swift » ou un package Swift local
     « ../MonPackage ») pour qu'ils pointent toujours vers le même fichier
     depuis le nouvel emplacement.
  4. Affiche les références qui pourraient encore poser problème.

Usage:   ./copy-xcode-project.py <dossier-source> <dossier-destination> [--no-git]
Exemple: ./copy-xcode-project.py ~/projets/MonApp ~/notes_de_cours/demos/MonApp

<dossier-source> peut être le dossier qui contient le .xcodeproj, ou le
.xcodeproj / .xcworkspace lui-même (son dossier parent est alors copié).
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

EXCLUDED_DIRS = {"build", "DerivedData", ".build"}
EXCLUDED_FILES = {".DS_Store"}
EXCLUDED_SUFFIXES = (".xcuserstate",)
TEXT_SUFFIXES = (".pbxproj", ".xcproj", ".xcworkspacedata", ".xcscheme", ".xcconfig", ".xctestplan")
SKIP_WALK = {".git", "node_modules"}

warnings = []


def warn(msg):
    warnings.append(msg)


def is_inside(path, root):
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path == root or path.startswith(root + os.sep)


def translate(path, src, dst):
    """Chemin équivalent dans la copie, pour un chemin situé dans src."""
    return os.path.normpath(os.path.join(dst, os.path.relpath(path, src)))


def walk_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_WALK]
        for name in filenames:
            yield os.path.join(dirpath, name)


def find_bundles(root, suffix):
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_WALK]
        for d in dirnames:
            if d.endswith(suffix):
                found.append(os.path.join(dirpath, d))
    return found


# --------------------------------------------------------------------------
# 1. Copie
# --------------------------------------------------------------------------

def ignore(dirpath, names):
    ignored = set()
    for n in names:
        full = os.path.join(dirpath, n)
        if os.path.isdir(full) and not os.path.islink(full) and n in EXCLUDED_DIRS:
            ignored.add(n)
        elif n in EXCLUDED_FILES or n.endswith(EXCLUDED_SUFFIXES):
            ignored.add(n)
    return ignored


def make_ignore(no_git):
    def _ignore(dirpath, names):
        ignored = ignore(dirpath, names)
        if no_git and ".git" in names:
            ignored.add(".git")
        return ignored
    return _ignore


# --------------------------------------------------------------------------
# 2. Chemins absolus
# --------------------------------------------------------------------------

def replace_absolute_paths(src_variants, dst):
    """Remplace chaque variante du chemin source par dst dans les fichiers texte Xcode."""
    # La plus longue d'abord, pour ne pas remplacer un préfixe d'une autre variante.
    patterns = [
        re.compile(re.escape(v) + r'(?=[/"\'<>;,\s)]|$)', re.MULTILINE)
        for v in sorted(src_variants, key=len, reverse=True)
    ]
    changed = []
    for f in walk_files(dst):
        if not f.endswith(TEXT_SUFFIXES):
            continue
        try:
            with open(f, encoding="utf-8") as fh:
                text = fh.read()
        except (UnicodeDecodeError, OSError):
            continue
        new = text
        for p in patterns:
            new = p.sub(lambda _m: dst, new)
        if new != text:
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(new)
            changed.append(f)
    return changed


# --------------------------------------------------------------------------
# 3a. Chemins relatifs dans project.pbxproj
# --------------------------------------------------------------------------

def quote_pbx(value):
    if re.fullmatch(r"[A-Za-z0-9_$/:.\-]+", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def set_pbx_key(text, obj_id, key, new_value):
    """Remplace « key = ...; » dans l'objet obj_id du texte d'un project.pbxproj."""
    m = re.search(r"^\t\t" + re.escape(obj_id) + r"\b.*$", text, re.MULTILINE)
    if not m:
        return text, False
    start = m.start()
    if m.group(0).rstrip().endswith("};"):  # objet sur une seule ligne
        end = m.end()
    else:
        e = re.compile(r"^\t\t\};", re.MULTILINE).search(text, m.end())
        if not e:
            return text, False
        end = e.end()
    block = text[start:end]
    value_re = r'(?:"(?:[^"\\]|\\.)*"|[^;\s]+)'
    new_block, n = re.subn(
        r"(?<![A-Za-z])" + key + r" = " + value_re + r";",
        lambda _m: f"{key} = {quote_pbx(new_value)};",
        block,
        count=1,
    )
    if not n:
        return text, False
    return text[:start] + new_block + text[end:], True


def fix_pbxproj(src_xcodeproj, src, dst):
    pbx_src = os.path.join(src_xcodeproj, "project.pbxproj")
    pbx_dst = translate(pbx_src, src, dst)
    if not os.path.isfile(pbx_src) or not os.path.isfile(pbx_dst):
        return []
    try:
        data = json.loads(subprocess.run(
            ["plutil", "-convert", "json", "-o", "-", pbx_src],
            check=True, capture_output=True, text=True).stdout)
    except (subprocess.CalledProcessError, json.JSONDecodeError, FileNotFoundError):
        warn(f"Impossible de lire {pbx_src} (plutil) : chemins relatifs non vérifiés.")
        return []

    objects = data["objects"]
    root = objects[data["rootObject"]]
    project_dir = os.path.normpath(os.path.join(
        os.path.dirname(src_xcodeproj), root.get("projectDirPath", "") or ""))

    parent = {}
    for oid, obj in objects.items():
        for child in obj.get("children", []):
            parent[child] = oid

    cache = {}

    def base_of(oid):
        """Dossier par rapport auquel le « path » de l'objet est interprété."""
        obj = objects[oid]
        tree = obj.get("sourceTree", "<group>")
        if tree == "SOURCE_ROOT":
            return project_dir
        if tree == "<group>":
            p = parent.get(oid)
            return resolve(p) if p else project_dir
        return None  # <absolute>, BUILT_PRODUCTS_DIR, SDKROOT, ...

    def resolve(oid):
        if oid in cache:
            return cache[oid]
        obj = objects[oid]
        if obj.get("sourceTree") == "<absolute>":
            result = os.path.normpath(obj.get("path", "/"))
        else:
            base = base_of(oid)
            result = None if base is None else os.path.normpath(os.path.join(base, obj.get("path", "")))
        cache[oid] = result
        return result

    with open(pbx_dst, encoding="utf-8") as fh:
        text = fh.read()
    fixes = []

    # Fichiers et groupes
    for oid, obj in objects.items():
        path = obj.get("path")
        if not path or os.path.isabs(path) or ".." not in path.split("/"):
            continue
        base = base_of(oid)
        target = resolve(oid)
        if base is None or target is None:
            continue
        if not is_inside(base, src) or is_inside(target, src):
            continue
        new_path = os.path.relpath(target, translate(base, src, dst))
        text, ok = set_pbx_key(text, oid, "path", new_path)
        if ok:
            fixes.append((path, new_path, target))
        else:
            warn(f"{pbx_dst} : impossible de corriger « {path} » (objet {oid}).")

    # Packages Swift locaux (relatifs au dossier du projet)
    for oid, obj in objects.items():
        if obj.get("isa") != "XCLocalSwiftPackageReference":
            continue
        rel = obj.get("relativePath", "")
        if os.path.isabs(rel):
            continue
        target = os.path.normpath(os.path.join(project_dir, rel))
        if is_inside(target, src) or not is_inside(project_dir, src):
            continue
        new_rel = os.path.relpath(target, translate(project_dir, src, dst))
        text, ok = set_pbx_key(text, oid, "relativePath", new_rel)
        if ok:
            fixes.append((rel, new_rel, target))
        else:
            warn(f"{pbx_dst} : impossible de corriger le package local « {rel} ».")

    # Réglages de build qui remontent au-dessus du projet : non corrigés automatiquement.
    for m in re.finditer(r"\$[({](?:SRCROOT|PROJECT_DIR|SOURCE_ROOT)[)}]/\.\.[^\";\n]*", text):
        warn(f"{os.path.basename(pbx_dst)} : réglage de build qui sort du projet : {m.group(0)}")

    if fixes:
        with open(pbx_dst, "w", encoding="utf-8") as fh:
            fh.write(text)

    for _, _, target in fixes:
        if not os.path.exists(target):
            warn(f"Référence vers un fichier introuvable (déjà manquant dans la source) : {target}")
    return [(pbx_dst, old, new) for old, new, _ in fixes]


# --------------------------------------------------------------------------
# 3b. Chemins relatifs dans project.xcproj (nouveau format texte d'Xcode)
# --------------------------------------------------------------------------

def parse_relaxed_json(text):
    """JSON avec virgules finales, comme dans project.xcproj."""
    cleaned = re.sub(r'"(?:[^"\\]|\\.)*"|,(\s*[}\]])',
                     lambda m: m.group(1) if m.group(1) is not None else m.group(0), text)
    return json.loads(cleaned)


def fix_xcproj(src_xcodeproj, src, dst):
    f_src = os.path.join(src_xcodeproj, "project.xcproj")
    f_dst = translate(f_src, src, dst)
    if not os.path.isfile(f_src) or not os.path.isfile(f_dst):
        return []
    try:
        with open(f_src, encoding="utf-8") as fh:
            data = parse_relaxed_json(fh.read())
    except (ValueError, OSError):
        warn(f"Impossible de lire {f_src} : chemins relatifs non vérifiés.")
        return []

    project_dir = os.path.dirname(src_xcodeproj)
    with open(f_dst, encoding="utf-8") as fh:
        text = fh.read()
    path_re = re.compile(r'"path"\s*:\s*("(?:[^"\\]|\\.)*")')
    cursor = 0
    fixes = []

    def resolve(base, path):
        if base is None or path.startswith("<"):
            return None
        return os.path.normpath(os.path.join(base, path))

    # Parcours dans l'ordre du fichier : chaque clé "path" rencontrée correspond
    # à l'occurrence suivante de "path": dans le texte.
    def walk(node, base, in_files):
        nonlocal text, cursor
        if isinstance(node, list):
            for item in node:
                walk(item, base, in_files)
            return
        if not isinstance(node, dict):
            if isinstance(node, str) and node.startswith("../") and not in_files:
                warn(f"{os.path.basename(f_dst)} : référence hors projet non corrigée : {node}")
            return
        own_path = node.get("path") if isinstance(node.get("path"), str) else None
        child_base = resolve(base, own_path) if own_path is not None else base
        for key, value in node.items():
            if key == "path" and isinstance(value, str):
                m = path_re.search(text, cursor)
                if not m:
                    continue
                cursor = m.end()
                target = resolve(base, value) if in_files and not os.path.isabs(value) else None
                if target and is_inside(base, src) and not is_inside(target, src):
                    new_value = os.path.relpath(target, translate(base, src, dst))
                    replacement = json.dumps(new_value, ensure_ascii=False)
                    text = text[:m.start(1)] + replacement + text[m.end(1):]
                    cursor = m.start(1) + len(replacement)
                    fixes.append((f_dst, value, new_value))
                    if not os.path.exists(target):
                        warn(f"Référence vers un fichier introuvable (déjà manquant dans la source) : {target}")
            elif key == "children":
                walk(value, child_base, in_files)
            elif key == "files" and node is data:
                walk(value, project_dir, True)
            else:
                walk(value, base, in_files)

    walk(data, project_dir, False)

    for m in re.finditer(r"\$[({](?:SRCROOT|PROJECT_DIR|SOURCE_ROOT)[)}]/\.\.[^\",\n]*", text):
        warn(f"{os.path.basename(f_dst)} : réglage de build qui sort du projet : {m.group(0)}")

    if fixes:
        with open(f_dst, "w", encoding="utf-8") as fh:
            fh.write(text)
    return fixes


# --------------------------------------------------------------------------
# 3c. Chemins relatifs dans les .xcworkspace
# --------------------------------------------------------------------------

def fix_workspace(src_ws, src, dst):
    data_src = os.path.join(src_ws, "contents.xcworkspacedata")
    data_dst = translate(data_src, src, dst)
    if not os.path.isfile(data_src) or not os.path.isfile(data_dst):
        return []
    try:
        tree = ET.parse(data_src)
    except ET.ParseError:
        warn(f"Impossible de lire {data_src} : chemins relatifs non vérifiés.")
        return []

    container_dir = os.path.dirname(src_ws)
    with open(data_dst, encoding="utf-8") as fh:
        text = fh.read()
    cursor = 0
    fixes = []

    def visit(elem, group_dir):
        nonlocal text, cursor
        for child in elem:
            loc = child.get("location")
            child_dir = group_dir
            if loc and ":" in loc:
                kind, rel = loc.split(":", 1)
                base = {"group": group_dir, "container": container_dir}.get(kind)
                target = None if base is None else os.path.normpath(os.path.join(base, rel))
                if target and child.tag == "Group":
                    child_dir = target
                needle = '"' + escape(loc, {'"': "&quot;"}) + '"'
                pos = text.find(needle, cursor)
                if pos >= 0:
                    cursor = pos + len(needle)
                if (target and pos >= 0 and rel and not os.path.isabs(rel)
                        and is_inside(base, src) and not is_inside(target, src)):
                    new_rel = os.path.relpath(target, translate(base, src, dst))
                    new_loc = f"{kind}:{new_rel}"
                    replacement = '"' + escape(new_loc, {'"': "&quot;"}) + '"'
                    text = text[:pos] + replacement + text[pos + len(needle):]
                    cursor = pos + len(replacement)
                    fixes.append((data_dst, loc, new_loc))
            visit(child, child_dir)

    visit(tree.getroot(), container_dir)
    if fixes:
        with open(data_dst, "w", encoding="utf-8") as fh:
            fh.write(text)
    return fixes


# --------------------------------------------------------------------------
# 4. Vérifications finales
# --------------------------------------------------------------------------

def report_external_absolute_paths(dst):
    home = os.path.expanduser("~")
    abs_re = re.compile(r'(?:(?<=")|(?<= )|(?<=absolute:)|(?<==))(/(?:Users|Volumes|private|tmp)/[^";\n]*)')
    seen = set()
    for f in walk_files(dst):
        if not f.endswith(TEXT_SUFFIXES):
            continue
        try:
            with open(f, encoding="utf-8") as fh:
                text = fh.read()
        except (UnicodeDecodeError, OSError):
            continue
        for m in abs_re.finditer(text):
            p = m.group(1).strip()
            if is_inside(p, dst) or (f, p) in seen:
                continue
            seen.add((f, p))
            state = "existe" if os.path.exists(p) else "INTROUVABLE"
            warn(f"{os.path.relpath(f, dst)} : chemin absolu hors projet ({state}) : "
                 f"{p.replace(home, '~', 1)}")


def main():
    ap = argparse.ArgumentParser(
        description="Copie un projet Xcode dans un autre dossier en corrigeant ses chemins.")
    ap.add_argument("source", help="dossier du projet (ou le .xcodeproj / .xcworkspace)")
    ap.add_argument("destination", help="nouveau dossier (ne doit pas exister)")
    ap.add_argument("--no-git", action="store_true", help="ne pas copier le dossier .git")
    args = ap.parse_args()

    src_given = os.path.abspath(os.path.expanduser(args.source.rstrip("/")))
    if src_given.endswith((".xcodeproj", ".xcworkspace")):
        src_given = os.path.dirname(src_given)
    src = os.path.realpath(src_given)
    dst_given = os.path.abspath(os.path.expanduser(args.destination.rstrip("/")))

    if not os.path.isdir(src):
        sys.exit(f"Erreur : '{args.source}' n'est pas un dossier.")
    if os.path.exists(dst_given):
        sys.exit(f"Erreur : le dossier '{args.destination}' existe déjà.")
    if not os.path.isdir(os.path.dirname(dst_given)):
        sys.exit(f"Erreur : le dossier parent de '{args.destination}' n'existe pas.")
    if is_inside(os.path.realpath(os.path.dirname(dst_given)), src):
        sys.exit("Erreur : la destination ne peut pas être à l'intérieur de la source.")

    projects = find_bundles(src, ".xcodeproj")
    workspaces = [w for w in find_bundles(src, ".xcworkspace")
                  if not os.path.dirname(w).endswith(".xcodeproj")]
    if not projects and not workspaces:
        sys.exit(f"Erreur : aucun .xcodeproj ni .xcworkspace trouvé dans '{src}'.")

    print(f"Copie de {src}\n     vers {dst_given}...")
    shutil.copytree(src, dst_given, symlinks=True, ignore=make_ignore(args.no_git))
    dst = os.path.realpath(dst_given)

    src_variants = {src, src_given, os.path.abspath(os.path.expanduser(args.source.rstrip("/")))}
    src_variants = {v for v in src_variants
                    if not v.endswith((".xcodeproj", ".xcworkspace"))}
    changed = replace_absolute_paths(src_variants, dst)
    for f in changed:
        print(f"  chemin absolu mis à jour : {os.path.relpath(f, dst)}")

    fixes = []
    for p in projects:
        fixes += fix_pbxproj(p, src, dst)
        fixes += fix_xcproj(p, src, dst)
    for w in workspaces:
        fixes += fix_workspace(w, src, dst)
    for f, old, new in fixes:
        print(f"  chemin relatif corrigé ({os.path.relpath(f, dst)}) : {old} -> {new}")

    report_external_absolute_paths(dst)

    if warnings:
        print("\nÀ vérifier :")
        for w in warnings:
            print(f"  - {w}")

    main_bundle = (workspaces or projects)[0]
    print(f"\nTerminé! Ouvrir : {translate(main_bundle, src, dst)}")
    if any(os.path.isdir(os.path.join(dst, d)) for d in ("Pods", "Carthage")) or \
            os.path.isfile(os.path.join(dst, "Podfile")):
        print("Note : projet CocoaPods/Carthage, un « pod install » peut être nécessaire.")


if __name__ == "__main__":
    main()
