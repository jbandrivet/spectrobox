"""Refait catalogue.json : les cibles de l'appli, rangées par catalogue.

Les étoiles et le ciel profond viennent des données de la carte du ciel de GotoAndrivet
(ciel_donnees.py), qui sont seulement lues ici. Les « Cibles conseillées » (étoiles
connues et cibles typiques de spectro) et les raies spectrales sont gardées telles quelles.

    python outils/generer_catalogue.py /chemin/vers/goto_andrivet/ciel_donnees.py
"""
import importlib.util
import json
import re
import sys
from pathlib import Path

ICI = Path(__file__).resolve().parent.parent
FICHIER = ICI / "catalogue.json"

SOURCES = (
    "Étoiles : Yale Bright Star Catalogue, 5e éd. (Hoffleit & Warren 1991), via CDS VizieR V/50, "
    "étoiles qui ont un nom propre (noms : Stellarium, culture « modern », licence CC BY-SA 4.0). "
    "Ciel profond : OpenNGC (Mattia Verga, https://github.com/mattiaverga/OpenNGC), licence CC BY-SA 4.0 ; "
    "objets NGC/IC jusqu'à la magnitude 12, Messier et Caldwell ; noms français ajoutés. "
    "Données reprises de la carte du ciel de GotoAndrivet (ciel_donnees.py). Positions J2000, en degrés."
)


def charger_ciel(chemin: Path):
    spec = importlib.util.spec_from_file_location("ciel_donnees", chemin)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(chemin: str) -> None:
    ciel = charger_ciel(Path(chemin))
    ancien = json.loads(FICHIER.read_text(encoding="utf-8"))

    # Cibles conseillées : la liste d'origine sans les Messier (qui ont maintenant leur catalogue)
    conseillees = ancien.get("CATALOGUES", {}).get("Cibles conseillées")
    if not conseillees:
        conseillees = [[nom, ra, dec, 0] for nom, (ra, dec) in ancien["TARGETS"].items()
                       if not re.match(r"M\d", nom)]

    # Un nom ne doit servir qu'une fois dans un même catalogue (deux étoiles peuvent porter le même nom)
    vus: set = set()

    def unique(nom: str) -> str:
        base, n = nom, 2
        while nom in vus:
            nom = f"{base} ({n})"
            n += 1
        vus.add(nom)
        return nom

    etoiles = []
    for ra_h, dec, mag, _bv, nom, bayer in ciel.STARS:        # déjà triées par magnitude
        if nom:
            etoiles.append([unique(f"{nom} ({bayer})" if bayer else nom), round(ra_h * 15, 5), round(dec, 5), 0])

    messier, caldwell, ngc, ic = [], [], [], []
    for desig, ra_h, dec, _mag, _typ, _a, _b, _pa, m, c, fr, _en in ciel.DSO:
        desig = re.sub(r"\s+", " ", desig)
        ra, dec = round(ra_h * 15, 5), round(dec, 5)
        nom_cat = "" if desig.startswith(("C0", "C1")) else desig      # objets Caldwell hors NGC/IC
        if m:
            messier.append((m, [f"M{m}" + (f" {fr}" if fr else f" ({nom_cat})" if nom_cat else ""), ra, dec, m]))
        if c:
            caldwell.append((c, [" ".join(x for x in (f"C{c}", nom_cat, fr) if x), ra, dec, c]))
        if desig.startswith(("NGC ", "IC ")):
            num = int(re.sub(r"\D.*", "", desig.split()[1]) or 0)
            nom = desig + (f" (M{m})" if m else "") + (f" {fr}" if fr else "")
            (ngc if desig.startswith("NGC") else ic).append(((num, desig), [nom, ra, dec, num]))

    def ranger(liste):
        vus.clear()
        return [[unique(o[0])] + o[1:] for _, o in sorted(liste, key=lambda x: x[0])]

    nouveau = {
        "SOURCES": SOURCES,
        "CATALOGUES": {
            "Cibles conseillées": conseillees,
            "Étoiles": etoiles,
            "Messier": ranger(messier),
            "NGC": ranger(ngc),
            "IC": ranger(ic),
            "Caldwell": ranger(caldwell),
        },
        "SPECTRAL_LINES": ancien["SPECTRAL_LINES"],
    }
    # Une ligne par objet : fichier lisible et différences courtes dans git
    lignes = ["{", f'"SOURCES": {json.dumps(SOURCES, ensure_ascii=False)},', '"CATALOGUES": {']
    cats = list(nouveau["CATALOGUES"].items())
    for i, (nom, liste) in enumerate(cats):
        lignes.append(f"{json.dumps(nom, ensure_ascii=False)}: [")
        lignes += [json.dumps(o, ensure_ascii=False) + ("," if j < len(liste) - 1 else "") for j, o in enumerate(liste)]
        lignes.append("]" + ("," if i < len(cats) - 1 else ""))
    lignes += ["},", f'"SPECTRAL_LINES": {json.dumps(nouveau["SPECTRAL_LINES"], ensure_ascii=False)}', "}"]
    FICHIER.write_text("\n".join(lignes) + "\n", encoding="utf-8")
    assert json.loads(FICHIER.read_text(encoding="utf-8")) == nouveau
    for nom, liste in nouveau["CATALOGUES"].items():
        print(f"{nom} : {len(liste)}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
