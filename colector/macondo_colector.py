#!/usr/bin/env python3
"""
Colector del Panel de Terrazas de Macondo (Grupo Expósito · CC Domosat S.L.)

Cada vez que se ejecuta:
  1. Lee el estado de los equipos Shelly de la comunidad en Shelly Cloud (Cloud Control API v2).
  2. Calcula la producción solar y los consumos del mes a partir de los contadores de energía.
  3. Publica el resultado como data.json en el repositorio de GitHub Pages donde está el panel web.

Solo usa la biblioteca estándar de Python 3.8 o superior: no hay que instalar nada más.

Uso:
  python macondo_colector.py             -> lee Shelly y publica los datos
  python macondo_colector.py --prueba    -> lee Shelly y guarda data.json en local, sin publicar
  python macondo_colector.py --descubrir -> lista los equipos de la cuenta para rellenar config.json
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

AQUI = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(AQUI, "config.json")
HISTORICO = os.path.join(AQUI, "historico.json")
ESTADO = os.path.join(AQUI, "estado.json")
EN_GITHUB = bool(os.environ.get("GITHUB_ACTIONS"))
# En GitHub, data.json va en la raíz del repositorio (junto a index.html).
SALIDA = os.path.join(os.path.dirname(AQUI), "data.json") if EN_GITHUB else os.path.join(AQUI, "data.json")
LOG = os.path.join(AQUI, "colector.log")


def log(msg):
    linea = datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "  " + msg
    print(linea)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def leer_json(ruta, defecto):
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return defecto


def guardar_json(ruta, datos):
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta)


def http(url, datos=None, cabeceras=None, metodo=None, forma=False):
    cab = {"User-Agent": "PanelMacondo/1.0"}
    cab.update(cabeceras or {})
    cuerpo = None
    if datos is not None:
        if forma:
            cuerpo = urllib.parse.urlencode(datos).encode()
            cab["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            cuerpo = json.dumps(datos).encode()
            cab["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=cuerpo, headers=cab, method=metodo)
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode("utf-8") or "null")


# ---------------------------------------------------------------- Shelly Cloud

def shelly_estado(cfg, ids):
    """Estado de los equipos indicados: hasta 10 por petición y como mucho 1 petición por segundo."""
    servidor = cfg["shelly_servidor"].rstrip("/")
    url = servidor + "/v2/devices/api/get?auth_key=" + urllib.parse.quote(cfg["shelly_clave"])
    resultado = {}
    for i in range(0, len(ids), 10):
        if i:
            time.sleep(1.2)
        lote = http(url, {"ids": ids[i:i + 10], "select": ["status"]}, metodo="POST")
        for d in lote or []:
            resultado[d.get("id")] = d
    return resultado


def descubrir(cfg):
    """Lista los equipos de la cuenta con la API v1 (all_status). Sirve solo para ayudar a rellenar config.json."""
    servidor = cfg["shelly_servidor"].rstrip("/")
    try:
        r = http(servidor + "/device/all_status", {"auth_key": cfg["shelly_clave"]}, forma=True, metodo="POST")
    except Exception as e:  # noqa: BLE001
        log("No se pudo listar los equipos (" + str(e) + "). Copie los ID desde la app: Equipo > Ajustes > Información del dispositivo.")
        return
    equipos = ((r or {}).get("data") or {}).get("devices_status") or {}
    if not equipos:
        log("La cuenta no devolvió equipos. Copie los ID desde la app: Equipo > Ajustes > Información del dispositivo.")
        return
    print("\nEquipos de la cuenta (ID · tipo · potencia ahora):")
    for did, st in equipos.items():
        info = st.get("_dev_info") or {}
        print("  {:<16} {:<22} {} W".format(did, str(info.get("code", "?")), round(potencia(st), 1)))
    print("\nCopie cada ID en el equipo que corresponda de config.json.")


# ---------------------------------------------------------------- Lectura de valores (Gen1, Gen2, Gen3 y Gen4)

def componentes(st, prefijo):
    return [v for k, v in st.items() if k.startswith(prefijo) and isinstance(v, dict)]


def potencia(st):
    st = st or {}
    em = componentes(st, "em:")
    if em:
        return sum(float(c.get("total_act_power") or 0) for c in em)
    w = sum(float(c.get("apower") or 0) for c in componentes(st, "switch:") + componentes(st, "pm1:"))
    if w:
        return w
    w = sum(float(m.get("power") or 0) for m in (st.get("meters") or []))  # Gen1
    w += sum(float(m.get("power") or 0) for m in (st.get("emeters") or []))
    return w


def tension(st):
    st = st or {}
    for c in componentes(st, "switch:") + componentes(st, "pm1:"):
        if c.get("voltage") is not None:
            return float(c["voltage"])
    for c in componentes(st, "em:"):
        if c.get("a_voltage") is not None:
            return float(c["a_voltage"])
    for m in st.get("emeters") or []:
        if m.get("voltage") is not None:
            return float(m["voltage"])
    return None


def energia_consumida_kwh(st):
    """Contador acumulado de energía consumida, en kWh."""
    st = st or {}
    total = 0.0
    hay = False
    for c in componentes(st, "switch:") + componentes(st, "pm1:"):
        ae = c.get("aenergy") or {}
        if ae.get("total") is not None:
            total += float(ae["total"]) / 1000.0
            hay = True
    for c in componentes(st, "emdata:"):
        if c.get("total_act") is not None:
            total += float(c["total_act"]) / 1000.0
            hay = True
    if not hay:
        for m in st.get("meters") or []:  # Gen1: Wh-minuto
            if m.get("total") is not None:
                total += float(m["total"]) / 60.0 / 1000.0
                hay = True
    return total if hay else None


def solar(st):
    """Medidor trifásico de la planta: potencia, fases y contadores (devuelta = producida por la planta)."""
    st = st or {}
    r = {"pot": potencia(st), "dev": None, "imp": None, "fases": []}
    em = componentes(st, "em:")
    if em:
        c = em[0]
        for f, n in (("a", "L1"), ("b", "L2"), ("c", "L3")):
            r["fases"].append([n, round(float(c.get(f + "_act_power") or 0), 2), round(float(c.get(f + "_voltage") or 0), 2)])
    ed = componentes(st, "emdata:")
    if ed:
        if ed[0].get("total_act_ret") is not None:
            r["dev"] = float(ed[0]["total_act_ret"]) / 1000.0
        if ed[0].get("total_act") is not None:
            r["imp"] = float(ed[0]["total_act"]) / 1000.0
    em1 = st.get("emeters") or []  # Gen1 (Shelly 3EM)
    if em1 and not em:
        r["fases"] = [["L" + str(i + 1), round(float(m.get("power") or 0), 2), round(float(m.get("voltage") or 0), 2)] for i, m in enumerate(em1[:3])]
        r["dev"] = sum(float(m.get("total_returned") or 0) for m in em1) / 1000.0
        r["imp"] = sum(float(m.get("total") or 0) for m in em1) / 1000.0
    return r


def salida_activa(st):
    st = st or {}
    sw = componentes(st, "switch:")
    if sw:
        return any(bool(c.get("output")) for c in sw)
    rel = st.get("relays") or []
    if rel:
        return any(bool(x.get("ison")) for x in rel)
    return None


def entrada_activa(st):
    st = st or {}
    ent = componentes(st, "input:")
    if ent:
        return any(bool(c.get("state")) for c in ent)
    ent = st.get("inputs") or []
    if ent:
        return any(bool(x.get("input")) for x in ent)
    return None


def wifi_debil(st, umbral):
    st = st or {}
    rssi = (st.get("wifi") or {}).get("rssi")
    if rssi is None:
        rssi = (st.get("wifi_sta") or {}).get("rssi")
    return rssi is not None and float(rssi) < umbral


def firmware_pendiente(st):
    st = st or {}
    upd = (st.get("sys") or {}).get("available_updates") or {}
    if upd.get("stable"):
        return True
    return bool((st.get("update") or {}).get("has_update"))


def de_canal(st, canal):
    """Deja solo el canal indicado de un equipo de varios canales (switch:N, input:N, pm1:N; relays/inputs en Gen1)."""
    if canal is None or not isinstance(st, dict):
        return st or {}
    out = {}
    for k, v in st.items():
        pref = k.split(":")[0]
        if ":" in k and pref in ("switch", "input", "pm1", "cover", "light"):
            if k == "%s:%d" % (pref, canal):
                out[k] = v
        elif k in ("relays", "inputs", "meters") and isinstance(v, list):
            out[k] = v[canal:canal + 1]
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------- Contadores mensuales

def valor_mes(estado, did, contador, anio, mes, semilla):
    """Energía del mes = contador actual - contador al empezar el mes.
    La primera vez se arranca desde el valor ya conocido del mes (histórico), para no perder lo anterior."""
    if contador is None:
        return None
    clave = "%04d-%02d" % (anio, mes + 1)
    c = estado.setdefault("contadores", {}).setdefault(did, {})
    if clave not in c:
        c[clave] = {"inicio": contador - (semilla or 0.0), "ultimo": semilla or 0.0}
    reg = c[clave]
    if contador < reg["inicio"]:  # el contador se reinició: seguimos sumando desde lo ya registrado
        reg["inicio"] = contador - reg.get("ultimo", 0.0)
    reg["ultimo"] = round(contador - reg["inicio"], 3)
    return reg["ultimo"]


def poner(serie_anual, anio, clave, mes, valor):
    a = serie_anual.setdefault(str(anio), {})
    arr = a.setdefault(clave, [None] * 12)
    if valor is not None:
        arr[mes] = round(valor, 2)


def semilla_de(hist, grupo, anio, clave, mes):
    try:
        return (hist.get(grupo) or {}).get(str(anio), {}).get(clave, [None] * 12)[mes]
    except (IndexError, AttributeError):
        return None


# ---------------------------------------------------------------- Supervisión de tensión

# Equipos que indican si hay suministro en cada zona vigilada (los lee el supervisor de avisos).
SUPERVISION = {
    "Clima A-B": ["c8c9a33cd678"],
    "Clima C-D": ["483fdac3e3aa"],
    "Urbanización": ["3030f9e8b0f0", "98a31676e294"],
    "Garaje -2 (bombas)": ["3030f9e8c7f0", "dcda0cb08904"],
    "Telecomunicaciones A-B": ["e4b32333aaac"],
    "Telecomunicaciones C-D": ["dcda0cb3d4e8"],
}


def tensiones(st):
    """Tensión de cada fase (trifásico) o la única disponible, en voltios."""
    fases = solar(st)["fases"]  # medidores trifásicos, de cualquier generación
    if fases:
        return [round(f[2], 1) for f in fases]
    v = tension(st)
    return [] if v is None else [round(v, 1)]


def supervisar(estados, nombres, estado, ahora):
    """Suministro por zona. De los equipos sin conexión no se da tensión: su última lectura ya no vale."""
    vistos = estado.setdefault("ultima_conexion", {})
    salida = {}
    for zona, ids in SUPERVISION.items():
        lista = []
        for did in ids:
            dev = estados.get(did) or {}
            en_linea = bool(dev.get("online"))
            if en_linea:
                vistos[did] = ahora.strftime("%d/%m/%Y %H:%M")
            lista.append({"equipo": nombres.get(did, did), "en_linea": en_linea,
                          "tension": tensiones(dev.get("status") or {}) if en_linea else [],
                          "ultima_conexion": vistos.get(did)})
        salida[zona] = lista
    return salida


TENSION_MIN, TENSION_MAX = 213.9, 246.1  # 230 V ± 7 %


def evaluar(equipos):
    """Resume una zona: (clave del estado, detalle). La zona solo cae si no responde ninguno de sus equipos."""
    en_linea = [e for e in equipos if e["en_linea"]]
    if not en_linea:
        return "sin_conexion", "sin conexión ni tensión"
    malas, sin_dato = [], []
    for e in en_linea:
        if not e["tension"]:
            sin_dato.append(e["equipo"])
        for i, v in enumerate(e["tension"], 1):
            if v < TENSION_MIN or v > TENSION_MAX:
                tipo = "falta" if v < 100 else ("baja" if v < TENSION_MIN else "alta")
                malas.append((e["equipo"], i, tipo, v))
    if malas:
        return ("tension:" + ",".join("%s-%d-%s" % m[:3] for m in malas),
                "; ".join("%s, fase %d %s (%.1f V)" % m for m in malas))
    if sin_dato and len(sin_dato) == len(en_linea):
        return "sin_dato", "en línea pero sin dato de tensión"
    return "ok", "tensión correcta"


def alertas(supervision, estado, ahora):
    """Estado de cada zona y momento en que cambió por última vez (el aviso se manda solo en el cambio)."""
    previo = estado.setdefault("alertas", {})
    for zona, equipos in supervision.items():
        clave, detalle = evaluar(equipos)
        ant = previo.get(zona)
        if ant is None or ant["estado"] != clave:
            # La primera vez que se vigila una zona que está bien, o cuyo equipo no mide tensión, no cuenta como cambio.
            cambio = None if (ant is None and clave in ("ok", "sin_dato")) else ahora.strftime("%d/%m/%Y %H:%M")
            previo[zona] = {"estado": clave, "cambio": cambio}
        previo[zona]["detalle"] = detalle
    return json.loads(json.dumps(previo))


# ---------------------------------------------------------------- Programa principal

def recoger(cfg):
    disp = [d for d in cfg["dispositivos"] if d.get("id")]
    if not disp:
        log("Pendiente de configurar: config.json no tiene ningún ID de equipo. El panel sigue con los datos incluidos.")
        return None
    ids = []
    for d in disp:
        if d["id"] not in ids:
            ids.append(d["id"])
    estados = shelly_estado(cfg, ids)
    hist = leer_json(HISTORICO, {})
    estado = leer_json(ESTADO, {})
    ahora = datetime.now()
    anio, mes = ahora.year, ahora.month - 1
    umbral = float(cfg.get("umbral_wifi_dbm", -75))

    meses = json.loads(json.dumps(hist.get("meses") or {}))
    consumos = json.loads(json.dumps(hist.get("consumos") or {}))
    bombas_hist = {b["nombre"]: b for b in (hist.get("bombas") or [])}
    equipos, solar_bloques, bombas = [], [], []

    for d in disp:
        dev = estados.get(d["id"]) or {}
        st = de_canal(dev.get("status") or {}, d.get("canal"))
        en_linea = bool(dev.get("online"))
        tipo = d.get("tipo", "otro")
        w = potencia(st) if (en_linea and tipo in ("solar", "consumo", "bomba", "rele")) else None
        txt = "Sin conexión"
        if en_linea:
            if tipo == "solar":
                txt = "Midiendo"
            elif tipo == "otro":
                txt = "En línea"
            elif tipo in ("entrada", "central"):
                act = entrada_activa(st)
                txt = d.get("texto_activa", "Entrada activa") if act else d.get("texto_reposo", "Entrada en reposo")
            elif tipo == "bomba":
                txt = "En marcha" if (w or 0) > float(d.get("umbral_marcha_w", 5)) else "Parada"
            else:
                sal = salida_activa(st)
                if sal is None:
                    txt = "En línea"
                else:
                    txt = d.get("texto_on", "Encendido") if sal else d.get("texto_off", "Apagado")
        equipos.append([d["nombre"], d.get("zona", ""), None if w is None else round(w, 2), txt,
                        1 if (en_linea and wifi_debil(st, umbral)) else 0,
                        1 if (en_linea and firmware_pendiente(st)) else 0])

        if tipo == "solar":
            s = solar(st)
            bloque = d.get("bloque", "AB")
            v = valor_mes(estado, d["id"] + "_" + str(d.get("canal", "")), s["dev"], anio, mes, semilla_de(hist, "meses", anio, bloque, mes))
            poner(meses, anio, bloque, mes, v)
            solar_bloques.append({"bloque": d.get("titulo", d["nombre"]), "pot": round(s["pot"], 2),
                                  "dev": round(s["dev"] or 0, 2), "imp": round(s["imp"] or 0, 2),
                                  "fecha": ahora.strftime("%d/%m/%Y %H:%M"), "fases": s["fases"]})
        elif d.get("serie"):
            serie = d["serie"]
            v = valor_mes(estado, d["id"] + "_" + str(d.get("canal", "")), energia_consumida_kwh(st), anio, mes, semilla_de(hist, "consumos", anio, serie, mes))
            poner(consumos, anio, serie, mes, v)
        if tipo == "bomba":
            nombre = d.get("bomba", d["nombre"])
            prev = bombas_hist.get(nombre, {})
            kwh = json.loads(json.dumps(prev.get("kwh") or {}))
            semilla = (kwh.get(str(anio)) or [None] * 12)[mes]
            v = valor_mes(estado, d["id"] + "_" + str(d.get("canal", "")), energia_consumida_kwh(st), anio, mes, semilla)
            arr = kwh.setdefault(str(anio), [None] * 12)
            if v is not None:
                arr[mes] = round(v, 3)
            ok = en_linea and txt != "Sin conexión"
            bombas.append({"nombre": nombre, "zona": d.get("ubicacion", "Garaje -2"),
                           "estado": txt.capitalize() + " · " + ("en línea" if en_linea else "sin conexión"),
                           "ok": ok, "kwh": kwh})

    # Lo calculado este mes pasa a ser la semilla del histórico para las próximas ejecuciones.
    hist["meses"], hist["consumos"] = meses, consumos
    if bombas:
        hist["bombas"] = bombas
    guardar_json(HISTORICO, hist)
    supervision = supervisar(estados, {d["id"]: d["nombre"] for d in reversed(disp)}, estado, ahora)
    avisos = alertas(supervision, estado, ahora)
    guardar_json(ESTADO, estado)

    datos = {
        "lectura": ahora.strftime("%d/%m/%Y, %H:%M"),
        "equipos": equipos,
        "solar": sorted(solar_bloques, key=lambda s: s["bloque"]),
        "meses": meses,
        "consumos": consumos,
        "bombas": bombas,
        "supervision": supervision,
        "alertas": avisos,
        "mes_en_curso": {"anio": anio, "mes": mes, "hasta": ahora.strftime("%d/%m/%Y")},
    }
    return datos


def publicar(cfg, datos):
    """Sube data.json al repositorio de GitHub Pages donde está el panel (sustituye el anterior)."""
    import base64
    url = "https://api.github.com/repos/%s/contents/data.json" % cfg["github_repo"]
    cab = {"Authorization": "Bearer " + cfg["github_token"], "Accept": "application/vnd.github+json",
           "X-GitHub-Api-Version": "2022-11-28"}
    sha = None
    try:
        sha = (http(url, cabeceras=cab) or {}).get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    cuerpo = {"message": "Datos " + datos["lectura"],
              "content": base64.b64encode(json.dumps(datos, ensure_ascii=False).encode("utf-8")).decode("ascii")}
    if sha:
        cuerpo["sha"] = sha
    http(url, cuerpo, cab, metodo="PUT")


def main():
    cfg = leer_json(CONFIG, None)
    if not cfg:
        raise SystemExit("Falta config.json: copie config.ejemplo.json como config.json y rellénelo.")
    # Las claves pueden venir de variables de entorno (secretos de GitHub) en lugar de config.json.
    for clave, var in (("shelly_servidor", "SHELLY_SERVIDOR"), ("shelly_clave", "SHELLY_CLAVE")):
        if os.environ.get(var):
            cfg[clave] = os.environ[var].strip()
    srv = (cfg.get("shelly_servidor") or "").strip().rstrip("/")
    # Se acepta el servidor aunque se haya pegado con texto de más (https://, rutas, espacios, "Servidor: ...").
    import re
    m = re.search(r"shelly-[0-9]+-[a-z]+\.shelly\.cloud", srv.lower())
    if m:
        srv = "https://" + m.group(0)
    elif srv:
        log("El secreto SHELLY_SERVIDOR no contiene una dirección del tipo shelly-NN-eu.shelly.cloud "
            "(tiene %d caracteres). Cópielo de la app Shelly: Ajustes > Configuración de usuario > "
            "Acceso y permisos > Clave de autorización de la nube (campo Servidor)." % len(srv))
        sys.exit(1)
    cfg["shelly_servidor"] = srv
    if not cfg.get("shelly_clave") or cfg.get("shelly_clave", "").startswith("PEGAR") or not cfg.get("shelly_servidor"):
        log("Pendiente de configurar: falta el servidor o la clave de Shelly (secretos SHELLY_SERVIDOR y SHELLY_CLAVE en GitHub).")
        return
    if "--descubrir" in sys.argv:
        descubrir(cfg)
        return
    try:
        datos = recoger(cfg)
        if datos is None:
            return
    except urllib.error.HTTPError as e:
        log("Shelly respondió con error %s. Revise el servidor y la clave de config.json." % e.code)
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        log("No se pudo leer Shelly: " + repr(e))
        sys.exit(1)
    guardar_json(SALIDA, datos)
    en_linea = sum(1 for e in datos["equipos"] if e[3] != "Sin conexión")
    if "--prueba" in sys.argv or EN_GITHUB:
        log("Lectura correcta: %d de %d equipos en línea. Datos guardados en data.json." % (en_linea, len(datos["equipos"])))
        return
    try:
        publicar(cfg, datos)
        log("Publicado: %d de %d equipos en línea." % (en_linea, len(datos["equipos"])))
    except urllib.error.HTTPError as e:
        log("GitHub respondió con error %s al publicar. Revise github_repo y github_token." % e.code)
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        log("No se pudo publicar en GitHub: " + repr(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
