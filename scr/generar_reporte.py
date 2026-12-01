#!/usr/bin/env python3
"""
generar_reporte.py — Genera el reporte de avance (Marp .md y, opcional, .pptx)
a partir de los YML del proyecto, usando ejemplo.md como plantilla.

Uso:
    python generar_reporte.py                       # busca YML y ejemplo.md en la carpeta actual
    python generar_reporte.py --dir ./proyecto      # carpeta con los YML
    python generar_reporte.py --salida reporte.md   # nombre del .md de salida
    python generar_reporte.py --pptx                # además convierte a .pptx con marp-cli
    python generar_reporte.py --fecha 30/11/2026    # fecha manual (por defecto, hoy)

Requisitos: Python 3.8+, PyYAML (pip install pyyaml).
Para --pptx: marp-cli (npm i -g @marp-team/marp-cli) o npx disponible.
"""

import argparse
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("Falta PyYAML: pip install pyyaml")

# ---------------------------------------------------------------------------
# Equivalencias tamaño → días / puntos
# ---------------------------------------------------------------------------
DIAS = {"XS": 1, "S": 5, "M": 15, "L": 35, "XL": 80, "XXL": 100}
PUNTOS = {"XS": 1, "S": 3, "M": 8, "L": 21, "XL": 55, "XXL": 124}
DEF_TAM = PUNTOS

# puntos mensuales por desarrollador (nota de la lámina)
PUNTOS_MENSUALES_DEV = 18

ESTADO_FINALIZADO = "finalizado"

# Cabecera por defecto si ejemplo.md no existe
PLANTILLA_DEFECTO = """---
marp: true
mermaid: true
theme: elige-idiem
paginate: true
footer: "GDD | Seguimiento de proyectos"
---

<!-- _class: portada -->

# [NOMBRE DEL PROYECTO]
## Reporte de avance | [FECHA DE HOY]

---

## Hitos

| [entregas:hito] |

**Nota**: Puntos mensuales por desarrollador: 18

---

<!-- _class: gracias -->
"""


# ---------------------------------------------------------------------------
# Carga y cálculo
# ---------------------------------------------------------------------------
def cargar_yml(ruta: Path) -> dict:
    if not ruta.exists():
        return {}
    with ruta.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def norm_tamano(valor):
    """Devuelve el tamaño normalizado (XS..XXL) o None si está vacío / es inválido."""
    if valor is None:
        return None
    t = str(valor).strip().upper()
    return t if t in PUNTOS else None


def parse_fecha(valor):
    """Acepta dd/mm/aaaa (texto) o date/datetime (PyYAML puede convertir ISO)."""
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    try:
        return datetime.strptime(str(valor).strip(), "%d/%m/%Y").date()
    except (ValueError, TypeError):
        return None


def fmt_fecha(valor) -> str:
    d = parse_fecha(valor)
    return d.strftime("%d/%m/%Y") if d else (str(valor) if valor else "—")


def esc(texto) -> str:
    """Escapa para celdas de tabla Markdown."""
    return str(texto or "").replace("|", "\\|").replace("\n", " ").strip()


def resumen_hito(hito: dict) -> dict:
    tareas = hito.get("tareas") or []
    cerradas = [t for t in tareas if str(
        t.get("estado", "")).lower() == ESTADO_FINALIZADO]
    pendientes = [t for t in tareas if str(
        t.get("estado", "")).lower() != ESTADO_FINALIZADO]

    puntos = dias = sin_estimar = 0
    for t in pendientes:
        tam = norm_tamano(t.get("tamaño", t.get("tamano")))
        if tam is None:
            sin_estimar += 1
            continue
        puntos += PUNTOS[tam]
        dias += DIAS[tam]

    return {
        "hito": hito.get("hito", ""),
        "descripcion": hito.get("descripcion", ""),
        "fecha": hito.get("fecha_comprometida", ""),
        "cerradas": len(cerradas),
        "pendientes": len(pendientes),
        "puntos": puntos,
        "dias": dias,
        "sin_estimar": sin_estimar,
    }


def calcular(milestones: dict) -> list:
    entregas = (milestones.get("proyecto") or {}).get("entregas") or []
    return [resumen_hito(h) for h in entregas]


# ---------------------------------------------------------------------------
# Generación del Markdown
# ---------------------------------------------------------------------------
def lamina_planificacion(resumenes: list) -> str:
    """Lámina 1: solo hito, descripción y fecha de entrega."""
    filas = [
        "## Hitos",
        "",
        "| Hito | Descripción | Entrega planificada |",
        "| ---- | ----------- | ------------------- |",
    ]
    for r in resumenes:
        filas.append(
            f"| {esc(r['hito'])} | {esc(r['descripcion'])} | {fmt_fecha(r['fecha'])} |")
    return "\n".join(filas) + "\n"


def lamina_avance(resumenes: list) -> str:
    """Lámina 2: hito + tareas cerradas/pendientes, puntos y días pendientes."""
    def tot(k): return sum(r[k] for r in resumenes)
    hay_sin_estimar = tot("sin_estimar") > 0
    filas = [
        "## Hitos: avance y pendientes",
        "",
        "| Hito | Tareas cerradas | Tareas pendientes | Puntos pendientes | Días pendientes | Entrega planificada |",
        "| ---- | --------------- | ----------------- | ----------------- | --------------- | ------------------- |",
    ]
    for r in resumenes:
        m = "*" if r["sin_estimar"] else ""
        filas.append(
            f"| {esc(r['hito'])} | {r['cerradas']} | {r['pendientes']} | {r['puntos']}{m} | {r['dias']}{m} "
            f"| {fmt_fecha(r['fecha'])} |"
        )
    m = "*" if hay_sin_estimar else ""
    filas.append(
        f"| **TOTAL** | **{tot('cerradas')}** | **{tot('pendientes')}** "
        f"| **{tot('puntos')}{m}** | **{tot('dias')}{m}** | |"
    )
    texto = "\n".join(filas) + "\n\n"
    n = tot("sin_estimar")
    if n:
        plural = "tarea sin estimar" if n == 1 else "tareas sin estimar"
        texto += f"\\* Excluye {n} {plural} (sin tamaño); los puntos y días son un mínimo.\n\n"
    texto += f"**Nota**: Puntos mensuales por desarrollador: {PUNTOS_MENSUALES_DEV}\n"
    return texto


def construir_md(plantilla: str, nombre: str, fecha_txt: str, resumenes: list) -> str:
    md = plantilla.replace("[NOMBRE DEL PROYECTO]", nombre).replace(
        "[FECHA DE HOY]", fecha_txt)

    marcador = md.find("[entregas:hito]")
    if marcador == -1:
        print(
            "Aviso: no se encontró '[entregas:hito]' en la plantilla.", file=sys.stderr)
        return md

    # La lámina de la plantilla va entre el "---" anterior y el siguiente al marcador
    ini = md.rfind("\n---\n", 0, marcador)
    fin = md.find("\n---\n", marcador)
    if ini == -1 or fin == -1:
        print("Aviso: no se pudo delimitar la lámina de hitos.", file=sys.stderr)
        return md

    laminas = (
        "\n---\n\n" + lamina_planificacion(resumenes)
        + "\n---\n\n" + lamina_avance(resumenes)
    )
    return md[:ini] + laminas + md[fin:]


# ---------------------------------------------------------------------------
# Conversión a PPTX (opcional)
# ---------------------------------------------------------------------------
def convertir_pptx(md_path: Path, tema: Path | None) -> None:
    if shutil.which("marp"):
        cmd = ["marp"]
    elif shutil.which("npx"):
        cmd = ["npx", "--yes", "@marp-team/marp-cli"]
    else:
        sys.exit("No se encontró marp-cli. Instala con: npm i -g @marp-team/marp-cli")

    cmd += [str(md_path), "--pptx", "--allow-local-files"]
    if tema and tema.exists():
        cmd += ["--theme", str(tema)]
    print("Ejecutando:", " ".join(cmd))
    subprocess.run(cmd, check=True)


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="Genera el reporte de avance desde los YML.")
    ap.add_argument("--dir", default=".",
                    help="Carpeta con los YML y ejemplo.md")
    ap.add_argument("--plantilla", default=None,
                    help="Ruta de la plantilla (def.: <dir>/ejemplo.md)")
    ap.add_argument("--salida", default="reporte.md",
                    help="Archivo Markdown de salida")
    ap.add_argument("--fecha", default=None,
                    help="Fecha dd/mm/aaaa (def.: hoy)")
    ap.add_argument("--tema", default=None,
                    help="CSS del tema Marp (elige-idiem.css)")
    ap.add_argument("--pptx", action="store_true",
                    help="Convertir también a .pptx con marp-cli")
    args = ap.parse_args()

    base = Path(args.dir)
    proyecto = cargar_yml(base / "01_proyecto.yml").get("proyecto", {})
    milestones = cargar_yml(base / "03_milestones.yml")
    if not milestones:
        sys.exit(f"No se encontró o está vacío: {base / '03_milestones.yml'}")

    nombre = (
        proyecto.get("nombre")
        or (milestones.get("proyecto") or {}).get("nombre")
        or "Proyecto"
    )
    fecha = parse_fecha(args.fecha) if args.fecha else date.today()
    if fecha is None:
        sys.exit("Fecha inválida; usa dd/mm/aaaa.")
    fecha_txt = fecha.strftime("%d/%m/%Y")

    ruta_plantilla = Path(
        args.plantilla) if args.plantilla else base / "ejemplo.md"
    plantilla = (
        ruta_plantilla.read_text(encoding="utf-8")
        if ruta_plantilla.exists()
        else PLANTILLA_DEFECTO
    )

    resumenes = calcular(milestones)
    md = construir_md(plantilla, nombre, fecha_txt, resumenes)

    salida = Path(args.salida)
    salida.write_text(md, encoding="utf-8")
    print(f"Generado: {salida}")

    if args.pptx:
        convertir_pptx(salida, Path(args.tema) if args.tema else None)


if __name__ == "__main__":
    main()
