"""Ejemplo de configuración WSGI (PythonAnywhere u otro servidor).

Copiá este contenido en el archivo WSGI del servidor y completá los valores ahí.
No escribas claves reales en este archivo: es público.
"""
import os
import sys

CARPETA = "/home/TU_USUARIO/votaciones"
sys.path.insert(0, CARPETA)

# Tienen que ir antes del import de la app.
os.environ["ADMIN_PASS"] = "CAMBIAR"
os.environ["SECRET_KEY"] = "CAMBIAR"
os.environ["DB_PATH"] = f"{CARPETA}/votacion.db"
os.environ["TITULO"] = "Mis premios"

from app import app as application  # noqa: E402,F401
