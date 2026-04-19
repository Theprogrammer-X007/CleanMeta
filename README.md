# CleanMeta 🔍
**Supprimez les métadonnées cachées de vos fichiers — Photos, Vidéos, PDFs**

## Aperçu du projet
![Interface principale](screenshots/1.png)
![Résultat nettoyage](screenshots/2.png)

## Installation

```bash
pip install -r requirements.txt
python cleanmeta_app.py
```

Ouvrez **http://localhost:5000** dans votre navigateur.

## Fonctionnalités
- ✅ Upload par clic ou glisser-déposer
- ✅ Détection et affichage de toutes les métadonnées
- ✅ Mise en évidence des données sensibles (GPS, auteur, appareil…)
- ✅ Suppression complète des métadonnées EXIF/XMP/IPTC
- ✅ Comparaison avant/après en temps réel
- ✅ Téléchargement du fichier nettoyé
- ✅ Indicateur de progression par étapes

## Formats supportés
| Type    | Formats                          |
|---------|----------------------------------|
| Images  | JPG, PNG, GIF, TIFF, BMP, WEBP   |
| PDF     | PDF (toutes versions)            |
| Vidéos  | MP4, MOV, M4V (métadonnées basiques) |

## Architecture
- **Backend** : Flask (Python) — traitement en mémoire, aucun fichier stocké sur disque
- **Frontend** : HTML/CSS/JS intégré — interface sombre, design professionnel
- **Sécurité** : Token aléatoire par upload, traitement local uniquement
