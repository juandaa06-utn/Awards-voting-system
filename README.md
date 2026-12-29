# Sistema de votación para premios

Página web para votar los premios de una comunidad desde el celular. Cada votante recibe por WhatsApp un link personal por categoría, que sirve una sola vez. No hace falta crear una cuenta.

Se creó para los Awards de la Comunidad BocaJrsMemes.

![Pantalla para votar y confirmación del voto](docs/votar.png)

*Las capturas usan votantes, nominados y fotos inventados.*

## Qué hace

- Un link de un solo uso por votante y por categoría.
- Cada votante elige dos opciones: la primera vale 2 puntos y la segunda, 1.
- Nadie puede votarse a sí mismo, tampoco si está nominado en pareja o en grupo.
- Los nominados pueden tener foto, y quedan bloqueados al abrir la votación.
- El panel muestra quién votó y quién falta, pero no qué votó cada uno.
- Los resultados se ven recién al cerrar la categoría y se descargan en CSV.
- Los empates se definen por votos de primera elección. Si también son iguales, el premio se comparte.

![Panel de administración y lista de votantes](docs/panel.png)

## Probarlo en tu computadora

Hace falta Python 3.10 o más nuevo.

```
python -m pip install -r requirements.txt
```

Definí las dos claves y arrancá la app. En Windows (PowerShell):

```powershell
$env:ADMIN_PASS = "una-clave-de-prueba"
$env:SECRET_KEY = python -c "import secrets; print(secrets.token_hex(32))"
python app.py
```

En Linux o macOS:

```bash
export ADMIN_PASS="una-clave-de-prueba"
export SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
python3 app.py
```

El panel queda en <http://localhost:5000/admin>. La base de datos se crea sola. Mientras está encendida, la app también es accesible para otros equipos de tu red.

## Configuración

| Variable | Obligatoria | Para qué sirve |
| --- | --- | --- |
| `ADMIN_PASS` | Sí | Contraseña del panel |
| `SECRET_KEY` | Sí | Firma las sesiones. Tiene que ser larga, aleatoria y distinta de la contraseña |
| `DB_PATH` | No | Ubicación de la base de datos. Por defecto, `votacion.db` |
| `TITULO` | No | Título que se muestra en todas las páginas |
| `BASE_URL` | No | Dirección pública para armar los links, si el servidor no la detecta bien |

Para usar una imagen de fondo, guardala como `static/fondo.jpg` (también sirve `.jpeg`, `.png` o `.webp`).

## Publicarlo

Funciona en PythonAnywhere y en otros servidores compatibles con WSGI. [wsgi_ejemplo.py](wsgi_ejemplo.py) muestra la configuración. Las claves van en el archivo WSGI del servidor, nunca en el repositorio. Usá siempre HTTPS.

## Organizar una votación

1. Cargá el padrón: un CSV con columnas `nombre,celular`, como [padron_ejemplo.csv](padron_ejemplo.csv).
2. Creá las categorías y agregá los nominados.
3. Indicá quién es cada nominado en el padrón. En las parejas, marcá a las dos personas.
4. Abrí la categoría y enviá los links por WhatsApp.
5. Cuando hayan votado todos, cerrala y descargá los resultados.

Los celulares sin código de país se toman como argentinos. Para otros países, incluí el código, por ejemplo `+57`.

![Resultados de una categoría de ejemplo](docs/resultados.png)

## Privacidad y límites

- Los votos se guardan sin nombre ni hora, y con un número al azar.
- Quien administra el servidor puede ver los links sin usar y acceder a la base de datos. El sistema necesita esa confianza.
- Si alguien reenvía su link, otra persona puede votar con él.
- No está pensado para elecciones oficiales.

La base de datos, el padrón y los resultados tienen datos personales. El `.gitignore` los excluye, pero revisá siempre qué archivos vas a subir.

## Tecnología

Python, Flask y SQLite, en un solo archivo. Desarrollado con ayuda de Claude Code.
