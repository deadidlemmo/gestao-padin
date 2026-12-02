import calendar
import datetime
import hashlib
import io
import json
import os
import smtplib
import ssl
from collections import defaultdict
from datetime import date, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy

# ======== CSRF / Segurança =========
from flask_wtf.csrf import CSRFProtect, generate_csrf
from markupsafe import Markup
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm, mm
from reportlab.pdfgen import canvas
from sqlalchemy import asc, case, func, inspect, literal, or_, text, tuple_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import contains_eager, joinedload, selectinload
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

# ===========================================
# ✅ EXTENSÕES (instância ÚNICA)
# - NÃO faça db = SQLAlchemy(app) em outro lugar
# ===========================================
db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()
csrf = CSRFProtect()

# ===========================================
# Configuração principal do app
# ===========================================
app = Flask(__name__)

# ===========================================
# ProxyFix (Render / reverse proxy)
# ===========================================
from werkzeug.middleware.proxy_fix import ProxyFix

app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

# ===========================================
# (Opcional) Carrega .env em dev/local
# ===========================================
try:
    from dotenv import load_dotenv  # pip install python-dotenv

    load_dotenv()
except Exception:
    pass

# ===========================================
# Normalização PT-BR (títulos / abreviações)
# ===========================================
import re

PT_SMALL_WORDS = {"da", "de", "do", "das", "dos", "e", "d", "del", "della", "di", "du"}
ROMAN = {
    "i",
    "ii",
    "iii",
    "iv",
    "v",
    "vi",
    "vii",
    "viii",
    "ix",
    "x",
    "xi",
    "xii",
    "xiii",
    "xiv",
    "xv",
}


def pt_title(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    s = re.sub(r"\s+", " ", s)
    words = s.split(" ")

    out = []
    for i, w in enumerate(words):
        if not w:
            continue

        wl = w.lower()
        if wl.strip(".") in ROMAN:
            out.append(w.upper())
            continue

        def cap_basic(tok: str) -> str:
            if not tok:
                return tok
            t = tok.lower()
            if i != 0 and t in PT_SMALL_WORDS:
                return t
            return t[0].upper() + t[1:]

        hy_parts = w.split("-")
        hy_done = []
        for part in hy_parts:
            if "'" in part:
                ap = part.split("'")
                ap_done = []
                for j, seg in enumerate(ap):
                    if not seg:
                        ap_done.append(seg)
                        continue
                    seg_l = seg.lower()
                    if (i != 0) and (j == 0) and (seg_l in PT_SMALL_WORDS):
                        ap_done.append(seg_l)
                    else:
                        ap_done.append(seg_l[0].upper() + seg_l[1:])
                hy_done.append("'".join(ap_done))
            else:
                hy_done.append(cap_basic(part))
        out.append("-".join(hy_done))

    return " ".join(out)


def abbr_name(s: str) -> str:
    full = pt_title(s)
    parts = [p for p in full.split() if p]
    if not parts:
        return ""
    first = parts[0]
    initial = ""
    for w in parts[1:]:
        w_clean = w.lower().strip(".")
        if w_clean in PT_SMALL_WORDS:
            continue
        initial = w[0].upper() + "."
        break
    return f"{first} {initial}".strip()


# ===========================================
# Filtros Jinja (defina 1x só)
# ===========================================
@app.template_filter("pt_title")
def _pt_title_filter(value):
    return pt_title(value)


@app.template_filter("abbr_name")
def _abbr_name_filter(value):
    return abbr_name(value)


# ===========================================
# Config básica (Render / Prod / Dev)
# ===========================================
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse


def _is_truthy(v: str) -> bool:
    return str(v or "").strip().lower() in (
        "1",
        "true",
        "t",
        "sim",
        "s",
        "yes",
        "y",
        "on",
    )


IS_RENDER = bool(os.environ.get("RENDER")) or bool(os.environ.get("RENDER_SERVICE_ID"))
ENV_NAME = (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "").strip().lower()
IS_PROD = IS_RENDER or (ENV_NAME == "production")

# ===========================================
# Banco (PostgreSQL)
# ===========================================
db_url = (
    os.environ.get("DATABASE_URL") or os.environ.get("SQLALCHEMY_DATABASE_URI") or ""
).strip()

# ✅ Correção defensiva: se colaram "DATABASE_URL=postgresql://...." como valor
if db_url.startswith("DATABASE_URL="):
    db_url = db_url.split("=", 1)[1].strip()
if db_url.startswith("SQLALCHEMY_DATABASE_URI="):
    db_url = db_url.split("=", 1)[1].strip()

# compatibilidade postgres:// -> postgresql://
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)


def _ensure_sslmode_require(url: str) -> str:
    try:
        p = urlparse(url)
        if p.scheme not in ("postgresql", "postgres"):
            return url

        host = p.hostname or ""
        is_renderish = ("render.com" in host) or host.startswith("dpg-")
        if not is_renderish:
            return url

        qs = dict(parse_qsl(p.query, keep_blank_values=True))
        if "sslmode" not in qs:
            qs["sslmode"] = "require"
            return p._replace(query=urlencode(qs)).geturl()

        return url
    except Exception:
        return url


if db_url:
    db_url = _ensure_sslmode_require(db_url)

# Em produção (Render), não aceita vazio
if not db_url:
    if IS_PROD:
        raise RuntimeError(
            "DATABASE_URL não configurada em produção (Render). "
            "Configure a env var DATABASE_URL com a Internal Database URL do Render."
        )
    # Dev/local: fallback SQLite
    Path("instance").mkdir(parents=True, exist_ok=True)
    db_url = "sqlite:///instance/folgas.db"

app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Engine options (somente Postgres)
if not db_url.startswith("sqlite"):
    pool_recycle = int(os.environ.get("SQLALCHEMY_POOL_RECYCLE", "299"))
    pool_timeout = int(os.environ.get("SQLALCHEMY_POOL_TIMEOUT", "30"))
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": pool_recycle,
        "pool_timeout": pool_timeout,
    }

# ===========================================
# SECRET_KEY / Cookies
# ===========================================
secret_key = (os.environ.get("SECRET_KEY") or "").strip()
if not secret_key:
    if IS_PROD:
        raise RuntimeError(
            "SECRET_KEY não configurada em produção (Render). Configure a env var SECRET_KEY."
        )
    secret_key = "dev-secret-CHANGE-ME"
app.config["SECRET_KEY"] = secret_key

app.config["SESSION_COOKIE_SAMESITE"] = (
    os.environ.get("SESSION_COOKIE_SAMESITE") or "Lax"
).strip()
secure_default = "True" if IS_PROD else "False"
app.config["SESSION_COOKIE_SECURE"] = _is_truthy(
    os.environ.get("SESSION_COOKIE_SECURE", secure_default)
)

# ===========================================
# CSRF
# ===========================================
app.config["WTF_CSRF_ENABLED"] = True
app.config["WTF_CSRF_TIME_LIMIT"] = 60 * 60 * 8
csrf.init_app(app)


@app.context_processor
def inject_csrf_token():
    return dict(
        csrf_token=lambda: generate_csrf(),
        csrf_field=lambda: Markup(
            f'<input type="hidden" name="csrf_token" value="{generate_csrf()}">'
        ),
    )


# ===========================================
# Salt / Links externos
# ===========================================
pwd_salt = (os.environ.get("SECURITY_PASSWORD_SALT") or "").strip()
if not pwd_salt:
    if IS_PROD:
        raise RuntimeError(
            "SECURITY_PASSWORD_SALT não configurada em produção (Render). Configure essa env var."
        )
    pwd_salt = "dev-salt-CHANGE-ME"

app.config["SECURITY_PASSWORD_SALT"] = pwd_salt
app.config["PREFERRED_URL_SCHEME"] = (
    os.environ.get("PREFERRED_URL_SCHEME") or ("https" if IS_PROD else "http")
).strip()

# ===========================================
# Debug de 403 (Render)
# ===========================================
from werkzeug.exceptions import Forbidden


@app.errorhandler(Forbidden)
def _dbg_forbidden(e):
    current_app.logger.warning(
        "403 FORBIDDEN path=%s method=%s scheme=%s xf_proto=%s host=%s remote=%s",
        request.path,
        request.method,
        request.scheme,
        request.headers.get("X-Forwarded-Proto"),
        request.host,
        request.headers.get("X-Forwarded-For") or request.remote_addr,
    )
    return e, 403


import os
from pathlib import Path

# ===========================================
# Config Uploads (TRE persistente)
# - Render Disk: defina UPLOAD_FOLDER=/var/data/uploads/tre
# ===========================================
ALLOWED_EXTENSIONS = {"pdf"}

_raw_env_upload = (os.getenv("UPLOAD_FOLDER") or "").strip()

# defesa: se alguém colar errado tipo "UPLOAD_FOLDER=/var/data/uploads/tre"
if _raw_env_upload.startswith("UPLOAD_FOLDER="):
    _raw_env_upload = _raw_env_upload.split("=", 1)[1].strip()

if _raw_env_upload:
    base_dir = Path(_raw_env_upload)
    # se veio relativo, vira absoluto dentro do projeto
    if not base_dir.is_absolute():
        base_dir = (Path(app.root_path) / base_dir).resolve()
    else:
        base_dir = base_dir.resolve()
else:
    # local/dev: fica dentro do projeto
    base_dir = (Path(app.root_path) / "uploads" / "tre").resolve()

# cria o base
base_dir.mkdir(parents=True, exist_ok=True)

# ✅ FORÇA as subpastas usadas no sistema (evita debug "exists=false")
(base_dir / "tre").mkdir(parents=True, exist_ok=True)
(base_dir / "protocolos" / "agendamentos").mkdir(parents=True, exist_ok=True)

app.config["UPLOAD_FOLDER"] = str(base_dir)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20MB

# ===========================================
# ✅ Inicializa extensões (DEPOIS da config)
# ===========================================
db.init_app(app)
migrate.init_app(app, db)
login_manager.init_app(app)
login_manager.login_view = "login"


# ===========================================
# Healthcheck DB (p/ testar Render)
# ===========================================
@app.get("/__health/db")
def health_db():
    try:
        v = db.session.execute(text("select 1")).scalar()
        return {"ok": True, "db": v}, 200
    except Exception as ex:
        current_app.logger.exception("DB health failed")
        return {"ok": False, "error": str(ex)}, 500


# ===========================================
# Configurações de Email (SMTP)
# ===========================================
SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_USER = "nilcr94@gmail.com"
SMTP_PASS = "etvgjtsfgwfdtuof"  # 🔒 Ideal: usar variável de ambiente!
MAIL_FROM = f"Central da Unidade <{SMTP_USER}>"


# --- Diag rápido de SMTP (opcional) ---
@app.route("/_smtp_diag")
def _smtp_diag():
    ctx = ssl.create_default_context()
    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=25) as s:
            s.ehlo()
            s.starttls(context=ctx)
            s.ehlo()
            s.login(SMTP_USER, SMTP_PASS)
        return "SMTP OK (587/STARTTLS)"
    except smtplib.SMTPAuthenticationError as e:
        return f"SMTP FAIL AUTH (587): {e}", 500
    except Exception as e:
        try:
            with smtplib.SMTP_SSL(SMTP_SERVER, 465, context=ctx, timeout=25) as s:
                s.ehlo()
                s.login(SMTP_USER, SMTP_PASS)
            return "SMTP OK (465/SSL) — fallback"
        except Exception as e2:
            return (
                f"SMTP FAIL: {type(e).__name__}: {e} | Fallback: {type(e2).__name__}: {e2}",
                500,
            )


# ===========================================
# TERMO DE USO — versão vigente
# ===========================================
TERMO_VERSION = "2025-01-15"

# ===========================================
# MODELOS
# ===========================================
import datetime

from flask_login import UserMixin
from sqlalchemy import CheckConstraint, Index

# (assumindo que você já tem db = SQLAlchemy(app))


class User(UserMixin, db.Model):
    __tablename__ = "user"

    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False)
    registro = db.Column(db.String(150), nullable=False, unique=True, index=True)
    email = db.Column(db.String(150), nullable=False, unique=True, index=True)
    senha = db.Column(db.String(256), nullable=False)
    tipo = db.Column(db.String(20), nullable=False)  # funcionario | administrador
    status = db.Column(db.String(20), default="pendente", nullable=False)

    ativo = db.Column(db.Boolean, nullable=False, default=True, index=True)

    tre_total = db.Column(db.Integer, default=0, nullable=False)
    tre_usufruidas = db.Column(db.Integer, default=0, nullable=False)
    cargo = db.Column(db.String(100), nullable=True)

    banco_horas = db.Column(db.Integer, default=0, nullable=False)

    celular = db.Column(db.String(20), nullable=True)
    whatsapp_opt_in = db.Column(db.Boolean, nullable=False, default=False)
    whatsapp_opt_in_at = db.Column(db.DateTime, nullable=True)
    data_nascimento = db.Column(db.Date, nullable=True)

    cpf = db.Column(db.String(14), nullable=False, unique=True, index=True)
    rg = db.Column(db.String(20), nullable=False, unique=True, index=True)
    data_emissao_rg = db.Column(db.Date, nullable=True)
    orgao_emissor = db.Column(db.String(20), nullable=True)

    graduacao = db.Column(db.String(50), nullable=True)

    aceitou_termo = db.Column(db.Boolean, default=False, nullable=False)
    versao_termo = db.Column(db.String(20), default=None)

    agendamentos = db.relationship(
        "Agendamento",
        backref=db.backref("user_funcionario", lazy=True),
        lazy=True,
        foreign_keys="Agendamento.funcionario_id",
        overlaps="funcionario,agendamentos_funcionario",
    )

    eventos_criados = db.relationship(
        "Evento",
        backref=db.backref("criado_por", lazy=True),
        lazy=True,
        foreign_keys="Evento.criado_por_id",
    )

    eventos_vistos = db.relationship(
        "EventoVisto",
        backref=db.backref("usuario", lazy=True),
        lazy=True,
        foreign_keys="EventoVisto.user_id",
        cascade="all, delete-orphan",
    )

    release_reads = db.relationship(
        "ReleaseNoteRead",
        backref=db.backref("usuario", lazy=True),
        lazy=True,
        foreign_keys="ReleaseNoteRead.user_id",
        cascade="all, delete-orphan",
    )

    horarios_trabalho = db.relationship(
        "UserHorarioTrabalho",
        back_populates="usuario",
        lazy=True,
        cascade="all, delete-orphan",
        order_by="UserHorarioTrabalho.vigencia_inicio.desc(), "
        "UserHorarioTrabalho.dia_semana.asc(), "
        "UserHorarioTrabalho.hora_inicio.asc()",
    )


class Agendamento(db.Model):
    __tablename__ = "agendamento"

    id = db.Column(db.Integer, primary_key=True)
    funcionario_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=False, index=True
    )

    status = db.Column(db.String(50), nullable=False, index=True)

    # Dia efetivo da folga / registro (um por dia)
    data = db.Column(db.Date, nullable=False, index=True)

    # Fim do período (ex.: LM), opcional
    data_fim = db.Column(db.Date, nullable=True, index=True)

    # ID do lote (LM por período gera vários registros vinculados)
    lote_id = db.Column(db.String(64), nullable=True, index=True)

    motivo = db.Column(db.String(100), nullable=False)
    tipo_folga = db.Column(db.String(50))

    data_referencia = db.Column(db.Date, nullable=True)

    horas = db.Column(db.Integer, nullable=True)
    minutos = db.Column(db.Integer, nullable=True)

    substituicao = db.Column(db.String(3), nullable=False, default="Não")
    nome_substituto = db.Column(db.String(255), nullable=True)

    conferido = db.Column(db.Boolean, default=False, nullable=False)

    # ✅ NOVO: quando o pedido foi realizado no sistema
    solicitado_em = db.Column(
        db.DateTime,
        default=datetime.datetime.utcnow,
        nullable=False,
        index=True,
    )

    # ✅ NOVO: última atualização do registro
    atualizado_em = db.Column(
        db.DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )

    funcionario = db.relationship(
        "User",
        backref=db.backref("agendamentos_funcionario", lazy=True),
        lazy=True,
        foreign_keys=[funcionario_id],
        overlaps="agendamentos,user_funcionario",
    )

    __table_args__ = (
        Index(
            "ix_agendamento_funcionario_data_status", "funcionario_id", "data", "status"
        ),
        Index("ix_agendamento_lote_data", "lote_id", "data"),
    )


class Folga(db.Model):
    __tablename__ = "folga"

    id = db.Column(db.Integer, primary_key=True)
    funcionario_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=False, index=True
    )
    data = db.Column(db.Date, nullable=False, index=True)
    motivo = db.Column(db.String(50), nullable=False)
    status = db.Column(db.String(50), default="Pendente", nullable=False, index=True)

    funcionario = db.relationship("User", backref=db.backref("folgas", lazy=True))


class BancoDeHoras(db.Model):
    __tablename__ = "banco_de_horas"

    id = db.Column(db.Integer, primary_key=True)
    funcionario_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=False, index=True
    )

    horas = db.Column(db.Integer, nullable=False)
    minutos = db.Column(db.Integer, nullable=False)
    total_minutos = db.Column(db.Integer, default=0, nullable=False)

    data_realizacao = db.Column(db.Date, nullable=False, index=True)
    status = db.Column(
        db.String(50), default="Horas a Serem Deferidas", nullable=False, index=True
    )

    data_criacao = db.Column(
        db.DateTime, default=datetime.datetime.utcnow, nullable=False
    )
    data_atualizacao = db.Column(
        db.DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )

    motivo = db.Column(db.String(40), nullable=True)
    usufruido = db.Column(db.Boolean, default=False, nullable=False)

    funcionario = db.relationship("User", backref="banco_de_horas")


class EsquecimentoPonto(db.Model):
    __tablename__ = "esquecimento_ponto"

    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False)
    registro = db.Column(db.String(150), nullable=False)
    data_esquecimento = db.Column(db.Date, nullable=False, index=True)

    hora_primeira_entrada = db.Column(db.Time, nullable=True)
    hora_primeira_saida = db.Column(db.Time, nullable=True)
    hora_segunda_entrada = db.Column(db.Time, nullable=True)
    hora_segunda_saida = db.Column(db.Time, nullable=True)

    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=False, index=True
    )
    conferido = db.Column(db.Boolean, default=False, nullable=False)
    status = db.Column(db.String(16), nullable=False, server_default="deferido")
    motivo = db.Column(db.Text, nullable=True)

    usuario = db.relationship(
        "User", backref=db.backref("esquecimentos_ponto", lazy=True)
    )
    __table_args__ = (
        CheckConstraint("status IN ('registrado', 'deferido')", name="ck_esquecimento_ponto_status"),
    )


class JustificativaPonto(db.Model):
    __tablename__ = "justificativa_ponto"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    motivo = db.Column(db.String(32), nullable=False)
    descricao = db.Column(db.String(180), nullable=True)
    data = db.Column(db.Date, nullable=False, index=True)
    data_fim = db.Column(db.Date, nullable=True)
    hora_inicio = db.Column(db.Time, nullable=True)
    hora_fim = db.Column(db.Time, nullable=True)
    status = db.Column(db.String(16), nullable=False, default="em_espera", index=True)
    conferido = db.Column(db.Boolean, nullable=False, default=False)
    solicitado_em = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    decidido_em = db.Column(db.DateTime, nullable=True)
    decidido_por_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)

    usuario = db.relationship("User", foreign_keys=[user_id])

    __table_args__ = (
        CheckConstraint("status IN ('em_espera', 'deferido', 'indeferido')", name="ck_just_ponto_status"),
        CheckConstraint("data_fim IS NULL OR data_fim >= data", name="ck_just_ponto_periodo"),
        CheckConstraint("hora_fim > hora_inicio", name="ck_just_ponto_horario"),
    )

    @property
    def intervalo(self):
        if self.hora_inicio is not None and self.hora_fim is not None:
            return f"{self.hora_inicio:%H:%M} às {self.hora_fim:%H:%M}"
        return ""


class TRE(db.Model):
    __tablename__ = "tre"

    id = db.Column(db.Integer, primary_key=True)
    funcionario_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=False, index=True
    )

    dias_folga = db.Column(db.Integer, nullable=False)
    arquivo_pdf = db.Column(db.String(255), nullable=True)

    data_envio = db.Column(
        db.DateTime, default=datetime.datetime.utcnow, nullable=False
    )

    status = db.Column(db.String(20), default="pendente", nullable=False, index=True)
    dias_validados = db.Column(db.Integer, nullable=True)
    parecer_admin = db.Column(db.Text, nullable=True)
    validado_em = db.Column(db.DateTime, nullable=True)
    validado_por_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=True, index=True
    )

    origem = db.Column(
        db.String(20), nullable=False, default="upload", index=True
    )  # upload | admin_ajuste
    descricao = db.Column(db.String(255), nullable=True)

    funcionario = db.relationship(
        "User",
        backref=db.backref("tres", lazy=True),
        foreign_keys=[funcionario_id],
        lazy=True,
    )
    validador = db.relationship(
        "User",
        backref=db.backref("tres_validadas", lazy=True),
        foreign_keys=[validado_por_id],
        lazy=True,
    )


class Evento(db.Model):
    __tablename__ = "evento"

    id = db.Column(db.Integer, primary_key=True)

    nome = db.Column(db.String(150), nullable=False)
    descricao = db.Column(db.Text, nullable=True)

    data_evento = db.Column(db.Date, nullable=False, index=True)

    data_inicio = db.Column(db.Date, nullable=True, index=True)
    data_fim = db.Column(db.Date, nullable=True, index=True)

    hora_inicio = db.Column(db.Time, nullable=True)
    hora_fim = db.Column(db.Time, nullable=True)

    criado_por_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=True, index=True
    )
    ativo = db.Column(db.Boolean, nullable=False, default=True, index=True)
    cor = db.Column(db.String(20), nullable=True)

    criado_em = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)
    atualizado_em = db.Column(
        db.DateTime,
        default=datetime.datetime.utcnow,
        onupdate=datetime.datetime.utcnow,
        nullable=False,
    )

    vistos = db.relationship(
        "EventoVisto",
        backref=db.backref("evento", lazy=True),
        lazy=True,
        foreign_keys="EventoVisto.evento_id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "(data_inicio IS NULL OR data_fim IS NULL) OR (data_fim >= data_inicio)",
            name="ck_evento_periodo_valido",
        ),
        CheckConstraint(
            "(hora_inicio IS NULL OR hora_fim IS NULL) OR (hora_fim >= hora_inicio)",
            name="ck_evento_horario_valido",
        ),
        Index("ix_evento_datas", "data_evento", "data_inicio", "data_fim"),
    )


class EventoVisto(db.Model):
    __tablename__ = "evento_visto"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    evento_id = db.Column(
        db.Integer,
        db.ForeignKey("evento.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    visto_em = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("user_id", "evento_id", name="uq_evento_visto_user_evento"),
        Index("ix_evento_visto_user_evento", "user_id", "evento_id"),
    )


class ReleaseNote(db.Model):
    __tablename__ = "release_note"

    id = db.Column(db.Integer, primary_key=True)

    version = db.Column(db.String(40), nullable=False, index=True)
    title = db.Column(db.String(180), nullable=False)
    body = db.Column(db.Text, nullable=False)
    severity = db.Column(
        db.String(20), nullable=False, default="info"
    )  # info|improvement|fix|breaking

    is_published = db.Column(db.Boolean, nullable=False, default=False, index=True)

    created_by_id = db.Column(
        db.Integer, db.ForeignKey("user.id"), nullable=True, index=True
    )
    created_at = db.Column(
        db.DateTime, default=datetime.datetime.utcnow, nullable=False, index=True
    )

    reads = db.relationship(
        "ReleaseNoteRead",
        backref=db.backref("release", lazy=True),
        lazy=True,
        foreign_keys="ReleaseNoteRead.release_id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "severity IN ('info','improvement','fix','breaking')",
            name="ck_release_note_severity",
        ),
        Index("ix_release_note_pub_created", "is_published", "created_at"),
    )


class ReleaseNoteRead(db.Model):
    __tablename__ = "release_note_read"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    release_id = db.Column(
        db.Integer,
        db.ForeignKey("release_note.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    read_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "release_id", name="uq_release_note_read_user_release"
        ),
        Index("ix_release_note_read_user_release", "user_id", "release_id"),
    )


class AppNotification(db.Model):
    __tablename__ = "app_notification"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    title = db.Column(db.String(180), nullable=False)
    body = db.Column(db.Text, nullable=True)
    level = db.Column(db.String(20), nullable=False, default="info", index=True)
    url = db.Column(db.String(500), nullable=True)

    kind = db.Column(db.String(40), nullable=False, default="system", index=True)
    entity_type = db.Column(db.String(40), nullable=True, index=True)
    entity_id = db.Column(db.Integer, nullable=True, index=True)

    is_read = db.Column(db.Boolean, nullable=False, default=False, index=True)
    is_cleared = db.Column(db.Boolean, nullable=False, default=False, index=True)
    created_at = db.Column(
        db.DateTime, default=datetime.datetime.utcnow, nullable=False, index=True
    )
    read_at = db.Column(db.DateTime, nullable=True)
    cleared_at = db.Column(db.DateTime, nullable=True)

    usuario = db.relationship(
        "User",
        backref=db.backref("app_notifications", lazy=True),
        foreign_keys=[user_id],
        lazy=True,
    )

    __table_args__ = (
        Index("ix_app_notification_user_unread", "user_id", "is_read", "is_cleared"),
        Index("ix_app_notification_entity", "entity_type", "entity_id"),
    )


class FormSubmission(db.Model):
    __tablename__ = "form_submission"

    id = db.Column(db.String(32), primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    endpoint = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)


class UserHorarioTrabalho(db.Model):
    __tablename__ = "user_horario_trabalho"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # 0=segunda, 1=terça, 2=quarta, 3=quinta, 4=sexta, 5=sábado, 6=domingo
    dia_semana = db.Column(db.SmallInteger, nullable=False, index=True)

    hora_inicio = db.Column(db.Time, nullable=False)
    hora_fim = db.Column(db.Time, nullable=False)

    # Quando esse horário passou a valer
    vigencia_inicio = db.Column(db.Date, nullable=False, index=True)

    # Opcional: quando deixou de valer
    vigencia_fim = db.Column(db.Date, nullable=True, index=True)

    ativo = db.Column(db.Boolean, nullable=False, default=True, index=True)
    observacao = db.Column(db.String(255), nullable=True)

    usuario = db.relationship(
        "User",
        back_populates="horarios_trabalho",
    )

    __table_args__ = (
        CheckConstraint(
            "dia_semana >= 0 AND dia_semana <= 6",
            name="ck_uht_dia_semana",
        ),
        CheckConstraint(
            "hora_fim > hora_inicio",
            name="ck_uht_hora_fim_maior",
        ),
        CheckConstraint(
            "(vigencia_fim IS NULL) OR (vigencia_fim >= vigencia_inicio)",
            name="ck_uht_vigencia_valida",
        ),
        Index(
            "ix_uht_user_dia_vigencia",
            "user_id",
            "dia_semana",
            "vigencia_inicio",
            "vigencia_fim",
        ),
    )


# ===========================================
# NOTIFICACOES GLOBAIS (sem nova tabela)
# ===========================================
def _eventos_nao_lidos_query(user_id: int):
    read_exists = (
        db.session.query(EventoVisto.id)
        .filter(
            EventoVisto.user_id == user_id,
            EventoVisto.evento_id == Evento.id,
        )
        .exists()
    )

    data_final = func.coalesce(Evento.data_fim, Evento.data_inicio, Evento.data_evento)

    return (
        Evento.query.filter(Evento.ativo.is_(True))
        .filter(data_final >= date.today())
        .filter(~read_exists)
        .order_by(Evento.criado_em.desc(), Evento.data_evento.asc(), Evento.id.desc())
    )


def _release_notes_nao_lidas_query(user_id: int):
    read_exists = (
        db.session.query(ReleaseNoteRead.id)
        .filter(
            ReleaseNoteRead.user_id == user_id,
            ReleaseNoteRead.release_id == ReleaseNote.id,
        )
        .exists()
    )

    return (
        ReleaseNote.query.filter(ReleaseNote.is_published.is_(True))
        .filter(~read_exists)
        .order_by(ReleaseNote.created_at.desc(), ReleaseNote.id.desc())
    )


def _fmt_notif_date(value):
    if not value:
        return ""
    try:
        if hasattr(value, "hour"):
            return value.strftime("%d/%m/%Y %H:%M")
        return value.strftime("%d/%m/%Y")
    except Exception:
        return str(value)


def _app_notifications_table_available():
    cached = current_app.config.get("_APP_NOTIFICATIONS_TABLE_AVAILABLE")
    if cached is not None:
        return bool(cached)

    try:
        available = inspect(db.engine).has_table(AppNotification.__tablename__)
        current_app.config["_APP_NOTIFICATIONS_TABLE_AVAILABLE"] = bool(available)
        return bool(available)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falha ao verificar tabela app_notification.")
        current_app.config["_APP_NOTIFICATIONS_TABLE_AVAILABLE"] = False
        return False


def _app_notifications_query(user_id: int):
    return (
        AppNotification.query.filter(
            AppNotification.user_id == user_id,
            AppNotification.is_cleared.is_(False),
        )
        .order_by(AppNotification.created_at.desc(), AppNotification.id.desc())
    )


def _queue_user_notification(
    user_id,
    title,
    body=None,
    level="info",
    url=None,
    kind="system",
    entity_type=None,
    entity_id=None,
):
    if not user_id or not title:
        return None

    if not _app_notifications_table_available():
        return None

    note = AppNotification(
        user_id=int(user_id),
        title=str(title)[:180],
        body=(str(body) if body is not None else None),
        level=(level or "info")[:20],
        url=(str(url)[:500] if url else None),
        kind=(kind or "system")[:40],
        entity_type=(entity_type[:40] if entity_type else None),
        entity_id=int(entity_id) if entity_id is not None else None,
    )
    db.session.add(note)
    return note


def _create_user_notification(*args, **kwargs):
    try:
        note = _queue_user_notification(*args, **kwargs)
        if not note:
            return None
        db.session.commit()
        return note
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Falha ao gravar notificacao de usuario.")
        return None


def _notify_admins(
    title,
    body=None,
    level="info",
    url=None,
    kind="admin_alert",
    entity_type=None,
    entity_id=None,
    exclude_user_id=None,
):
    if not _app_notifications_table_available():
        return 0

    try:
        q = User.query.filter(func.lower(func.coalesce(User.tipo, "")) == "administrador")
        if hasattr(User, "ativo"):
            q = q.filter(User.ativo.is_(True))
        if hasattr(User, "status"):
            q = q.filter(User.status == "aprovado")
        if exclude_user_id:
            q = q.filter(User.id != int(exclude_user_id))

        count = 0
        for admin in q.all():
            if _queue_user_notification(
                admin.id,
                title,
                body=body,
                level=level,
                url=url,
                kind=kind,
                entity_type=entity_type,
                entity_id=entity_id,
            ):
                count += 1
        if count:
            db.session.commit()
        return count
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Falha ao notificar administradores.")
        return 0


def _build_header_notifications(user, limit: int = 8):
    if not user or not getattr(user, "is_authenticated", False):
        return [], 0

    items = []
    unread = 0

    if _app_notifications_table_available():
        try:
            app_unread_q = _app_notifications_query(user.id).filter(
                AppNotification.is_read.is_(False)
            )
            unread += app_unread_q.count()

            app_notes = app_unread_q.limit(limit).all()
            for note in app_notes:
                items.append(
                    {
                        "kind": note.kind or "system",
                        "id": note.id,
                        "title": note.title or "Notificacao",
                        "body": note.body or "",
                        "created_at": _fmt_notif_date(note.created_at),
                        "level": note.level or "info",
                        "url": note.url or "#",
                        "read": False,
                        "source": "app",
                    }
                )
        except SQLAlchemyError:
            db.session.rollback()
            current_app.config["_APP_NOTIFICATIONS_TABLE_AVAILABLE"] = False

    remaining = max(limit - len(items), 0)
    event_unread_q = _eventos_nao_lidos_query(user.id)
    unread += event_unread_q.count()

    eventos = event_unread_q.limit(remaining).all() if remaining else []
    for ev in eventos:
        ref_date = ev.data_inicio or ev.data_evento or ev.data_fim
        if ev.data_inicio and ev.data_fim and ev.data_inicio != ev.data_fim:
            when = f"{_fmt_notif_date(ev.data_inicio)} ate {_fmt_notif_date(ev.data_fim)}"
        else:
            when = _fmt_notif_date(ref_date)

        url = url_for("calendario")
        if ref_date:
            url = url_for("calendario", year=ref_date.year, month=ref_date.month)

        items.append(
            {
                "kind": "event",
                "id": ev.id,
                "title": ev.nome or "Evento no calendario",
                "body": when or (ev.descricao or ""),
                "created_at": "Evento",
                "level": "info",
                "url": url,
                "read": False,
                "source": "event",
            }
        )

    if (getattr(user, "tipo", "") or "").strip().lower() == "administrador":
        remaining = max(limit - len(items), 0)
        release_unread_q = _release_notes_nao_lidas_query(user.id)
        unread += release_unread_q.count()
        if remaining:
            notes = release_unread_q.limit(remaining).all()
            severity_level = {
                "info": "info",
                "improvement": "success",
                "fix": "warning",
                "breaking": "danger",
            }
            for note in notes:
                items.append(
                    {
                        "kind": "release",
                        "id": note.id,
                        "title": note.title or "Atualizacao do sistema",
                        "body": f"Versao {note.version}" if note.version else "",
                        "created_at": _fmt_notif_date(note.created_at),
                        "level": severity_level.get(note.severity, "info"),
                        "url": url_for("admin_patch_notes_page"),
                        "read": False,
                        "source": "release",
                    }
                )

    return items, unread


@app.context_processor
def inject_header_notifications():
    try:
        notifications, unread = _build_header_notifications(current_user)
        return {"notifications": notifications, "notif_unread": unread}
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falha ao montar notificacoes do cabecalho.")
        return {"notifications": [], "notif_unread": 0}


def _mark_all_notifications_read(user):
    if not user or not getattr(user, "is_authenticated", False):
        return {"app": 0, "events": 0, "releases": 0}

    marked_app = 0
    if _app_notifications_table_available():
        app_notes = _app_notifications_query(user.id).filter(
            AppNotification.is_read.is_(False)
        ).all()
        now = datetime.datetime.utcnow()
        for note in app_notes:
            note.is_read = True
            note.read_at = now
            marked_app += 1

    marked_events = 0
    for ev in _eventos_nao_lidos_query(user.id).all():
        exists = EventoVisto.query.filter_by(user_id=user.id, evento_id=ev.id).first()
        if not exists:
            db.session.add(EventoVisto(user_id=user.id, evento_id=ev.id))
            marked_events += 1

    marked_releases = 0
    if (getattr(user, "tipo", "") or "").strip().lower() == "administrador":
        for note in _release_notes_nao_lidas_query(user.id).all():
            exists = ReleaseNoteRead.query.filter_by(
                user_id=user.id, release_id=note.id
            ).first()
            if not exists:
                db.session.add(ReleaseNoteRead(user_id=user.id, release_id=note.id))
                marked_releases += 1

    db.session.commit()
    return {"app": marked_app, "events": marked_events, "releases": marked_releases}


def _mark_header_notification_read(user, source, item_id):
    if not user or not getattr(user, "is_authenticated", False):
        return {"app": 0, "events": 0, "releases": 0}

    source = (source or "").strip().lower()
    try:
        item_id = int(item_id)
    except (TypeError, ValueError):
        return {"app": 0, "events": 0, "releases": 0}

    marked = {"app": 0, "events": 0, "releases": 0}

    if source == "app":
        if not _app_notifications_table_available():
            return marked
        note = AppNotification.query.filter_by(id=item_id, user_id=user.id).first()
        if note and not note.is_read:
            note.is_read = True
            note.read_at = datetime.datetime.utcnow()
            marked["app"] = 1

    elif source == "event":
        exists = EventoVisto.query.filter_by(user_id=user.id, evento_id=item_id).first()
        if not exists:
            db.session.add(EventoVisto(user_id=user.id, evento_id=item_id))
            marked["events"] = 1

    elif source == "release":
        if (getattr(user, "tipo", "") or "").strip().lower() == "administrador":
            exists = ReleaseNoteRead.query.filter_by(
                user_id=user.id, release_id=item_id
            ).first()
            if not exists:
                db.session.add(ReleaseNoteRead(user_id=user.id, release_id=item_id))
                marked["releases"] = 1

    if any(marked.values()):
        db.session.commit()

    return marked


def _clear_notifications(user):
    if not user or not getattr(user, "is_authenticated", False):
        return {"app": 0, "events": 0, "releases": 0}

    marked = _mark_all_notifications_read(user)

    cleared_app = 0
    if _app_notifications_table_available():
        now = datetime.datetime.utcnow()
        app_notes = _app_notifications_query(user.id).filter(
            AppNotification.is_cleared.is_(False)
        ).all()
        for note in app_notes:
            note.is_read = True
            note.read_at = note.read_at or now
            note.is_cleared = True
            note.cleared_at = now
            cleared_app += 1
        if cleared_app:
            db.session.commit()

    marked["app_cleared"] = cleared_app
    return marked


def _notification_category(kind):
    kind_norm = (kind or "").strip().lower()
    if kind_norm.startswith("agendamento_"):
        return "agendamentos", "Agendamentos"
    if kind_norm.startswith("banco_horas_"):
        return "banco_horas", "Banco de Horas"
    if kind_norm.startswith("tre_"):
        return "tre", "TRE"
    if kind_norm in ("event", "release"):
        return kind_norm, "Sistema"
    return "sistema", "Sistema"


def _notification_kind_label(kind):
    labels = {
        "agendamento_criado": "Agendamento criado",
        "agendamento_pendente": "Agendamento pendente",
        "agendamento_deferido": "Agendamento deferido",
        "agendamento_indeferido": "Agendamento indeferido",
        "banco_horas_criado": "Banco de Horas cadastrado",
        "banco_horas_pendente": "Banco de Horas pendente",
        "banco_horas_deferido": "Banco de Horas deferido",
        "banco_horas_indeferido": "Banco de Horas indeferido",
        "tre_criada": "TRE enviada",
        "tre_pendente": "TRE pendente",
        "tre_deferida": "TRE deferida",
        "tre_indeferida": "TRE indeferida",
        "tre_ajuste_admin": "Ajuste de TRE",
        "system": "Sistema",
        "admin_alert": "Alerta administrativo",
    }
    kind_norm = (kind or "system").strip().lower()
    return labels.get(kind_norm, kind_norm.replace("_", " ").title())


def _safe_notifications_next(default_endpoint="notifications_page"):
    default_url = url_for(default_endpoint)
    next_url = (
        request.form.get("next")
        or request.args.get("next")
        or request.referrer
        or default_url
    )
    next_url = str(next_url or "").strip()
    if next_url.startswith("/") and not next_url.startswith("//"):
        return next_url
    return default_url


def _notification_to_view(note):
    category, category_label = _notification_category(note.kind)
    return {
        "id": note.id,
        "title": note.title or "Notificacao",
        "body": note.body or "",
        "level": note.level or "info",
        "url": note.url or "",
        "kind": note.kind or "system",
        "kind_label": _notification_kind_label(note.kind),
        "category": category,
        "category_label": category_label,
        "is_read": bool(note.is_read),
        "is_cleared": bool(note.is_cleared),
        "created_at": note.created_at,
        "created_at_label": _fmt_notif_date(note.created_at),
        "read_at_label": _fmt_notif_date(note.read_at),
        "cleared_at_label": _fmt_notif_date(note.cleared_at),
    }


@app.route("/notifications", methods=["GET"])
@login_required
def notifications_page():
    status = (request.args.get("status") or "all").strip().lower()
    tipo = (request.args.get("tipo") or "todos").strip().lower()
    level = (request.args.get("level") or "todos").strip().lower()
    busca = (request.args.get("q") or "").strip()
    page = request.args.get("page", default=1, type=int) or 1
    if page < 1:
        page = 1

    status_options = {
        "all": "Todas",
        "unread": "Nao lidas",
        "read": "Lidas",
        "archived": "Arquivadas",
    }
    tipo_options = {
        "todos": "Todos os tipos",
        "agendamentos": "Agendamentos",
        "banco_horas": "Banco de Horas",
        "tre": "TRE",
        "sistema": "Sistema",
    }
    level_options = {
        "todos": "Todos os niveis",
        "info": "Informativas",
        "success": "Deferidas",
        "warning": "Pendentes",
        "danger": "Indeferidas",
    }

    if status not in status_options:
        status = "all"
    if tipo not in tipo_options:
        tipo = "todos"
    if level not in level_options:
        level = "todos"

    table_available = _app_notifications_table_available()
    if not table_available:
        return render_template(
            "notifications.html",
            table_available=False,
            notes=[],
            pagination=None,
            stats={"total": 0, "unread": 0, "read": 0, "archived": 0},
            status=status,
            tipo=tipo,
            level=level,
            busca=busca,
            status_options=status_options,
            tipo_options=tipo_options,
            level_options=level_options,
        )

    base_q = AppNotification.query.filter(AppNotification.user_id == current_user.id)

    stats = {
        "total": base_q.count(),
        "unread": base_q.filter(AppNotification.is_read.is_(False)).count(),
        "read": base_q.filter(
            AppNotification.is_read.is_(True),
            AppNotification.is_cleared.is_(False),
        ).count(),
        "archived": base_q.filter(AppNotification.is_cleared.is_(True)).count(),
    }

    q = base_q
    if status == "unread":
        q = q.filter(AppNotification.is_read.is_(False))
    elif status == "read":
        q = q.filter(
            AppNotification.is_read.is_(True),
            AppNotification.is_cleared.is_(False),
        )
    elif status == "archived":
        q = q.filter(AppNotification.is_cleared.is_(True))

    if tipo == "agendamentos":
        q = q.filter(AppNotification.kind.ilike("agendamento_%"))
    elif tipo == "banco_horas":
        q = q.filter(AppNotification.kind.ilike("banco_horas_%"))
    elif tipo == "tre":
        q = q.filter(AppNotification.kind.ilike("tre_%"))
    elif tipo == "sistema":
        q = q.filter(
            ~AppNotification.kind.ilike("agendamento_%"),
            ~AppNotification.kind.ilike("banco_horas_%"),
            ~AppNotification.kind.ilike("tre_%"),
        )

    if level != "todos":
        q = q.filter(AppNotification.level == level)

    if busca:
        like = f"%{busca}%"
        q = q.filter(
            or_(
                AppNotification.title.ilike(like),
                AppNotification.body.ilike(like),
                AppNotification.kind.ilike(like),
            )
        )

    pagination = q.order_by(
        AppNotification.created_at.desc(), AppNotification.id.desc()
    ).paginate(page=page, per_page=12, error_out=False)

    notes = [_notification_to_view(note) for note in pagination.items]

    return render_template(
        "notifications.html",
        table_available=True,
        notes=notes,
        pagination=pagination,
        stats=stats,
        status=status,
        tipo=tipo,
        level=level,
        busca=busca,
        status_options=status_options,
        tipo_options=tipo_options,
        level_options=level_options,
    )


@app.route("/notifications/mark_all_read", methods=["POST"])
@login_required
def notifications_mark_all_read():
    try:
        marked = _mark_all_notifications_read(current_user)
        return jsonify({"ok": True, "marked": marked, "unread": 0})
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falha ao marcar notificacoes como lidas.")
        return jsonify({"ok": False, "error": "Falha ao atualizar notificacoes."}), 500


@app.route("/notifications/header_item_read", methods=["POST"])
@login_required
def notifications_header_item_read():
    try:
        data = request.get_json(silent=True) or request.form
        marked = _mark_header_notification_read(
            current_user, data.get("source"), data.get("id")
        )
        _, unread = _build_header_notifications(current_user)
        return jsonify({"ok": True, "marked": marked, "unread": unread})
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falha ao marcar notificacao do sino como lida.")
        return jsonify({"ok": False, "error": "Falha ao atualizar notificacao."}), 500


@app.route("/notifications/clear", methods=["POST"])
@login_required
def notifications_clear():
    try:
        marked = _clear_notifications(current_user)
        return jsonify({"ok": True, "marked": marked, "unread": 0})
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falha ao limpar notificacoes.")
        return jsonify({"ok": False, "error": "Falha ao limpar notificacoes."}), 500


# ===========================================
# E-MAIL — Função genérica (corrigida e robusta)
# ===========================================
@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
@login_required
def notification_mark_read(notification_id):
    if not _app_notifications_table_available():
        flash("Notificacoes ainda nao estao disponiveis.", "warning")
        return redirect(url_for("notifications_page"))

    note = AppNotification.query.filter_by(
        id=notification_id, user_id=current_user.id
    ).first_or_404()

    try:
        if not note.is_read:
            note.is_read = True
            note.read_at = datetime.datetime.utcnow()
            db.session.commit()

        next_url = _safe_notifications_next()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True, "next": next_url})
        return redirect(next_url)
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Falha ao marcar notificacao %s como lida.", notification_id
        )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": False}), 500
        flash("Nao foi possivel atualizar a notificacao.", "danger")
        return redirect(url_for("notifications_page"))


@app.route("/notifications/<int:notification_id>/archive", methods=["POST"])
@login_required
def notification_archive(notification_id):
    if not _app_notifications_table_available():
        flash("Notificacoes ainda nao estao disponiveis.", "warning")
        return redirect(url_for("notifications_page"))

    note = AppNotification.query.filter_by(
        id=notification_id, user_id=current_user.id
    ).first_or_404()

    try:
        now = datetime.datetime.utcnow()
        note.is_read = True
        note.read_at = note.read_at or now
        note.is_cleared = True
        note.cleared_at = now
        db.session.commit()

        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True})
        return redirect(_safe_notifications_next())
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falha ao arquivar notificacao %s.", notification_id)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": False}), 500
        flash("Nao foi possivel arquivar a notificacao.", "danger")
        return redirect(url_for("notifications_page"))


def enviar_email(destinatario, assunto, mensagem_html, mensagem_texto=None):
    """
    Envia um e-mail via Gmail:
      - 587 + STARTTLS (padrão), com fallback para 465/SSL
      - Envelope sender = SMTP_USER (sem 'Display Name')
      - Header From = MAIL_FROM (com nome amigável)
    Lança exceção em falha.
    """
    if not destinatario:
        raise ValueError("destinatario vazio")

    msg = MIMEMultipart("alternative")
    msg["From"] = MAIL_FROM
    msg["To"] = destinatario
    msg["Subject"] = assunto or "(sem assunto)"

    if not mensagem_texto:
        mensagem_texto = (
            "Por favor, visualize este e-mail em um cliente que suporte HTML."
        )

    msg.attach(MIMEText(mensagem_texto, "plain", "utf-8"))
    msg.attach(MIMEText(mensagem_html or "", "html", "utf-8"))

    ctx = ssl.create_default_context()

    # Tentativa 1: 587 + STARTTLS
    try:
        current_app.logger.info(
            "SMTP[TLS587] host=%s port=%s user=%s from=%s",
            SMTP_SERVER,
            SMTP_PORT,
            SMTP_USER,
            MAIL_FROM,
        )
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=25) as server:
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
            server.login(SMTP_USER, SMTP_PASS)
            # Envelope sender precisa ser o e-mail puro, sem display name
            server.sendmail(SMTP_USER, [destinatario], msg.as_string())
            return
    except smtplib.SMTPAuthenticationError as e:
        # Falha de autenticação (535, etc.) — não adianta fallback
        current_app.logger.error("SMTP auth error (587/TLS): %s", e)
        raise
    except Exception as e:
        # Timeout, network reset, etc. — tenta 465/SSL
        current_app.logger.warning("SMTP 587/TLS falhou, tentando 465/SSL: %s", e)

    # Tentativa 2: 465 + SSL
    with smtplib.SMTP_SSL(SMTP_SERVER, 465, context=ctx, timeout=25) as server:
        current_app.logger.info(
            "SMTP[SSL465] host=%s port=%s user=%s from=%s",
            SMTP_SERVER,
            465,
            SMTP_USER,
            MAIL_FROM,
        )
        server.ehlo()
        server.login(SMTP_USER, SMTP_PASS)
        server.sendmail(SMTP_USER, [destinatario], msg.as_string())


# ===========================================
# BOTBOT — WhatsApp / Telegram
# ===========================================
# Segurança: não deixe appKey/authKey hardcoded no app.py.
# Configure estas variáveis no Render ou no .env local:
#   BOTBOT_APP_KEY
#   BOTBOT_AUTH_KEY
#   BOTBOT_SEND_TEXT_URL=https://botbot.chat/api/v2/sendText
#   BOTBOT_ENABLED=true
#   BOTBOT_REQUIRE_OPT_IN=true
#   BOTBOT_GENERIC_MESSAGES=true
#   BOTBOT_PORTAL_URL=https://seu-sistema.onrender.com
BOTBOT_SEND_TEXT_URL = os.getenv(
    "BOTBOT_SEND_TEXT_URL",
    "https://botbot.chat/api/v2/sendText",
).strip()
BOTBOT_APP_KEY = os.getenv("BOTBOT_APP_KEY", "").strip()
BOTBOT_AUTH_KEY = os.getenv("BOTBOT_AUTH_KEY", "").strip()
BOTBOT_ENABLED = _is_truthy(os.getenv("BOTBOT_ENABLED", "true"))
BOTBOT_REQUIRE_OPT_IN = _is_truthy(os.getenv("BOTBOT_REQUIRE_OPT_IN", "true"))
BOTBOT_GENERIC_MESSAGES = _is_truthy(os.getenv("BOTBOT_GENERIC_MESSAGES", "true"))
BOTBOT_PORTAL_URL = os.getenv("BOTBOT_PORTAL_URL", "").strip()


def normalizar_celular_botbot(celular):
    """
    Converte números cadastrados no perfil para o formato aceito pelo BotBot/WhatsApp:
    5513999999999.

    Aceita exemplos como:
      - (13) 99999-9999
      - 13 99999-9999
      - 5513999999999
    """
    numero = re.sub(r"\D+", "", str(celular or ""))

    if not numero:
        return None

    # Remove zeros à esquerda, caso o cadastro venha como 013...
    numero = numero.lstrip("0")

    # Já veio com DDI do Brasil.
    if numero.startswith("55") and len(numero) in (12, 13):
        return numero

    # Veio como DDD + telefone.
    if len(numero) in (10, 11):
        return "55" + numero

    current_app.logger.warning("BotBot: celular em formato inválido: %s", celular)
    return None


def montar_mensagem_botbot_generica(usuario):
    nome = (getattr(usuario, "nome", None) or "").strip()
    primeiro_nome = nome.split()[0] if nome else "servidor(a)"

    texto = (
        f"Olá, {primeiro_nome}.\n\n"
        "Há uma atualização sobre uma solicitação sua no Portal do Servidor.\n"
        "Acesse o sistema para consultar os detalhes com segurança."
    )

    if BOTBOT_PORTAL_URL:
        texto += f"\n\nPortal: {BOTBOT_PORTAL_URL}"

    texto += "\n\n_Mensagem automática do Portal do Servidor._"
    return texto


def enviar_botbot_texto(usuario, mensagem):
    """
    Envia uma mensagem de texto via BotBot.

    Importante:
      - Nunca derruba o fluxo principal do sistema.
      - Se falhar, apenas registra log e retorna False.
      - Usa o campo User.celular como destinatário.
    """
    if not BOTBOT_ENABLED:
        return False

    if BOTBOT_REQUIRE_OPT_IN and not bool(getattr(usuario, "whatsapp_opt_in", False)):
        current_app.logger.info(
            "BotBot não enviado: usuário %s sem aceite para WhatsApp.",
            getattr(usuario, "id", None),
        )
        return False

    telefone = normalizar_celular_botbot(getattr(usuario, "celular", None))
    if not telefone:
        current_app.logger.warning(
            "BotBot não enviado: usuário %s sem celular válido.",
            getattr(usuario, "id", None),
        )
        return False

    if not BOTBOT_APP_KEY or not BOTBOT_AUTH_KEY:
        current_app.logger.warning(
            "BotBot não enviado: configure BOTBOT_APP_KEY e BOTBOT_AUTH_KEY."
        )
        return False

    texto = str(mensagem or "").strip()
    if not texto:
        current_app.logger.warning("BotBot não enviado: mensagem vazia.")
        return False
    if BOTBOT_GENERIC_MESSAGES:
        texto = montar_mensagem_botbot_generica(usuario)

    payload = {
        "to": telefone,
        "typingDelay": 1,
        "queue": True,
        "delay": 0,
        "message": texto[:3500],
    }

    req_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    try:
        from urllib.error import HTTPError, URLError
        from urllib.request import Request, urlopen

        req = Request(
            BOTBOT_SEND_TEXT_URL,
            data=req_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "appKey": BOTBOT_APP_KEY,
                "authKey": BOTBOT_AUTH_KEY,
            },
        )

        with urlopen(req, timeout=15) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", errors="replace")

        if status >= 400:
            current_app.logger.warning(
                "BotBot falhou status=%s body=%s",
                status,
                body[:500],
            )
            return False

        current_app.logger.info(
            "BotBot enviado com sucesso para usuário_id=%s telefone=%s",
            getattr(usuario, "id", None),
            telefone,
        )
        return True

    except HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        current_app.logger.warning(
            "BotBot HTTPError status=%s body=%s",
            getattr(e, "code", None),
            body[:500],
        )
        return False
    except URLError as e:
        current_app.logger.warning("BotBot URLError: %s", e)
        return False
    except Exception:
        current_app.logger.exception("Erro inesperado ao enviar BotBot.")
        return False


# ===== Helpers de TERMO =====
def _tem_termo_vigente(user) -> bool:
    return bool(user) and (user.versao_termo or "").strip() == TERMO_VERSION


# ===========================================
# Middlewares de segurança e CSRF
# ===========================================
@app.route("/csrf-token", methods=["GET"])
def get_csrf_token():
    token = generate_csrf()
    resp = jsonify({"csrf_token": token})
    resp.set_cookie("csrf_token", token, samesite="Lax", secure=False, httponly=False)
    return resp


from urllib.parse import urlparse


@app.before_request
def _enforce_same_origin_on_unsafe():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        referer = request.headers.get("Referer")
        host = request.host_url.rstrip("/")
        if origin and not origin.startswith(host):
            abort(403)
        if referer:
            parsed = urlparse(referer)
            ref = f"{parsed.scheme}://{parsed.netloc}"
            if not ref.startswith(request.host_url.rstrip("/")):
                abort(403)


@app.after_request
def _set_security_headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# Garante um cookie csrf_token disponível para front-end (AJAX)
@app.after_request
def _ensure_csrf_cookie(resp):
    try:
        token = generate_csrf()
        resp.set_cookie(
            "csrf_token", token, samesite="Lax", secure=False, httponly=False
        )
    except Exception:
        pass
    return resp


@app.before_request
def _require_terms_acceptance():
    try:
        is_auth = getattr(current_user, "is_authenticated", False)
    except Exception:
        is_auth = False

    if not is_auth:
        return

    endpoint = (request.endpoint or "").lower()
    rotas_livres = {
        "login",
        "logout",
        "termo_uso",
        "aceitar_termo",
        "get_csrf_token",
        "recuperar_senha",
        "redefinir_senha",
        "static",
        "_smtp_diag",
    }
    if endpoint in rotas_livres:
        return

    if _tem_termo_vigente(current_user):
        return

    try:
        if current_user.aceitou_termo:
            current_user.aceitou_termo = False
            db.session.commit()
    except Exception:
        db.session.rollback()

    return redirect(url_for("termo_uso"))


# ===========================================
# Protecao persistente para formularios que criam lancamentos.
# A chave e o lancamento devem ser confirmados na mesma transacao.
# ===========================================
_SUBMISSION_ENDPOINTS = {
    "agendar": "minhas_justificativas",
    "relatar_esquecimento": "minhas_justificativas",
    "justificar_ponto": "minhas_justificativas",
}
_ENDPOINTS_FORMULARIO_PONTO = {"agendar", "justificar_ponto", "relatar_esquecimento"}


def _voltar_ao_formulario_ponto(motivo=None):
    endpoint = "justificar_ponto" if request.endpoint == "relatar_esquecimento" else request.endpoint
    return redirect(url_for(endpoint, motivo=motivo), code=303)


def _submission_serializer():
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(app.secret_key, salt="form-submission-v1")


def _new_submission_token():
    import secrets

    return _submission_serializer().dumps(
        {"id": secrets.token_hex(16), "user_id": current_user.id, "endpoint": request.endpoint}
    )


@app.context_processor
def inject_submission_token():
    return {"submission_token": _new_submission_token}


@app.before_request
def _validate_submission_token():
    if (
        request.method != "POST"
        or request.endpoint not in _SUBMISSION_ENDPOINTS
        or not current_user.is_authenticated
    ):
        return

    from itsdangerous import BadData

    try:
        payload = _submission_serializer().loads(
            request.form.get("submission_token", ""), max_age=60 * 60 * 8
        )
        if (
            not isinstance(payload, dict)
            or payload.get("user_id") != current_user.id
            or payload.get("endpoint") != request.endpoint
            or not re.fullmatch(r"[0-9a-f]{32}", str(payload.get("id", "")))
        ):
            raise BadData("Invalid submission token")
    except BadData:
        if request.endpoint in {"agendar", "justificar_ponto"}:
            flash("Este formulário expirou. Confira os dados e envie novamente.", "danger")
            return _render_agendar_ponto(), 400
        flash("Este formulário expirou. Confira os dados e envie novamente.", "warning")
        return redirect(url_for(request.endpoint), code=303)

    g.submission_id = payload["id"]
    if db.session.get(FormSubmission, g.submission_id) is not None:
        flash("Este envio já foi recebido. Confira o registro na consulta.", "info")
        if request.endpoint in _ENDPOINTS_FORMULARIO_PONTO:
            motivo = "ESQUECIMENTO" if request.endpoint == "relatar_esquecimento" else request.form.get("motivo")
            return _voltar_ao_formulario_ponto(motivo)
        return redirect(url_for(_SUBMISSION_ENDPOINTS[request.endpoint]), code=303)


def _claim_form_submission():
    """Reserva a chave antes do INSERT; rollback libera tentativas que falharam."""
    submission_id = g.submission_id
    db.session.add(
        FormSubmission(
            id=submission_id, user_id=current_user.id, endpoint=request.endpoint
        )
    )
    try:
        # A PK unica serializa duas requisicoes concorrentes, inclusive entre workers.
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        if db.session.get(FormSubmission, submission_id) is None:
            raise
        flash("Este envio já foi recebido. Confira o registro na consulta.", "info")
        return False
    return True


# ===========================================
# AUTENTICAÇÃO / TERMO
# ===========================================
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form["email"]
        senha = request.form["password"]
        user = User.query.filter_by(email=email).first()

        if user and check_password_hash(user.senha, senha):
            if user.status == "pendente":
                flash(
                    "Seu registro está pendente de aprovação. Por favor, aguarde a confirmação do administrador.",
                    "warning",
                )
                return render_template("login.html")
            elif user.status == "rejeitado":
                flash("Seu acesso foi recusado. Contate um administrador.", "danger")
                return render_template("login.html")

            login_user(user)

            if not _tem_termo_vigente(user):
                return redirect(url_for("termo_uso"))

            return redirect(url_for("index"))
        else:
            flash("Email ou senha incorretos", "danger")

    return render_template("login.html")


@app.route("/termo_uso", methods=["GET", "POST"])
@login_required
def termo_uso():
    if request.method == "POST":
        acao = request.form.get("acao")

        if acao == "aceito":
            current_user.aceitou_termo = True
            current_user.versao_termo = TERMO_VERSION
            db.session.commit()
            flash("Termo aceito com sucesso.", "success")
            return redirect(url_for("index"))

        elif acao == "nao_aceito":
            flash("Você precisa aceitar o termo para usar o sistema.", "danger")
            logout_user()
            return redirect(url_for("login"))

    if _tem_termo_vigente(current_user):
        return redirect(url_for("index"))

    return render_template("termo_uso.html", termo_versao=TERMO_VERSION)


@app.route("/aceitar_termo", methods=["POST"])
@login_required
def aceitar_termo():
    current_user.aceitou_termo = True
    current_user.versao_termo = TERMO_VERSION
    db.session.commit()
    flash("Termo de uso aceito com sucesso.", "success")
    return redirect(url_for("index"))


# ======================================================
# RECUPERAÇÃO / REDEFINIÇÃO DE SENHA POR E-MAIL (Gmail)
# (E-mail padronizado no mesmo estilo "premium" do BH/Agendamentos)
# ======================================================
import os
import smtplib

from flask import current_app, flash, redirect, render_template, request, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import generate_password_hash

# ✅ Branding (mesmo padrão do sistema)
BRAND_SCHOOL = "E.M José Padin Mouta"
BRAND_SYSTEM = "Central da Unidade"
RESET_TOKEN_MAX_AGE = int(os.getenv("RESET_TOKEN_MAX_AGE", "3600"))  # 1 hora


def _escape_html(s) -> str:
    if s is None:
        return ""
    s = str(s)
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _get_serializer() -> URLSafeTimedSerializer:
    secret_key = app.config["SECRET_KEY"]
    return URLSafeTimedSerializer(secret_key)


def generate_reset_token(user_id: int) -> str:
    s = _get_serializer()
    return s.dumps({"uid": user_id}, salt=app.config["SECURITY_PASSWORD_SALT"])


def verify_reset_token(token: str) -> int | None:
    s = _get_serializer()
    try:
        data = s.loads(
            token,
            salt=app.config["SECURITY_PASSWORD_SALT"],
            max_age=RESET_TOKEN_MAX_AGE,
        )
        return int(data.get("uid", 0))
    except SignatureExpired:
        flash("O link de redefinição expirou. Solicite um novo.", "warning")
        return None
    except BadSignature:
        flash("Link de redefinição inválido. Solicite um novo.", "danger")
        return None
    except Exception:
        flash("Não foi possível validar o link de redefinição.", "danger")
        return None


def _build_reset_email_html(nome: str, reset_url: str, minutos: int) -> str:
    nome = _escape_html(nome or "Servidor(a)")
    reset_url_safe = _escape_html(reset_url)

    # ✅ Card premium (bem consistente com seus e-mails de Agendamento/BH)
    return f"""
    <html>
      <body style="margin:0;padding:0;background:#F4F6F8;">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F4F6F8;padding:24px 0;">
          <tr>
            <td align="center" style="padding:0 12px;">
              <table role="presentation" width="640" cellspacing="0" cellpadding="0"
                     style="width:100%;max-width:640px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E6E6E6;">
                <!-- Header -->
                <tr>
                  <td style="padding:18px 20px;background:#0F172A;color:#FFFFFF;">
                    <div style="font-size:13px;opacity:.92;">{_escape_html(BRAND_SCHOOL)} • {_escape_html(BRAND_SYSTEM)}</div>
                    <div style="font-size:20px;font-weight:800;margin-top:6px;letter-spacing:.2px;">
                      Redefinição de senha
                    </div>
                  </td>
                </tr>

                <!-- Body -->
                <tr>
                  <td style="padding:20px 20px 10px 20px;color:#111827;font-family:Arial,sans-serif;line-height:1.6;">
                    <p style="margin:0 0 12px 0;">Prezado(a) Senhor(a) <strong>{nome}</strong>,</p>

                    <p style="margin:0 0 12px 0;">
                      Recebemos um pedido para <strong>redefinir sua senha</strong> no <strong>{_escape_html(BRAND_SYSTEM)}</strong>.
                    </p>

                    <p style="margin:0 0 14px 0;">
                      Para continuar, clique no botão abaixo (válido por <strong>{minutos} minuto(s)</strong>):
                    </p>

                    <p style="margin:0 0 16px 0;">
                      <a href="{reset_url_safe}"
                         style="display:inline-block;background:#2563eb;color:#fff;text-decoration:none;
                                padding:10px 16px;border-radius:10px;font-weight:800;">
                        Redefinir senha
                      </a>
                    </p>

                    <div style="padding:12px;border:1px dashed #D7D7D7;border-radius:12px;background:#FAFAFA;margin:0 0 12px 0;">
                      <div style="font-weight:800;color:#111827;margin-bottom:6px;">Se não abrir pelo botão</div>
                      <div style="color:#374151;margin-bottom:8px;">Copie e cole esta URL no navegador:</div>
                      <div style="word-break:break-all;">
                        <a href="{reset_url_safe}">{reset_url_safe}</a>
                      </div>
                    </div>

                    <p style="margin:0;color:#6B7280;font-size:13px;">
                      <strong>Não foi você?</strong> Se você não solicitou, ignore este e-mail.
                    </p>

                    <div style="margin-top:18px;border-top:1px solid #EEEEEE;padding-top:14px;color:#374151;">
                      <p style="margin:0 0 4px 0;">Atenciosamente,</p>
                      <p style="margin:0;font-weight:800;">{_escape_html(BRAND_SCHOOL)}</p>
                      <p style="margin:0;">{_escape_html(BRAND_SYSTEM)}</p>
                    </div>
                  </td>
                </tr>

                <!-- Footer -->
                <tr>
                  <td style="padding:12px 20px;background:#FAFAFA;color:#6B7280;font-size:12px;font-family:Arial,sans-serif;">
                    Mensagem automática do sistema • Não responder
                  </td>
                </tr>
              </table>
            </td>
          </tr>
        </table>
      </body>
    </html>
    """


def send_password_reset_email(user) -> None:
    token = generate_reset_token(user.id)
    reset_url = url_for("redefinir_senha", token=token, _external=True)

    minutos = max(1, int(RESET_TOKEN_MAX_AGE // 60))

    # ✅ Assunto padronizado (branding)
    subject = f"{BRAND_SCHOOL} — Redefinição de senha ({BRAND_SYSTEM})"

    text_body = (
        f"{BRAND_SCHOOL} — {BRAND_SYSTEM}\n"
        "Redefinição de senha\n\n"
        f"Prezado(a) Senhor(a) {user.nome or 'Servidor(a)'},\n\n"
        "Recebemos um pedido para redefinir sua senha.\n\n"
        f"Acesse o link abaixo para criar uma nova senha (válido por {minutos} minuto(s)):\n"
        f"{reset_url}\n\n"
        "Se você não solicitou, ignore este e-mail.\n"
    )

    html_body = _build_reset_email_html(user.nome or "Servidor(a)", reset_url, minutos)
    enviar_email(user.email, subject, html_body, text_body)


@app.route("/recuperar_senha", methods=["GET", "POST"])
def recuperar_senha():
    """
    Formulário (e-mail + registro). Se POST válido, envia e-mail com link.
    Resposta sempre genérica (não revela se usuário existe).
    """
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        registro = (request.form.get("registro") or "").strip()

        usuario = User.query.filter(
            User.email.ilike(email), User.registro == registro
        ).first()

        try:
            if usuario and usuario.email:
                send_password_reset_email(usuario)

            flash(
                "Se os dados conferirem, enviaremos um e-mail com instruções.", "info"
            )
            return redirect(url_for("login"))

        except smtplib.SMTPAuthenticationError:
            current_app.logger.exception(
                "SMTPAuthenticationError ao enviar e-mail de redefinição"
            )
            flash(
                "Não foi possível enviar o e-mail no momento. Verifique as credenciais SMTP.",
                "danger",
            )
        except Exception:
            current_app.logger.exception("Erro ao enviar e-mail de redefinição")
            flash(
                "Não foi possível enviar o e-mail no momento. Tente novamente.",
                "danger",
            )

    return render_template("recuperar_senha.html")


@app.route("/redefinir_senha/<token>", methods=["GET", "POST"])
def redefinir_senha(token):
    """
    Valida o token e permite a redefinição da senha sem autenticação prévia.
    """
    user_id = verify_reset_token(token)
    if not user_id:
        return redirect(url_for("recuperar_senha"))

    usuario = User.query.get(user_id)
    if not usuario:
        flash("Usuário não encontrado.", "danger")
        return redirect(url_for("recuperar_senha"))

    if request.method == "POST":
        nova_senha = (request.form.get("nova_senha") or "").strip()
        confirmar = (request.form.get("confirmar_senha") or "").strip()

        if len(nova_senha) < 6:
            flash("A nova senha deve ter pelo menos 6 caracteres.", "warning")
        elif nova_senha != confirmar:
            flash("As senhas não coincidem.", "danger")
        else:
            usuario.senha = generate_password_hash(nova_senha)
            db.session.commit()
            flash("Senha redefinida com sucesso! Faça login.", "success")
            return redirect(url_for("login"))

    return render_template("redefinir_senha.html", token=token)


import datetime
from zoneinfo import ZoneInfo

TZ_BR = ZoneInfo("America/Sao_Paulo")


def utc_naive_para_brasil(dt):
    if not dt:
        return None
    return dt.replace(tzinfo=datetime.timezone.utc).astimezone(TZ_BR)


def formatar_datahora_brasil(dt, fmt="%d/%m/%Y às %H:%M"):
    if not dt:
        return ""
    return utc_naive_para_brasil(dt).strftime(fmt)


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flash("Você saiu do sistema. Para acessá-lo, faça login novamente.", "success")
    return redirect(url_for("login"))


# ===========================================
# PÁGINA INICIAL
# ===========================================
@app.route("/index", methods=["GET", "POST"])
@login_required
def index():
    usuario = current_user

    # ======================================================
    # 1) Validações de perfil (mantidas como você já tinha)
    # ======================================================
    campos_obrigatorios = {
        "Celular": usuario.celular,
        "Data de Nascimento": usuario.data_nascimento,
        "CPF": usuario.cpf,
        "RG": usuario.rg,
        "Cargo": usuario.cargo,
    }
    campos_pendentes = [
        campo for campo, valor in campos_obrigatorios.items() if not valor
    ]
    if campos_pendentes:
        mensagem = f"""
            Atenção! Complete seu perfil. Os seguintes campos estão em branco: {', '.join(campos_pendentes)}.
            <a href="{url_for('informar_dados')}" class="link-perfil">Clique aqui para preenchê-los</a>.
        """
        flash(mensagem, "warning")
        return redirect(url_for("informar_dados"))

    campos_opcionais = {
        "Data de Emissão do RG": usuario.data_emissao_rg,
        "Órgão Emissor": usuario.orgao_emissor,
        "Graduação": usuario.graduacao,
    }
    campos_faltantes_opcionais = [
        campo for campo, valor in campos_opcionais.items() if not valor
    ]
    if campos_faltantes_opcionais:
        mensagem_opcional = f"""
            Você pode completar seu perfil com os seguintes dados: {', '.join(campos_faltantes_opcionais)}.
            <a href="{url_for('perfil')}" class="link-perfil">Clique aqui para preenchê-los</a>.
        """
        flash(mensagem_opcional, "info")

    # As novidades do calendario agora ficam no sino global de notificacoes.
    # Isso evita marcar eventos como vistos automaticamente ao abrir o index.

    return render_template("index.html", usuario=usuario)


# ===========================================
# MINHAS JUSTIFICATIVAS (com paginação/filtros no back-end)
# GET /minhas_justificativas?page=1&per_page=10&q=tre&status=em_espera
# Para JSON: /minhas_justificativas?...&format=json
# ===========================================
@app.route("/minhas_justificativas")
@login_required
def minhas_justificativas():
    # Parâmetros de paginação/consulta
    page = max(1, request.args.get("page", default=1, type=int))
    per_page = request.args.get("per_page", default=10, type=int)
    per_page = max(5, min(per_page, 50))  # limita entre 5 e 50
    q = (request.args.get("q", default="", type=str) or "").strip()
    status = (request.args.get("status", default="", type=str) or "").strip().lower()

    parsed_date = None
    for formato in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            parsed_date = datetime.datetime.strptime(q, formato).date()
            break
        except ValueError:
            pass

    rotulos = MOTIVOS_FORMULARIO_PONTO
    codigos = [codigo for codigo, rotulo in rotulos.items() if q.casefold() in rotulo.casefold()]
    ag = Agendamento
    jp = JustificativaPonto
    esc = EsquecimentoPonto
    agendados = db.session.query(
        ag.id.label("id"), ag.data.label("data"), ag.data_fim.label("data_fim"),
        ag.motivo.label("motivo"), ag.status.label("status"),
        ag.substituicao.label("substituicao"), ag.nome_substituto.label("nome_substituto"),
        literal("agendamento").label("tipo"), literal(True).label("tem_horario"),
        ag.lote_id.label("lote_id"),
    ).filter(ag.funcionario_id == current_user.id)
    justificativas = db.session.query(
        jp.id, jp.data, jp.data_fim, jp.motivo, jp.status,
        literal(None, type_=db.String()), literal(None, type_=db.String()),
        literal("justificativa"), literal(True), literal(None, type_=db.String()),
    ).filter(jp.user_id == current_user.id)
    esquecimentos = db.session.query(
        esc.id, esc.data_esquecimento, literal(None, type_=db.Date()),
        literal("ESQUECIMENTO"), esc.status,
        literal(None, type_=db.String()), literal(None, type_=db.String()),
        literal("esquecimento"),
        or_(*(getattr(esc, campo).is_not(None) for campo in _MARCACOES_ESQUECIMENTO)),
        literal(None, type_=db.String()),
    ).filter(esc.user_id == current_user.id)

    if status in ("em_espera", "pendente", "deferido", "indeferido", "registrado"):
        agendados = agendados.filter(ag.status == status)
        justificativas = justificativas.filter(jp.status == status)
        esquecimentos = esquecimentos.filter(esc.status == status)
    if parsed_date:
        agendados = agendados.filter(ag.data == parsed_date)
        justificativas = justificativas.filter(
            jp.data <= parsed_date, func.coalesce(jp.data_fim, jp.data) >= parsed_date
        )
        esquecimentos = esquecimentos.filter(esc.data_esquecimento == parsed_date)
    elif q:
        like = f"%{q}%"
        agendados = agendados.filter(or_(ag.motivo.ilike(like), ag.motivo.in_(codigos)))
        justificativas = justificativas.filter(or_(jp.motivo.ilike(like), jp.motivo.in_(codigos), jp.descricao.ilike(like)))
        if "ESQUECIMENTO" not in codigos and q.casefold() not in "esquecimento":
            esquecimentos = esquecimentos.filter(esc.motivo.ilike(like))

    linhas = agendados.union_all(justificativas, esquecimentos).subquery()
    query = db.session.query(linhas).order_by(linhas.c.data.desc(), linhas.c.id.desc(), linhas.c.tipo)
    total = query.count()
    pages = (total + per_page - 1) // per_page
    page = min(page, max(pages, 1))
    agendamentos = query.offset((page - 1) * per_page).limit(per_page).all()

    # Opcional: resposta JSON para AJAX
    if request.args.get("format") == "json":

        def _ser(a):
            return {
                "id": a.id,
                "data": a.data.strftime("%Y-%m-%d"),
                "motivo": a.motivo,
                "tipo": a.tipo,
                "status": a.status,
                # (NOVO - útil para front-end, não atrapalha)
                "substituicao": getattr(a, "substituicao", None),
                "nome_substituto": getattr(a, "nome_substituto", None),
            }

        return jsonify(
            {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": pages,
                "items": [_ser(a) for a in agendamentos],
            }
        )

    # Render HTML
    return render_template(
        "minhas_justificativas.html",
        agendamentos=agendamentos,
        page=page,
        per_page=per_page,
        total=total,
        pages=pages,
        q=q,
        status=status,
        rotulos=rotulos,
        declaracao_url_historico=_declaracao_url_historico,
    )


# ===========================================
# (NOVA) ATUALIZAR SUBSTITUTO (usuário edita após agendar)
# Endpoint chamado pelo HTML via fetch()
# Retorna JSON: {success: true, nome_substituto: "..."}
# ===========================================
@app.route("/agendamento/<int:agendamento_id>/substituto", methods=["POST"])
@login_required
def atualizar_substituto_agendamento(agendamento_id):
    """
    Permite ao usuário (normal) preencher/alterar/remover o nome do substituto
    em um agendamento que seja dele.

    Payload JSON esperado:
      { "nome_substituto": "Fulana de Tal" }
    Para remover: enviar vazio ou null.
    """
    ag = Agendamento.query.get_or_404(agendamento_id)

    # Segurança: só o dono do agendamento pode editar
    if ag.funcionario_id != current_user.id:
        return jsonify(success=False, error="Acesso negado."), 403

    payload = request.get_json(silent=True) or {}
    nome = (payload.get("nome_substituto") or "").strip()

    # Regra: se preencher nome -> substituicao = "Sim"
    #        se vazio        -> substituicao = "Não" e limpa nome
    if nome:
        ag.nome_substituto = nome
        if hasattr(ag, "substituicao"):
            ag.substituicao = "Sim"
    else:
        ag.nome_substituto = None
        if hasattr(ag, "substituicao"):
            ag.substituicao = "Não"

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(
            "Erro ao atualizar substituto do agendamento %s: %s", agendamento_id, e
        )
        return jsonify(success=False, error="Erro ao salvar no banco."), 500

    return jsonify(success=True, nome_substituto=(ag.nome_substituto or "")), 200


# ===========================================
# PROTOCOLO DE AGENDAMENTOS (PDF)
# ===========================================

import datetime
import os
import textwrap

from flask import current_app
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


def _status_legivel_agendamento(status: str) -> str:
    """
    No seu sistema, 'pendente' e 'em_espera' entram juntos como "aguardando".
    Então exibimos ambos como "EM ESPERA" no protocolo.
    """
    s = (status or "").strip().lower()
    return {
        "em_espera": "EM ESPERA",
        "pendente": "EM ESPERA",
        "deferido": "DEFERIDO",
        "indeferido": "INDEFERIDO",
    }.get(s, (status or "N/A").strip().upper() or "N/A")


def _status_badge_style(status: str):
    """
    Retorna (bg, fg, border) para o badge do status.
    """
    s = (status or "").strip().lower()
    if s == "deferido":
        return (
            colors.HexColor("#DCFCE7"),
            colors.HexColor("#166534"),
            colors.HexColor("#86EFAC"),
        )
    if s == "indeferido":
        return (
            colors.HexColor("#FEE2E2"),
            colors.HexColor("#991B1B"),
            colors.HexColor("#FCA5A5"),
        )
    # em_espera / pendente / default
    return (
        colors.HexColor("#FEF3C7"),
        colors.HexColor("#92400E"),
        colors.HexColor("#FCD34D"),
    )


def _motivo_legivel(motivo: str) -> str:
    m = (motivo or "").strip()
    return {
        "AB": "Abonada",
        "BH": "Banco de Horas",
        "DS": "Doação de Sangue",
        "TRE": "TRE",
        "LM": "Licença Médica",
        "FS": "Falta Simples",
    }.get(m, m or "Agendamento")


import os
from pathlib import Path

from flask import current_app


def _protocolo_agendamento_abs_path(agendamento_id: int) -> str:
    """
    Caminho ABSOLUTO do PDF do protocolo.
    Usa UPLOAD_FOLDER (ideal apontar para o Render Disk).
    """
    base = (current_app.config.get("UPLOAD_FOLDER") or "uploads").strip()

    # Se for relativo, cai no root_path (local/dev).
    # No Render, configure UPLOAD_FOLDER absoluto (/var/data/...)
    if not os.path.isabs(base):
        base = os.path.join(current_app.root_path, base)

    pasta = Path(base) / "protocolos" / "agendamentos"
    pasta.mkdir(parents=True, exist_ok=True)

    return str(pasta / f"protocolo_agendamento_{agendamento_id}.pdf")


def _declaracao_ponto_abs_path(agendamento_id: int) -> str:
    """
    Caminho absoluto da declaracao institucional de ponto.
    Nao altera banco: apenas garante a pasta e sobrescreve o PDF gerado.
    """
    base = (current_app.config.get("UPLOAD_FOLDER") or "uploads").strip()

    if not os.path.isabs(base):
        base = os.path.join(current_app.root_path, base)

    pasta = Path(base) / "protocolos" / "declaracoes_ponto"
    pasta.mkdir(parents=True, exist_ok=True)

    return str(pasta / f"declaracao_ponto_{agendamento_id}.pdf")


def _clamp_radius(w, h, r):
    # garante que o raio nunca “exploda” o path
    try:
        return max(0, min(float(r), float(w) / 2.0, float(h) / 2.0))
    except Exception:
        return 0


def _round_rect(c, x, y, w, h, r, stroke=1, fill=0):
    rr = _clamp_radius(w, h, r)
    c.roundRect(x, y, w, h, rr, stroke=stroke, fill=fill)


def gerar_protocolo_agendamento_pdf(agendamento, usuario) -> str:
    """
    Gera (ou sobrescreve) o PDF do protocolo do agendamento no disco.
    Retorna o caminho absoluto do arquivo gerado.
    """
    pdf_path = _protocolo_agendamento_abs_path(agendamento.id)

    agora = datetime.datetime.now()

    # Ano do protocolo: usa o ano da data solicitada (agendamento.data).
    # Se não existir por algum motivo, cai no ano atual.
    ano_protocolo = (
        getattr(agendamento, "data", None).year
        if getattr(agendamento, "data", None)
        else agora.year
    )

    protocolo_num = f"AG-{agendamento.id:06d}/{ano_protocolo}"

    emitido_em = agora.strftime("%d/%m/%Y %H:%M")

    data_agendada = (
        agendamento.data.strftime("%d/%m/%Y")
        if getattr(agendamento, "data", None)
        else "—"
    )
    data_ref = (
        agendamento.data_referencia.strftime("%d/%m/%Y")
        if getattr(agendamento, "data_referencia", None)
        else "—"
    )

    motivo_raw = (
        getattr(agendamento, "motivo", None)
        or getattr(agendamento, "tipo_folga", None)
        or ""
    ).strip()
    motivo = _motivo_legivel(motivo_raw)

    status_raw = getattr(agendamento, "status", None)
    status_legivel = _status_legivel_agendamento(status_raw)
    badge_bg, badge_fg, badge_border = _status_badge_style(status_raw)

    # Logo (se existir)
    logo_path = os.path.join(current_app.root_path, "static", "img", "logo.png")
    logo_img = None
    if os.path.exists(logo_path):
        try:
            logo_img = ImageReader(logo_path)
        except Exception:
            logo_img = None

    # Canvas
    c = canvas.Canvas(pdf_path, pagesize=A4)
    c.setTitle(f"Protocolo de Agendamento {protocolo_num}")
    c.setAuthor("E.M. José Padin Mouta")

    w, h = A4
    margin = 16 * mm
    inner_pad = 9 * mm

    # Fundo branco
    c.setFillColor(colors.white)
    c.rect(0, 0, w, h, stroke=0, fill=1)

    # ==========================
    # HEADER (branco, sem fundo azul)
    # ==========================
    header_h = 24 * mm  # ✅ mais baixo (compacto)
    header_top = h - (10 * mm)  # leve respiro topo
    header_bottom = header_top - header_h

    # Logo box
    logo_box = 18 * mm
    logo_x = margin
    logo_y = header_bottom + (header_h - logo_box) / 2

    # caixinha do logo
    c.setFillColor(colors.white)
    c.setStrokeColor(colors.HexColor("#CBD5E1"))
    c.setLineWidth(0.9)
    _round_rect(c, logo_x, logo_y, logo_box, logo_box, 4, stroke=1, fill=1)

    if logo_img:
        try:
            pad = 1.8 * mm
            c.drawImage(
                logo_img,
                logo_x + pad,
                logo_y + pad,
                width=logo_box - 2 * pad,
                height=logo_box - 2 * pad,
                preserveAspectRatio=True,
                mask="auto",
            )
        except Exception:
            pass

    # Textos do header
    text_x = logo_x + logo_box + 7 * mm
    title_y = header_top - 7.5 * mm
    subtitle_y = header_top - 14.5 * mm

    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 12)
    c.drawString(text_x, title_y, "Escola Municipal José Padin Mouta")

    c.setFillColor(colors.HexColor("#334155"))
    c.setFont("Helvetica", 9.4)
    c.drawString(text_x, subtitle_y, "Central da Unidade — Protocolo Interno")

    c.setFont("Helvetica", 9.0)
    c.drawRightString(w - margin, subtitle_y, f"Emitido em: {emitido_em}")

    # linha separadora (abaixo do logo, sem cruzar)
    c.setStrokeColor(colors.HexColor("#E5E7EB"))
    c.setLineWidth(1.0)
    c.line(margin, header_bottom - 3 * mm, w - margin, header_bottom - 3 * mm)

    # ==========================
    # TÍTULO
    # ==========================
    y = header_bottom - 12 * mm

    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 15)
    c.drawCentredString(w / 2, y, "PROTOCOLO DE AGENDAMENTO")

    y -= 7 * mm
    c.setFillColor(colors.HexColor("#334155"))
    c.setFont("Helvetica", 10.6)
    c.drawCentredString(w / 2, y, f"Nº {protocolo_num}")

    # ==========================
    # CARD PRINCIPAL
    # ==========================
    card_top = y - 10 * mm
    card_bottom = 28 * mm
    card_x = margin
    card_w = w - 2 * margin
    card_h = card_top - card_bottom

    # sombra leve
    c.setFillColor(colors.HexColor("#F1F5F9"))
    c.setStrokeColor(colors.HexColor("#F1F5F9"))
    c.setLineWidth(0)
    _round_rect(
        c,
        card_x + 1.2 * mm,
        card_bottom - 1.2 * mm,
        card_w,
        card_h,
        10,
        stroke=0,
        fill=1,
    )

    # card
    c.setFillColor(colors.white)
    c.setStrokeColor(colors.HexColor("#E5E7EB"))
    c.setLineWidth(1)
    _round_rect(c, card_x, card_bottom, card_w, card_h, 10, stroke=1, fill=1)

    # Cursor interno (topo do card)
    y = card_top - inner_pad

    def section_title(title: str):
        nonlocal y
        box_h = 9 * mm
        box_x = card_x + inner_pad
        box_w = card_w - 2 * inner_pad
        box_y = y - box_h

        c.setFillColor(colors.HexColor("#F8FAFC"))
        c.setStrokeColor(colors.HexColor("#E5E7EB"))
        c.setLineWidth(1)
        _round_rect(c, box_x, box_y, box_w, box_h, 6, stroke=1, fill=1)

        c.setFillColor(colors.HexColor("#0F172A"))
        c.setFont("Helvetica-Bold", 10)
        c.drawString(box_x + 4 * mm, box_y + 3.1 * mm, title)

        y = box_y - 7 * mm

    def kv(label: str, value: str, wrap_width=96):
        nonlocal y
        if value is None or str(value).strip() == "":
            value = "—"
        value = str(value)

        x_label = card_x + inner_pad + 2 * mm
        x_value = card_x + inner_pad + 44 * mm

        c.setFillColor(colors.HexColor("#111827"))
        c.setFont("Helvetica-Bold", 9.5)
        c.drawString(x_label, y, f"{label}:")

        c.setFillColor(colors.HexColor("#111827"))
        c.setFont("Helvetica", 9.5)

        lines = textwrap.wrap(value, width=wrap_width) or ["—"]
        for i, line in enumerate(lines):
            c.drawString(x_value, y, line)
            if i < len(lines) - 1:
                y -= 5.2 * mm

        y -= 6.2 * mm

    section_title("Dados do Servidor")
    kv("Servidor", getattr(usuario, "nome", "—"))
    kv("Registro", getattr(usuario, "registro", "—"))
    kv("Cargo", getattr(usuario, "cargo", "") or "—")
    kv("E-mail", getattr(usuario, "email", "") or "—")

    section_title("Dados do Agendamento")
    kv("Tipo/Motivo", motivo)
    kv("Data solicitada", data_agendada)

    if motivo_raw == "BH":
        kv("Data referência (BH)", data_ref)
        kv(
            "Tempo (BH)",
            f"{int(getattr(agendamento, 'horas', 0) or 0)}h {int(getattr(agendamento, 'minutos', 0) or 0)}min",
        )

    sub = getattr(agendamento, "substituicao", None)
    if sub:
        kv("Haverá substituição", sub)
        if str(sub).strip().lower() == "sim":
            kv("Substituto", getattr(agendamento, "nome_substituto", None) or "—")

    # ✅ Status do Agendamento (NO LUGAR CERTO)
    section_title("Status do Agendamento")

    # “Pill” centralizada
    pill_w = 62 * mm
    pill_h = 10 * mm
    pill_x = card_x + (card_w - pill_w) / 2
    pill_y = y - pill_h + 2 * mm  # pequeno ajuste

    c.setFillColor(badge_bg)
    c.setStrokeColor(badge_border)
    c.setLineWidth(1)
    _round_rect(c, pill_x, pill_y, pill_w, pill_h, pill_h / 2, stroke=1, fill=1)

    c.setFillColor(badge_fg)
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(pill_x + pill_w / 2, pill_y + 3.2 * mm, status_legivel)

    y = pill_y - 10 * mm

    # ==========================
    # Observações (box) - abaixo do status
    # ==========================
    obs = (
        "Este documento é um comprovante interno de registro na Central da unidade escolar. "
        "Não substitui processos oficiais e não possui, por si só, valor de ato administrativo externo."
    )

    obs_box_h = 20 * mm
    obs_box_w = card_w - 2 * inner_pad
    obs_box_x = card_x + inner_pad

    # garante que não encoste no rodapé
    min_y = 20 * mm
    obs_box_y = max(min_y, y - obs_box_h)

    c.setFillColor(colors.HexColor("#F8FAFC"))
    c.setStrokeColor(colors.HexColor("#E5E7EB"))
    c.setLineWidth(1)
    _round_rect(c, obs_box_x, obs_box_y, obs_box_w, obs_box_h, 8, stroke=1, fill=1)

    c.setFillColor(colors.HexColor("#334155"))
    c.setFont("Helvetica-Bold", 9)
    c.drawString(obs_box_x + 4 * mm, obs_box_y + obs_box_h - 6.5 * mm, "Observações")

    c.setFillColor(colors.HexColor("#334155"))
    c.setFont("Helvetica", 8.7)

    text = c.beginText(obs_box_x + 4 * mm, obs_box_y + obs_box_h - 11.5 * mm)
    text.setLeading(10.5)
    for line in textwrap.wrap(obs, width=112):
        text.textLine(line)
    c.drawText(text)

    # ==========================
    # Rodapé
    # ==========================
    c.setFillColor(colors.HexColor("#64748B"))
    c.setFont("Helvetica", 8)
    c.drawString(
        margin, 12 * mm, "E.M. José Padin Mouta • Protocolo gerado automaticamente"
    )
    c.drawRightString(w - margin, 12 * mm, "Página 1/1")

    c.showPage()
    c.save()

    return pdf_path


DECLARACAO_PONTO_CHEFIA_NOME = "Luciana Rocha Augustinho"
DECLARACAO_PONTO_CHEFIA_RF = "28045"
DECLARACAO_PONTO_CHEFIA_CARGO = "Diretor de Unidade Escolar"
DECLARACAO_PONTO_ESCOLA = "E.M José Padin Mouta"
MOTIVOS_DECLARACAO_PONTO = {
    "AB": "Falta abonada de acordo com as Leis nº 845/2020 e nº 911/2022.",
    "BH": "Compensação de Banco de horas, conforme LC nº 851/2020",
    "TRE": "Folga T.R.E, conforme comprovação do cartório eleitoral",
    "DM": "Declaração médica, conforme documento apresentado",
    "DS": "Doação de sangue, conforme documento",
    "REUNIAO": "Convocação para reunião de equipe/servidores/pais",
    "CAPACITACAO": "Capacitação/treinamento",
    "ATENDIMENTO": "Atendimento a pais/alunos",
    "VISITAS": "Visitas/ passeios/campeonatos e etc.",
    "POS_GRADUACAO": "Dispensa para Pós-graduação/Mestrado/Doutorado",
    "EMPRESTADO": "Servidor emprestado",
    "REDUCAO": "Redução de carga horária",
    "MALOTE": "Malote",
    "TRANSPORTE": "Transporte de alunos/assistidos",
    "TROCA_HORARIO": "Troca de horário por necessidade do setor",
    "ATRASO": "Atrasos em face de problema no percurso",
    "INSTABILIDADE": "Instabilidade na rede/manutenção no ponto",
    "ESQUECIMENTO": "Esquecimento da marcação",
    "OUTROS": "Outros",
}
MOTIVOS_AGENDAMENTO_PONTO = {
    "AB": "Abonada",
    "BH": "Compensação de Banco de Horas",
    "TRE": "Folga T.R.E.",
    "DS": "Doação de sangue",
    "DL": "Dispensa Legal",
    "LM": "Licença Médica",
    "FS": "Falta Simples",
}
MOTIVOS_NOVA_JUSTIFICATIVA = {
    codigo: "Declaração Médica" if codigo == "DM" else rotulo
    for codigo, rotulo in MOTIVOS_DECLARACAO_PONTO.items()
    if codigo not in MOTIVOS_AGENDAMENTO_PONTO and codigo != "ESQUECIMENTO"
}
MOTIVOS_FORMULARIO_PONTO = {
    **MOTIVOS_AGENDAMENTO_PONTO,
    "ESQUECIMENTO": MOTIVOS_DECLARACAO_PONTO["ESQUECIMENTO"],
    **MOTIVOS_NOVA_JUSTIFICATIVA,
}
SIGLAS_PONTO = {
    "ESQUECIMENTO": "EM", "REUNIAO": "RE", "CAPACITACAO": "CAP",
    "ATENDIMENTO": "AT", "VISITAS": "VI", "POS_GRADUACAO": "PG",
    "EMPRESTADO": "SE", "REDUCAO": "RC", "MALOTE": "MA",
    "TRANSPORTE": "TA", "TROCA_HORARIO": "TH", "ATRASO": "ATR",
    "INSTABILIDADE": "IN", "OUTROS": "OUT",
}


def _render_agendar_ponto():
    return render_template(
        "agendar.html",
        motivos=MOTIVOS_FORMULARIO_PONTO,
        motivos_legados=MOTIVOS_AGENDAMENTO_PONTO,
        marcacoes_esquecimento=_MARCACOES_ESQUECIMENTO,
        pode_substituir="professor" in (current_user.cargo or "").casefold(),
    )

DECLARACAO_PONTO_ASSINATURA_ARQUIVOS = (
    "assinatura.png",
    "assinatura_diretora_carimbo.png",
    "assinatura_diretora_carimbo.jpg",
    "assinatura_diretora.png",
    "assinatura_diretora.jpg",
)


def _fmt_data_declaracao(dt):
    if not dt:
        return "......../......../20......"
    return dt.strftime("%d/%m/%Y")


def _wrap_text_pdf(c, text, max_width, font_name="Helvetica", font_size=9.4):
    from reportlab.pdfbase.pdfmetrics import stringWidth

    words = str(text or "").split()
    if not words:
        return [""]

    lines = []
    line = ""
    for word in words:
        candidate = word if not line else f"{line} {word}"
        if stringWidth(candidate, font_name, font_size) <= max_width:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _draw_wrapped_pdf_text(
    c,
    text,
    x,
    y,
    max_width,
    font_name="Helvetica",
    font_size=9.4,
    leading=12,
):
    c.setFont(font_name, font_size)
    for line in _wrap_text_pdf(c, text, max_width, font_name, font_size):
        c.drawString(x, y, line)
        y -= leading
    return y


def _periodo_declaracao_agendamento(agendamento):
    dt_ini = getattr(agendamento, "data", None)
    dt_fim = getattr(agendamento, "data_fim", None) or dt_ini
    lote_id = getattr(agendamento, "lote_id", None)

    if lote_id:
        try:
            regs = (
                Agendamento.query.filter(
                    Agendamento.funcionario_id == agendamento.funcionario_id,
                    Agendamento.lote_id == lote_id,
                    func.upper(Agendamento.motivo) == "LM",
                )
                .order_by(Agendamento.data.asc())
                .all()
            )
            datas_ini = [r.data for r in regs if getattr(r, "data", None)]
            datas_fim = [
                (getattr(r, "data_fim", None) or getattr(r, "data", None))
                for r in regs
                if getattr(r, "data", None)
            ]
            if datas_ini:
                dt_ini = min(datas_ini)
            if datas_fim:
                dt_fim = max(datas_fim)
        except Exception:
            current_app.logger.exception(
                "Falha ao calcular periodo da declaracao do agendamento %s",
                getattr(agendamento, "id", None),
            )

    return dt_ini, dt_fim


def _horario_declaracao_usuario(usuario, data_ref, *, apenas_vigente=False):
    if not usuario:
        return "..........................................................................................................."

    try:
        base_query = UserHorarioTrabalho.query.filter(
            UserHorarioTrabalho.user_id == usuario.id,
        )
        if apenas_vigente:
            base_query = base_query.filter(or_(
                UserHorarioTrabalho.ativo.is_(True),
                UserHorarioTrabalho.vigencia_fim.is_not(None),
            ))
        else:
            base_query = base_query.filter(UserHorarioTrabalho.ativo.is_(True))

        horarios = []
        if data_ref:
            horarios = (
                base_query.filter(
                    UserHorarioTrabalho.dia_semana == data_ref.weekday(),
                    UserHorarioTrabalho.vigencia_inicio <= data_ref,
                    or_(
                        UserHorarioTrabalho.vigencia_fim.is_(None),
                        UserHorarioTrabalho.vigencia_fim >= data_ref,
                    ),
                )
                .order_by(
                    UserHorarioTrabalho.vigencia_inicio.desc(),
                    UserHorarioTrabalho.hora_inicio.asc(),
                )
                .all()
            )

            if not horarios and not apenas_vigente:
                horarios = (
                    base_query.filter(
                        UserHorarioTrabalho.dia_semana == data_ref.weekday()
                    )
                    .order_by(
                        UserHorarioTrabalho.vigencia_inicio.desc(),
                        UserHorarioTrabalho.hora_inicio.asc(),
                    )
                    .all()
                )

        if not horarios and not apenas_vigente:
            horarios = (
                base_query.order_by(
                    UserHorarioTrabalho.dia_semana.asc(),
                    UserHorarioTrabalho.vigencia_inicio.desc(),
                    UserHorarioTrabalho.hora_inicio.asc(),
                )
                .all()
            )
    except Exception:
        current_app.logger.exception(
            "Falha ao buscar horario da declaracao do usuario %s",
            getattr(usuario, "id", None),
        )
        horarios = []

    if not horarios:
        return "..........................................................................................................."

    partes = []
    for h in horarios:
        inicio = h.hora_inicio.strftime("%H:%M")
        fim = h.hora_fim.strftime("%H:%M")
        trecho = f"{inicio} às {fim}"
        if trecho not in partes:
            partes.append(trecho)
    return " e ".join(partes)


def _motivo_declaracao_ponto(agendamento):
    motivo = (
        getattr(agendamento, "motivo", None)
        or getattr(agendamento, "tipo_folga", None)
        or ""
    ).strip().upper()

    if motivo in MOTIVOS_DECLARACAO_PONTO and motivo != "OUTROS":
        return motivo, MOTIVOS_DECLARACAO_PONTO[motivo], ""

    outros = "Dispensa Legal (Tribunal do Júri)" if motivo == "DL" else _motivo_legivel(motivo)
    return motivo, "Outros", outros


def _is_agendamento_deferido(agendamento) -> bool:
    status = (getattr(agendamento, "status", "") or "").strip().lower()
    return status.startswith("deferid")


_STATUS_DECLARACAO_PONTO = ("em_espera", "pendente", "deferido")


def _status_permite_declaracao_ponto(status):
    return (status or "").strip().lower() in _STATUS_DECLARACAO_PONTO


def _agendamento_tem_declaracao_ponto(agendamento) -> bool:
    motivo = (
        getattr(agendamento, "motivo", None)
        or getattr(agendamento, "tipo_folga", None)
        or ""
    ).strip().upper()
    return motivo not in {"FS", "LM"} and _status_permite_declaracao_ponto(agendamento.status)


def _justificativa_tem_declaracao_ponto(pedido):
    return pedido.motivo in MOTIVOS_NOVA_JUSTIFICATIVA and _status_permite_declaracao_ponto(pedido.status)


def _declaracao_url_historico(registro):
    if registro.tipo == "agendamento" and _agendamento_tem_declaracao_ponto(registro):
        return url_for("agendamento_declaracao_ponto", agendamento_id=registro.id)
    if registro.tipo == "justificativa" and _justificativa_tem_declaracao_ponto(registro):
        return url_for("justificativa_ponto_declaracao", pedido_id=registro.id)
    if registro.tipo == "esquecimento" and registro.tem_horario and registro.status == "deferido":
        return url_for("esquecimento_ponto_declaracao", esquecimento_id=registro.id)
    return None


def _assinatura_diretora_abs_path():
    base_dirs = (
        Path(current_app.root_path),
        Path(current_app.root_path) / "static" / "img",
    )
    for base_dir in base_dirs:
        for filename in DECLARACAO_PONTO_ASSINATURA_ARQUIVOS:
            path = base_dir / filename
            if path.is_file():
                return str(path)
    return None


def _assinatura_servidor_abs_path(usuario):
    rf = (usuario.registro or "").strip()
    if not re.fullmatch(r"[0-9]+", rf):
        return None

    # O arquivo deve permanecer no volume privado, vinculado ao RF exato.
    path = _upload_base_dir() / "assinaturas_servidores" / f"{rf}.png"
    if path.resolve() != path or path.is_relative_to(Path(current_app.static_folder).resolve()):
        return None
    return str(path) if path.is_file() else None


def gerar_declaracao_ponto_pdf(agendamento, usuario) -> str:
    """
    Gera a declaracao institucional para justificativa do ponto eletronico.
    Em deferidos, aplica as imagens cadastradas para o servidor e a chefia.
    """
    if not _agendamento_tem_declaracao_ponto(agendamento):
        raise ValueError("Declaracao de ponto indisponivel para este motivo.")

    pdf_path = _declaracao_ponto_abs_path(agendamento.id)
    dt_ini, dt_fim = _periodo_declaracao_agendamento(agendamento)
    _, motivo_label, outros_texto = _motivo_declaracao_ponto(agendamento)
    _render_declaracao_ponto(
        pdf_path, usuario, dt_ini, dt_fim, motivo_label,
        horario=_horario_declaracao_usuario(usuario, dt_ini),
        outros_texto=outros_texto,
        deferido=_is_agendamento_deferido(agendamento),
        funcionario_id=agendamento.funcionario_id,
    )
    return pdf_path


def _render_declaracao_ponto(
    destino, usuario, dt_ini, dt_fim, motivo_label, *, horario,
    outros_texto="", deferido=False, funcionario_id=None, automatico=False,
):
    from reportlab.pdfbase.pdfmetrics import stringWidth

    periodo = bool(dt_ini and dt_fim and dt_fim != dt_ini)
    referencia = (
        f"ao período de {_fmt_data_declaracao(dt_ini)} a {_fmt_data_declaracao(dt_fim)}"
        if periodo
        else f"ao dia {_fmt_data_declaracao(dt_ini)}"
    )
    servidor_nome = getattr(usuario, "nome", "") or "................................................................"
    servidor_rf = getattr(usuario, "registro", "") or ".............."
    servidor_cargo = getattr(usuario, "cargo", "") or "........................................................"
    c = canvas.Canvas(destino, pagesize=A4)
    c.setTitle("Declaração para Justificativa do Ponto Eletrônico")
    c.setAuthor(DECLARACAO_PONTO_ESCOLA)

    w, h = A4
    margin_x = 26 * mm
    y = h - 22 * mm
    content_w = w - (2 * margin_x)
    body_font = "Helvetica"
    title_font = "Helvetica-Bold"
    body_size = 10.8
    leading = 14.0

    c.setFillColor(colors.white)
    c.rect(0, 0, w, h, stroke=0, fill=1)

    def set_font(font=body_font, size=body_size):
        c.setFillColor(colors.black)
        c.setFont(font, size)

    def draw_underlined_centered(text, y_pos, size=10.0):
        set_font(title_font, size)
        c.drawCentredString(w / 2, y_pos, text)
        tw = stringWidth(text, title_font, size)
        c.line((w - tw) / 2, y_pos - 1.6, (w + tw) / 2, y_pos - 1.6)

    def wrap_words(text, max_width, font=body_font, size=body_size):
        words = []
        for word in str(text or "").split():
            if stringWidth(word, font, size) <= max_width:
                words.append(word)
                continue
            part = ""
            for char in word:
                if part and stringWidth(part + char, font, size) > max_width:
                    words.append(part)
                    part = ""
                part += char
            words.append(part)
        lines = []
        line = []
        for word in words:
            candidate = " ".join(line + [word])
            if not line or stringWidth(candidate, font, size) <= max_width:
                line.append(word)
            else:
                lines.append(line)
                line = [word]
        if line:
            lines.append(line)
        return lines

    def draw_justified_paragraph(text, x, y_pos, max_width, font=body_font, size=body_size):
        set_font(font, size)
        lines = wrap_words(text, max_width, font, size)
        for idx, words in enumerate(lines):
            is_last = idx == len(lines) - 1
            if is_last or len(words) == 1:
                c.drawString(x, y_pos, " ".join(words))
            else:
                words_width = sum(stringWidth(word, font, size) for word in words)
                gap_count = len(words) - 1
                gap = (max_width - words_width) / gap_count
                cursor = x
                for word in words:
                    c.drawString(cursor, y_pos, word)
                    cursor += stringWidth(word, font, size) + gap
            y_pos -= leading
        return y_pos

    cabecalho_path = os.path.join(
        current_app.root_path, "static", "img", "cabecalho_municipio.png"
    )
    if os.path.exists(cabecalho_path):
        try:
            header_img = ImageReader(cabecalho_path)
            img_w = 145 * mm
            img_h = 19.6 * mm
            c.drawImage(
                header_img,
                (w - img_w) / 2,
                y - img_h,
                width=img_w,
                height=img_h,
                preserveAspectRatio=True,
                mask="auto",
            )
            y -= img_h + 20 * mm
        except Exception:
            y -= 16 * mm

    draw_underlined_centered(
        "DECLARAÇÃO PARA JUSTIFICATIVA DO PONTO ELETRÔNICO-UNIDADES",
        y,
        size=11.0,
    )
    y -= 12
    draw_underlined_centered("ESCOLARES", y, size=11.0)
    y -= 27

    left = margin_x
    right = w - margin_x

    if automatico:
        set_font(title_font, 9)
        c.drawString(left, y, "Deferimento automático. Assinatura da chefia em branco.")
        y -= 19

    expressao_horario = (
        f"nas marcações informadas: {horario}," if automatico
        else f"no horário das {horario},"
    )
    texto_declaracao = (
        f"Eu {DECLARACAO_PONTO_CHEFIA_NOME}, RF {DECLARACAO_PONTO_CHEFIA_RF}, "
        f"cargo/função {DECLARACAO_PONTO_CHEFIA_CARGO}, Escola {DECLARACAO_PONTO_ESCOLA}, "
        f"lotado na Secretaria de Educação, autorizo a justificativa do ponto eletrônico "
        f"referente {referencia}, {expressao_horario} do(a) servidor(a) "
        f"{servidor_nome}, RF {servidor_rf}, ocupante do cargo/função de "
        f"{servidor_cargo}, em face de:"
    )
    y = draw_justified_paragraph(texto_declaracao, left, y, content_w)
    y -= 3

    set_font(body_font, body_size)
    line_h = 12.0
    for codigo, opcao in MOTIVOS_DECLARACAO_PONTO.items():
        if codigo == "OUTROS":
            continue
        mark = "( X )" if opcao == motivo_label else "(  )"
        c.drawString(left, y, f"{mark} {opcao}")
        y -= line_h

    y -= 11
    outros_marcado = motivo_label == "Outros"
    outros_valor = outros_texto if outros_marcado else ""
    outros_label = "( X ) Outros:" if outros_marcado else "(  ) Outros:"
    c.drawString(left, y, outros_label)
    outros_x = left + stringWidth(outros_label, body_font, body_size) + 5
    if outros_valor:
        for palavras in wrap_words(outros_valor, right - outros_x - 7 * mm):
            c.drawString(outros_x, y, " ".join(palavras))
            c.line(outros_x, y - 2, right - 7 * mm, y - 2)
            y -= leading
    else:
        c.line(outros_x, y - 2, right - 7 * mm, y - 2)

    y -= 34
    assinatura_servidor = "Assinatura do (a) servidor (a):"
    c.drawString(left, y, assinatura_servidor)
    sig_x = left + stringWidth(assinatura_servidor, body_font, body_size) + 4
    c.line(sig_x, y - 2, right, y - 2)

    assinou_servidor = False
    if deferido and usuario and usuario.id == funcionario_id:
        try:
            assinatura_path = _assinatura_servidor_abs_path(usuario)
            if assinatura_path:
                img_w = min(62 * mm, right - sig_x)
                c.drawImage(
                    ImageReader(assinatura_path),
                    sig_x + (right - sig_x - img_w) / 2,
                    y - 3 * mm,
                    width=img_w,
                    height=12 * mm,
                    preserveAspectRatio=True,
                    mask="auto",
                )
                assinou_servidor = True
        except Exception:
            current_app.logger.exception(
                "Falha ao inserir assinatura do servidor na declaracao %s",
                funcionario_id,
            )

    y -= 42 if assinou_servidor else 34
    assinatura_chefia = "Assinatura da Chefia imediata:"
    c.drawString(left, y, assinatura_chefia)
    sig_x = left + stringWidth(assinatura_chefia, body_font, body_size) + 4
    c.line(sig_x, y - 2, right, y - 2)
    if deferido:
        assinatura_path = _assinatura_diretora_abs_path()
        if assinatura_path:
            try:
                assinatura_img = ImageReader(assinatura_path)
                img_w = min(58 * mm, right - sig_x - 4 * mm)
                img_h = 18 * mm
                img_x = sig_x + 18 * mm
                img_y = y - 9 * mm
                c.drawImage(
                    assinatura_img,
                    img_x,
                    img_y,
                    width=img_w,
                    height=img_h,
                    preserveAspectRatio=True,
                    mask="auto",
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao inserir assinatura da diretora na declaracao %s",
                    funcionario_id,
                )
    c.drawString(right + 1, y, ".")

    c.showPage()
    c.save()


import os

from flask import abort, current_app, send_file
from flask_login import current_user, login_required


@app.route("/agendamentos/<int:agendamento_id>/protocolo", methods=["GET"])
@login_required
def agendamento_protocolo(agendamento_id):
    # Busca o agendamento
    ag = Agendamento.query.get_or_404(agendamento_id)

    # Permissão: admin pode ver tudo; usuário só o próprio
    if current_user.tipo != "administrador" and ag.funcionario_id != current_user.id:
        abort(403)

    # Busca usuário dono do agendamento (para dados no PDF)
    usuario = User.query.get(ag.funcionario_id)
    if not usuario:
        abort(404)

    # Gera/Sobrescreve o PDF SEMPRE para refletir status atual
    try:
        pdf_path = gerar_protocolo_agendamento_pdf(ag, usuario)
    except Exception:
        current_app.logger.exception(
            "Erro ao gerar protocolo do agendamento %s", agendamento_id
        )
        abort(500)

    # Entrega o arquivo
    download_name = os.path.basename(pdf_path)
    resp = send_file(
        pdf_path,
        mimetype="application/pdf",
        as_attachment=False,  # True se quiser forçar download
        download_name=download_name,
        conditional=True,
    )

    # Evita cache (pra não abrir “versão antiga” do PDF)
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/agendamentos/<int:agendamento_id>/declaracao-ponto", methods=["GET"])
@login_required
def agendamento_declaracao_ponto(agendamento_id):
    ag = Agendamento.query.get_or_404(agendamento_id)

    if current_user.tipo != "administrador" and ag.funcionario_id != current_user.id:
        abort(403)

    if not _agendamento_tem_declaracao_ponto(ag):
        abort(404)

    usuario = User.query.get(ag.funcionario_id)
    if not usuario:
        abort(404)

    try:
        pdf_path = gerar_declaracao_ponto_pdf(ag, usuario)
    except Exception:
        current_app.logger.exception(
            "Erro ao gerar declaracao de ponto do agendamento %s", agendamento_id
        )
        abort(500)

    resp = send_file(
        pdf_path,
        mimetype="application/pdf",
        as_attachment=False,
        download_name=os.path.basename(pdf_path),
        conditional=True,
    )
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _registrar_justificativa_ponto(motivo):
    try:
        data_inicio = date.fromisoformat(request.form.get("data", ""))
    except ValueError:
        flash("Informe a data da ocorrência.", "danger")
        return _render_agendar_ponto(), 400

    try:
        if _claim_form_submission():
            db.session.add(JustificativaPonto(
                user_id=current_user.id, motivo=motivo, data=data_inicio,
            ))
            db.session.commit()
            flash(
                "Sua justificativa foi registrada com sucesso e encaminhada para análise.",
                "justificativa_enviada",
            )
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Falha ao salvar justificativa de ponto")
        flash("Não foi possível salvar a justificativa. Tente novamente.", "danger")
        return _render_agendar_ponto(), 500
    return _voltar_ao_formulario_ponto(motivo)


@app.route("/admin/justificativas-ponto", methods=["GET", "POST"])
@login_required
def deferir_justificativas_ponto():
    if current_user.tipo != "administrador":
        abort(403)
    if request.method == "GET":
        return redirect(url_for("deferir_folgas"))

    # Formularios antigos ainda abertos usam pedido_id no endpoint anterior.
    pedido_id = request.form.get("pedido_id", type=int)
    if (
        not pedido_id or not 0 < pedido_id <= 2147483647
        or request.form.get("status") not in ("deferido", "indeferido")
    ):
        abort(400)
    return _analise_justificativas_ponto(pedido_id_legado=pedido_id)


def _send_declaracao_ponto_pdf(nome, usuario, data_inicio, data_fim, motivo, **opcoes):
    arquivo = BytesIO()
    _render_declaracao_ponto(
        arquivo, usuario, data_inicio, data_fim, MOTIVOS_DECLARACAO_PONTO[motivo], **opcoes
    )
    arquivo.seek(0)
    resposta = send_file(arquivo, mimetype="application/pdf", download_name=nome)
    resposta.headers["Cache-Control"] = "private, no-store"
    return resposta


@app.route("/justificativas-ponto/<int:pedido_id>/declaracao")
@login_required
def justificativa_ponto_declaracao(pedido_id):
    pedido = JustificativaPonto.query.get_or_404(pedido_id)
    if current_user.tipo != "administrador" and pedido.user_id != current_user.id:
        abort(403)
    if not _justificativa_tem_declaracao_ponto(pedido):
        abort(404)
    return _send_declaracao_ponto_pdf(
        f"declaracao_justificativa_{pedido.id}.pdf", pedido.usuario, pedido.data, pedido.data_fim,
        pedido.motivo,
        horario=pedido.intervalo or _horario_declaracao_usuario(pedido.usuario, pedido.data, apenas_vigente=True),
        outros_texto=(pedido.descricao or "Motivo não detalhado no registro") if pedido.motivo == "OUTROS" else "",
        deferido=_is_agendamento_deferido(pedido), funcionario_id=pedido.user_id,
    )


_MARCACOES_ESQUECIMENTO = {
    "hora_primeira_entrada": "1ª entrada",
    "hora_primeira_saida": "1ª saída",
    "hora_segunda_entrada": "2ª entrada",
    "hora_segunda_saida": "2ª saída",
}


def _parse_hora_ponto(hora):
    if not hora:
        return None
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", hora):
        raise ValueError("Horário inválido")
    return datetime.time.fromisoformat(hora)


@app.route("/esquecimentos-ponto/<int:esquecimento_id>/declaracao")
@login_required
def esquecimento_ponto_declaracao(esquecimento_id):
    registro = EsquecimentoPonto.query.get_or_404(esquecimento_id)
    if current_user.tipo != "administrador" and registro.user_id != current_user.id:
        abort(403)
    marcacoes = [
        f"{rotulo} às {hora:%H:%M}"
        for campo, rotulo in _MARCACOES_ESQUECIMENTO.items()
        if (hora := getattr(registro, campo)) is not None
    ]
    if registro.status != "deferido" or not marcacoes:
        abort(404)
    return _send_declaracao_ponto_pdf(
        f"declaracao_esquecimento_{registro.id}.pdf", registro.usuario, registro.data_esquecimento,
        None, "ESQUECIMENTO", horario="; ".join(marcacoes), automatico=True,
    )


# ===========================================
# AGENDAR FOLGA (com período LM -> cria N registros + 1 e-mail)
# ===========================================
import datetime
import uuid

from sqlalchemy import func


@app.route("/agendar", methods=["GET", "POST"])
@app.route("/justificar_ponto", methods=["GET", "POST"], endpoint="justificar_ponto")
@login_required
def agendar():
    if request.method == "POST":
        motivo = (request.form.get("motivo") or request.form.get("tipo_folga") or "").strip().upper()
        if motivo in MOTIVOS_NOVA_JUSTIFICATIVA:
            return _registrar_justificativa_ponto(motivo)
        if motivo == "ESQUECIMENTO":
            return _registrar_esquecimento_ponto(request.form.get("data"))
        if motivo not in MOTIVOS_AGENDAMENTO_PONTO:
            flash("Selecione um motivo válido.", "danger")
            return _render_agendar_ponto(), 400

        # 🔹 Mantém o saldo de TRE sempre correto antes de validar
        sync_tre_user(current_user.id)

        # Valores do formulário
        tipo_folga = request.form.get(
            "tipo_folga"
        )  # ex.: 'AB', 'BH', 'DS', 'TRE', 'LM', 'FS', 'DL'
        data_folga = request.form.get("data")  # início (sempre)
        data_fim_str = request.form.get("data_fim")  # só para LM
        motivo = request.form.get("motivo")  # deve espelhar o select
        data_referencia = request.form.get("data_referencia")

        substituicao = request.form.get("havera_substituicao")
        nome_substituto = request.form.get("nome_substituto")

        # ✅ carimbo único do momento da solicitação
        solicitado_em = datetime.datetime.utcnow()

        # ✅ Normaliza textos
        tipo_folga = (tipo_folga or "").strip().upper()
        motivo = (motivo or "").strip().upper()

        # 🔸 Mantém motivo/tipo_folga sincronizados (o select é a fonte da verdade)
        tipo_folga = motivo or tipo_folga

        # ✅ Normaliza substituição e limpa substituto
        substituicao = (substituicao or "").strip()
        nome_substituto = (nome_substituto or "").strip()
        if substituicao.lower() in ("não", "nao", "n", "false", "0", ""):
            nome_substituto = None
        elif not nome_substituto:
            nome_substituto = None

        # ---- Validação específica para TRE ----
        if tipo_folga == "TRE":
            usuario = User.query.get(current_user.id)
            tre_total = int(usuario.tre_total or 0)
            tre_usuf = int(usuario.tre_usufruidas or 0)
            tre_restantes = max(tre_total - tre_usuf, 0)

            pedidos_abertos = Agendamento.query.filter(
                Agendamento.funcionario_id == current_user.id,
                Agendamento.motivo == "TRE",
                Agendamento.status.in_(["em_espera", "pendente"]),
            ).count()

            saldo_disponivel_para_solicitar = tre_restantes - pedidos_abertos
            if saldo_disponivel_para_solicitar <= 0:
                flash(
                    "Você não possui TREs disponíveis para agendar no momento.",
                    "danger",
                )
                return _render_agendar_ponto()

        # Descrição amigável
        descricao_motivo = {
            "AB": "Abonada",
            "BH": "Banco de Horas",
            "DS": "Doação de Sangue",
            "TRE": "TRE",
            "LM": "Licença Médica",
            "FS": "Falta Simples (FS)",
            "DL": "Dispensa Legal",
        }.get(tipo_folga, "Agendamento")

        # ---- Validação e parsing da data da folga (INÍCIO) ----
        try:
            data_folga = datetime.datetime.strptime(data_folga, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            flash("Data inválida.", "danger")
            return _render_agendar_ponto(), 400

        # ✅ Período para LM (data_fim)
        data_fim = None
        if tipo_folga == "LM" and data_fim_str:
            try:
                data_fim = datetime.datetime.strptime(data_fim_str, "%Y-%m-%d").date()
            except (TypeError, ValueError):
                flash("Data final inválida.", "danger")
                return _render_agendar_ponto(), 400

            if data_fim < data_folga:
                flash(
                    "Período inválido: a data final não pode ser menor que a data inicial.",
                    "danger",
                )
                return _render_agendar_ponto(), 400

        # ---- Regras específicas AB (1 por mês; 6 deferidas por ano) ----
        if tipo_folga == "AB":
            agendamento_existente = Agendamento.query.filter(
                Agendamento.funcionario_id == current_user.id,
                Agendamento.motivo == "AB",
                func.extract("year", Agendamento.data) == data_folga.year,
                func.extract("month", Agendamento.data) == data_folga.month,
            ).first()

            if agendamento_existente and agendamento_existente.status != "indeferido":
                flash(
                    "Você já possui um agendamento 'AB' aprovado ou em análise neste mês.",
                    "danger",
                )
                return _render_agendar_ponto()

            agendamentos_ab_deferidos = Agendamento.query.filter(
                Agendamento.funcionario_id == current_user.id,
                Agendamento.motivo == "AB",
                func.extract("year", Agendamento.data) == data_folga.year,
                Agendamento.status == "deferido",
            ).count()

            if agendamentos_ab_deferidos >= 6:
                flash(
                    "Você já atingiu o limite de 6 folgas 'AB' deferidas neste ano.",
                    "danger",
                )
                return _render_agendar_ponto()

        # ---- Banco de Horas: validação de data de referência ----
        if tipo_folga == "BH" and data_referencia:
            try:
                data_referencia = datetime.datetime.strptime(
                    data_referencia, "%Y-%m-%d"
                ).date()
            except ValueError:
                flash("Data de referência inválida.", "danger")
                return _render_agendar_ponto(), 400
        else:
            data_referencia = None

        # Horas/minutos (para BH; para outros motivos mantém 0/0)
        try:
            horas = int(request.form.get("quantidade_horas", "0").strip() or 0)
            minutos = int(request.form.get("quantidade_minutos", "0").strip() or 0)
        except ValueError:
            flash("Horas ou minutos inválidos.", "danger")
            return _render_agendar_ponto(), 400

        total_minutos = (horas * 60) + minutos
        usuario = User.query.get(current_user.id)

        if tipo_folga == "BH":
            # Consistência do tempo informado
            if minutos < 0 or minutos > 59 or horas < 0 or total_minutos == 0:
                flash(
                    "Informe um tempo válido para Banco de Horas (minutos entre 0 e 59 e total > 0).",
                    "danger",
                )
                return _render_agendar_ponto(), 400

            # Data de referência não pode ser posterior à data da folga (início)
            if data_referencia and data_referencia > data_folga:
                flash(
                    "A data de referência do Banco de Horas não pode ser posterior à data da folga.",
                    "danger",
                )
                return _render_agendar_ponto(), 400

            # Saldo suficiente usando a mesma regra exibida em /consultar_horas.
            resumo_bh = _calcular_bh_usuario(current_user.id, usuario)
            if resumo_bh["saldo_disponivel_min"] < total_minutos:
                saldo_h, saldo_m = _split_minutos_positivos(
                    resumo_bh["saldo_disponivel_min"]
                )
                flash(
                    f"Você não possui horas suficientes no banco de horas para este agendamento. Saldo disponível: {saldo_h}h {saldo_m:02d}min.",
                    "danger",
                )
                return _render_agendar_ponto(), 400
        else:
            # Para motivos diferentes de BH, zera horas/minutos
            horas = 0
            minutos = 0

        # ==========================================================
        # ✅ IMPLEMENTAÇÃO: LM por período => cria 1 registro por dia
        # - 1 e-mail
        # - 1 protocolo (do "registro principal")
        # - N linhas no banco com mesmo lote_id
        # - todos com o mesmo solicitado_em
        # ==========================================================
        base_kwargs = dict(
            funcionario_id=current_user.id,
            status="em_espera",
            motivo=tipo_folga,
            tipo_folga=tipo_folga,
            data_referencia=data_referencia,
            horas=horas,
            minutos=minutos,
            substituicao=substituicao,
            nome_substituto=nome_substituto,
        )

        has_data_fim = hasattr(Agendamento, "data_fim")
        has_lote_id = hasattr(Agendamento, "lote_id")
        has_solicitado_em = hasattr(Agendamento, "solicitado_em")
        has_atualizado_em = hasattr(Agendamento, "atualizado_em")

        if has_solicitado_em:
            base_kwargs["solicitado_em"] = solicitado_em
        if has_atualizado_em:
            base_kwargs["atualizado_em"] = solicitado_em

        agendamentos_criados = []
        ag_principal = None

        try:
            # Se for LM e veio data_fim válida (período inclusive)
            if not _claim_form_submission():
                return _voltar_ao_formulario_ponto(tipo_folga)

            if tipo_folga == "LM" and data_fim:
                lote_id = uuid.uuid4().hex if has_lote_id else None

                dia = data_folga
                while dia <= data_fim:
                    kw = dict(base_kwargs)
                    kw["data"] = dia

                    # grava data_fim em TODOS (para o front/email poder mostrar o período em qualquer linha)
                    if has_data_fim:
                        kw["data_fim"] = data_fim

                    if has_lote_id:
                        kw["lote_id"] = lote_id

                    ag = Agendamento(**kw)
                    agendamentos_criados.append(ag)
                    dia = dia + datetime.timedelta(days=1)

                db.session.add_all(agendamentos_criados)
                db.session.commit()

                ag_principal = agendamentos_criados[0]  # representa o período

            else:
                # comportamento antigo (1 registro)
                kw = dict(base_kwargs)
                kw["data"] = data_folga

                # só LM pode gravar data_fim; outros ficam NULL
                if has_data_fim:
                    kw["data_fim"] = data_fim if (tipo_folga == "LM") else None

                # lote_id não é necessário no modo antigo
                if has_lote_id:
                    kw["lote_id"] = None

                ag = Agendamento(**kw)
                db.session.add(ag)
                db.session.commit()
                ag_principal = ag

            # ✅ gera/salva protocolo PDF (1x)
            try:
                gerar_protocolo_agendamento_pdf(ag_principal, current_user)
            except Exception:
                current_app.logger.exception(
                    "Falha ao gerar protocolo PDF do agendamento %s", ag_principal.id
                )
                flash(
                    "Agendamento registrado, mas não foi possível gerar o protocolo em PDF neste momento.",
                    "warning",
                )

            try:
                dt_ini_notif = ag_principal.data
                dt_fim_notif = getattr(ag_principal, "data_fim", None)
                if dt_fim_notif and dt_fim_notif != dt_ini_notif:
                    notif_data = f"{dt_ini_notif.strftime('%d/%m/%Y')} a {dt_fim_notif.strftime('%d/%m/%Y')}"
                else:
                    notif_data = dt_ini_notif.strftime("%d/%m/%Y")

                _create_user_notification(
                    current_user.id,
                    "Justificativa registrada",
                    body=f"{descricao_motivo} para {notif_data}. Status: em espera.",
                    level="warning",
                    url=url_for("minhas_justificativas"),
                    kind="agendamento_criado",
                    entity_type="agendamento",
                    entity_id=ag_principal.id,
                )

                _notify_admins(
                    "Nova justificativa aguardando análise",
                    body=f"{current_user.nome} solicitou {descricao_motivo} para {notif_data}.",
                    level="warning",
                    url=url_for("deferir_folgas"),
                    kind="agendamento_pendente",
                    entity_type="agendamento",
                    entity_id=ag_principal.id,
                    exclude_user_id=current_user.id,
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao preparar notificacao do agendamento %s",
                    getattr(ag_principal, "id", None),
                )

            # =========================
            # E-MAILS PERSONALIZADOS
            # =========================
            nome = (current_user.nome or "").strip() or "Servidor(a)"
            status_label = "EM ESPERA"

            dt_ini = ag_principal.data
            dt_fim = getattr(ag_principal, "data_fim", None)
            dt_solicitacao = getattr(ag_principal, "solicitado_em", solicitado_em)

            if dt_fim and dt_fim != dt_ini:
                data_str = (
                    f"{dt_ini.strftime('%d/%m/%Y')} → {dt_fim.strftime('%d/%m/%Y')}"
                )
                data_label = "Período"
            else:
                data_str = dt_ini.strftime("%d/%m/%Y")
                data_label = "Data"

            solicitado_em_str = dt_solicitacao.strftime("%d/%m/%Y às %H:%M")

            def _format_tempo_bh(h, m):
                h = int(h or 0)
                m = int(m or 0)
                parts = []
                if h > 0:
                    parts.append(f"{h}h")
                if m > 0:
                    parts.append(f"{m}min")
                return " ".join(parts) if parts else "0min"

            tempo_bh = _format_tempo_bh(
                getattr(ag_principal, "horas", 0), getattr(ag_principal, "minutos", 0)
            )
            data_ref_str = (
                ag_principal.data_referencia.strftime("%d/%m/%Y")
                if ag_principal.data_referencia
                else None
            )

            def _escape(s):
                if s is None:
                    return ""
                return (
                    str(s)
                    .replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                    .replace('"', "&quot;")
                    .replace("'", "&#39;")
                )

            def build_email_html(
                title, greeting_name, lead, paragraphs, summary_rows, note_lines=None
            ):
                greeting_name = _escape(greeting_name)
                title = _escape(title)
                note_lines = note_lines or []

                p_html = ""
                for p in paragraphs:
                    if not p:
                        continue
                    p_html += f'<p style="margin:0 0 12px 0;">{p}</p>'

                rows_html = ""
                for k, v in summary_rows:
                    if v is None or v == "":
                        continue
                    rows_html += f"""
                      <tr>
                        <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#555;font-weight:600;white-space:nowrap;">
                          {_escape(k)}
                        </td>
                        <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#222;">
                          {v}
                        </td>
                      </tr>
                    """

                notes_html = ""
                if note_lines:
                    li = "".join(
                        [
                            f"<li style='margin:0 0 6px 0;'>{x}</li>"
                            for x in note_lines
                            if x
                        ]
                    )
                    notes_html = f"""
                      <div style="margin-top:14px;padding:12px 12px;border:1px dashed #D7D7D7;border-radius:10px;background:#FAFAFA;">
                        <div style="font-weight:700;color:#333;margin-bottom:8px;">Observações</div>
                        <ul style="margin:0 0 0 18px;padding:0;color:#444;">
                          {li}
                        </ul>
                      </div>
                    """

                html = f"""
                <html>
                  <body style="margin:0;padding:0;background:#F4F6F8;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F4F6F8;padding:24px 0;">
                      <tr>
                        <td align="center" style="padding:0 12px;">
                          <table role="presentation" width="640" cellspacing="0" cellpadding="0" style="width:100%;max-width:640px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E6E6E6;">
                            <tr>
                              <td style="padding:18px 20px;background:#0F172A;color:#FFFFFF;">
                                <div style="font-size:14px;opacity:.9;">E.M José Padin Mouta</div>
                                <div style="font-size:20px;font-weight:800;margin-top:6px;letter-spacing:0.2px;">{title}</div>
                              </td>
                            </tr>

                            <tr>
                              <td style="padding:20px 20px 6px 20px;color:#111827;font-family:Arial,sans-serif;line-height:1.6;">
                                <p style="margin:0 0 12px 0;">Prezado(a) Senhor(a) <strong>{greeting_name}</strong>,</p>
                                <p style="margin:0 0 14px 0;color:#111827;">
                                  {lead}
                                </p>

                                {p_html}

                                <div style="margin:16px 0 10px 0;font-weight:800;color:#111827;">Resumo do registro</div>

                                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #EAEAEA;border-radius:12px;overflow:hidden;">
                                  {rows_html}
                                </table>

                                {notes_html}

                                <div style="margin-top:18px;border-top:1px solid #EEEEEE;padding-top:14px;color:#374151;">
                                  <p style="margin:0 0 4px 0;">Atenciosamente,</p>
                                  <p style="margin:0;font-weight:700;">Nilson Cruz</p>
                                  <p style="margin:0;">Secretário da Unidade Escolar</p>
                                  <p style="margin:0;">E.M José Padin Mouta</p>
                                </div>
                              </td>
                            </tr>

                            <tr>
                              <td style="padding:12px 20px;background:#FAFAFA;color:#6B7280;font-size:12px;font-family:Arial,sans-serif;">
                                Este e-mail é uma confirmação automática do sistema para fins administrativos da unidade.
                              </td>
                            </tr>
                          </table>
                        </td>
                      </tr>
                    </table>
                  </body>
                </html>
                """
                return html

            def build_email_text(
                subject_title,
                greeting_name,
                lead,
                paragraphs,
                summary_rows,
                note_lines=None,
            ):
                note_lines = note_lines or []
                lines = []
                lines.append(f"E.M José Padin Mouta – {subject_title}")
                lines.append("")
                lines.append(f"Prezado(a) Senhor(a) {greeting_name},")
                lines.append("")
                lines.append(lead)
                lines.append("")
                for p in paragraphs:
                    if p:
                        txt = (
                            p.replace("<strong>", "")
                            .replace("</strong>", "")
                            .replace("<u>", "")
                            .replace("</u>", "")
                        )
                        lines.append(txt)
                        lines.append("")
                lines.append("Resumo do registro:")
                for k, v in summary_rows:
                    if v is None or v == "":
                        continue
                    vv = (
                        str(v)
                        .replace("<strong>", "")
                        .replace("</strong>", "")
                        .replace("<span", "")
                        .replace("</span>", "")
                    )
                    lines.append(f"- {k}: {vv}")
                if note_lines:
                    lines.append("")
                    lines.append("Observações:")
                    for n in note_lines:
                        if n:
                            lines.append(f"- {n}")
                lines.append("")
                lines.append("Atenciosamente,")
                lines.append("Nilson Cruz")
                lines.append("Secretário da Unidade Escolar")
                lines.append("E.M José Padin Mouta")
                return "\n".join(lines)

            resumo = [
                ("Motivo", f"<strong>{_escape(descricao_motivo)}</strong>"),
                (data_label, f"<strong>{_escape(data_str)}</strong>"),
                ("Solicitado em", f"<strong>{_escape(solicitado_em_str)}</strong>"),
                (
                    "Status no sistema",
                    f"<span style='font-weight:800;color:#D97706;'>{_escape(status_label)}</span>",
                ),
            ]

            if tipo_folga == "BH":
                resumo.append(
                    ("Tempo lançado", f"<strong>{_escape(tempo_bh)}</strong>")
                )
                if data_ref_str:
                    resumo.append(("Data de referência", _escape(data_ref_str)))

            if nome_substituto:
                resumo.append(("Haverá substituição", "Sim"))
                resumo.append(
                    ("Substituto", f"<strong>{_escape(nome_substituto)}</strong>")
                )
            else:
                resumo.append(("Haverá substituição", "Não"))

            # ==== Conteúdo por motivo ====
            if tipo_folga == "LM":
                assunto = (
                    "E.M José Padin Mouta – Comunicação de Licença Médica registrada"
                )
                title = "Comunicação de Licença Médica (LM)"
                if dt_fim and dt_fim != dt_ini:
                    lead = f"Registramos sua comunicação de <strong>Licença Médica (LM)</strong> para o período <strong>{_escape(data_str)}</strong>."
                else:
                    lead = f"Registramos sua comunicação de <strong>Licença Médica (LM)</strong> para <strong>{_escape(data_str)}</strong>."
                paragraphs = [
                    "Este registro serve para <strong>ciência da direção e organização interna</strong> (cobertura/substituição), <strong>não sendo um pedido de autorização</strong>.",
                    "<strong>Importante:</strong> a concessão, homologação e eventual indeferimento de Licença Médica são de responsabilidade da <strong>Prefeitura/órgão central</strong>. A escola <strong>não defere nem indefere</strong> licenças médicas.",
                    f"No sistema, o status <strong style='color:#D97706;'>EM ESPERA</strong> aparece apenas para fins administrativos (ciência/organização). <strong>Não se trata de fila de aprovação</strong>.",
                ]
                notes = []

            elif tipo_folga == "DL":
                assunto = (
                    "E.M José Padin Mouta – Comunicação de Dispensa Legal registrada"
                )
                title = "Comunicação de Dispensa Legal (DL)"
                lead = f"Registramos sua comunicação de <strong>Dispensa Legal (DL)</strong> para <strong>{_escape(data_str)}</strong>."
                paragraphs = [
                    "Este registro serve para <strong>ciência da direção e organização interna</strong> (organização de serviço/cobertura), <strong>não sendo um pedido de deferimento</strong>.",
                    "<strong>Importante:</strong> quando aplicável, a Dispensa Legal decorre de norma e <strong>não depende de deferimento/indeferimento pela escola</strong>. O sistema registra apenas para <strong>sinalização aos gestores</strong>.",
                    f"No sistema, o status <strong style='color:#D97706;'>EM ESPERA</strong> aparece apenas para fins administrativos (ciência/organização). <strong>Não se trata de fila de aprovação</strong>.",
                ]
                notes = []

            elif tipo_folga == "DS":
                assunto = (
                    "E.M José Padin Mouta – Comunicação de Doação de Sangue registrada"
                )
                title = "Comunicação de Doação de Sangue (DS)"
                lead = f"Registramos sua comunicação de <strong>Doação de Sangue (DS)</strong> para <strong>{_escape(data_str)}</strong>."
                paragraphs = [
                    "Este registro serve para <strong>ciência da direção e organização interna</strong> (cobertura/substituição), <strong>não sendo um pedido de deferimento</strong>.",
                    f"No sistema, o status <strong style='color:#D97706;'>EM ESPERA</strong> aparece apenas para fins administrativos (ciência/organização). <strong>O deferimento, quando existir no fluxo, serve apenas como sinalização</strong>.",
                ]
                notes = []

            elif tipo_folga == "FS":
                assunto = (
                    "E.M José Padin Mouta – Comunicação de Falta Simples registrada"
                )
                title = "Comunicação de Falta Simples (FS)"
                lead = f"Registramos sua comunicação de <strong>Falta Simples (FS)</strong> para <strong>{_escape(data_str)}</strong>."
                paragraphs = [
                    "A unidade escolar fica <strong>notificada</strong> de que o(a) servidor(a) não comparecerá nesta data, para fins de <strong>organização interna</strong> (cobertura/rotina).",
                    f"No sistema, o status <strong style='color:#D97706;'>EM ESPERA</strong> aparece apenas para fins administrativos (ciência/organização). <strong>O deferimento, quando existir no fluxo, serve apenas como sinalização</strong>.",
                ]
                notes = []

            elif tipo_folga == "AB":
                assunto = "E.M José Padin Mouta – Abonada agendada"
                title = "Abonada (AB) registrada"
                lead = f"Sua <strong>Abonada (AB)</strong> para <strong>{_escape(data_str)}</strong> foi registrada com sucesso."
                paragraphs = [
                    f"O registro consta como <strong style='color:#D97706;'>EM ESPERA</strong>, aguardando análise da direção conforme o fluxo administrativo da unidade.",
                    "Você será notificado(a) assim que houver uma decisão no sistema.",
                ]
                notes = []

            elif tipo_folga == "BH":
                assunto = "E.M José Padin Mouta – Banco de Horas agendado"
                title = "Banco de Horas (BH) registrado"
                lead = f"Seu <strong>Banco de Horas (BH)</strong> para <strong>{_escape(data_str)}</strong> foi registrado com sucesso."
                paragraphs = [
                    f"O registro consta como <strong style='color:#D97706;'>EM ESPERA</strong>, aguardando análise da direção conforme o fluxo administrativo da unidade.",
                    "Você será notificado(a) assim que houver uma decisão no sistema.",
                ]
                notes = []
                if data_ref_str:
                    notes.append(
                        f"Data de referência informada: <strong>{_escape(data_ref_str)}</strong>."
                    )

            elif tipo_folga == "TRE":
                assunto = "E.M José Padin Mouta – TRE agendada"
                title = "TRE registrada"
                lead = f"Sua <strong>TRE</strong> para <strong>{_escape(data_str)}</strong> foi registrada com sucesso."
                paragraphs = [
                    f"O registro consta como <strong style='color:#D97706;'>EM ESPERA</strong>, aguardando análise da direção conforme o fluxo administrativo da unidade.",
                    "Você será notificado(a) assim que houver uma decisão no sistema.",
                ]
                notes = []

            else:
                assunto = "E.M José Padin Mouta – Confirmação de Agendamento"
                title = "Agendamento registrado"
                lead = f"Sua solicitação de <strong>{_escape(descricao_motivo)}</strong> para <strong>{_escape(data_str)}</strong> foi registrada com sucesso."
                paragraphs = [
                    f"O registro consta como <strong style='color:#D97706;'>EM ESPERA</strong>, aguardando análise da direção.",
                    "Você será notificado(a) assim que houver uma decisão no sistema.",
                ]
                notes = []

            if nome_substituto:
                notes.append(
                    f"Haverá substituição por: <strong>{_escape(nome_substituto)}</strong>."
                )

            mensagem_html = build_email_html(
                title=title,
                greeting_name=nome,
                lead=lead,
                paragraphs=paragraphs,
                summary_rows=resumo,
                note_lines=notes,
            )

            mensagem_texto = build_email_text(
                subject_title=title,
                greeting_name=nome,
                lead=f"{descricao_motivo} registrado(a) para {data_str}.",
                paragraphs=[
                    "Este e-mail confirma o registro no sistema para fins administrativos.",
                    "Consulte o status no sistema para acompanhar o andamento.",
                    (
                        "LM/DL/DS/FS são comunicações e o status EM ESPERA é apenas administrativo."
                        if tipo_folga in ("LM", "DL", "DS", "FS")
                        else "O status EM ESPERA indica que o registro aguarda análise conforme o fluxo administrativo."
                    ),
                ],
                summary_rows=[
                    ("Motivo", descricao_motivo),
                    (data_label, data_str),
                    ("Solicitado em", solicitado_em_str),
                    ("Status no sistema", status_label),
                    ("Tempo lançado", tempo_bh if tipo_folga == "BH" else ""),
                    ("Data de referência", data_ref_str if tipo_folga == "BH" else ""),
                    ("Haverá substituição", "Sim" if nome_substituto else "Não"),
                    ("Substituto", nome_substituto or ""),
                ],
                note_lines=[
                    (
                        "A escola não defere nem indefere Licença Médica; é responsabilidade do órgão central."
                        if tipo_folga == "LM"
                        else None
                    ),
                    (
                        "DL/DS/FS: quando existir deferimento no fluxo, é apenas sinalização."
                        if tipo_folga in ("DL", "DS", "FS")
                        else None
                    ),
                ],
            )

            # ✅ Envia e-mail (1x)
            try:
                enviar_email(current_user.email, assunto, mensagem_html, mensagem_texto)
                flash(
                    "Agendamento realizado com sucesso. Você receberá um e-mail de confirmação.",
                    "success",
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao enviar e-mail de confirmação do agendamento principal %s",
                    ag_principal.id,
                )
                flash(
                    "Agendamento realizado com sucesso, mas não foi possível enviar o e-mail de confirmação neste momento.",
                    "warning",
                )

        except Exception:
            db.session.rollback()
            current_app.logger.exception("Falha no envio do agendamento")
            if ag_principal is None:
                flash("Não foi possível salvar o agendamento. Tente novamente.", "danger")
                return _render_agendar_ponto(), 500
            flash("Agendamento registrado, mas não foi possível concluir o envio da confirmação.", "warning")

        return _voltar_ao_formulario_ponto(tipo_folga)

    return _render_agendar_ponto()


# ROTA AGENDAR PARA

import datetime
import uuid
from functools import wraps

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import func


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if (getattr(current_user, "tipo", "") or "").lower() != "administrador":
            flash("Acesso restrito ao administrador.", "danger")
            return redirect(url_for("index"))
        return f(*args, **kwargs)

    return wrapper


@app.route("/admin/agendar_para", methods=["GET", "POST"])
@login_required
@admin_required
def admin_agendar_para():
    usuarios_ativos = User.query.filter_by(ativo=True).order_by(User.nome.asc()).all()

    if request.method == "POST":
        # --- usuário alvo ---
        try:
            alvo_id = int(request.form.get("user_id") or 0)
        except ValueError:
            alvo_id = 0

        usuario_alvo = User.query.filter_by(id=alvo_id, ativo=True).first()
        if not usuario_alvo:
            flash("Selecione um usuário ATIVO válido.", "danger")
            return render_template("admin_agendar_para.html", usuarios=usuarios_ativos)

        # 🔹 Mantém o saldo de TRE do ALVO sempre correto antes de validar
        sync_tre_user(usuario_alvo.id)

        # Valores do formulário (mesmos nomes que sua rota /agendar)
        tipo_folga = request.form.get("tipo_folga")
        data_folga_str = request.form.get("data")  # início (sempre)
        data_fim_str = request.form.get("data_fim")  # período LM
        motivo = request.form.get("motivo")
        data_referencia = request.form.get("data_referencia")

        substituicao = request.form.get("havera_substituicao")
        nome_substituto = request.form.get("nome_substituto")

        # ✅ carimbo único da criação administrativa
        solicitado_em = datetime.datetime.utcnow()

        # ✅ Normaliza textos
        tipo_folga = (tipo_folga or "").strip().upper()
        motivo = (motivo or "").strip().upper()

        # 🔸 Mantém motivo/tipo_folga sincronizados (o select é a fonte da verdade)
        tipo_folga = motivo or tipo_folga

        # ✅ Normaliza substituição e limpa substituto
        substituicao = (substituicao or "").strip()
        nome_substituto = (nome_substituto or "").strip()
        if substituicao.lower() in ("não", "nao", "n", "false", "0", ""):
            nome_substituto = None
        elif not nome_substituto:
            nome_substituto = None

        # ---- Validação específica para TRE (do ALVO) ----
        if tipo_folga == "TRE":
            tre_total = int(usuario_alvo.tre_total or 0)
            tre_usuf = int(usuario_alvo.tre_usufruidas or 0)
            tre_restantes = max(tre_total - tre_usuf, 0)

            pedidos_abertos = Agendamento.query.filter(
                Agendamento.funcionario_id == usuario_alvo.id,
                Agendamento.motivo == "TRE",
                Agendamento.status.in_(["em_espera", "pendente"]),
            ).count()

            saldo_disponivel_para_solicitar = tre_restantes - pedidos_abertos
            if saldo_disponivel_para_solicitar <= 0:
                flash(
                    "Este usuário não possui TREs disponíveis para agendar no momento.",
                    "danger",
                )
                return render_template(
                    "admin_agendar_para.html", usuarios=usuarios_ativos
                )

        # Descrição amigável
        descricao_motivo = {
            "AB": "Abonada",
            "BH": "Banco de Horas",
            "DS": "Doação de Sangue",
            "TRE": "TRE",
            "LM": "Licença Médica",
            "FS": "Falta Simples (FS)",
            "DL": "Dispensa Legal",
        }.get(tipo_folga, "Agendamento")

        # ---- Validação e parsing da data INICIAL ----
        try:
            data_ini = datetime.datetime.strptime(data_folga_str, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            flash("Data inválida.", "danger")
            return redirect(url_for("admin_agendar_para"))

        # ✅ Período LM (gera 1 registro por dia no intervalo)
        data_fim = None
        if tipo_folga == "LM" and data_fim_str:
            try:
                data_fim = datetime.datetime.strptime(data_fim_str, "%Y-%m-%d").date()
            except (TypeError, ValueError):
                flash("Data final inválida.", "danger")
                return redirect(url_for("admin_agendar_para"))

            if data_fim < data_ini:
                flash(
                    "Período inválido: a data final não pode ser menor que a data inicial.",
                    "danger",
                )
                return redirect(url_for("admin_agendar_para"))

        # ---- Regras específicas AB (do ALVO) ----
        if tipo_folga == "AB":
            agendamento_existente = Agendamento.query.filter(
                Agendamento.funcionario_id == usuario_alvo.id,
                Agendamento.motivo == "AB",
                func.extract("year", Agendamento.data) == data_ini.year,
                func.extract("month", Agendamento.data) == data_ini.month,
            ).first()
            if agendamento_existente and agendamento_existente.status != "indeferido":
                flash(
                    "Este usuário já possui um agendamento 'AB' aprovado ou em análise neste mês.",
                    "danger",
                )
                return render_template(
                    "admin_agendar_para.html", usuarios=usuarios_ativos
                )

            agendamentos_ab_deferidos = Agendamento.query.filter(
                Agendamento.funcionario_id == usuario_alvo.id,
                Agendamento.motivo == "AB",
                func.extract("year", Agendamento.data) == data_ini.year,
                Agendamento.status == "deferido",
            ).count()

            if agendamentos_ab_deferidos >= 6:
                flash(
                    "Este usuário já atingiu o limite de 6 folgas 'AB' deferidas neste ano.",
                    "danger",
                )
                return render_template(
                    "admin_agendar_para.html", usuarios=usuarios_ativos
                )

        # ---- Banco de Horas: validação de data de referência ----
        if tipo_folga == "BH" and data_referencia:
            try:
                data_referencia = datetime.datetime.strptime(
                    data_referencia, "%Y-%m-%d"
                ).date()
            except ValueError:
                flash("Data de referência inválida.", "danger")
                return redirect(url_for("admin_agendar_para"))
        else:
            data_referencia = None

        # Horas/minutos (para BH; para outros motivos mantém 0/0)
        try:
            horas = int((request.form.get("quantidade_horas", "0") or "0").strip() or 0)
            minutos = int(
                (request.form.get("quantidade_minutos", "0") or "0").strip() or 0
            )
        except ValueError:
            flash("Horas ou minutos inválidos.", "danger")
            return redirect(url_for("admin_agendar_para"))

        total_minutos = (horas * 60) + minutos

        if tipo_folga == "BH":
            if minutos < 0 or minutos > 59 or horas < 0 or total_minutos == 0:
                flash(
                    "Informe um tempo válido para Banco de Horas (minutos entre 0 e 59 e total > 0).",
                    "danger",
                )
                return redirect(url_for("admin_agendar_para"))

            if data_referencia and data_referencia > data_ini:
                flash(
                    "A data de referência do Banco de Horas não pode ser posterior à data da folga.",
                    "danger",
                )
                return redirect(url_for("admin_agendar_para"))

            resumo_bh = _calcular_bh_usuario(usuario_alvo.id, usuario_alvo)
            if resumo_bh["saldo_disponivel_min"] < total_minutos:
                saldo_h, saldo_m = _split_minutos_positivos(
                    resumo_bh["saldo_disponivel_min"]
                )
                flash(
                    f"Este usuário não possui horas suficientes no banco de horas para este agendamento. Saldo disponível: {saldo_h}h {saldo_m:02d}min.",
                    "danger",
                )
                return redirect(url_for("admin_agendar_para"))
        else:
            horas = 0
            minutos = 0
            total_minutos = 0

        # ==========================================================
        # ✅ ADMIN LANÇA E JÁ DEIXA DEFERIDO (SEM PENDÊNCIA)
        # ✅ LM por período: cria N registros (1 por dia) + lote_id + 1 e-mail
        # ✅ grava solicitado_em
        # ==========================================================
        try:
            registros_criados = []
            lote_id = None

            has_data_fim = hasattr(Agendamento, "data_fim")
            has_lote_id = hasattr(Agendamento, "lote_id")
            has_solicitado_em = hasattr(Agendamento, "solicitado_em")
            has_atualizado_em = hasattr(Agendamento, "atualizado_em")

            # LM por período
            if tipo_folga == "LM" and data_fim and data_fim >= data_ini:
                lote_id = uuid.uuid4().hex if has_lote_id else None

                dia = data_ini
                while dia <= data_fim:
                    ag_kwargs = dict(
                        funcionario_id=usuario_alvo.id,
                        status="deferido",
                        data=dia,
                        motivo=tipo_folga,
                        tipo_folga=tipo_folga,
                        data_referencia=None,
                        horas=0,
                        minutos=0,
                        substituicao=substituicao,
                        nome_substituto=nome_substituto,
                        conferido=True,
                    )

                    if has_data_fim:
                        ag_kwargs["data_fim"] = data_fim
                    if has_lote_id:
                        ag_kwargs["lote_id"] = lote_id
                    if has_solicitado_em:
                        ag_kwargs["solicitado_em"] = solicitado_em
                    if has_atualizado_em:
                        ag_kwargs["atualizado_em"] = solicitado_em

                    ag = Agendamento(**ag_kwargs)
                    db.session.add(ag)
                    registros_criados.append(ag)

                    dia = dia + datetime.timedelta(days=1)

                db.session.commit()

                primeiro = registros_criados[0]
                dt_ini_email = data_ini
                dt_fim_email = data_fim
                data_str = f"{dt_ini_email.strftime('%d/%m/%Y')} → {dt_fim_email.strftime('%d/%m/%Y')}"
                data_label = "Período"

            else:
                # Caso padrão (1 registro)
                ag_kwargs = dict(
                    funcionario_id=usuario_alvo.id,
                    status="deferido",
                    data=data_ini,
                    motivo=tipo_folga,
                    tipo_folga=tipo_folga,
                    data_referencia=data_referencia,
                    horas=horas,
                    minutos=minutos,
                    substituicao=substituicao,
                    nome_substituto=nome_substituto,
                    conferido=True,
                )

                if tipo_folga == "LM" and has_data_fim:
                    ag_kwargs["data_fim"] = None
                if has_lote_id:
                    ag_kwargs["lote_id"] = None
                if has_solicitado_em:
                    ag_kwargs["solicitado_em"] = solicitado_em
                if has_atualizado_em:
                    ag_kwargs["atualizado_em"] = solicitado_em

                novo_agendamento = Agendamento(**ag_kwargs)

                # Se BH, registra movimento de consumo. O saldo usado pelo sistema
                # vem do cálculo dos movimentos, não do cache salvo no usuário.
                if tipo_folga == "BH":
                    novo_banco_horas = BancoDeHoras(
                        funcionario_id=usuario_alvo.id,
                        horas=horas or 0,
                        minutos=minutos or 0,
                        total_minutos=int(total_minutos),
                        data_realizacao=data_ini,
                        motivo=tipo_folga,
                        status="Deferida",
                        data_criacao=datetime.datetime.utcnow(),
                    )
                    db.session.add(novo_banco_horas)

                db.session.add(novo_agendamento)
                if tipo_folga == "BH":
                    usuario_alvo.banco_horas = max(
                        0,
                        int(
                            _calcular_bh_usuario(usuario_alvo.id, usuario_alvo)[
                                "saldo_calculado_min"
                            ]
                        ),
                    )
                db.session.commit()

                # ✅ Após deferir TRE via agendamento, sincroniza saldo
                if tipo_folga == "TRE":
                    try:
                        sync_tre_user(usuario_alvo.id)
                    except Exception:
                        current_app.logger.exception(
                            "Falha ao sincronizar TRE do usuário %s após deferimento",
                            usuario_alvo.id,
                        )

                primeiro = novo_agendamento
                data_str = primeiro.data.strftime("%d/%m/%Y")
                data_label = "Data"

            # ✅ gera/salva protocolo PDF (1 vez)
            try:
                gerar_protocolo_agendamento_pdf(primeiro, usuario_alvo)
            except Exception:
                current_app.logger.exception(
                    "Falha ao gerar protocolo PDF do agendamento %s",
                    getattr(primeiro, "id", None),
                )
                flash(
                    "Agendamento deferido e registrado, mas não foi possível gerar o protocolo em PDF neste momento.",
                    "warning",
                )

            if _agendamento_tem_declaracao_ponto(primeiro):
                try:
                    gerar_declaracao_ponto_pdf(primeiro, usuario_alvo)
                except Exception:
                    current_app.logger.exception(
                        "Falha ao gerar declaracao de ponto do agendamento %s",
                        getattr(primeiro, "id", None),
                    )
                    flash(
                        "Agendamento deferido e registrado, mas não foi possível gerar a declaração de ponto em PDF.",
                        "warning",
                    )

            # =========================
            # E-MAIL para o USUÁRIO ALVO (1 e-mail só; período para LM)
            # =========================
            try:
                _create_user_notification(
                    usuario_alvo.id,
                    f"{descricao_motivo} deferido(a)",
                    body=f"A administracao registrou {descricao_motivo} para {data_str}. Status: deferido.",
                    level="success",
                    url=url_for("minhas_justificativas"),
                    kind="agendamento_deferido",
                    entity_type="agendamento",
                    entity_id=primeiro.id,
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao preparar notificacao do agendamento admin %s",
                    getattr(primeiro, "id", None),
                )

            nome = (usuario_alvo.nome or "").strip() or "Servidor(a)"
            status_label = "DEFERIDO"
            admin_nome = (current_user.nome or "").strip() or "Administração"
            dt_solicitacao = getattr(primeiro, "solicitado_em", solicitado_em)
            solicitado_em_str = dt_solicitacao.strftime("%d/%m/%Y às %H:%M")

            def _format_tempo_bh(h, m):
                h = int(h or 0)
                m = int(m or 0)
                parts = []
                if h > 0:
                    parts.append(f"{h}h")
                if m > 0:
                    parts.append(f"{m}min")
                return " ".join(parts) if parts else "0min"

            tempo_bh = _format_tempo_bh(
                getattr(primeiro, "horas", 0), getattr(primeiro, "minutos", 0)
            )
            data_ref_str = (
                primeiro.data_referencia.strftime("%d/%m/%Y")
                if getattr(primeiro, "data_referencia", None)
                else None
            )

            def _escape(s):
                if s is None:
                    return ""
                return (
                    str(s)
                    .replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                    .replace('"', "&quot;")
                    .replace("'", "&#39;")
                )

            def build_email_html(
                title, greeting_name, lead, paragraphs, summary_rows, note_lines=None
            ):
                greeting_name = _escape(greeting_name)
                title = _escape(title)
                note_lines = note_lines or []

                p_html = ""
                for p in paragraphs:
                    if not p:
                        continue
                    p_html += f'<p style="margin:0 0 12px 0;">{p}</p>'

                rows_html = ""
                for k, v in summary_rows:
                    if v is None or v == "":
                        continue
                    rows_html += f"""
                      <tr>
                        <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#555;font-weight:600;white-space:nowrap;">
                          {_escape(k)}
                        </td>
                        <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#222;">
                          {v}
                        </td>
                      </tr>
                    """

                notes_html = ""
                if note_lines:
                    li = "".join(
                        [
                            f"<li style='margin:0 0 6px 0;'>{x}</li>"
                            for x in note_lines
                            if x
                        ]
                    )
                    notes_html = f"""
                      <div style="margin-top:14px;padding:12px 12px;border:1px dashed #D7D7D7;border-radius:10px;background:#FAFAFA;">
                        <div style="font-weight:700;color:#333;margin-bottom:8px;">Observações</div>
                        <ul style="margin:0 0 0 18px;padding:0;color:#444;">
                          {li}
                        </ul>
                      </div>
                    """

                return f"""
                <html>
                  <body style="margin:0;padding:0;background:#F4F6F8;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F4F6F8;padding:24px 0;">
                      <tr>
                        <td align="center" style="padding:0 12px;">
                          <table role="presentation" width="640" cellspacing="0" cellpadding="0" style="width:100%;max-width:640px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E6E6E6;">
                            <tr>
                              <td style="padding:18px 20px;background:#0F172A;color:#FFFFFF;">
                                <div style="font-size:14px;opacity:.9;">E.M José Padin Mouta</div>
                                <div style="font-size:20px;font-weight:800;margin-top:6px;letter-spacing:0.2px;">{title}</div>
                              </td>
                            </tr>

                            <tr>
                              <td style="padding:20px 20px 6px 20px;color:#111827;font-family:Arial,sans-serif;line-height:1.6;">
                                <p style="margin:0 0 12px 0;">Prezado(a) Senhor(a) <strong>{greeting_name}</strong>,</p>
                                <p style="margin:0 0 14px 0;color:#111827;">
                                  {lead}
                                </p>

                                {p_html}

                                <div style="margin:16px 0 10px 0;font-weight:800;color:#111827;">Resumo do registro</div>

                                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #EAEAEA;border-radius:12px;overflow:hidden;">
                                  {rows_html}
                                </table>

                                {notes_html}

                                <div style="margin-top:18px;border-top:1px solid #EEEEEE;padding-top:14px;color:#374151;">
                                  <p style="margin:0 0 4px 0;">Atenciosamente,</p>
                                  <p style="margin:0;font-weight:700;">Nilson Cruz</p>
                                  <p style="margin:0;">Secretário da Unidade Escolar</p>
                                  <p style="margin:0;">E.M José Padin Mouta</p>
                                </div>
                              </td>
                            </tr>

                            <tr>
                              <td style="padding:12px 20px;background:#FAFAFA;color:#6B7280;font-size:12px;font-family:Arial,sans-serif;">
                                Este e-mail é uma confirmação automática do sistema para fins administrativos da unidade.
                              </td>
                            </tr>
                          </table>
                        </td>
                      </tr>
                    </table>
                  </body>
                </html>
                """

            badge_status = (
                "<span style='font-weight:800;color:#16A34A;'>DEFERIDO</span>"
            )

            resumo = [
                ("Motivo", f"<strong>{_escape(descricao_motivo)}</strong>"),
                (data_label, f"<strong>{_escape(data_str)}</strong>"),
                ("Registrado em", f"<strong>{_escape(solicitado_em_str)}</strong>"),
                ("Registrado por", f"<strong>{_escape(admin_nome)}</strong>"),
                ("Status no sistema", badge_status),
            ]

            if tipo_folga == "BH":
                resumo.append(
                    ("Tempo lançado", f"<strong>{_escape(tempo_bh)}</strong>")
                )
                if data_ref_str:
                    resumo.append(("Data de referência", _escape(data_ref_str)))

            if nome_substituto:
                resumo.append(("Haverá substituição", "Sim"))
                resumo.append(
                    ("Substituto", f"<strong>{_escape(nome_substituto)}</strong>")
                )
            else:
                resumo.append(("Haverá substituição", "Não"))

            # Conteúdo por motivo (com deferimento)
            if tipo_folga in ("AB", "BH", "TRE"):
                assunto = f"E.M José Padin Mouta – {descricao_motivo} deferido(a) pela unidade"
                title = f"{descricao_motivo} deferido(a)"
                lead = (
                    f"A unidade escolar registrou e <strong>deferiu</strong> em seu nome "
                    f"<strong>{_escape(descricao_motivo)}</strong> para <strong>{_escape(data_str)}</strong>. "
                    f"(Registrado por: <strong>{_escape(admin_nome)}</strong>)"
                )
                paragraphs = [
                    "Este lançamento foi concluído no sistema no momento do registro (sem pendências).",
                    "Você pode consultar o registro na Central da Unidade.",
                ]
                notes = []
            else:
                # Comunicações (LM/DL/DS/FS) — “deferido” aqui é sinalização de concluído
                assunto = f"E.M José Padin Mouta – {descricao_motivo} registrado(a) pela unidade"
                title = f"{descricao_motivo} registrado(a)"
                lead = (
                    f"A unidade escolar registrou em seu nome <strong>{_escape(descricao_motivo)}</strong> "
                    f"para <strong>{_escape(data_str)}</strong>. "
                    f"(Registrado por: <strong>{_escape(admin_nome)}</strong>)"
                )
                paragraphs = [
                    "Este registro serve para ciência e organização interna da unidade (cobertura/rotina).",
                    "No sistema, ele consta como <strong>DEFERIDO</strong> apenas para indicar que foi registrado e concluído.",
                ]
                notes = []

            if tipo_folga == "BH" and data_ref_str:
                notes.append(
                    f"Data de referência informada: <strong>{_escape(data_ref_str)}</strong>."
                )
            if nome_substituto:
                notes.append(
                    f"Haverá substituição por: <strong>{_escape(nome_substituto)}</strong>."
                )

            if tipo_folga == "LM" and data_fim and data_fim >= data_ini:
                try:
                    qtd = len(registros_criados)
                    notes.append(f"Período registrado com {qtd} dia(s) no sistema.")
                except Exception:
                    pass

            mensagem_html = build_email_html(
                title=title,
                greeting_name=nome,
                lead=lead,
                paragraphs=paragraphs,
                summary_rows=resumo,
                note_lines=notes,
            )

            mensagem_texto = (
                f"E.M José Padin Mouta – {title}\n\n"
                f"Prezado(a) Senhor(a) {nome},\n\n"
                f"A unidade escolar registrou em seu nome {descricao_motivo} para {data_str}.\n"
                f"Registrado em: {solicitado_em_str}\n"
                f"Registrado por: {admin_nome}\n"
                f"Status no sistema: {status_label}\n"
            )

            try:
                enviar_email(usuario_alvo.email, assunto, mensagem_html, mensagem_texto)
                if tipo_folga == "LM" and data_fim and data_fim >= data_ini:
                    flash(
                        f"Período de LM DEFERIDO criado para {usuario_alvo.nome} ({len(registros_criados)} dia(s)) e e-mail enviado.",
                        "success",
                    )
                else:
                    flash(
                        f"Agendamento DEFERIDO criado para {usuario_alvo.nome} e e-mail enviado.",
                        "success",
                    )
            except Exception:
                current_app.logger.exception(
                    "Falha ao enviar e-mail para agendamento %s",
                    getattr(primeiro, "id", None),
                )
                flash(
                    f"Agendamento criado para {usuario_alvo.nome}, mas o e-mail falhou.",
                    "warning",
                )

            # =========================
            # BOTBOT/WhatsApp para o USUÁRIO ALVO
            # =========================
            try:
                mensagem_botbot = (
                    f"📅 *Agendamento registrado no sistema*\n\n"
                    f"Olá, {nome}.\n\n"
                    f"A administração da unidade registrou um agendamento em seu nome.\n\n"
                    f"📌 *Tipo:* {descricao_motivo}\n"
                    f"📅 *Data/Período:* {data_str}\n"
                    f"✅ *Status:* {status_label}\n"
                    f"🧾 *Protocolo:* #{primeiro.id}\n"
                    f"👤 *Registrado por:* {admin_nome}\n"
                )

                if tipo_folga == "BH":
                    mensagem_botbot += f"⏱️ *Tempo lançado:* {tempo_bh}\n"
                    if data_ref_str:
                        mensagem_botbot += f"📆 *Data de referência:* {data_ref_str}\n"

                if nome_substituto:
                    mensagem_botbot += f"👥 *Substituto:* {nome_substituto}\n"

                mensagem_botbot += (
                    f"\nA informação já consta no Portal do Servidor.\n\n"
                    f"_Mensagem automática da E.M. José Padin Mouta._"
                )

                enviar_botbot_texto(usuario_alvo, mensagem_botbot)

            except Exception:
                current_app.logger.exception(
                    "Falha ao preparar/enviar BotBot do agendamento criado pelo admin %s",
                    getattr(primeiro, "id", None),
                )

            return redirect(url_for("admin_agendar_para"))

        except Exception as e:
            db.session.rollback()
            flash(f"Erro ao salvar agendamento: {str(e)}", "danger")
            return render_template("admin_agendar_para.html", usuarios=usuarios_ativos)

    return render_template("admin_agendar_para.html", usuarios=usuarios_ativos)


# ===========================================
# CALENDÁRIO
# ===========================================
@app.route("/calendario", methods=["GET", "POST"])
@app.route("/calendario/<int:year>/<int:month>", methods=["GET", "POST"])
@login_required
def calendario(year=None, month=None):
    inicio_ano = 2025
    fim_ano = inicio_ano + 9

    if not year or not month:
        hoje = datetime.date.today()
        year = hoje.year
        month = hoje.month

    while month < 1:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1

    prev_month = 12 if month == 1 else month - 1
    prev_year = year if month > 1 else year - 1
    next_month = 1 if month == 12 else month + 1
    next_year = year if month < 12 else year + 1

    try:
        first_day_of_month = datetime.date(year, month, 1)
        last_day_of_month = datetime.date(
            year, month, calendar.monthrange(year, month)[1]
        )
    except ValueError as e:
        return f"Erro ao calcular datas: {e}", 400

    estados_validos = ["em_espera", "deferido", "indeferido"]

    # ---------------------------
    # AGENDAMENTOS (como já era)
    # ---------------------------
    agendamentos = (
        Agendamento.query.options(joinedload(Agendamento.funcionario)).filter(
            Agendamento.data >= first_day_of_month,
            Agendamento.data <= last_day_of_month,
        )
        .filter(Agendamento.status.in_(estados_validos))
        .filter(~func.lower(Agendamento.motivo).like("%ajuste%"))
        .filter(~func.lower(Agendamento.motivo).like("%recuper%"))
        .all()
    )

    folgas_por_data = {}
    for agendamento in agendamentos:
        folgas_por_data.setdefault(agendamento.data, []).append(agendamento)

    justificativas = JustificativaPonto.query.options(joinedload(JustificativaPonto.usuario)).filter(
        JustificativaPonto.data <= last_day_of_month,
        func.coalesce(JustificativaPonto.data_fim, JustificativaPonto.data) >= first_day_of_month,
        JustificativaPonto.status.in_(estados_validos),
    )
    esquecimentos = EsquecimentoPonto.query.options(joinedload(EsquecimentoPonto.usuario)).filter(
        EsquecimentoPonto.data_esquecimento.between(first_day_of_month, last_day_of_month),
        EsquecimentoPonto.status == "deferido",
    )
    # Registros individuais de ponto ficam visíveis apenas ao titular e à administração.
    if current_user.tipo != "administrador":
        justificativas = justificativas.filter_by(user_id=current_user.id)
        esquecimentos = esquecimentos.filter_by(user_id=current_user.id)

    exibidos = set()

    def incluir_ponto(registro, dia, motivo):
        chave = (registro.user_id, dia, motivo, registro.status)
        if chave in exibidos:
            return
        exibidos.add(chave)
        folgas_por_data.setdefault(dia, []).append({
            "funcionario": registro.usuario,
            "motivo": motivo,
            "status": registro.status,
            "origem": "ponto",
        })

    for registro in justificativas.order_by(JustificativaPonto.id):
        dia = max(registro.data, first_day_of_month)
        fim = min(registro.data_fim or registro.data, last_day_of_month)
        while dia <= fim:
            incluir_ponto(registro, dia, registro.motivo)
            dia += timedelta(days=1)

    for registro in esquecimentos.order_by(EsquecimentoPonto.id):
        incluir_ponto(registro, registro.data_esquecimento, "ESQUECIMENTO")

    # ---------------------------
    # EVENTOS DA ESCOLA (NOVO)
    # ---------------------------
    eventos = (
        Evento.query.filter(Evento.ativo.is_(True))
        .filter(
            (
                # Evento SEM período (apenas data_evento)
                (
                    Evento.data_inicio.is_(None)
                    & Evento.data_fim.is_(None)
                    & (Evento.data_evento >= first_day_of_month)
                    & (Evento.data_evento <= last_day_of_month)
                )
            )
            | (
                # Evento COM período completo
                (
                    Evento.data_inicio.isnot(None)
                    & Evento.data_fim.isnot(None)
                    & (Evento.data_inicio <= last_day_of_month)
                    & (Evento.data_fim >= first_day_of_month)
                )
            )
            | (
                # Evento com só data_inicio
                (
                    Evento.data_inicio.isnot(None)
                    & Evento.data_fim.is_(None)
                    & (Evento.data_inicio >= first_day_of_month)
                    & (Evento.data_inicio <= last_day_of_month)
                )
            )
            | (
                # Evento com só data_fim
                (
                    Evento.data_inicio.is_(None)
                    & Evento.data_fim.isnot(None)
                    & (Evento.data_fim >= first_day_of_month)
                    & (Evento.data_fim <= last_day_of_month)
                )
            )
        )
        .order_by(
            Evento.data_evento.asc(),
            Evento.data_inicio.asc().nullsfirst(),
            Evento.data_fim.asc().nullsfirst(),
            Evento.hora_inicio.asc().nullsfirst(),
            Evento.hora_fim.asc().nullsfirst(),
            Evento.nome.asc(),
        )
        .all()
    )

    eventos_por_data = {}

    def _clamp_date(d, min_d, max_d):
        return max(min_d, min(d, max_d))

    for ev in eventos:
        if ev.data_inicio and ev.data_fim:
            start = _clamp_date(ev.data_inicio, first_day_of_month, last_day_of_month)
            end = _clamp_date(ev.data_fim, first_day_of_month, last_day_of_month)
        elif ev.data_inicio and not ev.data_fim:
            start = end = _clamp_date(
                ev.data_inicio, first_day_of_month, last_day_of_month
            )
        elif ev.data_fim and not ev.data_inicio:
            start = end = _clamp_date(
                ev.data_fim, first_day_of_month, last_day_of_month
            )
        else:
            start = end = _clamp_date(
                ev.data_evento, first_day_of_month, last_day_of_month
            )

        cursor = start
        while cursor <= end:
            eventos_por_data.setdefault(cursor, []).append(ev)
            cursor += datetime.timedelta(days=1)

    return render_template(
        "calendario.html",
        year=year,
        month=month,
        prev_month=prev_month,
        next_month=next_month,
        prev_year=prev_year,
        next_year=next_year,
        folgas_por_data=folgas_por_data,
        rotulos_motivos=MOTIVOS_FORMULARIO_PONTO,
        siglas_motivos=SIGLAS_PONTO,
        eventos_por_data=eventos_por_data,
        days_in_month=calendar.monthrange(year, month)[1],
        calendar=calendar,
        datetime=datetime,
        inicio_ano=inicio_ano,
        fim_ano=fim_ano,
    )


# ===========================================
# NOVA ROTA (NECESSÁRIA PARA O MODAL)
# SOMENTE ADMIN pode atualizar substituto
# Endpoint usado no HTML:
#   POST /admin/agendamento/<id>/substituto
# ===========================================
@app.route("/admin/agendamento/<int:ag_id>/substituto", methods=["POST"])
@login_required
def admin_set_substituto_agendamento(ag_id):
    # ✅ trava no backend (mesmo que alguém force o JS)
    if getattr(current_user, "tipo", "") != "administrador":
        return jsonify({"success": False, "error": "Acesso negado."}), 403

    ag = Agendamento.query.get(ag_id)
    if not ag:
        return jsonify({"success": False, "error": "Agendamento não encontrado."}), 404

    payload = request.get_json(silent=True) or {}
    nome = (payload.get("nome_substituto") or "").strip()

    # opcional: limite defensivo
    if len(nome) > 255:
        return (
            jsonify(
                {
                    "success": False,
                    "error": "Nome do substituto muito longo (máx. 255).",
                }
            ),
            400,
        )

    # vazio => remove
    ag.nome_substituto = nome if nome else None

    try:
        db.session.commit()
        return jsonify({"success": True}), 200
    except Exception:
        db.session.rollback()
        return jsonify({"success": False, "error": "Erro ao salvar substituição."}), 500


# ===========================================
# COMPLETAR DADOS OBRIGATÓRIOS
# ===========================================
@app.route("/informar_dados", methods=["GET", "POST"])
@login_required
def informar_dados():
    usuario = current_user

    if request.method == "POST":
        campos_atualizar = {
            "cpf": request.form.get("cpf"),
            "rg": request.form.get("rg"),
            "data_nascimento": request.form.get("data_nascimento"),
            "celular": request.form.get("celular"),
            "cargo": request.form.get("cargo"),
        }

        for campo, valor in campos_atualizar.items():
            if valor:
                setattr(usuario, campo, valor)

        whatsapp_opt_in_novo = request.form.get("whatsapp_opt_in") == "on"
        if usuario.whatsapp_opt_in != whatsapp_opt_in_novo:
            usuario.whatsapp_opt_in = whatsapp_opt_in_novo
            usuario.whatsapp_opt_in_at = (
                datetime.datetime.utcnow() if whatsapp_opt_in_novo else None
            )

        if campos_atualizar["cargo"]:
            cargos_validos = [
                "Agente Administrativo",
                "Professor I",
                "Professor Adjunto",
                "Professor II",
                "Professor III",
                "Professor IV",
                "Servente I",
                "Servente II",
                "Servente",
                "Diretor de Unidade Escolar",
                "Assistente de Direção",
                "Pedagoga Comunitaria",
                "Assistente Tecnico Pedagogico",
                "Secretario de Unidade Escolar",
                "Educador de Desenvolvimento Infanto Juvenil",
                "Atendente de Educação I",
                "Atendente de Educação II",
                "Trabalhador",
                "Inspetor de Aluno",
            ]
            cargo = campos_atualizar["cargo"]
            if cargo not in cargos_validos:
                flash("Cargo inválido. Por favor, selecione um cargo válido.", "danger")
                return render_template("informar_dados.html", usuario=usuario)

        db.session.commit()
        flash(
            "Dados atualizados com sucesso! Você agora pode acessar o sistema.",
            "success",
        )
        return redirect(url_for("index"))

    return render_template("informar_dados.html", usuario=usuario)


# ===========================================
# REGISTRO
# ===========================================
from email_validator import EmailNotValidError, validate_email


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        nome = request.form["nome"]
        registro = request.form["registro"]
        email = request.form["email"]
        senha = request.form["senha"]
        confirmar_senha = request.form["confirmar_senha"]
        cpf = request.form["cpf"]
        rg = request.form["rg"]
        data_nascimento = request.form["data_nascimento"]
        celular = request.form["celular"]
        cargo = request.form["cargo"]
        whatsapp_opt_in = request.form.get("whatsapp_opt_in") == "on"

        if senha != confirmar_senha:
            flash("As senhas não coincidem", "danger")
            return render_template("register.html")

        try:
            validate_email(email)
        except EmailNotValidError as e:
            flash(f"E-mail inválido: {str(e)}", "danger")
            return render_template("register.html")

        if User.query.filter_by(email=email).first():
            flash("Este e-mail já está em uso", "danger")
            return render_template("register.html")

        campos_obrigatorios = {
            "CPF": cpf,
            "RG": rg,
            "Data de Nascimento": data_nascimento,
            "Celular": celular,
            "Cargo": cargo,
        }
        campos_pendentes = [
            campo for campo, valor in campos_obrigatorios.items() if not valor
        ]
        if campos_pendentes:
            mensagem = (
                f"Os seguintes campos são obrigatórios: {', '.join(campos_pendentes)}."
            )
            flash(mensagem, "danger")
            return render_template("register.html")

        senha_hash = generate_password_hash(senha, method="pbkdf2:sha256")

        new_user = User(
            nome=nome,
            registro=registro,
            email=email,
            senha=senha_hash,
            tipo="funcionario",
            status="pendente",
            cpf=cpf,
            rg=rg,
            data_nascimento=data_nascimento,
            celular=celular,
            whatsapp_opt_in=whatsapp_opt_in,
            whatsapp_opt_in_at=datetime.datetime.utcnow() if whatsapp_opt_in else None,
            cargo=cargo,
        )

        db.session.add(new_user)
        db.session.commit()

        flash(
            "Usuário registrado com sucesso. Aguardando aprovação do administrador.",
            "info",
        )
        return redirect(url_for("login"))

    return render_template("register.html")


# ===========================================
# APROVAR USUÁRIOS
# ===========================================
@app.route("/aprovar_usuarios", methods=["GET", "POST"])
@login_required
def aprovar_usuarios():
    if current_user.tipo != "administrador":
        flash("Você não tem permissão para acessar essa página.", "danger")
        return redirect(url_for("index"))

    usuarios_pendentes = User.query.filter_by(status="pendente").all()

    if request.method == "POST":
        usuario_id = request.form.get("usuario_id")
        acao = request.form.get("acao")

        if acao is None:
            flash("Ação não especificada", "danger")
            return redirect(url_for("aprovar_usuarios"))

        usuario = User.query.get(usuario_id)
        if usuario:
            if acao == "aprovar":
                usuario.status = "aprovado"
                flash(f"Usuário {usuario.nome} aprovado com sucesso!", "success")
            elif acao == "recusar":
                usuario.status = "rejeitado"
                flash(f"Usuário {usuario.nome} recusado.", "danger")

            db.session.commit()

        return redirect(url_for("aprovar_usuarios"))

    return render_template("aprovar_usuarios.html", usuarios=usuarios_pendentes)


# ===========================================
# DELETAR AGENDAMENTO (FUNCIONÁRIO)
# ===========================================
@app.route("/delete_agendamento/<int:id>", methods=["POST"])
@app.route("/minhas_justificativas/<tipo>/<int:id>/cancelar", methods=["POST"])
@login_required
def delete_agendamento(id, tipo="agendamento"):
    if tipo not in ("agendamento", "justificativa"):
        abort(404)
    try:
        registros = _registros_para_excluir_justificativa(tipo, id, current_user.id)
        if not registros:
            abort(404)
        if any(registro.status not in _FOLGA_PENDENTE for registro in registros):
            db.session.rollback()
            flash("Só é possível cancelar solicitações que ainda estão em espera.", "warning")
            return redirect(url_for("minhas_justificativas"), code=303)
        for registro in registros:
            db.session.delete(registro)
        db.session.commit()
        flash("Solicitação cancelada.", "success")
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Erro ao cancelar justificativa %s/%s", tipo, id)
        flash("Não foi possível cancelar a solicitação. Tente novamente.", "danger")

    return redirect(url_for("minhas_justificativas"), code=303)


# ===========================================
# ESQUECIMENTO DE PONTO
# ===========================================
@app.route("/relatar_esquecimento", methods=["GET", "POST"])
@login_required
def relatar_esquecimento():
    if request.method == "POST":
        return _registrar_esquecimento_ponto(
            request.form.get("data_esquecimento"), request.form.get("motivo") or None
        )
    return render_template("relatar_esquecimento.html")


def _registrar_esquecimento_ponto(data_informada, observacao=None):
    def formulario(status):
        if request.endpoint == "relatar_esquecimento":
            return render_template("relatar_esquecimento.html"), status
        return _render_agendar_ponto(), status

    try:
        nova_data = date.fromisoformat(data_informada or "")
        marcacoes = {
            campo: _parse_hora_ponto(request.form.get(campo))
            for campo in _MARCACOES_ESQUECIMENTO
        }
    except ValueError:
        flash("Informe uma data e horários válidos.", "danger")
        return formulario(400)
    if not any(marcacoes.values()):
        flash("Você deve preencher ao menos um campo de horário.", "danger")
        return formulario(400)

    try:
        if _claim_form_submission():
            db.session.add(EsquecimentoPonto(
                user_id=current_user.id, nome=current_user.nome, registro=current_user.registro,
                data_esquecimento=nova_data, motivo=observacao, status="deferido", **marcacoes,
            ))
            db.session.commit()
            flash("A declaração já está disponível em Minhas Justificativas.", "esquecimento_deferido")
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Falha ao salvar esquecimento de ponto")
        flash("Não foi possível salvar o esquecimento. Tente novamente.", "danger")
        return formulario(500)

    return _voltar_ao_formulario_ponto("ESQUECIMENTO")


# ===========================================
# Helpers (relatórios; CSRF para AJAX)
# ===========================================
try:
    from flask_wtf.csrf import validate_csrf
except Exception:
    validate_csrf = None


def _periodo_pagamento_10a9(
    mes: int, ano: int
) -> tuple[datetime.datetime, datetime.datetime]:
    if mes < 1 or mes > 12:
        raise ValueError("Mês inválido (1-12)")
    if mes == 1:
        mes_anterior = 12
        ano_anterior = ano - 1
    else:
        mes_anterior = mes - 1
        ano_anterior = ano
    inicio = datetime.datetime(ano_anterior, mes_anterior, 10, 0, 0, 0)
    fim = datetime.datetime(ano, mes, 9, 23, 59, 59)
    return inicio, fim


def _csrf_ok_from_header(req: request) -> bool:
    if validate_csrf is None:
        return True
    token = req.headers.get("X-CSRFToken") or req.headers.get("X-CSRF-Token")
    if not token:
        return False
    try:
        validate_csrf(token)
        return True
    except Exception:
        return False


# ===========================================
# RELATÓRIO PONTO (10 a 9)
# ===========================================

from sqlalchemy.orm import joinedload


def _relatorio_norm_text(value):
    return " ".join(str(value or "").strip().split()).casefold()


def _relatorio_parse_bool(value):
    if value is None:
        return None

    v = str(value).strip().lower()
    if v in ("", "todos", "all"):
        return None
    if v in ("1", "true", "t", "sim", "s", "yes", "y", "conferido", "conferidos"):
        return True
    if v in ("0", "false", "f", "nao", "não", "n", "no", "pendente", "pendentes"):
        return False
    return None


def _relatorio_registro_key(value):
    s = str(value or "").strip()
    if s.isdigit():
        return int(s)
    return s.casefold()


@app.route("/relatorio_ponto")
@login_required
def relatorio_ponto():
    if getattr(current_user, "tipo", "").lower() != "administrador":
        flash("Acesso negado.", "danger")
        return redirect(url_for("index"))

    meses = [
        "Janeiro",
        "Fevereiro",
        "Março",
        "Abril",
        "Maio",
        "Junho",
        "Julho",
        "Agosto",
        "Setembro",
        "Outubro",
        "Novembro",
        "Dezembro",
    ]

    mes_selecionado = request.args.get("mes", type=int)
    ano_selecionado = request.args.get("ano", type=int) or datetime.datetime.now().year
    incluir_em_espera = request.args.get("incluir_em_espera") == "1"
    status_relatorio = _STATUS_DECLARACAO_PONTO if incluir_em_espera else ("deferido",)

    # Filtros/ordenação opcionais no backend
    busca = (request.args.get("q") or "").strip()
    tipo_filtro = (request.args.get("tipo") or "todos").strip()
    motivo_filtro = (request.args.get("motivo") or "").strip()
    conferido_filtro = _relatorio_parse_bool(request.args.get("conferido"))
    ordenar_por = (request.args.get("ordenar_por") or "data").strip().lower()
    direcao = (request.args.get("direcao") or "asc").strip().lower()

    if direcao not in ("asc", "desc"):
        direcao = "asc"

    if ordenar_por not in ("data", "nome", "registro", "tipo", "motivo"):
        ordenar_por = "data"

    registros = []
    periodo_inicio = None
    periodo_fim = None

    if mes_selecionado:
        try:
            periodo_inicio, periodo_fim = _periodo_pagamento_10a9(
                mes_selecionado, ano_selecionado
            )
        except ValueError:
            flash("Parâmetros de mês/ano inválidos.", "danger")
            return redirect(url_for("relatorio_ponto"))

        # =========================
        # AGENDAMENTOS
        # Deferidos por padrão. Em espera só entra sob solicitação explícita.
        # =========================
        agendamentos = (
            Agendamento.query.join(Agendamento.funcionario)
            .options(joinedload(Agendamento.funcionario))
            .filter(
                User.ativo.is_(True),
                Agendamento.data >= periodo_inicio.date(),
                Agendamento.data <= periodo_fim.date(),
                func.lower(Agendamento.status).in_(status_relatorio),
            )
            .all()
        )

        for ag in agendamentos:
            if not ag.funcionario:
                continue

            nome_usuario = (getattr(ag.funcionario, "nome", "") or "").strip()
            registro_usuario = (getattr(ag.funcionario, "registro", "") or "").strip()
            motivo = (getattr(ag, "motivo", "") or "").strip()

            registros.append(
                {
                    "id": ag.id,
                    "usuario": ag.funcionario,
                    "registro": registro_usuario,
                    "tipo": "Agendamento",
                    "tipo_slug": "agendamento",
                    "data": ag.data,
                    "motivo": motivo or "Sem Motivo",
                    "em_espera": not _is_agendamento_deferido(ag),
                    "declaracao_url": url_for("agendamento_declaracao_ponto", agendamento_id=ag.id)
                    if _agendamento_tem_declaracao_ponto(ag) else None,
                    "horapentrada": "—",
                    "horapsaida": "—",
                    "horasentrada": "—",
                    "horassaida": "—",
                    "conferido": bool(getattr(ag, "conferido", False)),
                    # chaves normalizadas para filtro/ordenação
                    "_nome_norm": _relatorio_norm_text(nome_usuario),
                    "_registro_key": _relatorio_registro_key(registro_usuario),
                    "_tipo_norm": _relatorio_norm_text("Agendamento"),
                    "_motivo_norm": _relatorio_norm_text(motivo),
                    "_busca_blob": _relatorio_norm_text(
                        f"{registro_usuario} {nome_usuario} Agendamento {motivo} "
                        f"{ag.data.strftime('%d/%m/%Y') if ag.data else ''}"
                    ),
                }
            )

        # =========================
        # ESQUECIMENTOS DE PONTO
        # =========================
        esquecimentos = (
            EsquecimentoPonto.query.join(EsquecimentoPonto.usuario)
            .options(joinedload(EsquecimentoPonto.usuario))
            .filter(
                User.ativo.is_(True),
                EsquecimentoPonto.data_esquecimento >= periodo_inicio.date(),
                EsquecimentoPonto.data_esquecimento <= periodo_fim.date(),
            )
            .all()
        )

        for esc in esquecimentos:
            if not esc.usuario:
                continue

            nome_usuario = (getattr(esc.usuario, "nome", "") or "").strip()
            registro_usuario = (getattr(esc.usuario, "registro", "") or "").strip()
            observacao = (esc.motivo or "").strip()
            motivo = MOTIVOS_DECLARACAO_PONTO["ESQUECIMENTO"]

            registros.append(
                {
                    "id": esc.id,
                    "usuario": esc.usuario,
                    "registro": registro_usuario,
                    "tipo": "Esquecimento de Ponto",
                    "tipo_slug": "esquecimento",
                    "data": esc.data_esquecimento,
                    "motivo": motivo,
                    "observacao": observacao,
                    "declaracao_url": url_for("esquecimento_ponto_declaracao", esquecimento_id=esc.id)
                    if esc.status == "deferido" and any(getattr(esc, campo) is not None for campo in _MARCACOES_ESQUECIMENTO)
                    else None,
                    "horapentrada": esc.hora_primeira_entrada or "—",
                    "horapsaida": esc.hora_primeira_saida or "—",
                    "horasentrada": esc.hora_segunda_entrada or "—",
                    "horassaida": esc.hora_segunda_saida or "—",
                    "conferido": bool(getattr(esc, "conferido", False)),
                    # chaves normalizadas para filtro/ordenação
                    "_nome_norm": _relatorio_norm_text(nome_usuario),
                    "_registro_key": _relatorio_registro_key(registro_usuario),
                    "_tipo_norm": _relatorio_norm_text("Esquecimento de Ponto"),
                    "_motivo_norm": _relatorio_norm_text(f"{motivo} {observacao}"),
                    "_busca_blob": _relatorio_norm_text(
                        f"{registro_usuario} {nome_usuario} {motivo} {observacao} "
                        f"{esc.data_esquecimento.strftime('%d/%m/%Y') if esc.data_esquecimento else ''}"
                    ),
                }
            )

        justificativas = (
            JustificativaPonto.query.join(JustificativaPonto.usuario)
            .options(joinedload(JustificativaPonto.usuario))
            .filter(
                User.ativo.is_(True),
                JustificativaPonto.status.in_(status_relatorio),
                JustificativaPonto.data <= periodo_fim.date(),
                func.coalesce(JustificativaPonto.data_fim, JustificativaPonto.data) >= periodo_inicio.date(),
            )
            .all()
        )
        for pedido in justificativas:
            usuario = pedido.usuario
            motivo = MOTIVOS_NOVA_JUSTIFICATIVA.get(pedido.motivo, pedido.motivo)
            observacao = pedido.descricao or ""
            registros.append({
                "id": pedido.id,
                "usuario": usuario,
                "registro": usuario.registro,
                "tipo": "Justificativa",
                "tipo_slug": "justificativa",
                "data": pedido.data,
                "data_fim": pedido.data_fim,
                "motivo": motivo,
                "em_espera": not _is_agendamento_deferido(pedido),
                "observacao": observacao,
                "intervalo": pedido.intervalo,
                "declaracao_url": url_for("justificativa_ponto_declaracao", pedido_id=pedido.id)
                if _justificativa_tem_declaracao_ponto(pedido) else None,
                "conferido": pedido.conferido,
                "_nome_norm": _relatorio_norm_text(usuario.nome),
                "_registro_key": _relatorio_registro_key(usuario.registro),
                "_tipo_norm": "justificativa",
                "_motivo_norm": _relatorio_norm_text(f"{motivo} {observacao}"),
                "_busca_blob": _relatorio_norm_text(
                    f"{usuario.registro} {usuario.nome} Justificativa {motivo} "
                    f"{observacao} {pedido.data:%d/%m/%Y}"
                ),
            })

        # =========================
        # FILTROS OPCIONAIS NO BACKEND
        # =========================
        busca_norm = _relatorio_norm_text(busca)
        tipo_filtro_norm = _relatorio_norm_text(tipo_filtro)
        motivo_filtro_norm = _relatorio_norm_text(motivo_filtro)

        if busca_norm:
            registros = [r for r in registros if busca_norm in r.get("_busca_blob", "")]

        if tipo_filtro_norm and tipo_filtro_norm != "todos":
            registros = [
                r for r in registros if r.get("_tipo_norm", "") == tipo_filtro_norm
            ]

        if motivo_filtro_norm:
            registros = [
                r for r in registros if motivo_filtro_norm in r.get("_motivo_norm", "")
            ]

        if conferido_filtro is not None:
            registros = [
                r
                for r in registros
                if bool(r.get("conferido", False)) is conferido_filtro
            ]

        # =========================
        # ORDENAÇÃO NO BACKEND
        # =========================
        if ordenar_por == "nome":
            registros.sort(
                key=lambda r: (
                    r.get("_nome_norm", ""),
                    r.get("data") or datetime.datetime.min.date(),
                ),
                reverse=(direcao == "desc"),
            )
        elif ordenar_por == "registro":
            registros.sort(
                key=lambda r: (
                    r.get("_registro_key", ""),
                    r.get("data") or datetime.datetime.min.date(),
                ),
                reverse=(direcao == "desc"),
            )
        elif ordenar_por == "tipo":
            registros.sort(
                key=lambda r: (
                    r.get("_tipo_norm", ""),
                    r.get("_nome_norm", ""),
                    r.get("data") or datetime.datetime.min.date(),
                ),
                reverse=(direcao == "desc"),
            )
        elif ordenar_por == "motivo":
            registros.sort(
                key=lambda r: (
                    r.get("_motivo_norm", ""),
                    r.get("_nome_norm", ""),
                    r.get("data") or datetime.datetime.min.date(),
                ),
                reverse=(direcao == "desc"),
            )
        else:
            registros.sort(
                key=lambda r: (
                    r.get("data") or datetime.datetime.min.date(),
                    r.get("_nome_norm", ""),
                ),
                reverse=(direcao == "desc"),
            )

    return render_template(
        "relatorio_ponto.html",
        registros=registros,
        meses=meses,
        mes_selecionado=mes_selecionado,
        ano_selecionado=ano_selecionado,
        periodo_inicio=periodo_inicio,
        periodo_fim=periodo_fim,
        incluir_em_espera=incluir_em_espera,
        # mantém filtros disponíveis no template
        q=busca,
        tipo_filtro=tipo_filtro,
        motivo_filtro=motivo_filtro,
        conferido_filtro=request.args.get("conferido", "todos"),
        ordenar_por=ordenar_por,
        direcao=direcao,
    )


# ===========================================
# ATUALIZAR CONFERIDO
# ===========================================
@csrf.exempt
@app.route("/atualizar_conferido", methods=["POST"])
@login_required
def atualizar_conferido():
    if getattr(current_user, "tipo", "").lower() != "administrador":
        return jsonify({"success": False, "error": "Acesso negado."}), 403

    if not _csrf_ok_from_header(request):
        return jsonify({"success": False, "error": "CSRF inválido ou ausente."}), 400

    data_json = request.get_json(silent=True) or {}
    registro_id = data_json.get("id")
    tipo = data_json.get("tipo")
    status = data_json.get("conferido")

    if registro_id in (None, "") or not tipo or status is None:
        return jsonify({"success": False, "error": "Dados inválidos."}), 400

    try:
        registro_id = int(registro_id)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "ID inválido."}), 400

    tipo_norm = str(tipo).strip().lower()

    if tipo_norm == "agendamento":
        registro = Agendamento.query.filter(
            Agendamento.id == registro_id, func.lower(Agendamento.status) == "deferido"
        ).first()
    elif tipo_norm in ("esquecimento de ponto", "esquecimento", "esquecimento_ponto"):
        registro = EsquecimentoPonto.query.get(registro_id)
    elif tipo_norm == "justificativa":
        registro = JustificativaPonto.query.filter_by(id=registro_id, status="deferido").first()
    else:
        return jsonify({"success": False, "error": "Tipo inválido."}), 400

    if not registro:
        return jsonify({"success": False, "error": "Registro não encontrado."}), 404

    try:
        registro.conferido = bool(status)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(
            "Erro ao atualizar conferido do relatório de ponto: %s", e
        )
        return jsonify({"success": False, "error": "Erro ao salvar no banco."}), 500

    return jsonify(
        {
            "success": True,
            "id": registro_id,
            "tipo": tipo,
            "conferido": bool(registro.conferido),
        }
    )


# ===========================================
# DEFERIR FOLGAS
# ===========================================
_FOLGA_PENDENTE = ("em_espera", "pendente")


def _servidor_analise_ponto(pedido):
    return pedido.usuario if isinstance(pedido, JustificativaPonto) else pedido.funcionario


def _referencia_analise_ponto(pedido):
    # Os IDs do agendamento continuam aceitos no formato antigo.
    return f"justificativa:{pedido.id}" if isinstance(pedido, JustificativaPonto) else str(pedido.id)


def _separar_referencias_analise_ponto(valores):
    agendamentos, justificativas = set(), set()
    for valor in valores:
        codigo = valor.removeprefix("justificativa:")
        if not re.fullmatch(r"[0-9]{1,10}", codigo) or not 0 < int(codigo) <= 2147483647:
            raise ValueError("Identificador de justificativa inválido")
        (justificativas if valor != codigo else agendamentos).add(int(codigo))
    return sorted(agendamentos), sorted(justificativas)


def _chave_solicitacao_folga(folga):
    if folga.motivo == "LM" and folga.lote_id:
        return (folga.funcionario_id, folga.lote_id)
    return (folga.id,)


def _agrupar_solicitacoes_folga(registros):
    grupos = defaultdict(list)
    for folga in sorted(registros, key=lambda f: (f.data, f.id)):
        grupos[_chave_solicitacao_folga(folga)].append(folga)
    return grupos


def _ordem_solicitacao_folga(folga):
    return (folga.solicitado_em or datetime.datetime.max, folga.id)


def _periodo_solicitacao_folga(registros):
    return registros[0].data, max(f.data_fim or f.data for f in registros)


def _formatar_periodo_folga(inicio, fim):
    data = inicio.strftime("%d/%m/%Y")
    return data if inicio == fim else f"{data} a {fim:%d/%m/%Y}"


def _carregar_selecao_folgas(ids):
    if not ids:
        return [], 0
    alvos = Agendamento.query.filter(Agendamento.id.in_(ids)).all()
    chaves = {_chave_solicitacao_folga(folga) for folga in alvos}
    lotes = [chave for chave in chaves if len(chave) == 2]
    filtro = Agendamento.id.in_(ids)
    if lotes:
        filtro = or_(
            filtro,
            (Agendamento.motivo == "LM")
            & tuple_(Agendamento.funcionario_id, Agendamento.lote_id).in_(lotes),
        )
    registros = (
        Agendamento.query.filter(filtro)
        .options(selectinload(Agendamento.funcionario))
        .order_by(Agendamento.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    pendentes = []
    indisponiveis = len(ids) - len(alvos)
    for grupo in _agrupar_solicitacoes_folga(registros).values():
        if all(folga.status in _FOLGA_PENDENTE for folga in grupo):
            pendentes.append(grupo)
        else:
            indisponiveis += 1
    return sorted(pendentes, key=lambda g: _ordem_solicitacao_folga(g[0])), indisponiveis


def _carregar_selecao_ponto(agendamento_ids, justificativa_ids):
    grupos, indisponiveis = _carregar_selecao_folgas(agendamento_ids)
    if justificativa_ids:
        pedidos = (
            JustificativaPonto.query.options(selectinload(JustificativaPonto.usuario))
            .filter(JustificativaPonto.id.in_(justificativa_ids), JustificativaPonto.status == "em_espera")
            .order_by(JustificativaPonto.id).with_for_update().all()
        )
        grupos.extend([pedido] for pedido in pedidos)
        indisponiveis += len(justificativa_ids) - len(pedidos)
    grupos.sort(key=lambda grupo: (*_ordem_solicitacao_folga(grupo[0]), _referencia_analise_ponto(grupo[0])))
    return grupos, indisponiveis


def _dados_conflitos_folgas(grupos):
    cargos = {(g[0].funcionario.cargo or "").strip().lower() for g in grupos} - {""}
    if not cargos:
        return []

    periodos = [_periodo_solicitacao_folga(grupo) for grupo in grupos]
    registros = (
        Agendamento.query.join(User, Agendamento.funcionario_id == User.id)
        .options(contains_eager(Agendamento.funcionario))
        .filter(
            func.lower(func.trim(User.cargo)).in_(cargos),
            Agendamento.status.in_((*_FOLGA_PENDENTE, "deferido")),
            Agendamento.data <= max(fim for _, fim in periodos),
            func.coalesce(Agendamento.data_fim, Agendamento.data)
            >= min(inicio for inicio, _ in periodos),
        )
        .all()
    )

    candidatos = defaultdict(list)
    for folga in sorted(registros, key=lambda f: (f.data, f.id)):
        # Um lote legado pode ter dias com status diferentes.
        candidatos[(_chave_solicitacao_folga(folga), folga.status == "deferido")].append(folga)

    selecionadas = {_chave_solicitacao_folga(g[0]) for g in grupos}
    avisos = []
    for grupo, (inicio, fim) in zip(grupos, periodos):
        folga = grupo[0]
        cargo = (folga.funcionario.cargo or "").strip().lower()
        conflitos = []
        for (chave, deferida), outros in candidatos.items():
            outro = outros[0]
            if outro.funcionario_id == folga.funcionario_id:
                continue
            if (outro.funcionario.cargo or "").strip().lower() != cargo:
                continue
            outro_inicio, outro_fim = _periodo_solicitacao_folga(outros)
            comum_inicio = max(inicio, outro_inicio)
            comum_fim = min(fim, outro_fim)
            if comum_inicio > comum_fim:
                continue
            anterior = (
                not deferida
                and outro.solicitado_em is not None
                and folga.solicitado_em is not None
                and outro.solicitado_em < folga.solicitado_em
            )
            conflitos.append(
                {
                    "id": outro.id,
                    "nome": outro.funcionario.nome,
                    "cargo": outro.funcionario.cargo,
                    "periodo": _formatar_periodo_folga(comum_inicio, comum_fim),
                    "solicitado_em": outro.solicitado_em,
                    "deferida": deferida,
                    "anterior": anterior,
                    "selecionada": not deferida and chave in selecionadas,
                }
            )
        if conflitos:
            conflitos.sort(
                key=lambda c: (
                    not c["deferida"],
                    c["solicitado_em"] or datetime.datetime.max,
                    c["id"],
                )
            )
            avisos.append(
                {
                    "id": folga.id,
                    "nome": folga.funcionario.nome,
                    "cargo": folga.funcionario.cargo,
                    "periodo": _formatar_periodo_folga(inicio, fim),
                    "solicitado_em": folga.solicitado_em,
                    "conflitos": conflitos,
                }
            )
    return avisos


def _resumo_revisao_folgas(grupos, avisos, ids):
    # O token vincula a confirmacao exatamente aos nomes, periodos e status vistos.
    dados = {
        "admin_id": current_user.id,
        "ids": ids,
        "pendentes": [
            (
                _referencia_analise_ponto(g[0]), _servidor_analise_ponto(g[0]).id,
                g[0].motivo, g[0].solicitado_em, _periodo_solicitacao_folga(g),
            )
            for g in grupos
        ],
        "avisos": avisos,
    }
    return hashlib.sha256(json.dumps(dados, sort_keys=True, default=str).encode()).hexdigest()


def _registrar_decisao_folga(grupo, status):
    folga = grupo[0]
    usuario = folga.funcionario
    consome_bh = status == "deferido" and folga.motivo == "BH"
    if consome_bh:
        total_minutos = (folga.horas or 0) * 60 + (folga.minutos or 0)
        if _calcular_bh_usuario(usuario.id, usuario)["saldo_disponivel_min"] < total_minutos:
            return False
        db.session.add(
            BancoDeHoras(
                funcionario_id=usuario.id,
                horas=folga.horas or 0,
                minutos=folga.minutos or 0,
                total_minutos=total_minutos,
                data_realizacao=folga.data,
                motivo=folga.motivo,
                status="Deferida",
                data_criacao=datetime.datetime.utcnow(),
            )
        )

    for registro in grupo:
        registro.status = status

    if consome_bh:
        usuario.banco_horas = _calcular_bh_usuario(usuario.id, usuario)["saldo_disponivel_min"]
    return True


def _comunicar_decisao_folga(folga_principal, usuario, novo_status, periodo_str):
    falhou = False
    # ✅ Protocolo: 1x (para o principal)
    try:
        gerar_protocolo_agendamento_pdf(folga_principal, usuario)
    except Exception:
        current_app.logger.exception(
            "Falha ao regenerar protocolo PDF do agendamento %s",
            folga_principal.id,
        )
        falhou = True

    if novo_status == "deferido" and _agendamento_tem_declaracao_ponto(
        folga_principal
    ):
        try:
            gerar_declaracao_ponto_pdf(folga_principal, usuario)
        except Exception:
            current_app.logger.exception(
                "Falha ao gerar declaracao de ponto do agendamento %s",
                folga_principal.id,
            )
            falhou = True

    try:
        motivo_n = (folga_principal.motivo or "Agendamento").strip()
        decisao_n = (
            "deferido" if novo_status == "deferido" else "indeferido"
        )
        _create_user_notification(
            usuario.id,
            "Justificativa deferida" if novo_status == "deferido" else "Justificativa indeferida",
            body=f"{MOTIVOS_FORMULARIO_PONTO.get(motivo_n, motivo_n)} · {periodo_str}.",
            level="success" if novo_status == "deferido" else "danger",
            url=url_for("minhas_justificativas"),
            kind=f"agendamento_{decisao_n}",
            entity_type="agendamento",
            entity_id=folga_principal.id,
        )
    except Exception:
        current_app.logger.exception(
            "Falha ao preparar notificacao de decisao do agendamento %s",
            folga_principal.id,
        )
        falhou = True

    # =========================
    # E-mails de notificação (PADRÃO PREMIUM)
    # ✅ LOTE LM: 1 e-mail (usa folga_principal + período do lote)
    # =========================
    def _escape(s):
        if s is None:
            return ""
        return (
            str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;")
        )

    def _format_tempo_bh(h, m):
        h = int(h or 0)
        m = int(m or 0)
        parts = []
        if h > 0:
            parts.append(f"{h}h")
        if m > 0:
            parts.append(f"{m}min")
        return " ".join(parts) if parts else "0min"

    def build_email_html(
        title, greeting_name, lead, paragraphs, summary_rows, note_lines=None
    ):
        greeting_name = _escape(greeting_name)
        title = _escape(title)
        note_lines = note_lines or []

        p_html = ""
        for p in paragraphs:
            if p:
                p_html += f'<p style="margin:0 0 12px 0;">{p}</p>'

        rows_html = ""
        for k, v in summary_rows:
            if v is None or v == "":
                continue
            rows_html += f"""
              <tr>
                <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#555;font-weight:600;white-space:nowrap;">
                  {_escape(k)}
                </td>
                <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#222;">
                  {v}
                </td>
              </tr>
            """

        notes_html = ""
        if note_lines:
            li = "".join(
                [
                    f"<li style='margin:0 0 6px 0;'>{x}</li>"
                    for x in note_lines
                    if x
                ]
            )
            notes_html = f"""
              <div style="margin-top:14px;padding:12px 12px;border:1px dashed #D7D7D7;border-radius:10px;background:#FAFAFA;">
                <div style="font-weight:700;color:#333;margin-bottom:8px;">Observações</div>
                <ul style="margin:0 0 0 18px;padding:0;color:#444;">
                  {li}
                </ul>
              </div>
            """

        return f"""
        <html>
          <body style="margin:0;padding:0;background:#F4F6F8;">
            <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F4F6F8;padding:24px 0;">
              <tr>
                <td align="center" style="padding:0 12px;">
                  <table role="presentation" width="640" cellspacing="0" cellpadding="0" style="width:100%;max-width:640px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E6E6E6;">
                    <tr>
                      <td style="padding:18px 20px;background:#0F172A;color:#FFFFFF;">
                        <div style="font-size:14px;opacity:.9;">E.M José Padin Mouta</div>
                        <div style="font-size:20px;font-weight:800;margin-top:6px;letter-spacing:0.2px;">{title}</div>
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:20px 20px 6px 20px;color:#111827;font-family:Arial,sans-serif;line-height:1.6;">
                        <p style="margin:0 0 12px 0;">Prezado(a) Senhor(a) <strong>{greeting_name}</strong>,</p>
                        <p style="margin:0 0 14px 0;color:#111827;">
                          {lead}
                        </p>

                        {p_html}

                        <div style="margin:16px 0 10px 0;font-weight:800;color:#111827;">Resumo</div>

                        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #EAEAEA;border-radius:12px;overflow:hidden;">
                          {rows_html}
                        </table>

                        {notes_html}

                        <div style="margin-top:18px;border-top:1px solid #EEEEEE;padding-top:14px;color:#374151;">
                          <p style="margin:0 0 4px 0;">Atenciosamente,</p>
                          <p style="margin:0;font-weight:700;">Nilson Cruz</p>
                          <p style="margin:0;">Secretário da Unidade Escolar</p>
                          <p style="margin:0;">3496-5321</p>
                          <p style="margin:0;">E.M José Padin Mouta</p>
                        </div>
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:12px 20px;background:#FAFAFA;color:#6B7280;font-size:12px;font-family:Arial,sans-serif;">
                        Mensagem automática do sistema para fins administrativos.
                      </td>
                    </tr>
                  </table>
                </td>
              </tr>
            </table>
          </body>
        </html>
        """

    def build_email_text(
        subject_title,
        greeting_name,
        lead,
        paragraphs,
        summary_rows,
        note_lines=None,
    ):
        note_lines = note_lines or []
        lines = []
        lines.append(f"E.M José Padin Mouta – {subject_title}")
        lines.append("")
        lines.append(f"Prezado(a) Senhor(a) {greeting_name},")
        lines.append("")
        lines.append(lead)
        lines.append("")
        for p in paragraphs:
            if p:
                txt = (
                    p.replace("<strong>", "")
                    .replace("</strong>", "")
                    .replace("<u>", "")
                    .replace("</u>", "")
                )
                lines.append(txt)
                lines.append("")
        lines.append("Resumo:")
        for k, v in summary_rows:
            if v is None or v == "":
                continue
            vv = (
                str(v)
                .replace("<strong>", "")
                .replace("</strong>", "")
                .replace("<span", "")
                .replace("</span>", "")
            )
            lines.append(f"- {k}: {vv}")
        if note_lines:
            lines.append("")
            lines.append("Observações:")
            for n in note_lines:
                if n:
                    lines.append(f"- {n}")
        lines.append("")
        lines.append("Atenciosamente,")
        lines.append("Nilson Cruz")
        lines.append("Secretário da Unidade Escolar")
        lines.append("3496-5321")
        lines.append("E.M José Padin Mouta")
        return "\n".join(lines)

    # Mapeamento amigável
    descricao_motivo = {
        "AB": "Abonada (AB)",
        "BH": "Banco de Horas (BH)",
        "DS": "Doação de Sangue (DS)",
        "TRE": "TRE",
        "LM": "Licença Médica (LM)",
        "FS": "Falta Simples (FS)",
        "DL": "Dispensa Legal (DL)",
    }.get(folga_principal.motivo, "Agendamento")

    tempo_bh = _format_tempo_bh(folga_principal.horas, folga_principal.minutos)
    data_ref_str = (
        folga_principal.data_referencia.strftime("%d/%m/%Y")
        if getattr(folga_principal, "data_referencia", None)
        else None
    )
    nome_substituto = getattr(folga_principal, "nome_substituto", None)
    cargo_usuario = getattr(usuario, "cargo", None) or "—"
    decisao = "DEFERIDO" if novo_status == "deferido" else "INDEFERIDO"

    badge_decisao = (
        "<span style='font-weight:800;color:#16A34A;'>DEFERIDO</span>"
        if novo_status == "deferido"
        else "<span style='font-weight:800;color:#DC2626;'>INDEFERIDO</span>"
    )

    resumo = [
        ("Protocolo", f"<strong>#{_escape(folga_principal.id)}</strong>"),
        ("Servidor(a)", f"<strong>{_escape(usuario.nome)}</strong>"),
        ("Cargo", _escape(cargo_usuario)),
        ("Motivo", f"<strong>{_escape(descricao_motivo)}</strong>"),
        ("Período", f"<strong>{_escape(periodo_str)}</strong>"),
        ("Decisão", badge_decisao),
    ]

    if folga_principal.motivo == "BH":
        resumo.append(("Tempo (BH)", f"<strong>{_escape(tempo_bh)}</strong>"))
        if data_ref_str:
            resumo.append(("Data de referência", _escape(data_ref_str)))

    if nome_substituto:
        resumo.append(("Substituição", "Sim"))
        resumo.append(
            ("Substituto", f"<strong>{_escape(nome_substituto)}</strong>")
        )
    else:
        resumo.append(("Substituição", "Não"))

    notes = []
    motivo_comunicacao = folga_principal.motivo in ("LM", "DL", "DS", "FS")

    if novo_status == "deferido":
        if folga_principal.motivo == "LM":
            assunto = "E.M José Padin Mouta – Ciência de Licença Médica (LM) registrada"
            title = "Ciência administrativa – Licença Médica (LM)"
            lead = (
                f"A direção <strong>tomou ciência</strong> da sua comunicação de "
                f"<strong>Licença Médica (LM)</strong> para o período <strong>{_escape(periodo_str)}</strong>."
            )
            paragraphs = [
                "Este retorno é <strong>administrativo</strong>, para organização interna (cobertura/substituição).",
                "<strong>Importante:</strong> concessão/homologação/indeferimento de LM é responsabilidade da <strong>Prefeitura/órgão central</strong>. "
                "A escola <strong>não defere nem indefere</strong> Licença Médica.",
                "No sistema, o status <strong style='color:#16A34A;'>DEFERIDO</strong> indica apenas <strong>ciência administrativa</strong>.",
            ]
        else:
            assunto = (
                "E.M José Padin Mouta – Solicitação deferida"
                if not motivo_comunicacao
                else "E.M José Padin Mouta – Ciência registrada"
            )
            title = (
                "Solicitação deferida"
                if not motivo_comunicacao
                else "Ciência administrativa"
            )
            lead = (
                f"Sua solicitação de <strong>{_escape(descricao_motivo)}</strong> "
                f"para o período <strong>{_escape(periodo_str)}</strong> foi <strong style='color:#16A34A;'>DEFERIDA</strong>."
            )
            paragraphs = [
                "Caso precise de ajustes, procure a secretaria da unidade."
            ]

        if nome_substituto:
            notes.append(
                f"Substituição registrada: <strong>{_escape(nome_substituto)}</strong>."
            )

    else:
        if motivo_comunicacao:
            assunto = (
                "E.M José Padin Mouta – Atualização de registro (indeferido)"
            )
            title = "Atualização de registro – Indeferido"
            lead = (
                f"Seu registro de <strong>{_escape(descricao_motivo)}</strong> para o período "
                f"<strong>{_escape(periodo_str)}</strong> foi marcado como <strong style='color:#DC2626;'>INDEFERIDO</strong> no sistema."
            )
            paragraphs = [
                "Este retorno é administrativo. Se houver necessidade de correção/reenvio de informação, "
                "favor entrar em contato com a secretaria da unidade.",
            ]
            if folga_principal.motivo == "LM":
                notes.append(
                    "Licença Médica: concessão/homologação é responsabilidade do órgão central. A escola não concede LM."
                )
            if folga_principal.motivo in ("DL", "DS", "FS"):
                notes.append(
                    "Quando aplicável, o status no sistema é apenas sinalização/organização interna."
                )
        else:
            assunto = "E.M José Padin Mouta – Solicitação indeferida"
            title = "Solicitação indeferida"
            lead = (
                f"Sua solicitação de <strong>{_escape(descricao_motivo)}</strong> para o período "
                f"<strong>{_escape(periodo_str)}</strong> foi <strong style='color:#DC2626;'>INDEFERIDA</strong>."
            )
            paragraphs = [
                "Para esclarecimentos, procure a direção/secretaria da unidade."
            ]

    mensagem_html = build_email_html(
        title=title,
        greeting_name=usuario.nome,
        lead=lead,
        paragraphs=paragraphs,
        summary_rows=resumo,
        note_lines=notes,
    )

    mensagem_texto = build_email_text(
        subject_title=title,
        greeting_name=usuario.nome,
        lead=f"Atualização do seu registro: {descricao_motivo} – {periodo_str} – {decisao}.",
        paragraphs=[
            "Este e-mail é uma notificação automática do sistema.",
            (
                "LM/DL/DS/FS: o fluxo no sistema é administrativo (ciência/sinalização)."
                if motivo_comunicacao
                else "Solicitações: o status indica decisão administrativa no sistema."
            ),
        ],
        summary_rows=[
            ("Protocolo", f"#{folga_principal.id}"),
            ("Motivo", descricao_motivo),
            ("Período", periodo_str),
            ("Decisão", decisao),
            ("Tempo (BH)", tempo_bh if folga_principal.motivo == "BH" else ""),
            (
                "Data de referência",
                data_ref_str if folga_principal.motivo == "BH" else "",
            ),
            ("Substituição", "Sim" if nome_substituto else "Não"),
            ("Substituto", nome_substituto or ""),
        ],
        note_lines=[
            (
                "Licença Médica: concessão/homologação é responsabilidade do órgão central."
                if folga_principal.motivo == "LM"
                else None
            ),
        ],
    )

    try:
        enviar_email(usuario.email, assunto, mensagem_html, mensagem_texto)
    except Exception:
        current_app.logger.exception(
            "Falha ao enviar e-mail de decisão do agendamento %s",
            folga_principal.id,
        )
        falhou = True

    # =========================
    # BOTBOT/WhatsApp para decisão de agendamento
    # =========================
    try:
        if novo_status == "deferido":
            titulo_botbot = "✅ *Solicitação deferida*"
            texto_principal = "Sua solicitação foi analisada e *deferida* pela administração da unidade."
            status_emoji = "✅"
            orientacao_final = "A informação já consta no Portal do Servidor."
        else:
            titulo_botbot = "❌ *Solicitação indeferida*"
            texto_principal = "Sua solicitação foi analisada e, no momento, foi *indeferida* pela administração da unidade."
            status_emoji = "❌"
            orientacao_final = (
                "Para mais informações, consulte a administração da unidade."
            )

        mensagem_botbot = (
            f"{titulo_botbot}\n\n"
            f"Olá, {usuario.nome}.\n\n"
            f"{texto_principal}\n\n"
            f"📌 *Tipo:* {descricao_motivo}\n"
            f"📅 *Data/Período:* {periodo_str}\n"
            f"{status_emoji} *Status:* {decisao}\n"
            f"🧾 *Protocolo:* #{folga_principal.id}\n"
        )

        if folga_principal.motivo == "BH":
            mensagem_botbot += f"⏱️ *Tempo utilizado:* {tempo_bh}\n"
            if data_ref_str:
                mensagem_botbot += f"📆 *Data de referência:* {data_ref_str}\n"

        if nome_substituto:
            mensagem_botbot += f"👥 *Substituto:* {nome_substituto}\n"

        if folga_principal.motivo == "LM":
            mensagem_botbot += (
                "\nℹ️ *Observação:* a escola registra ciência administrativa da Licença Médica. "
                "A concessão/homologação depende do órgão central.\n"
            )

        mensagem_botbot += (
            f"\n{orientacao_final}\n\n"
            f"_Mensagem automática da E.M. José Padin Mouta._"
        )

        enviar_botbot_texto(usuario, mensagem_botbot)

    except Exception:
        current_app.logger.exception(
            "Falha ao preparar/enviar BotBot da decisão do agendamento %s",
            folga_principal.id,
        )
    return not falhou


@app.route("/deferir_folgas", methods=["GET", "POST"])
@login_required
def deferir_folgas():
    return _analise_justificativas_ponto()


def _analise_justificativas_ponto(pedido_id_legado=None):
    administrador = current_user.tipo == "administrador"
    endpoint = url_for("deferir_folgas")
    quer_json = request.accept_mimetypes.best == "application/json"

    def voltar():
        return jsonify(redirect=endpoint) if quer_json else redirect(endpoint, code=303)

    def renderizar(revisao=None, selecionadas=()):
        agendamentos = Agendamento.query.options(joinedload(Agendamento.funcionario)).filter(
            Agendamento.status.in_(_FOLGA_PENDENTE)
        )
        justificativas = JustificativaPonto.query.options(
            joinedload(JustificativaPonto.usuario)
        ).filter_by(status="em_espera")
        if not administrador:
            agendamentos = agendamentos.filter(Agendamento.funcionario_id == current_user.id)
            justificativas = justificativas.filter(JustificativaPonto.user_id == current_user.id)

        por_cargo = defaultdict(list)
        grupos = list(_agrupar_solicitacoes_folga(agendamentos.all()).values())
        grupos.extend([pedido] for pedido in justificativas)

        def ordem(grupo):
            pedido = grupo[0]
            cargo = _servidor_analise_ponto(pedido).cargo or ""
            return (cargo.strip().casefold(), *_ordem_solicitacao_folga(pedido))

        for grupo in sorted(grupos, key=ordem):
            pedido = grupo[0]
            servidor = _servidor_analise_ponto(pedido)
            rotulo = MOTIVOS_FORMULARIO_PONTO.get(pedido.motivo, pedido.motivo)
            por_cargo[servidor.cargo or "Sem Cargo Definido"].append({
                "referencia": _referencia_analise_ponto(pedido),
                "funcionario": servidor,
                "data": pedido.data,
                "data_fim": _periodo_solicitacao_folga(grupo)[1],
                "data_referencia": getattr(pedido, "data_referencia", None),
                "solicitado_em": pedido.solicitado_em,
                "status": pedido.status,
                "motivo": pedido.motivo,
                "sigla": SIGLAS_PONTO.get(pedido.motivo, pedido.motivo),
                "rotulo": rotulo,
                "descricao": getattr(pedido, "descricao", None),
                "intervalo": getattr(pedido, "intervalo", ""),
            })

        return render_template(
            "deferir_folgas.html",
            folgas_por_cargo=por_cargo,
            administrador=administrador,
            revisao=revisao,
            selecionadas=selecionadas,
            formatar_datahora_brasil=formatar_datahora_brasil,
        )

    if request.method == "GET":
        return renderizar()
    if not administrador:
        abort(403)

    status = (request.form.get("status") or "").strip().lower()
    em_lote = pedido_id_legado is None and (
        "folga_ids" in request.form or request.form.get("em_lote") == "1"
    )
    raw_ids = (
        [f"justificativa:{pedido_id_legado}"] if pedido_id_legado is not None
        else request.form.getlist("folga_ids" if em_lote else "folga_id")
    )
    try:
        agendamento_ids, justificativa_ids = _separar_referencias_analise_ponto(raw_ids)
    except ValueError:
        agendamento_ids, justificativa_ids = [], []
    ids = [str(id_) for id_ in agendamento_ids] + [f"justificativa:{id_}" for id_ in justificativa_ids]
    if (
        not ids
        or status not in ("deferido", "indeferido")
        or (len(ids) != 1 and (not em_lote or status == "indeferido"))
    ):
        flash("Selecione uma solicitação válida para registrar a decisão.", "warning")
        return voltar()

    decididas = []
    sem_saldo = []
    tre_usuarios = set()
    try:
        if db.engine.dialect.name == "postgresql":
            # Outra decisao espera ate que status e saldos deste lote sejam gravados.
            db.session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtext('folga_system.decisao_folgas'))"
            ))

        grupos, indisponiveis = _carregar_selecao_ponto(agendamento_ids, justificativa_ids)
        if not grupos:
            if pedido_id_legado is not None and db.session.get(JustificativaPonto, pedido_id_legado) is None:
                abort(404)
            db.session.rollback()
            flash("As solicitações selecionadas já foram analisadas ou foram removidas.", "info")
            return voltar()

        if status == "deferido":
            # O conflito mede folgas sobrepostas; justificativas como atraso nao
            # representam uma folga nem reservam uma vaga naquele dia.
            avisos = _dados_conflitos_folgas([g for g in grupos if isinstance(g[0], Agendamento)])
            if avisos or em_lote:
                resumo = _resumo_revisao_folgas(grupos, avisos, ids)
                serializer = URLSafeTimedSerializer(app.secret_key, salt="folgas-confirmacao-v1")
                token_enviado = request.form.get("confirmacao", "")
                try:
                    confirmado = serializer.loads(token_enviado, max_age=1800) == resumo
                except BadSignature:
                    confirmado = False
                if not confirmado:
                    revisao = {
                        "ids": ids,
                        "em_lote": em_lote,
                        "total": len(grupos),
                        "indisponiveis": indisponiveis,
                        "avisos": avisos,
                        "token": serializer.dumps(resumo),
                        "atualizada": bool(token_enviado),
                    }
                    db.session.rollback()
                    if quer_json:
                        return jsonify(revisao=render_template(
                            "_revisao_deferimento_folgas.html",
                            revisao=revisao,
                            formatar_datahora_brasil=formatar_datahora_brasil,
                        ))
                    return renderizar(revisao=revisao, selecionadas=ids)

        for grupo in grupos:
            pedido = grupo[0]
            servidor = _servidor_analise_ponto(pedido)
            periodo = _formatar_periodo_folga(*_periodo_solicitacao_folga(grupo))
            if isinstance(pedido, JustificativaPonto):
                pedido.status = status
                pedido.decidido_em = datetime.datetime.utcnow()
                pedido.decidido_por_id = current_user.id
            elif not _registrar_decisao_folga(grupo, status):
                sem_saldo.append(f"{servidor.nome} ({periodo})")
                continue
            elif pedido.motivo == "TRE":
                tre_usuarios.add(pedido.funcionario_id)
            decididas.append((pedido, servidor, periodo))

        for usuario_id in tre_usuarios:
            sync_tre_user(usuario_id, commit=False)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Erro ao registrar decisao de justificativas.")
        flash("Não foi possível registrar as decisões. Tente novamente.", "danger")
        return voltar()

    if decididas:
        total = len(decididas)
        if status == "indeferido":
            flash("Justificativa indeferida.", "success")
        elif total == 1:
            flash("1 justificativa deferida.", "success")
        else:
            flash(f"{total} justificativas deferidas.", "success")
    if indisponiveis:
        flash(f"{indisponiveis} solicitação(ões) já analisada(s) ou indisponível(is).", "info")
    if sem_saldo:
        nomes = ", ".join(sem_saldo[:3])
        restante = f" e mais {len(sem_saldo) - 3}" if len(sem_saldo) > 3 else ""
        flash(f"Saldo de BH insuficiente. Permanecem pendentes: {nomes}{restante}.", "warning")

    # Os avisos e os arquivos sao produzidos depois de gravar as decisoes.
    falhas = 0
    for pedido, usuario, periodo in decididas:
        try:
            if isinstance(pedido, JustificativaPonto):
                _create_user_notification(
                    usuario.id,
                    "Justificativa de ponto deferida" if status == "deferido" else "Justificativa de ponto indeferida",
                    MOTIVOS_FORMULARIO_PONTO.get(pedido.motivo, pedido.motivo),
                    level="success" if status == "deferido" else "danger",
                    url=url_for("minhas_justificativas"),
                    kind=f"justificativa_ponto_{status}",
                    entity_type="justificativa_ponto", entity_id=pedido.id,
                )
            elif not _comunicar_decisao_folga(pedido, usuario, status, periodo):
                falhas += 1
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Falha ao comunicar decisao da justificativa %s", _referencia_analise_ponto(pedido))
            falhas += 1
    if falhas:
        flash(
            f"Decisão salva. Não foi possível concluir o PDF ou o aviso de {falhas} solicitação(ões).",
            "warning",
        )
    return voltar()


# ===========================================
# HISTÓRICO / SALDOS (USUÁRIO)
# ===========================================
@app.route("/historico", methods=["GET"])
@login_required
def historico():
    sync_tre_user(current_user.id)

    usuario = User.query.get_or_404(current_user.id)
    ano = request.args.get("ano", type=int) or datetime.datetime.now().year

    limite_abonadas_ano = 6
    abonadas_ano = Agendamento.query.filter(
        Agendamento.funcionario_id == current_user.id,
        Agendamento.motivo == "AB",
        Agendamento.status == "deferido",
        Agendamento.data >= datetime.date(ano, 1, 1),
        Agendamento.data <= datetime.date(ano, 12, 31),
    ).count()
    saldo_abonadas = max(limite_abonadas_ano - abonadas_ano, 0)

    tre_total = int(usuario.tre_total or 0)
    tre_usufruidas = int(usuario.tre_usufruidas or 0)
    tre_restantes = max(tre_total - tre_usufruidas, 0)

    resumo_bh = _calcular_bh_usuario(current_user.id, usuario)
    total_minutos = int(resumo_bh["saldo_disponivel_min"])
    horas = total_minutos // 60
    minutos = total_minutos % 60
    banco_horas_formatado = f"{horas}h {minutos}min" if total_minutos > 0 else "0h 0min"

    ultimas_folgas = (
        Agendamento.query.filter_by(funcionario_id=current_user.id)
        .order_by(Agendamento.data.desc())
        .limit(10)
        .all()
    )

    minhas_tres = (
        TRE.query.filter(TRE.funcionario_id == current_user.id)
        .order_by(TRE.data_envio.desc(), TRE.id.desc())
        .all()
    )

    pend = def_ = ind = dias_pend = dias_def = 0
    for t in minhas_tres:
        st = (t.status or "").strip().lower()
        if st == "pendente":
            pend += 1
            dias_pend += int(t.dias_folga or 0)
        elif st == "deferida":
            def_ += 1
            dias_def += int(
                (t.dias_validados if t.dias_validados is not None else t.dias_folga)
                or 0
            )
        elif st == "indeferida":
            ind += 1

    tre_stats = {
        "total": len(minhas_tres),
        "pend": pend,
        "def_": def_,
        "ind": ind,
        "dias_pend": dias_pend,
        "dias_def": dias_def,
    }

    avisos = []
    if saldo_abonadas == 0:
        avisos.append("⚠️ Você atingiu o limite anual de folgas abonadas.")
    if tre_restantes > 0:
        avisos.append(f"🔔 Você ainda pode usufruir {tre_restantes} TRE(s).")
    if total_minutos > 300:
        avisos.append("ℹ️ Você possui muitas horas acumuladas no Banco de Horas.")

    return render_template(
        "historico.html",
        ano=ano,
        limite_abonadas_ano=limite_abonadas_ano,
        abonadas_ano=abonadas_ano,
        saldo_abonadas=saldo_abonadas,
        tre_total=tre_total,
        tre_usufruidas=tre_usufruidas,
        tre_restantes=tre_restantes,
        banco_horas_formatado=banco_horas_formatado,
        ultimas_folgas=ultimas_folgas,
        minhas_tres=minhas_tres,
        tre_stats=tre_stats,
        avisos=avisos,
    )


# ===========================================
# BANCO DE HORAS - CADASTRAR
# ===========================================
@app.route("/banco_horas/cadastrar", methods=["GET", "POST"])
@login_required
def cadastrar_horas():
    def _escape(s):
        if s is None:
            return ""
        return (
            str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;")
        )

    def _format_hm(h, m):
        h = int(h or 0)
        m = int(m or 0)
        if h <= 0 and m <= 0:
            return "0min"
        if h > 0 and m > 0:
            return f"{h}h {m:02d}min"
        if h > 0:
            return f"{h}h"
        return f"{m}min"

    def _format_hm_from_minutes(total_min):
        total_min = int(total_min or 0)
        h = total_min // 60
        m = total_min % 60
        return f"{h}h {m:02d}min"

    def build_email_html(
        title, greeting_name, lead, paragraphs, summary_rows, note_lines=None
    ):
        greeting_name = _escape(greeting_name)
        title = _escape(title)
        note_lines = note_lines or []

        # Parágrafos (HTML controlado)
        p_html = ""
        for p in paragraphs:
            if p:
                p_html += f'<p style="margin:0 0 12px 0;">{p}</p>'

        # Tabela de resumo
        rows_html = ""
        for k, v in summary_rows:
            if v is None or v == "":
                continue
            rows_html += f"""
              <tr>
                <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#555;font-weight:600;white-space:nowrap;">
                  {_escape(k)}
                </td>
                <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#222;">
                  {v}
                </td>
              </tr>
            """

        # Observações
        notes_html = ""
        if note_lines:
            li = "".join(
                [f"<li style='margin:0 0 6px 0;'>{x}</li>" for x in note_lines if x]
            )
            notes_html = f"""
              <div style="margin-top:14px;padding:12px 12px;border:1px dashed #D7D7D7;border-radius:10px;background:#FAFAFA;">
                <div style="font-weight:700;color:#333;margin-bottom:8px;">Observações</div>
                <ul style="margin:0 0 0 18px;padding:0;color:#444;">
                  {li}
                </ul>
              </div>
            """

        return f"""
        <html>
          <body style="margin:0;padding:0;background:#F4F6F8;">
            <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F4F6F8;padding:24px 0;">
              <tr>
                <td align="center" style="padding:0 12px;">
                  <table role="presentation" width="640" cellspacing="0" cellpadding="0" style="width:100%;max-width:640px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E6E6E6;">
                    <tr>
                      <td style="padding:18px 20px;background:#0F172A;color:#FFFFFF;">
                        <div style="font-size:14px;opacity:.9;">E.M José Padin Mouta</div>
                        <div style="font-size:20px;font-weight:800;margin-top:6px;letter-spacing:0.2px;">{title}</div>
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:20px 20px 6px 20px;color:#111827;font-family:Arial,sans-serif;line-height:1.6;">
                        <p style="margin:0 0 12px 0;">Prezado(a) Senhor(a) <strong>{greeting_name}</strong>,</p>
                        <p style="margin:0 0 14px 0;color:#111827;">
                          {lead}
                        </p>

                        {p_html}

                        <div style="margin:16px 0 10px 0;font-weight:800;color:#111827;">Resumo do lançamento</div>

                        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #EAEAEA;border-radius:12px;overflow:hidden;">
                          {rows_html}
                        </table>

                        {notes_html}

                        <div style="margin-top:18px;border-top:1px solid #EEEEEE;padding-top:14px;color:#374151;">
                          <p style="margin:0 0 4px 0;">Atenciosamente,</p>
                          <p style="margin:0;font-weight:700;">Nilson Cruz</p>
                          <p style="margin:0;">Secretário da Unidade Escolar</p>
                          <p style="margin:0;">3496-5321</p>
                          <p style="margin:0;">E.M José Padin Mouta</p>
                        </div>
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:12px 20px;background:#FAFAFA;color:#6B7280;font-size:12px;font-family:Arial,sans-serif;">
                        Mensagem automática do sistema para fins administrativos.
                      </td>
                    </tr>
                  </table>
                </td>
              </tr>
            </table>
          </body>
        </html>
        """

    def build_email_text(
        subject_title, greeting_name, lead, summary_rows, note_lines=None
    ):
        note_lines = note_lines or []
        lines = []
        lines.append(f"E.M José Padin Mouta – {subject_title}")
        lines.append("")
        lines.append(f"Prezado(a) Senhor(a) {greeting_name},")
        lines.append("")
        lines.append(lead)
        lines.append("")
        lines.append("Resumo do lançamento:")
        for k, v in summary_rows:
            if v is None or v == "":
                continue
            vv = (
                str(v)
                .replace("<strong>", "")
                .replace("</strong>", "")
                .replace("<span", "")
                .replace("</span>", "")
            )
            lines.append(f"- {k}: {vv}")
        if note_lines:
            lines.append("")
            lines.append("Observações:")
            for n in note_lines:
                if n:
                    lines.append(f"- {n}")
        lines.append("")
        lines.append("Atenciosamente,")
        lines.append("Nilson Cruz")
        lines.append("Secretário da Unidade Escolar")
        lines.append("3496-5321")
        lines.append("E.M José Padin Mouta")
        return "\n".join(lines)

    if request.method == "POST":
        # Mantém compatibilidade com seu form (mas usamos current_user como fonte confiável)
        nome = request.form.get("nome", current_user.nome)
        registro = request.form.get("registro", current_user.registro)

        try:
            quantidade_horas = int(request.form.get("quantidade_horas", "0") or 0)
            quantidade_minutos = int(request.form.get("quantidade_minutos", "0") or 0)
        except ValueError:
            flash("Informe horas e minutos válidos.", "danger")
            return redirect(url_for("cadastrar_horas"))

        data_realizacao = request.form.get("data_realizacao", "")
        motivo = (request.form.get("motivo", "") or "").strip()

        try:
            data_realizacao = datetime.datetime.strptime(
                data_realizacao, "%Y-%m-%d"
            ).date()
        except ValueError:
            flash("Data inválida.", "danger")
            return redirect(url_for("cadastrar_horas"))

        if quantidade_minutos < 0 or quantidade_minutos > 59 or quantidade_horas < 0:
            flash(
                "Minutos devem estar entre 0 e 59 e horas não podem ser negativas.",
                "danger",
            )
            return redirect(url_for("cadastrar_horas"))

        total_minutos = (quantidade_horas * 60) + quantidade_minutos
        if total_minutos <= 0:
            flash("Informe uma quantidade de tempo maior que zero.", "danger")
            return redirect(url_for("cadastrar_horas"))

        novo_banco_horas = BancoDeHoras(
            funcionario_id=current_user.id,
            horas=quantidade_horas,
            minutos=quantidade_minutos,
            total_minutos=total_minutos,
            data_realizacao=data_realizacao,
            motivo=motivo,
            status="Horas a Serem Deferidas",
        )

        try:
            db.session.add(novo_banco_horas)
            db.session.commit()

            try:
                data_bh = data_realizacao.strftime("%d/%m/%Y")
                qtd_bh = f"{quantidade_horas}h {quantidade_minutos:02d}min"
                _create_user_notification(
                    current_user.id,
                    "Banco de Horas cadastrado",
                    body=f"Credito de {qtd_bh} em {data_bh}. Status: aguardando deferimento.",
                    level="warning",
                    url=url_for("consultar_horas"),
                    kind="banco_horas_criado",
                    entity_type="banco_de_horas",
                    entity_id=novo_banco_horas.id,
                )
                _notify_admins(
                    "Novo Banco de Horas aguardando deferimento",
                    body=f"{current_user.nome} cadastrou {qtd_bh} para {data_bh}.",
                    level="warning",
                    url=url_for("deferir_horas"),
                    kind="banco_horas_pendente",
                    entity_type="banco_de_horas",
                    entity_id=novo_banco_horas.id,
                    exclude_user_id=current_user.id,
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao preparar notificacao do Banco de Horas %s",
                    getattr(novo_banco_horas, "id", None),
                )

            # =========================
            # E-mail premium: cadastrado e aguardando deferimento
            # =========================
            try:
                usuario = User.query.get(current_user.id)

                # Saldo atual a usufruir (minutos) — mesma regra exibida ao usuário
                saldo_atual_min = int(
                    _calcular_bh_usuario(current_user.id, usuario)[
                        "saldo_disponivel_min"
                    ]
                )

                # Em espera (minutos e quantidade) — inclui este lançamento recém-commitado
                pendentes_min = (
                    db.session.query(
                        func.coalesce(func.sum(BancoDeHoras.total_minutos), 0)
                    )
                    .filter(
                        BancoDeHoras.funcionario_id == current_user.id,
                        BancoDeHoras.status == "Horas a Serem Deferidas",
                    )
                    .scalar()
                ) or 0
                pendentes_min = int(pendentes_min)

                pendentes_qtd = (
                    db.session.query(func.count(BancoDeHoras.id))
                    .filter(
                        BancoDeHoras.funcionario_id == current_user.id,
                        BancoDeHoras.status == "Horas a Serem Deferidas",
                    )
                    .scalar()
                ) or 0
                pendentes_qtd = int(pendentes_qtd)

                # Créditos deferidos (min) — mesmo critério do seu recalculo: status deferid% e motivo != 'BH'
                creditos_min = (
                    db.session.query(
                        func.coalesce(
                            func.sum(BancoDeHoras.horas * 60 + BancoDeHoras.minutos), 0
                        )
                    )
                    .filter(BancoDeHoras.funcionario_id == current_user.id)
                    .filter(func.lower(BancoDeHoras.status).like("deferid%"))
                    .filter(func.upper(BancoDeHoras.motivo) != "BH")
                    .scalar()
                ) or 0
                creditos_min = int(creditos_min)

                # Consumos deferidos (min) — Agendamento BH deferido
                consumos_min = (
                    db.session.query(
                        func.coalesce(
                            func.sum(Agendamento.horas * 60 + Agendamento.minutos), 0
                        )
                    )
                    .filter(Agendamento.funcionario_id == current_user.id)
                    .filter(func.lower(Agendamento.status).like("deferid%"))
                    .filter(func.lower(Agendamento.motivo) == "bh")
                    .scalar()
                ) or 0
                consumos_min = int(consumos_min)

                data_str = data_realizacao.strftime("%d/%m/%Y")
                lancado_str = _format_hm(quantidade_horas, quantidade_minutos)

                assunto = "E.M José Padin Mouta – Banco de Horas cadastrado (aguardando deferimento)"
                title = "Banco de Horas cadastrado"
                lead = (
                    f"Seu lançamento de <strong>crédito</strong> de <strong>Banco de Horas</strong> foi registrado com sucesso e está "
                    f"<strong style='color:#D97706;'>AGUARDANDO DEFERIMENTO</strong>."
                )

                paragraphs = [
                    "Assim que houver análise/decisão no sistema, você será notificado(a).",
                ]

                resumo = [
                    ("Protocolo", f"<strong>#{_escape(novo_banco_horas.id)}</strong>"),
                    ("Servidor(a)", f"<strong>{_escape(usuario.nome)}</strong>"),
                    ("Registro", f"<strong>{_escape(usuario.registro)}</strong>"),
                    ("Data de realização", f"<strong>{_escape(data_str)}</strong>"),
                    ("Motivo informado", f"<strong>{_escape(motivo)}</strong>"),
                    (
                        "Quantidade cadastrada",
                        f"<strong>{_escape(lancado_str)}</strong>",
                    ),
                    (
                        "Status",
                        "<span style='font-weight:800;color:#D97706;'>HORAS A SEREM DEFERIDAS</span>",
                    ),
                    (
                        "Saldo atual a usufruir (BH)",
                        f"<strong>{_escape(_format_hm_from_minutes(saldo_atual_min))}</strong>",
                    ),
                    (
                        "Em espera (BH)",
                        f"<strong>{_escape(_format_hm_from_minutes(pendentes_min))}</strong> <span style='color:#6B7280;'>(em {pendentes_qtd} lançamento(s))</span>",
                    ),
                    (
                        "Créditos deferidos (BH)",
                        f"<strong>{_escape(_format_hm_from_minutes(creditos_min))}</strong>",
                    ),
                    (
                        "Consumos deferidos (BH)",
                        f"<strong>{_escape(_format_hm_from_minutes(consumos_min))}</strong>",
                    ),
                ]

                notes = [
                    "<strong>Importante:</strong> o <u>saldo a usufruir</u> só é atualizado após o deferimento do crédito pelo administrador.",
                    "O campo <strong>Em espera</strong> considera lançamentos ainda pendentes no sistema (incluindo este).",
                ]

                mensagem_html = build_email_html(
                    title=title,
                    greeting_name=usuario.nome,
                    lead=lead,
                    paragraphs=paragraphs,
                    summary_rows=resumo,
                    note_lines=notes,
                )

                mensagem_texto = build_email_text(
                    subject_title=title,
                    greeting_name=usuario.nome,
                    lead="Seu lançamento de crédito de Banco de Horas foi registrado e está aguardando deferimento.",
                    summary_rows=[
                        ("Protocolo", f"#{novo_banco_horas.id}"),
                        ("Data de realização", data_str),
                        ("Motivo informado", motivo),
                        ("Quantidade cadastrada", lancado_str),
                        ("Status", "HORAS A SEREM DEFERIDAS"),
                        (
                            "Saldo atual a usufruir (BH)",
                            _format_hm_from_minutes(saldo_atual_min),
                        ),
                        (
                            "Em espera (BH)",
                            f"{_format_hm_from_minutes(pendentes_min)} (em {pendentes_qtd} lançamento(s))",
                        ),
                        (
                            "Créditos deferidos (BH)",
                            _format_hm_from_minutes(creditos_min),
                        ),
                        (
                            "Consumos deferidos (BH)",
                            _format_hm_from_minutes(consumos_min),
                        ),
                    ],
                    note_lines=[
                        "O saldo a usufruir só é atualizado após deferimento do crédito pelo administrador.",
                        "Em espera considera lançamentos pendentes (incluindo este).",
                    ],
                )

                enviar_email(usuario.email, assunto, mensagem_html, mensagem_texto)

            except Exception:
                current_app.logger.exception(
                    "Falha ao enviar e-mail de confirmação do Banco de Horas (/banco_horas/cadastrar)"
                )
                flash(
                    "Banco de horas cadastrado, mas não foi possível enviar o e-mail de confirmação.",
                    "warning",
                )

            flash(
                "Banco de horas cadastrado com sucesso! Aguardando deferimento.",
                "success",
            )
            return redirect(url_for("consultar_horas"))

        except Exception as e:
            db.session.rollback()
            flash(f"Erro ao cadastrar banco de horas: {str(e)}", "danger")

    return render_template(
        "cadastrar_horas.html", nome=current_user.nome, registro=current_user.registro
    )


@app.route("/banco_horas")
@login_required
def banco_horas():
    is_admin = current_user.tipo == "administrador"
    return render_template("menu_banco_horas.html", is_admin=is_admin)


def _normalize_status_bh(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s.startswith("deferid") or s in {"aprovado", "aprovada"}:
        return "Deferido"
    if s.startswith("indeferid") or s in {"rejeitado", "rejeitada", "negado", "negada"}:
        return "Indeferido"
    if any(x in s for x in ["anal", "espera", "aguard", "pendent"]):
        return "Em análise"
    return "Em análise"


def _split_minutos_positivos(total_minutos):
    total_minutos = max(int(total_minutos or 0), 0)
    return total_minutos // 60, total_minutos % 60


def _format_bh_minutos(total_minutos, sinal=False):
    total_minutos = int(total_minutos or 0)
    prefixo = ""
    if total_minutos < 0:
        prefixo = "-"
    elif sinal and total_minutos > 0:
        prefixo = "+"

    total_abs = abs(total_minutos)
    horas = total_abs // 60
    minutos = total_abs % 60
    return f"{prefixo}{horas}h {minutos:02d}min"


def _bh_credito_minutos_expr():
    fallback_minutos = (func.coalesce(BancoDeHoras.horas, 0) * 60) + func.coalesce(
        BancoDeHoras.minutos, 0
    )
    return case(
        (func.coalesce(BancoDeHoras.total_minutos, 0) != 0, BancoDeHoras.total_minutos),
        else_=fallback_minutos,
    )


def _agendamento_bh_minutos_expr():
    return (func.coalesce(Agendamento.horas, 0) * 60) + func.coalesce(
        Agendamento.minutos, 0
    )


def _calcular_bh_usuario(funcionario_id: int, usuario=None):
    """Calcula o saldo de BH sem gravar nada no banco."""
    usuario = usuario or User.query.get(funcionario_id)
    saldo_salvo_min = int(getattr(usuario, "banco_horas", 0) or 0)

    creditos_min = (
        db.session.query(func.coalesce(func.sum(_bh_credito_minutos_expr()), 0))
        .filter(BancoDeHoras.funcionario_id == funcionario_id)
        .filter(func.lower(BancoDeHoras.status).like("deferid%"))
        .filter(func.upper(func.coalesce(BancoDeHoras.motivo, "")) != "BH")
        .scalar()
        or 0
    )

    pendentes_min = (
        db.session.query(func.coalesce(func.sum(_bh_credito_minutos_expr()), 0))
        .filter(BancoDeHoras.funcionario_id == funcionario_id)
        .filter(
            or_(
                BancoDeHoras.status == "Horas a Serem Deferidas",
                func.lower(BancoDeHoras.status).like("%espera%"),
                func.lower(BancoDeHoras.status).like("%aguard%"),
                func.lower(BancoDeHoras.status).like("%pendent%"),
                func.lower(BancoDeHoras.status).like("%anal%"),
            )
        )
        .filter(func.upper(func.coalesce(BancoDeHoras.motivo, "")) != "BH")
        .scalar()
        or 0
    )

    debitos_min = (
        db.session.query(func.coalesce(func.sum(_agendamento_bh_minutos_expr()), 0))
        .filter(Agendamento.funcionario_id == funcionario_id)
        .filter(func.lower(Agendamento.status).like("deferid%"))
        .filter(
            or_(
                func.upper(func.coalesce(Agendamento.motivo, "")) == "BH",
                func.upper(func.coalesce(Agendamento.tipo_folga, "")) == "BH",
            )
        )
        .scalar()
        or 0
    )

    creditos_min = int(creditos_min)
    pendentes_min = int(pendentes_min)
    debitos_min = int(debitos_min)
    saldo_calculado_min = creditos_min - debitos_min

    # Fonte da verdade: movimentos deferidos de crédito menos folgas BH deferidas.
    saldo_disponivel_min = max(0, saldo_calculado_min)

    horas_deferidas, minutos_deferidos = _split_minutos_positivos(creditos_min)
    horas_em_espera, minutos_em_espera = _split_minutos_positivos(pendentes_min)
    horas_usufruidas, minutos_usufruidos = _split_minutos_positivos(debitos_min)
    horas_a_usufruir, minutos_a_usufruir = _split_minutos_positivos(
        saldo_disponivel_min
    )

    return {
        "creditos_min": creditos_min,
        "pendentes_min": pendentes_min,
        "debitos_min": debitos_min,
        "saldo_salvo_min": saldo_salvo_min,
        "saldo_calculado_min": saldo_calculado_min,
        "saldo_disponivel_min": saldo_disponivel_min,
        "saldo_divergente": saldo_salvo_min != saldo_calculado_min,
        "horas_deferidas": horas_deferidas,
        "minutos_deferidos": minutos_deferidos,
        "horas_em_espera": horas_em_espera,
        "minutos_em_espera": minutos_em_espera,
        "horas_usufruidas": horas_usufruidas,
        "minutos_usufruidos": minutos_usufruidos,
        "horas_a_usufruir": horas_a_usufruir,
        "minutos_a_usufruir": minutos_a_usufruir,
    }


def _classificar_auditoria_bh(resumo_bh):
    saldo_salvo = int(resumo_bh["saldo_salvo_min"])
    saldo_calculado = int(resumo_bh["saldo_calculado_min"])
    diferenca = saldo_salvo - saldo_calculado

    if saldo_calculado < 0:
        return {
            "key": "calculado_negativo",
            "label": "Uso maior que créditos",
            "tone": "danger",
            "detail": "O servidor tem mais BH usufruído do que créditos deferidos.",
        }
    if diferenca > 0:
        return {
            "key": "saldo_salvo_maior",
            "label": "Registrado maior",
            "tone": "warning",
            "detail": "O saldo registrado está acima do saldo real. O sistema já usa o saldo real.",
        }
    if diferenca < 0:
        return {
            "key": "saldo_salvo_menor",
            "label": "Registrado menor",
            "tone": "info",
            "detail": "O saldo registrado está abaixo do saldo real. O sistema já usa o saldo real.",
        }
    return {
        "key": "ok",
        "label": "OK",
        "tone": "success",
        "detail": "Saldo registrado e saldo real conferem.",
    }


# ===========================================
# CONSULTAR HORAS (USUÁRIO)
# ===========================================
@app.route("/consultar_horas")
@login_required
def consultar_horas():
    registros = (
        BancoDeHoras.query.filter_by(funcionario_id=current_user.id)
        .order_by(BancoDeHoras.data_realizacao.desc())
        .all()
    )
    resumo_bh = _calcular_bh_usuario(current_user.id, current_user)

    return render_template(
        "consultar_horas.html",
        registros=registros,
        **resumo_bh,
    )


@app.route("/banco_horas/auditoria")
@login_required
def auditoria_banco_horas():
    if current_user.tipo != "administrador":
        flash("Acesso negado. Você não tem permissão para acessar esta auditoria.", "danger")
        return redirect(url_for("banco_horas"))

    busca = (request.args.get("q") or "").strip()
    filtro = (request.args.get("filtro") or "divergentes").strip()
    incluir_inativos = request.args.get("inativos") == "1"

    query = User.query
    if not incluir_inativos:
        query = query.filter(User.ativo.is_(True))
    if busca:
        termo = f"%{busca}%"
        query = query.filter(
            or_(
                User.nome.ilike(termo),
                User.registro.ilike(termo),
                User.email.ilike(termo),
            )
        )

    usuarios = query.order_by(User.nome.asc()).all()

    linhas = []
    totais = {
        "consultados": len(usuarios),
        "exibidos": 0,
        "ok": 0,
        "divergentes": 0,
        "saldo_salvo_maior": 0,
        "saldo_salvo_menor": 0,
        "calculado_negativo": 0,
        "saldo_seguro_total_min": 0,
        "diferenca_abs_total_min": 0,
    }

    for usuario in usuarios:
        resumo_bh = _calcular_bh_usuario(usuario.id, usuario)
        classificacao = _classificar_auditoria_bh(resumo_bh)
        key = classificacao["key"]
        diferenca_min = int(resumo_bh["saldo_salvo_min"]) - int(
            resumo_bh["saldo_calculado_min"]
        )

        if key == "ok":
            totais["ok"] += 1
        else:
            totais["divergentes"] += 1
            if key in totais:
                totais[key] += 1

        totais["saldo_seguro_total_min"] += int(resumo_bh["saldo_disponivel_min"])
        totais["diferenca_abs_total_min"] += abs(diferenca_min)

        if filtro == "divergentes" and key == "ok":
            continue
        if filtro not in ("todos", "divergentes") and key != filtro:
            continue

        totais["exibidos"] += 1
        linhas.append(
            {
                "usuario": usuario,
                "classificacao": classificacao,
                "creditos": _format_bh_minutos(resumo_bh["creditos_min"]),
                "usufruido": _format_bh_minutos(resumo_bh["debitos_min"]),
                "pendente": _format_bh_minutos(resumo_bh["pendentes_min"]),
                "saldo_salvo": _format_bh_minutos(resumo_bh["saldo_salvo_min"]),
                "saldo_calculado": _format_bh_minutos(
                    resumo_bh["saldo_calculado_min"]
                ),
                "saldo_seguro": _format_bh_minutos(resumo_bh["saldo_disponivel_min"]),
                "diferenca": _format_bh_minutos(diferenca_min, sinal=True),
                "diferenca_min": diferenca_min,
                "saldo_seguro_min": int(resumo_bh["saldo_disponivel_min"]),
                "saldo_calculado_min": int(resumo_bh["saldo_calculado_min"]),
            }
        )

    totais["saldo_seguro_total"] = _format_bh_minutos(
        totais["saldo_seguro_total_min"]
    )
    totais["diferenca_abs_total"] = _format_bh_minutos(
        totais["diferenca_abs_total_min"]
    )

    filtros = [
        ("divergentes", "Divergentes"),
        ("todos", "Todos"),
        ("saldo_salvo_maior", "Registrado maior"),
        ("saldo_salvo_menor", "Registrado menor"),
        ("calculado_negativo", "Uso maior que créditos"),
        ("ok", "OK"),
    ]

    return render_template(
        "auditoria_banco_horas.html",
        linhas=linhas,
        totais=totais,
        busca=busca,
        filtro=filtro,
        filtros=filtros,
        incluir_inativos=incluir_inativos,
    )


@app.route("/banco_horas/auditoria/sincronizar", methods=["POST"])
@login_required
def sincronizar_auditoria_banco_horas():
    if current_user.tipo != "administrador":
        flash("Acesso negado. Você não tem permissão para sincronizar saldos.", "danger")
        return redirect(url_for("banco_horas"))

    if request.form.get("confirmar") != "1":
        flash("Confirme a sincronização antes de atualizar os saldos registrados.", "warning")
        return redirect(url_for("auditoria_banco_horas"))

    busca = (request.form.get("q") or "").strip()
    filtro = (request.form.get("filtro") or "divergentes").strip()
    incluir_inativos = request.form.get("inativos") == "1"

    query = User.query
    if not incluir_inativos:
        query = query.filter(User.ativo.is_(True))
    if busca:
        termo = f"%{busca}%"
        query = query.filter(
            or_(
                User.nome.ilike(termo),
                User.registro.ilike(termo),
                User.email.ilike(termo),
            )
        )

    usuarios = query.order_by(User.nome.asc()).all()
    alterados = 0

    try:
        for usuario in usuarios:
            resumo_bh = _calcular_bh_usuario(usuario.id, usuario)
            saldo_registrado = int(usuario.banco_horas or 0)
            saldo_real = int(resumo_bh["saldo_disponivel_min"])
            if saldo_registrado != saldo_real:
                usuario.banco_horas = saldo_real
                alterados += 1

        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception("Erro ao sincronizar saldos divergentes de Banco de Horas")
        flash("Não foi possível sincronizar os saldos. Tente novamente ou verifique os logs.", "danger")
        return redirect(
            url_for(
                "auditoria_banco_horas",
                q=busca,
                filtro=filtro,
                inativos="1" if incluir_inativos else None,
            )
        )

    flash(
        f"{alterados} saldo(s) divergente(s) sincronizado(s) com o saldo real calculado.",
        "success",
    )
    return redirect(
        url_for(
            "auditoria_banco_horas",
            q=busca,
            filtro=filtro,
            inativos="1" if incluir_inativos else None,
        )
    )


# ============================
# INSERIR BANCO DE HORAS (ADMIN)
# ============================
import datetime as dt


def _recalcular_saldo_minutos(funcionario_id: int):
    saldo = max(0, int(_calcular_bh_usuario(funcionario_id)["saldo_calculado_min"]))
    u = User.query.get(funcionario_id)
    if u:
        u.banco_horas = saldo
        db.session.commit()
    return saldo


@app.route("/banco_horas/inserir", methods=["GET", "POST"])
@login_required
def inserir_bh_admin():
    if current_user.tipo != "administrador":
        flash("Acesso negado.", "danger")
        return redirect(url_for("banco_horas"))

    if request.method == "POST":
        try:
            funcionario_id = int(request.form.get("funcionario_id", "0") or 0)
        except ValueError:
            funcionario_id = 0

        data_realizacao_raw = request.form.get("data_realizacao", "")
        motivo = (request.form.get("motivo", "") or "").strip()
        status_raw = request.form.get("status", "Deferido")
        horas_raw = request.form.get("horas", "0")
        minutos_raw = request.form.get("minutos", "0")

        if not funcionario_id:
            flash("Selecione um servidor.", "warning")
            return redirect(url_for("inserir_bh_admin"))

        try:
            data_realizacao = dt.datetime.strptime(
                data_realizacao_raw, "%Y-%m-%d"
            ).date()
        except Exception:
            flash("Data inválida.", "warning")
            return redirect(url_for("inserir_bh_admin"))

        try:
            horas = max(0, int(horas_raw or 0))
            minutos = max(0, int(minutos_raw or 0))
        except ValueError:
            flash("Informe horas e minutos válidos.", "warning")
            return redirect(url_for("inserir_bh_admin"))

        if minutos >= 60:
            flash("Minutos devem estar entre 0 e 59.", "warning")
            return redirect(url_for("inserir_bh_admin"))

        if horas == 0 and minutos == 0:
            flash("Informe uma quantidade de tempo maior que zero.", "warning")
            return redirect(url_for("inserir_bh_admin"))

        if not motivo:
            flash("Informe um motivo (evite usar 'BH' aqui).", "warning")
            return redirect(url_for("inserir_bh_admin"))

        if motivo.upper() == "BH":
            flash(
                "Motivo 'BH' é reservado para folgas/consumos. Use um motivo descritivo do crédito.",
                "warning",
            )
            return redirect(url_for("inserir_bh_admin"))

        status = _normalize_status_bh(status_raw)

        novo = BancoDeHoras(
            funcionario_id=funcionario_id,
            horas=horas,
            minutos=minutos,
            total_minutos=horas * 60 + minutos,
            data_realizacao=data_realizacao,
            status=status,
            motivo=motivo,
            usufruido=False,
        )
        db.session.add(novo)
        db.session.commit()

        saldo = _recalcular_saldo_minutos(funcionario_id)

        flash(
            f"Crédito inserido com sucesso ({horas}h {minutos:02d}m para o servidor #{funcionario_id}). "
            f"Saldo atual (min): {saldo}.",
            "success",
        )
        return redirect(url_for("inserir_bh_admin"))

    usuarios = User.query.filter(User.ativo.is_(True)).order_by(User.nome.asc()).all()
    saldos_bh = {
        u.id: int(_calcular_bh_usuario(u.id, u)["saldo_disponivel_min"])
        for u in usuarios
    }
    return render_template(
        "inserir_bh_admin.html",
        usuarios=usuarios,
        saldos_bh=saldos_bh,
        hoje=dt.date.today(),
        padrao_status="Deferido",
    )


# ===========================================
# DEFERIR BANCO DE HORAS (ADMIN)
# ===========================================
@app.route("/banco_horas/deferir", methods=["GET", "POST"])
@login_required
def deferir_horas():
    # Se você quiser restringir só admin, descomente:
    # if current_user.tipo != 'administrador':
    #     flash("Acesso negado.", "danger")
    #     return redirect(url_for('banco_horas'))

    def _escape(s):
        if s is None:
            return ""
        return (
            str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;")
        )

    def _format_hm(h, m):
        h = int(h or 0)
        m = int(m or 0)
        if h <= 0 and m <= 0:
            return "0min"
        if h > 0 and m > 0:
            return f"{h}h {m:02d}min"
        if h > 0:
            return f"{h}h"
        return f"{m}min"

    def _format_hm_from_minutes(total_min):
        total_min = int(total_min or 0)
        h = total_min // 60
        m = total_min % 60
        return f"{h}h {m:02d}min"

    def build_email_html(
        title, greeting_name, lead, paragraphs, summary_rows, note_lines=None
    ):
        greeting_name = _escape(greeting_name)
        title = _escape(title)
        note_lines = note_lines or []

        # Parágrafos (HTML controlado)
        p_html = ""
        for p in paragraphs:
            if p:
                p_html += f'<p style="margin:0 0 12px 0;">{p}</p>'

        # Tabela resumo
        rows_html = ""
        for k, v in summary_rows:
            if v is None or v == "":
                continue
            rows_html += f"""
              <tr>
                <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#555;font-weight:600;white-space:nowrap;">
                  {_escape(k)}
                </td>
                <td style="padding:10px 12px;border-top:1px solid #EAEAEA;color:#222;">
                  {v}
                </td>
              </tr>
            """

        # Observações
        notes_html = ""
        if note_lines:
            li = "".join(
                [f"<li style='margin:0 0 6px 0;'>{x}</li>" for x in note_lines if x]
            )
            notes_html = f"""
              <div style="margin-top:14px;padding:12px 12px;border:1px dashed #D7D7D7;border-radius:10px;background:#FAFAFA;">
                <div style="font-weight:700;color:#333;margin-bottom:8px;">Observações</div>
                <ul style="margin:0 0 0 18px;padding:0;color:#444;">
                  {li}
                </ul>
              </div>
            """

        return f"""
        <html>
          <body style="margin:0;padding:0;background:#F4F6F8;">
            <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F4F6F8;padding:24px 0;">
              <tr>
                <td align="center" style="padding:0 12px;">
                  <table role="presentation" width="640" cellspacing="0" cellpadding="0" style="width:100%;max-width:640px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E6E6E6;">
                    <tr>
                      <td style="padding:18px 20px;background:#0F172A;color:#FFFFFF;">
                        <div style="font-size:14px;opacity:.9;">E.M José Padin Mouta</div>
                        <div style="font-size:20px;font-weight:800;margin-top:6px;letter-spacing:0.2px;">{title}</div>
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:20px 20px 6px 20px;color:#111827;font-family:Arial,sans-serif;line-height:1.6;">
                        <p style="margin:0 0 12px 0;">Prezado(a) Senhor(a) <strong>{greeting_name}</strong>,</p>
                        <p style="margin:0 0 14px 0;color:#111827;">
                          {lead}
                        </p>

                        {p_html}

                        <div style="margin:16px 0 10px 0;font-weight:800;color:#111827;">Resumo</div>

                        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #EAEAEA;border-radius:12px;overflow:hidden;">
                          {rows_html}
                        </table>

                        {notes_html}

                        <div style="margin-top:18px;border-top:1px solid #EEEEEE;padding-top:14px;color:#374151;">
                          <p style="margin:0 0 4px 0;">Atenciosamente,</p>
                          <p style="margin:0;font-weight:700;">Nilson Cruz</p>
                          <p style="margin:0;">Secretário da Unidade Escolar</p>
                          <p style="margin:0;">3496-5321</p>
                          <p style="margin:0;">E.M José Padin Mouta</p>
                        </div>
                      </td>
                    </tr>

                    <tr>
                      <td style="padding:12px 20px;background:#FAFAFA;color:#6B7280;font-size:12px;font-family:Arial,sans-serif;">
                        Mensagem automática do sistema para fins administrativos.
                      </td>
                    </tr>
                  </table>
                </td>
              </tr>
            </table>
          </body>
        </html>
        """

    def build_email_text(
        subject_title, greeting_name, lead, summary_rows, note_lines=None
    ):
        note_lines = note_lines or []
        lines = []
        lines.append(f"E.M José Padin Mouta – {subject_title}")
        lines.append("")
        lines.append(f"Prezado(a) Senhor(a) {greeting_name},")
        lines.append("")
        lines.append(lead)
        lines.append("")
        lines.append("Resumo:")
        for k, v in summary_rows:
            if v is None or v == "":
                continue
            vv = (
                str(v)
                .replace("<strong>", "")
                .replace("</strong>", "")
                .replace("<span", "")
                .replace("</span>", "")
            )
            lines.append(f"- {k}: {vv}")
        if note_lines:
            lines.append("")
            lines.append("Observações:")
            for n in note_lines:
                if n:
                    lines.append(f"- {n}")
        lines.append("")
        lines.append("Atenciosamente,")
        lines.append("Nilson Cruz")
        lines.append("Secretário da Unidade Escolar")
        lines.append("3496-5321")
        lines.append("E.M José Padin Mouta")
        return "\n".join(lines)

    registros = BancoDeHoras.query.filter_by(status="Horas a Serem Deferidas").all()

    if request.method == "POST":
        registro_id = request.form.get("registro_id")
        action = (request.form.get("action") or "").strip().lower()

        banco_horas = BancoDeHoras.query.filter_by(id=registro_id).first()
        if not banco_horas:
            flash("Registro não encontrado.", "danger")
            return redirect(url_for("deferir_horas"))

        funcionario = User.query.get(banco_horas.funcionario_id)
        if not funcionario:
            flash("Servidor não encontrado.", "danger")
            return redirect(url_for("deferir_horas"))

        # Dados para e-mail
        data_str = banco_horas.data_realizacao.strftime("%d/%m/%Y")
        qtd_str = _format_hm(banco_horas.horas, banco_horas.minutos)
        motivo = (banco_horas.motivo or "").strip()
        protocolo = banco_horas.id

        # Status/decisão
        if action == "deferir":
            banco_horas.status = "Deferido"
            decisao = "DEFERIDO"
            badge = "<span style='font-weight:800;color:#16A34A;'>DEFERIDO</span>"
            flash(
                f"Banco de horas de {banco_horas.funcionario.nome} deferido com sucesso!",
                "success",
            )
        elif action == "indeferir":
            banco_horas.status = "Indeferido"
            decisao = "INDEFERIDO"
            badge = "<span style='font-weight:800;color:#DC2626;'>INDEFERIDO</span>"
            flash(
                f"Banco de horas de {banco_horas.funcionario.nome} indeferido.",
                "danger",
            )
        else:
            flash("Ação inválida.", "danger")
            return redirect(url_for("deferir_horas"))

        funcionario.banco_horas = max(
            0,
            int(
                _calcular_bh_usuario(funcionario.id, funcionario)[
                    "saldo_calculado_min"
                ]
            ),
        )

        try:
            db.session.commit()

            try:
                decisao_slug = "deferido" if decisao == "DEFERIDO" else "indeferido"
                _create_user_notification(
                    funcionario.id,
                    f"Banco de Horas {decisao_slug}",
                    body=f"Credito de {qtd_str} em {data_str} foi {decisao_slug}.",
                    level="success" if decisao == "DEFERIDO" else "danger",
                    url=url_for("consultar_horas"),
                    kind=f"banco_horas_{decisao_slug}",
                    entity_type="banco_de_horas",
                    entity_id=banco_horas.id,
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao preparar notificacao de decisao do Banco de Horas %s",
                    getattr(banco_horas, "id", None),
                )

            # Após commit, calcula dados atuais para o e-mail (saldo e pendências)
            try:
                saldo_atual_min = int(
                    _calcular_bh_usuario(funcionario.id, funcionario)[
                        "saldo_disponivel_min"
                    ]
                )

                pendentes_min = (
                    db.session.query(
                        func.coalesce(func.sum(BancoDeHoras.total_minutos), 0)
                    )
                    .filter(
                        BancoDeHoras.funcionario_id == funcionario.id,
                        BancoDeHoras.status == "Horas a Serem Deferidas",
                    )
                    .scalar()
                ) or 0
                pendentes_min = int(pendentes_min)

                pendentes_qtd = (
                    db.session.query(func.count(BancoDeHoras.id))
                    .filter(
                        BancoDeHoras.funcionario_id == funcionario.id,
                        BancoDeHoras.status == "Horas a Serem Deferidas",
                    )
                    .scalar()
                ) or 0
                pendentes_qtd = int(pendentes_qtd)

                assunto = f"E.M José Padin Mouta – Banco de Horas {decisao.lower()}"
                title = f"Banco de Horas {decisao}"

                if decisao == "DEFERIDO":
                    lead = (
                        f"Seu lançamento de <strong>Banco de Horas</strong> (crédito) do dia <strong>{_escape(data_str)}</strong> "
                        f"foi <strong style='color:#16A34A;'>DEFERIDO</strong>."
                    )
                    paragraphs = [
                        "O saldo de Banco de Horas disponível para usufruir foi atualizado no sistema.",
                    ]
                    notes = []
                else:
                    lead = (
                        f"Seu lançamento de <strong>Banco de Horas</strong> (crédito) do dia <strong>{_escape(data_str)}</strong> "
                        f"foi <strong style='color:#DC2626;'>INDEFERIDO</strong>."
                    )
                    paragraphs = [
                        "Caso seja necessário corrigir informações (data, motivo ou quantidade), realize um novo lançamento no sistema.",
                    ]
                    notes = []

                resumo = [
                    ("Protocolo", f"<strong>#{_escape(protocolo)}</strong>"),
                    ("Servidor(a)", f"<strong>{_escape(funcionario.nome)}</strong>"),
                    ("Registro", f"<strong>{_escape(funcionario.registro)}</strong>"),
                    ("Data de realização", f"<strong>{_escape(data_str)}</strong>"),
                    ("Motivo informado", f"<strong>{_escape(motivo)}</strong>"),
                    ("Quantidade", f"<strong>{_escape(qtd_str)}</strong>"),
                    ("Decisão", badge),
                    (
                        "Saldo atual a usufruir (BH)",
                        f"<strong>{_escape(_format_hm_from_minutes(saldo_atual_min))}</strong>",
                    ),
                    (
                        "Em espera (BH)",
                        f"<strong>{_escape(_format_hm_from_minutes(pendentes_min))}</strong> <span style='color:#6B7280;'>(em {pendentes_qtd} lançamento(s))</span>",
                    ),
                ]

                mensagem_html = build_email_html(
                    title=title,
                    greeting_name=funcionario.nome,
                    lead=lead,
                    paragraphs=paragraphs,
                    summary_rows=resumo,
                    note_lines=notes,
                )

                mensagem_texto = build_email_text(
                    subject_title=title,
                    greeting_name=funcionario.nome,
                    lead=f"Seu lançamento de Banco de Horas em {data_str} foi {decisao}.",
                    summary_rows=[
                        ("Protocolo", f"#{protocolo}"),
                        ("Data de realização", data_str),
                        ("Motivo informado", motivo),
                        ("Quantidade", qtd_str),
                        ("Decisão", decisao),
                        (
                            "Saldo atual a usufruir (BH)",
                            _format_hm_from_minutes(saldo_atual_min),
                        ),
                        (
                            "Em espera (BH)",
                            f"{_format_hm_from_minutes(pendentes_min)} (em {pendentes_qtd} lançamento(s))",
                        ),
                    ],
                    note_lines=[
                        (
                            "Saldo atualizado no sistema (após deferimento)."
                            if decisao == "DEFERIDO"
                            else "Se necessário, realize um novo lançamento com os dados corrigidos."
                        )
                    ],
                )

                # Envio (não derruba a decisão se falhar)
                try:
                    enviar_email(
                        funcionario.email, assunto, mensagem_html, mensagem_texto
                    )
                except Exception:
                    current_app.logger.exception(
                        "Falha ao enviar e-mail de decisão do BH (registro %s)",
                        banco_horas.id,
                    )
                    flash(
                        "Status atualizado, mas não foi possível enviar o e-mail de notificação neste momento.",
                        "warning",
                    )

                # =========================
                # BOTBOT/WhatsApp para decisão de Banco de Horas
                # =========================
                try:
                    decisao_upper = (decisao or "").strip().upper()

                    if decisao_upper.startswith("INDEFER"):
                        titulo_botbot = "❌ *Banco de Horas indeferido*"
                        texto_principal = "Seu lançamento de Banco de Horas foi analisado e, no momento, foi *indeferido* pela administração da unidade."
                        status_emoji = "❌"
                        orientacao_final = "Para mais informações, consulte a administração da unidade."
                    else:
                        titulo_botbot = "✅ *Banco de Horas deferido*"
                        texto_principal = "Seu lançamento de Banco de Horas foi analisado e *deferido* pela administração da unidade."
                        status_emoji = "✅"
                        orientacao_final = (
                            "O saldo atualizado já consta no Portal do Servidor."
                        )

                    mensagem_botbot = (
                        f"{titulo_botbot}\n\n"
                        f"Olá, {funcionario.nome}.\n\n"
                        f"{texto_principal}\n\n"
                        f"📅 *Data de realização:* {data_str}\n"
                        f"⏱️ *Quantidade:* {qtd_str}\n"
                        f"{status_emoji} *Status:* {decisao_upper}\n"
                        f"🧾 *Protocolo:* #{protocolo}\n\n"
                        f"📊 *Resumo do Banco de Horas*\n"
                        f"• *Saldo atual:* {_format_hm_from_minutes(saldo_atual_min)}\n"
                        f"• *Em espera:* {_format_hm_from_minutes(pendentes_min)} em {pendentes_qtd} lançamento(s)\n\n"
                        f"{orientacao_final}\n\n"
                        f"_Mensagem automática da E.M. José Padin Mouta._"
                    )

                    enviar_botbot_texto(funcionario, mensagem_botbot)

                except Exception:
                    current_app.logger.exception(
                        "Falha ao preparar/enviar BotBot de decisão do BH (registro %s)",
                        banco_horas.id,
                    )

            except Exception:
                current_app.logger.exception(
                    "Falha ao montar e-mail de decisão do BH (registro %s)",
                    banco_horas.id,
                )
                flash(
                    "Status atualizado, mas houve um problema ao preparar o e-mail de notificação.",
                    "warning",
                )

            registros = BancoDeHoras.query.filter_by(
                status="Horas a Serem Deferidas"
            ).all()
            return render_template("deferir_horas.html", registros=registros)

        except Exception as e:
            db.session.rollback()
            flash(f"Erro ao atualizar status: {str(e)}", "danger")
            return redirect(url_for("deferir_horas"))

    return render_template("deferir_horas.html", registros=registros)


# ===========================================
# PERFIL + ALTERAÇÃO DE E-MAIL (CONFIRMAÇÃO)
# ===========================================
import datetime
import os

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from werkzeug.security import check_password_hash

EMAIL_CHANGE_MAX_AGE = int(os.getenv("EMAIL_CHANGE_MAX_AGE", "3600"))  # 1 hora


def _email_serializer() -> URLSafeTimedSerializer:
    # Usa o mesmo SECRET_KEY do app
    secret_key = current_app.config.get("SECRET_KEY")
    return URLSafeTimedSerializer(secret_key)


def _digits_only(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch.isdigit())


def _parse_date_yyyy_mm_dd(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").date()
    except Exception:
        return None


def generate_email_change_token(user_id: int, new_email: str, old_email: str) -> str:
    s = _email_serializer()
    payload = {"uid": int(user_id), "new": new_email, "old": old_email}
    # Reaproveita o mesmo salt de segurança já usado no reset de senha
    return s.dumps(payload, salt=current_app.config["SECURITY_PASSWORD_SALT"])


def verify_email_change_token(token: str):
    s = _email_serializer()
    try:
        data = s.loads(
            token,
            salt=current_app.config["SECURITY_PASSWORD_SALT"],
            max_age=EMAIL_CHANGE_MAX_AGE,
        )
        if not isinstance(data, dict):
            return None
        return data
    except SignatureExpired:
        flash(
            "O link de confirmação de e-mail expirou. Solicite novamente pelo perfil.",
            "warning",
        )
        return None
    except BadSignature:
        flash(
            "Link de confirmação de e-mail inválido. Solicite novamente pelo perfil.",
            "danger",
        )
        return None
    except Exception:
        flash("Não foi possível validar o link de confirmação.", "danger")
        return None


def send_email_change_confirmation(user, new_email: str) -> None:
    token = generate_email_change_token(
        user_id=user.id,
        new_email=new_email,
        old_email=(user.email or "").strip().lower(),
    )
    confirm_url = url_for("confirmar_email", token=token, _external=True)

    subject = "Confirmação de e-mail — Central da Unidade"
    text_body = (
        f"Olá, {user.nome or 'Servidor(a)'}.\n\n"
        "Recebemos um pedido para alterar seu e-mail na Central da Unidade.\n\n"
        f"Confirme no link (válido por {EMAIL_CHANGE_MAX_AGE//60} minutos):\n{confirm_url}\n\n"
        "Se você não solicitou, ignore este e-mail."
    )

    html_body = f"""
    <html>
      <body style="margin:0;padding:0;background:#F4F6F8;">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#F4F6F8;padding:24px 0;">
          <tr>
            <td align="center" style="padding:0 12px;">
              <table role="presentation" width="640" cellspacing="0" cellpadding="0"
                     style="width:100%;max-width:640px;background:#FFFFFF;border-radius:14px;overflow:hidden;border:1px solid #E6E6E6;">
                <tr>
                  <td style="padding:18px 20px;background:#0F172A;color:#FFFFFF;">
                    <div style="font-size:14px;opacity:.9;">Central da Unidade</div>
                    <div style="font-size:20px;font-weight:800;margin-top:6px;">Confirmação de e-mail</div>
                  </td>
                </tr>

                <tr>
                  <td style="padding:20px 20px 6px 20px;color:#111827;font-family:Arial,sans-serif;line-height:1.6;">
                    <p style="margin:0 0 12px 0;">Olá, <strong>{(user.nome or 'Servidor(a)')}</strong>.</p>

                    <p style="margin:0 0 12px 0;">
                      Recebemos um pedido para alterar seu e-mail para:
                      <strong>{new_email}</strong>
                    </p>

                    <p style="margin:0 0 14px 0;">
                      Para confirmar, clique no botão abaixo (válido por <strong>{EMAIL_CHANGE_MAX_AGE//60} minutos</strong>):
                    </p>

                    <p style="margin:0 0 16px 0;">
                      <a href="{confirm_url}"
                         style="display:inline-block;background:#2563eb;color:#fff;text-decoration:none;padding:10px 16px;border-radius:10px;font-weight:800;">
                        Confirmar novo e-mail
                      </a>
                    </p>

                    <p style="margin:0 0 8px 0;color:#6B7280;">Se preferir, copie e cole a URL no navegador:</p>
                    <p style="margin:0;word-break:break-all;"><a href="{confirm_url}">{confirm_url}</a></p>

                    <div style="margin-top:18px;border-top:1px solid #EEEEEE;padding-top:14px;color:#374151;">
                      <p style="margin:0 0 4px 0;">Atenciosamente,</p>
                      <p style="margin:0;font-weight:700;">E.M José Padin Mouta</p>
                    </div>
                  </td>
                </tr>

                <tr>
                  <td style="padding:12px 20px;background:#FAFAFA;color:#6B7280;font-size:12px;font-family:Arial,sans-serif;">
                    Mensagem automática • Não responder
                  </td>
                </tr>
              </table>
            </td>
          </tr>
        </table>
      </body>
    </html>
    """

    # Envia para o NOVO e-mail (isso é o que valida a posse)
    enviar_email(new_email, subject, html_body, text_body)


@app.route("/confirmar_email/<token>", methods=["GET"])
def confirmar_email(token):
    data = verify_email_change_token(token)
    if not data:
        return redirect(
            url_for("perfil") if current_user.is_authenticated else url_for("login")
        )

    try:
        user_id = int(data.get("uid", 0))
    except Exception:
        flash("Link inválido.", "danger")
        return redirect(url_for("login"))

    new_email = (data.get("new") or "").strip().lower()
    old_email = (data.get("old") or "").strip().lower()

    if not user_id or not new_email or "@" not in new_email:
        flash("Link inválido.", "danger")
        return redirect(url_for("login"))

    usuario = User.query.get(user_id)
    if not usuario:
        flash("Usuário não encontrado.", "danger")
        return redirect(url_for("login"))

    # Garante que o token foi gerado para o e-mail atual na época do pedido
    if (usuario.email or "").strip().lower() != old_email:
        flash(
            "Este link não é mais válido. Solicite a troca novamente pelo perfil.",
            "warning",
        )
        return redirect(
            url_for("perfil") if current_user.is_authenticated else url_for("login")
        )

    # Evita colisão de e-mail
    ja_existe = User.query.filter(
        func.lower(User.email) == new_email, User.id != usuario.id
    ).first()
    if ja_existe:
        flash("Este e-mail já está em uso. Informe outro.", "danger")
        return redirect(
            url_for("perfil") if current_user.is_authenticated else url_for("login")
        )

    try:
        usuario.email = new_email
        db.session.commit()
        flash("E-mail atualizado com sucesso!", "success")
    except IntegrityError:
        db.session.rollback()
        flash("Este e-mail já está em uso. Informe outro.", "danger")
    except Exception:
        db.session.rollback()
        flash("Não foi possível atualizar o e-mail. Tente novamente.", "danger")

    return redirect(
        url_for("perfil") if current_user.is_authenticated else url_for("login")
    )


# ===========================================
# PERFIL (corrigido: flashes coerentes + troca de e-mail + horários)
# ===========================================
@app.route("/perfil", methods=["GET", "POST"])
@login_required
def perfil():
    usuario = (
        User.query.options(joinedload(User.horarios_trabalho))
        .filter_by(id=current_user.id)
        .first()
    )

    if not usuario:
        flash("Usuário não encontrado.", "danger")
        return redirect(url_for("login"))

    cargos = sorted(
        [
            "Agente Administrativo",
            "Professor I",
            "Professor Adjunto",
            "Professor II",
            "Professor III",
            "Professor IV",
            "Servente I",
            "Servente II",
            "Servente",
            "Diretor de Unidade Escolar",
            "Assistente de Direção",
            "Pedagoga Comunitaria",
            "Assistente Tecnico Pedagogico",
            "Secretario de Unidade Escolar",
            "Educador de Desenvolvimento Infanto Juvenil",
            "Atendente de Educação I",
            "Atendente de Educação II",
            "Trabalhador",
            "Inspetor de Aluno",
        ]
    )

    if request.method == "POST":
        # ====== A) Detecta solicitação de troca de e-mail ======
        novo_email = (request.form.get("novo_email") or "").strip().lower()
        confirmar_novo_email = (
            (request.form.get("confirmar_novo_email") or "").strip().lower()
        )
        senha_atual = (request.form.get("senha_atual") or "").strip()

        email_change_requested = bool(novo_email or confirmar_novo_email or senha_atual)

        # ====== B) Atualiza dados do perfil (somente se houver mudanças reais) ======
        perfil_alterado = False
        try:
            # celular
            celular_novo = (request.form.get("celular") or "").strip() or None
            if usuario.celular != celular_novo:
                usuario.celular = celular_novo
                perfil_alterado = True

            whatsapp_opt_in_novo = request.form.get("whatsapp_opt_in") == "on"
            if usuario.whatsapp_opt_in != whatsapp_opt_in_novo:
                usuario.whatsapp_opt_in = whatsapp_opt_in_novo
                usuario.whatsapp_opt_in_at = (
                    datetime.datetime.utcnow() if whatsapp_opt_in_novo else None
                )
                perfil_alterado = True

            # data_nascimento
            dn_raw = request.form.get("data_nascimento")
            if dn_raw is not None:  # veio no form
                dn_nova = _parse_date_yyyy_mm_dd(dn_raw)
                if usuario.data_nascimento != dn_nova:
                    usuario.data_nascimento = dn_nova
                    perfil_alterado = True

            # CPF (NOT NULL no seu modelo) -> só altera se vier preenchido
            cpf_in = (request.form.get("cpf") or "").strip()
            if cpf_in:
                cpf_norm = _digits_only(cpf_in)
                if usuario.cpf != cpf_norm:
                    usuario.cpf = cpf_norm
                    perfil_alterado = True

            # RG (NOT NULL no seu modelo) -> só altera se vier preenchido
            rg_in = (request.form.get("rg") or "").strip()
            if rg_in and usuario.rg != rg_in:
                usuario.rg = rg_in
                perfil_alterado = True

            # data_emissao_rg
            der_raw = request.form.get("data_emissao_rg")
            if der_raw is not None:
                der_nova = _parse_date_yyyy_mm_dd(der_raw)
                if usuario.data_emissao_rg != der_nova:
                    usuario.data_emissao_rg = der_nova
                    perfil_alterado = True

            # orgao_emissor
            orgao_novo = (request.form.get("orgao_emissor") or "").strip() or None
            if usuario.orgao_emissor != orgao_novo:
                usuario.orgao_emissor = orgao_novo
                perfil_alterado = True

            # graduacao
            graduacao_nova = (request.form.get("graduacao") or "").strip() or None
            if usuario.graduacao != graduacao_nova:
                usuario.graduacao = graduacao_nova
                perfil_alterado = True

            # cargo
            cargo_novo = (request.form.get("cargo") or "").strip() or None
            if usuario.cargo != cargo_novo:
                usuario.cargo = cargo_novo
                perfil_alterado = True

            if perfil_alterado:
                db.session.commit()
                flash("Perfil atualizado com sucesso!", "success")
            else:
                # Só mostra "nada para salvar" quando o usuário NÃO está tentando trocar e-mail
                if not email_change_requested:
                    flash("Nenhuma alteração no perfil para salvar.", "info")

        except IntegrityError:
            db.session.rollback()
            flash(
                "CPF, RG ou E-mail já estão em uso por outro usuário. Verifique os dados.",
                "danger",
            )
            return redirect(url_for("perfil"))
        except Exception as e:
            db.session.rollback()
            flash(f"Erro ao atualizar o perfil: {str(e)}", "danger")
            return redirect(url_for("perfil"))

        # ====== C) Troca de e-mail (se solicitada) ======
        if email_change_requested:
            # Se o usuário clicou salvar com algum campo da seção de e-mail preenchido:
            if not novo_email and not confirmar_novo_email and senha_atual:
                flash(
                    "Para alterar o e-mail, informe o novo e-mail e a confirmação.",
                    "warning",
                )
                return redirect(url_for("perfil"))

            if not novo_email or not confirmar_novo_email:
                flash("Preencha o novo e-mail e a confirmação.", "warning")
                return redirect(url_for("perfil"))

            if novo_email != confirmar_novo_email:
                flash("Os e-mails não coincidem.", "danger")
                return redirect(url_for("perfil"))

            if "@" not in novo_email:
                flash("Informe um e-mail válido.", "danger")
                return redirect(url_for("perfil"))

            if novo_email == (usuario.email or "").strip().lower():
                flash("Este já é o seu e-mail atual.", "info")
                return redirect(url_for("perfil"))

            if not senha_atual or not check_password_hash(usuario.senha, senha_atual):
                flash(
                    "Senha atual incorreta para solicitar a alteração de e-mail.",
                    "danger",
                )
                return redirect(url_for("perfil"))

            ja_existe = User.query.filter(
                func.lower(User.email) == novo_email, User.id != usuario.id
            ).first()
            if ja_existe:
                flash("Este e-mail já está em uso. Informe outro.", "danger")
                return redirect(url_for("perfil"))

            try:
                send_email_change_confirmation(usuario, novo_email)
                flash(
                    "Enviamos um link de confirmação para o novo e-mail. Confirme para concluir a alteração.",
                    "success",
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao enviar confirmação de troca de e-mail"
                )
                flash(
                    "Não foi possível enviar o e-mail de confirmação no momento. Tente novamente.",
                    "danger",
                )

        return redirect(url_for("perfil"))

    return render_template("perfil.html", usuario=usuario, cargos=cargos)


# ===========================================
# RELATÓRIO HORAS EXTRAS (ADMIN)
# ===========================================
def _normalize_status(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s.startswith("deferid") or s in {"aprovado", "aprovada"}:
        return "Deferido"
    if s.startswith("indeferid") or s in {"rejeitado", "rejeitada", "negado", "negada"}:
        return "Indeferido"
    if any(
        x in s
        for x in ["anal", "espera", "aguard", "pendent", "serem deferid", "deferir"]
    ):
        return "Em análise"
    return "Em análise"


def _parse_date(s: str):
    if not s:
        return None
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def _in_range(date_obj: dt.date, inicio: dt.date | None, fim: dt.date | None) -> bool:
    if date_obj is None:
        return False
    if inicio and date_obj < inicio:
        return False
    if fim and date_obj > fim:
        return False
    return True


def _min_total(horas, minutos) -> int:
    return int(horas or 0) * 60 + int(minutos or 0)


@app.route("/relatorio_horas_extras")
@login_required
def relatorio_horas_extras():
    if current_user.tipo != "administrador":
        flash(
            "Acesso negado. Você não tem permissão para acessar este relatório.",
            "danger",
        )
        return redirect(url_for("index"))

    inicio = _parse_date(request.args.get("inicio"))
    fim = _parse_date(request.args.get("fim"))
    if inicio and fim and fim < inicio:
        inicio, fim = fim, inicio
    periodo_filtrado = bool(inicio or fim)

    usuarios = (
        User.query.options(selectinload(User.banco_de_horas))
        .filter(User.ativo.is_(True))
        .order_by(User.nome.asc())
        .all()
    )
    user_ids = [u.id for u in usuarios] or [-1]

    ags_all = (
        Agendamento.query.filter(Agendamento.funcionario_id.in_(user_ids))
        .filter(
            or_(
                func.lower(func.trim(Agendamento.motivo)) == "bh",
                func.lower(func.trim(Agendamento.tipo_folga)) == "bh",
            )
        )
        .all()
    )
    ags_by_user = defaultdict(list)
    for a in ags_all:
        ags_by_user[a.funcionario_id].append(a)

    usuarios_relatorio = []

    for u in usuarios:
        regs = []
        total_cadastradas_min = 0

        for r in u.banco_de_horas or []:
            motivo = (r.motivo or "").strip()
            motivo_norm = motivo.strip().lower()
            data_r = r.data_realizacao

            is_ajuste = bool(getattr(r, "is_ajuste", False))
            if is_ajuste:
                continue

            if motivo_norm == "bh":
                continue

            if (not inicio and not fim) or _in_range(data_r, inicio, fim):
                regs.append(
                    {
                        "data_realizacao": data_r,
                        "motivo": motivo,
                        "horas": int(r.horas or 0),
                        "minutos": int(r.minutos or 0),
                        "status_label": _normalize_status(
                            getattr(r, "status", "") or ""
                        ),
                    }
                )

            if _normalize_status(getattr(r, "status", "") or "") == "Deferido":
                if (not inicio and not fim) or _in_range(data_r, inicio, fim):
                    total_cadastradas_min += _min_total(r.horas, r.minutos)

        regs.sort(key=lambda x: x["data_realizacao"] or dt.date.min, reverse=True)

        ag_rows = []
        total_usufruidas_min = 0

        for a in ags_by_user.get(u.id, []):
            st_raw = getattr(a, "status", "") or ""
            st = _normalize_status(st_raw)
            data_a = a.data

            if (not inicio and not fim) or _in_range(data_a, inicio, fim):
                ag_rows.append(
                    {
                        "data": data_a,
                        "horas": int(a.horas or 0),
                        "minutos": int(a.minutos or 0),
                        "data_referencia": getattr(a, "data_referencia", None),
                        "status": st_raw,
                    }
                )

            if st == "Deferido":
                if (not inicio and not fim) or _in_range(data_a, inicio, fim):
                    total_usufruidas_min += _min_total(a.horas, a.minutos)

        ag_rows.sort(key=lambda x: x["data"] or dt.date.min, reverse=True)

        if periodo_filtrado:
            saldo_min = max(0, total_cadastradas_min - total_usufruidas_min)
        else:
            resumo_bh = _calcular_bh_usuario(u.id, u)
            total_cadastradas_min = int(resumo_bh["creditos_min"])
            total_usufruidas_min = int(resumo_bh["debitos_min"])
            saldo_min = int(resumo_bh["saldo_disponivel_min"])

        usuarios_relatorio.append(
            {
                "id": u.id,
                "nome": u.nome,
                "registro": u.registro,
                "email": u.email,
                "horas": saldo_min // 60,
                "minutos": saldo_min % 60,
                "total_cadastradas_min": total_cadastradas_min,
                "total_usufruidas_min": total_usufruidas_min,
                "registros": regs,
                "agendamentos_bh": ag_rows,
            }
        )

    return render_template("relatorio_horas_extras.html", usuarios=usuarios_relatorio)


# ===========================================
# ADMIN AGENDAMENTOS (página + AJAX + excluir + substituto)
# ===========================================
import datetime
import unicodedata

from flask import (
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload

# Requer no seu projeto:
# - db (SQLAlchemy)
# - csrf (CSRFProtect)
# - _csrf_ok_from_header(request)
# - Models: User, Agendamento


def _strip_accents(s: str) -> str:
    s = s or ""
    nfkd = unicodedata.normalize("NFKD", s)
    return "".join([c for c in nfkd if not unicodedata.combining(c)])


def _norm_status(s: str) -> str:
    """
    Normaliza status para comparação:
    - lower
    - remove acentos
    - troca '_' por ' '
    - colapsa espaços
    """
    s = _strip_accents((s or "").strip().lower())
    s = s.replace("_", " ")
    s = " ".join(s.split())
    return s


def _display_status(raw_status: str) -> str:
    """
    Padroniza o texto exibido no front (melhora consistência).
    """
    st = _norm_status(raw_status)

    if st.startswith("deferid"):
        return "Deferido"
    if st.startswith("indeferid"):
        return "Indeferido"
    if ("espera" in st) or ("penden" in st) or ("aguard" in st) or ("analis" in st):
        return "Em espera"

    # fallback: tenta title() do original
    rs = (raw_status or "").strip()
    return rs.title() if rs else ""


def _filtrar_status_gestao(query, coluna, status):
    st = func.lower(func.trim(coluna))
    if status in ("deferido", "indeferido"):
        return query.filter(st.like(status[:-1] + "%"))
    if status == "em_espera":
        return query.filter(or_(*(st.like(p) for p in (
            "%espera%", "%penden%", "%aguard%", "%an_lis%",
        ))))
    return query.filter(st == status) if status else query


def _linhas_gestao_justificativas(status):
    ag, jp, ep = Agendamento, JustificativaPonto, EsquecimentoPonto

    def vazio():
        return literal(None, type_=db.String())

    agendamentos = db.session.query(
        ag.funcionario_id.label("user_id"), ag.id.label("id"),
        ag.data.label("data"), ag.data_fim.label("data_fim"),
        ag.motivo.label("motivo"), ag.status.label("status"),
        ag.nome_substituto.label("nome_substituto"), ag.substituicao.label("substituicao"),
        ag.lote_id.label("lote_id"), literal("agendamento").label("tipo"),
    )
    justificativas = db.session.query(
        jp.user_id, jp.id, jp.data, jp.data_fim, jp.motivo, jp.status,
        vazio(), vazio(), vazio(), literal("justificativa"),
    )
    esquecimentos = db.session.query(
        ep.user_id, ep.id, ep.data_esquecimento, literal(None, type_=db.Date()),
        literal("ESQUECIMENTO"), ep.status, vazio(), vazio(), vazio(),
        literal("esquecimento"),
    )
    return _filtrar_status_gestao(agendamentos, ag.status, status).union_all(
        _filtrar_status_gestao(justificativas, jp.status, status),
        _filtrar_status_gestao(esquecimentos, ep.status, status),
    ).subquery()


@app.route("/admin/agendamentos", methods=["GET"])
@app.route("/admin/justificativas", methods=["GET"])
@login_required
def admin_agendamentos():
    if getattr(current_user, "tipo", None) != "administrador":
        flash("Acesso negado.", "danger")
        return redirect(url_for("index"))
    return render_template("admin_agendamentos.html")


@app.route("/admin/agendamentos/ajax", methods=["GET"])
@app.route("/admin/justificativas/ajax", methods=["GET"])
@login_required
def admin_agendamentos_ajax():
    if getattr(current_user, "tipo", None) != "administrador":
        return jsonify({"error": "Acesso negado"}), 403

    try:
        nome = (request.args.get("nome") or "").strip()
        status = (
            (request.args.get("status") or "").strip().lower()
        )  # deferido | indeferido | em_espera | ""
        cargo = (request.args.get("cargo") or "").strip()
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 10, type=int)
        order = (request.args.get("order") or "desc").strip().lower()

        # sanity
        page = max(1, page)
        per_page = max(5, min(per_page, 50))
        if order not in ("asc", "desc"):
            order = "desc"

        linhas = _linhas_gestao_justificativas(status)
        query = User.query.filter(
            User.ativo.is_(True),
            User.id.in_(db.select(linhas.c.user_id)),
        )

        if nome:
            query = query.filter(User.nome.ilike(f"%{nome}%"))

        if cargo:
            query = query.filter(User.cargo == cargo)

        funcionarios = query.order_by(User.nome, User.id).paginate(
            page=page, per_page=per_page, error_out=False,
        )
        por_servidor = defaultdict(list)
        if funcionarios.items:
            registros = db.session.query(linhas).filter(
                linhas.c.user_id.in_([usuario.id for usuario in funcionarios.items])
            ).order_by(linhas.c.data, linhas.c.tipo, linhas.c.id)
            for registro in registros:
                eh_agendamento = registro.tipo == "agendamento"
                fim = (registro.data_fim or registro.data) if not eh_agendamento else registro.data
                por_servidor[registro.user_id].append({
                    "id": registro.id,
                    "tipo": registro.tipo,
                    "data": _formatar_periodo_folga(registro.data, fim),
                    "data_iso": registro.data.isoformat(),
                    "motivo": MOTIVOS_FORMULARIO_PONTO.get(registro.motivo, registro.motivo),
                    "status": _display_status(registro.status),
                    "lote": bool(eh_agendamento and registro.motivo == "LM" and registro.lote_id),
                    "delete_url": url_for(
                        "admin_delete_agendamento", tipo=registro.tipo, id=registro.id,
                    ),
                    "substituto_url": url_for("admin_agendamento_set_substituto", id=registro.id)
                    if eh_agendamento else None,
                    "nome_substituto": registro.nome_substituto or "",
                    "substituicao": registro.substituicao or "",
                })

        dados = []
        for usuario in funcionarios.items:
            itens = sorted(
                por_servidor[usuario.id], key=lambda item: item["data_iso"],
                reverse=order == "desc",
            )
            dados.append({
                "id": usuario.id,
                "funcionario": (usuario.nome or "").title(),
                "cargo": usuario.cargo or "",
                "agendamentos": itens,
            })

        return jsonify(
            {
                "page": funcionarios.page,
                "pages": funcionarios.pages,
                "per_page": funcionarios.per_page,
                "total": funcionarios.total,
                "has_next": funcionarios.has_next,
                "has_prev": funcionarios.has_prev,
                "next_num": getattr(
                    funcionarios,
                    "next_num",
                    (funcionarios.page + 1 if funcionarios.has_next else None),
                ),
                "prev_num": getattr(
                    funcionarios,
                    "prev_num",
                    (funcionarios.page - 1 if funcionarios.has_prev else None),
                ),
                "filters": {
                    "nome": nome,
                    "status": status,
                    "cargo": cargo,
                    "order": order,
                },
                "dados": dados,
            }
        )

    except Exception:
        current_app.logger.exception("Erro em /admin/agendamentos/ajax")
        return jsonify({"error": "Não foi possível carregar as justificativas."}), 500


def _registros_para_excluir_justificativa(tipo, id, usuario_id=None):
    modelos = {
        "agendamento": (Agendamento, Agendamento.funcionario_id),
        "justificativa": (JustificativaPonto, JustificativaPonto.user_id),
        "esquecimento": (EsquecimentoPonto, EsquecimentoPonto.user_id),
    }
    modelo, proprietario = modelos[tipo]
    consulta = modelo.query
    if usuario_id is not None:
        consulta = consulta.filter(proprietario == usuario_id)
    filtro = modelo.id == id
    if modelo is Agendamento:
        agendamento = consulta.filter(filtro).first()
        if agendamento is None:
            return []
        if len(_chave_solicitacao_folga(agendamento)) == 2:
            filtro = (
                (Agendamento.funcionario_id == agendamento.funcionario_id)
                & (Agendamento.lote_id == agendamento.lote_id)
                & (Agendamento.motivo == "LM")
            )
    return consulta.filter(filtro).populate_existing().order_by(modelo.id).with_for_update().all()


# Exempt + validação manual do header CSRF
@csrf.exempt
@app.route("/admin/delete_agendamento/<int:id>", methods=["POST"])
@app.route("/admin/justificativas/<tipo>/<int:id>/excluir", methods=["POST"])
@login_required
def admin_delete_agendamento(id, tipo="agendamento"):
    if getattr(current_user, "tipo", None) != "administrador":
        return jsonify({"error": "Acesso negado"}), 403

    if not _csrf_ok_from_header(request):
        return jsonify({"error": "CSRF inválido ou ausente."}), 400

    if tipo not in ("agendamento", "justificativa", "esquecimento"):
        return jsonify({"error": "Tipo de justificativa inválido."}), 404

    try:
        registros = _registros_para_excluir_justificativa(tipo, id)
        if not registros:
            return jsonify({"error": "Justificativa não encontrada ou já excluída."}), 404
        removidos = [registro.id for registro in registros]
        motivos = set()
        if tipo == "agendamento":
            usuario_id = registros[0].funcionario_id
            for registro in registros:
                if _display_status(registro.status) == "Deferido":
                    motivos.update((valor or "").strip().upper() for valor in (
                        registro.motivo, registro.tipo_folga,
                    ))
        for registro in registros:
            db.session.delete(registro)
        if "BH" in motivos:
            usuario = db.session.get(User, usuario_id)
            usuario.banco_horas = _calcular_bh_usuario(usuario_id, usuario)["saldo_disponivel_min"]
        if "TRE" in motivos:
            sync_tre_user(usuario_id, commit=False)
        db.session.commit()
        current_app.logger.info(
            "Justificativa %s/%s excluída por admin %s (%s registros).",
            tipo, id, current_user.id, len(removidos),
        )
        return jsonify(success=True, message="Justificativa excluída.", removidos=removidos)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Erro ao excluir justificativa %s/%s", tipo, id)
        return jsonify({"error": "Não foi possível excluir a justificativa."}), 500


# ✅ ROTA: salvar substituto (M/I/T/N serializado no campo nome_substituto)
@csrf.exempt
@app.route("/admin/agendamento/<int:id>/substituto", methods=["POST"])
@login_required
def admin_agendamento_set_substituto(id):
    if getattr(current_user, "tipo", None) != "administrador":
        return jsonify({"success": False, "error": "Acesso negado"}), 403

    if not _csrf_ok_from_header(request):
        return jsonify({"success": False, "error": "CSRF inválido ou ausente."}), 400

    ag = Agendamento.query.get_or_404(id)

    payload = request.get_json(silent=True) or {}
    nome = (payload.get("nome_substituto") or "").strip()

    if len(nome) > 255:
        return (
            jsonify(
                {
                    "success": False,
                    "error": "Nome do substituto muito longo (máx. 255).",
                }
            ),
            400,
        )

    try:
        if nome:
            ag.nome_substituto = nome
            ag.substituicao = "Sim"
        else:
            ag.nome_substituto = None
            ag.substituicao = "Não"

        db.session.commit()
        return (
            jsonify(
                {
                    "success": True,
                    "id": ag.id,
                    "nome_substituto": ag.nome_substituto or "",
                    "substituicao": ag.substituicao,
                }
            ),
            200,
        )

    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Erro ao salvar substituição no agendamento %s", id
        )
        return (
            jsonify(
                {"success": False, "error": "Não foi possível salvar a substituição."}
            ),
            500,
        )


# ===========================================
# RESUMO DE USUÁRIOS / SALDOS (ADMIN)
# + ALTERAR E-MAIL (ADMIN) COM ENVIO DE LINK DE REDEFINIÇÃO
# + ATUALIZAR DADOS CADASTRAIS DO USUÁRIO (ADMIN)
#
# ✅ Suporte ao modal do relatório (user_info_all.html atualizado):
#   - Envia para o template:
#       report_types
#       total_filtrado (q+status)
#       total_ativos / total_inativos / total_todos
#   - Mantém: paginação, busca, filtro status, expand/collapse, toggle ativo,
#             alterar e-mail, tre/bh detalhes etc.
#
# ⚠️ Este arquivo assume que você já tem no projeto:
#   - app (Flask) / db (SQLAlchemy)
#   - Models: User, Agendamento
#   - funções: sync_tre_user(user_id), send_password_reset_email(user)
# ===========================================

import datetime

from flask import (
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

# ✅ Tipos disponíveis para o modal do relatório (frontend)
REPORT_TYPES = [
    {"code": "AB", "label": "Abonadas"},
    {"code": "BH", "label": "Banco de Horas"},
    {"code": "TRE", "label": "TRE"},
    {"code": "LM", "label": "Licenças Médicas"},
    {"code": "DL", "label": "Dispensa Legal"},
    {"code": "DS", "label": "Doação de Sangue"},
    {"code": "FS", "label": "Falta Simples"},
    {"code": "OUTROS", "label": "Outros"},
]


# ===========================================
# HELPERS
# ===========================================
def _apply_user_filters(base_query, q: str, status_filtro: str):
    """
    Reaproveita a mesma lógica da tela:
      - status: ativos | inativos | todos
      - q: filtro por nome/registro/email
    """
    status_filtro = (status_filtro or "ativos").strip().lower()
    if status_filtro not in ("ativos", "inativos", "todos"):
        status_filtro = "ativos"

    q = (q or "").strip()

    user_q = base_query

    if hasattr(User, "ativo"):
        if status_filtro == "ativos":
            user_q = user_q.filter(User.ativo.is_(True))
        elif status_filtro == "inativos":
            user_q = user_q.filter(User.ativo.is_(False))

    if q:
        like = f"%{q}%"
        user_q = user_q.filter(
            or_(
                User.nome.ilike(like),
                User.registro.ilike(like),
                User.email.ilike(like),
            )
        )

    return user_q, status_filtro, q


def _parse_date_field(value):
    """
    Aceita:
      - YYYY-MM-DD (input type="date")
      - DD/MM/YYYY
    Retorna date ou None.
    """
    value = (value or "").strip()
    if not value:
        return None

    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(value, fmt).date()
        except ValueError:
            pass

    raise ValueError(f'Data inválida: "{value}"')


def _redirect_user_info_all_from_form():
    page = request.form.get("page", 1, type=int)
    per_page = request.form.get("per_page", 10, type=int)
    q = request.form.get("q", "", type=str)
    status = request.form.get("status", "ativos", type=str)

    return redirect(
        url_for(
            "user_info_all",
            page=page,
            per_page=per_page,
            q=q,
            status=status,
        )
    )


# ===========================================
# TELA PRINCIPAL
# ===========================================
@app.route("/user_info_all", methods=["GET"])
@login_required
def user_info_all():
    if getattr(current_user, "tipo", None) != "administrador":
        flash("Acesso negado. Esta página é exclusiva para administradores.", "danger")
        return redirect(url_for("index"))

    page = request.args.get("page", 1, type=int)
    page = max(1, int(page or 1))

    PER_PAGE_DEFAULT = 10
    per_page = request.args.get("per_page", PER_PAGE_DEFAULT, type=int)
    if not per_page:
        per_page = PER_PAGE_DEFAULT
    per_page = max(5, min(int(per_page), 50))

    q = (request.args.get("q", "", type=str) or "").strip()
    status_filtro = (request.args.get("status", "ativos", type=str) or "ativos").strip()

    user_q, status_filtro_norm, q_norm = _apply_user_filters(
        User.query, q, status_filtro
    )

    pagination = user_q.order_by(User.nome.asc()).paginate(
        page=page,
        per_page=per_page,
        error_out=False,
    )
    users = pagination.items or []
    user_ids = [u.id for u in users] or [-1]

    total_filtrado = int(getattr(pagination, "total", 0) or 0)

    try:
        total_todos = int(User.query.count() or 0)
    except Exception:
        total_todos = 0

    total_ativos = total_todos
    total_inativos = 0
    if hasattr(User, "ativo"):
        try:
            total_ativos = int(User.query.filter(User.ativo.is_(True)).count() or 0)
            total_inativos = int(User.query.filter(User.ativo.is_(False)).count() or 0)
        except Exception:
            total_ativos = total_todos
            total_inativos = 0

    # Sincroniza TRE
    for u in users:
        try:
            sync_tre_user(u.id)
        except Exception:
            current_app.logger.exception("Erro ao sincronizar TRE do usuário %s", u.id)

    ABONADAS_POR_ANO = 6
    ano_atual = datetime.date.today().year

    resumos = {}
    for u in users:
        total_tre = int(getattr(u, "tre_total", 0) or 0)
        usadas_tre = int(getattr(u, "tre_usufruidas", 0) or 0)
        saldo_tre = total_tre - usadas_tre
        if saldo_tre < 0:
            saldo_tre = 0

        bh_resumo = _calcular_bh_usuario(u.id, u)
        bh_saldo_min = int(bh_resumo["saldo_disponivel_min"])

        resumos[u.id] = {
            "abonadas_total": ABONADAS_POR_ANO,
            "abonadas_usadas": 0,
            "abonadas_restantes": ABONADAS_POR_ANO,
            "abonadas": ABONADAS_POR_ANO,  # compat/legado
            "tre_registros": int(total_tre),
            "tre_saldo_horas": float(saldo_tre),
            "bh_registros": 0,  # compat/legado
            "bh_saldo_horas": float(bh_saldo_min / 60),  # compat/legado
            "bh_saldo_min": bh_saldo_min,
            "tre_agendamentos": [],
            "bh_agendamentos": [],
        }

    # ====== ABONADAS ======
    try:
        Ag = Agendamento
        ag_uid = getattr(Ag, "funcionario_id")
        ag_stat = getattr(Ag, "status")
        ag_data = getattr(Ag, "data")
        ag_mot = getattr(Ag, "motivo")
        ag_tipoF = getattr(Ag, "tipo_folga")

        status_cond = func.lower(ag_stat) == "deferido"
        ab_filter = or_(func.upper(ag_tipoF) == "AB", func.upper(ag_mot) == "AB")

        rows = (
            db.session.query(
                ag_uid.label("uid"),
                func.count(Ag.id).label("qtd"),
            )
            .filter(ag_uid.in_(user_ids))
            .filter(status_cond)
            .filter(ab_filter)
            .filter(func.extract("year", ag_data) == ano_atual)
            .group_by(ag_uid)
            .all()
        )

        for uid, qtd_usadas in rows:
            if uid in resumos:
                usadas = int(qtd_usadas or 0)
                restante = ABONADAS_POR_ANO - usadas
                if restante < 0:
                    restante = 0
                resumos[uid]["abonadas_usadas"] = usadas
                resumos[uid]["abonadas_restantes"] = restante
                resumos[uid]["abonadas"] = restante

    except Exception as e:
        current_app.logger.exception("Erro ao calcular abonadas: %s", e)

    # ====== TRE ======
    try:
        Ag = Agendamento
        ag_uid = getattr(Ag, "funcionario_id")
        ag_stat = getattr(Ag, "status")
        ag_data = getattr(Ag, "data")
        ag_mot = getattr(Ag, "motivo")
        ag_tipoF = getattr(Ag, "tipo_folga")

        status_cond = func.lower(ag_stat) == "deferido"
        tre_filter = or_(func.upper(ag_tipoF) == "TRE", func.upper(ag_mot) == "TRE")

        query = (
            Ag.query.filter(ag_uid.in_(user_ids)).filter(status_cond).filter(tre_filter)
        )
        if ag_data is not None:
            query = query.order_by(ag_data.asc())
        tre_rows = query.all()

        for ag in tre_rows:
            uid_val = getattr(ag, "funcionario_id", None)
            if uid_val in resumos:
                resumos[uid_val].setdefault("tre_agendamentos", []).append(ag)

    except Exception as e:
        current_app.logger.exception("Erro ao listar TRE: %s", e)

    # ====== BH ======
    try:
        Ag = Agendamento
        ag_uid = getattr(Ag, "funcionario_id")
        ag_stat = getattr(Ag, "status")
        ag_data = getattr(Ag, "data")
        ag_mot = getattr(Ag, "motivo")
        ag_tipoF = getattr(Ag, "tipo_folga")

        status_cond = func.lower(ag_stat) == "deferido"
        bh_filter = or_(func.upper(ag_tipoF) == "BH", func.upper(ag_mot) == "BH")

        query = (
            Ag.query.filter(ag_uid.in_(user_ids)).filter(status_cond).filter(bh_filter)
        )
        if ag_data is not None:
            query = query.order_by(ag_data.asc())
        bh_rows = query.all()

        for ag in bh_rows:
            uid_val = getattr(ag, "funcionario_id", None)
            if uid_val in resumos:
                resumos[uid_val].setdefault("bh_agendamentos", []).append(ag)

    except Exception as e:
        current_app.logger.exception("Erro ao listar Banco de Horas: %s", e)

    return render_template(
        "user_info_all.html",
        users=users,
        resumos=resumos,
        page=pagination.page,
        per_page=pagination.per_page,
        pages=pagination.pages,
        total=pagination.total,
        q=q_norm,
        status=status_filtro_norm,
        # modal relatório
        report_types=REPORT_TYPES,
        total_filtrado=total_filtrado,
        total_ativos=total_ativos,
        total_inativos=total_inativos,
        total_todos=total_todos,
    )


# ===========================================
# ✅ ATUALIZAR DADOS DO USUÁRIO (ADMIN)
# compatível com o HTML novo:
# url_for("admin_atualizar_usuario", user_id=user.id)
# ===========================================
@app.route("/admin/usuarios/<int:user_id>/atualizar", methods=["POST"])
@login_required
def admin_atualizar_usuario(user_id):
    if getattr(current_user, "tipo", None) != "administrador":
        flash("Acesso negado.", "danger")
        return redirect(url_for("index"))

    usuario = User.query.get_or_404(user_id)

    try:
        nome = _clean_str(request.form.get("nome"))
        registro = _clean_str(request.form.get("registro"))
        celular = _clean_str(request.form.get("celular"))
        cpf = _clean_str(request.form.get("cpf"))
        rg = _clean_str(request.form.get("rg"))
        orgao_emissor = _clean_str(request.form.get("orgao_emissor"), upper=True)
        graduacao = _clean_str(request.form.get("graduacao"))
        cargo = _clean_str(request.form.get("cargo"))

        data_nascimento = _parse_date_field(request.form.get("data_nascimento"))
        data_emissao_rg = _parse_date_field(request.form.get("data_emissao_rg"))

        if not nome:
            flash("O nome do servidor é obrigatório.", "warning")
            return _redirect_user_info_all_from_form()

        if not registro:
            flash("O registro do servidor é obrigatório.", "warning")
            return _redirect_user_info_all_from_form()

        # duplicidade de registro
        registro_existente = User.query.filter(
            User.id != usuario.id, User.registro == registro
        ).first()
        if registro_existente:
            flash("Já existe outro usuário com esse registro.", "danger")
            return _redirect_user_info_all_from_form()

        # duplicidade de CPF
        if cpf:
            cpf_existente = User.query.filter(
                User.id != usuario.id, User.cpf == cpf
            ).first()
            if cpf_existente:
                flash("Já existe outro usuário com esse CPF.", "danger")
                return _redirect_user_info_all_from_form()

        # duplicidade de RG
        if rg:
            rg_existente = User.query.filter(
                User.id != usuario.id, User.rg == rg
            ).first()
            if rg_existente:
                flash("Já existe outro usuário com esse RG.", "danger")
                return _redirect_user_info_all_from_form()

        usuario.nome = nome
        usuario.registro = registro
        usuario.celular = celular
        usuario.data_nascimento = data_nascimento
        usuario.cpf = cpf
        usuario.rg = rg
        usuario.data_emissao_rg = data_emissao_rg
        usuario.orgao_emissor = orgao_emissor
        usuario.graduacao = graduacao
        usuario.cargo = cargo

        db.session.commit()

        current_app.logger.info(
            "Admin %s (id=%s) atualizou dados do usuário %s (id=%s)",
            getattr(current_user, "nome", "admin"),
            getattr(current_user, "id", None),
            getattr(usuario, "nome", "usuario"),
            usuario.id,
        )

        flash(f'Dados de "{usuario.nome}" atualizados com sucesso.', "success")
        return _redirect_user_info_all_from_form()

    except ValueError as e:
        db.session.rollback()
        flash(str(e), "danger")
        return _redirect_user_info_all_from_form()

    except IntegrityError:
        db.session.rollback()
        flash(
            "Não foi possível salvar os dados. Verifique se registro, CPF ou RG já existem no sistema.",
            "danger",
        )
        return _redirect_user_info_all_from_form()

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Erro ao atualizar usuário %s: %s", user_id, e)
        flash(f"Erro ao atualizar usuário: {str(e)}", "danger")
        return _redirect_user_info_all_from_form()


# ===========================================
# ✅ ALTERAR E-MAIL DO USUÁRIO (ADMIN)
# ===========================================
@app.route("/admin/user/<int:user_id>/alterar_email", methods=["POST"])
@login_required
def admin_alterar_email(user_id):
    if getattr(current_user, "tipo", None) != "administrador":
        flash("Acesso negado.", "danger")
        return redirect(url_for("index"))

    novo_email = _clean_str(request.form.get("novo_email"), lower=True)

    page = request.form.get("page", 1, type=int)
    per_page = request.form.get("per_page", 10, type=int)
    q = request.form.get("q", "", type=str)
    status = request.form.get("status", "ativos", type=str)

    if not novo_email or "@" not in novo_email:
        flash("Informe um e-mail válido.", "danger")
        return redirect(
            url_for("user_info_all", page=page, per_page=per_page, q=q, status=status)
        )

    usuario = User.query.get(user_id)
    if not usuario:
        flash("Usuário não encontrado.", "danger")
        return redirect(
            url_for("user_info_all", page=page, per_page=per_page, q=q, status=status)
        )

    ja_existe = User.query.filter(
        func.lower(User.email) == novo_email, User.id != usuario.id
    ).first()
    if ja_existe:
        flash("Este e-mail já está em uso por outro usuário.", "danger")
        return redirect(
            url_for("user_info_all", page=page, per_page=per_page, q=q, status=status)
        )

    try:
        old_email = (usuario.email or "").strip().lower()
        usuario.email = novo_email
        db.session.commit()

        current_app.logger.info(
            "Admin %s (id=%s) alterou o e-mail do usuário %s (id=%s) de '%s' para '%s'",
            getattr(current_user, "nome", "admin"),
            getattr(current_user, "id", None),
            getattr(usuario, "nome", "usuario"),
            usuario.id,
            old_email,
            novo_email,
        )

        try:
            send_password_reset_email(usuario)
            flash(
                f"E-mail atualizado e link de redefinição enviado para {novo_email}.",
                "success",
            )
        except Exception:
            current_app.logger.exception(
                "Falha ao enviar e-mail de redefinição após troca de e-mail (admin)"
            )
            flash(
                "E-mail atualizado, mas não foi possível enviar o link de redefinição agora.",
                "warning",
            )

    except IntegrityError:
        db.session.rollback()
        flash("Não foi possível atualizar: e-mail já existe no sistema.", "danger")
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(
            "Erro ao alterar e-mail do usuário %s: %s", user_id, e
        )
        flash(f"Erro ao atualizar e-mail: {str(e)}", "danger")

    return redirect(
        url_for("user_info_all", page=page, per_page=per_page, q=q, status=status)
    )


# ===========================================
# (RECOMENDADO) TRATAR ERRO DE CSRF EM AJAX
# ===========================================
try:
    from flask_wtf.csrf import CSRFError
except Exception:
    CSRFError = None

if CSRFError is not None:

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return (
                jsonify(
                    success=False,
                    error="Falha de segurança (CSRF). Recarregue a página e tente novamente.",
                ),
                400,
            )
        return "Falha de segurança (CSRF). Recarregue a página e tente novamente.", 400


# ===========================================
# TOGGLE ATIVO / INATIVO
# ===========================================
@app.route("/toggle_user_ativo/<int:user_id>", methods=["POST"])
@login_required
def toggle_user_ativo(user_id):
    if getattr(current_user, "tipo", None) != "administrador":
        return jsonify(success=False, error="Acesso negado."), 403

    user = User.query.get_or_404(user_id)

    if not hasattr(user, "ativo"):
        return jsonify(success=False, error='Campo "ativo" não existe no usuário.'), 400

    current_app.logger.info(
        "Alterando status do usuário %s (antes: %s)", user.id, user.ativo
    )

    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form.to_dict(flat=True) or {}

    novo_ativo = payload.get("ativo", None)

    if novo_ativo is not None:
        try:
            if isinstance(novo_ativo, str):
                nv = novo_ativo.strip().lower()
                if nv in ("1", "true", "t", "sim", "s", "yes", "y"):
                    user.ativo = True
                elif nv in ("0", "false", "f", "nao", "não", "n", "no"):
                    user.ativo = False
                else:
                    user.ativo = not bool(user.ativo)
            elif isinstance(novo_ativo, (int, float)):
                user.ativo = bool(int(novo_ativo))
            else:
                user.ativo = bool(novo_ativo)
        except Exception:
            user.ativo = not bool(user.ativo)
    else:
        user.ativo = not bool(user.ativo)

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(
            "Erro ao salvar status do usuário %s: %s", user.id, e
        )
        return jsonify(success=False, error="Erro ao salvar no banco."), 500

    current_app.logger.info(
        "Status do usuário %s alterado para %s", user.id, user.ativo
    )
    return jsonify(success=True, ativo=bool(user.ativo)), 200


# ===========================================
# CHECK UNIQUE
# ===========================================
@app.route("/check_unique")
def check_unique():
    campo = request.args.get("campo")
    valor = (request.args.get("valor", "") or "").strip()
    exclude_id = request.args.get("exclude_id", type=int)

    q = User.query

    if exclude_id:
        q = q.filter(User.id != exclude_id)

    exists = False
    if campo == "registro":
        exists = q.filter(User.registro == valor).first() is not None
    elif campo == "email":
        exists = q.filter(func.lower(User.email) == valor.lower()).first() is not None
    elif campo == "cpf":
        exists = q.filter(User.cpf == valor).first() is not None
    elif campo == "rg":
        exists = q.filter(User.rg == valor).first() is not None

    return jsonify({"exists": exists})


# ===========================================
# BUSCA DE USUÁRIOS PARA O MODAL DE SELEÇÃO MANUAL
# /admin/users/search?q=...&status=ativos|inativos|todos&page=1&per_page=40
# ===========================================
@app.route("/admin/users/search", methods=["GET"])
@login_required
def admin_users_search():
    if getattr(current_user, "tipo", None) != "administrador":
        return jsonify({"items": [], "total": 0, "has_more": False}), 403

    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "ativos").strip().lower()
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 40, type=int)

    per_page = max(10, min(per_page, 80))
    page = max(1, page)

    user_q = User.query

    if hasattr(User, "ativo"):
        if status == "ativos":
            user_q = user_q.filter(User.ativo.is_(True))
        elif status == "inativos":
            user_q = user_q.filter(User.ativo.is_(False))

    if q:
        like = f"%{q}%"
        user_q = user_q.filter(
            or_(
                User.nome.ilike(like),
                User.registro.ilike(like),
                User.email.ilike(like),
            )
        )

    total = int(user_q.count() or 0)

    rows = (
        user_q.order_by(User.nome.asc())
        .offset((page - 1) * per_page)
        .limit(per_page + 1)
        .all()
    )

    has_more = len(rows) > per_page
    rows = rows[:per_page]

    items = [
        {
            "id": u.id,
            "nome": (u.nome or "").strip() or "Sem nome",
            "ativo": bool(getattr(u, "ativo", True)),
        }
        for u in rows
    ]

    return (
        jsonify(
            {
                "items": items,
                "total": total,
                "has_more": bool(has_more),
            }
        ),
        200,
    )


import os
from pathlib import Path
from typing import Optional

from flask import current_app

# ===========================================
# Config Uploads (TRE / Protocolos persistentes)
# Render Disk:
#   - Mount Path: /var/data
#   - Env var (recomendado): UPLOAD_FOLDER=/var/data/uploads/tre
#     (vai gerar: /var/data/uploads/tre/tre  e  /var/data/uploads/tre/protocolos/agendamentos)
#
# Se você preferir NÃO ter "tre/tre", use:
#   UPLOAD_FOLDER=/var/data/uploads
#   (vai gerar: /var/data/uploads/tre  e  /var/data/uploads/protocolos/agendamentos)
# ===========================================
ALLOWED_EXTENSIONS = {"pdf"}

_raw_env_upload = os.getenv("UPLOAD_FOLDER", "").strip()
if _raw_env_upload:
    _env_upload = _raw_env_upload
    if _env_upload.startswith("UPLOAD_FOLDER="):  # defesa
        _env_upload = _env_upload.split("=", 1)[1].strip()
else:
    # local/dev
    _env_upload = "uploads"

# Base do upload (se relativo, ancora no projeto)
_base_path = Path(_env_upload)
if not _base_path.is_absolute():
    BASE_UPLOAD_DIR = (Path(app.root_path) / _base_path).resolve()
else:
    BASE_UPLOAD_DIR = _base_path.resolve()

BASE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app.config["UPLOAD_FOLDER"] = str(BASE_UPLOAD_DIR)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20MB


# ------------------------------------------
# Helpers de arquivo
# ------------------------------------------
def allowed_file(filename: str) -> bool:
    return (
        bool(filename)
        and "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def _upload_base_dir() -> Path:
    """
    Base absoluta do upload.
    No Render: /var/data/... (Disk)
    No local: <root>/uploads/... (se UPLOAD_FOLDER relativo)
    """
    base = (current_app.config.get("UPLOAD_FOLDER") or "uploads").strip()
    p = Path(base)
    if not p.is_absolute():
        p = (Path(current_app.root_path) / p).resolve()
    else:
        p = p.resolve()
    return p


def _ensure_upload_subdir(subpath: str) -> Path:
    """
    Garante subpasta dentro do UPLOAD_FOLDER (ex.: 'tre', 'protocolos/agendamentos').
    """
    base = _upload_base_dir()
    p = (base / subpath).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


# ✅ Convenções finais
def _tre_dir() -> Path:
    return _ensure_upload_subdir("tre")


def _protocolos_dir() -> Path:
    return _ensure_upload_subdir("protocolos/agendamentos")


# ✅ ESTA é a função que sua rota /adicionar_tre chama
def _ensure_upload_dir() -> Path:
    return _tre_dir()


def _candidate_dirs_for_download(subpath: str) -> list[Path]:
    """
    Locais prováveis para buscar arquivos, com prioridade:
    1) UPLOAD_FOLDER/subpath (Render disk / padrão atual)
    2) caminhos legados locais
    3) fallback explícito do Render Disk
    """
    dirs: list[Path] = []

    # 1) caminho correto
    dirs.append(_ensure_upload_subdir(subpath))

    # 2) legados comuns
    dirs.append((Path(current_app.root_path) / "uploads" / subpath).resolve())
    dirs.append((Path(current_app.root_path) / subpath).resolve())

    # 3) fallback do Render Disk (se alguém usar sem UPLOAD_FOLDER)
    dirs.append((Path("/var/data/uploads") / subpath).resolve())
    dirs.append((Path("/var/data/uploads/tre") / subpath).resolve())

    # dedupe
    seen = set()
    uniq: list[Path] = []
    for p in dirs:
        rp = str(Path(p).resolve())
        if rp not in seen:
            uniq.append(Path(rp))
            seen.add(rp)
    return uniq


def _resolve_pdf_path(filename: Optional[str], subpath: str = "tre") -> Optional[Path]:
    """
    Resolve o caminho absoluto do arquivo salvo.
    subpath:
      - 'tre'
      - 'protocolos/agendamentos'
    """
    if not filename:
        return None
    safe_name = os.path.basename(filename)
    for base in _candidate_dirs_for_download(subpath):
        candidate = base / safe_name
        if candidate.is_file():
            return candidate.resolve()
    return None


# ------------------------------------------
# Protocolos (agendamentos)
# ------------------------------------------
def _protocolo_agendamento_abs_path(agendamento_id: int) -> str:
    """
    Caminho ABSOLUTO do PDF do protocolo.
    Vai para: UPLOAD_FOLDER/protocolos/agendamentos/
    """
    return str(_protocolos_dir() / f"protocolo_agendamento_{agendamento_id}.pdf")


# ------------------------------------------
# ✅ SYNC TRE (CORRIGIDO)
# - soma TRE.deferida usando dias_validados (se houver) senão dias_folga
# - aceita ajustes negativos (dias_folga/dias_validados negativos)
# - clamp para não ficar total negativo
# - tre_usufruidas: conta agendamentos deferidos de TRE por motivo OU tipo_folga
# ------------------------------------------
def sync_tre_user(usuario_id: int, *, commit=True):
    usuario = User.query.get(usuario_id)
    if not usuario:
        return 0, 0, 0

    # Total de dias de TRE creditados (inclui ajustes admin negativos, se existirem)
    tre_total = (
        db.session.query(
            func.coalesce(
                func.sum(
                    case(
                        (
                            TRE.status == "deferida",
                            func.coalesce(TRE.dias_validados, TRE.dias_folga),
                        ),
                        else_=0,
                    )
                ),
                0,
            )
        )
        .filter(TRE.funcionario_id == usuario_id)
        .scalar()
    )

    # Evita total negativo (por segurança)
    tre_total = int(tre_total or 0)
    if tre_total < 0:
        tre_total = 0

    # Quantidade de TRE já usufruídas (agendamentos deferidos)
    tre_usufruidas = (
        db.session.query(func.coalesce(func.count(Agendamento.id), 0))
        .filter(Agendamento.funcionario_id == usuario_id)
        .filter(func.lower(func.trim(Agendamento.status)) == "deferido")
        .filter(
            or_(
                func.upper(func.trim(Agendamento.motivo)) == "TRE",
                func.upper(func.trim(Agendamento.tipo_folga)) == "TRE",
            )
        )
        .scalar()
    )

    tre_usufruidas = int(tre_usufruidas or 0)

    tre_restantes = tre_total - tre_usufruidas
    if tre_restantes < 0:
        tre_restantes = 0

    usuario.tre_total = tre_total
    usuario.tre_usufruidas = tre_usufruidas
    if commit:
        db.session.commit()

    return usuario.tre_total, usuario.tre_usufruidas, tre_restantes


# ==========================================
# TRE - USUÁRIO
# (mantém upload com PDF obrigatório)
# ==========================================
@app.route("/adicionar_tre", methods=["GET", "POST"])
@login_required
def adicionar_tre():
    if request.method == "POST":
        dias_folga = request.form.get("dias_folga", type=int)
        arquivo = request.files.get("arquivo_pdf")

        if not dias_folga or dias_folga < 1 or not arquivo or not arquivo.filename:
            flash("Preencha corretamente os campos e anexe o PDF.", "danger")
            return redirect(url_for("adicionar_tre"))

        if not allowed_file(arquivo.filename):
            flash("Somente PDF é permitido.", "danger")
            return redirect(url_for("adicionar_tre"))

        filename = secure_filename(
            f"{current_user.id}_{datetime.datetime.now():%Y%m%d%H%M%S}_{arquivo.filename}"
        )

        save_dir = _ensure_upload_dir()
        arquivo.save(str(save_dir / filename))

        nova = TRE(
            funcionario_id=current_user.id,
            dias_folga=int(dias_folga),
            arquivo_pdf=filename,
            status="pendente",
            # novas colunas (se existirem no seu model/banco)
            origem=getattr(TRE, "origem", None) and "upload" or None,
            descricao=None,
        )

        try:
            db.session.add(nova)
            db.session.commit()
            sync_tre_user(current_user.id)
            try:
                _create_user_notification(
                    current_user.id,
                    "TRE enviada para analise",
                    body=f"Sua TRE de {nova.dias_folga} dia(s) foi cadastrada e esta pendente.",
                    level="warning",
                    url=url_for("minhas_tres"),
                    kind="tre_criada",
                    entity_type="tre",
                    entity_id=nova.id,
                )
                _notify_admins(
                    "Nova TRE aguardando analise",
                    body=f"{current_user.nome} enviou TRE de {nova.dias_folga} dia(s).",
                    level="warning",
                    url=url_for("admin_tres_list", status="pendente"),
                    kind="tre_pendente",
                    entity_type="tre",
                    entity_id=nova.id,
                    exclude_user_id=current_user.id,
                )
            except Exception:
                current_app.logger.exception(
                    "Falha ao preparar notificacao da TRE %s",
                    getattr(nova, "id", None),
                )
            flash("TRE enviada para análise do administrador.", "success")
            return redirect(url_for("historico"))
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception("Erro ao salvar TRE (upload): %s", e)
            flash("Erro ao enviar TRE. Tente novamente.", "danger")
            return redirect(url_for("adicionar_tre"))

    tres_ultimas = (
        TRE.query.filter_by(funcionario_id=current_user.id)
        .order_by(TRE.data_envio.desc())
        .limit(3)
        .all()
    )
    return render_template("adicionar_tre.html", user=current_user, tres=tres_ultimas)


@app.route("/minhas_tres", methods=["GET"])
@login_required
def minhas_tres():
    minhas = (
        TRE.query.filter_by(funcionario_id=current_user.id)
        .order_by(TRE.data_envio.desc())
        .all()
    )
    sync_tre_user(current_user.id)
    return render_template("minhas_tres.html", tres=minhas, user=current_user)


@app.route("/download_tre/<int:tre_id>", methods=["GET"])
@login_required
def download_tre(tre_id: int):
    tre = TRE.query.get_or_404(tre_id)

    if (
        tre.funcionario_id != current_user.id
        and getattr(current_user, "tipo", "") != "administrador"
    ):
        flash("Você não tem permissão para acessar este arquivo.", "danger")
        return redirect(url_for("minhas_tres"))

    # ✅ agora pode não existir PDF (admin ajuste)
    if not getattr(tre, "arquivo_pdf", None):
        flash(
            "Esta TRE não possui arquivo PDF anexado (registro/ajuste administrativo).",
            "info",
        )
        return redirect(
            url_for(
                "minhas_tres"
                if tre.funcionario_id == current_user.id
                else "admin_tres_list"
            )
        )

    pdf_path = _resolve_pdf_path(tre.arquivo_pdf)

    current_app.logger.info(
        "Download TRE id=%s filename=%s resolved_path=%s found=%s",
        tre_id,
        tre.arquivo_pdf,
        pdf_path,
        bool(pdf_path),
    )

    if not pdf_path:
        flash(
            "Arquivo de TRE não está disponível no servidor no momento. "
            "Isso pode ocorrer após atualização do sistema.",
            "warning",
        )
        return redirect(url_for("minhas_tres"))

    return send_file(
        path_or_file=str(pdf_path),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=os.path.basename(tre.arquivo_pdf),
        max_age=0,
    )


# ==========================================
# TRE - ADMIN (lista / decidir / excluir)
# ==========================================
@app.route("/admin/tres", methods=["GET"])
@login_required
def admin_tres_list():
    if getattr(current_user, "tipo", "") != "administrador":
        flash("Acesso negado.", "danger")
        return redirect(url_for("index"))

    status = request.args.get("status", "pendente")
    busca = request.args.get("q", "").strip()

    q = TRE.query.join(User, User.id == TRE.funcionario_id).filter(User.ativo.is_(True))

    if status in ("pendente", "deferida", "indeferida"):
        q = q.filter(TRE.status == status)

    if busca:
        like = f"%{busca}%"
        q = q.filter(or_(User.nome.ilike(like), User.registro.ilike(like)))

    tres = q.order_by(TRE.data_envio.desc(), TRE.id.desc()).all()
    return render_template("admin_tres.html", tres=tres, status=status)


@app.route("/admin/tre/<int:tre_id>/decidir", methods=["POST"])
@login_required
def admin_tre_decidir(tre_id: int):
    if getattr(current_user, "tipo", "") != "administrador":
        return jsonify({"error": "Acesso negado"}), 403

    tre = TRE.query.get_or_404(tre_id)
    user = User.query.get_or_404(tre.funcionario_id)

    acao = request.form.get("acao")
    dias_validados = request.form.get("dias_validados", type=int)
    parecer = (request.form.get("parecer_admin") or "").strip()

    if acao not in ("aprovar", "indeferir"):
        return jsonify({"error": "Ação inválida."}), 400

    if tre.status in ("deferida", "indeferida"):
        return jsonify({"error": "Esta TRE já foi analisada."}), 400

    if acao == "aprovar":
        dias_aprovados = (
            int(dias_validados)
            if (dias_validados and dias_validados > 0)
            else int(tre.dias_folga or 0)
        )

        tre.status = "deferida"
        tre.dias_validados = dias_aprovados
        tre.parecer_admin = parecer or None
        tre.validado_em = datetime.datetime.utcnow()
        tre.validado_por_id = current_user.id

        db.session.commit()
        sync_tre_user(user.id)

        try:
            _create_user_notification(
                user.id,
                "TRE deferida",
                body=f"Sua TRE foi deferida com {dias_aprovados} dia(s) validado(s).",
                level="success",
                url=url_for("minhas_tres"),
                kind="tre_deferida",
                entity_type="tre",
                entity_id=tre.id,
            )
        except Exception:
            current_app.logger.exception(
                "Falha ao preparar notificacao de deferimento da TRE %s",
                getattr(tre, "id", None),
            )

        # =========================
        # BOTBOT/WhatsApp para TRE deferida
        # =========================
        try:
            admin_nome = (current_user.nome or "").strip() or "Administração"

            mensagem_botbot = (
                f"✅ *TRE deferida*\n\n"
                f"Olá, {user.nome}.\n\n"
                f"Sua TRE foi analisada e *deferida* pela administração da unidade.\n\n"
                f"📄 *Tipo:* TRE\n"
                f"📅 *Dias validados:* {dias_aprovados} dia(s)\n"
                f"✅ *Status:* DEFERIDA\n"
                f"🧾 *Protocolo TRE:* #{tre.id}\n"
                f"👤 *Analisado por:* {admin_nome}\n"
            )

            if parecer:
                mensagem_botbot += f"📝 *Parecer:* {parecer}\n"

            mensagem_botbot += (
                f"\nA informação já consta no Portal do Servidor.\n\n"
                f"_Mensagem automática da E.M. José Padin Mouta._"
            )

            enviar_botbot_texto(user, mensagem_botbot)

        except Exception:
            current_app.logger.exception(
                "Falha ao preparar/enviar BotBot de deferimento da TRE %s",
                tre.id,
            )

        return jsonify(
            {"success": True, "message": f"TRE deferida (+{dias_aprovados} dia(s))."}
        )

    tre.status = "indeferida"
    tre.dias_validados = (
        int(dias_validados) if (dias_validados and dias_validados > 0) else None
    )
    tre.parecer_admin = parecer or None
    tre.validado_em = datetime.datetime.utcnow()
    tre.validado_por_id = current_user.id

    db.session.commit()
    sync_tre_user(user.id)

    try:
        _create_user_notification(
            user.id,
            "TRE indeferida",
            body="Sua TRE foi analisada e indeferida.",
            level="danger",
            url=url_for("minhas_tres"),
            kind="tre_indeferida",
            entity_type="tre",
            entity_id=tre.id,
        )
    except Exception:
        current_app.logger.exception(
            "Falha ao preparar notificacao de indeferimento da TRE %s",
            getattr(tre, "id", None),
        )

    # =========================
    # BOTBOT/WhatsApp para TRE indeferida
    # =========================
    try:
        admin_nome = (current_user.nome or "").strip() or "Administração"

        mensagem_botbot = (
            f"❌ *TRE indeferida*\n\n"
            f"Olá, {user.nome}.\n\n"
            f"Sua TRE foi analisada e, no momento, foi *indeferida* pela administração da unidade.\n\n"
            f"📄 *Tipo:* TRE\n"
            f"❌ *Status:* INDEFERIDA\n"
            f"🧾 *Protocolo TRE:* #{tre.id}\n"
            f"👤 *Analisado por:* {admin_nome}\n"
        )

        if parecer:
            mensagem_botbot += f"📝 *Parecer:* {parecer}\n"

        mensagem_botbot += (
            f"\nPara mais informações, consulte a administração da unidade.\n\n"
            f"_Mensagem automática da E.M. José Padin Mouta._"
        )

        enviar_botbot_texto(user, mensagem_botbot)

    except Exception:
        current_app.logger.exception(
            "Falha ao preparar/enviar BotBot de indeferimento da TRE %s",
            tre.id,
        )

    return jsonify({"success": True, "message": "TRE indeferida."})


@app.route("/admin/tre/<int:tre_id>/excluir", methods=["POST"])
@login_required
def admin_tre_excluir(tre_id: int):
    if getattr(current_user, "tipo", "") != "administrador":
        return jsonify({"error": "Acesso negado"}), 403

    tre = TRE.query.get_or_404(tre_id)
    user = User.query.get_or_404(tre.funcionario_id)

    try:
        db.session.delete(tre)
        db.session.commit()
        sync_tre_user(user.id)
        return jsonify({"success": True})
    except Exception as e:
        current_app.logger.exception("Erro ao excluir TRE id=%s: %s", tre_id, e)
        db.session.rollback()
        return jsonify({"error": "Falha ao excluir a TRE."}), 500


# ==========================================
# ✅ ADMIN: LANÇAR / REMOVER TRE (MESMA PÁGINA)
# - acao=adicionar: cria crédito positivo
# - acao=remover: cria ajuste negativo (dias_folga negativo)
# - PDF opcional (conforme seu patch: arquivo_pdf pode ser NULL)
# ==========================================
@app.route("/admin/tre/lancar", methods=["GET", "POST"])
@login_required
def admin_tre_lancar():
    if getattr(current_user, "tipo", "") != "administrador":
        flash("Acesso negado.", "danger")
        return redirect(url_for("index"))

    if request.method == "POST":
        # 1) dados
        try:
            funcionario_id = int(request.form.get("funcionario_id", "0") or 0)
        except ValueError:
            funcionario_id = 0

        acao = (
            (request.form.get("acao") or "adicionar").strip().lower()
        )  # adicionar|remover
        dias_in = request.form.get("dias_folga", type=int)
        descricao = (request.form.get("descricao") or "").strip() or None
        parecer = (request.form.get("parecer_admin") or "").strip() or None
        arquivo = request.files.get("arquivo_pdf")  # opcional agora

        if not funcionario_id:
            flash("Selecione um servidor.", "warning")
            return redirect(url_for("admin_tre_lancar"))

        user = User.query.get(funcionario_id)
        if not user or (hasattr(user, "ativo") and not bool(user.ativo)):
            flash("Servidor inválido ou inativo.", "warning")
            return redirect(url_for("admin_tre_lancar"))

        if acao not in ("adicionar", "remover"):
            flash("Ação inválida.", "warning")
            return redirect(url_for("admin_tre_lancar"))

        if not dias_in or dias_in < 1:
            flash("Informe uma quantidade válida de dias (>= 1).", "warning")
            return redirect(url_for("admin_tre_lancar"))

        # 2) PDF: valida somente se veio arquivo
        filename = None
        if arquivo and arquivo.filename:
            if not allowed_file(arquivo.filename):
                flash("Somente PDF é permitido.", "danger")
                return redirect(url_for("admin_tre_lancar"))
            filename = secure_filename(
                f"ADMIN_{current_user.id}_U{user.id}_{datetime.datetime.now():%Y%m%d%H%M%S}_{arquivo.filename}"
            )
            save_dir = _ensure_upload_dir()
            arquivo.save(str(save_dir / filename))

        # 3) valor (positivo para adicionar, negativo para remover)
        dias_final = abs(int(dias_in))
        if acao == "remover":
            dias_final = -dias_final

        # 4) cria TRE já deferida (ajuste administrativo)
        nova = TRE(
            funcionario_id=user.id,
            dias_folga=dias_final,
            arquivo_pdf=filename,  # pode ser None
            status="deferida",
            dias_validados=dias_final,
            parecer_admin=parecer,
            validado_em=datetime.datetime.utcnow(),
            validado_por_id=current_user.id,
            # novas colunas (se existirem)
            origem=getattr(TRE, "origem", None) and "admin_ajuste" or None,
            descricao=descricao,
        )

        try:
            db.session.add(nova)
            db.session.commit()
            sync_tre_user(user.id)

            sinal = "+" if dias_final > 0 else ""
            _create_user_notification(
                user.id,
                "TRE ajustada pela administração",
                body=f"Seu saldo de TRE recebeu ajuste de {sinal}{dias_final} dia(s).",
                level="success" if dias_final > 0 else "warning",
                url=url_for("minhas_tres"),
                kind="tre_ajuste_admin",
                entity_type="tre",
                entity_id=nova.id,
            )
            flash(
                f"TRE ajustada para {user.nome} ({sinal}{dias_final} dia(s)).",
                "success",
            )
            return redirect(url_for("admin_tres_list", status="deferida"))

        except Exception as e:
            db.session.rollback()
            current_app.logger.exception("Erro ao lançar/remover TRE admin: %s", e)
            flash("Erro ao lançar/remover TRE. Verifique logs.", "danger")
            return redirect(url_for("admin_tre_lancar"))

    usuarios = User.query.filter(User.ativo.is_(True)).order_by(User.nome.asc()).all()
    return render_template(
        "admin_tre_lancar.html", usuarios=usuarios, hoje=date.today()
    )


# ==========================================
# ✅ RELATÓRIO PDF/ZIP (WeasyPrint) — robusto + filtrável + compatível com o modal
# - /user_info_report               -> lote (admin)  | output=pdf|zip
# - /user_info_report/<user_id>     -> individual (admin) | sempre PDF
#
# ✅ ADAPTAÇÃO (LM por período):
# - LM agora pode existir como "período" (vários registros diários vinculados por lote_id).
# - No relatório, LM é AGRUPADA por lote_id, exibindo:
#     • Data: "dd/mm/aaaa → dd/mm/aaaa"
#     • Detalhes: "X dia(s)"
#   evitando listar 120/180 linhas.
# - No cabeçalho da faixa da LM, mostra "TOTAL DIAS LM: X" (quando houver).
#
# ✅ Histórico respeita período + tipos + usuários.
# ✅ Saldos atuais (TRE/BH) são SEMPRE atuais (independente do período),
#    e DEVEM aparecer mesmo quando zerados.
#
# ✅ CORREÇÃO PRINCIPAL (BUG):
#    Se vierem user_ids, o backend SEMPRE prioriza user_ids (seleção manual),
#    mesmo que scope venha errado/ausente.
#
# ✅ fetch=1 ou XHR:
#    - não faz redirect em erro
#    - retorna text/plain com status HTTP
#
# ✅ Extras para o modal:
#   - /user_info_report_count
#   - /user_info_report_stats  (contagem por tipo no período/escopo)
#
# ✅ OTIMIZAÇÃO (GARGALO ZIP):
#   - Reduz custo de CPU do ZIP com compresslevel baixo (default=1)
#   - Pode desativar compressão (ZIP_STORED) via env:
#       REPORT_ZIP_COMPRESSION=stored
#     ou manter deflate com nível baixo:
#       REPORT_ZIP_COMPRESSION=deflated
#       REPORT_ZIP_COMPRESSLEVEL=1
#
# ⚠️ Dependências esperadas no projeto:
#   app, db, User, Agendamento, sync_tre_user
# ==========================================

import datetime
import io
import os
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from flask import (
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import case, func, or_
from weasyprint import HTML

# ---------------------------------------------------------------------
# CONFIG / CONSTANTES
# ---------------------------------------------------------------------
REPORT_CODES_ORDER: List[str] = ["AB", "BH", "TRE", "LM", "DL", "DS", "FS", "OUTROS"]
KNOWN_CODES: Set[str] = set(REPORT_CODES_ORDER)

CODE_LABEL: Dict[str, str] = {
    "AB": "Abonadas",
    "BH": "Banco de Horas (usufruído)",
    "TRE": "TRE",
    "LM": "Licenças Médicas",
    "DL": "Dispensa Legal",
    "DS": "Doação de Sangue",
    "FS": "Falta Simples",
    "OUTROS": "Outros",
}

CODE_TAG: Dict[str, str] = {
    "AB": "ab",
    "BH": "bh",
    "TRE": "tre",
    "LM": "lm",
    "DL": "dl",
    "DS": "ds",
    "FS": "fs",
    "OUTROS": "out",
}


# ---------------------------------------------------------------------
# ZIP tuning (reduz gargalo de CPU)
# ---------------------------------------------------------------------
def _truthy(v: str) -> bool:
    return str(v or "").strip().lower() in (
        "1",
        "true",
        "t",
        "yes",
        "y",
        "sim",
        "s",
        "on",
    )


_ZIP_MODE = (os.environ.get("REPORT_ZIP_COMPRESSION") or "deflated").strip().lower()
if _ZIP_MODE in ("store", "stored", "none", "off", "0"):
    ZIP_COMPRESSION = zipfile.ZIP_STORED
else:
    ZIP_COMPRESSION = zipfile.ZIP_DEFLATED

try:
    ZIP_COMPRESSLEVEL = int(os.environ.get("REPORT_ZIP_COMPRESSLEVEL", "1"))
except Exception:
    ZIP_COMPRESSLEVEL = 1


# ---------------------------------------------------------------------
# Helpers (auth / fetch-mode / fail)
# ---------------------------------------------------------------------
def _is_admin() -> bool:
    return (getattr(current_user, "tipo", None) or "").lower() == "administrador"


def _wants_fetch_mode() -> bool:
    if request.args.get("fetch") == "1":
        return True
    if (request.headers.get("X-Requested-With") or "").lower() == "xmlhttprequest":
        return True
    return False


def _fail(message: str, category: str = "danger", http_status: int = 400):
    """
    - Normal: flash + redirect (HTML)
    - Fetch/XHR: text/plain + status (SEM redirect)
    """
    if _wants_fetch_mode():
        resp = make_response(message, http_status)
        resp.headers["Content-Type"] = "text/plain; charset=utf-8"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    flash(message, category)
    return redirect(url_for("user_info_all"))


# ---------------------------------------------------------------------
# Helpers (string/data/saldo)
# ---------------------------------------------------------------------
def _clean_str(value, upper=False, lower=False, empty_as="dash"):
    s = str(value or "").strip()

    if not s or s.lower() in ("none", "null", "nan", "undefined"):
        return "—" if empty_as == "dash" else None

    if upper:
        s = s.upper()

    if lower:
        s = s.lower()

    return s


def _fmt_date(dt) -> str:
    try:
        return dt.strftime("%d/%m/%Y") if dt else "—"
    except Exception:
        return "—"


def _parse_date_arg(name: str) -> Optional[datetime.date]:
    raw = (request.args.get(name) or "").strip()
    if not raw:
        return None
    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").date()
    except Exception:
        return None


def _period_label(
    dt_ini: Optional[datetime.date], dt_fim: Optional[datetime.date]
) -> str:
    if dt_ini and dt_fim:
        return f"Período do relatório: {_fmt_date(dt_ini)} até {_fmt_date(dt_fim)}"
    if dt_ini and not dt_fim:
        return f"Período do relatório: a partir de {_fmt_date(dt_ini)}"
    if (not dt_ini) and dt_fim:
        return f"Período do relatório: até {_fmt_date(dt_fim)}"
    return "Período do relatório: período total"


def _format_bh_saldo(minutos: int) -> str:
    minutos = int(minutos or 0)
    sinal = "-" if minutos < 0 else ""
    m = abs(minutos)
    h = m // 60
    mi = m % 60
    return f"{sinal}{h}H {mi:02d}MIN"


def _format_tempo_bh(h, m) -> str:
    h = int(h or 0)
    m = int(m or 0)
    parts = []
    if h > 0:
        parts.append(f"{h}h")
    if m > 0:
        parts.append(f"{m}min")
    return " ".join(parts) if parts else "0min"


def _motivo_code(ag) -> str:
    m = (getattr(ag, "motivo", "") or "").strip().upper()
    t = (getattr(ag, "tipo_folga", "") or "").strip().upper()
    code = (t or m or "OUTROS").upper()
    return code if code in KNOWN_CODES else "OUTROS"


def _detalhes_ag(ag, code: str) -> str:
    det = []

    if code == "BH":
        det.append(
            f"Tempo: {_format_tempo_bh(getattr(ag,'horas',0), getattr(ag,'minutos',0))}"
        )
        dt_ref = getattr(ag, "data_referencia", None)
        if dt_ref:
            det.append("Ref.: " + _fmt_date(dt_ref))

    sub = (getattr(ag, "nome_substituto", None) or "").strip()
    if sub:
        det.append(f"Subst.: {sub}")

    return " • ".join(det) if det else "—"


def _get_logo_uri() -> Optional[str]:
    try:
        logo_path = Path(current_app.root_path) / "static" / "img" / "logo.png"
        if logo_path.exists():
            return logo_path.resolve().as_uri()
    except Exception:
        current_app.logger.exception("Falha ao montar logo_uri")
    return None


def _safe_filename(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return "servidor"
    for ch in ["/", "\\", ":", "*", "?", '"', "<", ">", "|"]:
        s = s.replace(ch, "-")
    s = " ".join(s.split())
    return s[:120] if len(s) > 120 else s


def _scope_label(scope: str) -> str:
    scope = (scope or "").lower().strip()
    if scope == "selected":
        return "Seleção manual (usuários selecionados)"
    if scope == "filtered_all":
        q = (request.args.get("q") or "").strip()
        st = (request.args.get("status") or "").strip().lower()
        parts = ["Filtrados"]
        if st:
            parts.append(f"status={st}")
        if q:
            parts.append(f"busca='{q}'")
        return " • ".join(parts)
    if scope == "ativos_all":
        return "Todos os usuários ativos"
    if scope == "all":
        return "Todos os usuários"
    if scope == "single":
        return "Individual"
    return scope or "—"


# ---------------------------------------------------------------------
# ✅ LM: agrupar por lote_id e exibir período + dias
# ---------------------------------------------------------------------
def _aggregate_lm_rows(
    ag_list: List["Agendamento"],
    dt_ini: Optional[datetime.date],
    dt_fim: Optional[datetime.date],
) -> Tuple[List[Dict[str, str]], int, int]:
    """
    Retorna:
      rows: [{date, category, details}, ...]  (1 row por lote)
      count_rows: quantidade de linhas (períodos)
      total_days: soma dos dias (por período) conforme regra
    Regra do total_days:
      - Se relatório NÃO tem filtro de período (dt_ini/dt_fim vazios): usa data_fim (se houver) para contar dias completos.
      - Se TEM filtro: conta apenas os dias presentes no recorte (qtd de datas únicas no ag_list daquele lote).
    """
    if not ag_list:
        return [], 0, 0

    use_full_period = dt_ini is None and dt_fim is None

    groups: Dict[str, List["Agendamento"]] = {}
    for ag in ag_list:
        lote = (getattr(ag, "lote_id", None) or "").strip()
        if lote:
            key = f"lote:{lote}"
        else:
            key = f"single:{getattr(ag,'id',None)}"
        groups.setdefault(key, []).append(ag)

    rows: List[Dict[str, str]] = []
    total_days = 0

    ordered = sorted(
        groups.values(),
        key=lambda xs: min(
            [getattr(x, "data", None) for x in xs if getattr(x, "data", None)]
            or [datetime.date.min]
        ),
    )

    for gs in ordered:
        dates = sorted({d for d in (getattr(x, "data", None) for x in gs) if d})
        if not dates:
            continue

        start = dates[0]

        if use_full_period:
            ends = []
            for x in gs:
                df = getattr(x, "data_fim", None)
                ends.append(df if df else getattr(x, "data", None))
            end = max([e for e in ends if e] or [start])
            if end < start:
                end = start
            days = (end - start).days + 1
        else:
            end = dates[-1]
            days = len(dates)

        total_days += int(days or 0)

        if start == end:
            date_str = _fmt_date(start)
            det = "—"
        else:
            date_str = f"{_fmt_date(start)} → {_fmt_date(end)}"
            det = f"{days} dia(s)"

        rows.append(
            {
                "date": date_str,
                "category": CODE_LABEL.get("LM", "Licenças Médicas"),
                "details": det,
            }
        )

    return rows, len(rows), total_days


# ---------------------------------------------------------------------
# Parsing de filtros (types / user_ids / scope / output / download)
# ---------------------------------------------------------------------
def _parse_types() -> Set[str]:
    types = request.args.getlist("types")
    if not types:
        raw = (request.args.get("types") or "").strip()
        if raw:
            types = [p.strip() for p in raw.split(",") if p.strip()]

    if not types:
        return set(REPORT_CODES_ORDER)

    normalized: Set[str] = set()
    for t in types:
        t = (t or "").strip().upper()
        if not t:
            continue
        if t not in KNOWN_CODES:
            t = "OUTROS"
        normalized.add(t)

    return normalized or set(REPORT_CODES_ORDER)


def _parse_user_ids() -> List[int]:
    vals = request.args.getlist("user_ids")
    if not vals:
        raw = (request.args.get("user_ids") or "").strip()
        if raw:
            vals = [p.strip() for p in raw.split(",") if p.strip()]

    out: List[int] = []
    for v in vals:
        try:
            out.append(int(v))
        except Exception:
            pass

    seen = set()
    uniq: List[int] = []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def _parse_scope() -> str:
    scope = (request.args.get("scope") or "filtered_all").strip().lower()
    if scope not in ("selected", "filtered_all", "ativos_all", "all"):
        scope = "filtered_all"
    return scope


def _parse_output() -> str:
    out = (request.args.get("output") or "pdf").strip().lower()
    return "zip" if out == "zip" else "pdf"


def _parse_download() -> bool:
    raw = (request.args.get("download") or "1").strip().lower()
    return raw not in ("0", "false", "f", "nao", "não", "n")


# ---------------------------------------------------------------------
# Resolver usuários conforme "scope"
# ---------------------------------------------------------------------
def _users_filtered_all(q: str, status: str):
    user_q = User.query

    if hasattr(User, "ativo"):
        if status == "ativos":
            user_q = user_q.filter(User.ativo.is_(True))
        elif status == "inativos":
            user_q = user_q.filter(User.ativo.is_(False))

    if q:
        user_q = user_q.filter(User.nome.ilike(f"%{q}%"))

    return user_q.order_by(User.nome.asc())


def _resolve_users_for_batch(scope: str) -> List["User"]:
    selected_ids = _parse_user_ids()
    if selected_ids:
        return (
            User.query.filter(User.id.in_(selected_ids)).order_by(User.nome.asc()).all()
        )

    if scope == "selected":
        return []

    if scope == "ativos_all":
        if hasattr(User, "ativo"):
            return (
                User.query.filter(User.ativo.is_(True)).order_by(User.nome.asc()).all()
            )
        return User.query.order_by(User.nome.asc()).all()

    if scope == "all":
        return User.query.order_by(User.nome.asc()).all()

    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "ativos").strip().lower()
    if status not in ("ativos", "inativos", "todos"):
        status = "ativos"

    return _users_filtered_all(q, status).all()


def _effective_scope(scope: str) -> str:
    return "selected" if _parse_user_ids() else scope


# ---------------------------------------------------------------------
# Query de agendamentos deferidos + build items (template)
# ---------------------------------------------------------------------
def _fetch_agendamentos_deferidos(
    user_ids: List[int],
    dt_ini: Optional[datetime.date],
    dt_fim: Optional[datetime.date],
    selected_types: Set[str],
) -> List["Agendamento"]:
    if not user_ids:
        return []

    q = Agendamento.query.filter(Agendamento.funcionario_id.in_(user_ids)).filter(
        func.lower(Agendamento.status) == "deferido"
    )

    if dt_ini:
        q = q.filter(Agendamento.data >= dt_ini)
    if dt_fim:
        q = q.filter(Agendamento.data <= dt_fim)

    if "OUTROS" not in selected_types:
        st = [c for c in selected_types if c in KNOWN_CODES and c != "OUTROS"]
        if st:
            q = q.filter(
                or_(
                    func.upper(Agendamento.tipo_folga).in_(st),
                    func.upper(Agendamento.motivo).in_(st),
                )
            )

    q = q.order_by(Agendamento.funcionario_id.asc(), Agendamento.data.asc())
    return q.all()


def _build_report_items(
    users: List["User"],
    dt_ini: Optional[datetime.date],
    dt_fim: Optional[datetime.date],
    selected_types: Set[str],
) -> List[Dict[str, Any]]:
    user_ids = [u.id for u in users]
    ags = _fetch_agendamentos_deferidos(user_ids, dt_ini, dt_fim, selected_types)

    # raw buckets (Agendamento) -> para podermos agrupar LM por lote_id
    buckets_by_user: Dict[int, Dict[str, List["Agendamento"]]] = {
        uid: {code: [] for code in REPORT_CODES_ORDER} for uid in user_ids
    }

    for ag in ags:
        uid = getattr(ag, "funcionario_id", None)
        if uid not in buckets_by_user:
            continue

        code = _motivo_code(ag)
        if code not in selected_types:
            continue

        buckets_by_user[uid][code].append(ag)

    items: List[Dict[str, Any]] = []

    for u in users:
        # saldos atuais SEMPRE atuais
        try:
            sync_tre_user(u.id)
        except Exception:
            current_app.logger.exception(
                "Erro ao sincronizar TRE do usuário %s no relatório.", u.id
            )

        tre_total = int(getattr(u, "tre_total", 0) or 0)
        tre_usuf = int(getattr(u, "tre_usufruidas", 0) or 0)
        tre_saldo = max(tre_total - tre_usuf, 0)

        bh_min = int(_calcular_bh_usuario(u.id, u)["saldo_disponivel_min"])
        bh_saldo_str = _format_bh_saldo(bh_min)

        dados = {
            "Servidor": _clean_str(getattr(u, "nome", None)),
            "Registro": _clean_str(getattr(u, "registro", None)),
            "Cargo": _clean_str(getattr(u, "cargo", None)),
            "E-mail": _clean_str(getattr(u, "email", None)),
            "CPF": _clean_str(getattr(u, "cpf", None)),
            "RG": _clean_str(getattr(u, "rg", None)),
            "Nascimento": _fmt_date(getattr(u, "data_nascimento", None)),
            "Órgão emissor": _clean_str(getattr(u, "orgao_emissor", None)),
            "Celular": _clean_str(getattr(u, "celular", None)),
            "Emissão do RG": _fmt_date(getattr(u, "data_emissao_rg", None)),
            "Graduação": _clean_str(getattr(u, "graduacao", None)),
        }

        user_buckets = buckets_by_user.get(u.id) or {
            code: [] for code in REPORT_CODES_ORDER
        }

        groups = []
        for code in REPORT_CODES_ORDER:
            if code not in selected_types:
                continue

            ag_list = user_buckets.get(code, []) or []

            lm_total_days = 0  # ✅ usado no resumo quando code == LM

            if code == "LM":
                lm_rows, lm_count, lm_total_days = _aggregate_lm_rows(
                    ag_list, dt_ini, dt_fim
                )
                rows = lm_rows
                count = lm_count
                extra = f"TOTAL DIAS LM: {lm_total_days}" if lm_total_days > 0 else ""
            else:
                ag_list_sorted = sorted(
                    ag_list,
                    key=lambda x: getattr(x, "data", datetime.date.min)
                    or datetime.date.min,
                )
                rows = [
                    {
                        "date": _fmt_date(getattr(ag, "data", None)),
                        "category": CODE_LABEL.get(code, "Outros"),
                        "details": _detalhes_ag(ag, code),
                    }
                    for ag in ag_list_sorted
                ]
                count = len(rows)

                extra = ""
                if code == "BH":
                    extra = f"SALDO ATUAL BH: {bh_saldo_str}"
                elif code == "TRE":
                    extra = f"SALDO DISPONÍVEL TRE: {tre_saldo}"

            must_show_due_to_balance = code in ("BH", "TRE")
            if count == 0 and not must_show_due_to_balance:
                continue

            groups.append(
                {
                    "code": code,
                    "title": (CODE_LABEL.get(code, "Outros") or "Outros").upper(),
                    "tag": CODE_TAG.get(code, "out"),
                    "count": int(count or 0),  # ✅ para o histórico (linhas/períodos)
                    "lm_total_days": int(lm_total_days),  # ✅ para o resumo (dias)
                    "extra": extra,
                    "rows": rows,
                }
            )

        # ==========================================================
        # ✅ CORREÇÃO PEDIDA:
        # No RESUMO, LM deve contabilizar DIAS (lm_total_days), não "count" de períodos.
        # ==========================================================
        summary_rows = []
        total_qtd = 0
        for g in groups:
            code = g.get("code")

            if code == "LM":
                lm_days = int(g.get("lm_total_days") or 0)
                summary_rows.append({"tipo": "Licenças Médicas (dias)", "qtd": lm_days})
                total_qtd += lm_days
            else:
                qtd = int(g.get("count") or 0)
                summary_rows.append(
                    {"tipo": CODE_LABEL.get(code, "Outros"), "qtd": qtd}
                )
                total_qtd += qtd

        items.append(
            {
                "user": u,
                "dados": dados,
                "summary_rows": summary_rows,
                "total_qtd": total_qtd,
                "groups": groups,
            }
        )

    return items


# ---------------------------------------------------------------------
# Render + send (PDF/ZIP)
# ---------------------------------------------------------------------
def _render_pdf_from_template(template_name: str, **ctx) -> bytes:
    html_str = render_template(template_name, **ctx)
    pdf_bytes = HTML(string=html_str, base_url=current_app.root_path).write_pdf()
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF"):
        preview = pdf_bytes[:300] if pdf_bytes else b""
        current_app.logger.error(
            "Relatório: retorno não-PDF. Primeiros bytes: %r", preview
        )
        raise RuntimeError("WeasyPrint não retornou um PDF válido.")
    return pdf_bytes


def _send_bytes(payload: bytes, filename: str, mimetype: str, download: bool):
    bio = io.BytesIO(payload)
    bio.seek(0)

    resp = send_file(
        bio,
        mimetype=mimetype,
        as_attachment=download,
        download_name=filename,
        max_age=0,
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    resp.headers["Content-Length"] = str(len(payload))
    return resp


def _build_zip_of_individual_pdfs(
    users: List["User"],
    dt_ini: Optional[datetime.date],
    dt_fim: Optional[datetime.date],
    selected_types: Set[str],
    logo_uri: Optional[str],
    emitted_at: str,
    template_name: str,
    period_label: str,
    audit: Dict[str, Any],
    scope_label: str,
    generated_by: str,
) -> bytes:
    """
    ✅ OTIMIZAÇÃO: reduz gargalo de CPU do ZIP
      - compresslevel baixo (default=1) quando DEFLATED
      - ou sem compressão (STORED) via env REPORT_ZIP_COMPRESSION=stored
    """
    zbio = io.BytesIO()
    sorted_types = sorted(list(selected_types))

    zip_kwargs = dict(
        mode="w",
        compression=ZIP_COMPRESSION,
        allowZip64=True,
    )
    if ZIP_COMPRESSION == zipfile.ZIP_DEFLATED:
        zip_kwargs["compresslevel"] = max(0, min(int(ZIP_COMPRESSLEVEL), 9))

    with zipfile.ZipFile(zbio, **zip_kwargs) as zf:
        for u in users:
            items = _build_report_items([u], dt_ini, dt_fim, selected_types)

            pdf_bytes = _render_pdf_from_template(
                template_name,
                items=items,
                logo_uri=logo_uri,
                emitted_at=emitted_at,
                dt_ini=dt_ini,
                dt_fim=dt_fim,
                selected_types=sorted_types,
                period_label=period_label,
                audit=audit,
                scope_label=scope_label,
                generated_by=generated_by,
            )

            safe_nome = _safe_filename(_clean_str(getattr(u, "nome", "")))
            safe_reg = _safe_filename(_clean_str(getattr(u, "registro", "")))
            pdf_name = f"prontuario_{safe_nome}_{safe_reg}.pdf"
            zf.writestr(pdf_name, pdf_bytes)

    zbio.seek(0)
    return zbio.getvalue()


# ---------------------------------------------------------------------
# ENDPOINT AUXILIAR (modal): contagem de usuários por escopo
# ---------------------------------------------------------------------
@app.route("/user_info_report_count")
@login_required
def user_info_report_count():
    if not _is_admin():
        return jsonify(success=False, error="Acesso negado."), 403

    scope = _parse_scope()
    eff_scope = _effective_scope(scope)

    if eff_scope == "selected":
        ids = _parse_user_ids()
        return jsonify(success=True, scope="selected", total=len(ids))

    if eff_scope == "ativos_all":
        if hasattr(User, "ativo"):
            total = User.query.filter(User.ativo.is_(True)).count()
        else:
            total = User.query.count()
        return jsonify(success=True, scope="ativos_all", total=int(total))

    if eff_scope == "all":
        total = User.query.count()
        return jsonify(success=True, scope="all", total=int(total))

    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "ativos").strip().lower()
    if status not in ("ativos", "inativos", "todos"):
        status = "ativos"

    total = _users_filtered_all(q, status).count()
    return jsonify(success=True, scope="filtered_all", total=int(total))


# ---------------------------------------------------------------------
# ✅ endpoint leve para “estimativa” no modal (registros por tipo)
# ---------------------------------------------------------------------
@app.route("/user_info_report_stats")
@login_required
def user_info_report_stats():
    if not _is_admin():
        return jsonify(success=False, error="Acesso negado."), 403

    scope = _parse_scope()
    eff_scope = _effective_scope(scope)

    dt_ini = _parse_date_arg("dt_ini")
    dt_fim = _parse_date_arg("dt_fim")

    if (request.args.get("dt_ini") and dt_ini is None) or (
        request.args.get("dt_fim") and dt_fim is None
    ):
        return jsonify(success=False, error="Período inválido. Use AAAA-MM-DD."), 400
    if dt_ini and dt_fim and dt_ini > dt_fim:
        return (
            jsonify(
                success=False,
                error="Período inválido: data inicial maior que data final.",
            ),
            400,
        )

    selected_types = _parse_types()
    selected_ids = _parse_user_ids()

    if eff_scope == "selected" and not selected_ids:
        return (
            jsonify(
                success=False, error="Nenhum usuário selecionado (scope=selected)."
            ),
            400,
        )

    users = _resolve_users_for_batch(eff_scope)
    if not users:
        return (
            jsonify(
                success=False,
                error="Nenhum usuário encontrado para o escopo informado.",
            ),
            404,
        )

    user_ids = [u.id for u in users]

    tipo_clean = func.nullif(func.trim(Agendamento.tipo_folga), "")
    mot_clean = func.nullif(func.trim(Agendamento.motivo), "")
    raw_code = func.upper(func.coalesce(tipo_clean, mot_clean, "OUTROS"))

    code_expr = case(
        (raw_code.in_(list(KNOWN_CODES)), raw_code),
        else_="OUTROS",
    ).label("code")

    q = (
        db.session.query(code_expr, func.count(Agendamento.id).label("qtd"))
        .filter(Agendamento.funcionario_id.in_(user_ids))
        .filter(func.lower(Agendamento.status) == "deferido")
    )

    if dt_ini:
        q = q.filter(Agendamento.data >= dt_ini)
    if dt_fim:
        q = q.filter(Agendamento.data <= dt_fim)

    if selected_types and selected_types != set(REPORT_CODES_ORDER):
        q = q.filter(code_expr.in_(list(selected_types)))

    rows = q.group_by(code_expr).all()

    counts: Dict[str, int] = {c: 0 for c in REPORT_CODES_ORDER}
    total_reg = 0
    for code, qtd in rows:
        c = (code or "OUTROS").upper()
        if c not in counts:
            c = "OUTROS"
        v = int(qtd or 0)
        counts[c] = v
        total_reg += v

    return (
        jsonify(
            success=True,
            scope=eff_scope,
            users_total=len(users),
            records_total=int(total_reg),
            counts_by_type=counts,
            dt_ini=(dt_ini.isoformat() if dt_ini else None),
            dt_fim=(dt_fim.isoformat() if dt_fim else None),
            selected_types=sorted(list(selected_types)),
        ),
        200,
    )


# ---------------------------------------------------------------------
# ROTAS: lote + individual
# ---------------------------------------------------------------------
@app.route("/user_info_report")
@login_required
def user_info_report():
    if not _is_admin():
        return _fail(
            "Acesso negado. Esta página é exclusiva para administradores.",
            "danger",
            403,
        )

    download = _parse_download()
    scope = _parse_scope()
    eff_scope = _effective_scope(scope)
    output = _parse_output()

    dt_ini = _parse_date_arg("dt_ini")
    dt_fim = _parse_date_arg("dt_fim")

    if (request.args.get("dt_ini") and dt_ini is None) or (
        request.args.get("dt_fim") and dt_fim is None
    ):
        return _fail("Período inválido. Use o formato AAAA-MM-DD.", "danger", 400)

    if dt_ini and dt_fim and dt_ini > dt_fim:
        return _fail(
            "Período inválido: data inicial maior que data final.", "danger", 400
        )

    selected_types = _parse_types()
    selected_ids = _parse_user_ids()

    if eff_scope == "selected" and not selected_ids:
        return _fail("Nenhum usuário selecionado para o relatório.", "warning", 400)

    users = _resolve_users_for_batch(eff_scope)
    if not users:
        return _fail(
            "Nenhum usuário encontrado para gerar o relatório.", "warning", 404
        )

    logo_uri = _get_logo_uri()
    emitted_at = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
    period_label = _period_label(dt_ini, dt_fim)

    template_name = "relatorio_servidores.html"

    generated_by = _clean_str(getattr(current_user, "nome", None))
    scope_label = _scope_label(eff_scope)

    audit = {
        "generated_by": generated_by,
        "generated_by_id": getattr(current_user, "id", None),
        "scope": eff_scope,
        "scope_label": scope_label,
        "scope_status": (
            (request.args.get("status") or "").strip().lower()
            if eff_scope == "filtered_all"
            else ""
        ),
        "scope_q": (
            (request.args.get("q") or "").strip() if eff_scope == "filtered_all" else ""
        ),
        "types": sorted(list(selected_types)),
        "output": output,
        "download": bool(download),
        "zip_compression": (
            "stored" if ZIP_COMPRESSION == zipfile.ZIP_STORED else "deflated"
        ),
        "zip_level": (
            None if ZIP_COMPRESSION == zipfile.ZIP_STORED else int(ZIP_COMPRESSLEVEL)
        ),
    }

    current_app.logger.info(
        "RELATORIO: scope=%s output=%s download=%s dt_ini=%s dt_fim=%s types=%s users=%s zip=%s level=%s",
        eff_scope,
        output,
        download,
        dt_ini.isoformat() if dt_ini else None,
        dt_fim.isoformat() if dt_fim else None,
        ",".join(sorted(list(selected_types))),
        len(users),
        audit.get("zip_compression"),
        audit.get("zip_level"),
    )

    try:
        if output == "zip":
            zip_bytes = _build_zip_of_individual_pdfs(
                users=users,
                dt_ini=dt_ini,
                dt_fim=dt_fim,
                selected_types=selected_types,
                logo_uri=logo_uri,
                emitted_at=emitted_at,
                template_name=template_name,
                period_label=period_label,
                audit=audit,
                scope_label=scope_label,
                generated_by=generated_by,
            )
            return _send_bytes(
                zip_bytes, "relatorios_prontuarios.zip", "application/zip", download
            )

        items = _build_report_items(users, dt_ini, dt_fim, selected_types)

        pdf_bytes = _render_pdf_from_template(
            template_name,
            items=items,
            logo_uri=logo_uri,
            emitted_at=emitted_at,
            dt_ini=dt_ini,
            dt_fim=dt_fim,
            selected_types=sorted(list(selected_types)),
            period_label=period_label,
            audit=audit,
            scope_label=scope_label,
            generated_by=generated_by,
        )
        return _send_bytes(
            pdf_bytes, "relatorio_servidores.pdf", "application/pdf", download
        )

    except Exception:
        current_app.logger.exception("Erro ao gerar relatório (WeasyPrint) — lote.")
        return _fail(
            "Falha ao gerar o relatório. Verifique logs/dependências do WeasyPrint.",
            "danger",
            500,
        )


@app.route("/user_info_report/<int:user_id>")
@login_required
def user_info_report_single(user_id: int):
    if not _is_admin():
        return _fail(
            "Acesso negado. Esta página é exclusiva para administradores.",
            "danger",
            403,
        )

    download = _parse_download()

    dt_ini = _parse_date_arg("dt_ini")
    dt_fim = _parse_date_arg("dt_fim")

    if (request.args.get("dt_ini") and dt_ini is None) or (
        request.args.get("dt_fim") and dt_fim is None
    ):
        return _fail("Período inválido. Use o formato AAAA-MM-DD.", "danger", 400)

    if dt_ini and dt_fim and dt_ini > dt_fim:
        return _fail(
            "Período inválido: data inicial maior que data final.", "danger", 400
        )

    selected_types = _parse_types()

    u = User.query.get(user_id)
    if not u:
        return _fail("Usuário não encontrado.", "danger", 404)

    logo_uri = _get_logo_uri()
    emitted_at = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
    period_label = _period_label(dt_ini, dt_fim)

    safe_nome = _safe_filename(_clean_str(getattr(u, "nome", "")))
    safe_reg = _safe_filename(_clean_str(getattr(u, "registro", "")))
    filename = f"prontuario_{safe_nome}_{safe_reg}.pdf"

    generated_by = _clean_str(getattr(current_user, "nome", None))
    scope_label = _scope_label("single")

    audit = {
        "generated_by": generated_by,
        "generated_by_id": getattr(current_user, "id", None),
        "scope": "single",
        "scope_label": scope_label,
        "types": sorted(list(selected_types)),
        "output": "pdf",
        "download": bool(download),
    }

    try:
        items = _build_report_items([u], dt_ini, dt_fim, selected_types)

        pdf_bytes = _render_pdf_from_template(
            "relatorio_servidores.html",
            items=items,
            logo_uri=logo_uri,
            emitted_at=emitted_at,
            dt_ini=dt_ini,
            dt_fim=dt_fim,
            selected_types=sorted(list(selected_types)),
            period_label=period_label,
            audit=audit,
            scope_label=scope_label,
            generated_by=generated_by,
        )
        return _send_bytes(pdf_bytes, filename, "application/pdf", download)

    except Exception:
        current_app.logger.exception(
            "Erro ao gerar relatório (WeasyPrint) — individual."
        )
        return _fail(
            "Falha ao gerar o prontuário. Verifique logs/dependências do WeasyPrint.",
            "danger",
            500,
        )


# ===========================================
# EVENTOS (ADMIN) - CRUD COMPLETO
# Rotas:
#   GET   /admin/eventos                 -> lista (com filtro)
#   GET   /admin/eventos/<id>            -> detalhes (visualizar) [opcional]
#   POST  /admin/eventos/criar           -> criar
#   POST  /admin/eventos/<id>/editar     -> editar
#   POST  /admin/eventos/<id>/excluir    -> excluir (soft delete: ativo=False)
#
# PLUS (OPÇÃO B):
#   Helpers para notificar no /index:
#     - _get_eventos_nao_vistos(user_id, limit)
#     - _marcar_eventos_como_vistos(user_id, evento_ids)
# ===========================================

import datetime as dt
from functools import wraps

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, text

# Defina a cor padrão fixa aqui (backend não permite edição via form)
EVENTO_COR_PADRAO = "#1d4ed8"


# ======================================================
# HELPERS (NÃO conflita com seu _parse_date do BH)
# ======================================================
def _parse_date_evento(s: str):
    """Aceita 'YYYY-MM-DD' (input type=date). Retorna datetime.date ou None."""
    if not s:
        return None
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def _parse_time_evento(s: str):
    """Aceita 'HH:MM' (input type=time). Retorna datetime.time ou None."""
    if not s:
        return None
    try:
        return dt.datetime.strptime(s, "%H:%M").time()
    except Exception:
        return None


def admin_required(view_func):
    """Garante que apenas tipo == 'administrador' acesse."""

    @wraps(view_func)
    def _wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return redirect(url_for("login"))
        if getattr(current_user, "tipo", None) != "administrador":
            abort(403)
        return view_func(*args, **kwargs)

    return _wrapped


def _validar_datas_e_horas(data_evento, data_inicio, data_fim, hora_inicio, hora_fim):
    """
    Regras:
      - precisa existir ao menos 1 data (data_evento ou início/fim)
      - se inicio e fim existirem: fim >= inicio
      - se hora_inicio e hora_fim existirem: fim >= inicio
    Retorna (ok: bool, msg: str|None)
    """
    if not data_evento and not data_inicio and not data_fim:
        return False, "Informe a data do evento (ou ao menos início/fim)."

    if data_inicio and data_fim and data_fim < data_inicio:
        return (
            False,
            "Período inválido: a data fim não pode ser menor que a data início.",
        )

    if hora_inicio and hora_fim and hora_fim < hora_inicio:
        return (
            False,
            "Horário inválido: a hora fim não pode ser menor que a hora início.",
        )

    return True, None


def _normalizar_data_evento(data_evento, data_inicio, data_fim):
    """
    data_evento é obrigatória no model.
    Conveniência: se não vier, usa data_inicio ou data_fim.
    """
    return data_evento or data_inicio or data_fim


# ======================================================
# OPÇÃO B (evento_visto): Helpers para notificação no index
# ======================================================
def _get_eventos_nao_vistos(user_id: int, limit: int = 5):
    """
    Retorna uma lista (mappings) de eventos ATIVOS e RELEVANTES (não encerrados)
    que ainda não foram vistos pelo usuário (sem registro em evento_visto).
    Não exige Model SQLAlchemy de evento_visto (usa SQL direto).
    """
    sql = text("""
        SELECT
            e.id,
            e.nome,
            e.descricao,
            e.data_evento,
            e.data_inicio,
            e.data_fim,
            e.hora_inicio,
            e.hora_fim,
            e.cor
        FROM evento e
        WHERE e.ativo = TRUE
          AND COALESCE(e.data_fim, e.data_inicio, e.data_evento) >= CURRENT_DATE
          AND NOT EXISTS (
              SELECT 1
              FROM evento_visto v
              WHERE v.user_id = :uid
                AND v.evento_id = e.id
          )
        ORDER BY e.criado_em DESC, e.data_evento DESC
        LIMIT :lim
    """)
    return db.session.execute(sql, {"uid": user_id, "lim": limit}).mappings().all()


def _marcar_eventos_como_vistos(user_id: int, evento_ids):
    """
    Marca como visto (insere em evento_visto), com ON CONFLICT para não duplicar.
    """
    if not evento_ids:
        return

    sql = text("""
        INSERT INTO evento_visto (user_id, evento_id, visto_em)
        VALUES (:uid, :eid, timezone('utc', now()))
        ON CONFLICT (user_id, evento_id) DO NOTHING
    """)
    for eid in evento_ids:
        db.session.execute(sql, {"uid": user_id, "eid": int(eid)})

    db.session.commit()


# ===========================================
# LISTA (com busca e opção de incluir inativos)
# ===========================================
@app.route("/admin/eventos", methods=["GET"])
@login_required
@admin_required
def admin_eventos():
    q = (request.args.get("q") or "").strip()
    incluir_inativos = request.args.get("incluir_inativos") == "1"

    query = Evento.query

    if not incluir_inativos:
        query = query.filter(Evento.ativo.is_(True))

    if q:
        q_like = f"%{q}%"
        # evita NULL quebrando o filtro com COALESCE
        query = query.filter(
            (Evento.nome.ilike(q_like))
            | (func.coalesce(Evento.descricao, "").ilike(q_like))
        )

    eventos = query.order_by(
        Evento.ativo.desc(),
        Evento.data_inicio.asc().nullslast(),
        Evento.data_evento.asc(),
        Evento.hora_inicio.asc().nullslast(),
        Evento.nome.asc(),
    ).all()

    return render_template(
        "admin_eventos.html", eventos=eventos, q=q, incluir_inativos=incluir_inativos
    )


# ===========================================
# VISUALIZAR (detalhe) - opcional
# ===========================================
@app.route("/admin/eventos/<int:evento_id>", methods=["GET"])
@login_required
@admin_required
def admin_eventos_ver(evento_id):
    ev = Evento.query.get_or_404(evento_id)
    return render_template("admin_eventos_ver.html", ev=ev)


# ===========================================
# CRIAR
# ===========================================
@app.route("/admin/eventos/criar", methods=["POST"])
@login_required
@admin_required
def admin_eventos_criar():
    nome = (request.form.get("nome") or "").strip()
    descricao = (request.form.get("descricao") or "").strip() or None

    # COR FIXA (não editável): ignora qualquer input do form
    cor = EVENTO_COR_PADRAO

    data_evento = _parse_date_evento(request.form.get("data_evento", ""))
    data_inicio = _parse_date_evento(request.form.get("data_inicio", ""))
    data_fim = _parse_date_evento(request.form.get("data_fim", ""))

    hora_inicio = _parse_time_evento(request.form.get("hora_inicio", ""))
    hora_fim = _parse_time_evento(request.form.get("hora_fim", ""))

    ativo = request.form.get("ativo") == "1"

    if not nome:
        flash("Informe o nome do evento.", "danger")
        return redirect(url_for("admin_eventos"))

    data_evento = _normalizar_data_evento(data_evento, data_inicio, data_fim)

    ok, msg = _validar_datas_e_horas(
        data_evento, data_inicio, data_fim, hora_inicio, hora_fim
    )
    if not ok:
        flash(msg, "danger")
        return redirect(url_for("admin_eventos"))

    ev = Evento(
        nome=nome,
        descricao=descricao,
        cor=cor,
        data_evento=data_evento,
        data_inicio=data_inicio,
        data_fim=data_fim,
        hora_inicio=hora_inicio,
        hora_fim=hora_fim,
        criado_por_id=current_user.id,
        ativo=bool(ativo),
    )

    db.session.add(ev)
    db.session.commit()

    flash("Evento criado com sucesso.", "success")
    return redirect(url_for("admin_eventos"))


# ===========================================
# EDITAR
# ===========================================
@app.route("/admin/eventos/<int:evento_id>/editar", methods=["POST"])
@login_required
@admin_required
def admin_eventos_editar(evento_id):
    ev = Evento.query.get_or_404(evento_id)

    nome = (request.form.get("nome") or "").strip()
    descricao = (request.form.get("descricao") or "").strip() or None

    # COR FIXA (não editável):
    # - Não altera a cor do evento aqui (mantém o valor já gravado).
    # - Se você quiser forçar sempre a padrão, descomente a linha abaixo.
    # ev.cor = EVENTO_COR_PADRAO

    data_evento = _parse_date_evento(request.form.get("data_evento", ""))
    data_inicio = _parse_date_evento(request.form.get("data_inicio", ""))
    data_fim = _parse_date_evento(request.form.get("data_fim", ""))

    hora_inicio = _parse_time_evento(request.form.get("hora_inicio", ""))
    hora_fim = _parse_time_evento(request.form.get("hora_fim", ""))

    ativo = request.form.get("ativo") == "1"

    if not nome:
        flash("Informe o nome do evento.", "danger")
        return redirect(url_for("admin_eventos"))

    data_evento = _normalizar_data_evento(data_evento, data_inicio, data_fim)

    ok, msg = _validar_datas_e_horas(
        data_evento, data_inicio, data_fim, hora_inicio, hora_fim
    )
    if not ok:
        flash(msg, "danger")
        return redirect(url_for("admin_eventos"))

    ev.nome = nome
    ev.descricao = descricao
    ev.data_evento = data_evento
    ev.data_inicio = data_inicio
    ev.data_fim = data_fim
    ev.hora_inicio = hora_inicio
    ev.hora_fim = hora_fim
    ev.ativo = bool(ativo)

    db.session.commit()

    flash("Evento atualizado com sucesso.", "success")
    return redirect(url_for("admin_eventos"))


# ===========================================
# EXCLUIR (SOFT DELETE)
# ===========================================
@app.route("/admin/eventos/<int:evento_id>/excluir", methods=["POST"])
@login_required
@admin_required
def admin_eventos_excluir(evento_id):
    ev = Evento.query.get_or_404(evento_id)

    ev.ativo = False
    db.session.commit()

    flash("Evento excluído (inativado).", "success")
    return redirect(url_for("admin_eventos"))


# --- HUB TRE ---
@app.route("/tre", methods=["GET"], strict_slashes=False)
@login_required
def tre_menu():
    return render_template("tre_menu.html")


# ===========================================
# LOGIN MANAGER
# ===========================================
@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# ===========================================
# PATCH NOTES CONFIGS
# ===========================================

from functools import wraps

from flask import abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

# Este trecho assume que você já tem:
# - app (Flask)
# - db (SQLAlchemy)
# - models ReleaseNote e ReleaseNoteRead


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)

        tipo = (getattr(current_user, "tipo", "") or "").strip().lower()
        status = (getattr(current_user, "status", "") or "").strip().lower()
        ativo_val = getattr(current_user, "ativo", True)

        # Se ativo vier NULL por algum motivo, tratamos como True para não bloquear admin antigo.
        ativo = True if ativo_val is None else bool(ativo_val)

        if tipo != "administrador" or status != "aprovado" or not ativo:
            abort(403)

        return fn(*args, **kwargs)

    return wrapper


def _unread_release_query_for_user(user_id: int):
    # EXISTS: existe leitura para (user_id, release_id=ReleaseNote.id)?
    read_exists = (
        db.session.query(ReleaseNoteRead.id)
        .filter(
            ReleaseNoteRead.user_id == user_id,
            ReleaseNoteRead.release_id == ReleaseNote.id,
        )
        .exists()
    )

    # Notes publicadas e NÃO lidas
    q = (
        ReleaseNote.query.filter(ReleaseNote.is_published.is_(True))
        .filter(~read_exists)
        .order_by(ReleaseNote.created_at.desc())
    )
    return q


@app.route("/admin/patch-notes/unread", methods=["GET"])
@login_required
@admin_required
def admin_patch_notes_unread():
    q = _unread_release_query_for_user(current_user.id)
    latest = q.first()
    count = q.count()

    if not latest:
        return jsonify({"success": True, "count": 0, "latest": None})

    return jsonify(
        {
            "success": True,
            "count": count,
            "latest": {
                "id": latest.id,
                "version": latest.version,
                "title": latest.title,
                "body": latest.body,
                "severity": latest.severity,
                "created_at": (
                    latest.created_at.isoformat() if latest.created_at else None
                ),
            },
        }
    )


@app.route("/admin/patch-notes/<int:release_id>/read", methods=["POST"])
@login_required
@admin_required
def admin_patch_notes_mark_read(release_id):
    # idempotente: se já existe, não cria de novo
    exists = ReleaseNoteRead.query.filter_by(
        user_id=current_user.id, release_id=release_id
    ).first()

    if not exists:
        db.session.add(ReleaseNoteRead(user_id=current_user.id, release_id=release_id))
        db.session.commit()

    return jsonify({"success": True})


@app.route("/admin/patch-notes/read-all", methods=["POST"])
@login_required
@admin_required
def admin_patch_notes_mark_all_read():
    q = _unread_release_query_for_user(current_user.id).all()
    if q:
        for r in q:
            db.session.add(ReleaseNoteRead(user_id=current_user.id, release_id=r.id))
        db.session.commit()
    return jsonify({"success": True})


# Página de admin para criar/publicar
@app.route("/admin/patch-notes", methods=["GET", "POST"])
@login_required
@admin_required
def admin_patch_notes_page():
    if request.method == "POST":
        version = (request.form.get("version") or "").strip()
        title = (request.form.get("title") or "").strip()
        body = (request.form.get("body") or "").strip()
        severity = (request.form.get("severity") or "info").strip()
        is_published = True if request.form.get("is_published") == "on" else False

        if not version or not title or not body:
            flash("Preencha versão, título e descrição.", "warning")
            return redirect(url_for("admin_patch_notes_page"))

        if severity not in ("info", "improvement", "fix", "breaking"):
            severity = "info"

        note = ReleaseNote(
            version=version,
            title=title,
            body=body,
            severity=severity,
            is_published=is_published,
            created_by_id=current_user.id,
        )
        db.session.add(note)
        db.session.commit()

        flash("Patch note criado com sucesso.", "success")
        return redirect(url_for("admin_patch_notes_page"))

    notes = ReleaseNote.query.order_by(ReleaseNote.created_at.desc()).limit(50).all()

    # ✅ Template singular, como você pediu:
    return render_template("admin_patch_note.html", notes=notes)


@app.route("/admin/patch-notes/<int:release_id>/toggle", methods=["POST"])
@login_required
@admin_required
def admin_patch_notes_toggle_publish(release_id):
    note = ReleaseNote.query.get_or_404(release_id)
    note.is_published = not bool(note.is_published)
    db.session.commit()
    flash("Publicação atualizada.", "success")
    return redirect(url_for("admin_patch_notes_page"))


@app.route("/admin/patch-notes/<int:release_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_patch_notes_delete(release_id):
    note = ReleaseNote.query.get_or_404(release_id)
    db.session.delete(note)
    db.session.commit()
    flash("Patch note removido.", "success")
    return redirect(url_for("admin_patch_notes_page"))


@app.get("/healthz")
def healthz():
    return "ok", 200


import os
from pathlib import Path

from flask import jsonify
from flask_login import current_user, login_required


@app.get("/__debug/uploads")
@login_required
def debug_uploads():
    if getattr(current_user, "tipo", None) != "administrador":
        return jsonify(ok=False, error="Acesso negado"), 403

    base = Path(current_app.config.get("UPLOAD_FOLDER", "uploads"))
    if not base.is_absolute():
        base = Path(current_app.root_path) / base
    base = base.resolve()

    tre_dir = (base / "tre").resolve()
    proto_dir = (base / "protocolos" / "agendamentos").resolve()

    def list_files(p: Path, limit=50):
        if not p.exists():
            return []
        out = []
        for f in sorted(p.glob("*"))[:limit]:
            if f.is_file():
                out.append(
                    {
                        "name": f.name,
                        "bytes": f.stat().st_size,
                        "mtime": int(f.stat().st_mtime),
                        "path": str(f),
                    }
                )
        return out

    return jsonify(
        ok=True,
        upload_folder=str(base),
        is_render_disk=str(base).startswith("/var/data"),
        tre_dir=str(tre_dir),
        tre_exists=tre_dir.exists(),
        protocolos_dir=str(proto_dir),
        protocolos_exists=proto_dir.exists(),
        tre_files=list_files(tre_dir),
        protocolo_files=list_files(proto_dir),
    )


# ===========================================
# ADMIN - HORÁRIOS DE TRABALHO
# ===========================================
import datetime

from sqlalchemy import asc, desc


def _parse_date_iso(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_time_hh_mm(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return datetime.datetime.strptime(raw, "%H:%M").time()
    except ValueError:
        return None


def _dia_semana_label(dia):
    mapa = {
        0: "Segunda-feira",
        1: "Terça-feira",
        2: "Quarta-feira",
        3: "Quinta-feira",
        4: "Sexta-feira",
        5: "Sábado",
        6: "Domingo",
    }
    return mapa.get(dia, f"Dia {dia}")


@app.route("/admin/horarios_trabalho", methods=["GET", "POST"])
@login_required
@admin_required
def admin_horarios_trabalho():
    usuarios = User.query.filter_by(ativo=True).order_by(asc(User.nome)).all()

    dias_semana = [
        (0, "Segunda-feira"),
        (1, "Terça-feira"),
        (2, "Quarta-feira"),
        (3, "Quinta-feira"),
        (4, "Sexta-feira"),
        (5, "Sábado"),
        (6, "Domingo"),
    ]

    user_id_raw = request.values.get("user_id")
    usuario_selecionado = None

    if user_id_raw:
        try:
            usuario_selecionado = User.query.filter_by(id=int(user_id_raw)).first()
        except (TypeError, ValueError):
            usuario_selecionado = None

    if request.method == "POST":
        acao = (request.form.get("acao") or "salvar").strip().lower()

        # -----------------------------------
        # DESATIVAR UM HORÁRIO ESPECÍFICO
        # -----------------------------------
        if acao == "desativar":
            horario_id = request.form.get("horario_id")

            try:
                horario_id = int(horario_id)
            except (TypeError, ValueError):
                flash("Horário inválido.", "danger")
                return redirect(url_for("admin_horarios_trabalho", user_id=user_id_raw))

            horario = UserHorarioTrabalho.query.get(horario_id)
            if not horario:
                flash("Horário não encontrado.", "danger")
                return redirect(url_for("admin_horarios_trabalho", user_id=user_id_raw))

            try:
                horario.ativo = False
                if horario.vigencia_fim is None:
                    horario.vigencia_fim = datetime.date.today()
                db.session.commit()
                flash("Horário desativado com sucesso.", "success")
            except Exception as e:
                db.session.rollback()
                flash(f"Erro ao desativar horário: {str(e)}", "danger")

            return redirect(url_for("admin_horarios_trabalho", user_id=horario.user_id))

        # -----------------------------------
        # SALVAR NOVOS HORÁRIOS
        # -----------------------------------
        try:
            user_id = int(request.form.get("user_id") or 0)
        except (TypeError, ValueError):
            user_id = 0

        usuario = User.query.filter_by(id=user_id).first()
        if not usuario:
            flash("Selecione um servidor válido.", "danger")
            return render_template(
                "admin_horarios_trabalho.html",
                usuarios=usuarios,
                usuario_selecionado=None,
                horarios_existentes=[],
                horarios_atuais=[],
                horarios_por_dia={},
                dias_semana=dias_semana,
            )

        vigencia_inicio = _parse_date_iso(request.form.get("vigencia_inicio"))
        vigencia_fim = _parse_date_iso(request.form.get("vigencia_fim"))

        if not vigencia_inicio:
            flash("Informe uma vigência inicial válida.", "danger")
            return redirect(url_for("admin_horarios_trabalho", user_id=usuario.id))

        if vigencia_fim and vigencia_fim < vigencia_inicio:
            flash(
                "A vigência final não pode ser menor que a vigência inicial.", "danger"
            )
            return redirect(url_for("admin_horarios_trabalho", user_id=usuario.id))

        substituir_ativos = (request.form.get("substituir_ativos") or "").strip() in (
            "1",
            "true",
            "on",
            "sim",
        )
        observacao_geral = (request.form.get("observacao_geral") or "").strip() or None

        dias_raw = request.form.getlist("dia_semana[]")
        horas_inicio_raw = request.form.getlist("hora_inicio[]")
        horas_fim_raw = request.form.getlist("hora_fim[]")
        observacoes_raw = request.form.getlist("observacao[]")

        if not (len(dias_raw) == len(horas_inicio_raw) == len(horas_fim_raw)):
            flash(
                "Os dados enviados da grade de horários estão inconsistentes.", "danger"
            )
            return redirect(url_for("admin_horarios_trabalho", user_id=usuario.id))

        # garante mesmo tamanho para observações
        while len(observacoes_raw) < len(dias_raw):
            observacoes_raw.append("")

        novos_registros = []
        erros = []

        for i, (dia_raw, hi_raw, hf_raw, obs_raw) in enumerate(
            zip(dias_raw, horas_inicio_raw, horas_fim_raw, observacoes_raw), start=1
        ):
            dia_raw = (dia_raw or "").strip()
            hi_raw = (hi_raw or "").strip()
            hf_raw = (hf_raw or "").strip()
            obs_raw = (obs_raw or "").strip()

            # linha vazia -> ignora
            if not dia_raw and not hi_raw and not hf_raw and not obs_raw:
                continue

            try:
                dia_semana = int(dia_raw)
            except (TypeError, ValueError):
                erros.append(f"Linha {i}: dia da semana inválido.")
                continue

            if dia_semana < 0 or dia_semana > 6:
                erros.append(f"Linha {i}: dia da semana fora do intervalo permitido.")
                continue

            hora_inicio = _parse_time_hh_mm(hi_raw)
            hora_fim = _parse_time_hh_mm(hf_raw)

            if not hora_inicio or not hora_fim:
                erros.append(f"Linha {i}: informe hora inicial e final válidas.")
                continue

            if hora_fim <= hora_inicio:
                erros.append(
                    f"Linha {i}: a hora final deve ser maior que a hora inicial."
                )
                continue

            novos_registros.append(
                {
                    "dia_semana": dia_semana,
                    "hora_inicio": hora_inicio,
                    "hora_fim": hora_fim,
                    "observacao": obs_raw or observacao_geral,
                }
            )

        if erros:
            for erro in erros:
                flash(erro, "danger")
            return redirect(url_for("admin_horarios_trabalho", user_id=usuario.id))

        if not novos_registros:
            flash("Adicione ao menos um horário válido para salvar.", "warning")
            return redirect(url_for("admin_horarios_trabalho", user_id=usuario.id))

        # -----------------------------------
        # valida sobreposição dentro do lote enviado
        # -----------------------------------
        agrupados = defaultdict(list)
        for item in novos_registros:
            agrupados[item["dia_semana"]].append(item)

        for dia, lista in agrupados.items():
            lista_ordenada = sorted(lista, key=lambda x: x["hora_inicio"])
            for idx in range(len(lista_ordenada) - 1):
                atual = lista_ordenada[idx]
                prox = lista_ordenada[idx + 1]
                if prox["hora_inicio"] < atual["hora_fim"]:
                    flash(
                        f"Há sobreposição de horários em {_dia_semana_label(dia)} "
                        f"({atual['hora_inicio'].strftime('%H:%M')}-{atual['hora_fim'].strftime('%H:%M')} "
                        f"com {prox['hora_inicio'].strftime('%H:%M')}-{prox['hora_fim'].strftime('%H:%M')}).",
                        "danger",
                    )
                    return redirect(
                        url_for("admin_horarios_trabalho", user_id=usuario.id)
                    )

        try:
            # se marcar para substituir, desativa tudo que estiver ativo
            if substituir_ativos:
                horarios_ativos = UserHorarioTrabalho.query.filter_by(
                    user_id=usuario.id, ativo=True
                ).all()

                for h in horarios_ativos:
                    h.ativo = False
                    if h.vigencia_fim is None:
                        if h.vigencia_inicio and h.vigencia_inicio < vigencia_inicio:
                            h.vigencia_fim = vigencia_inicio - datetime.timedelta(
                                days=1
                            )
                        else:
                            h.vigencia_fim = h.vigencia_inicio

            objetos = []
            for item in novos_registros:
                obj = UserHorarioTrabalho(
                    user_id=usuario.id,
                    dia_semana=item["dia_semana"],
                    hora_inicio=item["hora_inicio"],
                    hora_fim=item["hora_fim"],
                    vigencia_inicio=vigencia_inicio,
                    vigencia_fim=vigencia_fim,
                    ativo=True,
                    observacao=item["observacao"],
                )
                objetos.append(obj)

            db.session.add_all(objetos)
            db.session.commit()

            flash(
                f"Horários de trabalho cadastrados com sucesso para {usuario.nome}.",
                "success",
            )
            return redirect(url_for("admin_horarios_trabalho", user_id=usuario.id))

        except Exception as e:
            db.session.rollback()
            flash(f"Erro ao salvar horários: {str(e)}", "danger")
            return redirect(url_for("admin_horarios_trabalho", user_id=usuario.id))

    # -----------------------------------
    # GET - carregar horários do usuário selecionado
    # -----------------------------------
    horarios_existentes = []
    horarios_atuais = []
    horarios_por_dia = defaultdict(list)

    if usuario_selecionado:
        horarios_existentes = (
            UserHorarioTrabalho.query.filter_by(user_id=usuario_selecionado.id)
            .order_by(
                desc(UserHorarioTrabalho.ativo),
                desc(UserHorarioTrabalho.vigencia_inicio),
                asc(UserHorarioTrabalho.dia_semana),
                asc(UserHorarioTrabalho.hora_inicio),
            )
            .all()
        )

        hoje = datetime.date.today()

        horarios_atuais = [
            h
            for h in horarios_existentes
            if h.ativo
            and h.vigencia_inicio <= hoje
            and (h.vigencia_fim is None or h.vigencia_fim >= hoje)
        ]

        for h in horarios_existentes:
            horarios_por_dia[h.dia_semana].append(h)

    return render_template(
        "admin_horarios_trabalho.html",
        usuarios=usuarios,
        usuario_selecionado=usuario_selecionado,
        horarios_existentes=horarios_existentes,
        horarios_atuais=horarios_atuais,
        horarios_por_dia=horarios_por_dia,
        dias_semana=dias_semana,
    )


# ===========================================
# MAIN
# ===========================================
if __name__ == "__main__":
    app.run(debug=True)
