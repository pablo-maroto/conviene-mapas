"""
Arma los mapas de barrios de las ciudades de un país para que la app los baje.

Lo corre GitHub Actions (workflow "Mapas de barrios", con herramientas/armar_mapas.sh), que tiene
internet completo. Por cada país:
  1. baja OpenStreetMap del país (Geofabrik) y lo filtra con osmium-tool;
  2. baja las divisiones de Overture Maps de la caja del país;
  3. corre esto: python mapas_barrios.py filtrado.osm.pbf overture.geojsonseq carpeta_salida [PAÍS]
     (PAÍS = AR, MX, CO, CL, PE, UY o ES; sin nada, AR).
  "python mapas_barrios.py --pais MX" muestra de dónde se baja cada cosa (lo usa armar_mapas.sh).

Qué hace:
  - Ciudades: todos los nodos place=city y los place=town de 20.000 habitantes o más.
    Radio según la población (de 4 a 15 km; hasta 20 km en las de 3 millones o más).
    Provincia (estado, departamento, región): el límite administrativo donde cae la ciudad
    (nivel 4; en España nivel 6, la provincia).
  - Barrios de cada ciudad, sin repetir nombres:
      a) polígonos de OSM (admin_level 9/10 y place=suburb/neighbourhood/quarter);
      b) polígonos de Overture (neighborhood/macrohood/microhood) que no estén ya;
      c) donde solo hay un punto (OSM), una forma aproximada (Voronoi), marcada "aprox".
  - Formas simplificadas (~4 m) y coordenadas con 5 decimales, para que pesen poco.
  - Salida: barrios/<slug>.geojson por ciudad + ciudades.json (índice para la app).
  - De Overture solo se toman los barrios del mismo país (en las ciudades de frontera no se
    mezclan los del país vecino), y las ciudades que no caen en ninguna provincia del país se saltean
    (son del otro lado de la frontera).
En Argentina, Córdoba y CABA no se arman: la app trae los mapas oficiales.
Argentina queda donde siempre (barrios/ y ciudades.json); cada otro país va en su carpeta (mx/, co/…).
Datos © colaboradores de OpenStreetMap (ODbL) y Overture Maps Foundation (ODbL).
"""
import datetime, json, math, os, re, sys, unicodedata, warnings
warnings.filterwarnings("ignore")
import osmium
import shapely.wkb
from shapely.geometry import MultiPoint, Point, mapping, shape
from shapely.ops import transform, unary_union, voronoi_diagram
from shapely.prepared import prep

BARRIO = {"suburb", "neighbourhood", "quarter"}
SUBTIPOS_OVERTURE = {"neighborhood", "macrohood", "microhood"}
MIN_POBLACION_PUEBLO = 20_000
MIN_BARRIOS = int(os.environ.get("MIN_BARRIOS", "8"))

# geofabrik: extractos de OpenStreetMap (download.geofabrik.de/<ruta>-latest.osm.pbf).
# caja: oeste,sur,este,norte, para bajar Overture. provincia: nivel administrativo que se muestra
# al lado de la ciudad en la lista de la app.
PAISES = {
    "AR": {"nombre": "Argentina", "geofabrik": ["south-america/argentina"], "caja": "-73.6,-55.1,-53.6,-21.7", "provincia": "4"},
    "MX": {"nombre": "México", "geofabrik": ["north-america/mexico"], "caja": "-118.5,14.4,-86.6,32.8", "provincia": "4"},
    "CO": {"nombre": "Colombia", "geofabrik": ["south-america/colombia"], "caja": "-82.0,-4.3,-66.8,13.5", "provincia": "4"},
    "CL": {"nombre": "Chile", "geofabrik": ["south-america/chile"], "caja": "-76.0,-56.0,-66.4,-17.4", "provincia": "4"},
    "PE": {"nombre": "Perú", "geofabrik": ["south-america/peru"], "caja": "-81.4,-18.4,-68.6,0.0", "provincia": "4"},
    "UY": {"nombre": "Uruguay", "geofabrik": ["south-america/uruguay"], "caja": "-58.5,-35.0,-53.0,-30.0", "provincia": "4"},
    "ES": {"nombre": "España", "geofabrik": ["europe/spain", "africa/canary-islands"], "caja": "-18.3,27.5,4.4,43.9", "provincia": "6"},
}


def clave(s):
    s = unicodedata.normalize("NFD", (s or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"^(barrio|b\.?|bº|b°)\s+", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def slug(s):
    return clave(s).replace(" ", "-")


def otros_nombres(t, nombre):
    """Otros nombres con los que la gente busca la ciudad ("Cusco" para "Cuzco", "Valencia" para "València")."""
    vistos, otros = {clave(nombre)}, []
    for k in ("name:es", "alt_name:es", "alt_name", "short_name", "loc_name"):
        for n in (t.get(k) or "").split(";"):
            n = n.strip()
            if n and len(n) <= 40 and clave(n) not in vistos:
                vistos.add(clave(n))
                otros.append(n)
    return otros[:4]


def poblacion(t):
    m = re.sub(r"[^\d]", "", t or "")
    return int(m) if m else 0


class Juntar(osmium.SimpleHandler):
    def __init__(self, nivel_provincia="4"):
        super().__init__()
        self.nivel_provincia = nivel_provincia
        self.wkb = osmium.geom.WKBFactory()
        self.poligonos, self.puntos, self.ciudades, self.provincias = [], [], [], []

    def node(self, n):
        t = n.tags
        nombre = t.get("name")
        if not nombre:
            return
        lugar = t.get("place")
        if lugar in BARRIO:
            self.puntos.append((nombre, n.location.lon, n.location.lat))
        elif lugar == "city" or (lugar == "town" and poblacion(t.get("population")) >= MIN_POBLACION_PUEBLO):
            self.ciudades.append((nombre, poblacion(t.get("population")), n.location.lon, n.location.lat, otros_nombres(t, nombre)))

    def area(self, a):
        t = a.tags
        nombre = t.get("name")
        if not nombre:
            return
        nivel = t.get("admin_level")
        es_barrio = (t.get("boundary") == "administrative" and nivel in ("9", "10")) or t.get("place") in BARRIO
        es_provincia = t.get("boundary") == "administrative" and nivel == self.nivel_provincia
        if not (es_barrio or es_provincia):
            return
        try:
            g = shapely.wkb.loads(self.wkb.create_multipolygon(a), hex=True)
        except Exception:
            return
        if not g.is_valid and es_provincia:
            g = g.buffer(0)  # una provincia mal cerrada dejaría afuera a todas sus ciudades
        if g.is_empty or not g.is_valid:
            return
        if es_barrio:
            self.poligonos.append((nombre, g))
        else:
            self.provincias.append((nombre, prep(g.simplify(0.002))))


def a_metros(lat0):
    kx = 111_320 * math.cos(math.radians(lat0))
    return (lambda x, y, z=None: (x * kx, y * 110_540)), (lambda x, y, z=None: (x / kx, y / 110_540))


def redondear(g):
    return transform(lambda x, y, z=None: (round(x, 5), round(y, 5)), g)


def leer_overture(ruta):
    """Los elementos de Overture, de a uno (los países enteros pesan mucho para cargarlos todos juntos).
    Sirve para geojsonseq (uno por línea) y para geojson (una colección)."""
    with open(ruta, encoding="utf-8") as f:
        primera = f.readline()
        f.seek(0)
        if primera.lstrip("\x1e ").startswith('{"type":"FeatureCollection"') or primera.strip() in ("{", ""):
            try:
                yield from json.load(f)["features"]
                return
            except Exception:
                f.seek(0)
        for linea in f:
            linea = linea.strip().lstrip("\x1e").rstrip(",")
            if not linea.startswith("{"):
                continue
            try:
                e = json.loads(linea)
            except Exception:
                continue
            if e.get("type") == "Feature":
                yield e


def overture(ruta, pais="AR"):
    salida = []
    if not ruta or not os.path.exists(ruta):
        return salida
    for f in leer_overture(ruta):
        p = f.get("properties") or {}
        if p.get("subtype") not in SUBTIPOS_OVERTURE:
            continue
        if p.get("country") and p["country"] != pais:
            continue  # en la caja del país entran pedazos de los vecinos
        n = p.get("names") or {}
        if isinstance(n, str):
            n = json.loads(n)
        nombre = n.get("primary")
        if not nombre:
            continue
        try:
            g = shape(f["geometry"])
            if g.is_valid and not g.is_empty:
                salida.append((nombre, g))
        except Exception:
            pass
    return salida


def main(pbf, ruta_overture, salida, pais="AR"):
    datos = PAISES[pais]
    os.makedirs(os.path.join(salida, "barrios"), exist_ok=True)
    h = Juntar(datos["provincia"])
    h.apply_file(pbf, locations=True)
    ov = overture(ruta_overture, pais)
    print(f"{datos['nombre']}. OSM: {len(h.poligonos)} polígonos, {len(h.puntos)} puntos, {len(h.ciudades)} ciudades, "
          f"{len(h.provincias)} provincias. Overture: {len(ov)} barrios.")
    indice, usados = [], set()
    for nombre, pob, lon, lat, otros in sorted(h.ciudades, key=lambda c: -c[1]):
        provincia = next((pn for pn, pg in h.provincias if pg.contains(Point(lon, lat))), "")
        if not provincia and h.provincias:
            continue  # es del país vecino: los extractos traen un poco del otro lado de la frontera
        if pais == "AR" and (clave(provincia).startswith("ciudad autonoma")
                             or (clave(nombre) == "cordoba" and clave(provincia) == "cordoba")):
            continue  # vienen dentro de la app, con el mapa oficial
        tope = 20.0 if pob >= 3_000_000 else 15.0
        radio = max(4.0, min(tope, 3 + math.sqrt(max(pob, 1)) / 60))
        ida, vuelta = a_metros(lat)
        centro_m = Point(*ida(lon, lat))
        circulo = transform(vuelta, centro_m.buffer(radio * 1000, 64))
        caja = circulo.bounds

        def adentro(g):
            if g.bounds[2] < caja[0] or g.bounds[0] > caja[2] or g.bounds[3] < caja[1] or g.bounds[1] > caja[3]:
                return False
            return g.intersects(circulo) and g.intersection(circulo).area > 0.5 * g.area

        elegidos = {}  # clave → (nombre, fuente, geometría)
        for n, g in h.poligonos:
            k = clave(n)
            if adentro(g) and (k not in elegidos or g.area > elegidos[k][2].area):
                elegidos[k] = (n, "osm", g)
        tapado = unary_union([g for _, _, g in elegidos.values()]) if elegidos else None
        for n, g in ov:
            k = clave(n)
            if k in elegidos or not adentro(g):
                continue
            if tapado is not None and g.intersection(tapado).area > 0.6 * g.area:
                continue  # es un barrio que ya está, con otro nombre
            elegidos[k] = (n, "overture", g)
        tapado = unary_union([g for _, _, g in elegidos.values()]) if elegidos else None
        pts = {}
        for n, x, y in h.puntos:
            p = Point(x, y)
            k = clave(n)
            if k not in elegidos and k not in pts and circulo.contains(p) and (tapado is None or not tapado.contains(p)):
                pts[k] = (n, p)
        aprox = []
        if len(pts) >= 2:
            claves = list(pts)
            mp = MultiPoint([Point(*ida(pts[k][1].x, pts[k][1].y)) for k in claves])
            borde = centro_m.buffer(radio * 1000, 64)
            limite = borde.intersection(mp.buffer(1500))
            if tapado is not None:
                limite = limite.difference(transform(ida, tapado))
            for celda in voronoi_diagram(mp, envelope=borde).geoms:
                k = next((kk for kk, p in zip(claves, mp.geoms) if celda.contains(p)), None)
                if k is None:
                    continue
                g = celda.intersection(limite)
                if not g.is_empty:
                    aprox.append((pts[k][0], "aprox", transform(vuelta, g)))
        todos = list(elegidos.values()) + aprox
        if len(todos) < MIN_BARRIOS:
            continue
        s = slug(nombre)
        if s in usados:
            s = f"{s}-{slug(provincia)}"
        if s in usados:
            continue
        usados.add(s)
        features = []
        for n, fuente, g in sorted(todos, key=lambda t: clave(t[0])):
            gm = transform(ida, g).simplify(4, preserve_topology=True)
            if gm.is_empty:
                continue
            features.append({"type": "Feature", "properties": {"nombre": n, "fuente": fuente},
                             "geometry": mapping(redondear(transform(vuelta, gm)))})
        ruta = os.path.join(salida, "barrios", s + ".geojson")
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump({"type": "FeatureCollection", "features": features}, f, ensure_ascii=False, separators=(",", ":"))
        cuenta = {k: sum(1 for _, fu, _ in todos if fu == k) for k in ("osm", "overture", "aprox")}
        indice.append({"slug": s, "nombre": nombre, "provincia": provincia, "lat": round(lat, 5), "lon": round(lon, 5),
                       "radioKm": round(radio, 1), "barrios": len(features), "bytes": os.path.getsize(ruta), "fuentes": cuenta})
        if otros:
            indice[-1]["otros"] = otros
        print(f"{nombre} ({provincia}): {len(features)} barrios {cuenta}")
    indice.sort(key=lambda c: clave(c["nombre"]))
    with open(os.path.join(salida, "ciudades.json"), "w", encoding="utf-8") as f:
        json.dump({"version": datetime.date.today().isoformat(), "pais": pais,
                   "atribucion": "© colaboradores de OpenStreetMap y Overture Maps Foundation (ODbL)",
                   "ciudades": indice}, f, ensure_ascii=False, separators=(",", ":"))
    total = sum(c["bytes"] for c in indice)
    print(f"Listo: {len(indice)} ciudades, {total / 1e6:.1f} MB en total")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--pais":
        # Para armar_mapas.sh: carpeta de salida, caja de Overture y extractos de Geofabrik.
        d = PAISES[sys.argv[2].upper()]
        print("" if sys.argv[2].upper() == "AR" else sys.argv[2].lower(), d["caja"], *d["geofabrik"], sep="|")
    else:
        main(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4].upper() if len(sys.argv) > 4 else "AR")
