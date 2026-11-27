"""Punto de entrada FastAPI para Vercel.

Vercel detecta automáticamente una instancia llamada `app` en index.py
ubicado en la raíz del proyecto. Las rutas se resuelven directamente por
FastAPI, sin reescrituras que descarten el path solicitado.
"""
from servidor_recuperacion import app

