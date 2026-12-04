# Chatbot personal

## Preparar el entorno en WSL (Ubuntu)

Desde la carpeta del proyecto, instala Python y el soporte para entornos virtuales si aún no los tienes:

```bash
sudo apt update
sudo apt install -y python3 python3-venv
```

Crea y activa el entorno virtual:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Instala las dependencias:

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

## Configurar la clave de Gemini

La aplicación carga automáticamente el archivo `.env` de la raíz del proyecto. Crea ese archivo con:

```env
GEMINI_API_KEY=TU_CLAVE_DE_GEMINI
```

También puedes definir la variable en la terminal; las variables de entorno reales tienen prioridad sobre `.env`:

```bash
export GEMINI_API_KEY="TU_CLAVE_DE_GEMINI"
```

No compartas ni subas `.env` al repositorio. El archivo ya está en `.gitignore`.

### Secreto de los tokens

Los tokens de sesión se firman con `AUTH_SECRET`. Si no defines esa variable, la aplicación crea el archivo local `.auth_secret` la primera vez y lo reutiliza en los siguientes arranques.

En un despliegue con varios procesos o con sistema de archivos efímero, define un secreto fijo:

```bash
export AUTH_SECRET="una-cadena-larga-y-aleatoria"
```

`AUTH_SECRET` y `.auth_secret` no deben subirse al repositorio. Si cambias el secreto, las sesiones firmadas anteriores dejan de ser válidas y los usuarios deben iniciar sesión otra vez.

## Base de datos

La aplicación usa PostgreSQL si existe la variable `DATABASE_URL`. Si no está definida, usa SQLite en `chatbot.db` para desarrollo local:

```env
DATABASE_URL=postgresql://usuario:password@host:5432/base
```

Se aceptan URLs con `postgres://`, `postgresql://` o `postgresql+psycopg2://`; internamente se convierten a `postgresql+psycopg://`. Las tablas y columnas se crean o migran automáticamente al arrancar.

No se hace un fallback silencioso a SQLite si `DATABASE_URL` está definida pero PostgreSQL falla: en ese caso la aplicación debe mostrar el error para no dividir los datos entre dos bases.

## Iniciar el servidor

Con el entorno virtual activado y la clave configurada:

```bash
fastapi dev main.py
```

La API estará disponible en <http://127.0.0.1:8000>. Puedes consultar y probar sus endpoints en <http://127.0.0.1:8000/docs>.

## Iniciar la interfaz

Con el servidor de FastAPI encendido, abre <http://localhost:8000/>. El backend sirve el frontend que está en `static/` (`static/index.html` y `static/styles.css`).

También puedes abrir la interfaz con **Live Server** desde `static/index.html` si prefieres recargar automáticamente. En ese caso deja igualmente el servidor de FastAPI ejecutándose para que la interfaz pueda comunicarse con la API.

## Usuarios y autenticación

La aplicación ahora pide iniciar sesión. Cada usuario ve únicamente sus propias conversaciones y mensajes.

- Desde la pantalla de login puedes crear una cuenta nueva.
- Si la base ya tenía conversaciones de antes, se asignaron al usuario **demo** con contraseña **demo1234**.
- El login devuelve un token Bearer; la interfaz lo guarda en `localStorage` y lo envía en la cabecera `Authorization`.
- La base se migra automáticamente al arrancar: se agregan las columnas `usuario_id` y las tablas `usuario` y `tokensesion` sin borrar los datos existentes.

En Postman, ejecuta primero **Registro** o **Login**, copia el token de la respuesta y pégalo en la autorización Bearer de la colección.

## Imágenes

El chat permite dos cosas:

- **Generar imágenes:** activa el botón **Generar imagen**, escribe una descripción y envía. La imagen aparece en la conversación.
- **Analizar imágenes:** con **Adjuntar imagen** eliges un archivo PNG, JPG, WEBP o GIF (máximo 10 MB), escribes una pregunta opcional y envías. El modelo responde sobre la imagen.

Las imágenes se guardan en la carpeta local `imagenes/<usuario_id>/`. En la base de datos se guardan `tipo` (`texto` o `imagen`) y `imagen_path` (ruta relativa); no se guarda base64. La carpeta está en `.gitignore`.

Cada imagen se consulta con `GET /imagenes/{mensaje_id}` usando el token Bearer. El endpoint valida que el mensaje y la imagen pertenezcan al usuario autenticado; si son de otro usuario responde `404`. El frontend descarga la imagen con el token y la muestra como blob temporal.

La generación tiene un límite de 20 imágenes por usuario cada 24 horas. Se puede cambiar con la variable `MAX_IMAGENES_DIA`. Al eliminar una conversación también se borran sus archivos de imagen.

La base se migra automáticamente: las imágenes antiguas guardadas en `imagen_url` pasan a `imagen_path` y `tipo="imagen"` sin perder archivos ni mensajes.

La generación usa el modelo `gemini-3.1-flash-image`; el análisis usa el mismo modelo de texto del chat.

> **Cuota:** la generación de imágenes no está incluida en el plan gratuito de Gemini. Con una clave gratuita la API responde `429 RESOURCE_EXHAUSTED` y la aplicación muestra un mensaje indicando que no hay cuota. Para generar imágenes necesitas una clave con facturación habilitada. El análisis de imágenes subidas usa el modelo de texto y puede funcionar con la cuota normal.
