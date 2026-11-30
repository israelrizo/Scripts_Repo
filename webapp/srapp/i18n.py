"""English / Spanish interface.

The templates are written in English. When a template is compiled, the fixed text of its HTML (text between
tags and the title / placeholder / aria-label / alt / data-confirm attributes) is wrapped in _t(), which looks it
up in i18n/es_templates.json for users who chose Spanish. Text that is not in the catalog stays in English, so nothing
breaks when a new string is added without a translation. Python messages (flash) are translated when shown,
with exact entries or patterns whose {} parts are kept ("Folder tests/{} created." -> "Carpeta tests/{} creada.").

The language comes from the user's choice (Account → Language), else the browser's Accept-Language.
"""
import json
import re
from pathlib import Path

from flask import g, has_request_context, request
from jinja2.ext import Extension
from markupsafe import Markup

LANGS = {"en": "English", "es": "Español"}
DEFAULT = "en"
CATALOG_DIR = Path(__file__).resolve().parent / "i18n"
SKIP_TEMPLATES = ("email/", "report/")
_catalogs = {}


def _norm(s):
    return re.sub(r"\s+", " ", s).strip()


def _read(name, default):
    try:
        return json.loads((CATALOG_DIR / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _load(lang):
    """<lang>_templates.json: {english: translation} for template text; <lang>_messages.json: [[english, translation]]
    for Python messages, where {} matches any text and is carried over; <lang>_js.json: strings of the scripts."""
    if lang not in _catalogs:
        strings = {_norm(k): v for k, v in _read(f"{lang}_templates.json", {}).items()}
        patterns = []
        for src, dst in _read(f"{lang}_messages.json", []):
            if "{}" not in src:
                strings.setdefault(_norm(src), dst)
                continue
            parts = [re.escape(re.sub(r"\s+", " ", p)) for p in _norm(src).split("{}")]
            patterns.append((re.compile("^" + "(.*?)".join(parts) + "$", re.S), dst))
        _catalogs[lang] = {"strings": strings, "patterns": patterns, "js": _read(f"{lang}_js.json", {})}
    return _catalogs[lang]


def current():
    if not has_request_context():
        return DEFAULT
    lang = g.get("lang")
    if lang:
        return lang
    lang = None
    user = g.get("user")
    if user:
        from . import users
        lang = (users.get(user["username"]) or {}).get("lang")
    if lang not in LANGS:
        lang = request.accept_languages.best_match(list(LANGS)) or DEFAULT
    g.lang = lang
    return lang


def translate(text, lang=None):
    """Translation of one English text (whitespace around it is kept)."""
    lang = lang or current()
    if lang == "en" or not text or not text.strip():
        return text
    cat = _load(lang)
    core = _norm(text)
    hit = cat["strings"].get(core)
    if hit is None:
        for rx, dst in cat["patterns"]:
            m = rx.match(core)
            if m:
                groups = m.groups()
                if re.search(r"\{\d\}", dst):   # reordered: {0}, {1}… refer to the English placeholders
                    hit = re.sub(r"\{(\d)\}", lambda x: groups[int(x.group(1))] if int(x.group(1)) < len(groups) else "",
                                 dst)
                else:
                    vals = iter(groups)
                    hit = re.sub(r"\{\}", lambda _: next(vals, ""), dst)
                break
    if hit is None:
        return text
    lead = text[:len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    return lead + hit + trail


def t_markup(text):
    """For fixed template text (already HTML): keep it as markup."""
    return Markup(translate(str(text)))


def t_plain(text):
    """For runtime strings (flash messages, labels from Python): returned as plain text, escaped by Jinja."""
    return translate(str(text))


def js_catalog():
    lang = current()
    return {} if lang == "en" else _load(lang)["js"]


# --------------------------------------------------------------------------- template pre-processing
JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
HOLE = re.compile(r"\x00(\d+)\x00")
RAW = re.compile(r"<(script|style|textarea|pre)\b.*?</\1\s*>", re.S | re.I)
TEXT = re.compile(r">([^<>]+)<")
TAG = re.compile(r"<[A-Za-z][^<>]*>")
ATTR = re.compile(r'(\s(?:title|placeholder|aria-label|alt|data-confirm)=")([^"]*)(")')
WORD = re.compile(r"[A-Za-zÁÉÍÓÚáéíóúÑñ]{2,}")


def _lit(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _wrap(chunk, keep):
    """Wrap the plain pieces of a chunk (pieces between Jinja holes) in _t()."""
    out, pos = [], 0
    for m in HOLE.finditer(chunk):
        out.append(_wrap_plain(chunk[pos:m.start()], keep))
        out.append(m.group(0))
        pos = m.end()
    out.append(_wrap_plain(chunk[pos:], keep))
    return "".join(out)


def _wrap_plain(piece, keep):
    if not WORD.search(piece) or "&#" in piece:
        return piece
    core = piece.strip()
    lead = piece[:len(piece) - len(piece.lstrip())]
    trail = piece[len(piece.rstrip()):]
    keep.append("{{ _t(" + _lit(core) + ") }}")
    return f"{lead}\x00{len(keep) - 1}\x00{trail}"


def preprocess(source):
    keep = []

    def hold(m):
        keep.append(m.group(0))
        return f"\x00{len(keep) - 1}\x00"

    src = JINJA.sub(hold, source)
    src = TAG.sub(lambda m: ATTR.sub(lambda a: a.group(1) + _wrap(a.group(2), keep) + a.group(3), m.group(0)), src)
    src = RAW.sub(hold, src)          # the text of scripts, styles, textareas and <pre> stays as written
    src = TEXT.sub(lambda m: ">" + _wrap(m.group(1), keep) + "<", src)
    for _ in range(4):   # holes may contain holes (a <pre> or a script with Jinja inside)
        new = HOLE.sub(lambda m: keep[int(m.group(1))], src)
        if new == src:
            break
        src = new
    return src


class I18nExtension(Extension):
    def preprocess(self, source, name, filename=None):
        if not name or name.startswith(SKIP_TEMPLATES) or not name.endswith(".html"):
            return source
        return preprocess(source)


def init_app(app):
    app.jinja_env.add_extension(I18nExtension)
    app.jinja_env.globals.update(_t=t_markup, tr=t_plain, current_lang=current, LANGS=LANGS, js_i18n=js_catalog)
