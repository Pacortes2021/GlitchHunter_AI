#!/usr/bin/env bash
# Respaldo en caliente de la base de datos: se puede correr con el radar funcionando.
# Guarda un archivo comprimido por día y borra los de más de 7 días.
set -euo pipefail
DATA_DIR="${DATA_DIR:-/var/lib/glitchhunter}"
DB="${DATA_DIR}/glitchhunter.db"
DEST="${DATA_DIR}/respaldos"
KEEP_DAYS="${KEEP_DAYS:-7}"

[ -f "${DB}" ] || { echo "No existe ${DB}"; exit 0; }
mkdir -p "${DEST}"
OUT="${DEST}/glitchhunter-$(date +%Y%m%d-%H%M%S).db"
# Hasta terminar lleva otro nombre, para que una copia a medias no parezca un respaldo
PART="${OUT}.parcial"
trap 'rm -f "${PART}" "${PART}-journal" "${PART}.gz"' EXIT

# La copia va en un solo paso (pages=-1), que lee la base tal como estaba al empezar. ".backup" de sqlite3 copia de
# a 100 páginas y vuelve a empezar cada vez que el radar escribe: con escrituras constantes no termina nunca.
nice -n 10 python3 - "${DB}" "${PART}" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1], timeout=30)
target = sqlite3.connect(sys.argv[2])
source.backup(target, pages=-1)
target.close()
source.close()
PY
nice -n 10 gzip -f "${PART}"
mv "${PART}.gz" "${OUT}.gz"
cd "${DEST}"   # find falla si no puede volver a la carpeta desde donde se corrió el script
find . -name 'glitchhunter-*.db.gz' -mtime +"${KEEP_DAYS}" -delete
echo "Respaldo listo: ${OUT}.gz"
