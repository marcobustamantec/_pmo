#!/usr/bin/env python3
"""Convierte el YAML de milestones a un Markdown con tablas y una proyección de plazos.
 
Uso:
    python yml_a_md.py 03_milestones.yml                  # genera 03_milestones.md
    python yml_a_md.py entrada.yml salida.md              # nombre de salida propio
    python yml_a_md.py entrada.yml --corte 27-11-2026     # fecha desde la que se proyecta
    python yml_a_md.py entrada.yml --gantt                # agrega un diagrama Gantt (Mermaid)
 
Proyección de plazos (sección "Proyección de plazos"):
  * Parte desde la fecha de corte: --corte, o fecha_corte / fecha_reporte de 00_portafolio.yml
    (se busca en la carpeta del YAML y en la anterior), o la fecha de hoy.
  * Cada persona trabaja sus tareas pendientes en secuencia (primero las "wip", luego el orden del
    archivo). Una tarea con varios asignados empieza cuando todos están libres.
  * Dedicación: se toma de 02_equipo.yml (junto al YAML) si existe; sin dato se asume 100 %.
    Una tarea de 10 días con 50 % de dedicación dura 20 días hábiles.
  * Días hábiles: lunes a viernes, descontando los feriados de 00_portafolio.yml (si hay).
  * Se compara el fin proyectado de cada hito con su fecha_comprometida (dd/mm/aaaa).
  * Las tareas sin tamaño no se pueden proyectar y se avisan; las sin responsable se asumen
    disponibles desde el inicio (fecha optimista).
"""
import argparse
import math
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml  # pip install pyyaml

ICONOS = {"finalizado": "✅", "wip": "🔄", "backlog": "⬜", "pausado": "⏸️"}
INCERT = {"baja": "🟢 baja", "media": "🟡 media", "alta": "🔴 alta"}

# Equivalencias por tamaño (editar aquí si cambian)
DIAS = {"XS": 1, "S": 5, "M": 15, "L": 35, "XL": 80, "XXL": 100}
PUNTOS = {"XS": 1, "S": 3, "M": 8, "L": 21, "XL": 55, "XXL": 124}

HOLGURA_MINIMA = 5  # días hábiles de holgura bajo los cuales el hito se marca 🟡


def esc(texto):
    return str(texto).replace("|", "\\|").replace("\n", "<br>")


def detalle_html(detalle):
    if not detalle:
        return ""
    lineas = [l.strip().lstrip("-").strip()
              for l in str(detalle).splitlines() if l.strip()]
    return "<br>".join("• " + esc(l) for l in lineas)


def fmt(n):
    """Número sin decimales innecesarios."""
    return f"{n:.1f}".rstrip("0").rstrip(".")


def avance(t):
    """Avance de la tarea (0 a 1). Si falta: 1 en finalizado, 0 en el resto."""
    a = t.get("avance")
    if a is None:
        return 1.0 if t.get("estado") == "finalizado" else 0.0
    return max(0.0, min(1.0, float(a)))


def metricas(tareas):
    """Totales de días/puntos y lo ya hecho / pendiente."""
    d_tot = sum(DIAS.get(t.get("tamaño"), 0) for t in tareas)
    p_tot = sum(PUNTOS.get(t.get("tamaño"), 0) for t in tareas)
    d_hecho = sum(DIAS.get(t.get("tamaño"), 0) * avance(t) for t in tareas)
    p_hecho = sum(PUNTOS.get(t.get("tamaño"), 0) * avance(t) for t in tareas)
    return {
        "d_tot": d_tot, "d_hecho": d_hecho, "d_pend": d_tot - d_hecho,
        "p_tot": p_tot, "p_hecho": p_hecho, "p_pend": p_tot - p_hecho,
        "av_dias": d_hecho / d_tot if d_tot else 0,
        "av_pts": p_hecho / p_tot if p_tot else 0,
        "av_simple": sum(avance(t) for t in tareas) / len(tareas) if tareas else 0,
    }


# ----------------------------------------------------------------------------
# Fechas y planificación
# ----------------------------------------------------------------------------
def parse_fecha(x):
    """dd/mm/aaaa, dd-mm-aaaa o aaaa-mm-dd (o fecha ya leída por YAML). None si no se puede."""
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    t = str(x or "").strip()
    for f in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(t, f).date()
        except ValueError:
            pass
    return None


def f_fecha(d):
    return d.strftime("%d/%m/%Y") if d else "—"


def es_habil(d, feriados):
    return d.weekday() < 5 and d not in feriados


def siguiente_habil(d, feriados):
    """d si es hábil; si no, el próximo día hábil."""
    while not es_habil(d, feriados):
        d += timedelta(days=1)
    return d


def sumar_habiles(d, n, feriados):
    """Día hábil que queda n días hábiles después de d (d debe ser hábil)."""
    while n > 0:
        d += timedelta(days=1)
        if es_habil(d, feriados):
            n -= 1
    return d


def dias_habiles(desde, hasta, feriados):
    """Días hábiles en el intervalo (desde, hasta]. 0 si hasta <= desde."""
    n, d = 0, desde
    while d < hasta:
        d += timedelta(days=1)
        if es_habil(d, feriados):
            n += 1
    return n


def leer_yaml(ruta):
    if ruta.exists():
        try:
            data = yaml.safe_load(ruta.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            print(f"⚠ YAML inválido en {ruta}: {e}")
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def contexto(entrada, corte_cli):
    """(corte, feriados, dedicacion{iniciales: 0-1}, origen del corte)."""
    carpeta = entrada.resolve().parent
    port = {}
    for d in (carpeta, carpeta.parent):
        if (d / "00_portafolio.yml").exists():
            port = leer_yaml(d / "00_portafolio.yml")
            break
    feriados = {f for f in (parse_fecha(x)
                            for x in (port.get("feriados") or [])) if f}

    corte, origen = None, ""
    if corte_cli:
        corte, origen = parse_fecha(corte_cli), "--corte"
        if corte is None:
            sys.exit(
                f"--corte '{corte_cli}' no es una fecha válida (dd/mm/aaaa).")
    else:
        for k in ("fecha_corte", "fecha_reporte"):
            if parse_fecha(port.get(k)):
                corte, origen = parse_fecha(
                    port[k]), f"00_portafolio.yml ({k})"
                break
    if corte is None:
        corte, origen = date.today(), "hoy"

    dedic = {}
    for r in leer_yaml(carpeta / "02_equipo.yml").get("recursos") or []:
        if isinstance(r, dict) and r.get("iniciales"):
            try:
                pct = float(r.get("dedicacion_proyecto_pct") or 0)
            except (TypeError, ValueError):
                pct = 0
            if pct > 0:
                dedic[str(r["iniciales"]).strip()] = min(pct, 100) / 100
    return corte, feriados, dedic, origen


def planificar(hitos, corte, feriados, dedic):
    """Proyecta inicio y fin de cada tarea pendiente. Devuelve (tareas pendientes, libre por persona)."""
    t0 = siguiente_habil(corte + timedelta(days=1), feriados)
    regs = []
    for h in hitos:
        for t in h.get("tareas", []):
            dias = DIAS.get(t.get("tamaño"), 0)
            pend = dias * (1 - avance(t))
            if t.get("estado") == "finalizado" or (dias and pend <= 0):
                continue
            regs.append({"hito": h["hito"], "t": t, "dias": dias, "pend": pend,
                         "asig": [str(a) for a in (t.get("asignado") or [])],
                         "ini": None, "fin": None})
    libre = {}
    # primero lo que ya está en curso, luego el orden del archivo
    for r in sorted(regs, key=lambda r: r["t"].get("estado") != "wip"):
        if not r["dias"]:
            continue  # sin tamaño: no se puede proyectar
        f = min((dedic.get(p, 1.0) for p in r["asig"]), default=1.0)
        dur = max(1, math.ceil(r["pend"] / f - 1e-9))
        ini = siguiente_habil(max([libre.get(p, t0)
                              for p in r["asig"]] + [t0]), feriados)
        fin = sumar_habiles(ini, dur - 1, feriados)
        for p in r["asig"]:
            libre[p] = siguiente_habil(fin + timedelta(days=1), feriados)
        r["ini"], r["fin"], r["dur"] = ini, fin, dur
    return regs, libre


def notas_tarea(r):
    n = []
    est = r["t"].get("estado")
    if est == "wip":
        n.append("🔄 en curso")
    if est == "pausado":
        n.append("⏸️ pausada: depende de destrabarla")
    if not r["dias"]:
        n.append("⚠ sin estimar")
    if not r["asig"]:
        n.append("sin responsable (fecha optimista)")
    return ", ".join(n)


def resultado_hito(h, pend_regs, comp, feriados):
    """(fin proyectado, texto de resultado) de un hito."""
    if not pend_regs:
        return None, "✅ terminado"
    fines = [r["fin"] for r in pend_regs if r["fin"]]
    if not fines:
        return None, "⚪ sin estimar"
    fin = max(fines)
    if comp is None:
        return fin, "⚪ sin fecha comprometida"
    if fin > comp:
        return fin, f"🔴 atraso de {dias_habiles(comp, fin, feriados)} d háb."
    hol = dias_habiles(fin, comp, feriados)
    return fin, f"{'🟡' if hol < HOLGURA_MINIMA else '🟢'} holgura de {hol} d háb."


def seccion_plazos(hitos, corte, feriados, dedic, origen, gantt):
    regs, libre = planificar(hitos, corte, feriados, dedic)
    out = ["## Proyección de plazos\n"]
    sup = (f"_Corte: **{f_fecha(corte)}** ({origen}). Cada persona trabaja sus tareas pendientes en secuencia; "
           f"dedicación {'de 02_equipo.yml (100 % si falta)' if dedic else '100 % (no hay 02_equipo.yml con dedicación)'}. "
           f"Días hábiles lun–vie{' sin feriados' if not feriados else f', sin {len(feriados)} feriado(s)'}._\n")
    out.append(sup)

    # --- por hito ---
    out.append("### Plazo por hito\n")
    out.append(
        "| Hito | Días pend. | Fin proyectado | Compromiso | Resultado | Notas |")
    out.append("|---|--:|:-:|:-:|---|---|")
    fines, comps = [], []
    for h in hitos:
        pr = [r for r in regs if r["hito"] == h["hito"]]
        comp = parse_fecha(h.get("fecha_comprometida"))
        fin, res = resultado_hito(h, pr, comp, feriados)
        if fin:
            fines.append(fin)
        if comp:
            comps.append(comp)
        sin_est = sum(1 for r in pr if not r["dias"])
        sin_resp = sum(1 for r in pr if not r["asig"])
        paus = sum(1 for r in pr if r["t"].get("estado") == "pausado")
        notas = ", ".join(x for x in (
            f"{sin_est} sin estimar" if sin_est else "",
            f"{sin_resp} sin responsable" if sin_resp else "",
            f"{paus} pausada(s)" if paus else "") if x)
        out.append(f"| {esc(h['hito'])} | {fmt(sum(r['pend'] for r in pr))} | {f_fecha(fin) if fin else '—'} | "
                   f"{f_fecha(comp) if comp else '—'} | {res} | {notas} |")
    out.append("")
    if fines:
        linea = f"**Fin proyectado del proyecto: {f_fecha(max(fines))}**"
        if comps:
            ult = max(comps)
            d = dias_habiles(ult, max(fines), feriados)
            linea += (f" (último compromiso: {f_fecha(ult)}; atraso de {d} d háb.)" if max(fines) > ult
                      else f" (último compromiso: {f_fecha(ult)}; holgura de {dias_habiles(max(fines), ult, feriados)} d háb.)")
        out.append(linea + "\n")
    sin_est_tot = sum(1 for r in regs if not r["dias"])
    if sin_est_tot:
        out.append(f"> ⚠ {sin_est_tot} tarea(s) sin tamaño no entran en la proyección: "
                   "los plazos reales serán mayores.\n")

    # --- por persona ---
    if libre:
        out.append("### Cola de trabajo por persona\n")
        out.append("_Quien queda libre más tarde marca el ritmo del proyecto. "
                   "Los días de tareas compartidas se cuentan completos para cada asignado._\n")
        out.append("| Persona | Dedicación | Días pendientes | Libre desde |")
        out.append("|---|--:|--:|:-:|")
        carga = Counter()
        for r in regs:
            for p in r["asig"]:
                carga[p] += r["pend"]
        for p, d in sorted(libre.items(), key=lambda x: -x[1].toordinal()):
            out.append(
                f"| {p} | {dedic.get(p, 1.0):.0%} | {fmt(carga[p])} | {f_fecha(d)} |")
        out.append("")

    # --- por tarea ---
    out.append("### Cronograma por tarea (solo pendientes)\n")
    out.append("| Hito | Tarea | Asignado | Días pend. | Inicio | Fin | Notas |")
    out.append("|---|---|---|--:|:-:|:-:|---|")
    for r in regs:
        out.append(f"| {esc(r['hito'])} | {esc(r['t'].get('wb', ''))} | {', '.join(r['asig']) or '—'} | "
                   f"{fmt(r['pend']) if r['dias'] else '?'} | {f_fecha(r['ini'])} | {f_fecha(r['fin'])} | {notas_tarea(r)} |")
    out.append("")

    if gantt:
        out.append("### Gantt\n")
        out.append(
            "```mermaid\ngantt\n    dateFormat YYYY-MM-DD\n    axisFormat %d/%m\n    excludes weekends")
        n = 0
        for h in hitos:
            filas = [r for r in regs if r["hito"] == h["hito"] and r["ini"]]
            if not filas:
                continue
            out.append(f"    section {re.sub(r'[:;#,]', ' ', h['hito'])[:40]}")
            for r in filas:
                n += 1
                nombre = re.sub(r"[:;#,]", " ", str(r["t"].get("wb", "")))[:45]
                est = r["t"].get("estado")
                marca = "active, " if est == "wip" else (
                    "crit, " if est == "pausado" else "")
                out.append(
                    f"    {nombre} :{marca}t{n}, {r['ini']:%Y-%m-%d}, {(r['fin'] + timedelta(days=1)):%Y-%m-%d}")
        out.append("```\n")
    return out


def main():
    ap = argparse.ArgumentParser(
        description="Convierte el YAML de milestones a Markdown con proyección de plazos.")
    ap.add_argument("entrada", type=Path)
    ap.add_argument("salida", type=Path, nargs="?")
    ap.add_argument(
        "--corte", help="fecha desde la que se proyecta (dd/mm/aaaa)")
    ap.add_argument("--gantt", action="store_true",
                    help="agrega un diagrama Gantt (Mermaid)")
    a = ap.parse_args()
    entrada = a.entrada
    salida = a.salida or entrada.with_suffix(".md")

    data = yaml.safe_load(entrada.read_text(encoding="utf-8"))
    proy = data["proyecto"]
    hitos = proy["entregas"]
    todas = [t for h in hitos for t in h.get("tareas", [])]

    # Aviso si hay tamaños sin equivalencia o sin tamaño
    desconocidos = {t.get("tamaño")
                    for t in todas if t.get("tamaño")} - set(DIAS)
    if desconocidos:
        print(f"⚠ Tamaños sin equivalencia: {desconocidos}")
    sin_tam = sum(1 for t in todas if not t.get("tamaño"))
    if sin_tam:
        print(f"⚠ {sin_tam} tarea(s) sin tamaño: no suman días ni puntos.")

    out = [f"# {proy['nombre']}",
           f"\n**Prioridad:** {proy.get('prioridad', '-')}\n"]

    # ---- Resumen general ----
    m = metricas(todas)
    cuenta = Counter(t.get("estado") for t in todas)
    out.append("## Resumen general\n")
    out.append(f"- Total de tareas: **{len(todas)}**")
    for est, n in cuenta.items():
        out.append(f"- {ICONOS.get(est, '•')} {est}: {n}")
    out.append(
        f"- Esfuerzo total: **{fmt(m['d_tot'])} días** / **{m['p_tot']} puntos**")
    out.append(
        f"- Hecho: {fmt(m['d_hecho'])} días ({m['av_dias']:.0%}) · Pendiente: **{fmt(m['d_pend'])} días**")
    out.append("")

    # ---- Resumen por hito ----
    out.append("## Resumen por hito\n")
    out.append("| Hito | Tareas | ✅ | 🔄 | ⬜ | ⏸️ | Días total | Días pend. | Pts total | Pts pend. | Avance (días) | Avance (pts) |")
    out.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for h in hitos:
        ts = h.get("tareas", [])
        c = Counter(t.get("estado") for t in ts)
        x = metricas(ts)
        out.append(
            f"| {esc(h['hito'])} | {len(ts)} | {c['finalizado']} | {c['wip']} | {c['backlog']} | {c['pausado']} | "
            f"{fmt(x['d_tot'])} | {fmt(x['d_pend'])} | {x['p_tot']} | {fmt(x['p_pend'])} | "
            f"{x['av_dias']:.0%} | {x['av_pts']:.0%} |"
        )
    out.append(
        f"| **TOTAL** | **{len(todas)}** | **{cuenta['finalizado']}** | **{cuenta['wip']}** | **{cuenta['backlog']}** | "
        f"**{cuenta['pausado']}** | **{fmt(m['d_tot'])}** | **{fmt(m['d_pend'])}** | **{m['p_tot']}** | "
        f"**{fmt(m['p_pend'])}** | **{m['av_dias']:.0%}** | **{m['av_pts']:.0%}** |"
    )
    out.append("")

    # ---- Proyección de plazos ----
    corte, feriados, dedic, origen = contexto(entrada, a.corte)
    out += seccion_plazos(hitos, corte, feriados, dedic, origen, a.gantt)

    # ---- Detalle por hito ----
    out.append("## Detalle por hito\n")
    for h in hitos:
        ts = h.get("tareas", [])
        x = metricas(ts)
        out.append(f"### {h['hito']}\n")
        if h.get("descripcion"):
            out.append(f"_{h['descripcion']}_\n")
        out.append(
            f"**{fmt(x['d_tot'])} días · {x['p_tot']} pts · avance {x['av_dias']:.0%}**\n")
        out.append(
            "| # | Tarea | Detalle | Tamaño | Días | Pts | Asignado | Incertidumbre | Estado | Avance |")
        out.append("|--:|---|---|:-:|--:|--:|---|:-:|---|--:|")
        for i, t in enumerate(ts, 1):
            est = t.get("estado", "")
            tam = t.get("tamaño") or ""
            out.append(
                f"| {i} | {esc(t.get('wb', ''))} | {detalle_html(t.get('detalle'))} | {tam or 'sin estimar'} | "
                f"{DIAS.get(tam, '?')} | {PUNTOS.get(tam, '?')} | {', '.join(t.get('asignado') or [])} | "
                f"{INCERT.get(t.get('incertidumbre'), t.get('incertidumbre', ''))} | "
                f"{ICONOS.get(est, '')} {est} | {avance(t):.0%} |"
            )
        out.append("")

    # ---- Carga por persona ----
    # Nota: si una tarea tiene 2+ asignados, sus días se cuentan completos para cada uno
    # (es "días de tarea en los que participa", no días-persona repartidos).
    carga = {}
    for t in todas:
        d_t = DIAS.get(t.get("tamaño"), 0)
        pend = d_t * (1 - avance(t))
        for p in t.get("asignado") or []:
            d = carga.setdefault(p, Counter())
            d["total"] += 1
            d[t.get("estado")] += 1
            d["dias"] += d_t
            d["pend"] += pend
    out.append("## Carga por persona\n")
    out.append(
        "_Los días de tareas compartidas se cuentan completos para cada asignado._\n")
    out.append(
        "| Persona | Tareas | ✅ | 🔄 | ⬜ | ⏸️ | Días tareas | Días pendientes |")
    out.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for p, d in sorted(carga.items(), key=lambda x: -x[1]["pend"]):
        out.append(
            f"| {p} | {d['total']} | {d['finalizado']} | {d['wip']} | {d['backlog']} | {d['pausado']} | "
            f"{fmt(d['dias'])} | {fmt(d['pend'])} |"
        )
    out.append("")

    salida.write_text("\n".join(out), encoding="utf-8")
    print(f"Listo: {salida}")


if __name__ == "__main__":
    main()
