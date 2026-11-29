#!/usr/bin/env python3
"""
generar_reporte.py — Construye el .md (Marp) de avance de portafolio a partir de
varias carpetas de proyecto con la estructura de YAML:

    RAIZ/
      00_portafolio.yml       (nombre, responsable, contacto, fecha_reporte, fecha_corte, pie_de_pagina, feriados)
      proyecto_a/
        01_proyecto.yml  02_equipo.yml  03_milestones.yml  04_alcance.yml  05_gestion.yml
      proyecto_b/
        ...

Uso:
    python generar_reporte.py RAIZ -o portafolio.md
    python generar_reporte.py RAIZ -o portafolio.md --detalle-tareas --filas 8

Requiere: pip install pyyaml

Reglas principales (ver constantes al inicio para ajustarlas):
  * Días y puntos por tarea se calculan con las equivalencias DIAS y PUNTOS de yml_a_md.py.
    Las tareas sin tamaño no suman puntos y se avisan por consola.
  * Puntos hechos = suma(puntos x avance). Avance % = hechos / total.
  * Estado del proyecto: se usa 01_proyecto.yml > proyecto.estado si está; si no se deriva:
    no_iniciado -> bloqueado (hay stoppers con texto) -> en_riesgo (desviación > 0 o riesgo rojo) -> en_curso.
  * Riesgos / stoppers / decisiones se unen entre proyectos y se renumeran (R1.., S1.., D1..).
    Los riesgos se ordenan de mayor a menor nivel (probabilidad x impacto).
  * Los campos vacíos se muestran como "[pendiente]".
  * Todo lo calculable se calcula (ver cada YAML): fin estimado = último hito; desviación = atraso en días
    hábiles del hito vencido más atrasado respecto de fecha_corte; capacidad = personas equivalentes x días
    hábiles entre fecha_corte y fin estimado; alertas, riesgos "auto", stoppers de tareas pausadas, stopper
    crítico, próximos pasos, definiciones, "podemos / no podemos hacer" y mensaje clave. Los valores manuales
    equivalentes (esfuerzo.desviacion_dias, capacidad.*, estado, fin_estimado) siguen funcionando como override.
  * Navegación en el HTML de Marp: tras la portada hay un índice con enlaces a cada proyecto
    (también desde las tablas del portafolio, riesgos, stoppers y decisiones). Cada proyecto
    abre con una lámina "separador" que enlaza al índice y al proyecto anterior / siguiente.
    Los enlaces usan la lámina final (#N), calculada una vez armado el deck.
  * Por proyecto se añade "carga por persona" (idea tomada de yml_a_md.py): tareas por estado y
    días / puntos pendientes de cada asignado, y las tareas abiertas sin responsable.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from itertools import zip_longest
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("Falta PyYAML. Instala con: pip install pyyaml")

# ----------------------------------------------------------------------------
# Constantes ajustables
# ----------------------------------------------------------------------------
ARCH_PORT = "00_portafolio.yml"
ARCH_GEN, ARCH_EQ, ARCH_MS, ARCH_AL, ARCH_GE = (
    "01_proyecto.yml", "02_equipo.yml", "03_milestones.yml", "04_alcance.yml", "05_gestion.yml")

PEND = "[pendiente]"
DIAS = {"XS": 1, "S": 5, "M": 15, "L": 35, "XL": 80, "XXL": 100}
PUNTOS = {"XS": 1, "S": 3, "M": 8, "L": 21, "XL": 55, "XXL": 124}
DEF_TAM = PUNTOS
DEF_NIVELES = {"baja": 3, "media": 8, "alta": 124}

EMOJI_ESTADO = {"en_curso": "🟢", "en_riesgo": "🟡",
                "bloqueado": "🔴", "no_iniciado": "⚪"}
ETIQ_ESTADO = {"en_curso": "En curso", "en_riesgo": "En riesgo",
               "bloqueado": "Bloqueado", "no_iniciado": "No iniciado"}

UMBRAL_ROJO = 9        # prob x impacto >= 9  -> 🔴
UMBRAL_AMARILLO = 3    # >= 3 -> 🟡, menor -> 🟢
UMBRAL_ATENCION = 6    # >= 6 -> "requiere atención inmediata"
UMBRAL_DESV_ROJO = 10  # días de atraso > 10 -> 🔴 (1..10 -> 🟡)
# persona en >= 1/3 de las tareas abiertas -> alerta de concentración
UMBRAL_CONCENTRACION = 1 / 3

EMOJI_TAREA = {"finalizado": "✅", "wip": "🔄", "pausado": "⏸️", "backlog": "📋"}

PROB_TXT = {1: "Baja", 2: "Media", 3: "Alta"}
IMP_TXT = {1: "Bajo", 2: "Medio", 3: "Alto"}


# ----------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------
def aviso(msg: str) -> None:
    print(f"⚠  {msg}", file=sys.stderr)


def txt(x) -> str:
    return "" if x is None else str(x).strip()


def pend(x, ph: str = PEND) -> str:
    t = txt(x)
    return t if t else ph


def cell(x) -> str:
    return txt(x).replace("|", "\\|").replace("\n", "<br>")


def to_num(x, default: float = 0.0) -> float:
    if x is None or isinstance(x, bool):
        return default
    if isinstance(x, (int, float)):
        return float(x)
    try:
        return float(str(x).strip().replace("%", "").replace(",", "."))
    except ValueError:
        return default


def num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:.1f}"


def barra(p: float) -> str:
    n = max(0, min(10, int(p / 10 + 0.5)))
    return "▓" * n + "░" * (10 - n)


def avance_str(hechos: float, total: float) -> str:
    p = hechos / total * 100 if total else 0.0
    return f"{barra(p)} {p:.0f}%"


def lista_es(items) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " y " + items[-1]


def parse_fecha(x):
    """dd/mm/aaaa, dd-mm-aaaa o aaaa-mm-dd (o fecha ya leída por YAML). None si no se puede."""
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    t = txt(x)
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    return None


def fmt_fecha(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def dias_habiles(desde: date, hasta: date, feriados=frozenset()) -> int:
    """Días hábiles (lun-vie, sin feriados) en el intervalo (desde, hasta]. 0 si hasta <= desde."""
    n, d = 0, desde
    while d < hasta:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in feriados:
            n += 1
    return n


def por_hito(tareas) -> str:
    c = Counter(t.hito for t in tareas)
    return lista_es([f"{n} en {h}" for h, n in c.items()])


def cargar(ruta: Path) -> dict:
    if not ruta.exists():
        aviso(f"No existe {ruta}; se usan valores vacíos.")
        return {}
    try:
        data = yaml.safe_load(ruta.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        sys.exit(f"YAML inválido en {ruta}:\n{e}")
    return data if isinstance(data, dict) else {}


def lista_dicts(x) -> list[dict]:
    return [i for i in (x or []) if isinstance(i, dict)]


def letra_nivel(x):
    t = txt(x).lower()
    return {"b": 1, "m": 2, "a": 3}.get(t[:1]) if t else None


def emoji_nivel(score) -> str:
    if score is None:
        return "⚪"
    if score >= UMBRAL_ROJO:
        return "🔴"
    if score >= UMBRAL_AMARILLO:
        return "🟡"
    return "🟢"


# ----------------------------------------------------------------------------
# Markdown: tablas y láminas
# ----------------------------------------------------------------------------
def tabla(header: list[str], rows: list[list]) -> str:
    if not rows:
        rows = [[PEND] + [""] * (len(header) - 1)]
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for r in rows:
        r = list(r) + [""] * (len(header) - len(r))
        out.append("| " + " | ".join(cell(c) for c in r) + " |")
    return "\n".join(out)


def laminas_tabla(titulo, header, rows, filas, pre="", post="", pie=None) -> list[str]:
    """Una tabla que se parte en varias láminas si supera `filas` filas."""
    chunks = [rows[i:i + filas] for i in range(0, len(rows), filas)] or [[]]
    out = []
    for k, ch in enumerate(chunks):
        ultimo = k == len(chunks) - 1
        filas_k = ch + (pie or [] if ultimo else [])
        t = titulo if len(chunks) == 1 else f"{titulo} ({k + 1}/{len(chunks)})"
        partes = [f"## {t}"]
        if pre and k == 0:
            partes.append(pre)
        partes.append(tabla(header, filas_k))
        if post and ultimo:
            partes.append(post)
        out.append("\n\n".join(partes))
    return out


# ----------------------------------------------------------------------------
# Enlaces internos (#N). Se escriben como @@CLAVE@@ y se resuelven al final.
# ----------------------------------------------------------------------------
def ancla(clave: str) -> str:
    return f"#@@{clave}@@"


def enlace(texto: str, clave: str) -> str:
    t = txt(texto).replace("[", "\\[").replace("]", "\\]")
    return f"[{t}]({ancla(clave)})"


def clave_proy(p) -> str:
    return f"PROY{p.orden}"


def enlace_proy(p) -> str:
    return enlace(p.nombre, clave_proy(p))


def resolver_destinos(texto: str, destinos: dict[str, int]) -> str:
    def _r(m):
        k = m.group(1)
        if k not in destinos:
            aviso(f"Enlace interno sin destino: {k}")
            return "1"
        return str(destinos[k])
    return re.sub(r"@@([A-Za-z0-9_]+)@@", _r, texto)


# ----------------------------------------------------------------------------
# Modelo
# ----------------------------------------------------------------------------
class Tarea:
    def __init__(self, hito: str, d: dict, tam_pts: dict, proyecto: str):
        self.hito = hito
        self.wb = txt(d.get("wb"))
        self.detalle = txt(d.get("detalle"))
        tam = txt(d.get("tamaño", d.get("tamano"))).upper()
        self.tam = tam or None
        self.puntos = None
        if tam:
            if tam in tam_pts:
                self.puntos = to_num(tam_pts[tam])
            else:
                aviso(
                    f"[{proyecto}] tamaño '{tam}' sin equivalencia en puntos (tarea: {self.wb}).")
        self.asignado = [txt(a) for a in (d.get("asignado") or []) if txt(a)]
        self.incert = txt(d.get("incertidumbre")).lower()
        self.estado = txt(d.get("estado")).lower() or "backlog"
        av = d.get("avance")
        av = to_num(av) if av is not None else (
            1.0 if self.estado == "finalizado" else 0.0)
        self.avance = max(0.0, min(1.0, av))

    @property
    def hechos(self) -> float:
        return (self.puntos or 0) * self.avance


class Hito:
    def __init__(self, d: dict, tam_pts: dict, proyecto: str):
        self.nombre = txt(d.get("hito"))
        self.descripcion = txt(d.get("descripcion"))
        raw = d.get("fecha_comprometida")
        self.fecha_d = parse_fecha(raw)
        if txt(raw) and self.fecha_d is None:
            aviso(f"[{proyecto}] fecha_comprometida '{txt(raw)}' del hito '{self.nombre}' no es dd/mm/aaaa; se ignora en los cálculos.")
        self.fecha = fmt_fecha(self.fecha_d) if self.fecha_d else txt(raw)
        self.tareas = [Tarea(self.nombre, t, tam_pts, proyecto)
                       for t in lista_dicts(d.get("tareas"))]

    @property
    def total(self) -> float:
        return sum(t.puntos or 0 for t in self.tareas)

    @property
    def hechos(self) -> float:
        return sum(t.hechos for t in self.tareas)

    @property
    def pct(self) -> float:
        if self.total:
            return self.hechos / self.total * 100
        if self.tareas:
            return sum(t.avance for t in self.tareas) / len(self.tareas) * 100
        return 0.0

    @property
    def categoria(self) -> str:
        if self.tareas and all(t.estado == "finalizado" for t in self.tareas):
            return "terminado"
        if any(t.estado in ("finalizado", "wip") or t.avance > 0 for t in self.tareas):
            return "en_curso"
        return "pendiente"


class Proyecto:
    def __init__(self, carpeta: Path, corte: date | None = None, feriados=frozenset()):
        self.carpeta = carpeta
        self.orden = 0
        self.gen = cargar(carpeta / ARCH_GEN)
        self.eq = cargar(carpeta / ARCH_EQ)
        self.ms = cargar(carpeta / ARCH_MS)
        self.al = cargar(carpeta / ARCH_AL)
        self.ge = cargar(carpeta / ARCH_GE)

        pg = self.gen.get("proyecto") or {}
        pm = self.ms.get("proyecto") or {}
        nom_g, nom_m = txt(pg.get("nombre")), txt(pm.get("nombre"))
        if nom_g and nom_m and nom_g != nom_m:
            aviso(
                f"[{carpeta.name}] nombre distinto en {ARCH_GEN} ('{nom_g}') y {ARCH_MS} ('{nom_m}'); se usa el de {ARCH_GEN}.")
        self.nombre = nom_g or nom_m or carpeta.name
        pr = pg.get("prioridad", pm.get("prioridad"))
        self.prioridad = to_num(pr, 999.0) if pr is not None else 999.0
        self.objetivo = txt(pg.get("objetivo"))

        self.tam_pts = PUNTOS.copy()
        self.niveles = DEF_NIVELES

        self.hitos = [Hito(h, self.tam_pts, self.nombre)
                      for h in lista_dicts(pm.get("entregas"))]
        self.tareas = [t for h in self.hitos for t in h.tareas]

        # Fin estimado: el declarado o, si falta, la fecha del último hito
        self.fin_d = parse_fecha(pg.get("fin_estimado")) or max(
            (h.fecha_d for h in self.hitos if h.fecha_d), default=None)
        self.fin = fmt_fecha(self.fin_d) if self.fin_d else txt(
            pg.get("fin_estimado"))

        # Esfuerzo y desviación
        esf = self.gen.get("esfuerzo") or {}
        self.dias_est = sum(DIAS.get(t.tam, 0) for t in self.tareas)
        self.dias_usados = sum(DIAS.get(t.tam, 0) *
                               t.avance for t in self.tareas)
        man = esf.get("desviacion_dias")
        self.desv = to_num(man) if txt(
            man) else self._desviacion(corte, feriados)

        # Equipo y capacidad
        self.recursos = [r for r in lista_dicts(self.eq.get("recursos"))
                         if txt(r.get("iniciales")) or txt(r.get("nombre"))]
        self.nombres = {txt(r.get("iniciales")): txt(r.get("nombre"))
                        for r in self.recursos if txt(r.get("iniciales"))}
        self.personas_eq = sum(to_num(r.get("dedicacion_proyecto_pct"))
                               for r in self.recursos) / 100
        cap = self.gen.get("capacidad") or {}
        cap_man = to_num(cap.get("capacidad_disponible_dias"))
        if cap_man > 0:
            self.cap_dias = cap_man
        elif corte and self.fin_d and self.personas_eq > 0:
            self.cap_dias = self.personas_eq * \
                dias_habiles(corte, self.fin_d, feriados)
        else:
            self.cap_dias = None
        self.cap_conclusion = txt(cap.get("conclusion"))
        self.alertas = self._alertas_auto(
        ) + [txt(a) for a in (self.eq.get("alertas") or []) if txt(a)]

        # Alcance
        self.supuestos = [s for s in lista_dicts(
            self.al.get("supuestos")) if txt(s.get("supuesto"))]
        self.definiciones = self._definiciones()
        self.fuera = [txt(f) for f in (
            self.al.get("fuera_de_alcance") or []) if txt(f)]
        self.podemos = self._podemos()

        # Gestión
        self.riesgos = self._riesgos()
        self.stoppers = self._stoppers()
        self.decisiones = [d for d in lista_dicts(
            self.ge.get("decisiones")) if txt(d.get("decision"))]
        self.no_podemos = self._no_podemos()
        self.pasos = ([p for p in lista_dicts(self.ge.get("proximos_pasos")) if txt(p.get("accion"))]
                      or self._pasos_auto())
        self.mensaje = txt(pg.get("mensaje_clave")) or self._mensaje_auto()

        self.estado_auto = False
        self.estado = self._estado()

    # --- cálculos derivados ---
    def persona(self, a: str) -> str:
        n = self.nombres.get(a)
        return f"{n} ({a})" if n and n != a else a

    def _desviacion(self, corte, feriados) -> float:
        """Atraso (días hábiles) del hito ya vencido más atrasado que aún no termina."""
        if not corte:
            return 0.0
        atrasos = [dias_habiles(h.fecha_d, corte, feriados) for h in self.hitos
                   if h.fecha_d and h.fecha_d < corte and h.categoria != "terminado"]
        return float(max(atrasos, default=0))

    def _concentracion(self):
        """Personas presentes en >= UMBRAL_CONCENTRACION de las tareas abiertas."""
        ab = [t for t in self.tareas if t.estado != "finalizado"]
        if len(ab) < 5:
            return [], len(ab)
        cnt = Counter(a for t in ab for a in set(t.asignado))
        return [(a, n) for a, n in cnt.most_common() if n / len(ab) >= UMBRAL_CONCENTRACION], len(ab)

    def _alertas_auto(self) -> list[str]:
        out = []
        sin = [t for t in self.tareas if t.estado !=
               "finalizado" and not t.asignado]
        if sin:
            out.append(
                f"{len(sin)} tarea(s) abierta(s) sin responsable ({por_hito(sin)})")
        altos, total = self._concentracion()
        for a, n in altos:
            out.append(f"{self.persona(a)} aparece en {n} de {total} tareas abiertas ({n / total:.0%}): "
                       "revisar sobreasignación / dependencia de personas clave")
        return out

    def _riesgo_auto(self, clave: str):
        ab = [t for t in self.tareas if t.estado != "finalizado"]
        texto = None
        if clave == "sin_estimar":
            ts = [t for t in ab if not t.puntos]
            if ts:
                texto = f"{len(ts)} tarea(s) sin estimar ({por_hito(ts)}): los puntos totales están subestimados"
        elif clave == "alta_incertidumbre":
            ts = [t for t in ab if t.incert == "alta"]
            if ts:
                texto = f"{len(ts)} tarea(s) abierta(s) con incertidumbre alta ({por_hito(ts)})"
        elif clave == "concentracion_carga":
            altos, total = self._concentracion()
            if altos:
                texto = "Concentración de carga en " + lista_es(
                    [f"{self.persona(a)} ({n} de {total} tareas abiertas)" for a, n in altos])
        else:
            aviso(f"[{self.nombre}] riesgo auto '{clave}' desconocido (usa sin_estimar, alta_incertidumbre o concentracion_carga).")
            return None
        if texto is None:
            print(
                f"ℹ  [{self.nombre}] riesgo automático '{clave}': sin casos, se omite.")
        return texto

    def _riesgos(self) -> list[dict]:
        out = []
        for r in lista_dicts(self.ge.get("riesgos")):
            r = dict(r)
            if not txt(r.get("riesgo")) and txt(r.get("auto")):
                r["riesgo"] = self._riesgo_auto(txt(r["auto"]).lower()) or ""
            if txt(r.get("riesgo")):
                out.append(r)
        return out

    def _stoppers(self) -> list[dict]:
        out = [dict(s) for s in lista_dicts(self.ge.get("stoppers"))
               if txt(s.get("stopper")) or txt(s.get("wb")) or txt(s.get("hito"))]
        for s in out:
            if txt(s.get("wb")) and not txt(s.get("hito")):
                s["hito"] = next(
                    (t.hito for t in self.tareas if t.wb.lower() == txt(s["wb"]).lower()), "")
        reg = {txt(s.get("wb")).lower() for s in out}
        for t in self.tareas:
            if t.estado == "pausado" and t.wb.lower() not in reg:
                out.append({"hito": t.hito, "wb": t.wb, "stopper": ""})
                aviso(
                    f"[{self.nombre}] tarea pausada '{t.wb}' sin stopper en {ARCH_GE}; se agrega para completar.")
        return out

    def stopper_critico(self):
        """(id, consecuencia): el marcado critico: true, o el único; consecuencia = su impacto."""
        sc = self.ge.get("stopper_critico") or {}
        sid = txt(sc.get("id"))
        base = next(
            (s for s in self.stoppers if sid and txt(s.get("id")) == sid), None)
        if base is None and not sid:
            marc = [s for s in self.stoppers if s.get("critico") is True]
            base = marc[0] if marc else (
                self.stoppers[0] if len(self.stoppers) == 1 else None)
            sid = txt(base.get("id")) if base else ""
        cons = txt(sc.get("consecuencia")) or (
            txt(base.get("impacto_si_no_se_resuelve")) if base else "")
        return sid, cons

    def _definiciones(self) -> list[dict]:
        auto = {
            "Hito terminado": "Todas sus tareas están en estado finalizado",
            "Tamaño de tarea (puntos · días)": "; ".join(
                f"{k} = {num(PUNTOS[k])} pts · {num(DIAS[k])} d" for k in PUNTOS),
            "Avance (%)": "Puntos hechos (puntos × avance de cada tarea) / puntos totales; "
                          "las tareas sin tamaño no suman",
        }
        for d in lista_dicts(self.al.get("definiciones")):
            if txt(d.get("termino")) and txt(d.get("definicion")):
                clave = next((k for k in auto if k.lower() == txt(
                    d["termino"]).lower()), txt(d["termino"]))
                auto[clave] = txt(d["definicion"])
        return [{"termino": k, "definicion": v} for k, v in auto.items()]

    def _podemos(self) -> list[dict]:
        manual = {txt(d.get("hito")).lower(): d for d in lista_dicts(self.al.get("podemos_hacer"))
                  if txt(d.get("hito"))}
        out, usados = [], set()
        for h in self.hitos:
            if h.categoria == "terminado":
                m = manual.get(h.nombre.lower(), {})
                usados.add(h.nombre.lower())
                out.append({"hito": h.nombre, "capacidad": txt(m.get("capacidad")) or h.descripcion or h.nombre,
                            "condicion": txt(m.get("condicion"))})
        for k, m in manual.items():
            if k not in usados and txt(m.get("capacidad")):
                out.append({"hito": txt(m.get("hito")), "capacidad": txt(m.get("capacidad")),
                            "condicion": txt(m.get("condicion"))})
        return out

    def _no_podemos(self) -> list[dict]:
        manual = lista_dicts(self.al.get("no_podemos_hacer"))
        out, usados = [], set()
        for t in self.tareas:
            if t.estado != "pausado":
                continue
            idx = next((i for i, m in enumerate(manual)
                        if i not in usados and txt(m.get("hito")).lower() == t.hito.lower()
                        and txt(m.get("funcionalidad")).lower() in ("", t.wb.lower())), None)
            m = manual[idx] if idx is not None else {}
            if idx is not None:
                usados.add(idx)
            st = next((txt(s.get("stopper")) for s in self.stoppers if txt(
                s.get("wb")).lower() == t.wb.lower()), "")
            out.append({"hito": t.hito, "funcionalidad": txt(m.get("funcionalidad")) or t.wb,
                        "motivo": txt(m.get("motivo")) or st, "alternativa": txt(m.get("alternativa"))})
        for i, m in enumerate(manual):
            if i not in usados and txt(m.get("funcionalidad")):
                out.append({"hito": txt(m.get("hito")), "funcionalidad": txt(m.get("funcionalidad")),
                            "motivo": txt(m.get("motivo")), "alternativa": txt(m.get("alternativa"))})
        return out

    def _pasos_auto(self) -> list[dict]:
        pasos = [{"accion": f"Continuar: {t.wb} ({t.avance:.0%})", "responsable": ", ".join(t.asignado), "fecha": ""}
                 for t in self.tareas if t.estado == "wip"]
        pasos += [{"accion": f"Decidir: {txt(d.get('decision'))}", "responsable": txt(d.get("decide")),
                   "fecha": txt(d.get("fecha_limite"))} for d in self.decisiones]
        return pasos

    def _mensaje_auto(self) -> str:
        fin = sum(1 for t in self.tareas if t.estado == "finalizado")
        ok = sum(1 for h in self.hitos if h.categoria == "terminado")
        partes = [f"{self.pct:.0f}% de avance ({fin} de {len(self.tareas)} tareas finalizadas, "
                  f"{ok} de {len(self.hitos)} hitos terminados)"]
        if self.dias_rest:
            partes.append(f"{num(self.dias_rest)} días de trabajo pendientes")
        if self.sin_estimar:
            partes.append(f"{self.sin_estimar} tarea(s) sin estimar")
        return "; ".join(partes)

    # --- métricas ---
    @property
    def total(self) -> float:
        return sum(t.puntos or 0 for t in self.tareas)

    @property
    def hechos(self) -> float:
        return sum(t.hechos for t in self.tareas)

    @property
    def pct(self) -> float:
        return self.hechos / self.total * 100 if self.total else 0.0

    @property
    def dias_rest(self) -> float:
        return self.dias_est - self.dias_usados

    @property
    def ppd(self):
        return self.hechos / self.dias_usados if self.dias_usados else None

    @property
    def sin_estimar(self) -> int:
        return sum(1 for t in self.tareas if not t.puntos)

    @property
    def sin_asignar(self) -> int:
        return sum(1 for t in self.tareas if not t.asignado and t.estado != "finalizado")

    def recursos_txt(self) -> str:
        partes = []
        for r in self.recursos:
            nombre = txt(r.get("nombre")) or txt(r.get("iniciales"))
            pct = to_num(r.get("dedicacion_proyecto_pct"))
            partes.append(f"{nombre} ({num(pct)}%)" if pct else nombre)
        return ", ".join(partes) if partes else PEND

    def dificultad(self):
        con_pts = [t for t in self.tareas if t.puntos]
        if not con_pts:
            return None, "n/a"
        prom = self.total / len(con_pts)
        if prom <= to_num(self.niveles.get("baja"), 2):
            nivel = "🟢 Baja"
        elif prom <= to_num(self.niveles.get("media"), 5):
            nivel = "🟡 Media"
        else:
            nivel = "🔴 Alta"
        return prom, nivel

    def _estado(self) -> str:
        manual = txt((self.gen.get("proyecto") or {}).get(
            "estado")).lower().replace(" ", "_")
        if manual in EMOJI_ESTADO:
            return manual
        if manual:
            aviso(
                f"[{self.nombre}] estado '{manual}' no válido; se deriva automáticamente.")
        self.estado_auto = True
        if (self.hechos == 0 and self.dias_usados == 0
                and not any(t.estado in ("wip", "finalizado") for t in self.tareas)):
            return "no_iniciado"
        if any(txt(s.get("stopper")) for s in self.stoppers):
            return "bloqueado"
        rojo = any((s := score_riesgo(r)) is not None and s >=
                   UMBRAL_ROJO for r in self.riesgos)
        if self.desv > 0 or rojo:
            return "en_riesgo"
        return "en_curso"


def score_riesgo(r: dict):
    p, i = letra_nivel(r.get("probabilidad")), letra_nivel(r.get("impacto"))
    return p * i if p and i else None


# ----------------------------------------------------------------------------
# Consolidación entre proyectos (renumeración global)
# ----------------------------------------------------------------------------
def consolidar(proys: list[Proyecto]):
    # Riesgos: ordenados por nivel desc
    riesgos = []
    for p in proys:
        for i, r in enumerate(p.riesgos):
            riesgos.append({"p": p, "r": r, "score": score_riesgo(r),
                            "prob": letra_nivel(r.get("probabilidad")),
                            "imp": letra_nivel(r.get("impacto")),
                            "orden": (p.prioridad, p.orden, i)})
    riesgos.sort(key=lambda x: (-(x["score"] or 0), x["orden"]))
    for n, it in enumerate(riesgos, 1):
        it["id"] = f"R{n}"

    stoppers, stop_map = [], {}
    for p in proys:
        for i, s in enumerate(p.stoppers):
            stoppers.append({"p": p, "s": s})
    for n, it in enumerate(stoppers, 1):
        it["id"] = f"S{n}"
        stop_map[(it["p"].orden, txt(it["s"].get("id")))] = it["id"]

    decisiones, dec_map = [], {}
    for p in proys:
        for d in p.decisiones:
            decisiones.append({"p": p, "d": d})
    for n, it in enumerate(decisiones, 1):
        it["id"] = f"D{n}"
        dec_map[(it["p"].orden, txt(it["d"].get("id")))] = it["id"]

    for it in stoppers:
        ref = txt(it["s"].get("decision_que_lo_resuelve"))
        it["dec"] = dec_map.get((it["p"].orden, ref), "") if ref else ""
        if ref and not it["dec"]:
            aviso(
                f"[{it['p'].nombre}] stopper {it['id']} referencia decisión '{ref}' que no existe.")
    return riesgos, stoppers, decisiones, stop_map, dec_map


# ----------------------------------------------------------------------------
# Láminas de la Parte 1 (portafolio)
# ----------------------------------------------------------------------------
def lam_portada(meta, proys):
    return ("<!-- _class: portada -->\n"
            f"## {pend(meta.get('nombre'), '[Nombre del portafolio]')}\n"
            f"### Avance de proyectos\n\n"
            f"{pend(meta.get('responsable'), '[Responsable]')} · "
            f"{pend(meta.get('fecha_reporte'), '[Fecha]')} · "
            f"Corte al {pend(meta.get('fecha_corte'), '[fecha de corte]')}")


def lam_indice(proys, filas):
    rows = [[enlace_proy(p), f"{EMOJI_ESTADO[p.estado]} {ETIQ_ESTADO[p.estado]}",
             avance_str(p.hechos, p.total), pend(p.fin)] for p in proys]
    pre = ("Haz clic en un proyecto para ir directo a su detalle · "
           f"{enlace('Parte 1: portafolio', 'P1')} · {enlace('Parte 2: proyectos', 'P2')}")
    return laminas_tabla("Índice de proyectos", ["Proyecto", "Estado", "Avance", "Fin estimado"],
                         rows, filas, pre=pre)


def lam_divisor1():
    return ("<!-- _class: separador -->\n"
            "## Parte 1\n\n"
            "Portafolio: todos los proyectos\n\n"
            "Visión general, recursos, esfuerzo, riesgos, stoppers y decisiones\n\n"
            f"{enlace('↑ Índice', 'INDICE')} · {enlace('Ir a Parte 2 →', 'P2')}")


def lam_portafolio(proys, filas):
    rows = []
    for p in proys:
        e = EMOJI_ESTADO[p.estado] + \
            (" No iniciado" if p.estado == "no_iniciado" else "")
        rows.append([enlace_proy(p), e, avance_str(p.hechos, p.total),
                     f"{num(p.hechos)} / {num(p.total)}",
                     f"{num(p.dias_usados)} / {num(p.dias_est)}", pend(p.fin)])
    h, t = sum(p.hechos for p in proys), sum(p.total for p in proys)
    du, de = sum(p.dias_usados for p in proys), sum(p.dias_est for p in proys)
    pie = [["**Total portafolio**", "", f"**{avance_str(h, t)}**",
            f"**{num(h)} / {num(t)}**", f"**{num(du)} / {num(de)}**", ""]]
    return laminas_tabla("Portafolio: avance de proyectos",
                         ["Proyecto", "Estado", "Avance", "Puntos (hechos / total)",
                          "Días (usados / estimados)", "Fin estimado"], rows, filas, pie=pie)


def lam_recursos(proys, filas):
    gente: dict[str, dict] = {}
    for p in proys:
        for r in p.recursos:
            key = txt(r.get("iniciales")) or txt(r.get("nombre"))
            g = gente.setdefault(key, {"nombre": "", "rol": "", "pct": {}})
            g["nombre"] = g["nombre"] or txt(r.get("nombre")) or key
            g["rol"] = g["rol"] or txt(r.get("rol"))
            g["pct"][p.orden] = to_num(r.get("dedicacion_proyecto_pct"))

    rows, alertas = [], []
    for key, g in gente.items():
        total = sum(g["pct"].values())
        fila = [g["nombre"], pend(g["rol"], "")]
        fila += [f"{num(g['pct'][p.orden])}%" if g["pct"].get(p.orden)
                 else "" for p in proys]
        fila.append(f"{num(total)}%" if total else "")
        rows.append(fila)
        if total > 100:
            alertas.append(f"{g['nombre']} sobreasignado ({num(total)}%)")
        en = [p.nombre for p in proys if g["pct"].get(p.orden)]
        if len(en) > 1:
            alertas.append(f"{g['nombre']} compartido entre {lista_es(en)}")

    multi = len(proys) > 1
    for p in proys:
        alertas += [f"{p.nombre}: {a}" if multi else a for a in p.alertas]

    eq_p = [sum(g["pct"].get(p.orden, 0)
                for g in gente.values()) / 100 for p in proys]
    pie = [["**Total (personas equivalentes)**", ""] +
           [f"**{x:.1f}**" for x in eq_p] + [f"**{sum(eq_p):.1f}**"]]
    post = ("**Alertas:**\n\n" +
            "\n".join(f"- {a}" for a in alertas)) if alertas else "**Alertas:** ninguna"
    return laminas_tabla("Recursos asignados", ["Recurso", "Rol"] + [p.nombre for p in proys] + ["Dedicación total"],
                         rows, filas, post=post, pie=pie)


def lam_dificultad(proys, filas):
    ref = ("| Puntos | Complejidad | Referencia |\n|---|---|---|\n"
           "| 1 – 3 | 🟢 Baja | Tarea conocida, sin dependencias |\n"
           "| 4 – 8 | 🟡 Media | Algo de incertidumbre o dependencias |\n"
           "| 9 o más | 🔴 Alta | Incertidumbre técnica, varias áreas, alto riesgo |")
    tams = [p.tam_pts for p in proys]
    if tams and all(t == tams[0] for t in tams):
        ref += "\n\n*Equivalencia de tamaños: " + \
            ", ".join(f"{k} = {num(to_num(v))}" for k,
                      v in tams[0].items()) + " puntos.*"
    rows = []
    for p in proys:
        prom, nivel = p.dificultad()
        rows.append([enlace_proy(p), f"{num(p.hechos)} / {num(p.total)}", avance_str(p.hechos, p.total),
                     num(round(prom, 1)) if prom is not None else "n/a", nivel])
    h, t = sum(p.hechos for p in proys), sum(p.total for p in proys)
    pie = [["**Total portafolio**",
            f"**{num(h)} / {num(t)}**", f"**{avance_str(h, t)}**", "", ""]]
    return laminas_tabla("Dificultad del proyecto (puntos y avance)",
                         ["Proyecto", "Puntos (hechos / total)", "Avance",
                          "Dificultad promedio por entregable", "Nivel"],
                         rows, filas, pre=ref, pie=pie)


def desviacion_txt(p: Proyecto) -> str:
    if p.estado == "no_iniciado":
        return "⚪ Sin iniciar"
    if p.desv > UMBRAL_DESV_ROJO:
        return f"🔴 +{num(p.desv)} días"
    if p.desv > 0:
        return f"🟡 +{num(p.desv)} días"
    if p.desv < 0:
        return f"🟢 {num(p.desv)} días (adelanto)"
    return "🟢 En plan"


def lam_esfuerzo(proys, filas):
    rows = [[p.nombre, num(p.total), num(p.dias_est), num(p.dias_usados), num(p.dias_rest),
             f"{p.ppd:.2f}" if p.ppd is not None else "n/a", desviacion_txt(p)] for p in proys]
    pie = [["**Total**", f"**{num(sum(p.total for p in proys))}**", f"**{num(sum(p.dias_est for p in proys))}**",
            f"**{num(sum(p.dias_usados for p in proys))}**", f"**{num(sum(p.dias_rest for p in proys))}**", "", ""]]
    return laminas_tabla("Esfuerzo y días estimados",
                         ["Proyecto", "Puntos", "Días estimados", "Días usados", "Días restantes",
                          "Puntos por día (real)", "Desviación"], rows, filas, pie=pie)


def lam_capacidad(proys):
    demanda = sum(p.dias_rest for p in proys)
    cap = sum(p.cap_dias or 0 for p in proys)
    llena = any(p.cap_dias is not None for p in proys)
    brecha = cap - demanda
    tabla_md = tabla(["", "Días"], [
        ["Días restantes estimados del portafolio", num(demanda)],
        ["Capacidad disponible (personas equivalentes × días hábiles hasta el fin estimado)", num(
            cap) if llena else PEND],
        ["**Brecha**", f"{round(brecha, 1):+g} días" if llena else PEND]])
    multi = len(proys) > 1
    dadas = [
        f"{p.nombre}: {p.cap_conclusion}" if multi else p.cap_conclusion for p in proys if p.cap_conclusion]
    if dadas:
        concl = " · ".join(dadas)
    elif not llena:
        concl = PEND
    else:
        falta = [
            p.nombre for p in proys if p.cap_dias is not None and p.cap_dias - p.dias_rest < 0]
        concl = f"falta capacidad en {lista_es(falta)}" if falta else "la capacidad alcanza"
    return f"## Capacidad vs. demanda\n\n{tabla_md}\n\n**Conclusión:** {concl}"


def lam_riesgos(riesgos, filas):
    rows = []
    for it in riesgos:
        r = it["r"]
        rows.append([it["id"], enlace_proy(it["p"]), txt(r.get("riesgo")),
                     PROB_TXT.get(it["prob"], PEND), IMP_TXT.get(
                         it["imp"], PEND), emoji_nivel(it["score"]),
                     pend(r.get("mitigacion")), pend(r.get("responsable"))])
    return laminas_tabla("Riesgos principales del portafolio",
                         ["#", "Proyecto", "Riesgo", "Probabilidad",
                             "Impacto", "Nivel", "Mitigación", "Responsable"],
                         rows, filas)


def lam_mapa(riesgos):
    celdas: dict[tuple, list] = {}
    for it in riesgos:
        if it["prob"] and it["imp"]:
            celdas.setdefault((it["prob"], it["imp"]), []).append(it["id"])
    rows = [[f"**{PROB_TXT[p]}**"] +
            [", ".join(celdas.get((p, i), [])) for i in (1, 2, 3)] for p in (3, 2, 1)]
    atencion = [it["id"] for it in riesgos if it["score"]
                is not None and it["score"] >= UMBRAL_ATENCION]
    sin_nivel = [it["id"] for it in riesgos if it["score"] is None]
    post = f"**Riesgos que requieren atención inmediata:** {', '.join(atencion) if atencion else 'ninguno'}"
    if sin_nivel:
        post += f"\n\n*Sin probabilidad/impacto definidos (no aparecen en el mapa): {', '.join(sin_nivel)}*"
    return (f"## Mapa de riesgos\n\n"
            f"{tabla(['Probabilidad \\ Impacto', 'Bajo', 'Medio', 'Alto'], rows)}\n\n{post}")


def lam_stoppers(stoppers, proys, stop_map, filas):
    rows = []
    for it in stoppers:
        s = it["s"]
        det = ": ".join(x for x in (txt(s.get("hito")), txt(s.get("wb"))) if x)
        rows.append([it["id"], enlace_proy(it["p"]), pend(s.get("stopper")), pend(det), pend(s.get("desde")),
                     pend(s.get("impacto_si_no_se_resuelve")), pend(
                         s.get("quien_lo_destraba")),
                     pend(s.get("fecha_limite"))])
    if not stoppers:
        post = "**Stopper crítico:** ninguno registrado"
    else:
        multi = len(proys) > 1
        lineas = []
        for p in proys:
            sid0, cons = p.stopper_critico()
            if not (sid0 or cons):
                continue
            sid = stop_map.get((p.orden, sid0), sid0 or "—")
            lineas.append(
                f"{p.nombre}: {sid} — {pend(cons)}" if multi else f"{sid} — {pend(cons)}")
        if not lineas:
            post = f"**Stopper crítico:** {PEND}"
        elif len(lineas) == 1:
            post = f"**Stopper crítico:** {lineas[0]}"
        else:
            post = "**Stoppers críticos:**\n\n" + \
                "\n".join(f"- {l}" for l in lineas)
    return laminas_tabla("Stoppers (bloqueos que detienen el avance)",
                         ["#", "Proyecto", "Stopper", "Qué detiene", "Desde", "Impacto si no se resuelve",
                          "Quién lo destraba", "Fecha límite"], rows, filas, post=post)


def opciones_txt(op) -> str:
    items = op if isinstance(op, list) else ([op] if op else [])
    limpias = [txt(o) for o in items if txt(
        o) and not _re_opcion_vacia(txt(o))]
    return " ".join(limpias)


def _re_opcion_vacia(s: str) -> bool:
    return len(s) <= 3 and s[:1].isalpha() and s[1:2] == ")"


def lam_decisiones(decisiones, filas):
    rows = []
    for it in decisiones:
        d = it["d"]
        rows.append([it["id"], enlace_proy(it["p"]), txt(d.get("decision")), pend(opciones_txt(d.get("opciones"))),
                     pend(d.get("recomendacion")), pend(
                         d.get("decide")), pend(d.get("fecha_limite")),
                     pend(d.get("si_no_se_decide"))])
    return laminas_tabla("Decisiones clave requeridas",
                         ["#", "Proyecto", "Decisión", "Opciones", "Recomendación", "Decide", "Fecha límite",
                          "Si no se decide"], rows, filas)


def lam_destraban(stoppers, decisiones, proys, filas):
    resp = {it["id"]: pend(it["d"].get("responsable")) for it in decisiones}
    rows = [[it["id"], it["dec"], resp.get(
        it["dec"], PEND)] for it in stoppers if it["dec"]]
    dadas = [txt(p.ge.get("lo_que_pedimos_hoy")) for p in proys]
    multi = len(proys) > 1
    textos = [f"{p.nombre}: {t}" if multi else t for p,
              t in zip(proys, dadas) if t]
    if textos:
        pedimos = " · ".join(textos)
    elif decisiones:
        pedimos = "aprobación de " + lista_es([it["id"] for it in decisiones])
    else:
        pedimos = PEND
    return laminas_tabla("Decisiones que destraban stoppers",
                         ["Stopper", "Decisión que lo resuelve",
                             "Responsable"], rows, filas,
                         post=f"**Lo que pedimos hoy:** {pedimos}")


def lam_proximos(proys):
    multi = len(proys) > 1
    lineas = []
    for p in proys:
        for s in p.pasos:
            pre = f"**{p.nombre}:** " if multi else ""
            lineas.append(
                f"{pre}{txt(s.get('accion'))} — {pend(s.get('responsable'))} — {pend(s.get('fecha'))}")
    cuerpo = "\n".join(f"{n}. {l}" for n, l in enumerate(
        lineas, 1)) or f"1. {PEND}"
    return f"## Próximos pasos del portafolio\n\n{cuerpo}"


# ----------------------------------------------------------------------------
# Láminas de la Parte 2 (detalle por proyecto)
# ----------------------------------------------------------------------------
def lam_divisor2(proys):
    proyectos = " · ".join(
        f"{EMOJI_ESTADO[p.estado]} {enlace_proy(p)}" for p in proys)
    return ("<!-- _class: separador -->\n"
            "## Parte 2\n\n"
            "Detalle por proyecto\n\n"
            f"{proyectos}\n\n"
            f"{enlace('↑ Índice', 'INDICE')}")


def lam_sep_proyecto(p: Proyecto, ant, sig):
    """Lámina 'separador' de cada proyecto, con atajos de navegación."""
    nav = [enlace("↑ Índice", "INDICE")]
    if ant:
        nav.append(enlace("← Anterior", clave_proy(ant)))
    if sig:
        nav.append(enlace("Siguiente →", clave_proy(sig)))
    partes = ["<!-- _class: separador -->", f"## {p.nombre}",
              f"{EMOJI_ESTADO[p.estado]} {ETIQ_ESTADO[p.estado]}",
              avance_str(p.hechos, p.total)]
    if p.fin:
        partes.append(f"Fin estimado: {p.fin}")
    partes.append(" · ".join(nav))
    return partes[0] + "\n" + "\n\n".join(partes[1:])


def lam_resumen(p: Proyecto):
    return (f"## {p.nombre}: resumen\n\n"
            f"- **Objetivo:** {pend(p.objetivo)}\n"
            f"- **Estado:** {EMOJI_ESTADO[p.estado]} {ETIQ_ESTADO[p.estado]}\n"
            f"- **Avance:** {avance_str(p.hechos, p.total)}\n"
            f"- **Puntos:** {num(p.hechos)} / {num(p.total)} · **Días:** {num(p.dias_usados)} / {num(p.dias_est)}\n"
            f"- **Recursos asignados:** {p.recursos_txt()}\n"
            f"- **Mensaje clave:** {pend(p.mensaje)}")


def lam_alcance(p: Proyecto, filas):
    rows = [[h.nombre, pend(h.descripcion), pend(h.fecha)] for h in p.hitos]
    return laminas_tabla(f"{p.nombre}: alcance", ["Entregable", "Descripción", "Fecha comprometida"], rows, filas)


def lam_supuestos(p: Proyecto):
    sup = [[txt(s.get("id")) or f"A{i}", txt(s.get("supuesto")), pend(s.get("si_no_se_cumple"))]
           for i, s in enumerate(p.supuestos, 1)]
    defs = [[txt(d.get("termino")), pend(d.get("definicion"))]
            for d in p.definiciones]
    fuera = "\n".join(f"- {f}" for f in p.fuera) or f"- {PEND}"
    return (f"## {p.nombre}: supuestos y fuera de alcance\n\n"
            f"### Supuestos\n\n{tabla(['#', 'Supuesto', 'Qué pasa si no se cumple'], sup)}\n\n"
            f"### Definiciones\n\n{tabla(['Término', 'Definición'], defs)}\n\n"
            f"### Fuera de alcance\n\n{fuera}")


def lam_podemos(p: Proyecto):
    si = []
    for d in p.podemos:
        h = txt(d.get("hito"))
        si.append([f"{txt(d.get('capacidad'))} ({h})" if h else txt(
            d.get("capacidad")), pend(d.get("condicion"))])
    no = []
    for d in p.no_podemos:
        h = txt(d.get("hito"))
        no.append([f"{txt(d.get('funcionalidad'))} ({h})" if h else txt(d.get("funcionalidad")),
                   pend(d.get("motivo")), pend(d.get("alternativa"))])
    return (f"## {p.nombre}: qué podemos hacer y qué no podemos hacer\n\n"
            f"### Podemos hacer\n\n{tabla(['Qué podemos hacer', 'Condición o supuesto'], si)}\n\n"
            f"### No podemos hacer\n\n{tabla(['Qué no podemos hacer', 'Motivo', 'Alternativa'], no)}")


def lam_esta(p: Proyecto, filas):
    cols = {"terminado": [], "en_curso": [], "pendiente": []}
    marca_pausa = False
    for h in p.hitos:
        cat = h.categoria
        etiqueta = h.nombre
        if cat == "en_curso":
            etiqueta += f" ({h.pct:.0f}%)"
        if cat == "pendiente" and any(t.estado == "pausado" for t in h.tareas):
            etiqueta += " ⏸️"
            marca_pausa = True
        cols[cat].append(etiqueta)
    rows = [list(r) for r in zip_longest(cols["terminado"],
                                         cols["en_curso"], cols["pendiente"], fillvalue="")]
    pre = (f"**Avance:** {avance_str(p.hechos, p.total)} · **Puntos:** {num(p.hechos)} / {num(p.total)} · "
           f"**Días:** {num(p.dias_usados)} / {num(p.dias_est)}")
    post = "*⏸️ = tiene tareas pausadas. Entre paréntesis, avance del hito.*" if marca_pausa else \
        "*Entre paréntesis, avance del hito.*"
    return laminas_tabla(f"{p.nombre}: qué está y qué no está",
                         ["✅ Está", "🔄 En curso", "❌ No está (pendiente)"], rows, filas, pre=pre, post=post)


def lam_carga(p: Proyecto, filas):
    """Carga por persona (adaptado de yml_a_md.py): estados y trabajo pendiente por asignado."""
    if not p.tareas:
        return []
    sin = "⚠ Sin asignar"
    carga: dict[str, dict] = {}
    for t in p.tareas:
        duenos = t.asignado or ([] if t.estado == "finalizado" else [sin])
        d_pend = DIAS.get(t.tam, 0) * (1 - t.avance)
        p_pend = (t.puntos or 0) * (1 - t.avance)
        for a in duenos:
            c = carga.setdefault(
                a, {"n": 0, "est": Counter(), "d": 0.0, "p": 0.0})
            c["n"] += 1
            c["est"][t.estado] += 1
            c["d"] += d_pend
            c["p"] += p_pend

    nombre = p.persona

    orden = sorted(carga.items(), key=lambda kv: (
        kv[0] != sin, -kv[1]["d"], kv[0]))
    estados = ("finalizado", "wip", "backlog", "pausado")
    rows = [[nombre(a), c["n"]] + [c["est"][e] or "" for e in estados] + [num(c["d"]), num(c["p"])]
            for a, c in orden]
    post = "*Los días de tareas compartidas se cuentan completos para cada asignado.*"
    personas = [(a, c) for a, c in orden if a != sin and c["d"] > 0]
    if personas:
        a, c = max(personas, key=lambda kv: kv[1]["d"])
        post = f"**Mayor carga pendiente:** {nombre(a)} con {num(c['d'])} días\n\n" + post
    return laminas_tabla(f"{p.nombre}: carga por persona",
                         ["Persona", "Tareas"] + [EMOJI_TAREA[e]
                                                  for e in estados] + ["Días pend.", "Pts pend."],
                         rows, filas, post=post)


def lam_detalle_tareas(p: Proyecto, filas):
    rows = []
    for t in p.tareas:
        rows.append([t.hito, t.wb, t.tam or PEND, ", ".join(t.asignado) or "—", t.incert or "—",
                     f"{EMOJI_TAREA.get(t.estado, '')} {t.estado}".strip(), f"{t.avance * 100:.0f}%"])
    return laminas_tabla(f"{p.nombre}: detalle de tareas",
                         ["Hito", "Tarea", "Tamaño", "Asignado", "Incertidumbre", "Estado", "Avance"], rows, filas)


# ----------------------------------------------------------------------------
# Principal
# ----------------------------------------------------------------------------
def descubrir(raiz: Path) -> list[Path]:
    carpetas = []
    if (raiz / ARCH_GEN).exists():
        carpetas.append(raiz)
    for d in sorted(raiz.iterdir()):
        if d.is_dir() and not d.name.startswith((".", "_")) and (d / ARCH_GEN).exists():
            carpetas.append(d)
    return carpetas


def validar(proys: list[Proyecto]) -> None:
    for p in proys:
        if p.sin_estimar:
            aviso(
                f"[{p.nombre}] {p.sin_estimar} tarea(s) sin tamaño: no suman puntos.")
        if p.sin_asignar:
            aviso(
                f"[{p.nombre}] {p.sin_asignar} tarea(s) abierta(s) sin responsable.")
        ini = {txt(r.get("iniciales")) for r in p.recursos}
        if ini:
            faltan = sorted(
                {a for t in p.tareas for a in t.asignado if a not in ini})
            if faltan:
                aviso(
                    f"[{p.nombre}] iniciales en tareas que no están en {ARCH_EQ}: {', '.join(faltan)}")
        for t in p.tareas:
            if t.estado == "finalizado" and t.avance < 1:
                aviso(
                    f"[{p.nombre}] tarea finalizada con avance {t.avance:.0%}: {t.wb}")
            elif t.estado in ("backlog", "pausado") and t.avance > 0:
                aviso(
                    f"[{p.nombre}] tarea en {t.estado} con avance {t.avance:.0%}: {t.wb}")
            elif t.estado == "wip" and t.avance in (0, 1):
                aviso(
                    f"[{p.nombre}] tarea en curso con avance {t.avance:.0%}: {t.wb}")
        sin_fecha = sum(1 for h in p.hitos if not h.fecha_d)
        if sin_fecha:
            aviso(
                f"[{p.nombre}] {sin_fecha} hito(s) sin fecha_comprometida válida: afecta fin estimado, desviación y capacidad.")
        if p.estado_auto:
            print(
                f"ℹ  [{p.nombre}] estado derivado automáticamente: {ETIQ_ESTADO[p.estado]}")
    nombres = [p.nombre for p in proys]
    for n in {x for x in nombres if nombres.count(x) > 1}:
        aviso(f"Nombre de proyecto repetido: '{n}'.")


def construir(raiz: Path, detalle: bool, filas: int) -> str:
    carpetas = descubrir(raiz)
    if not carpetas:
        sys.exit(f"No encontré carpetas con {ARCH_GEN} en {raiz}")
    # Solo datos generales (portada, cierre y calendario); todo lo demás se calcula desde los proyectos.
    meta_raw = cargar(raiz / ARCH_PORT)
    meta = {k: txt(v) for k, v in meta_raw.items()
            if k != "feriados" and txt(v)}
    if not meta.get("fecha_reporte"):
        meta["fecha_reporte"] = fmt_fecha(date.today())
    if not meta.get("fecha_corte"):
        meta["fecha_corte"] = meta["fecha_reporte"]
    corte = parse_fecha(meta["fecha_corte"])
    if corte is None:
        aviso(
            f"fecha_corte '{meta['fecha_corte']}' no es dd/mm/aaaa: no se calculan desviación ni capacidad.")
    feriados = {d for d in (parse_fecha(x)
                            for x in (meta_raw.get("feriados") or [])) if d}

    proys = sorted((Proyecto(c, corte, feriados)
                   for c in carpetas), key=lambda p: (p.prioridad, p.carpeta.name))
    for i, p in enumerate(proys):
        p.orden = i
    validar(proys)

    riesgos, stoppers, decisiones, stop_map, _ = consolidar(proys)

    laminas: list[str] = []
    destinos: dict[str, int] = {}

    def add(items, clave: str | None = None) -> None:
        if clave:
            # número de lámina (1-based) = #N del HTML
            destinos[clave] = len(laminas) + 1
        laminas.extend([items] if isinstance(items, str) else items)

    add(lam_portada(meta, proys))
    add(lam_indice(proys, filas), "INDICE")
    add(lam_divisor1(), "P1")
    add(lam_portafolio(proys, filas))
    add(lam_recursos(proys, filas))
    add(lam_dificultad(proys, filas))
    add(lam_esfuerzo(proys, filas))
    add(lam_capacidad(proys))
    add(lam_riesgos(riesgos, filas))
    add(lam_mapa(riesgos))
    add(lam_stoppers(stoppers, proys, stop_map, filas))
    add(lam_decisiones(decisiones, filas))
    add(lam_destraban(stoppers, decisiones, proys, filas))
    add(lam_proximos(proys))
    add(lam_divisor2(proys), "P2")
    for i, p in enumerate(proys):
        ant = proys[i - 1] if i > 0 else None
        sig = proys[i + 1] if i + 1 < len(proys) else None
        add(lam_sep_proyecto(p, ant, sig), clave_proy(p))
        add(lam_resumen(p))
        add(lam_alcance(p, filas))
        add(lam_supuestos(p))
        add(lam_podemos(p))
        add(lam_esta(p, filas))
        add(lam_carga(p, filas))
        if detalle:
            add(lam_detalle_tareas(p, filas))
    add(
        f"<!-- _class: gracias -->\n## Gracias\n### Preguntas\n\n{pend(meta.get('contacto'), '[Contacto]')}")

    pie = (meta.get("pie_de_pagina")
           or "PTI | Seguimiento del portafolio de proyectos").replace('"', "'")
    cabecera = (f'---\nmarp: true\ntheme: elige-idiem\nfooter: "{pie}"\n'
                'paginate: true\n---\n\n')
    print(f"✔  {len(proys)} proyecto(s), {len(laminas)} láminas.")
    md = cabecera + "\n\n---\n\n".join(laminas) + "\n"
    return resolver_destinos(md, destinos)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Genera el .md Marp de avance de portafolio desde carpetas de proyecto.")
    ap.add_argument("raiz", type=Path,
                    help="Carpeta que contiene una subcarpeta por proyecto")
    ap.add_argument("-o", "--salida", type=Path, default=Path("portafolio.md"))
    ap.add_argument("--detalle-tareas", action="store_true",
                    help="Agrega por proyecto una lámina con el detalle de tareas de 03_milestones.yml")
    ap.add_argument("--filas", type=int, default=10,
                    help="Máx. de filas por lámina antes de partir la tabla (def. 10)")
    a = ap.parse_args()
    if not a.raiz.is_dir():
        sys.exit(f"No existe la carpeta {a.raiz}")
    a.salida.write_text(construir(a.raiz, a.detalle_tareas,
                        max(1, a.filas)), encoding="utf-8")
    print(f"✔  Escrito {a.salida}")


if __name__ == "__main__":
    main()
