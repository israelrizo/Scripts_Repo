"""Weekly report deck (.pptx) built like the team's "Reporte Semanal" template: cover, executive summary with
milestones, team metrics, active projects, risks / issues, closing slide.

Text sections come from the form on the Dashboard page (prefilled from the week's executions); the metrics come
from metrics.week(). python-pptx is imported lazily so the rest of the app keeps working without it.
"""
import io
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from . import metrics

PPTX_REQ = "python-pptx==1.0.2"
STATIC = Path(__file__).resolve().parent / "static" / "deck"
FONT = "Plus Jakarta Sans"
DARK, ORANGE, INK, MUTED, LIGHT, LINE, WHITE = "2B2C30", "F29F05", "2B2C30", "6B6F76", "F6F7F9", "E3E5E8", "FFFFFF"
GREY_HEAD, ORANGE_HEAD = "6B6C70", "E07B00"
STATUS = {  # letter: (label, background, text)
    "G": ("En Curso", "D3F8E2", "1F7A3E"), "R": ("En Riesgo", "FFF1C2", "8A5A00"),
    "F": ("Fuera de curso", "FFE0E0", "B42318"), "N": ("No iniciado", "E2E3E5", "333333"),
    "C": ("Completado", "DCE8FF", "1D4ED8"), "S": ("Nueva fecha provista", "F1F1F1", "333333")}


class DeckError(RuntimeError):
    pass


def _pptx():
    """Import python-pptx, installing it into this app's Python the first time (installs made before this feature
    do not have it)."""
    try:
        import pptx  # noqa: F401
    except ImportError:
        p = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", PPTX_REQ],
                           capture_output=True, text=True, timeout=300,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if p.returncode != 0:
            raise DeckError("python-pptx is not installed and could not be installed automatically "
                            f"({(p.stderr or p.stdout).strip()[-200:]}). Run: {Path(sys.executable).name} -m pip "
                            f"install {PPTX_REQ}")
        import importlib
        importlib.invalidate_caches()
    import pptx
    return pptx


# --------------------------------------------------------------------------- form <-> content
def lines(text):
    return [l.rstrip() for l in (text or "").replace("\r\n", "\n").split("\n") if l.strip()]


def rows(text, cols):
    """'a | b | c' lines -> rows of exactly `cols` cells."""
    out = []
    for l in lines(text):
        cells = [c.strip() for c in l.split("|")]
        out.append((cells + [""] * cols)[:cols])
    return out


def person(who):
    """juan.perez@empresa.com -> Juan Perez (display only)."""
    if "@" not in (who or ""):
        return who or ""
    return " ".join(w.capitalize() for w in re.split(r"[._\-]+", who.split("@")[0]) if w)


def prefill(w, last=None):
    """Form defaults for the week `w` (metrics.week()), keeping the team fields used last time."""
    last = last or {}
    s = w["summary"]
    resumen, logros = [], []
    for p in w["active_projects"]:
        verdicts = []
        if p["satisfactory"]:
            verdicts.append(f"{p['satisfactory']} satisfactoria(s)")
        if p["unsatisfactory"]:
            verdicts.append(f"{p['unsatisfactory']} insatisfactoria(s)")
        resumen.append(f"[{p['label']}] {p['runs']} ejecución(es): {', '.join(p['tags'][:4])}")
        logros.append(f"[{p['label']}] {p['runs']} ejecución(es)" + (f" · {', '.join(verdicts)}" if verdicts else ""))
        for t in p["tags"][:3]:
            logros.append(f"    Prueba {t}")
    if not resumen:
        resumen = ["Sin ejecuciones registradas en el período."]
    acts = [f"[{metrics.short_project(n['project'])}] {n['tag']} · {n['when'].strftime('%d/%m %H:%M')}"
            for n in w["next"][:8]]
    risks = []
    for r in w["risks"][:6]:
        what = ("Ejecución insatisfactoria" if r["verdict"] == "INSATISFACTORIA" else f"Ejecución {r['status']}")
        detail = []
        if r["error_pct"] is not None:
            detail.append(f"error {r['error_pct']} %")
        if r["p95"] is not None:
            detail.append(f"p95 {r['p95']:,.0f} ms")
        action = f"Bug {r['jira_bug']}" if r["jira_bug"] else "Análisis de resultados"
        risks.append(" | ".join([f"[{metrics.short_project(r['project'])}] {what} {r['tag']}"
                                 + (f" ({', '.join(detail)})" if detail else ""), action, person(r["who"]),
                                 datetime.fromtimestamp(r["started"]).strftime("%d/%m/%y"), "TBD", "G"]))
    return {
        "team": last.get("team") or "QA Ingeniería de Rendimiento",
        "area": last.get("area") or "Tecnología y Operaciones - Aseguramiento de Calidad",
        "author": last.get("author") or "",
        "role": last.get("role") or "Ingeniero de Pruebas de Rendimiento",
        "lead": last.get("lead") or "",
        "lead_title": last.get("lead_title") or "Subdir. de QA",
        "mode": last.get("mode") or "Reactivo - Operación",
        "general": "G", "timeline": "G", "equipo": "G",
        "resumen": "\n".join(resumen), "logros": "\n".join(logros),
        "actividades": "\n".join(acts) or "",
        "milestones": last.get("milestones") or "",
        "riesgos": "\n".join(risks),
        "closing": last.get("closing") or "Gracias",
        "site": last.get("site") or "",
        "_summary": s,
    }


KEEP = ("team", "area", "author", "role", "lead", "lead_title", "mode", "milestones", "closing", "site")


# --------------------------------------------------------------------------- drawing helpers
class _D:
    def __init__(self, pptx):
        from pptx.dml.color import RGBColor
        from pptx.enum.shapes import MSO_SHAPE
        from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
        from pptx.util import Emu, Pt
        self.RGB, self.SHAPE, self.ANCHOR, self.ALIGN, self.Pt, self.Emu = RGBColor, MSO_SHAPE, MSO_ANCHOR, PP_ALIGN, Pt, Emu

    def px(self, v):  # template coordinates are 960 x 540 points
        return self.Emu(int(v * 12700))

    def rect(self, slide, x, y, w, h, fill=None, line=None, radius=None):
        shape = slide.shapes.add_shape(self.SHAPE.ROUNDED_RECTANGLE if radius else self.SHAPE.RECTANGLE,
                                       self.px(x), self.px(y), self.px(w), self.px(h))
        if radius:
            shape.adjustments[0] = radius
        if fill:
            shape.fill.solid()
            shape.fill.fore_color.rgb = self.RGB.from_string(fill)
        else:
            shape.fill.background()
        if line:
            shape.line.color.rgb = self.RGB.from_string(line)
            shape.line.width = self.Pt(0.75)
        else:
            shape.line.fill.background()
        shape.shadow.inherit = False
        shape.text_frame.text = ""
        return shape

    def text(self, slide, x, y, w, h, parts, size=11, color=INK, bold=False, align="l", anchor="t", spacing=None):
        """parts: a string, or a list of paragraphs; a paragraph is a string or a list of (text, bold) runs."""
        box = slide.shapes.add_textbox(self.px(x), self.px(y), self.px(w), self.px(h))
        tf = box.text_frame
        tf.word_wrap = True
        tf.margin_left = tf.margin_right = self.px(2)
        tf.margin_top = tf.margin_bottom = self.px(1)
        tf.vertical_anchor = {"t": self.ANCHOR.TOP, "m": self.ANCHOR.MIDDLE, "b": self.ANCHOR.BOTTOM}[anchor]
        paras = parts if isinstance(parts, list) else [parts]
        for i, para in enumerate(paras):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.alignment = {"l": self.ALIGN.LEFT, "c": self.ALIGN.CENTER, "r": self.ALIGN.RIGHT}[align]
            if spacing:
                p.space_after = self.Pt(spacing)
            runs = para if isinstance(para, list) else [(para, bold)]
            for txt, b in runs:
                r = p.add_run()
                r.text = txt
                r.font.size = self.Pt(size)
                r.font.bold = b
                r.font.name = FONT
                r.font.color.rgb = self.RGB.from_string(color)
        return box

    def image(self, slide, name, x, y, w=None, h=None):
        f = STATIC / name
        if f.is_file():
            slide.shapes.add_picture(str(f), self.px(x), self.px(y), self.px(w) if w else None, self.px(h) if h else None)

    def chip(self, slide, x, y, w, h, letter, label=None, size=10):
        name, bg, fg = STATUS.get((letter or "G").strip().upper()[:1], STATUS["G"])
        self.rect(slide, x, y, w, h, bg, None, 0.25)
        self.text(slide, x, y, w, h, label or letter, size, fg, True, "c", "m")

    def table(self, slide, x, y, w, col_w, header, body, size=9.5, head_fill=DARK, row_h=26, status_col=None,
              accent_col=None):
        shape = slide.shapes.add_table(len(body) + 1, len(header), self.px(x), self.px(y), self.px(w),
                                       self.px(row_h * (len(body) + 1)))
        tbl = shape.table
        tbl.first_row = True
        total = sum(col_w)
        for i, cw in enumerate(col_w):
            tbl.columns[i].width = self.px(w * cw / total)
        for r in range(len(body) + 1):
            tbl.rows[r].height = self.px(row_h)
            for c in range(len(header)):
                cell = tbl.cell(r, c)
                val = header[c] if r == 0 else body[r - 1][c]
                cell.margin_left = cell.margin_right = self.px(5)
                cell.margin_top = cell.margin_bottom = self.px(3)
                cell.vertical_anchor = self.ANCHOR.MIDDLE
                cell.fill.solid()
                fg, bold, align = INK, False, self.ALIGN.LEFT
                if r == 0:
                    cell.fill.fore_color.rgb = self.RGB.from_string(head_fill)
                    fg, bold = WHITE, True
                elif status_col is not None and c == status_col:
                    _, bg, fg = STATUS.get((val or "G").strip().upper()[:1], STATUS["G"])
                    cell.fill.fore_color.rgb = self.RGB.from_string(bg)
                    bold, align, val = True, self.ALIGN.CENTER, (val or "G").strip().upper()[:1]
                else:
                    cell.fill.fore_color.rgb = self.RGB.from_string(WHITE if r % 2 else LIGHT)
                    if accent_col is not None and c == accent_col:
                        fg, bold = ORANGE_HEAD, True
                tf = cell.text_frame
                tf.word_wrap = True
                p = tf.paragraphs[0]
                p.alignment = align
                run = p.add_run()
                run.text = str(val)
                run.font.size = self.Pt(size)
                run.font.bold = bold
                run.font.name = FONT
                run.font.color.rgb = self.RGB.from_string(fg)
        return shape


def _bullets(items):
    """'[Proyecto] texto' -> bold project; lines indented with spaces continue the previous bullet."""
    out = []
    for l in items:
        if l.startswith((" ", "\t")):
            out.append([("   " + l.strip(), False)])
            continue
        m = re.match(r"^\s*(\[[^\]]+\])\s*(.*)$", l)
        out.append([("• ", False), (m.group(1) + " ", True), (m.group(2), False)] if m else [("• " + l.strip(), False)])
    return out


# --------------------------------------------------------------------------- slides
def _cover(D, prs, c, label):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    D.rect(s, 0, 0, 960, 540, DARK)
    D.image(s, "logo.png", 70, 66, w=150)
    D.text(s, 58, 196, 560, 20, "REPORTE SEMANAL", 11, ORANGE, True)
    D.text(s, 58, 222, 600, 70, c["team"], 34, WHITE, True)
    D.rect(s, 60, 298, 60, 3, ORANGE)
    D.text(s, 58, 316, 600, 24, f"Período: {label}", 15, "C9CBD0")
    D.image(s, "bars.png", 640, 150, w=270)
    D.rect(s, 60, 460, 840, 0.75, "4A4B50")
    D.text(s, 58, 474, 440, 20, c["area"], 9.5, "E6E7EA", True)
    if c["author"]:
        D.text(s, 470, 474, 430, 20, f"{c['author']} - {c['role']}" if c["role"] else c["author"], 9.5, "E6E7EA", True,
               "r")


def _header(D, s, c, label):
    D.rect(s, 0, 0, 960, 540, LIGHT)
    D.rect(s, 30, 18, 900, 40, WHITE, LINE, 0.15)
    D.image(s, "mark.png", 44, 29, w=18)
    D.text(s, 64, 26, 200, 24, c["team"], 11, INK, False, "l", "m")
    D.rect(s, 229, 28, 1.6, 20, ORANGE)
    D.text(s, 234, 26, 200, 24, [[("Fecha: ", True), (label, False)]], 10, MUTED, False, "l", "m")
    if c["lead"]:
        D.text(s, 462, 22, 220, 32, [[(f"{c['lead_title']} : ", True), (c["lead"], False)]], 9.5, MUTED, False, "l",
               "m")
    for i, (k, t) in enumerate((("general", "General"), ("timeline", "Timeline"), ("equipo", "Equipo"))):
        letter = (c.get(k) or "G").strip().upper()[:1]
        D.chip(s, 693 + i * 79, 26, 74, 23, letter, f"{t}: {letter}", 9.5)


def _panel(D, s, x, y, w, h, title, fill, items, size=9.5, right=None):
    D.rect(s, x, y, w, h, WHITE, LINE, 0.04)
    D.rect(s, x, y, w, 22, fill)
    D.text(s, x + 8, y, w - 16, 22, title, 10, WHITE, True, "l", "m")
    if right:
        D.text(s, x + 8, y, w - 16, 22, right, 10, ORANGE, True, "r", "m")
    D.text(s, x + 8, y + 28, w - 16, h - 32, _bullets(items) or [""], size, INK, spacing=3)


def _summary(D, prs, c, label):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    _header(D, s, c, label)
    _panel(D, s, 30, 66, 420, 100, "Resumen Ejecutivo", DARK, lines(c["resumen"])[:5], 9.5, c["mode"])
    _panel(D, s, 30, 174, 255, 346, "Principales logros", GREY_HEAD, lines(c["logros"])[:18], 9)
    _panel(D, s, 293, 174, 157, 346, "Actividades Siguiente Período", ORANGE_HEAD, lines(c["actividades"])[:10], 9)
    D.rect(s, 465, 66, 465, 454, WHITE, LINE, 0.03)
    D.rect(s, 465, 66, 465, 22, DARK)
    D.text(s, 473, 66, 440, 22, "Próximos milestones", 10, WHITE, True, "l", "m")
    ms = rows(c["milestones"], 5)[:9]
    if ms:
        D.table(s, 465, 88, 465, [190, 70, 55, 55, 30], ["Milestone", "Resp.", "Inicio", "Fin", "Est."], ms, 8.5,
                "F1F2F4", 30, status_col=4)
        # header row on light background: dark text
        tbl = s.shapes[-1].table
        for i in range(5):
            for r in tbl.cell(0, i).text_frame.paragraphs[0].runs:
                r.font.color.rgb = D.RGB.from_string(INK)
    else:
        D.text(s, 475, 100, 440, 20, "Sin milestones registrados.", 9.5, MUTED)
    for i, k in enumerate("GRFNCS"):
        name, _, _ = STATUS[k]
        D.chip(s, 472 + i * 76, 494, 72, 21, k, f"{k}: {name}", 7.5)


def _kpi(D, s, x, y, w, value, label, delta=None):
    D.rect(s, x, y, w, 70, WHITE, LINE, 0.08)
    D.text(s, x + 10, y + 8, w - 20, 32, str(value), 24, INK, True)
    D.text(s, x + 10, y + 42, w - 20, 18, label, 9, MUTED)
    if delta is not None:
        txt = f"{'+' if delta > 0 else ''}{delta:g} vs sem. ant." if delta else "= sem. ant."
        D.text(s, x + 10, y + 8, w - 20, 16, txt, 8, "1F7A3E" if delta > 0 else (MUTED if not delta else "B42318"),
               True, "r")


def _metrics(D, prs, c, label, w):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    s = prs.slides.add_slide(prs.slide_layouts[6])
    D.rect(s, 0, 0, 960, 540, LIGHT)
    D.text(s, 30, 22, 500, 16, "MÉTRICAS DEL EQUIPO", 10, ORANGE_HEAD, True)
    D.text(s, 30, 38, 700, 32, "Quién ejecutó qué esta semana", 22, INK, True)
    D.text(s, 640, 30, 290, 30, f"Período: {label}", 9.5, MUTED, False, "r", "m")
    cur, prev = w["summary"], w["previous"]
    kpis = [(cur["runs"], "Ejecuciones", cur["runs"] - prev["runs"]),
            (cur["engineers"], "Ingenieros", cur["engineers"] - prev["engineers"]),
            (len(w["active_projects"]), "Proyectos activos", cur["projects"] - prev["projects"]),
            (cur["hours"], "Horas de prueba", round(cur["hours"] - prev["hours"], 1)),
            (f"{cur['satisfactory']} / {cur['unsatisfactory']}", "Satisfactorias / insatisfactorias", None)]
    for i, (v, l, d) in enumerate(kpis):
        _kpi(D, s, 30 + i * 182, 82, 172, v, l, d)
    D.rect(s, 30, 166, 360, 350, WHITE, LINE, 0.04)
    D.text(s, 42, 172, 340, 20, "Ejecuciones por día", 10, INK, True)
    cd = CategoryChartData()
    cd.categories = [f"{d['day']} {d['date']}" for d in w["daily"]]
    cd.add_series("Ejecuciones", [d["runs"] for d in w["daily"]])
    ch = s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, D.px(38), D.px(196), D.px(344), D.px(312), cd).chart
    ch.has_legend = False
    ch.font.size = D.Pt(8)
    ch.font.name = FONT
    plot = ch.plots[0]
    plot.gap_width = 60
    plot.has_data_labels = True
    plot.data_labels.font.size = D.Pt(8)
    plot.series[0].format.fill.solid()
    plot.series[0].format.fill.fore_color.rgb = D.RGB.from_string(ORANGE)
    ch.value_axis.has_major_gridlines = False
    ch.value_axis.visible = False
    body = [[person(e["who"]), e["runs"], ", ".join(e["projects"][:3]), f"{e['hours']:g}"]
            for e in w["engineers"][:10]] or [["Sin ejecuciones", "", "", ""]]
    D.table(s, 402, 166, 528, [150, 60, 230, 60], ["Ingeniero", "Ejecuciones", "Proyectos", "Horas"], body, 9, DARK, 26)


def _projects(D, prs, c, label, w):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    D.rect(s, 0, 0, 960, 540, LIGHT)
    D.text(s, 30, 22, 500, 16, "PROYECTOS", 10, ORANGE_HEAD, True)
    D.text(s, 30, 38, 700, 32, "Proyectos activos del período", 22, INK, True)
    D.text(s, 560, 30, 370, 30, "Activo: al menos una ejecución de lunes a domingo", 9, MUTED, False, "r", "m")
    act = w["active_projects"][:11]
    body = []
    for p in act:
        verdict = []
        if p["satisfactory"]:
            verdict.append(f"{p['satisfactory']} ✓")
        if p["unsatisfactory"]:
            verdict.append(f"{p['unsatisfactory']} ✗")
        last = datetime.fromtimestamp(p["last_week"]).strftime("%d/%m %H:%M") if p["last_week"] else ""
        body.append([p["label"], p["runs"], ", ".join(person(e) for e in p["engineers"][:3]),
                     ", ".join(p["tags"][:3]), " · ".join(verdict) or "—", last,
                     "R" if p["unsatisfactory"] or p["failed"] else "G"])
    if not body:
        body = [["Sin proyectos activos", "", "", "", "", "", "N"]]
    D.table(s, 30, 82, 900, [120, 60, 190, 250, 90, 80, 40],
            ["Proyecto", "Ejecuciones", "Ingenieros", "Pruebas (tags)", "Veredicto", "Última", "Est."], body, 9, DARK,
            30, status_col=6, accent_col=0)
    idle = [p["label"] for p in w["inactive_projects"]]
    if idle:
        D.text(s, 30, 470, 900, 40, [[("Sin actividad en el período: ", True), (", ".join(idle), False)]], 9, MUTED)


def _risks(D, prs, c, label):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    D.rect(s, 0, 0, 960, 540, LIGHT)
    D.text(s, 30, 22, 500, 16, "GESTIÓN DE RIESGOS Y HALLAZGOS", 10, ORANGE_HEAD, True)
    D.text(s, 30, 38, 600, 32, "Riesgos, Issues y Dependencias Abiertas", 22, INK, True)
    D.rect(s, 560, 30, 370, 34, WHITE, LINE, 0.2)
    if c["lead"]:
        D.text(s, 570, 30, 270, 34, [[(f"{c['lead_title']} : ", True), (c["lead"], False)]], 9, MUTED, False, "l", "m")
    letter = (c.get("general") or "G").strip().upper()[:1]
    D.chip(s, 850, 37, 72, 20, letter, f"Estatus: {letter}", 9)
    rs = rows(c["riesgos"], 6)[:6]
    body = [[f"{i + 1:02d}", *r] for i, r in enumerate(rs)] or [["", "Sin riesgos abiertos", "", "", "", "", "G"]]
    D.table(s, 30, 80, 900, [35, 260, 170, 175, 70, 70, 60],
            ["#", "Riesgo / Issue / Dependencia (Abiertos)", "Acción / Resolución", "Responsable", "Reporte", "Cierre",
             "Estatus"], body, 9, DARK, 44, status_col=6, accent_col=0)
    D.rect(s, 30, 482, 900, 40, WHITE, LINE, 0.15)
    for i, k in enumerate("GRFNCS"):
        D.chip(s, 40 + i * 148, 490, 140, 24, k, f"{k} • {STATUS[k][0]}", 9)


def _closing(D, prs, c):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    D.rect(s, 0, 0, 960, 540, DARK)
    D.image(s, "logo.png", 70, 66, w=150)
    D.text(s, 58, 220, 840, 70, c["closing"] or "Gracias", 40, WHITE, True)
    D.rect(s, 60, 296, 60, 3, ORANGE)
    if c["site"]:
        D.text(s, 58, 312, 600, 24, c["site"], 14, "C9CBD0")


def build(content, w):
    """content: the form fields (see prefill); w: metrics.week(). Returns the .pptx bytes."""
    pptx = _pptx()
    from pptx.util import Emu
    prs = pptx.Presentation()
    prs.slide_width, prs.slide_height = Emu(960 * 12700), Emu(540 * 12700)
    D = _D(pptx)
    label = w["label"]
    _cover(D, prs, content, label)
    _summary(D, prs, content, w["short"])
    _metrics(D, prs, content, label, w)
    _projects(D, prs, content, label, w)
    _risks(D, prs, content, label)
    _closing(D, prs, content)
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def file_name(w):
    friday = w["start"] + timedelta(days=4)
    return f"QA Ingenieria de Rendimiento - Reporte Semanal_{friday.strftime('%Y_%m_%d')}.pptx"
