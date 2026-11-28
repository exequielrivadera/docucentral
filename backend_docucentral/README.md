# DocuCentral — Backend FastAPI para Vercel

Este paquete contiene el backend de cuentas, recuperación y organizaciones.

## Punto de entrada

Vercel debe publicar este proyecto con Root Directory apuntando a la carpeta
que contiene `index.py`, `servidor_recuperacion.py`, `requirements.txt` y
`vercel.json`.

`index.py` exporta la instancia FastAPI `app`. No se utiliza una función
separada en `api/` ni una reescritura global.

## Archivos principales

- `index.py`: punto de entrada único para Vercel.
- `servidor_recuperacion.py`: API FastAPI y rutas de cuentas/organizaciones.
- `requirements.txt`: dependencias del backend.
- `migrar_sqlite_a_postgres.py`: herramienta de migración, no ejecutar para
  solucionar errores de enrutamiento.
- `.env.example`: nombres de variables, sin secretos reales.

## Variables de entorno

Conservar en Vercel las variables ya configuradas, especialmente
`DATABASE_URL` y las credenciales SMTP. No borrar ni regenerar secretos.

## Prueba local

Con variables configuradas:
```powershell
python -m pip install -r requirements.txt
python -m uvicorn index:app --host 127.0.0.1 --port 8000
```

Abrir `http://127.0.0.1:8000/docs`.

## Despliegue

Seguir `LEEME_DESPLIEGUE_VERCEL.txt`. No recrear PostgreSQL ni organizaciones
para resolver un problema de publicación.
