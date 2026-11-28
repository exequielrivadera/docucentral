"""Punto de entrada único de FastAPI para Vercel.

Vercel detecta la instancia `app` en este archivo. No se usa una función
separada dentro de /api ni una reescritura que convierta las rutas POST en GET.
"""
from servidor_recuperacion import app

