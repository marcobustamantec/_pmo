#!/usr/bin/env python3
"""
dashboard_portafolio.py — Genera un dashboard HTML (y un resumen .md) del portafolio
a partir de los YAML. Requiere Python 3.8+ y PyYAML (pip install pyyaml).

Estructura esperada (la raíz es la carpeta donde está este script, o --raiz):
    00_planificacion.yml     equivalencias tamaño → puntos y días, feriados, recursos
    00_portafolio.yml        nombre, responsable, fecha_reporte, fecha_corte, feriados
    <carpeta_proyecto>/      una por proyecto, todas con la misma estructura
        01_proyecto*.yml     02_milestones*.yml     03_alcance*.yml     04_gestion*.yml

Cómo se calcula:
  * Avance de cada tarea: finalizado = 1, backlog = 0; en wip/pausado se usa el campo
    "avance" redondeado al múltiplo de 0.25 más cercano (0, .25, .5, .75, 1).
  * Pendiente de una tarea = equivalencia[tamaño] × (1 − avance), en puntos y en días.
  * Tarea sin tamaño = no se puede programar; se cuenta como pendiente y se advierte.
  * Programación por recurso: las tareas se recorren en el orden del archivo (proyectos por
    prioridad, luego hitos y tareas). Cada tarea parte en cuanto sus personas tienen
    capacidad libre: cada persona tiene 100% por día y una tarea con dedicación 0.5 usa la
    mitad (tope ajustable con --capacidad). Respeta fecha_inicio del hito e inicio_estimado de la tarea como mínimo. Las
    tareas que no comparten recursos corren en paralelo; las que sí, esperan su turno. Los
    recursos se comparten entre proyectos (el de menor número de prioridad se programa primero).
  * Cierre estimado de un hito = fin de su última tarea. Brecha = días hábiles entre la fecha
    comprometida y ese cierre (positiva = la fecha no alcanza). Solo cuentan días hábiles
    (sin sábados, domingos ni feriados).
  * Ausencias (no_disponible en 00_planificacion.yml): una persona ausente no aporta ni
    consume capacidad ese día. Una tarea avanza un día si al menos una de sus personas está
    disponible y las presentes tienen capacidad; si no, espera.

Formato de 02_milestones (nuevo): raíz con «proyecto» y «hitos». Cada hito: id, nombre, descripcion,
fecha_inicio, fecha_comprometida. Cada tarea: id, nombre, estimacion {tamano, esfuerzo_pd,
incertidumbre, inicio_estimado}, asignaciones [{persona, perfil, dedicacion}], actividades
[{id, nombre, estado, esfuerzo_pd}] y seguimiento {estado, avance}. Una asignación con persona
null es una plaza por cubrir (no consume capacidad). El formato antiguo (proyecto.entregas con
hito/wb/tamaño/recursos) se sigue leyendo.

Modelo de recursos (formato antiguo): cada tarea trae  recursos: [{perfil, dedicación, asignado}].
  * El tamaño de la tarea define su DURACIÓN en días (equivalencia de 00_planificacion.yml).
  * La dedicación (0–1) es la fracción de la jornada que cada persona le dedica durante
    esa duración. Esfuerzo de una persona = días × dedicación (días-persona).
  * Se sigue aceptando el formato antiguo  asignado: [DG, OS]  (se asume dedicación 1).

Genera cinco archivos: reporte_portafolio.html (por proyecto), reporte_portafolio_recursos.html
(recurso a recurso: tareas por proyecto, carga mensual y esperas),
reporte_portafolio_imprimible.html (hoja de trabajo para revisar tareas con cada líder, A4
horizontal, un proyecto por página), reporte_portafolio_usuarios.html (una hoja por persona con
sus tareas de todos los proyectos, para entregar a cada usuario) y reporte_portafolio.md.

Fechas de inicio (opcionales): en un hito, fecha_inicio = no empiezan antes de ese día; en una
tarea, inicio_estimado = ídem. El cálculo respeta esas fechas como mínimo. En la Gantt, el plan
va de fecha_inicio (o inicio de la primera tarea) a la fecha comprometida, y el estimado va del
inicio de la primera tarea pendiente al cierre estimado.
Estados válidos: finalizado | wip | pausado | backlog | cancelado (se excluye del avance y de
la carga). Estado vacío = backlog.

Secciones por proyecto: Alcance y supuestos · Riesgos · Fechas comprometidas vs. cierre
estimado · Tareas · Carga pendiente por persona.

Uso:
    python dashboard_portafolio.py
    python dashboard_portafolio.py --raiz ruta/portafolio --corte 01-12-2026
    python dashboard_portafolio.py --dir-salida ruta/reportes
    python dashboard_portafolio.py --capacidad 1.5     # permite programar hasta 150% por persona
Salida: los cinco archivos en la raíz, o en --dir-salida (se crea si no existe).
--salida cambia el nombre base (por defecto reporte_portafolio.html).
"""
import argparse
import glob
import html
import math
import os
import re
import sys
from datetime import date, datetime, timedelta
from difflib import get_close_matches

try:
    import yaml
except ImportError:
    sys.exit("Falta PyYAML. Instálalo con:  pip install pyyaml")

AVANCES = (0, 0.25, 0.5, 0.75, 1)
CAPACIDAD = 1.0  # capacidad máxima por persona y día (1.0 = 100%); se cambia con --capacidad
TOLERANCIA = 5  # días hábiles de brecha que se consideran "ajustado" (amarillo)
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
ESTADOS_HITO = {
    "terminado": ("Terminado", "ok"),
    "ok": ("Alcanzable", "ok"),
    "ajustado": ("Ajustado", "pau"),
    "riesgo": ("En riesgo", "bad"),
}
e = html.escape


# ───────────────────────────── utilidades ─────────────────────────────
def cargar(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def parse_fecha(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    for f in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(v).strip(), f).date()
        except ValueError:
            pass
    raise ValueError(f"Fecha inválida: {v!r} (usa dd/mm/aaaa)")


def fmt_f(d):
    return d.strftime("%d/%m/%Y") if d else "—"


def fmt_n(x):
    return f"{x:.1f}".rstrip("0").rstrip(".") if x else "0"


def es_habil(d, feriados):
    return d.weekday() < 5 and d not in feriados


def dias_habiles(a, b, feriados):
    """Días hábiles en el intervalo (a, b]; negativo si b es anterior a a."""
    if a == b:
        return 0
    signo = 1
    if b < a:
        a, b, signo = b, a, -1
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if es_habil(d, feriados):
            n += 1
    return signo * n


def sumar_habiles(d, n, feriados):
    n = math.ceil(n - 1e-9)
    while n > 0:
        d += timedelta(days=1)
        if es_habil(d, feriados):
            n -= 1
    return d


def disponible(asignados, d, indisp):
    """True si al menos una persona asignada está disponible ese día (o no hay asignados)."""
    if not asignados:
        return True
    return any(not any(a <= d <= b for a, b in indisp.get(r, [])) for r in asignados)


def lista(v):
    if v is None or v == "":
        return []
    return [str(x).strip() for x in v] if isinstance(v, list) else [str(v).strip()]


# ───────────────────────────── lectura y cálculo ─────────────────────────────
def texto(v):
    """Texto limpio de un campo YAML (None → vacío; los bloques > y | pierden el salto final)."""
    return "" if v is None else str(v).strip()


def detalle_de(t):
    """Detalle de una tarea. Formato nuevo: lista «actividades»; formato antiguo: «detalle(s)»."""
    acts = t.get("actividades")
    if acts:
        marca = {"finalizado": " ✔", "wip": " (en curso)"}
        return "\n".join(
            f"- {texto(a.get('nombre'))}{marca.get(texto(a.get('estado')).lower(), '')}" if isinstance(a, dict) else f"- {a}"
            for a in acts)
    det = t.get("detalle", t.get("detalles"))
    return "\n".join(str(x) for x in det) if isinstance(det, list) else texto(det)


def leer_equivalencias(plan):
    eq = {"dias": {}, "puntos": {}}
    raw = plan.get("equivalencia", [])
    for item in raw if isinstance(raw, list) else [raw]:
        for clave, tabla in (item or {}).items():
            if clave in eq and isinstance(tabla, dict):
                eq[clave].update({str(t).upper(): float(x) for t, x in tabla.items()})
    return eq


def avance_efectivo(estado, raw):
    if estado == "finalizado":
        return 1.0
    if estado == "backlog":
        return 0.0
    try:
        x = float(raw)
    except (TypeError, ValueError):
        x = 0.0
    return min(AVANCES, key=lambda a: abs(a - x))


def programar_tarea(t, h, corte, feriados, indisp, ocup):
    """Asigna días a la tarea según la capacidad libre de sus personas (ocup[r][día] = uso, máx. 1)."""
    t["espera"] = t["espera_rec"] = 0
    t["uso"] = {}
    rem = t["pend_dias"]
    if rem <= 1e-9:
        return
    d = corte + timedelta(days=1)
    for lim in (h["fecha_inicio"], t["inicio_min"]):
        if lim and lim > d:
            d = lim
    recs = [x for x in t["recursos"] if x["asignado"]]
    for _ in range(3650):
        if es_habil(d, feriados):
            presentes = [x for x in recs if not any(a <= d <= b for a, b in indisp.get(x["asignado"], []))]
            if recs and not presentes:
                t["espera"] += 1
            else:
                f = min(1.0, rem)
                for x in presentes:
                    if x["ded"] > 0:
                        f = min(f, (CAPACIDAD - ocup.get(x["asignado"], {}).get(d, 0)) / x["ded"])
                if f > 1e-9:
                    for x in presentes:
                        o = ocup.setdefault(x["asignado"], {})
                        o[d] = o.get(d, 0) + x["ded"] * f
                    t["uso"][d] = f
                    t["ini"] = t["ini"] or d
                    t["fin"] = d
                    rem -= f
                    if rem <= 1e-9:
                        return
                else:
                    t["espera_rec"] += 1
        d += timedelta(days=1)


def cargar_proyecto(carpeta, eq, recursos, corte, feriados, indisp, ocup):
    def uno(patron):
        r = sorted(glob.glob(os.path.join(carpeta, patron)))
        return cargar(r[0]) if r else {}

    info = uno("01_proyecto*.yml").get("proyecto", {}) or {}
    raw_ms = uno("*milestones*.yml")
    ms = raw_ms.get("proyecto", {}) or {}
    # formato nuevo: «hitos» en la raíz; formato antiguo: «proyecto.entregas»
    hitos_src = raw_ms.get("hitos") or ms.get("entregas") or []
    alcance = uno("03_alcance*.yml")
    gestion = uno("04_gestion*.yml")
    avisos, legacy, sin_estado = [], [], []

    p = {
        "carpeta": os.path.basename(carpeta),
        "nombre": info.get("nombre") or ms.get("nombre") or os.path.basename(carpeta),
        "prioridad": next((x for x in (info.get("prioridad"), ms.get("prioridad")) if x is not None), 99),
        "objetivo": " ".join(str(info.get("objetivo", "")).split()).strip('"'),
        "alcance": lista(info.get("alcance")),
        "fuera_alcance": lista(info.get("fuera_alcance")) + [
            x if isinstance(x, str) else x.get("item", "") for x in (alcance.get("fuera_de_alcance") or [])],
        "supuestos": [s.get("supuesto", "") for s in (alcance.get("supuestos") or []) if s.get("supuesto")],
        "hitos": [],
    }

    for h in hitos_src:
        tareas = []
        for t in h.get("tareas", []) or []:
            est = t.get("estimacion") or {}      # formato nuevo
            seg = t.get("seguimiento") or {}
            wb = texto(t.get("nombre", t.get("wb"))) or "(sin nombre)"
            estado = texto(seg.get("estado", t.get("estado"))).lower()
            if not estado:
                sin_estado.append(wb)
                estado = "backlog"
            if estado not in ("finalizado", "wip", "pausado", "backlog", "cancelado"):
                avisos.append(f"Tarea «{wb}»: estado «{estado}» desconocido; se trata como wip.")
            tam = texto(est.get("tamano", est.get("tamaño", t.get("tamaño", t.get("tamano"))))).upper()
            cancelada = estado == "cancelado"
            av = 1.0 if cancelada else avance_efectivo(estado, seg.get("avance", t.get("avance")))
            pts, dias = eq["puntos"].get(tam), eq["dias"].get(tam)
            det = detalle_de(t)
            if tam and tam not in eq["dias"]:
                avisos.append(f"Tarea «{wb}»: el tamaño «{tam}» no existe en las equivalencias; se trata como sin estimar.")
            recs = []
            # formato nuevo: asignaciones [{persona, perfil, dedicacion}]; antiguo: recursos [{asignado, perfil, dedicación}]
            for r in (t.get("asignaciones") or t.get("recursos") or []):
                r = r or {}
                quien = texto(r.get("persona", r.get("asignado")))
                bruto = r.get("dedicacion", r.get("dedicación", 1))
                try:
                    ded = float(bruto)
                except (TypeError, ValueError):
                    ded = 1.0 if quien else 0.0
                    if quien:
                        avisos.append(f"Tarea «{wb}»: dedicación inválida o vacía para {quien}; se asume 1.")
                recs.append({"perfil": texto(r.get("perfil")), "ded": ded, "asignado": quien})
            if not recs and t.get("asignado"):
                recs = [{"perfil": "", "ded": 1.0, "asignado": a} for a in lista(t.get("asignado"))]
                legacy.append(wb)
            if not any(x["asignado"] for x in recs):
                avisos.append(f"Tarea «{wb}» sin recursos asignados.")
            inicio_t = est.get("inicio_estimado", t.get("inicio_estimado"))
            tareas.append({
                "wb": wb, "tam": tam, "estado": estado, "av": av, "ini": None, "fin": None,
                "cancelada": cancelada, "inicio_min": parse_fecha(inicio_t),
                "recursos": recs, "asignado": [r["asignado"] for r in recs if r["asignado"]],
                "incert": texto(est.get("incertidumbre", t.get("incertidumbre"))),
                "pts": pts, "dias": dias,
                "pend_pts": (pts or 0) * (1 - av), "pend_dias": (dias or 0) * (1 - av),
                "detalle": det,
            })
        p["hitos"].append({
            "nombre": texto(h.get("nombre", h.get("hito"))) or "(sin nombre)", "descripcion": texto(h.get("descripcion")),
            "fecha_hito": parse_fecha(h.get("fecha_comprometida")), "fecha_inicio": parse_fecha(h.get("fecha_inicio")),
            "tareas": tareas,
        })

    if sin_estado:
        avisos.append(f"{len(sin_estado)} tarea(s) sin estado (se asume backlog): " + "; ".join(sin_estado))
    if legacy:
        avisos.append(f"{len(legacy)} tarea(s) con el formato antiguo «asignado:» (se asume dedicación 100%): " + "; ".join(legacy))

    # programación por recurso, en el orden de ejecución del archivo
    prev = None
    for h in p["hitos"]:
        pend = [t for t in h["tareas"] if t["av"] < 1]
        for t in pend:
            programar_tarea(t, h, corte, feriados, indisp, ocup)
        h["pend"] = pend
        h["inicio_est"] = min((t["ini"] for t in pend if t["ini"]), default=None)
        if h["fecha_inicio"] and h["fecha_hito"] and h["fecha_inicio"] > h["fecha_hito"]:
            avisos.append(f"Hito «{h['nombre']}»: fecha_inicio posterior a la fecha comprometida.")
        h["n_pend"] = len(pend)
        h["pts_pend"] = sum(t["pend_pts"] for t in pend)
        h["dias_pend"] = sum(t["pend_dias"] for t in pend)
        h["espera"] = sum(t["espera"] for t in pend)
        h["espera_rec"] = sum(t["espera_rec"] for t in pend)
        h["sin_estimar"] = [t for t in pend if t["dias"] is None]
        h["recursos"] = sorted({r for t in pend for r in t["asignado"]})
        h["disp"] = dias_habiles(corte, h["fecha_hito"], feriados) if h["fecha_hito"] else None
        if h["n_pend"] == 0:
            h["estado"], h["cierre"], h["brecha"] = "terminado", None, None
        else:
            h["cierre"] = max((t["fin"] for t in pend if t["fin"]), default=corte)
            h["brecha"] = dias_habiles(h["fecha_hito"], h["cierre"], feriados) if h["fecha_hito"] else None
            b = h["brecha"]
            h["estado"] = "riesgo" if b is None or b > TOLERANCIA else ("ajustado" if b > 0 else "ok")
        if h["fecha_hito"] is None:
            avisos.append(f"Hito «{h['nombre']}» sin fecha_comprometida.")
        elif prev and h["fecha_hito"] < prev:
            avisos.append(f"Hito «{h['nombre']}» tiene fecha anterior a la del hito previo (con recursos compartidos, las tareas del hito previo se programan primero).")
        prev = h["fecha_hito"] or prev
        if h["sin_estimar"]:
            avisos.append(f"Hito «{h['nombre']}»: {len(h['sin_estimar'])} tarea(s) sin tamaño "
                          f"({', '.join(t['wb'] for t in h['sin_estimar'])}); su esfuerzo no está en la suma.")

    todas = [t for h in p["hitos"] for t in h["tareas"] if not t["cancelada"]]
    tot_pts = sum(t["pts"] or 0 for t in todas)
    p["avance"] = sum((t["pts"] or 0) * t["av"] for t in todas) / tot_pts if tot_pts else 0
    p["n_tareas"], p["n_pend"] = len(todas), sum(1 for t in todas if t["av"] < 1)
    p["pausadas"] = [(h["nombre"], t) for h in p["hitos"] for t in h["tareas"] if t["estado"] == "pausado"]
    p["alta_inc"] = [t for t in todas if t["av"] < 1 and t["incert"].lower() == "alta"]
    p["en_riesgo"] = sum(1 for h in p["hitos"] if h["estado"] == "riesgo")
    p["ultimo_comprometido"] = max((h["fecha_hito"] for h in p["hitos"] if h["fecha_hito"]), default=None)
    p["cierre_final"] = max((h["cierre"] for h in p["hitos"] if h["cierre"]), default=None)
    p["brecha_final"] = (dias_habiles(p["ultimo_comprometido"], p["cierre_final"], feriados)
                         if p["cierre_final"] and p["ultimo_comprometido"] else None)

    # carga por persona: días-persona = días pendientes × dedicación
    carga = {}
    for t in todas:
        if t["av"] >= 1:
            continue
        tot_ded = sum(x["ded"] for x in t["recursos"]) or 1
        for x in t["recursos"]:
            r = x["asignado"]
            if not r:
                continue
            c = carga.setdefault(r, {"n": 0, "pts": 0.0, "dias": 0.0})
            c["n"] += 1
            c["pts"] += t["pend_pts"] * x["ded"] / tot_ded
            c["dias"] += t["pend_dias"] * x["ded"]
            if r not in recursos:
                msg = f"Asignado «{r}» no existe en 00_planificacion.yml."
                if msg not in avisos:
                    avisos.append(msg)
    p["carga"] = dict(sorted(carga.items(), key=lambda kv: -kv[1]["dias"]))

    p["gestion"] = gestion
    p["indisp"] = {r: [(a, b) for a, b in indisp.get(r, []) if b >= corte]
                   for r in sorted({r for t in todas for r in t["asignado"]})}
    nombres_pausadas = [t["wb"] for _, t in p["pausadas"]]
    for s in gestion.get("stoppers", []) or []:
        wb = s.get("wb")
        if wb and not get_close_matches(wb, nombres_pausadas, n=1, cutoff=0.8):
            avisos.append(f"04_gestion: el stopper «{wb}» no coincide con ninguna tarea pausada.")
    p["avisos"] = avisos
    return p


# ───────────────────────────── HTML ─────────────────────────────
CSS = """
:root{--bg:#eef1f4;--sf:#fff;--ink:#16222e;--mut:#5d6b78;--ln:#d5dce3;--ok:#1f8a5b;--pau:#b87f00;--bad:#c4402f;--idle:#8a96a2;--soft:#f4f6f8}
@media (prefers-color-scheme:dark){:root{--bg:#10171e;--sf:#18222c;--ink:#e6ecf1;--mut:#92a0ad;--ln:#2b3946;--ok:#3fb887;--pau:#e0aa24;--bad:#ea6b5a;--idle:#6d7a86;--soft:#1e2a35}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 16px 56px}
h1{font-size:28px;margin:0;letter-spacing:-.01em}
h2{font-size:22px;margin:0 0 4px}
h3{font-size:17px;margin:30px 0 8px;padding-top:14px;border-top:1px solid var(--ln)}
h4{font-size:14px;margin:16px 0 6px;color:var(--mut)}
.sub{color:var(--mut);margin:2px 0 0}
.proy{background:var(--sf);border:1px solid var(--ln);border-radius:10px;padding:18px 20px;margin-top:28px}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--ln);vertical-align:top}
th{color:var(--mut);font-weight:500;font-size:13px}
.n{text-align:right;white-space:nowrap}
th.x,td.x{background:var(--soft)}
.st{white-space:nowrap;font-weight:500}
.st:before{content:"";display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--c);margin-right:6px}
.ok{--c:var(--ok)}.pau{--c:var(--pau)}.bad{--c:var(--bad)}.idle{--c:var(--idle)}
.bar{height:8px;background:var(--ln);border-radius:4px;overflow:hidden;min-width:90px}
.bar i{display:block;height:100%;background:var(--ok)}
abbr{text-decoration:none;border-bottom:1px dotted var(--mut);margin-right:6px;cursor:help}
.alert{border-left:4px solid var(--pau);background:var(--soft);padding:6px 12px;margin:6px 0;border-radius:0 6px 6px 0;font-size:14px}
.note{color:var(--mut);font-size:13px;margin:8px 0 0}
details{margin:6px 0}
details.sec{margin:0;border-top:1px solid var(--ln)}
details.sec>summary{list-style:none;font-size:17px;font-weight:600;padding:14px 0 8px}
details.sec>summary::-webkit-details-marker{display:none}
details.sec>summary:before{content:"▸";display:inline-block;width:1.2em;color:var(--mut);transition:transform .15s}
details.sec[open]>summary:before{transform:rotate(90deg)}
details.sec>.cuerpo{padding-bottom:8px}
details.proy-d>summary{list-style:none}
details.proy-d>summary::-webkit-details-marker{display:none}
details.proy-d>summary h2{display:inline}
details.proy-d>summary:before{content:"▸";display:inline-block;width:1.1em;color:var(--mut);font-size:20px;transition:transform .15s}
details.proy-d[open]>summary:before{transform:rotate(90deg)}
.ctl{display:flex;gap:8px;margin:14px 0 0}
.ctl button{font:inherit;font-size:13px;background:var(--sf);color:var(--ink);border:1px solid var(--ln);border-radius:6px;padding:4px 10px;cursor:pointer}
summary{cursor:pointer;font-weight:500}
.gantt{min-width:720px}
.g-head,.g-row{display:grid;grid-template-columns:270px 1fr;gap:10px;align-items:center}
.g-head{height:20px;color:var(--mut);font-size:12px}
.g-head div,.g-track{position:relative}
.g-head span{position:absolute;transform:translateX(-50%)}
.g-row{border-top:1px solid var(--ln);padding:4px 0;font-size:13px}
.g-row small{display:block;color:var(--mut)}
.g-track{height:30px}
.g-plan{position:absolute;top:5px;height:7px;border:1px solid var(--mut);background:var(--soft);border-radius:2px}
.g-bar{position:absolute;top:16px;height:8px;border-radius:2px;background:var(--c)}
.mk{position:absolute;top:2px;width:11px;height:11px;border:2px solid var(--ink);background:var(--sf);transform:translateX(-5px) rotate(45deg)}
.ci{position:absolute;top:15px;width:12px;height:12px;border-radius:50%;transform:translateX(-6px);background:var(--c);border:2px solid var(--sf)}
.hoy{position:absolute;top:-4px;bottom:-4px;width:0;border-left:2px dashed var(--bad)}
.leg{display:flex;gap:16px;flex-wrap:wrap;color:var(--mut);font-size:13px;margin-top:8px}
a{color:inherit}
"""


def barra(frac):
    return f'<div class="bar"><i style="width:{frac * 100:.0f}%"></i></div>'


def estado_html(clave):
    txt, cls = ESTADOS_HITO[clave]
    return f'<span class="st {cls}">{txt}</span>'


def recursos_html(iniciales, nombres):
    return "".join(f'<abbr title="{e(nombres.get(r, r))}">{e(r)}</abbr>' for r in iniciales) or "—"


def av_txt(t):
    return "—" if t.get("cancelada") else f'{t["av"] * 100:.0f}%'


def recursos_ded_html(t, nombres):
    def una(x):
        if not x["asignado"]:  # plaza sin persona: se muestra el perfil requerido
            return f'<abbr title="Sin asignar">{e(x["perfil"] or "sin perfil")}: por asignar</abbr>'
        return (f'<abbr title="{e(nombres.get(x["asignado"], x["asignado"]))} · {e(x["perfil"] or "sin perfil")}">'
                f'{e(x["asignado"])} {x["ded"] * 100:.0f}%</abbr>')
    return "".join(una(x) for x in t["recursos"]) or "—"


def gantt(p, corte):
    fechas = [corte]
    for h in p["hitos"]:
        fechas += [x for x in (h["fecha_hito"], h["cierre"], h["fecha_inicio"], h["inicio_est"]) if x]
    t0, t1 = min(fechas) - timedelta(days=7), max(fechas) + timedelta(days=14)
    span = max((t1 - t0).days, 1)

    def pc(d):
        return max(0, min(100, (d - t0).days / span * 100))

    ticks, m = "", date(t0.year, t0.month, 1)
    while m <= t1:
        if m >= t0:
            ticks += f'<span style="left:{pc(m):.2f}%">{MESES[m.month - 1]} {m:%y}</span>'
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    out = f'<div class="gantt"><div class="g-head"><div></div><div>{ticks}</div></div>'
    for h in p["hitos"]:
        cls = ESTADOS_HITO[h["estado"]][1]
        tr = f'<b class="hoy" style="left:{pc(corte):.2f}%" title="Fecha de corte"></b>'
        inicio_plan = h["fecha_inicio"] or h["inicio_est"]
        if inicio_plan and h["fecha_hito"] and inicio_plan <= h["fecha_hito"]:
            a, b = pc(inicio_plan), pc(h["fecha_hito"])
            tr += (f'<i class="g-plan" style="left:{a:.2f}%;width:{max(b - a, 0.3):.2f}%" '
                   f'title="Plan: {fmt_f(inicio_plan)} → {fmt_f(h["fecha_hito"])}"></i>')
        if h["cierre"] and h["inicio_est"]:
            a, b = pc(h["inicio_est"]), pc(h["cierre"])
            tr += (f'<i class="g-bar {cls}" style="left:{a:.2f}%;width:{max(b - a, 0.3):.2f}%" '
                   f'title="Estimado: {fmt_f(h["inicio_est"])} → {fmt_f(h["cierre"])}"></i>')
        if h["cierre"]:
            tr += f'<i class="ci {cls}" style="left:{pc(h["cierre"]):.2f}%" title="Cierre estimado {fmt_f(h["cierre"])}"></i>'
        if h["fecha_hito"]:
            tr += f'<i class="mk" style="left:{pc(h["fecha_hito"]):.2f}%" title="Comprometido {fmt_f(h["fecha_hito"])}"></i>'
        ini_txt = f"Inicio {fmt_f(h['fecha_inicio'] or h['inicio_est'])} · " if (h["fecha_inicio"] or h["inicio_est"]) else ""
        if h["estado"] == "terminado":
            sub = f'{ini_txt}comprometido {fmt_f(h["fecha_hito"])} · terminado'
        else:
            b = "" if h["brecha"] is None else f' ({h["brecha"]:+d} d hábiles)'
            esp = f' · incluye {h["espera"]} d de espera por ausencias' if h["espera"] else ""
            sub = f'{ini_txt}comprometido {fmt_f(h["fecha_hito"])} · cierre {fmt_f(h["cierre"])}{b}{esp}'
        out += (f'<div class="g-row"><div>{e(h["nombre"])}<small>{e(sub)}</small></div>'
                f'<div class="g-track">{tr}</div></div>')
    leyenda = ('<div class="leg"><span>▭ Plan (inicio → fecha comprometida)</span><span>▬ Estimado (inicio de tareas → cierre)</span>'
               '<span>◇ Fecha comprometida</span><span>● Cierre estimado</span>'
               '<span style="color:var(--bad)">┆ Fecha de corte</span></div>')
    return f'<div class="scroll">{out}</div></div>{leyenda}'


def detalle_tareas(p, nombres):
    out = ""
    for h in p["hitos"]:
        filas = "".join(
            f'<tr><td title="{e(t["detalle"])}">{e(t["wb"])}</td><td>{e(t["tam"] or "sin estimar")}</td>'
            f'<td class="n">{fmt_n(t["pts"]) if t["pts"] is not None else "—"}</td>'
            f'<td class="n">{fmt_n(t["dias"]) if t["dias"] is not None else "—"}</td>'
            f'<td>{recursos_ded_html(t, nombres)}</td><td>{e(t["incert"])}</td>'
            f'<td>{e(t["estado"])}</td><td class="n">{av_txt(t)}</td></tr>' for t in h["tareas"])
        out += (f'<details><summary>{e(h["nombre"])} · {len(h["tareas"])} tareas, {h["n_pend"]} pendientes</summary>'
                '<div class="scroll"><table><tr><th>Tarea</th><th>Tamaño</th><th class="n">Puntos</th><th class="n">Días</th>'
                f'<th>Recursos (dedicación)</th><th>Incertidumbre</th><th>Estado</th><th class="n">Avance</th></tr>{filas}</table></div></details>')
    return out


NIVEL = {"baja": 1, "bajo": 1, "media": 2, "medio": 2, "alta": 3, "alto": 3}


def nivel_riesgo(prob, imp):
    a, b = NIVEL.get(str(prob).strip().lower()), NIVEL.get(str(imp).strip().lower())
    if not a or not b:
        return "Sin evaluar", "idle"
    v = a * b
    return ("Alto", "bad") if v >= 6 else (("Medio", "pau") if v >= 3 else ("Bajo", "ok"))


def texto_riesgo(p, auto):
    """Texto del riesgo calculado desde las tareas; None si ya no aplica."""
    pend = [t for h in p["hitos"] for t in h["pend"]]
    if auto == "alta_incertidumbre" and p["alta_inc"]:
        return f"{len(p['alta_inc'])} tareas pendientes con incertidumbre alta: " + "; ".join(t["wb"] for t in p["alta_inc"])
    if auto == "sin_estimar":
        l = [t for t in pend if t["dias"] is None]
        if l:
            return f"{len(l)} tarea(s) pendientes sin tamaño: " + "; ".join(t["wb"] for t in l)
    if auto == "concentracion_carga":
        tot = sum(c["dias"] for c in p["carga"].values())
        if tot:
            r, c = next(iter(p["carga"].items()))
            if c["dias"] / tot >= 0.5:
                return f"{r} concentra el {c['dias'] / tot * 100:.0f}% de los días pendientes ({fmt_n(c['dias'])} de {fmt_n(tot)})."
    return None


def tabla(cabeceras, filas):
    th = "".join(f"<th>{c}</th>" for c in cabeceras)
    return f'<div class="scroll"><table><tr>{th}</tr>{"".join(filas)}</table></div>'


def seccion_riesgos(p, nombres):
    ges = p["gestion"]
    out = ""
    # riesgos
    filas = []
    for r in ges.get("riesgos") or []:
        txt = r.get("riesgo") or texto_riesgo(p, r.get("auto"))
        if not txt:
            continue
        niv, cls = nivel_riesgo(r.get("probabilidad"), r.get("impacto"))
        filas.append(f'<tr><td>R{len(filas) + 1}</td><td>{e(txt)}</td><td>{e(str(r.get("probabilidad") or "—"))}</td>'
                     f'<td>{e(str(r.get("impacto") or "—"))}</td><td><span class="st {cls}">{niv}</span></td>'
                     f'<td>{e(str(r.get("mitigacion") or "—"))}</td><td>{e(str(r.get("responsable") or "—"))}</td></tr>')
    out += "<h4>Riesgos identificados</h4>" + (tabla(["Id", "Riesgo", "Probabilidad", "Impacto", "Nivel", "Mitigación", "Responsable"], filas)
                                 if filas else '<p class="note">Sin riesgos vigentes en 04_gestion.yml.</p>')
    # ausencias que retrasan
    aus = []
    for h in p["hitos"]:
        for t in h["pend"]:
            if t["espera"]:
                rangos = "; ".join(f"{r} {fmt_f(a)}–{fmt_f(b)}" for r in t["asignado"] for a, b in p["indisp"].get(r, []))
                aus.append(f'<tr><td>{e(t["wb"])}</td><td>{e(h["nombre"])}</td><td class="n">{t["espera"]}</td><td>{e(rangos)}</td></tr>')
    if aus:
        out += "<h4>Ausencias que retrasan tareas</h4>" + tabla(["Tarea", "Hito", "Días hábiles de espera", "Ausencias"], aus)
    # esperas por recurso ocupado
    ocu = [f'<tr><td>{e(t["wb"])}</td><td>{e(h["nombre"])}</td><td>{recursos_ded_html(t, nombres)}</td><td class="n">{t["espera_rec"]}</td></tr>'
           for h in p["hitos"] for t in h["pend"] if t["espera_rec"]]
    if ocu:
        out += "<h4>Esperas por recurso ocupado</h4>" + tabla(["Tarea", "Hito", "Recursos", "Días hábiles de espera"], ocu)
    # stoppers
    stp = ges.get("stoppers") or []
    filas = []
    for hito, t in p["pausadas"]:
        s = next((x for x in stp if get_close_matches(t["wb"], [str(x.get("wb", ""))], n=1, cutoff=0.6)), None)
        if s is None and len(stp) == 1 and len(p["pausadas"]) == 1:
            s = stp[0]
        s = s or {}
        crit = ' <span class="st bad">crítico</span>' if s.get("critico") else ""
        g = lambda k: e(str(s.get(k) or "—"))
        filas.append(f'<tr><td>{e(t["wb"])}{crit}<br><small>{e(hito)}</small></td><td>{g("stopper")}</td><td>{g("desde")}</td>'
                     f'<td>{g("impacto_si_no_se_resuelve")}</td><td>{g("quien_lo_destraba")}</td><td>{g("fecha_limite")}</td>'
                     f'<td>{g("decision_que_lo_resuelve")}</td></tr>')
    if filas:
        out += "<h4>Stoppers</h4>" + tabla(["Tarea pausada", "Stopper", "Desde", "Impacto si no se resuelve",
                                             "Quién lo destraba", "Fecha límite", "Decisión"], filas)
    # decisiones
    decs = [d for d in ges.get("decisiones") or [] if str(d.get("decision") or "").strip()]
    filas = []
    for d in decs:
        ops = [o for o in lista(d.get("opciones")) if re.sub(r"^[A-Za-z]\)\s*", "", o).strip()]
        g = lambda k: e(str(d.get(k) or "—"))
        filas.append(f'<tr><td>{g("id")}</td><td>{g("decision")}</td><td>{"<br>".join(e(o) for o in ops) or "—"}</td>'
                     f'<td>{g("recomendacion")}</td><td>{g("decide")}</td><td>{g("fecha_limite")}</td><td>{g("si_no_se_decide")}</td></tr>')
    if filas:
        out += "<h4>Decisiones</h4>" + tabla(["Id", "Decisión", "Opciones", "Recomendación", "Decide", "Fecha límite", "Si no se decide"], filas)
    elif stp:
        out += '<p class="note">Decisiones: pendientes de completar en 04_gestion.yml.</p>'
    # próximos pasos
    pasos = [(x.get("accion"), x.get("responsable"), x.get("fecha")) for x in ges.get("proximos_pasos") or [] if x.get("accion")]
    if not pasos:
        pasos = [(f'Terminar «{t["wb"]}» (avance {av_txt(t)})', ", ".join(t["asignado"]), "")
                 for h in p["hitos"] for t in h["tareas"] if t["estado"] == "wip"]
        pasos += [(f'Decidir {d.get("id")}: {d.get("decision")}', d.get("decide"), d.get("fecha_limite")) for d in decs]
    if pasos:
        out += "<h4>Próximos pasos</h4>" + tabla(["Acción", "Responsable", "Fecha"], [
            f'<tr><td>{e(str(a))}</td><td>{e(str(r or "—"))}</td><td>{e(str(f or "—"))}</td></tr>' for a, r, f in pasos])
    # alertas de datos
    if p["avisos"]:
        out += "<h4>Alertas de datos</h4>" + "".join(f'<div class="alert">{e(a)}</div>' for a in p["avisos"])
    return out


def sec(titulo, cuerpo, abierto=True):
    return (f'<details class="sec"{" open" if abierto else ""}><summary>{titulo}</summary>'
            f'<div class="cuerpo">{cuerpo}</div></details>')


def seccion_proyecto(p, corte, nombres):
    carga = "".join(
        f'<tr><td>{e(nombres.get(r, r))} ({e(r)})</td><td class="n">{c["n"]}</td><td class="n">{fmt_n(c["pts"])}</td>'
        f'<td class="n">{fmt_n(c["dias"])}</td><td>{e("; ".join(f"{fmt_f(a)}–{fmt_f(b)}" for a, b in p["indisp"].get(r, [])) or "—")}</td></tr>'
        for r, c in p["carga"].items())
    ali = "".join(f"<li>{e(x)}</li>" for x in p["alcance"])
    fue = "".join(f"<li>{e(x)}</li>" for x in p["fuera_alcance"] if x)
    sup = "".join(f"<li>{e(x)}</li>" for x in p["supuestos"])
    alcance = f"<h4>Alcance</h4><ul>{ali or '<li>—</li>'}</ul><h4>Fuera de alcance</h4><ul>{fue or '<li>—</li>'}</ul><h4>Supuestos</h4><ul>{sup or '<li>—</li>'}</ul>"
    fechas = (gantt(p, corte) + '<p class="note">Cierre estimado = fin de la última tarea del hito. Las tareas se programan en orden de ejecución y cada una parte cuando sus personas tienen capacidad libre '
              '(100% por persona y día, compartida entre proyectos), sin contar feriados ni ausencias. Brecha positiva = el cierre queda después de la fecha comprometida.</p>')
    carga_t = (f'<div class="scroll"><table><tr><th>Persona</th><th class="n">Tareas pendientes</th><th class="n">Puntos</th><th class="n">Días-persona</th>'
               f'<th>Ausencias desde el corte</th></tr>{carga}</table></div>'
               '<p class="note">Días-persona = días pendientes de la tarea × dedicación de la persona. Los puntos de una tarea compartida se reparten según la dedicación.</p>')
    return f"""<details class="proy proy-d" open id="{e(re.sub(r'[^a-z0-9]+', '-', p['carpeta'].lower()))}">
<summary><h2>{e(p['nombre'])}</h2></summary><p class="sub">{e(p['objetivo'])}</p>
<p class="sub">Avance ponderado por puntos: <b>{p['avance'] * 100:.0f}%</b> · {p['n_pend']} de {p['n_tareas']} tareas pendientes</p>
{sec('Alcance y supuestos', alcance)}
{sec('Riesgos', seccion_riesgos(p, nombres))}
{sec('Fechas comprometidas vs. cierre estimado', fechas)}
{sec('Tareas', detalle_tareas(p, nombres), abierto=False)}
{sec('Carga pendiente por persona', carga_t)}
</details>"""


def resumen_portafolio(proys):
    filas = ""
    for p in proys:
        b = p["brecha_final"]
        filas += (f'<tr><td><a href="#{e(re.sub(r"[^a-z0-9]+", "-", p["carpeta"].lower()))}"><b>{e(p["nombre"])}</b></a></td>'
                  f'<td class="n">{e(str(p["prioridad"]))}</td><td>{barra(p["avance"])}<small>{p["avance"] * 100:.0f}%</small></td>'
                  f'<td class="n">{p["n_pend"]}/{p["n_tareas"]}</td><td class="n">{p["en_riesgo"]}</td>'
                  f'<td class="n">{fmt_f(p["ultimo_comprometido"])}</td><td class="n">{fmt_f(p["cierre_final"])}</td>'
                  f'<td class="n">{"—" if b is None else f"{b:+d} d"}</td></tr>')
    return ('<div class="scroll"><table><tr><th>Proyecto</th><th class="n">Prioridad</th><th>Avance</th>'
            '<th class="n">Tareas pendientes</th><th class="n">Hitos en riesgo</th><th class="n">Último hito comprometido</th>'
            f'<th class="n">Cierre estimado final</th><th class="n">Brecha final</th></tr>{filas}</table></div>')


def generar_html(port, proys, corte, reporte, nombres, link=""):
    cuerpo = "".join(seccion_proyecto(p, corte, nombres) for p in proys)
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(port.get('nombre', 'Portafolio'))}</title>
<style>{CSS}</style></head><body><main>
<h1>{e(port.get('nombre', 'Portafolio'))}</h1>
<p class="sub">Responsable: {e(str(port.get('responsable', '') or '—'))} · Reporte {fmt_f(reporte)} · Fecha de corte {fmt_f(corte)}</p>
<p class="sub"><a href="{e(link)}">Ver vista por recurso →</a></p>
<div class="ctl"><button onclick="document.querySelectorAll('details').forEach(d=>d.open=true)">Expandir todo</button>
<button onclick="document.querySelectorAll('details').forEach(d=>d.open=false)">Contraer todo</button></div>
{sec('Resumen del portafolio', resumen_portafolio(proys))}
{cuerpo}
<p class="note">{e(str(port.get('pie_de_pagina', '') or ''))}</p></main></body></html>"""


def generar_md(port, proys, corte):
    out = [f"# {port.get('nombre', 'Portafolio')}", f"Fecha de corte: {fmt_f(corte)}", ""]
    for p in proys:
        out += [f"## {p['nombre']}", f"Avance: {p['avance'] * 100:.0f}% · {p['n_pend']}/{p['n_tareas']} tareas pendientes", "",
                "| Entregable | Fecha comprometida | Tareas pend. | Puntos pend. | Días pend. | Recursos | Cierre estimado | Brecha | Estado |",
                "|---|---|---|---|---|---|---|---|---|"]
        for h in p["hitos"]:
            term = h["estado"] == "terminado"
            out.append(f"| {h['nombre']} | {fmt_f(h['fecha_hito'])} | {h['n_pend']} | {fmt_n(h['pts_pend'])} | {fmt_n(h['dias_pend'])} | "
                       f"{', '.join(h['recursos']) or '—'} | {'—' if term else fmt_f(h['cierre'])} | "
                       f"{'—' if term or h['brecha'] is None else format(h['brecha'], '+d')} | {ESTADOS_HITO[h['estado']][0]} |")
        out.append("")
    return "\n".join(out)


# ───────────────────────────── vista por recurso ─────────────────────────────
CSS_REC = """
td.h{text-align:center;white-space:nowrap;font-variant-numeric:tabular-nums;min-width:62px}
td.h small{display:block;color:var(--mut);font-size:11px}
td.sob{background:color-mix(in srgb,var(--bad) 35%,transparent);font-weight:700}
.ro{font-weight:400;color:var(--mut);font-size:14px}
"""


def mes_sig(m):
    return date(m.year + (m.month == 12), m.month % 12 + 1, 1)


def rango(a, b):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


def carga_diaria(proys, feriados, indisp):
    """filas[r] = asignaciones de la persona; diaria[r][día] = suma de dedicaciones activas."""
    filas, diaria = {}, {}
    for p in proys:
        for h in p["hitos"]:
            for t in h["tareas"]:
                for x in t["recursos"]:
                    r = x["asignado"]
                    if not r:
                        continue
                    filas.setdefault(r, []).append({"p": p, "h": h, "t": t, "x": x})
                    if t["av"] < 1:
                        for d, frac in t["uso"].items():
                            if not any(a <= d <= b for a, b in indisp.get(r, [])):
                                dd = diaria.setdefault(r, {})
                                dd[d] = dd.get(d, 0) + x["ded"] * frac
    return filas, diaria


def celda_mes(r, m, corte, diaria, feriados, indisp):
    """(html, sobreasignado, pico) de una persona en un mes."""
    dias = [d for d in rango(max(m, corte + timedelta(days=1)), mes_sig(m) - timedelta(days=1)) if es_habil(d, feriados)]
    if not dias:
        return '<td class="h">—</td>', False, 0
    aus = sum(1 for d in dias if any(a <= d <= b for a, b in indisp.get(r, [])))
    vals = [diaria.get(r, {}).get(d, 0) for d in dias]
    disp = len(dias) - aus
    avg = sum(vals) / disp if disp else 0
    pico = max(vals)
    nota = f"<small>{aus} d aus.</small>" if aus else ""
    if avg == 0:
        return f'<td class="h">·{nota}</td>', False, 0
    sob = pico > 1 + 1e-9
    k = min(avg, 1) * 45
    cls, sty = (" sob", "") if sob else ("", f' style="background:color-mix(in srgb,var(--ok) {k:.0f}%,transparent)"')
    return f'<td class="h{cls}"{sty} title="Promedio {avg * 100:.0f}% · pico {pico * 100:.0f}%">{avg * 100:.0f}%{"⚠" if sob else ""}{nota}</td>', sob, pico


def fila_asignacion(a, feriados=frozenset()):
    p, h, t, x = a["p"], a["h"], a["t"], a["x"]
    dp = t["pend_dias"] * x["ded"]
    atraso = "—"
    if t["fin"] and t["ini"] and h["fecha_hito"]:
        b = dias_habiles(h["fecha_hito"], t["fin"], feriados)
        atraso = f'<span class="st bad">+{b} d hábiles</span>' if b > 0 else '<span class="st ok">en plazo</span>'
    return (f'<tr><td>{e(p["nombre"])}</td><td>{e(h["nombre"])}</td><td title="{e(t["detalle"])}">{e(t["wb"])}</td>'
            f'<td>{e(x["perfil"] or "—")}</td><td class="n">{x["ded"] * 100:.0f}%</td>'
            f'<td>{e(t["tam"] or "sin estimar")}</td><td class="n">{fmt_n(t["dias"]) if t["dias"] is not None else "—"}</td>'
            f'<td class="n">{fmt_n(dp)}</td><td>{e(t["estado"])} {av_txt(t)}</td>'
            f'<td class="n">{fmt_f(t["ini"]) if t["av"] < 1 else "—"}</td><td class="n">{fmt_f(t["fin"]) if t["av"] < 1 else "—"}</td>'
            f'<td class="n">{fmt_f(h["fecha_hito"])}</td><td>{atraso if t["av"] < 1 else "—"}</td>'
            f'<td class="n">{(t["espera_rec"] or "—") if t["av"] < 1 else "—"}</td></tr>')


CAB_ASIG = ["Proyecto", "Hito", "Tarea", "Perfil", "Dedicación", "Tamaño", "Días", "Días-persona pend.", "Estado",
            "Inicio estimado", "Fin estimado", "Hito comprometido", "Fin vs. hito", "Espera por recurso (d)"]


def generar_recursos_html(port, proys, corte, reporte, nombres, roles, feriados, indisp, link=""):
    filas, diaria = carga_diaria(proys, feriados, indisp)
    ultimo = max((d for v in diaria.values() for d in v), default=corte)
    meses, m = [], date(corte.year, corte.month, 1)
    while m <= ultimo:
        meses.append(m)
        m = mes_sig(m)
    orden = sorted(filas, key=lambda r: -sum(a["t"]["pend_dias"] * a["x"]["ded"] for a in filas[r]))
    matriz, alertas, secciones = [], [], ""
    for r in orden:
        pend = [a for a in filas[r] if a["t"]["av"] < 1]
        hechas = [a for a in filas[r] if a["t"]["av"] >= 1]
        dpers = sum(a["t"]["pend_dias"] * a["x"]["ded"] for a in pend)
        pico = max(diaria.get(r, {}).values(), default=0)
        celdas = ""
        for mes in meses:
            c, sob, pk = celda_mes(r, mes, corte, diaria, feriados, indisp)
            celdas += c
            if sob:
                alertas.append(f"{r} supera el 100% en {MESES[mes.month - 1]} {mes:%Y} (pico {pk * 100:.0f}%).")
        proyectos = sorted({a["p"]["nombre"] for a in filas[r]})
        matriz.append(f'<tr><td><a href="#r-{e(r)}"><b>{e(nombres.get(r, r))}</b></a> ({e(r)})</td><td>{e(roles.get(r, "—"))}</td>'
                      f'<td class="n">{len(proyectos)}</td><td class="n">{len(pend)}</td><td class="n">{fmt_n(dpers)}</td>{celdas}</tr>')
        pend.sort(key=lambda a: (a["t"]["ini"] or date.max, a["p"]["nombre"]))
        aus = "; ".join(f"{fmt_f(a)}–{fmt_f(b)}" for a, b in indisp.get(r, []) if b >= corte)
        cuerpo = (f'<p class="note">Proyectos: {e(", ".join(proyectos))}' + (f" · Ausencias desde el corte: {e(aus)}" if aus else "") + "</p>"
                  + (tabla(CAB_ASIG, [fila_asignacion(a, feriados) for a in pend]) if pend else '<p class="note">Sin tareas pendientes.</p>')
                  + (f'<details><summary>Finalizadas o canceladas ({len(hechas)})</summary>{tabla(CAB_ASIG, [fila_asignacion(a, feriados) for a in hechas])}</details>' if hechas else ""))
        resumen = (f'{e(r)} · {e(nombres.get(r, r))} <span class="ro">{e(roles.get(r, ""))} · {len(pend)} tareas pendientes · '
                   f'{fmt_n(dpers)} días-persona · pico {pico * 100:.0f}%{" ⚠" if pico > 1 + 1e-9 else ""}</span>')
        secciones += f'<div id="r-{e(r)}">' + sec(resumen, cuerpo) + "</div>"
    cab_m = "".join(f'<th class="h">{MESES[x.month - 1]} {x:%y}</th>' for x in meses)
    mat = tabla(["Recurso", "Rol", "Proyectos", "Tareas pend.", "Días-persona pend."] + [f'{MESES[x.month - 1]} {x:%y}' for x in meses], matriz)
    al = "".join(f'<div class="alert">{e(a)}</div>' for a in alertas) or '<p class="note">Nadie supera el 100% de dedicación: la programación pospone las tareas en vez de superponerlas.</p>'
    esp_f = [f'<tr><td>{e(p["nombre"])}</td><td>{e(h["nombre"])}</td><td>{e(t["wb"])}</td><td>{recursos_ded_html(t, nombres)}</td><td class="n">{t["espera_rec"]}</td></tr>'
             for p in proys for h in p["hitos"] for t in h["pend"] if t["espera_rec"]]
    esperas = ("<h4>Tareas que esperan por un recurso ocupado</h4>" + tabla(["Proyecto", "Hito", "Tarea", "Recursos", "Días hábiles de espera"], esp_f)) if esp_f else ""
    sin = [f"{nombres[r]} ({r})" for r in nombres if r not in filas]
    nota = ('<p class="note">Carga mensual = promedio diario de la suma de dedicaciones de las tareas activas (la duración de cada tarea es su tamaño en días, '
            'en el orden de ejecución de su proyecto). Los días de ausencia no cuentan. Cada persona tiene una capacidad máxima por día (hoy: ' + f"{CAPACIDAD * 100:.0f}%" + '): '
            'si dos tareas la necesitan a la vez, la de menor prioridad espera. ⚠ solo aparece si una tarea pide más del 100%.</p>' + (f'<p class="note">Sin asignaciones: {e(", ".join(sin))}.</p>' if sin else ""))
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Recursos · {e(port.get('nombre', 'Portafolio'))}</title>
<style>{CSS}{CSS_REC}</style></head><body><main>
<h1>Recursos · {e(port.get('nombre', 'Portafolio'))}</h1>
<p class="sub">Reporte {fmt_f(reporte)} · Fecha de corte {fmt_f(corte)} · <a href="{e(link)}">← Ver vista por proyecto</a></p>
<div class="ctl"><button onclick="document.querySelectorAll('details').forEach(d=>d.open=true)">Expandir todo</button>
<button onclick="document.querySelectorAll('details').forEach(d=>d.open=false)">Contraer todo</button></div>
{sec('Carga mensual por recurso', mat + nota)}
{sec('Sobreasignación y esperas por recurso', al + esperas)}
<h2 style="margin-top:28px">Asignaciones por recurso</h2>{secciones}
</main></body></html>"""


# ───────────────────────────── versión imprimible ─────────────────────────────
CSS_PRINT = """
@page{size:A4 landscape;margin:11mm 10mm 12mm}
*{box-sizing:border-box}
body{margin:0;background:#e9ecef;color:#111;font:11px/1.35 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif}
.pagina{background:#fff;max-width:1120px;margin:14px auto;padding:14px 18px}
.pagina+.pagina{page-break-before:always;break-before:page}
h1{font-size:19px;margin:0}
.meta{margin:4px 0 8px;color:#333}
.meta span{display:inline-block;margin:0 22px 3px 0}
th:nth-child(2){width:30%}th:nth-child(9){width:17%}
.leyenda{border:1px solid #888;padding:4px 8px;margin:6px 0 8px;font-size:10.5px}
table{width:100%;border-collapse:collapse}
th,td{border:1px solid #999;padding:3px 5px;vertical-align:top;text-align:left}
thead{display:table-header-group}
th{background:#ddd;font-size:10px;-webkit-print-color-adjust:exact;print-color-adjust:exact}
tr{break-inside:avoid;page-break-inside:avoid}
tr.hito td{background:#bbb;font-weight:700;font-size:11.5px;-webkit-print-color-adjust:exact;print-color-adjust:exact}
tr.hito td.f{font-weight:400;white-space:nowrap}
tr.fin td{color:#555;background:#f2f2f2;-webkit-print-color-adjust:exact;print-color-adjust:exact}
td small{display:block;color:#444;white-space:pre-line}
abbr{text-decoration:none;display:inline-block;margin-right:6px;white-space:nowrap}
.n{text-align:right;white-space:nowrap}
.chk{white-space:nowrap;line-height:1.7}
.chk span{display:inline-block;margin-right:5px}
.chk b{text-decoration:underline}
.nota{min-width:130px;height:34px}
.w{font-weight:700}
.acuerdos{margin-top:10px;break-inside:avoid;page-break-inside:avoid}
.acuerdos div{border-bottom:1px solid #777;height:22px}
.pie{margin-top:6px;color:#555;font-size:10px}
.btn{position:fixed;right:14px;top:10px;font:inherit;padding:6px 12px;cursor:pointer}
@media print{body{background:#fff}.pagina{max-width:none;margin:0;padding:0}.btn{display:none}}
"""


def generar_imprimible_html(port, proys, corte, reporte, nombres, eq):
    tams = list(eq["dias"])
    leyenda = " · ".join(f"<b>{t}</b> = {fmt_n(eq['dias'][t])} d / {fmt_n(eq['puntos'].get(t, 0))} pts" for t in tams)
    pags = ""
    for p in proys:
        filas = ""
        for h in p["hitos"]:
            txt, _ = ESTADOS_HITO[h["estado"]]
            ini_h = h["fecha_inicio"] or h["inicio_est"]
            pre = f"Inicio {fmt_f(ini_h)} · " if ini_h else ""
            if h["estado"] == "terminado":
                info = f"{pre}Comprometido {fmt_f(h['fecha_hito'])} · Terminado"
            else:
                b = "" if h["brecha"] is None else f" ({h['brecha']:+d} d hábiles)"
                info = f"{pre}Comprometido {fmt_f(h['fecha_hito'])} · cierre estimado {fmt_f(h['cierre'])}{b} · {txt}"
            filas += (f'<tr class="hito"><td colspan="6">{e(h["nombre"])} <span style="font-weight:400">— {e(info)}</span></td>'
                      f'<td colspan="3" class="f">Fecha corregida: ____ / ____ / ________</td></tr>')
            for i, t in enumerate(h["tareas"], 1):
                hecho = t["av"] >= 1
                det = f"<small>{e(t['detalle'])}</small>" if t["detalle"] and not hecho else ""
                if t["tam"] in eq["dias"]:
                    tam = f'<span class="w">{e(t["tam"])}</span><br>{fmt_n(t["dias"])} d · {fmt_n(t["pts"])} pts'
                else:
                    tam = '<span class="w">⚠ sin estimar</span>'
                est = f'{e(t["estado"])}<br><span class="w">{av_txt(t)}</span>'
                if not hecho and t["ini"]:
                    fechas = f'{fmt_f(t["ini"])}<br>{fmt_f(t["fin"])}'
                else:
                    fechas = "—"
                if hecho:
                    ctl = f'<td colspan="3" style="text-align:center">{"Cancelada" if t["cancelada"] else "Finalizada"}</td>'
                else:
                    av = "".join(f'<span>☐ {v}</span>' for v in (0, 25, 50, 75, 100))
                    nt = "".join(f'<span>☐ {x}</span>' for x in tams)
                    ctl = (f'<td class="chk">{av}</td><td class="chk">{nt}</td><td class="nota"></td>')
                filas += (f'<tr class="{"fin" if hecho else ""}"><td class="n">{i}</td><td><b>{e(t["wb"])}</b>{det}</td>'
                          f'<td>{recursos_ded_html(t, nombres)}</td><td>{tam}</td><td>{est}</td><td>{fechas}</td>{ctl}</tr>')
        pags += f"""<section class="pagina">
<h1>{e(p['nombre'])} · seguimiento de tareas</h1>
<div class="meta"><span>Fecha de corte: <b>{fmt_f(corte)}</b></span><span>Avance ponderado: <b>{p['avance'] * 100:.0f}%</b></span>
<span>Tareas pendientes: <b>{p['n_pend']}</b> de {p['n_tareas']}</span><span>Reunión con: ____________________</span><span>Fecha: ____ / ____ / ________</span></div>
<div class="leyenda">Equivalencias de tamaño: {leyenda}. Marca el avance real y, si corresponde, el nuevo tamaño; anota el motivo en Notas.</div>
<table><thead><tr><th>#</th><th>Tarea</th><th>Recursos (dedicación)</th><th>Tamaño actual</th><th>Estado · avance actual</th>
<th>Inicio / fin estimado</th><th>Avance real</th><th>Nuevo tamaño</th><th>Notas</th></tr></thead><tbody>{filas}</tbody></table>
<div class="acuerdos"><b>Acuerdos y decisiones</b><div></div><div></div><div></div></div>
<p class="pie">{e(port.get('nombre', ''))} · {e(p['nombre'])} · corte {fmt_f(corte)} · impreso {fmt_f(reporte)}. Actualiza tamaño, avance y estado en 02_milestones.yml y vuelve a generar el reporte.</p>
</section>"""
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Seguimiento de tareas · {e(port.get('nombre', ''))}</title>
<style>{CSS_PRINT}</style></head><body><button class="btn" onclick="window.print()">Imprimir</button>{pags}</body></html>"""


# ───────────────────────────── imprimible por usuario ─────────────────────────────
CSS_USU = """
h2.pers{font-size:13px;margin:12px 0 4px;border-bottom:2px solid #111;padding-bottom:2px}
.cab{display:flex;justify-content:space-between;align-items:flex-end}
.caja{display:inline-block;width:13px;height:13px;border:1.5px solid #111;vertical-align:middle}
td.c{text-align:center}
.pagina table{table-layout:fixed}
.chk{white-space:normal}
th:nth-child(1){width:3%}th:nth-child(2){width:9%}th:nth-child(3){width:22%}th:nth-child(4){width:7%}th:nth-child(5){width:6%}
th:nth-child(6){width:9%}th:nth-child(7){width:10%}th:nth-child(8){width:9%}th:nth-child(9){width:7%}th:nth-child(10){width:8%}th:nth-child(11){width:10%}
.ale{color:#111;font-weight:700}
"""


def fila_usuario(a, r, feriados):
    p, h, t, x = a["p"], a["h"], a["t"], a["x"]
    otros = ", ".join(f'{e(y["asignado"])} {y["ded"] * 100:.0f}%' for y in t["recursos"] if y["asignado"] and y["asignado"] != r) or "—"
    if t["dias"] is not None:
        dur = f'<b>{e(t["tam"])}</b> · {fmt_n(t["dias"])} d<small>{fmt_n(t["pend_dias"] * x["ded"])} d-pers. pend.</small>'
    else:
        dur = '<b>⚠ sin estimar</b>'
    if t["ini"]:
        fechas = f'{fmt_f(t["ini"])}<br>{fmt_f(t["fin"])}'
        if t["espera_rec"]:
            fechas += f'<small>espera {t["espera_rec"]} d (recurso ocupado)</small>'
    else:
        fechas = "sin fecha"
    atraso = ""
    if t["fin"] and h["fecha_hito"]:
        b = dias_habiles(h["fecha_hito"], t["fin"], feriados)
        if b > 0:
            atraso = f'<small class="ale">⚠ termina {b} d hábiles después del hito</small>'
    det = f"<small>{e(t['detalle'])}</small>" if t["detalle"] else ""
    av = "".join(f"<span>☐ {v}</span>" for v in (0, 25, 50, 75, 100))
    return (f'<tr><td class="c"><span class="caja"></span></td><td><b>{e(p["nombre"])}</b><small>{e(h["nombre"])}</small></td>'
            f'<td><b>{e(t["wb"])}</b>{det}</td><td>{x["ded"] * 100:.0f}%<small>{e(x["perfil"] or "—")}</small></td>'
            f'<td>{otros}</td><td>{dur}</td><td>{fechas}</td><td class="n">{fmt_f(h["fecha_hito"])}{atraso}</td>'
            f'<td>{e(t["estado"])}<br><b>{av_txt(t)}</b></td><td class="chk">{av}</td><td class="nota"></td></tr>')


CAB_USU = ["✔", "Proyecto · hito", "Tarea", "Mi dedicación · perfil", "Con", "Duración", "Inicio / fin estimado",
           "Hito comprometido", "Estado · avance", "Avance real", "Notas / bloqueos"]


def generar_usuarios_html(port, proys, corte, reporte, nombres, roles, feriados, indisp):
    filas, _ = carga_diaria(proys, feriados, indisp)
    limite = corte + timedelta(days=30)
    pags = ""
    for r in sorted(filas, key=lambda r: (nombres.get(r, r))):
        pend = sorted((a for a in filas[r] if a["t"]["av"] < 1), key=lambda a: (a["t"]["ini"] or date.max, a["p"]["nombre"]))
        if not pend:
            continue
        hechas = sum(1 for a in filas[r] if a["t"]["av"] >= 1 and not a["t"]["cancelada"])
        pronto = [a for a in pend if a["t"]["ini"] and a["t"]["ini"] <= limite]
        luego = [a for a in pend if a not in pronto]
        dpers = sum(a["t"]["pend_dias"] * a["x"]["ded"] for a in pend)
        aus = "; ".join(f"{fmt_f(a)}–{fmt_f(b)}" for a, b in indisp.get(r, []) if b >= corte)
        proyectos = sorted({a["p"]["nombre"] for a in pend})

        def bloque(titulo, lst):
            if not lst:
                return ""
            return (f'<h2 class="pers">{titulo}</h2><table><thead><tr>' + "".join(f"<th>{c}</th>" for c in CAB_USU) +
                    "</tr></thead><tbody>" + "".join(fila_usuario(a, r, feriados) for a in lst) + "</tbody></table>")
        pags += f"""<section class="pagina">
<div class="cab"><h1>{e(nombres.get(r, r))} ({e(r)}) · mis tareas</h1><span>{e(roles.get(r, ""))}</span></div>
<div class="meta"><span>Fecha de corte: <b>{fmt_f(corte)}</b></span><span>Tareas pendientes: <b>{len(pend)}</b></span>
<span>Carga pendiente: <b>{fmt_n(dpers)}</b> días-persona</span><span>Proyectos: <b>{e(", ".join(proyectos))}</b></span>
<span>Finalizadas: {hechas}</span>{f"<span>Ausencias: {e(aus)}</span>" if aus else ""}</div>
{bloque("Próximos 30 días (hasta " + fmt_f(limite) + ")", pronto)}
{bloque("Más adelante", luego)}
<div class="acuerdos"><b>Compromisos y apoyo que necesito</b><div></div><div></div><div></div></div>
<p class="pie">{e(port.get('nombre', ''))} · {e(nombres.get(r, r))} · corte {fmt_f(corte)} · impreso {fmt_f(reporte)}.
Las fechas son estimadas: tamaño, dedicación y capacidad libre de cada persona, en el orden de prioridad del portafolio.</p>
</section>"""
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Tareas por persona · {e(port.get('nombre', ''))}</title>
<style>{CSS_PRINT}{CSS_USU}</style></head><body><button class="btn" onclick="window.print()">Imprimir</button>{pags}</body></html>"""


# ───────────────────────────── main ─────────────────────────────
def prioridad_de(carpeta):
    r = sorted(glob.glob(os.path.join(carpeta, "01_proyecto*.yml")))
    pr = (cargar(r[0]).get("proyecto") or {}).get("prioridad") if r else None
    return pr if isinstance(pr, (int, float)) else 99


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--raiz", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--corte", help="fecha de corte dd/mm/aaaa (por defecto la de 00_portafolio.yml o hoy)")
    ap.add_argument("--salida", default="reporte_portafolio.html", help="nombre base de los archivos de salida")
    ap.add_argument("--capacidad", type=float, default=1.0,
                    help="capacidad máxima por persona y día para programar (1.0 = 100%%; 1.5 permite hasta 150%%)")
    ap.add_argument("--dir-salida", help="directorio donde se escriben los reportes (se crea si no existe; por defecto la raíz)")
    a = ap.parse_args()
    global CAPACIDAD
    CAPACIDAD = a.capacidad

    plan = cargar(os.path.join(a.raiz, "00_planificacion.yml"))
    port = cargar(os.path.join(a.raiz, "00_portafolio.yml"))
    eq = leer_equivalencias(plan)
    if not eq["dias"] or not eq["puntos"]:
        sys.exit("00_planificacion.yml: faltan las equivalencias de 'dias' y 'puntos'.")
    feriados = {parse_fecha(f) for f in (plan.get("feriados") or []) + (port.get("feriados") or [])}
    recursos = {r["funcionario"]: r.get("nombre", r["funcionario"]) for r in plan.get("recursos", []) or []}
    indisp = {r["funcionario"]: [(parse_fecha(x["inicio"]), parse_fecha(x["termino"])) for x in r.get("no_disponible") or []]
              for r in plan.get("recursos", []) or []}
    roles = {r["funcionario"]: r.get("rol", "") for r in plan.get("recursos", []) or []}
    reporte = parse_fecha(port.get("fecha_reporte")) or date.today()
    corte = parse_fecha(a.corte) or parse_fecha(port.get("fecha_corte")) or reporte

    carpetas = sorted(d for d in glob.glob(os.path.join(a.raiz, "*")) if os.path.isdir(d)
                      and glob.glob(os.path.join(d, "*milestones*.yml")))
    if not carpetas:
        sys.exit(f"No encontré carpetas de proyecto con *milestones*.yml en {a.raiz}")
    ocup = {}  # capacidad ya usada por persona y día, compartida entre proyectos
    carpetas.sort(key=lambda c: (prioridad_de(c), os.path.basename(c)))
    proys = sorted((cargar_proyecto(c, eq, recursos, corte, feriados, indisp, ocup) for c in carpetas),
                   key=lambda p: (p["prioridad"] if isinstance(p["prioridad"], (int, float)) else 99, p["nombre"]))

    destino = os.path.abspath(a.dir_salida) if a.dir_salida else a.raiz
    os.makedirs(destino, exist_ok=True)
    salida = a.salida if os.path.isabs(a.salida) else os.path.join(destino, a.salida)
    base = os.path.splitext(salida)[0]
    with open(salida, "w", encoding="utf-8") as f:
        f.write(generar_html(port, proys, corte, reporte, recursos, os.path.basename(base) + "_recursos.html"))
    with open(base + "_recursos.html", "w", encoding="utf-8") as f:
        f.write(generar_recursos_html(port, proys, corte, reporte, recursos, roles, feriados, indisp, os.path.basename(salida)))
    with open(base + "_usuarios.html", "w", encoding="utf-8") as f:
        f.write(generar_usuarios_html(port, proys, corte, reporte, recursos, roles, feriados, indisp))
    with open(base + "_imprimible.html", "w", encoding="utf-8") as f:
        f.write(generar_imprimible_html(port, proys, corte, reporte, recursos, eq))
    with open(os.path.splitext(salida)[0] + ".md", "w", encoding="utf-8") as f:
        f.write(generar_md(port, proys, corte))
    print(f"{len(proys)} proyecto(s) · corte {fmt_f(corte)}\n→ {salida}\n→ {base}_recursos.html\n→ {base}_imprimible.html\n→ {base}_usuarios.html\n→ {base}.md")


if __name__ == "__main__":
    main()
