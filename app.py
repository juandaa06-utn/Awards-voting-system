import csv
import io
import os
import random
import re
import secrets
import sqlite3
import tempfile
import time
import unicodedata
from urllib.parse import quote, urlsplit

from flask import Flask, Response, abort, g, redirect, render_template_string, request, session, url_for
from flask.sessions import SecureCookieSessionInterface


def clave_obligatoria(nombre):
    """Sin claves de ejemplo: si falta la variable, la app no arranca."""
    valor = os.environ.get(nombre, "")
    if not valor:
        raise RuntimeError(f"Falta configurar {nombre}. Definila en el archivo WSGI, antes del import de la app.")
    return valor


app = Flask(__name__)
app.secret_key = clave_obligatoria("SECRET_KEY")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


class SesionSegura(SecureCookieSessionInterface):
    """Si se entra por https, la cookie de admin nunca viaja por http."""
    def get_cookie_secure(self, app):
        return request.is_secure or request.headers.get("X-Forwarded-Proto") == "https"


app.session_interface = SesionSegura()


@app.before_request
def rechazar_otros_sitios():
    """Otra página no puede enviar formularios al panel usando la sesión del admin."""
    origen = request.headers.get("Origin")
    if request.method == "POST" and request.path.startswith("/admin") and origen and urlsplit(origen).netloc != request.host:
        abort(403)


@app.after_request
def cabeceras(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"  # el link de voto no se filtra a otros sitios
    resp.headers["X-Robots-Tag"] = "noindex"
    resp.headers["Content-Security-Policy"] = "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"
    if request.endpoint not in ("foto", "static"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


ADMIN_PASS = clave_obligatoria("ADMIN_PASS")
DB = os.environ.get("DB_PATH", "votacion.db")
TITULO = os.environ.get("TITULO", "Awards de la Comunidad BocaJrsMemes 2026/27")

ESQUEMA = """
CREATE TABLE IF NOT EXISTS votantes (id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, celular TEXT);
-- estado: pendiente (sin abrir) / abierta / cerrada
CREATE TABLE IF NOT EXISTS cats (id INTEGER PRIMARY KEY, nombre TEXT NOT NULL, estado TEXT NOT NULL DEFAULT 'pendiente');
CREATE TABLE IF NOT EXISTS cands (id INTEGER PRIMARY KEY, categoria_id INTEGER NOT NULL, nombre TEXT NOT NULL, foto BLOB, foto_tipo TEXT,
    vinculo TEXT);  -- quién es en el padrón: NULL = detectar por nombre, '' = no vota, otro = nombres de votantes, uno por línea
-- Un link por votante y por categoría, de un solo uso.
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY, categoria_id INTEGER NOT NULL, votante_id INTEGER NOT NULL,
    token TEXT UNIQUE NOT NULL, usado INTEGER NOT NULL DEFAULT 0);
-- Voto secreto: NO guarda quién votó ni la hora.
CREATE TABLE IF NOT EXISTS papeletas (
    id INTEGER PRIMARY KEY, categoria_id INTEGER NOT NULL, primero INTEGER, segundo INTEGER);
-- Intentos fallidos de entrar como admin (se borran solos a los 15 minutos).
CREATE TABLE IF NOT EXISTS intentos (ip TEXT NOT NULL, momento REAL NOT NULL);
"""
MAX_INTENTOS, VENTANA = 10, 15 * 60
ETIQUETA = {"pendiente": "⏳ Sin abrir", "abierta": "🟢 Abierta", "cerrada": "🔒 Cerrada"}


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(ESQUEMA)
        if "vinculo" not in {r["name"] for r in g.db.execute("PRAGMA table_info(cands)")}:
            g.db.execute("ALTER TABLE cands ADD COLUMN vinculo TEXT")
            g.db.commit()
        if "foto" not in {r["name"] for r in g.db.execute("PRAGMA table_info(cands)")}:
            g.db.execute("ALTER TABLE cands ADD COLUMN foto BLOB")
            g.db.execute("ALTER TABLE cands ADD COLUMN foto_tipo TEXT")
            g.db.commit()
    return g.db


@app.teardown_appcontext
def cerrar(_):
    d = g.pop("db", None)
    if d:
        d.close()


def numero_wa(cel):
    cel = (cel or "").strip()
    d = re.sub(r"\D", "", cel)
    if not d:
        return ""
    internacional = cel.startswith("+") or d.startswith("00")
    d = d.lstrip("0")
    if d.startswith("54") and len(d) == 12:  # Argentina sin el 9 de celular
        return "549" + d[2:]
    if internacional or len(d) > 10:  # ya trae código de país
        return d
    return "549" + d


def normalizar(nombre):
    """Ignora mayúsculas, tildes, emojis, signos y el orden de nombre y apellido."""
    t = unicodedata.normalize("NFKD", nombre or "").lower()
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join(sorted(re.findall(r"\w+", t))) or t.strip()


def integrantes(cand):
    """Personas que forman la nominación: una, o varias si es pareja o grupo."""
    if cand["vinculo"] is not None:
        return [n for n in cand["vinculo"].split("\n") if n.strip()]
    return [p for p in re.split(r"\s+(?:y|e|-)\s+|\s*[&+/]\s*", cand["nombre"], flags=re.I) if p.strip()]


def es_el_mismo(cand, votante):
    """True si ese votante es el nominado o parte de la pareja o grupo (no puede votarse a sí mismo)."""
    refs = integrantes(cand) + ([cand["nombre"]] if cand["vinculo"] is None else [])
    return normalizar(votante) in {normalizar(n) for n in refs}


def sin_vincular(cands, nombres):
    """Nominados con alguna persona sin correspondencia en el padrón y sin marcar como «no vota»."""
    padron = {normalizar(n) for n in nombres}
    return [o["nombre"] for o in cands if o["vinculo"] != ""
            and not (o["vinculo"] is None and normalizar(o["nombre"]) in padron)
            and not all(normalizar(n) in padron for n in integrantes(o))]


def parece_pareja(cand):
    return len(integrantes({"nombre": cand["nombre"], "vinculo": None})) > 1


def asegurar_links(cid):
    """Crea el link de esta categoría para cada votante que todavía no lo tenga."""
    con = db()
    faltan = con.execute("SELECT id FROM votantes WHERE id NOT IN (SELECT votante_id FROM links WHERE categoria_id=?)", (cid,)).fetchall()
    for v in faltan:
        con.execute("INSERT INTO links (categoria_id, votante_id, token) VALUES (?,?,?)", (cid, v["id"], secrets.token_urlsafe(9)))
    con.commit()


def votos_en(cid=None):
    if cid is None:
        return db().execute("SELECT COUNT(*) c FROM papeletas").fetchone()["c"] > 0
    return db().execute("SELECT COUNT(*) c FROM papeletas WHERE categoria_id=?", (cid,)).fetchone()["c"] > 0


def fondo_url():
    for ext in ("jpg", "jpeg", "png", "webp"):
        ruta = os.path.join(app.static_folder, f"fondo.{ext}")
        if os.path.exists(ruta):
            return url_for("static", filename=f"fondo.{ext}") + f"?v={int(os.path.getmtime(ruta))}"
    return ""


BASE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{{ t }}</title>
<style>
body{font-family:system-ui,sans-serif;background:#0b2c66;margin:0;padding:16px;color:#1a2b3c;min-height:100vh;box-sizing:border-box}
{% if fondo %}body{background-image:linear-gradient(rgba(0,10,40,.5),rgba(0,10,40,.5)),url('{{ fondo }}');background-size:cover;background-position:center;background-attachment:fixed;background-repeat:no-repeat}{% endif %}
.hd{background:#103f91;color:#f5c400;border-bottom:4px solid #f5c400;text-align:center;font-weight:700;border-radius:10px;padding:10px;margin:-6px 0 16px}
.c{max-width:640px;margin:auto;background:#fff;border-radius:14px;padding:22px;box-shadow:0 2px 10px #0002}
h1{font-size:1.4rem;margin-top:0} h3{font-size:1rem;margin:12px 0 4px}
.ft{width:64px;height:64px;object-fit:cover;border-radius:10px;flex:none}.ft.m{width:40px;height:40px;vertical-align:middle}
.op input{flex:none}
.op{display:flex;align-items:center;gap:10px;border:2px solid #b4c3de;border-radius:10px;padding:12px;margin:8px 0;font-size:1.05rem}
.op:has(input:disabled){opacity:.4} .op:has(input:checked){background:#fff5c2;border-color:#d9a900}
.op{cursor:pointer} .op span{overflow-wrap:anywhere;min-width:0} .op input{accent-color:#103f91;width:20px;height:20px;margin:0}
.fotos{display:grid;grid-template-columns:1fr 1fr;gap:10px} .fotos .op{flex-wrap:wrap;align-content:flex-start;margin:0;padding:8px} .fotos .op span{flex:1}
.zoom{position:relative;padding:0;margin:0;background:#eef2f9;border-radius:10px;overflow:hidden;flex:none;line-height:0}
.zoom::after{content:'🔍';position:absolute;right:4px;bottom:4px;font-size:.8rem;line-height:1;background:#fffd;border-radius:6px;padding:4px}
.fotos .zoom{width:100%;aspect-ratio:1} .fotos .zoom img{width:100%;height:100%;object-fit:contain}
.full{display:block;width:100%;padding:16px;font-size:1.15rem;font-weight:700;margin:14px 0 0}
.capa{position:fixed;inset:0;background:#000b;display:flex;align-items:center;justify-content:center;padding:16px;z-index:9} .capa[hidden]{display:none}
.capa>div{background:#fff;border-radius:14px;padding:20px;width:100%;max-width:420px;max-height:90vh;overflow:auto;box-sizing:border-box}
.capa>img{max-width:100%;max-height:90vh;border-radius:10px} .pers{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:4px 10px;margin:8px 0} .pers label{display:flex;align-items:center;gap:8px;padding:6px 0;overflow-wrap:anywhere}
.pers input{width:20px;height:20px;flex:none;margin:0;accent-color:#103f91} summary{cursor:pointer;padding:6px 0;color:#103f91}
.alt{background:#e6ebf5;color:#103f91}
button,.b{background:#103f91;color:#fff;border:0;border-radius:8px;padding:10px 16px;font-size:1rem;cursor:pointer;text-decoration:none;display:inline-block;margin:2px 0}
.g{background:#1b7f35} .r{background:#c0392b} .s{padding:3px 9px;font-size:.85rem}
.box{border:1px solid #d3dcec;border-radius:10px;padding:12px;margin:12px 0}
table{width:100%;border-collapse:collapse;font-size:.9rem} td,th{padding:6px;border-bottom:1px solid #ddd;text-align:left}
input[type=text],input[type=password],input[type=file]{padding:8px;width:100%;box-sizing:border-box;margin:4px 0}
.bar{background:#103f91;height:14px;border-radius:7px} .ok{color:#1b7f35} .no{color:#c0392b} .w{overflow-x:auto}
</style></head><body><div class="c"><div class="hd">🏆 {{ app_t }}</div>{{ body|safe }}</div></body></html>"""


def pagina(titulo, cuerpo, **kw):
    cuerpo = render_template_string(cuerpo, **kw)
    return render_template_string(BASE, t=titulo, body=cuerpo, fondo=fondo_url(), app_t=TITULO)


# ---------------- Votante ----------------
@app.route("/votar/<token>", methods=["GET", "POST"])
def votar(token):
    con = db()
    l = con.execute("SELECT l.*, v.nombre AS votante, c.nombre AS categoria, c.estado FROM links l "
                    "JOIN votantes v ON v.id=l.votante_id JOIN cats c ON c.id=l.categoria_id WHERE l.token=?", (token,)).fetchone()
    if not l:
        return pagina("Link inválido", "<h1>Link inválido</h1><p>Este link no existe.</p>"), 404
    if l["usado"]:
        return pagina("Link usado", "<h1>Este link ya fue utilizado</h1><p>Tu voto ya fue registrado. ¡Gracias!</p>")
    if l["estado"] != "abierta":
        msg = "todavía no se abrió" if l["estado"] == "pendiente" else "ya está cerrada"
        return pagina("No disponible", "<h1>Esta votación {{ m }}</h1><p>Categoría: <b>{{ c }}</b></p>", m=msg, c=l["categoria"])
    cands = con.execute("SELECT id, categoria_id, nombre, vinculo, length(foto) AS fv FROM cands WHERE categoria_id=? ORDER BY id", (l["categoria_id"],)).fetchall()
    if not cands:
        return pagina("Sin opciones", "<h1>Esta categoría todavía no tiene opciones</h1>")
    # Regla: nadie se vota a sí mismo. Se filtra acá, así vale para la pantalla y para el voto recibido.
    todos = len(cands)
    cands = [o for o in cands if not es_el_mismo(o, l["votante"])]
    if not cands:
        return pagina("Sin opciones", "<h1>No tenés a quién votar en esta categoría</h1><p>Sos la única persona nominada y no podés votarte.</p>")
    if request.method == "POST":
        ids = {str(o["id"]) for o in cands}
        p1, p2 = request.form.get("p1"), request.form.get("p2")
        if p1 not in ids or (len(ids) > 1 and (p2 not in ids or p2 == p1)):
            return redirect(url_for("votar", token=token, error=1))
        a, b = int(p1), (int(p2) if len(ids) > 1 else None)
        # Bloqueo atómico: solo el primero que marca "usado" puede votar, y solo si sigue abierta en ese instante.
        cur = con.execute("UPDATE links SET usado=1 WHERE token=? AND usado=0 "
                          "AND (SELECT estado FROM cats WHERE id=links.categoria_id)='abierta'", (token,))
        if cur.rowcount != 1:
            con.rollback()
            return redirect(url_for("votar", token=token))  # ahí se explica si ya se usó o si se cerró
        # Número al azar: el orden de las papeletas no revela el orden en que se votó.
        con.execute("INSERT INTO papeletas (id, categoria_id, primero, segundo) VALUES (?,?,?,?)",
                    (secrets.randbelow(2**62) + 1, l["categoria_id"], a, b))
        con.commit()
        return pagina("Listo", "<h1 class='ok'>¡Voto registrado!</h1><p>Tu link quedó bloqueado. Gracias por participar.</p>")
    return pagina(TITULO, """<h1>{{ cat }}</h1>
<p>Hola <b>{{ n }}</b>. {% if dos %}Elegí <b>dos opciones distintas</b>: la 1ª vale <b>2 puntos</b> y la 2ª vale <b>1 punto</b>.{% else %}Elegí tu opción (vale <b>2 puntos</b>).{% endif %} Tu voto es secreto y solo podés votar una vez.</p>
{% if propio %}<p><small>Estás entre los nominados de esta categoría. No aparecés en la lista porque no podés votarte.</small></p>{% endif %}
{% if err %}<p class="no">{{ 'Tenés que elegir dos opciones distintas.' if dos else 'Tenés que elegir una opción válida.' }}</p>{% endif %}
<form method="post" id="voto"><h3>1ª elección · 2 puntos</h3><div class="{{ 'fotos' if cands|selectattr('fv')|list }}">
{% for o in cands %}<label class="op"><input type="radio" name="p1" value="{{ o.id }}" required>{% if o.fv %}<button type="button" class="zoom" aria-label="Ampliar foto de {{ o.nombre }}"><img src="/foto/{{ o.id }}?v={{ o.fv }}" class="ft" alt=""></button>{% endif %}<span>{{ o.nombre }}</span></label>{% endfor %}</div>
<div id="seg" data-dos="{{ 1 if dos else 0 }}"><h3>2ª elección · 1 punto</h3>
{% for o in cands %}<label class="op"><input type="radio" name="p2" value="{{ o.id }}">{% if o.fv %}<button type="button" class="zoom" aria-label="Ampliar foto de {{ o.nombre }}"><img src="/foto/{{ o.id }}?v={{ o.fv }}" class="ft" alt=""></button>{% endif %}<span>{{ o.nombre }}</span></label>{% endfor %}</div>
<button class="full">Emitir voto</button></form>
<div class="capa" id="conf" role="dialog" aria-modal="true" aria-labelledby="ct" hidden><div><h1 id="ct">¿Confirmás tu voto?</h1>
<p>1ª elección (2 puntos):<br><b id="c1"></b></p><p id="c2p">2ª elección (1 punto):<br><b id="c2"></b></p>
<p><small>Una vez enviado no se puede cambiar.</small></p>
<button type="button" class="full" id="si">Sí, enviar mi voto</button><button type="button" class="full alt" id="no">Volver y cambiar</button></div></div>
<div class="capa" id="vista" hidden><img alt="Foto ampliada"></div>
<script>
var f=document.getElementById('voto'),conf=document.getElementById('conf'),vista=document.getElementById('vista');
function elegido(n){var i=f.querySelector('input[name='+n+']:checked');return i?i.closest('label').querySelector('span').textContent:'';}
f.addEventListener('submit',function(e){e.preventDefault();
document.getElementById('c1').textContent=elegido('p1');document.getElementById('c2').textContent=elegido('p2');
document.getElementById('c2p').hidden=!dos;conf.hidden=false;document.getElementById('si').focus();});
document.getElementById('si').onclick=function(){this.disabled=true;this.textContent='Enviando…';f.submit();};
document.getElementById('no').onclick=function(){conf.hidden=true;};
window.addEventListener('pageshow',function(){var b=document.getElementById('si');b.disabled=false;b.textContent='Sí, enviar mi voto';conf.hidden=true;});
document.querySelectorAll('.zoom').forEach(function(z){z.addEventListener('click',function(e){e.preventDefault();e.stopPropagation();
vista.querySelector('img').src=z.querySelector('img').src;vista.hidden=false;});});
vista.onclick=function(){vista.hidden=true;};
document.addEventListener('keydown',function(e){if(e.key==='Escape'){vista.hidden=true;conf.hidden=true;}});
var seg=document.getElementById('seg'),dos=seg.dataset.dos==='1';
function act(){var p=document.querySelector('input[name=p1]:checked'),v=p?p.value:null;
seg.style.display=dos?'block':'none';
document.querySelectorAll('input[name=p2]').forEach(function(s){
s.disabled=(s.value===v);s.required=(dos&&v!==null);if(s.disabled)s.checked=false;});}
document.querySelectorAll('input[name=p1]').forEach(function(p){p.addEventListener('change',act);});act();
</script>""", tit=TITULO, cat=l["categoria"], n=l["votante"], cands=cands, dos=len(cands) > 1, propio=len(cands) < todos, err=request.args.get("error"))


@app.route("/")
def inicio():
    return pagina(TITULO, "<h1>{{ t }}</h1><p>Para votar usá el link personal que te enviaron por WhatsApp.</p>", t=TITULO)


# ---------------- Admin ----------------
def requiere_admin(f):
    def w(*a, **k):
        return f(*a, **k) if session.get("admin") is True else redirect(url_for("login"))
    w.__name__ = f.__name__
    return w


def bloqueado(volver="/admin"):
    return pagina("No disponible", "<h1>Ya hay votos registrados</h1><p>No se puede quitar ni cambiar esto una vez que se votó. Para empezar de cero usá el botón de reinicio.</p><a class='b' href='{{ v }}'>Volver</a>", v=volver)


def opciones_fijas(cid):
    """Respuesta de aviso si la categoría ya se abrió; None si todavía se puede editar."""
    c = db().execute("SELECT estado FROM cats WHERE id=?", (cid,)).fetchone()
    if c and c["estado"] == "pendiente":
        return None
    return pagina("Opciones bloqueadas", "<h1>Las opciones están bloqueadas</h1><p>No se pueden agregar, quitar ni cambiar una vez abierta la votación.</p><a class='b' href='/admin/categoria/{{ c }}'>Volver</a>", c=cid)


@app.route("/admin/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        con, ahora = db(), time.time()
        ip = request.headers.get("X-Real-IP") or request.remote_addr or ""
        con.execute("DELETE FROM intentos WHERE momento<?", (ahora - VENTANA,))
        fallos = con.execute("SELECT COUNT(*) c FROM intentos WHERE ip=?", (ip,)).fetchone()["c"]
        if fallos >= MAX_INTENTOS:
            con.commit()
            return pagina("Esperá", "<h1>Demasiados intentos</h1><p>Probá de nuevo en 15 minutos.</p>"), 429
        if secrets.compare_digest(request.form.get("clave", "").encode(), ADMIN_PASS.encode()):
            con.execute("DELETE FROM intentos WHERE ip=?", (ip,))
            con.commit()
            session["admin"] = True
            return redirect(url_for("admin"))
        con.execute("INSERT INTO intentos (ip, momento) VALUES (?,?)", (ip, ahora))
        con.commit()
    return pagina("Admin", """<h1>Administración</h1><form method="post">
<input type="password" name="clave" placeholder="Contraseña" autofocus><button>Entrar</button></form>""")


@app.route("/admin/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/admin")
@requiere_admin
def admin():
    con = db()
    votantes = con.execute("SELECT * FROM votantes ORDER BY nombre").fetchall()
    cats = []
    for c in con.execute("SELECT * FROM cats ORDER BY id").fetchall():
        usados = con.execute("SELECT COUNT(*) n FROM links WHERE categoria_id=? AND usado=1", (c["id"],)).fetchone()["n"]
        nops = con.execute("SELECT COUNT(*) n FROM cands WHERE categoria_id=?", (c["id"],)).fetchone()["n"]
        ops = con.execute("SELECT nombre, vinculo FROM cands WHERE categoria_id=?", (c["id"],)).fetchall()
        faltan = len(sin_vincular(ops, [v["nombre"] for v in votantes])) if c["estado"] != "cerrada" else 0
        cats.append(dict(faltan=faltan, id=c["id"], nombre=c["nombre"], estado=c["estado"], usados=usados, nops=nops))
    return pagina("Admin", """<h1>Panel de administración</h1>
<div><a class="b" href="/admin/resultados">Ver todos los resultados</a> <form method="post" action="/admin/logout" style="display:inline"><button>Salir</button></form></div>
<h2>Categorías</h2>
<p><small>Cada categoría se abre y se cierra por separado, y sus resultados se ven recién al cerrarla. Los links se envían desde «Gestionar».</small></p>
{% for c in cats %}<div class="box"><b>{{ c.nombre }}</b> · {{ et[c.estado] }}<br>
<small>Votaron {{ c.usados }} de {{ votantes|length }} · {{ c.nops }} opciones</small>{% if c.faltan %}<br><small class="no">⚠ {{ c.faltan }} sin vincular con el padrón</small>{% endif %}<br>
{% if c.estado != 'cerrada' %}<form method="post" action="/admin/categoria/{{ c.id }}/estado" style="display:inline" onsubmit="return confirm('{{ '¿Cerrar esta votación? Después no se puede reabrir, y recién ahí vas a poder ver los resultados.' if c.estado == 'abierta' else '¿Abrir la votación? Las opciones quedan bloqueadas.' }}')"><button class="{{ 'r' if c.estado == 'abierta' else 'g' }}">{{ 'Cerrar votación' if c.estado == 'abierta' else 'Abrir votación' }}</button></form>{% endif %}
<a class="b" href="/admin/categoria/{{ c.id }}">Gestionar y enviar links</a></div>{% endfor %}
<form method="post" action="/admin/categoria"><input type="text" name="nombre" placeholder="Nueva categoría (ej: Mejor compañero)" required><button class="g">Agregar categoría</button></form>
<h2>Padrón ({{ votantes|length }} votantes)</h2>
<form method="post" action="/admin/padron" enctype="multipart/form-data">
<p>Subí un CSV con columnas <code>nombre,celular</code>:</p><input type="file" name="archivo" accept=".csv" required><button>Cargar padrón</button></form>
<form method="post" action="/admin/padron/agregar"><input type="text" name="nombre" placeholder="Nombre" required><input type="text" name="celular" placeholder="Celular (opcional)"><button>Agregar votante</button></form>
<div class="w"><table><tr><th>Votante</th><th>Celular</th></tr>{% for v in votantes %}<tr><td>{{ v.nombre }}</td><td>{{ v.celular }}</td></tr>{% endfor %}</table></div>
<h2>Respaldo</h2>
<p><small>Descarga toda la base de datos (padrón, links y votos) para guardarla o mudar el sistema a otra cuenta. Guardala en un lugar privado.</small></p>
<a class="g b" href="/admin/respaldo">💾 Descargar respaldo completo</a>
<h2>Zona de reinicio</h2>
<form method="post" action="/admin/padron/vaciar" onsubmit="return confirm('¿Borrar TODO el padrón? Los links enviados dejarán de funcionar.')" style="margin:8px 0">
<button class="r">Vaciar padrón</button> <small>(solo si todavía no se votó)</small></form>
<form method="post" action="/admin/reiniciar" onsubmit="return confirm('¿Reiniciar todo? Se borran el padrón y TODOS los votos. Se mantienen las categorías y opciones.')" style="margin:8px 0">
<input type="text" name="confirmar" placeholder="Escribí REINICIAR" autocomplete="off" required><button class="r">Reiniciar todo</button> <small>(borra padrón y votos)</small></form>
""", cats=cats, votantes=votantes, et=ETIQUETA)


def datos_categoria(con, cat):
    if cat["estado"] != "cerrada":  # no se calculan ni se muestran votos hasta el cierre
        return dict(nombre=cat["nombre"], estado=ETIQUETA[cat["estado"]], visible=False, filas=[], total=0,
                    papeletas=[], blancos=0, ganadores=[], desempate=False)
    cands = con.execute("SELECT id, categoria_id, nombre, vinculo, length(foto) AS fv FROM cands WHERE categoria_id=? ORDER BY id", (cat["id"],)).fetchall()
    votos = con.execute("SELECT primero, segundo FROM papeletas WHERE categoria_id=?", (cat["id"],)).fetchall()
    nombres = {o["id"]: o["nombre"] for o in cands}
    filas = []
    for o in cands:
        p1 = sum(1 for v in votos if v["primero"] == o["id"])
        p2 = sum(1 for v in votos if v["segundo"] == o["id"])
        filas.append(dict(id=o["id"], fv=o["fv"], nombre=o["nombre"], p1=p1, p2=p2, pts=2 * p1 + p2))
    total_pts = sum(f["pts"] for f in filas)
    for f in filas:
        f["pct"] = f["pts"] * 100 / total_pts if total_pts else 0
    filas.sort(key=lambda f: (-f["pts"], -f["p1"]))  # desempate: más votos de 1er puesto
    tope = filas[0]["pts"] if filas else 0
    empatados = [f for f in filas if tope > 0 and f["pts"] == tope]
    mejor_p1 = max((f["p1"] for f in empatados), default=0)
    ganadores = [f["nombre"] for f in empatados if f["p1"] == mejor_p1]
    desempate = len(empatados) > 1 and len(ganadores) == 1
    papeletas = [(nombres.get(v["primero"], "Voto en blanco"), nombres.get(v["segundo"], "—")) for v in votos]
    random.shuffle(papeletas)  # orden aleatorio: no permite relacionar papeleta con votante
    return dict(nombre=cat["nombre"], estado=ETIQUETA[cat["estado"]], filas=filas, total=len(votos), papeletas=papeletas,
                blancos=sum(1 for v in votos if v["primero"] is None),
                ganadores=ganadores, desempate=desempate, visible=True)


RES_TPL = """{% for r in res %}<div class="box"><h2>{{ r.nombre }} <small>· {{ r.estado }}</small></h2>
{% if not r.visible %}<p>🔒 Los resultados se muestran cuando se cierra la votación de esta categoría.</p>{% elif r.total == 0 %}<p>Sin votos.</p>{% else %}
<p>🏆 {% if not r.ganadores %}Sin ganador{% elif r.ganadores|length > 1 %}Empate entre <b>{{ r.ganadores|join(', ') }}</b> <small>(mismos puntos y mismos votos de 1er puesto)</small>{% else %}Ganador: <b>{{ r.ganadores[0] }}</b>{% if r.desempate %} <small>(empató en puntos; se desempató por más votos de 1er puesto)</small>{% endif %}{% endif %}</p>
{% for f in r.filas %}<p>{{ loop.index }}º {% if f.fv %}<img src="/foto/{{ f.id }}?v={{ f.fv }}" class="ft m"> {% endif %}{{ f.nombre }}: <b>{{ f.pts }} puntos</b> ({{ f.p1 }} primeras × 2 + {{ f.p2 }} segundas × 1) · {{ '%.1f' % f.pct }}%<div class="bar" style="width:{{ f.pct }}%"></div></p>{% endfor %}
<p>{{ r.total }} votos emitidos (los porcentajes son sobre el total de puntos)</p>
<details><summary>Ver las {{ r.total }} papeletas (en orden aleatorio)</summary><ol>{% for a, b in r.papeletas %}<li>1ª: {{ a }} · 2ª: {{ b }}</li>{% endfor %}</ol></details>{% endif %}</div>{% endfor %}"""


@app.route("/admin/resultados")
@requiere_admin
def resultados():
    con = db()
    res = [datos_categoria(con, c) for c in con.execute("SELECT * FROM cats ORDER BY id").fetchall()]
    return pagina("Resultados", """<h1>Resultados</h1><p><a class="b" href="/admin">← Panel</a> <a class="g b" href="/admin/exportar">⬇ Descargar todo (CSV)</a></p>
{% if not res %}<p>Todavía no hay categorías.</p>{% endif %}""" + RES_TPL, res=res)


@app.route("/admin/categoria/<int:cid>")
@requiere_admin
def categoria(cid):
    con = db()
    cat = con.execute("SELECT * FROM cats WHERE id=?", (cid,)).fetchone()
    if not cat:
        return redirect(url_for("admin"))
    asegurar_links(cid)
    base = os.environ.get("BASE_URL", request.host_url).rstrip("/")
    filas = []
    for l in con.execute("SELECT l.token, l.usado, v.nombre, v.celular FROM links l JOIN votantes v ON v.id=l.votante_id "
                         "WHERE l.categoria_id=? ORDER BY l.usado, v.nombre", (cid,)).fetchall():
        link = f"{base}/votar/{l['token']}"
        msg = f"Hola {l['nombre']}! Ya podés votar en la categoría «{cat['nombre']}». Tu link personal (un solo uso): {link}"
        wa = f"https://wa.me/{numero_wa(l['celular'])}?text={quote(msg)}" if l["celular"] else ""
        filas.append(dict(nombre=l["nombre"], usado=l["usado"], link=link, wa=wa))
    cands = con.execute("SELECT id, categoria_id, nombre, vinculo, length(foto) AS fv FROM cands WHERE categoria_id=? ORDER BY id", (cid,)).fetchall()
    abierta = cat["estado"] == "abierta"
    nombres = sorted({f["nombre"] for f in filas})
    quien = {o["id"]: [n for n in nombres if es_el_mismo(o, n)] for o in cands}
    # Nombre de pareja con una sola persona marcada: la otra podría votarse.
    incompletas = {o["id"] for o in cands if parece_pareja(o) and len(quien[o["id"]]) == 1}
    faltan = sin_vincular(cands, nombres)
    return pagina("Categoría", """<p><a class="b" href="/admin">← Panel</a></p><h1>{{ cat.nombre }}</h1>
<p>{{ et[cat.estado] }}
{% if cat.estado != 'cerrada' %}<form method="post" action="/admin/categoria/{{ cat.id }}/estado" style="display:inline" onsubmit="return confirm('{{ '¿Cerrar esta votación? Después no se puede reabrir, y recién ahí vas a poder ver los resultados.' if abierta else '¿Abrir la votación? Las opciones quedan bloqueadas.' }}')"><button class="{{ 'r' if abierta else 'g' }}">{{ 'Cerrar votación' if abierta else 'Abrir votación' }}</button></form>{% endif %}</p>
<p>Votaron <b>{{ filas|selectattr('usado')|list|length }}</b> de <b>{{ filas|length }}</b> · <a class="g b" href="/admin/exportar/{{ cat.id }}">⬇ Descargar resultados (CSV)</a></p>
""" + RES_TPL + """
<h2>Opciones</h2>
<p><small>Nadie puede votarse a sí mismo: indicá quién es cada nominado en el padrón. En las parejas, marcá a las dos personas. Si los nombres coinciden, se vinculan solos.</small></p>
{% if faltan and cat.estado != 'cerrada' %}<p class="no">⚠ Sin vincular: <b>{{ faltan|join(', ') }}</b>. Si están en el padrón, todavía podrían votarse.</p>{% endif %}
{% for o in cands %}<div class="box" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">{% if o.fv %}<img src="/foto/{{ o.id }}?v={{ o.fv }}" class="ft m">{% endif %}<b>{{ o.nombre }}</b>
{% if cat.estado == 'pendiente' %}<form method="post" action="/admin/candidato/{{ o.id }}/foto" enctype="multipart/form-data" style="max-width:100%"><input type="file" name="foto" accept="image/*" required style="width:auto;max-width:100%"><button class="s">{{ 'Cambiar foto' if o.fv else 'Agregar foto' }}</button></form>
<form method="post" action="/admin/candidato/borrar/{{ o.id }}" style="display:inline"><button class="r s">Quitar</button></form>{% endif %}
{% if cat.estado != 'cerrada' %}<div style="flex-basis:100%"><small>En el padrón: {% if quien[o.id] %}<b>{{ quien[o.id]|join(' + ') }}</b>{% elif o.vinculo == '' %}<b>no está</b>{% else %}<b class="no">⚠ falta indicar</b>{% endif %}</small>
{% if o.id in incompletas %}<br><small class="no">⚠ Parece una pareja y hay una sola persona marcada. Si la otra está en el padrón, marcala también.</small>{% endif %}
<details><summary>{{ 'Cambiar' if quien[o.id] or o.vinculo == '' else 'Indicar' }} quién es</summary>
<form method="post" action="/admin/candidato/{{ o.id }}/vinculo"><small>Si es una pareja o un grupo, marcá a todos.</small>
<div class="pers">{% for n in nombres %}<label><input type="checkbox" name="vinculo" value="{{ n }}"{{ ' checked' if n in quien[o.id] }}> <span>{{ n }}</span></label>{% endfor %}</div>
<button class="s">Guardar</button> <button class="s alt" name="ninguno" value="1">No está en el padrón</button></form></details></div>{% endif %}</div>{% endfor %}
{% if cat.estado != 'pendiente' %}<p><small>🔒 Opciones bloqueadas desde que se abrió la votación.</small></p>{% else %}<form method="post" action="/admin/candidato" enctype="multipart/form-data"><input type="hidden" name="categoria_id" value="{{ cat.id }}">
<input type="text" name="nombre" placeholder="Nueva opción" required><p><small>Foto del nominado (opcional, JPG, PNG o WEBP):</small><input type="file" name="foto" accept="image/*"></p><button>Agregar opción</button></form>{% endif %}
<h2>Links de esta categoría</h2>
<p><small>Cada link sirve solo para votar en «{{ cat.nombre }}», una sola vez. Abrí la votación antes de enviarlos.</small></p>
{% set nf = filas|rejectattr('usado')|list|length %}<p>{% if nf %}<b>Faltan votar: {{ nf }}</b> (aparecen primero){% elif filas %}<b class="ok">✅ Ya votaron todos</b>{% endif %}</p>
<div class="w"><table><tr><th>Votante</th><th>Estado</th><th>Enviar</th></tr>
{% for f in filas %}<tr><td>{{ f.nombre }}</td><td>{{ '✅ votó' if f.usado else '⏳ pendiente' }}</td>
<td>{% if not f.usado %}{% if f.wa %}<a href="{{ f.wa }}" target="_blank">WhatsApp</a>{% else %}<input type="text" value="{{ f.link }}" readonly onclick="this.select()">{% endif %}{% endif %}</td></tr>{% endfor %}</table></div>
<h2>Zona de reinicio</h2>
<form method="post" action="/admin/categoria/{{ cat.id }}/reiniciar" onsubmit="return confirm('¿Borrar los votos de esta categoría y dejarla otra vez sin abrir?')" style="margin:8px 0"><input type="text" name="confirmar" placeholder="Escribí REINICIAR" autocomplete="off" required><button class="r">Reiniciar esta categoría</button></form>
<form method="post" action="/admin/categoria/{{ cat.id }}/borrar" onsubmit="return confirm('¿Quitar esta categoría y sus opciones?')" style="margin:8px 0"><button class="r">Quitar categoría</button></form>
""", cat=cat, cands=cands, filas=filas, abierta=abierta, nombres=nombres, quien=quien, incompletas=incompletas, faltan=faltan, et=ETIQUETA, res=[datos_categoria(con, cat)])


@app.route("/admin/categoria", methods=["POST"])
@requiere_admin
def nueva_categoria():
    if not request.form["nombre"].strip():
        return redirect(url_for("admin"))
    cur = db().execute("INSERT INTO cats (nombre) VALUES (?)", (request.form["nombre"].strip(),))
    db().commit()
    return redirect(url_for("categoria", cid=cur.lastrowid))


@app.route("/admin/categoria/<int:cid>/estado", methods=["POST"])
@requiere_admin
def cambiar_estado(cid):
    c = db().execute("SELECT estado FROM cats WHERE id=?", (cid,)).fetchone()
    nuevo = {"pendiente": "abierta", "abierta": "cerrada"}.get(c["estado"]) if c else None  # cerrada: definitiva
    if nuevo == "abierta" and db().execute("SELECT COUNT(*) c FROM cands WHERE categoria_id=?", (cid,)).fetchone()["c"] < 2:
        return pagina("Faltan opciones", "<h1>Faltan opciones</h1><p>Cargá al menos dos antes de abrir: después quedan bloqueadas.</p><a class='b' href='/admin/categoria/{{ c }}'>Volver</a>", c=cid)
    if nuevo:
        db().execute("UPDATE cats SET estado=? WHERE id=?", (nuevo, cid))
        db().commit()
        if nuevo == "abierta":
            asegurar_links(cid)
    return redirect(request.referrer or url_for("admin"))


@app.route("/admin/categoria/<int:cid>/borrar", methods=["POST"])
@requiere_admin
def borrar_categoria(cid):
    if votos_en(cid):
        return bloqueado(f"/admin/categoria/{cid}")
    for t, col in (("links", "categoria_id"), ("cands", "categoria_id"), ("cats", "id")):
        db().execute(f"DELETE FROM {t} WHERE {col}=?", (cid,))
    db().commit()
    return redirect(url_for("admin"))


def copiar_base(ruta):
    destino = sqlite3.connect(ruta)
    db().backup(destino)
    destino.execute("DELETE FROM intentos")
    destino.commit()
    destino.execute("VACUUM")  # reescribe el archivo: tampoco queda el orden físico de los votos
    destino.close()


def confirmar_reinicio(volver):
    """Exige escribir REINICIAR y guarda una copia antes de borrar. None = se puede seguir."""
    if request.form.get("confirmar", "").strip().upper() != "REINICIAR":
        return pagina("Sin cambios", "<h1>No se borró nada</h1><p>Para confirmar tenés que escribir REINICIAR.</p><a class='b' href='{{ v }}'>Volver</a>", v=volver)
    copiar_base(f"{DB}.antes-de-reiniciar-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.db")
    return None


@app.route("/admin/categoria/<int:cid>/reiniciar", methods=["POST"])
@requiere_admin
def reiniciar_categoria(cid):
    aviso = confirmar_reinicio(f"/admin/categoria/{cid}")
    if aviso:
        return aviso
    db().execute("DELETE FROM papeletas WHERE categoria_id=?", (cid,))
    db().execute("UPDATE links SET usado=0 WHERE categoria_id=?", (cid,))
    db().execute("UPDATE cats SET estado='pendiente' WHERE id=?", (cid,))
    db().commit()
    return redirect(url_for("categoria", cid=cid))


def procesar_foto(archivo):
    """(bytes, tipo) de la foto subida; (None, None) si no se subió ninguna; ValueError si no sirve."""
    if not archivo or not archivo.filename:
        return None, None
    crudo = archivo.read()
    es_jpg, es_png = crudo[:3] == b"\xff\xd8\xff", crudo[:4] == b"\x89PNG"
    es_webp = crudo[:4] == b"RIFF" and crudo[8:12] == b"WEBP"
    if not (es_jpg or es_png or es_webp):
        raise ValueError("formato")
    try:
        from PIL import Image, ImageOps
    except ImportError:  # sin Pillow se guarda tal cual, con tope de tamaño
        if len(crudo) > 1_500_000:
            raise ValueError("tamaño")
        return crudo, ("image/jpeg" if es_jpg else "image/png" if es_png else "image/webp")
    try:
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(crudo))).convert("RGBA")
        fondo = Image.new("RGB", im.size, "white")
        fondo.paste(im, mask=im.split()[-1])
        fondo.thumbnail((800, 800))  # achica la foto para que la base de datos no crezca
        out = io.BytesIO()
        fondo.save(out, "JPEG", quality=85)
        return out.getvalue(), "image/jpeg"
    except Exception:
        raise ValueError("imagen")


def foto_invalida(cid):
    return pagina("Foto no válida", "<h1>No se pudo usar esa imagen</h1><p>Subí una foto en formato JPG, PNG o WEBP (hasta 1,5 MB).</p><a class='b' href='/admin/categoria/{{ c }}'>Volver</a>", c=cid)


@app.route("/foto/<int:oid>")
def foto(oid):
    r = db().execute("SELECT c.foto, c.foto_tipo, k.estado FROM cands c JOIN cats k ON k.id=c.categoria_id WHERE c.id=?", (oid,)).fetchone()
    oculta = r and r["estado"] == "pendiente"  # los nominados no se espían antes de abrir
    if not r or not r["foto"] or (oculta and session.get("admin") is not True):
        return "", 404
    return Response(r["foto"], mimetype=r["foto_tipo"], headers={"Cache-Control": "no-store" if oculta else "public, max-age=86400"})


@app.route("/admin/candidato/<int:oid>/vinculo", methods=["POST"])
@requiere_admin
def vincular(oid):
    o = db().execute("SELECT c.categoria_id, k.estado FROM cands c JOIN cats k ON k.id=c.categoria_id WHERE c.id=?", (oid,)).fetchone()
    if not o:
        return redirect(url_for("admin"))
    if o["estado"] != "cerrada":
        padron = {v["nombre"] for v in db().execute("SELECT nombre FROM votantes")}
        elegidos = [n for n in dict.fromkeys(request.form.getlist("vinculo")) if n in padron]
        if "ninguno" in request.form:
            elegidos = []
        elif not elegidos:
            return pagina("Falta marcar", "<h1>No marcaste a nadie</h1><p>Marcá al menos una persona, o usá «No está en el padrón».</p><a class='b' href='/admin/categoria/{{ c }}'>Volver</a>", c=o["categoria_id"])
        db().execute("UPDATE cands SET vinculo=? WHERE id=?", ("\n".join(elegidos), oid))
        db().commit()
    return redirect(url_for("categoria", cid=o["categoria_id"]))


@app.route("/admin/candidato/<int:oid>/foto", methods=["POST"])
@requiere_admin
def cambiar_foto(oid):
    o = db().execute("SELECT categoria_id FROM cands WHERE id=?", (oid,)).fetchone()
    if not o:
        return redirect(url_for("admin"))
    aviso = opciones_fijas(o["categoria_id"])
    if aviso:
        return aviso
    try:
        imagen, tipo = procesar_foto(request.files.get("foto"))
    except ValueError:
        return foto_invalida(o["categoria_id"])
    if imagen:
        db().execute("UPDATE cands SET foto=?, foto_tipo=? WHERE id=?", (imagen, tipo, oid))
        db().commit()
    return redirect(url_for("categoria", cid=o["categoria_id"]))


@app.route("/admin/candidato", methods=["POST"])
@requiere_admin
def nuevo_candidato():
    cid = request.form.get("categoria_id", type=int)
    if cid is None or not request.form["nombre"].strip():
        return redirect(request.referrer or url_for("admin"))
    aviso = opciones_fijas(cid)
    if aviso:
        return aviso
    try:
        imagen, tipo = procesar_foto(request.files.get("foto"))
    except ValueError:
        return foto_invalida(cid)
    db().execute("INSERT INTO cands (categoria_id, nombre, foto, foto_tipo) VALUES (?,?,?,?)", (cid, request.form["nombre"].strip(), imagen, tipo))
    db().commit()
    return redirect(url_for("categoria", cid=cid))


@app.route("/admin/candidato/borrar/<int:oid>", methods=["POST"])
@requiere_admin
def borrar_candidato(oid):
    o = db().execute("SELECT categoria_id FROM cands WHERE id=?", (oid,)).fetchone()
    if not o:
        return redirect(url_for("admin"))
    aviso = opciones_fijas(o["categoria_id"])
    if aviso:
        return aviso
    db().execute("DELETE FROM cands WHERE id=?", (oid,))
    db().commit()
    return redirect(url_for("categoria", cid=o["categoria_id"]))


def alta(nombre, celular, vistos):
    """Agrega un votante sin duplicarlo. Devuelve 'nuevo', 'actualizado', 'igual' o el motivo por el que se omitió."""
    con, nombre, celular = db(), " ".join(nombre.split()), (celular or "").strip()
    clave, tel = normalizar(nombre), numero_wa(celular)
    if clave in vistos:
        return "nombre repetido en esta carga"
    vistos.add(clave)
    mismo = None
    for v in con.execute("SELECT * FROM votantes").fetchall():
        if normalizar(v["nombre"]) == clave:
            mismo = mismo or v
        elif tel and numero_wa(v["celular"]) == tel:
            return f"mismo celular que {v['nombre']}"
    if not mismo:
        con.execute("INSERT INTO votantes (nombre, celular) VALUES (?,?)", (nombre, celular))
        return "nuevo"
    if tel and numero_wa(mismo["celular"]) != tel:  # corrige el número y conserva su link
        con.execute("UPDATE votantes SET celular=? WHERE id=?", (celular, mismo["id"]))
        return "actualizado"
    return "igual"


def cargar_votantes(filas):
    vistos, cuenta, omitidos = set(), {"nuevo": 0, "actualizado": 0, "igual": 0}, []
    for nombre, celular in filas:
        if not nombre.strip():
            omitidos.append(("(sin nombre)", "falta el nombre"))
            continue
        res = alta(nombre, celular, vistos)
        if res in cuenta:
            cuenta[res] += 1
        else:
            omitidos.append((nombre.strip(), res))
    db().commit()
    return pagina("Padrón", """<h1>Padrón actualizado</h1>
<p>Nuevos: <b>{{ c.nuevo }}</b> · Celular corregido: <b>{{ c.actualizado }}</b> · Ya estaban: <b>{{ c.igual }}</b></p>
{% if om %}<p class="no">⚠ No se cargaron. Si son personas distintas, diferenciá el nombre o el celular:</p>
<ul>{% for n, m in om %}<li>{{ n }}: {{ m }}</li>{% endfor %}</ul>{% endif %}
<a class="b" href="/admin">Volver</a>""", c=cuenta, om=omitidos)


@app.route("/admin/padron", methods=["POST"])
@requiere_admin
def cargar_padron():
    crudo = request.files["archivo"].read()
    try:
        try:
            texto = crudo.decode("utf-8-sig")
        except UnicodeDecodeError:  # Excel en español suele guardar en cp1252
            texto = crudo.decode("cp1252")
        primera = texto.splitlines()[0] if texto.strip() else ""
        sep = ";" if primera.count(";") > primera.count(",") else ","  # Excel en español usa ;
        filas = []
        for fila in csv.DictReader(io.StringIO(texto), delimiter=sep):
            f = {k.strip().lower(): (v or "") for k, v in fila.items() if k}
            if f.get("nombre", "").strip():
                filas.append((f["nombre"], f.get("celular", "")))
    except (UnicodeDecodeError, csv.Error):
        return pagina("Archivo no válido", "<h1>No se pudo leer ese archivo</h1><p>Tiene que ser un CSV con columnas nombre,celular. Si es un Excel, guardalo como CSV.</p><a class='b' href='/admin'>Volver</a>"), 400
    return cargar_votantes(filas)


@app.route("/admin/padron/agregar", methods=["POST"])
@requiere_admin
def agregar_votante():
    return cargar_votantes([(request.form["nombre"], request.form.get("celular", ""))])


@app.route("/admin/padron/vaciar", methods=["POST"])
@requiere_admin
def vaciar_padron():
    if votos_en():
        return bloqueado()
    db().execute("DELETE FROM links")
    db().execute("DELETE FROM votantes")
    db().commit()
    return redirect(url_for("admin"))


@app.route("/admin/reiniciar", methods=["POST"])
@requiere_admin
def reiniciar():
    aviso = confirmar_reinicio("/admin")
    if aviso:
        return aviso
    con = db()
    for t in ("links", "votantes", "papeletas"):
        con.execute(f"DELETE FROM {t}")
    con.execute("UPDATE cats SET estado='pendiente'")
    con.commit()
    return redirect(url_for("admin"))


def celda(texto):
    """Un nombre que empieza con = + - @ no se ejecuta como fórmula en Excel."""
    return "'" + texto if texto[:1] in "=+-@\t\r" and texto else texto


def csv_resultados(lista):
    lista = [d for d in lista if d["visible"]]
    if not lista:
        return pagina("No disponible", "<h1>Todavía no hay resultados</h1><p>Se pueden descargar cuando se cierra la votación de la categoría.</p><a class='b' href='/admin'>Volver</a>")
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")  # ";" es lo que abre bien el Excel en español
    w.writerow(["Categoría", "Posición", "Opción", "Puntos", "Votos 1er puesto", "Votos 2do puesto", "Porcentaje", "Ganador"])
    for d in lista:
        for i, f in enumerate(d["filas"], 1):
            gana = f["nombre"] in d["ganadores"]
            marca = ("EMPATE" if len(d["ganadores"]) > 1 else "SÍ") if gana else ""
            w.writerow([celda(d["nombre"]), i, celda(f["nombre"]), f["pts"], f["p1"], f["p2"], f"{f['pct']:.1f}%".replace(".", ","), marca])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=resultados.csv"})


@app.route("/admin/exportar")
@requiere_admin
def exportar_todo():
    con = db()
    return csv_resultados([datos_categoria(con, c) for c in con.execute("SELECT * FROM cats ORDER BY id").fetchall()])


@app.route("/admin/exportar/<int:cid>")
@requiere_admin
def exportar_categoria(cid):
    con = db()
    cat = con.execute("SELECT * FROM cats WHERE id=?", (cid,)).fetchone()
    return csv_resultados([datos_categoria(con, cat)]) if cat else redirect(url_for("admin"))


@app.route("/admin/respaldo")
@requiere_admin
def respaldo():
    if db().execute("SELECT COUNT(*) c FROM cats WHERE estado='abierta'").fetchone()["c"]:
        return pagina("No disponible", "<h1>Hay votaciones abiertas</h1><p>El respaldo incluye los votos, así que se puede descargar cuando todas las categorías estén cerradas o sin abrir.</p><a class='b' href='/admin'>Volver</a>")
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    copiar_base(tmp.name)
    datos = open(tmp.name, "rb").read()
    os.remove(tmp.name)
    return Response(datos, mimetype="application/octet-stream",
                    headers={"Content-Disposition": "attachment; filename=votacion.db"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
