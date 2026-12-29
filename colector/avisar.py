#!/usr/bin/env python3
"""Lo ejecuta cada hora la tarea de avisos. Imprime AVISAR solo si algo ha cambiado en la última ventana de una hora.

Las ventanas van de hh:05 a hh:05, sin solaparse, para que cada cambio se avise una sola vez."""
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

URL = "https://raw.githubusercontent.com/grupoexposito/panel-macondo/main/data.json"
Z = ZoneInfo("Europe/Madrid")


def revisar(d, ahora):
    fin = ahora.replace(minute=5, second=0, microsecond=0)
    if fin > ahora:
        fin -= timedelta(hours=1)
    ini = fin - timedelta(hours=1)
    nuevo = lambda t: ini < t <= fin
    lec = datetime.strptime(d["lectura"], "%d/%m/%Y, %H:%M").replace(tzinfo=Z)
    out = []
    if nuevo(lec + timedelta(hours=3)):
        out.append("SUPERVISOR SIN DATOS desde %s: ahora mismo no se vigila nada" % d["lectura"])
    for zona, a in (d.get("alertas") or {}).items():
        if not a["cambio"] or not nuevo(datetime.strptime(a["cambio"], "%d/%m/%Y %H:%M").replace(tzinfo=Z)):
            continue
        ult = " / ".join("%s %s" % (e["equipo"], e["ultima_conexion"] or "desconocida") for e in d["supervision"][zona])
        if a["estado"] == "ok":
            out.append("RECUPERADO %s: %s (detectado %s)" % (zona, a["detalle"], a["cambio"]))
        else:
            out.append("FALLO %s: %s (detectado %s; última conexión: %s)" % (zona, a["detalle"], a["cambio"], ult))
    return out


if __name__ == "__main__":
    datos = json.load(urllib.request.urlopen(URL + "?t=%d" % time.time(), timeout=40))
    avisos = revisar(datos, datetime.now(Z))
    print("Lectura: " + datos["lectura"])
    print("AVISAR" if avisos else "SIN CAMBIOS")
    print("\n".join(avisos))
