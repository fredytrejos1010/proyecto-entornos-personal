from fastapi import FastAPI
from google import genai
from google.genai import types
from fastapi.middleware.cors import CORSMiddleware

from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from sqlmodel import Field, Session, SQLModel, create_engine, select
from sqlalchemy import delete, inspect, update
from datetime import datetime, timezone
from pathlib import Path

import base64
import bcrypt
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid

from dotenv import load_dotenv

# Carga .env si existe. Las variables de entorno reales tienen prioridad.
load_dotenv()


# ---------------------------------------------------------------------------
# Modelos y conexión a la base de datos
# ---------------------------------------------------------------------------

class Usuario(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    nombre_usuario: str = Field(index=True, unique=True)
    password_hash: str
    creado_en: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class TokenSesion(SQLModel, table=True):
    token: str = Field(primary_key=True)
    usuario_id: int = Field(foreign_key="usuario.id", index=True)
    creado_en: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class Mensaje(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    rol: str
    texto: str
    fecha: str
    conversacion_id: int | None = Field(default=None, foreign_key="conversacion.id")
    usuario_id: int | None = Field(default=None, foreign_key="usuario.id", index=True)
    tipo: str = Field(default="texto")  # "texto" | "imagen"
    imagen_path: str | None = Field(default=None)
    # Campo anterior. Se conserva para migrar las imágenes ya guardadas y
    # porque la columna sigue existiendo en las bases creadas antes del cambio.
    imagen_url: str | None = Field(default=None)


class Conversacion(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    nombre_conversacion: str = "Nueva Conversación"
    usuario_id: int | None = Field(default=None, foreign_key="usuario.id", index=True)


SQLITE_URL = "sqlite:///chatbot.db"


def normalizar_database_url(url: str) -> str:
    """Adapta las URLs de PostgreSQL para usar el driver psycopg 3."""
    url = url.strip()
    if "://" not in url:
        return url

    esquema, resto = url.split("://", 1)
    if esquema.lower() in {"postgres", "postgresql", "postgresql+psycopg2"}:
        return f"postgresql+psycopg://{resto}"
    return url


# En producción se usa DATABASE_URL; si no está definida, se conserva SQLite
# para desarrollo local. No se hace fallback silencioso si PostgreSQL está mal
# configurado: eso podría ocultar un error y dividir los datos en dos bases.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
database_url = normalizar_database_url(DATABASE_URL) if DATABASE_URL else SQLITE_URL
es_sqlite = database_url.startswith("sqlite")
es_postgres = database_url.startswith("postgresql+psycopg://")

if es_sqlite:
    connect_args = {"check_same_thread": False}
    engine_options: dict = {}
elif es_postgres:
    connect_args = {"connect_timeout": 10}
    engine_options = {"pool_pre_ping": True, "pool_recycle": 300}
else:
    # Otros motores compatibles con SQLAlchemy no requieren argumentos
    # específicos para este proyecto.
    connect_args = {}
    engine_options = {"pool_pre_ping": True}

engine = create_engine(database_url, connect_args=connect_args, **engine_options)

# Las imágenes se guardan como archivos y en la base solo se guarda la ruta.
IMAGENES_DIR = Path("imagenes")
IMAGENES_DIR.mkdir(exist_ok=True)

MODELO_CHAT = "gemini-3.1-flash-lite"
MODELO_IMAGEN = "gemini-3.1-flash-image"

# Formatos aceptados al subir una imagen para analizar.
TIPOS_IMAGEN = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
TAMANO_MAXIMO_IMAGEN = 10 * 1024 * 1024  # 10 MB

# Secreto para firmar los tokens. Prioridad: variable de entorno AUTH_SECRET;
# si no existe, se lee (o crea) el archivo local .auth_secret.
SECRET_FILE = Path(".auth_secret")
TOKEN_TTL = int(os.environ.get("TOKEN_TTL", 60 * 60 * 24 * 7))  # 7 días
MAX_IMAGENES_DIA = int(os.environ.get("MAX_IMAGENES_DIA", "20"))


def cargar_secreto() -> bytes:
    env = os.environ.get("AUTH_SECRET")
    if env:
        return env.encode("utf-8")

    try:
        if not SECRET_FILE.exists():
            SECRET_FILE.write_text(secrets.token_hex(32))
        contenido = SECRET_FILE.read_text().strip()
        if contenido:
            return contenido.encode("utf-8")
    except OSError:
        # Sin permiso de escritura (por ejemplo en un contenedor de solo
        # lectura): se usa un secreto temporal. En producción define AUTH_SECRET.
        pass

    return secrets.token_hex(32).encode("utf-8")


SECRET = cargar_secreto()


def normalizar_imagen_path(ruta: str | None) -> str | None:
    """Convierte una ruta o URL antigua en una ruta relativa a imagenes/."""
    if not ruta:
        return None

    candidata = ruta.replace("\\", "/").strip()
    if candidata.startswith("/imagenes/"):
        candidata = candidata.removeprefix("/imagenes/")
    elif candidata.startswith("imagenes/"):
        candidata = candidata.removeprefix("imagenes/")
    candidata = candidata.lstrip("/")

    partes = [parte for parte in candidata.split("/") if parte not in ("", ".")]
    if not partes or ".." in partes:
        return None
    return "/".join(partes)


def ruta_fisica_imagen(imagen_path: str | None) -> Path | None:
    """Devuelve la ruta en disco solo si queda dentro de imagenes/."""
    relativa = normalizar_imagen_path(imagen_path)
    if not relativa:
        return None

    base = IMAGENES_DIR.resolve()
    ruta = (base / relativa).resolve()
    if ruta != base and base not in ruta.parents:
        return None
    return ruta


# ---------------------------------------------------------------------------
# Creación de tablas, migración aditiva y sesión por petición
# ---------------------------------------------------------------------------

def create_db_and_tables():
    SQLModel.metadata.create_all(engine)


def hashear_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verificar_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def migrar_esquema():
    """Agrega columnas nuevas a las tablas existentes y reasigna datos antiguos.

    SQLModel.create_all() crea tablas nuevas, pero no agrega columnas a tablas
    que ya existen. Por eso la migración se hace con ALTER TABLE.
    """
    columnas_nuevas = {
        "conversacion": {
            "usuario_id": "INTEGER REFERENCES usuario(id)",
        },
        "mensaje": {
            "usuario_id": "INTEGER REFERENCES usuario(id)",
            "tipo": "TEXT NOT NULL DEFAULT 'texto'",
            "imagen_path": "TEXT",
            "imagen_url": "TEXT",
        },
    }

    inspector = inspect(engine)
    tablas_existentes = set(inspector.get_table_names())

    with engine.begin() as conn:
        for tabla, columnas_requeridas in columnas_nuevas.items():
            if tabla not in tablas_existentes:
                continue

            columnas = {columna["name"] for columna in inspector.get_columns(tabla)}
            for columna, definicion in columnas_requeridas.items():
                if columna not in columnas:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {tabla} ADD COLUMN {columna} {definicion}"
                    )

    with Session(engine) as session:
        # Traslada las imágenes del esquema anterior (imagen_url) al nuevo
        # (tipo + imagen_path) sin borrar los archivos ni los mensajes.
        for mensaje in session.exec(select(Mensaje)).all():
            if mensaje.imagen_path:
                mensaje.tipo = "imagen"
                session.add(mensaje)
            elif mensaje.imagen_url:
                relativa = normalizar_imagen_path(mensaje.imagen_url)
                if relativa:
                    mensaje.imagen_path = relativa
                    mensaje.tipo = "imagen"
                    session.add(mensaje)
        session.commit()

        conversaciones_huerfanas = session.exec(
            select(Conversacion).where(Conversacion.usuario_id == None)  # noqa: E711
        ).first()
        mensajes_huerfanos = session.exec(
            select(Mensaje).where(Mensaje.usuario_id == None)  # noqa: E711
        ).first()

        if not conversaciones_huerfanas and not mensajes_huerfanos:
            return

        # Los datos que ya existían no tienen dueño. Se asignan a un usuario
        # demo para no perderlos y para poder seguir probando la aplicación.
        demo = session.exec(
            select(Usuario).where(Usuario.nombre_usuario == "demo")
        ).first()
        if demo is None:
            demo = Usuario(
                nombre_usuario="demo",
                password_hash=hashear_password("demo1234"),
            )
            session.add(demo)
            session.commit()
            session.refresh(demo)

        # Primero se hereda el dueño de la conversación en sus mensajes.
        session.exec(
            update(Mensaje)
            .where(Mensaje.usuario_id == None)  # noqa: E711
            .where(Mensaje.conversacion_id != None)  # noqa: E711
            .values(
                usuario_id=select(Conversacion.usuario_id)
                .where(Conversacion.id == Mensaje.conversacion_id)
                .scalar_subquery()
            )
        )
        session.exec(
            update(Mensaje)
            .where(Mensaje.usuario_id == None)  # noqa: E711
            .values(usuario_id=demo.id)
        )
        session.exec(
            update(Conversacion)
            .where(Conversacion.usuario_id == None)  # noqa: E711
            .values(usuario_id=demo.id)
        )
        session.commit()


def get_session():
    with Session(engine) as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]


# ---------------------------------------------------------------------------
# Autenticación
# ---------------------------------------------------------------------------

app = FastAPI()

seguridad = HTTPBearer(auto_error=False)


def _b64(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).decode("ascii").rstrip("=")


def crear_token_firmado(usuario_id: int) -> str:
    """Token con payload y firma HMAC, similar al del ejemplo del profe."""
    payload = _b64(
        json.dumps(
            {"uid": usuario_id, "exp": int(time.time()) + TOKEN_TTL}
        ).encode("utf-8")
    )
    firma = _b64(hmac.new(SECRET, payload.encode("utf-8"), hashlib.sha256).digest())
    return f"{payload}.{firma}"


def leer_token_firmado(token: str) -> int | None:
    try:
        payload, firma = token.split(".")
        esperada = _b64(
            hmac.new(SECRET, payload.encode("utf-8"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(firma, esperada):
            return None

        relleno = "=" * (-len(payload) % 4)
        datos = json.loads(base64.urlsafe_b64decode(payload + relleno))
        if int(datos["exp"]) < int(time.time()):
            return None
        return int(datos["uid"])
    except Exception:
        return None


def crear_token(session: Session, usuario: Usuario) -> str:
    # Se firma con AUTH_SECRET y además se guarda en la base para poder
    # revocarlo con logout (lo mejor de ambos enfoques).
    token = crear_token_firmado(usuario.id)
    session.add(TokenSesion(token=token, usuario_id=usuario.id))
    session.commit()
    return token


def get_usuario_actual(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(seguridad)],
    session: SessionDep,
) -> Usuario:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="No autenticado",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token_db = session.get(TokenSesion, credentials.credentials)
    if not token_db:
        raise HTTPException(
            status_code=401,
            detail="Token inválido o sesión cerrada",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Los tokens nuevos tienen formato payload.firma y expiran. Los tokens
    # antiguos (hex sin punto) se siguen aceptando para no cerrar sesiones
    # que ya estaban abiertas antes de este cambio.
    if "." in credentials.credentials:
        uid = leer_token_firmado(credentials.credentials)
        if uid is None or uid != token_db.usuario_id:
            session.delete(token_db)
            session.commit()
            raise HTTPException(
                status_code=401,
                detail="Token vencido o inválido",
                headers={"WWW-Authenticate": "Bearer"},
            )

    usuario = session.get(Usuario, token_db.usuario_id)
    if not usuario:
        raise HTTPException(
            status_code=401,
            detail="Usuario no encontrado",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return usuario


UsuarioDep = Annotated[Usuario, Depends(get_usuario_actual)]


class Credenciales(SQLModel):
    nombre_usuario: str
    password: str


def validar_credenciales(datos: Credenciales) -> tuple[str, str]:
    nombre = datos.nombre_usuario.strip()
    if len(nombre) < 3:
        raise HTTPException(
            status_code=400, detail="El usuario debe tener al menos 3 caracteres"
        )
    if len(datos.password) < 6:
        raise HTTPException(
            status_code=400, detail="La contraseña debe tener al menos 6 caracteres"
        )
    if len(datos.password.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=400, detail="La contraseña no puede superar 72 bytes"
        )
    return nombre, datos.password


def datos_usuario(usuario: Usuario) -> dict:
    return {"id": usuario.id, "nombre_usuario": usuario.nombre_usuario}


@app.post("/auth/registro")
def registrar_usuario(datos: Credenciales, session: SessionDep):
    nombre, password = validar_credenciales(datos)

    existente = session.exec(
        select(Usuario).where(Usuario.nombre_usuario == nombre)
    ).first()
    if existente:
        raise HTTPException(status_code=409, detail="Ese usuario ya existe")

    usuario = Usuario(nombre_usuario=nombre, password_hash=hashear_password(password))
    session.add(usuario)
    session.commit()
    session.refresh(usuario)

    return {"token": crear_token(session, usuario), "usuario": datos_usuario(usuario)}


@app.post("/auth/login")
def iniciar_sesion(datos: Credenciales, session: SessionDep):
    nombre = datos.nombre_usuario.strip()
    usuario = session.exec(
        select(Usuario).where(Usuario.nombre_usuario == nombre)
    ).first()

    if not usuario or not verificar_password(datos.password, usuario.password_hash):
        raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos")

    return {"token": crear_token(session, usuario), "usuario": datos_usuario(usuario)}


@app.get("/auth/yo")
def usuario_actual(usuario: UsuarioDep):
    return datos_usuario(usuario)


@app.post("/auth/logout")
def cerrar_sesion(
    usuario: UsuarioDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(seguridad)],
    session: SessionDep,
):
    if credentials:
        token_db = session.get(TokenSesion, credentials.credentials)
        if token_db:
            session.delete(token_db)
            session.commit()
    return {"detail": "Sesión cerrada"}


# ---------------------------------------------------------------------------
# Aplicación
# ---------------------------------------------------------------------------

@app.on_event("startup")
def on_startup():
    create_db_and_tables()
    migrar_esquema()

# Configurar el middleware de CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],      # Permite todos los orígenes
    allow_credentials=False,   # ¡Ojo! Debe ser False si usas "*"
    allow_methods=["*"],      # Permite todos los métodos (GET, POST, etc.)
    allow_headers=["*"],      # Permite todos los encabezados
)


client = genai.Client()


# ---------------------------------------------------------------------------
# Endpoints principales (recorrido de la exposición)
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {"status": "ok"}


def obtener_conversacion_del_usuario(
    conversacion_id: int, usuario: Usuario, session: Session
) -> Conversacion:
    conversacion = session.get(Conversacion, conversacion_id)
    if not conversacion or conversacion.usuario_id != usuario.id:
        # Se responde 404 (y no 403) para no revelar conversaciones ajenas.
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    return conversacion


@app.get("/conversaciones/")
def listar_conversaciones(usuario: UsuarioDep, session: SessionDep) -> list[Conversacion]:
    return session.exec(
        select(Conversacion)
        .where(Conversacion.usuario_id == usuario.id)
        .order_by(Conversacion.id)
    ).all()


@app.post("/conversaciones/")
def crear_conversacion(
    conversacion: Conversacion, usuario: UsuarioDep, session: SessionDep
):
    nombre = conversacion.nombre_conversacion or "Nueva Conversación"
    nueva = Conversacion(nombre_conversacion=nombre, usuario_id=usuario.id)
    session.add(nueva)
    session.commit()
    session.refresh(nueva)
    return nueva


class MensajeEntrada(SQLModel):
    texto: str
    conversacion_id: int


@app.post("/chat/")
def llamar_ia(mensaje: MensajeEntrada, usuario: UsuarioDep, session: SessionDep):
    # la conversación debe existir y pertenecer al usuario autenticado
    obtener_conversacion_del_usuario(mensaje.conversacion_id, usuario, session)

    # historial SOLO de la conversación actual: el agente no ve otras conversaciones
    historial = session.exec(
        select(Mensaje)
        .where(Mensaje.conversacion_id == mensaje.conversacion_id)
        .order_by(Mensaje.id)
    ).all()
    entrada = [
        {
            "type": "user_input" if m.rol == "usuario" else "model_output",
            "content": [{"type": "text", "text": m.texto}],
        }
        for m in historial
    ]

    # en esta linea deberíamos guardar el mensaje que llega del humano
    time_user = datetime.now(timezone.utc).isoformat()
    pregunta = Mensaje(
        rol="usuario",
        texto=mensaje.texto,
        fecha=time_user,
        conversacion_id=mensaje.conversacion_id,
        usuario_id=usuario.id,
    )
    session.add(pregunta)

    entrada.append(
        {"type": "user_input", "content": [{"type": "text", "text": mensaje.texto}]}
    )

    inferencia = client.interactions.create(
        model=MODELO_CHAT,
        input=entrada,
        system_instruction=(
            "Eres un asistente de chat de texto. No generas imágenes "
            "directamente. Si el usuario pide una imagen, indícale que use el "
            "botón 'Generar imagen' y describa lo que quiere. Para analizar una "
            "imagen, que use 'Adjuntar imagen'. Responde siempre en texto normal."
        ),
        timeout=120,
    )
    time_bot = datetime.now(timezone.utc).isoformat()
    respuesta = Mensaje(
        rol="bot",
        texto=inferencia.output_text,
        fecha=time_bot,
        conversacion_id=mensaje.conversacion_id,
        usuario_id=usuario.id,
    )
    session.add(respuesta)

    # En esta linea guardamos el mensaje de la IA
    session.commit()
    session.refresh(respuesta)
    return {"Respuesta": inferencia.output_text }


# ---------------------------------------------------------------------------
# Imágenes
# ---------------------------------------------------------------------------

def guardar_imagen(
    contenido: bytes, extension: str, prefijo: str, usuario_id: int
) -> str:
    # Cada usuario tiene su propia carpeta. Se guarda una ruta relativa a
    # imagenes/ para no depender del directorio de trabajo del servidor.
    carpeta = IMAGENES_DIR / str(usuario_id)
    carpeta.mkdir(parents=True, exist_ok=True)
    nombre = f"{prefijo}_{uuid.uuid4().hex}{extension}"
    (carpeta / nombre).write_bytes(contenido)
    return f"{usuario_id}/{nombre}"


def borrar_imagen(imagen_path: str | None) -> None:
    """Elimina el archivo asociado a una ruta relativa de imagenes/."""
    ruta = ruta_fisica_imagen(imagen_path)
    if not ruta:
        return
    try:
        ruta.unlink(missing_ok=True)
    except OSError:
        pass


def url_imagen(mensaje: Mensaje) -> str | None:
    """URL protegida de la imagen de un mensaje."""
    if mensaje.id and mensaje.tipo == "imagen" and mensaje.imagen_path:
        return f"/imagenes/{mensaje.id}"
    return None


class MensajeSalida(SQLModel):
    id: int
    rol: str
    texto: str
    fecha: str
    conversacion_id: int | None
    usuario_id: int | None
    tipo: str
    imagen_url: str | None


def mensaje_a_salida(mensaje: Mensaje) -> MensajeSalida:
    # No se expone imagen_path: el cliente solo recibe la URL protegida.
    return MensajeSalida(
        id=mensaje.id,
        rol=mensaje.rol,
        texto=mensaje.texto,
        fecha=mensaje.fecha,
        conversacion_id=mensaje.conversacion_id,
        usuario_id=mensaje.usuario_id,
        tipo=mensaje.tipo,
        imagen_url=url_imagen(mensaje),
    )


def extension_desde_mime(mime: str | None) -> str:
    return TIPOS_IMAGEN.get((mime or "").lower(), ".png")


def detalle_error_gemini(exc: Exception, accion: str) -> str:
    """Devuelve un mensaje corto, sin volcar todo el error de la API."""
    detalle = str(exc)
    if "RESOURCE_EXHAUSTED" in detalle or "429" in detalle:
        return (
            "El servicio de Gemini no tiene cuota disponible para esta función. "
            "Revisa el plan o la facturación de tu clave e intenta más tarde."
        )
    return f"No se pudo {accion}: {detalle[:300]}"


class ImagenEntrada(SQLModel):
    prompt: str
    conversacion_id: int


@app.post("/imagenes/generar")
def generar_imagen(
    datos: ImagenEntrada, usuario: UsuarioDep, session: SessionDep
):
    obtener_conversacion_del_usuario(datos.conversacion_id, usuario, session)

    prompt = datos.prompt.strip()
    if not prompt:
        raise HTTPException(
            status_code=400, detail="Escribe una descripción para la imagen"
        )

    # Límite diario por usuario para controlar el costo de las imágenes.
    desde = datetime.fromtimestamp(time.time() - 86400, timezone.utc).isoformat()
    generadas = session.exec(
        select(Mensaje).where(
            Mensaje.usuario_id == usuario.id,
            Mensaje.rol == "bot",
            Mensaje.tipo == "imagen",
            Mensaje.fecha >= desde,
        )
    ).all()
    if len(generadas) >= MAX_IMAGENES_DIA:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Límite de {MAX_IMAGENES_DIA} imágenes generadas por día "
                "alcanzado. Intenta mañana."
            ),
        )

    try:
        respuesta = client.models.generate_content(
            model=MODELO_IMAGEN,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_modalities=["TEXT", "IMAGE"],
                image_config=types.ImageConfig(aspect_ratio="1:1"),
            ),
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=detalle_error_gemini(exc, "generar la imagen"),
        ) from exc

    binario = None
    mime_imagen = None
    for candidato in respuesta.candidates or []:
        contenido = getattr(candidato, "content", None)
        for parte in (contenido.parts if contenido else []) or []:
            inline = getattr(parte, "inline_data", None)
            if inline and inline.data:
                binario = inline.data
                mime_imagen = inline.mime_type
                break
        if binario:
            break

    if not binario:
        raise HTTPException(
            status_code=502, detail="El modelo no devolvió una imagen"
        )

    imagen_path = guardar_imagen(
        binario, extension_desde_mime(mime_imagen), "generada", usuario.id
    )

    try:
        texto_bot = respuesta.text or ""
    except Exception:
        texto_bot = ""
    ahora = datetime.now(timezone.utc).isoformat()

    session.add(
        Mensaje(
            rol="usuario",
            texto=prompt,
            fecha=ahora,
            conversacion_id=datos.conversacion_id,
            usuario_id=usuario.id,
        )
    )
    mensaje_imagen = Mensaje(
        rol="bot",
        texto=texto_bot,
        fecha=datetime.now(timezone.utc).isoformat(),
        conversacion_id=datos.conversacion_id,
        usuario_id=usuario.id,
        tipo="imagen",
        imagen_path=imagen_path,
    )
    session.add(mensaje_imagen)
    session.commit()
    session.refresh(mensaje_imagen)

    return {
        "Respuesta": texto_bot,
        "imagen_url": url_imagen(mensaje_imagen),
        "mensaje_id": mensaje_imagen.id,
    }


@app.post("/chat/imagen")
async def chat_con_imagen(
    conversacion_id: Annotated[int, Form()],
    imagen: Annotated[UploadFile, File()],
    usuario: UsuarioDep,
    session: SessionDep,
    texto: Annotated[str, Form()] = "",
):
    obtener_conversacion_del_usuario(conversacion_id, usuario, session)

    mime = (imagen.content_type or "").lower()
    if mime not in TIPOS_IMAGEN:
        raise HTTPException(
            status_code=400,
            detail="Formato no soportado. Usa PNG, JPG, WEBP o GIF",
        )

    contenido = await imagen.read()
    if not contenido:
        raise HTTPException(status_code=400, detail="La imagen está vacía")
    if len(contenido) > TAMANO_MAXIMO_IMAGEN:
        raise HTTPException(
            status_code=400, detail="La imagen supera el máximo de 10 MB"
        )

    imagen_path = guardar_imagen(
        contenido, TIPOS_IMAGEN[mime], "subida", usuario.id
    )
    pregunta = texto.strip()

    # Contexto de texto reciente + la imagen nueva.
    historial = session.exec(
        select(Mensaje)
        .where(Mensaje.conversacion_id == conversacion_id)
        .order_by(Mensaje.id)
    ).all()
    lineas_contexto = [
        f"{'Usuario' if m.rol == 'usuario' else 'IA'}: {m.texto}"
        for m in historial[-10:]
        if m.texto.strip()
    ]

    if not pregunta:
        pregunta = "Describe la imagen."

    partes = []
    if lineas_contexto:
        partes.append(
            types.Part.from_text(
                text="Contexto de la conversación:\n" + "\n".join(lineas_contexto)
            )
        )
    partes.append(types.Part.from_bytes(data=contenido, mime_type=mime))
    partes.append(types.Part.from_text(text=pregunta))

    try:
        respuesta = client.models.generate_content(
            model=MODELO_CHAT, contents=partes
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=detalle_error_gemini(exc, "analizar la imagen"),
        ) from exc

    try:
        respuesta_texto = respuesta.text or "No se obtuvo una descripción."
    except Exception:
        respuesta_texto = "No se obtuvo una descripción."
    ahora = datetime.now(timezone.utc).isoformat()

    mensaje_imagen = Mensaje(
        rol="usuario",
        texto=pregunta,
        fecha=ahora,
        conversacion_id=conversacion_id,
        usuario_id=usuario.id,
        tipo="imagen",
        imagen_path=imagen_path,
    )
    session.add(mensaje_imagen)
    session.add(
        Mensaje(
            rol="bot",
            texto=respuesta_texto,
            fecha=datetime.now(timezone.utc).isoformat(),
            conversacion_id=conversacion_id,
            usuario_id=usuario.id,
        )
    )
    session.commit()
    session.refresh(mensaje_imagen)

    return {
        "Respuesta": respuesta_texto,
        "imagen_url": url_imagen(mensaje_imagen),
        "mensaje_id": mensaje_imagen.id,
    }


@app.get("/imagenes/{mensaje_id}")
def obtener_imagen(
    mensaje_id: int, usuario: UsuarioDep, session: SessionDep
):
    mensaje = session.get(Mensaje, mensaje_id)
    if (
        not mensaje
        or mensaje.usuario_id != usuario.id
        or mensaje.tipo != "imagen"
        or not mensaje.imagen_path
    ):
        # 404 también para imágenes ajenas: no se revela su existencia.
        raise HTTPException(status_code=404, detail="Imagen no encontrada")

    ruta = ruta_fisica_imagen(mensaje.imagen_path)
    if not ruta or not ruta.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")

    return FileResponse(ruta)


@app.get("/conversaciones/{conversacion_id}/mensajes/")
def mensajes_conversacion(
    conversacion_id: int, usuario: UsuarioDep, session: SessionDep
):
    obtener_conversacion_del_usuario(conversacion_id, usuario, session)
    mensajes = session.exec(
        select(Mensaje)
        .where(Mensaje.conversacion_id == conversacion_id)
        .order_by(Mensaje.id)
    ).all()
    return [mensaje_a_salida(mensaje) for mensaje in mensajes]


# va a ser necesario definir un endpoint GET que me permita obtener TODOS los mensajes
@app.get("/mensajes/")
def leer_mensajes(
    usuario: UsuarioDep,
    session: SessionDep,
    offset: int = 0,
    limit: Annotated[int, Query(le=100)] = 100,
) -> list[MensajeSalida]:
    mensajes = session.exec(
        select(Mensaje)
        .where(Mensaje.usuario_id == usuario.id)
        .order_by(Mensaje.id)
        .offset(offset)
        .limit(limit)
    ).all()
    return [mensaje_a_salida(mensaje) for mensaje in mensajes]


# ---------------------------------------------------------------------------
# Material de respaldo: endpoints adicionales de la interfaz
# (no forman parte del recorrido principal de la exposición)
# ---------------------------------------------------------------------------

class ConversacionActualizacion(SQLModel):
    nombre_conversacion: str
    conversacion_id: int


@app.patch("/conversaciones/")
def renombrar_conversacion(
    conversacion_name: ConversacionActualizacion,
    usuario: UsuarioDep,
    session: SessionDep,
):
    conversacion_db = obtener_conversacion_del_usuario(
        conversacion_name.conversacion_id, usuario, session
    )
    conversacion = Conversacion(
        id=conversacion_name.conversacion_id,
        nombre_conversacion=conversacion_name.nombre_conversacion,
    )
    conversacion_data = conversacion.model_dump(exclude_unset=True)
    conversacion_db.sqlmodel_update(conversacion_data)
    session.add(conversacion_db)
    session.commit()
    session.refresh(conversacion_db)
    return conversacion_db


@app.delete("/conversaciones/{conversacion_id}")
def eliminar_conversacion(
    conversacion_id: int, usuario: UsuarioDep, session: SessionDep
):
    conversacion = obtener_conversacion_del_usuario(conversacion_id, usuario, session)

    # En PostgreSQL la clave foránea impide borrar la conversación mientras
    # existan mensajes. Se eliminan primero los mensajes y se hace flush antes
    # de borrar la conversación, sin depender del orden interno de SQLAlchemy.
    mensajes = session.exec(
        select(Mensaje).where(Mensaje.conversacion_id == conversacion_id)
    ).all()
    for mensaje in mensajes:
        borrar_imagen(mensaje.imagen_path)

    session.exec(delete(Mensaje).where(Mensaje.conversacion_id == conversacion_id))
    session.flush()

    session.delete(conversacion)
    session.commit()
    return {"detail": "Conversación eliminada", "id": conversacion_id}


# Las imágenes ya no se montan como archivos estáticos: se sirven con token
# mediante GET /imagenes/{mensaje_id}.

# El frontend vive en static/ (index.html y styles.css).
STATIC_DIR = Path("static")
if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="frontend")
