#!/usr/bin/env bash
# Entschluesselt eine Zentriq-Sicherung (deploy/backup.sh) in einen leeren Zielordner.
#
#   deploy/backup-restore.sh <sicherungsordner> <privater-schluessel> <zielordner>
#
# - Prueft zuerst die SHA256SUMS der (verschluesselten) Dateien, dann entschluesselt es mit age.
#   age erkennt dabei zusaetzlich jede Veraenderung am Inhalt (authentifizierte Verschluesselung).
# - Aeltere, unverschluesselte Sicherungen werden unveraendert kopiert (Schluessel dann "-").
# - Spielt NICHTS automatisch ein. Datenbank, Uploads und .env stellt man danach bewusst von Hand
#   wieder her (Schritte siehe docs/backup-verschluesselung.md) - so kann ein Tippfehler nie
#   die laufende Produktion ueberschreiben.
# - Der private Schluessel gehoert nicht ins Backup-Verzeichnis; hier wird er nur gelesen.
set -euo pipefail

if [ "$#" -ne 3 ]; then
    echo "Aufruf: $0 <sicherungsordner> <privater-schluessel|-> <zielordner>" >&2
    exit 2
fi
src="$1"
key="$2"
dest="$3"
umask 077

[ -f "$src/SHA256SUMS" ] || { echo "FEHLER: $src/SHA256SUMS fehlt - keine vollstaendige Sicherung." >&2; exit 1; }
if [ -e "$dest" ] && [ -n "$(ls -A "$dest" 2>/dev/null)" ]; then
    echo "FEHLER: Zielordner $dest ist nicht leer." >&2
    exit 1
fi
mkdir -p "$dest"

echo "==> Pruefsummen"
(cd "$src" && sha256sum --quiet -c SHA256SUMS)

encrypted=0
for f in "$src"/*.age; do
    [ -e "$f" ] && encrypted=1
done

if [ "$encrypted" = "1" ]; then
    [ "$key" != "-" ] && [ -r "$key" ] || { echo "FEHLER: privater Schluessel nicht lesbar: $key" >&2; exit 1; }
    command -v age >/dev/null || { echo "FEHLER: 'age' ist nicht installiert (apt install age)." >&2; exit 1; }
    echo "==> Entschluesseln"
    for f in "$src"/*.age; do
        name="$(basename "$f" .age)"
        age --decrypt -i "$key" -o "$dest/$name" "$f"
        echo "    $name"
    done
else
    echo "==> Unverschluesselte (alte) Sicherung - kopiere"
    for name in database.sql.gz uploads.tar.gz env; do
        [ -f "$src/$name" ] && cp "$src/$name" "$dest/$name" && echo "    $name"
    done
fi
[ -f "$src/git-revision.txt" ] && cp "$src/git-revision.txt" "$dest/"

echo "==> Plausibilitaet"
gzip -t "$dest/database.sql.gz"
zcat "$dest/database.sql.gz" | tail -n 1 | grep -q "Dump completed" || { echo "FEHLER: Dump unvollstaendig" >&2; exit 1; }
tar -tzf "$dest/uploads.tar.gz" >/dev/null
echo "==> Fertig: $dest (Datenbank-Dump vollstaendig, Upload-Archiv lesbar)"
