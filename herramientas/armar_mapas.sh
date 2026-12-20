#!/usr/bin/env bash
# Arma los mapas de barrios de uno o más países y los deja en la carpeta donde se corre:
#   Argentina → barrios/ y ciudades.json (donde siempre); cada otro país → su carpeta (mx/, co/, cl/…).
# Uso:  herramientas/armar_mapas.sh            (todos: AR MX CO CL PE UY ES)
#       herramientas/armar_mapas.sh UY CL      (solo esos)
# Necesita osmium-tool y: pip install osmium shapely overturemaps. Lo corre GitHub Actions.
# Si un país falla, sus mapas anteriores quedan como estaban y se sigue con el próximo.
set -u -o pipefail
AQUI="$(cd "$(dirname "$0")" && pwd)"
PAISES="${*:-AR MX CO CL PE UY ES}"
TMP="$(mktemp -d)"
FILTRO="nwr/place=suburb,neighbourhood,quarter n/place=city,town wr/boundary=administrative"

# Baja un extracto de OpenStreetMap: Geofabrik (con reintentos) y, si no contesta, la copia de OpenStreetMap Francia.
bajar_osm() {
  local base
  for base in https://download.geofabrik.de https://download.openstreetmap.fr/extracts; do
    if curl -sSfL --retry 4 --retry-delay 20 --retry-all-errors -o "$2" "$base/$1-latest.osm.pbf"; then return 0; fi
    echo "· No se pudo bajar de $base"
  done
  # Para saber con qué nombre lo tiene la segunda fuente (no siempre coincide con el de Geofabrik).
  echo "· Extractos que ofrece la segunda fuente en $(dirname "$1")/:"
  curl -sSL --max-time 30 "https://download.openstreetmap.fr/extracts/$(dirname "$1")/" 2>/dev/null \
    | grep -o 'href="[^"]*-latest\.osm\.pbf"' | sed 's/href=//' | tr -d '"' | tr '\n' ' ' | cut -c1-1500 || true
  echo
  return 1
}

armar() {
  local P="$1" carpeta caja extractos e i=0
  local T="$TMP/$P"
  IFS='|' read -r carpeta caja extractos <<< "$(python3 "$AQUI/mapas_barrios.py" --pais "$P")" || return 1
  [ -n "$caja" ] || return 1
  mkdir -p "$T"
  local filtrados=()
  for e in ${extractos//|/ }; do
    i=$((i + 1))
    echo "· OpenStreetMap: $e"
    bajar_osm "$e" "$T/osm-$i.osm.pbf" || return 1
    # shellcheck disable=SC2086
    osmium tags-filter "$T/osm-$i.osm.pbf" $FILTRO -o "$T/filtrado-$i.osm.pbf" || return 1
    rm -f "$T/osm-$i.osm.pbf"
    filtrados+=("$T/filtrado-$i.osm.pbf")
  done
  if [ "${#filtrados[@]}" -gt 1 ]; then
    osmium merge "${filtrados[@]}" -o "$T/filtrado.osm.pbf" || return 1
  else
    mv "${filtrados[0]}" "$T/filtrado.osm.pbf"
  fi
  echo "· Overture Maps: caja $caja"
  overturemaps download --bbox="$caja" -f geojsonseq --type=division_area -o "$T/overture.geojsonseq" || return 1
  python3 "$AQUI/mapas_barrios.py" "$T/filtrado.osm.pbf" "$T/overture.geojsonseq" "$T/salida" "$P" | tail -n 40 || return 1
  # Sin ciudades no se pisa lo que había (algo salió mal con los datos).
  grep -q '"slug"' "$T/salida/ciudades.json" || { echo "· $P: no salió ninguna ciudad"; return 1; }
  local destino="${carpeta:-.}"
  mkdir -p "$destino"
  if [ -d "$destino/barrios" ]; then mv "$destino/barrios" "$T/barrios-de-antes"; fi
  mv "$T/salida/barrios" "$destino/barrios" && mv "$T/salida/ciudades.json" "$destino/ciudades.json"
}

fallaron=""
for P in $PAISES; do
  P="$(echo "$P" | tr '[:lower:]' '[:upper:]')"
  echo "=== $P ==="
  if armar "$P"; then echo "=== $P: listo ==="; else echo "=== $P: FALLÓ ==="; fallaron="$fallaron $P"; fi
  # Lo bajado pesa mucho: se borra antes de seguir con el próximo país.
  if [ -d "$TMP/$P" ]; then rm -r "$TMP/$P"; fi
done
if [ -n "$fallaron" ]; then echo "Fallaron:$fallaron"; exit 1; fi
echo "Todos los países listos."
