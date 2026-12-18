//! Construit le paquet .deb dans dist/ (Ubuntu 24.04 ou plus récent, Debian 13 ou plus récent).
//!
//! Depuis le dossier du projet :
//!     mkdir -p dist && rustc -O paquet/faire_deb.rs -o dist/faire_deb && dist/faire_deb
//! Puis joindre les deux .deb de dist/ à la version publiée :
//!     gh release create vX.Y.Z dist/*.deb --title "…" --notes "…"
//! Le fichier sans numéro sert au lien fixe releases/latest/download/…
//!
//! Le contenu du paquet est décrit dans paquet/infos.txt (« Clé: valeur », suite des lignes
//! décalée d'une espace). Rien d'autre que la bibliothèque standard, plus les commandes
//! dpkg-deb, et curl, sha256sum et unzip s'il y a une archive à embarquer.

use std::collections::HashMap;
use std::error::Error;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;

type Res<T> = Result<T, Box<dyn Error>>;

fn lire_infos(chemin: &str) -> Res<HashMap<String, String>> {
    let mut infos: HashMap<String, String> = HashMap::new();
    let mut cle = String::new();
    for ligne in fs::read_to_string(chemin)?.lines() {
        if ligne.starts_with('#') || ligne.trim().is_empty() {
            continue;
        }
        if ligne.starts_with(' ') {
            let v = infos.get_mut(&cle).ok_or("infos.txt : suite de ligne sans clé")?;
            v.push('\n');
            v.push_str(ligne);
        } else {
            let (c, v) = ligne.split_once(':').ok_or_else(|| format!("infos.txt : {ligne}"))?;
            cle = c.trim().to_string();
            infos.insert(cle.clone(), v.trim().to_string());
        }
    }
    Ok(infos)
}

fn ecrire(chemin: &Path, texte: &str, mode: u32) -> Res<()> {
    fs::create_dir_all(chemin.parent().ok_or("chemin sans dossier")?)?;
    fs::write(chemin, texte)?;
    fs::set_permissions(chemin, fs::Permissions::from_mode(mode))?;
    Ok(())
}

fn copier(source: &Path, cible: &Path, mode: u32) -> Res<()> {
    fs::create_dir_all(cible.parent().ok_or("chemin sans dossier")?)?;
    fs::copy(source, cible).map_err(|e| format!("{} : {e}", source.display()))?;
    fs::set_permissions(cible, fs::Permissions::from_mode(mode))?;
    Ok(())
}

fn copier_dossier(source: &Path, cible: &Path) -> Res<()> {
    for e in fs::read_dir(source)? {
        let e = e?;
        let vers = cible.join(e.file_name());
        if e.file_type()?.is_dir() {
            copier_dossier(&e.path(), &vers)?;
        } else {
            copier(&e.path(), &vers, 0o644)?;
        }
    }
    Ok(())
}

/// Dossiers en 755 quel que soit l'umask ; renvoie la taille totale en octets.
fn ranger(dossier: &Path) -> Res<u64> {
    fs::set_permissions(dossier, fs::Permissions::from_mode(0o755))?;
    let mut total = 0;
    for e in fs::read_dir(dossier)? {
        let e = e?;
        total += if e.file_type()?.is_dir() { ranger(&e.path())? } else { e.metadata()?.len().div_ceil(4096) * 4096 };
    }
    Ok(total)
}

fn lancer(programme: &str, args: &[&str]) -> Res<()> {
    let etat = Command::new(programme).args(args).status().map_err(|e| format!("{programme} : {e}"))?;
    if etat.success() { Ok(()) } else { Err(format!("{programme} a échoué").into()) }
}

/// Fichiers demandés ; « *.py » = tous les .py du dossier du projet.
fn fichiers(liste: &str) -> Res<Vec<PathBuf>> {
    let mut r = Vec::new();
    for mot in liste.split_whitespace() {
        if mot == "*.py" {
            for e in fs::read_dir(".")? {
                let nom = PathBuf::from(e?.file_name());
                if nom.extension().is_some_and(|x| x == "py") {
                    r.push(nom);
                }
            }
        } else {
            r.push(PathBuf::from(mot));
        }
    }
    r.sort();
    Ok(r)
}

/// Module Python pur absent de Debian, pris sur PyPI : « module adresse sha256 ».
/// Renvoie ce qu'il faut ajouter au fichier copyright.
fn embarquer(ligne: &str, appli: &Path, paquet: &str) -> Res<String> {
    let mots: Vec<&str> = ligne.split_whitespace().collect();
    let [module, adresse, somme] = mots[..] else { return Err("Embarquer : module adresse sha256".into()) };
    let archive = format!("dist/{}", adresse.rsplit('/').next().unwrap_or("archive.whl"));
    if !Path::new(&archive).exists() {
        lancer("curl", &["-fsSL", "-o", &archive, adresse])?;
    }
    let s = Command::new("sha256sum").arg(&archive).output()?;
    if !String::from_utf8_lossy(&s.stdout).starts_with(somme) {
        return Err(format!("{archive} : somme de contrôle inattendue").into());
    }
    let ouvert = PathBuf::from(format!("dist/{module}.ouvert"));
    let _ = fs::remove_dir_all(&ouvert);
    lancer("unzip", &["-q", &archive, "-d", ouvert.to_str().ok_or("chemin")?])?;
    copier_dossier(&ouvert.join(module), &appli.join(module))?;
    let mut licence = String::new();
    for e in fs::read_dir(&ouvert)? {
        if let Ok(t) = fs::read_to_string(e?.path().join("licenses/LICENSE")) {
            licence = t;
        }
    }
    fs::remove_dir_all(&ouvert)?;
    if licence.is_empty() {
        return Err(format!("{module} : licence introuvable").into());
    }
    let mut texte = format!("\nFiles: usr/share/{paquet}/{module}/*\nCopyright: auteurs de {module} (voir ci-dessous)\n\
                             License: MIT\n");
    for l in licence.trim_end().lines() {
        texte.push_str(&if l.trim().is_empty() { " .\n".to_string() } else { format!(" {}\n", l.trim_end()) });
    }
    Ok(texte)
}

fn main() -> Res<()> {
    let infos = lire_infos("paquet/infos.txt")?;
    let info = |c: &str| infos.get(c).map(String::as_str).ok_or_else(|| format!("infos.txt : il manque {c}"));
    let paquet = info("Paquet")?;
    let version = fs::read_to_string("VERSION")?.trim().to_string();

    fs::create_dir_all("dist")?;
    let racine = PathBuf::from("dist/racine");
    let _ = fs::remove_dir_all(&racine);
    let usr = racine.join("usr");
    let appli = usr.join("share").join(paquet);
    let doc = usr.join("share/doc").join(paquet);

    for f in fichiers(info("Fichiers")?)? {
        copier(&f, &appli.join(&f), 0o644)?;
    }
    copier(Path::new(info("Icone")?), &usr.join(format!("share/icons/hicolor/scalable/apps/{paquet}.svg")), 0o644)?;
    copier(Path::new(&format!("paquet/{paquet}.desktop")),
           &usr.join(format!("share/applications/{paquet}.desktop")), 0o644)?;
    copier(Path::new("README.md"), &doc.join("README.md"), 0o644)?;
    ecrire(&usr.join("bin").join(paquet),
           &format!("#!/bin/sh\nexec /usr/bin/python3 -I /usr/share/{paquet}/main.py \"$@\"\n"), 0o755)?;

    let mut copyright = format!(
        "Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n\
         Upstream-Name: {paquet}\nSource: https://github.com/jbandrivet/{paquet}\n\n\
         Files: *\nCopyright: 2026 Jean-Baptiste Andrivet\nLicense: GPL-3\n \
         Texte complet : /usr/share/common-licenses/GPL-3\n");
    if let Some(e) = infos.get("Embarquer") {
        copyright.push_str(&embarquer(e, &appli, paquet)?);
    }
    ecrire(&doc.join("copyright"), &copyright, 0o644)?;

    // Bouton « Mise à jour » de l'appli (pkexec), si elle en a un
    if Path::new("paquet/auto-maj").exists() {
        copier(Path::new("paquet/auto-maj"), &usr.join(format!("libexec/{paquet}/auto-maj")), 0o755)?;
        copier(Path::new(&format!("paquet/org.{paquet}.policy")),
               &usr.join(format!("share/polkit-1/actions/org.{paquet}.policy")), 0o644)?;
        ecrire(&appli.join(".paquet_deb"), "", 0o644)?;
    }

    // Python compilé à l'installation : /usr/share n'est pas modifiable par l'utilisateur
    let debian = racine.join("DEBIAN");
    ecrire(&debian.join("postinst"), &format!(
        "#!/bin/sh\nset -e\nif [ \"$1\" = configure ] && command -v py3compile >/dev/null; then\n    \
         py3compile -p {paquet} /usr/share/{paquet} || true\nfi\n"), 0o755)?;
    ecrire(&debian.join("prerm"), &format!(
        "#!/bin/sh\nset -e\nif command -v py3clean >/dev/null; then\n    \
         py3clean -p {paquet} /usr/share/{paquet} || true\nfi\n"), 0o755)?;

    let taille = ranger(&usr)? / 1024;
    let mut control = format!("Package: {paquet}\nVersion: {version}\nSection: science\nPriority: optional\n\
                               Architecture: all\nInstalled-Size: {taille}\n");
    for c in ["Depends", "Recommends", "Suggests"] {
        if let Some(v) = infos.get(c) {
            control.push_str(&format!("{c}: {v}\n"));
        }
    }
    control.push_str(&format!("Maintainer: Jean-Baptiste Andrivet <jbandrivet@users.noreply.github.com>\n\
                               Homepage: https://github.com/jbandrivet/{paquet}\nDescription: {}\n", info("Description")?));
    ecrire(&debian.join("control"), &control, 0o644)?;
    ranger(&racine)?;

    for e in fs::read_dir("dist")? {
        let p = e?.path();
        if p.extension().is_some_and(|x| x == "deb") {
            fs::remove_file(p)?;
        }
    }
    let deb = format!("dist/{paquet}_{version}_all.deb");
    lancer("dpkg-deb", &["--root-owner-group", "-Zxz", "-b", racine.to_str().ok_or("chemin")?, &deb])?;
    fs::copy(&deb, format!("dist/{paquet}_all.deb"))?;
    fs::remove_dir_all(&racine)?;
    Ok(())
}
