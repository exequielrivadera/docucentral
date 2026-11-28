"""Sincronización inicial de la biblioteca DocuCentral mediante Vercel + Cloudflare R2.

La cuenta y la instalación se validan en el backend. El cliente nunca recibe claves R2.
Esta primera versión sincroniza altas y descarga documentos remotos; no sincroniza borrados
ni resuelve ediciones concurrentes de un mismo documento.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QMessageBox, QProgressBar, QTextEdit, QFormLayout, QListWidget, QListWidgetItem,
    QAbstractItemView
)

API_BASE = os.environ.get("DOCUCENTRAL_RECOVERY_URL", "https://docucentral.vercel.app").rstrip("/")
MAX_PDF = 100 * 1024 * 1024


class ErrorSincronizacion(Exception):
    pass


class ClienteNube:
    def __init__(self, correo: str, contrasena: str, id_instalacion: str, clave_cifrado: str):
        self.auth = {
            "correo": correo.strip().lower(),
            "contrasena_cuenta": contrasena,
            "id_instalacion": id_instalacion,
        }
        self._password = clave_cifrado
        self.organizacion_id = ""

    def post(self, endpoint: str, extra: dict | None = None):
        payload = {**self.auth, **(extra or {})}
        req = urllib.request.Request(
            API_BASE + endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=35) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8", errors="replace"))
                detail = data.get("detail", str(exc))
            except Exception:
                detail = str(exc)
            raise ErrorSincronizacion(f"Servidor ({exc.code}): {detail}") from exc
        except Exception as exc:
            raise ErrorSincronizacion(f"No se pudo conectar con DocuCentral: {exc}") from exc

    def obtener_organizacion(self):
        data = self.post("/organizaciones/mi-organizacion")
        org = data.get("organizacion") or {}
        if not data.get("ok") or not data.get("existe_organizacion") or not data.get("vinculada"):
            raise ErrorSincronizacion("Esta computadora no está vinculada activamente a una organización. Vinculala desde Organización y equipos antes de sincronizar.")
        if not org.get("organizacion_id"):
            raise ErrorSincronizacion("El servidor no devolvió el identificador de la organización.")
        self.organizacion_id = str(org["organizacion_id"])
        return org

    def _org_extra(self, extra=None):
        if not self.organizacion_id:
            self.obtener_organizacion()
        return {"organizacion_id": self.organizacion_id, **(extra or {})}

    @staticmethod
    def _sha(path: Path):
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    def _cifrar_pdf(self, raw: bytes, documento_id: str) -> bytes:
        if not raw.startswith(b"%PDF"):
            raise ErrorSincronizacion("El archivo seleccionado no tiene una cabecera PDF válida.")
        salt = os.urandom(16)
        nonce = os.urandom(12)
        kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
        key = kdf.derive(self._password.encode("utf-8"))
        ciphertext = AESGCM(key).encrypt(nonce, raw, documento_id.encode("utf-8"))
        return b"DCSYNC1" + salt + nonce + ciphertext

    def _descifrar_pdf(self, encrypted: bytes, documento_id: str) -> bytes:
        if len(encrypted) < 7 + 16 + 12 + 16 or encrypted[:7] != b"DCSYNC1":
            raise ErrorSincronizacion("El objeto remoto no tiene un formato cifrado válido.")
        salt, nonce = encrypted[7:23], encrypted[23:35]
        kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
        key = kdf.derive(self._password.encode("utf-8"))
        try:
            raw = AESGCM(key).decrypt(nonce, encrypted[35:], documento_id.encode("utf-8"))
        except Exception as exc:
            raise ErrorSincronizacion("No se pudo descifrar el PDF. Verificá que estés usando la contraseña de la cuenta correcta.") from exc
        if not raw.startswith(b"%PDF"):
            raise ErrorSincronizacion("El contenido descifrado no es un PDF válido.")
        return raw

    def subir(self, path: Path, documento_id: str, metadata: dict):
        size = path.stat().st_size
        if size <= 0 or size > MAX_PDF - 64:
            raise ErrorSincronizacion(f"{path.name}: el PDF supera el límite de 100 MB o está vacío.")
        encrypted = self._cifrar_pdf(path.read_bytes(), documento_id)
        sha = hashlib.sha256(encrypted).hexdigest()
        metadata = {**metadata, "cifrado": "AES-256-GCM", "formato_cifrado": "DCSYNC1"}
        firmado = self.post("/nube/organizacion/documentos/subir-url", self._org_extra({
            "documento_id": documento_id, "nombre": path.name, "sha256": sha,
            "tamano": len(encrypted), "metadata": metadata,
        }))
        req = urllib.request.Request(
            firmado["url"], data=encrypted,
            headers={"Content-Type": "application/octet-stream", "x-amz-meta-sha256": sha},
            method="PUT",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as response:
                if response.status not in (200, 201):
                    raise ErrorSincronizacion(f"No se pudo subir {path.name} (HTTP {response.status}).")
        except Exception as exc:
            raise ErrorSincronizacion(f"Falló la subida de {path.name}: {exc}") from exc
        self.post("/nube/organizacion/documentos/confirmar-subida", self._org_extra({"documento_id": documento_id}))
        return sha, size

    def listar(self):
        return self.post("/nube/organizacion/documentos/listar", self._org_extra()).get("documentos", [])

    def descargar(self, documento_id: str, destino: Path):
        firmado = self.post(
            "/nube/organizacion/documentos/descargar-url",
            self._org_extra({"documento_id": documento_id}),
        )
        req = urllib.request.Request(firmado["url"], method="GET")
        try:
            with urllib.request.urlopen(req, timeout=180) as response:
                encrypted = response.read(MAX_PDF + 1)
        except Exception as exc:
            raise ErrorSincronizacion(f"No se pudo descargar {firmado.get('nombre', documento_id)}: {exc}") from exc
        if not encrypted or len(encrypted) > MAX_PDF:
            raise ErrorSincronizacion("El archivo cifrado descargado está vacío o supera 100 MB.")
        sha = hashlib.sha256(encrypted).hexdigest()
        if sha != firmado.get("sha256"):
            raise ErrorSincronizacion("La huella del archivo descargado no coincide con el registro remoto.")
        plain = self._descifrar_pdf(encrypted, documento_id)
        destino.parent.mkdir(parents=True, exist_ok=True)
        temporal = destino.with_suffix(destino.suffix + ".tmp")
        temporal.write_bytes(plain)
        os.replace(temporal, destino)
        return sha


class DialogoSincronizacionNube(QDialog):
    def __init__(self, parent, data_dir: Path, db_path: Path, seguridad, correo_activo: str, id_instalacion: str):
        super().__init__(parent)
        app_qt = QApplication.instance()
        if app_qt and not app_qt.windowIcon().isNull():
            self.setWindowIcon(app_qt.windowIcon())
        self.data_dir = Path(data_dir)
        self.db_path = Path(db_path)
        self.seguridad = seguridad
        self.correo_activo = correo_activo
        self.id_instalacion = id_instalacion
        self.setWindowTitle("Sincronizar biblioteca DocuCentral")
        self.resize(620, 440)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Biblioteca compartida de tu organización. Los miembros y las computadoras vinculadas "
            "y autorizadas podrán ver y descargar los mismos PDF. Los archivos se cifran antes de "
            "subirse a Cloudflare R2. Límite actual: 100 MB por PDF. Todos los equipos deben usar "
            "la misma clave de cifrado de la organización, compartida de forma segura."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.email = QLineEdit(correo_activo or "")
        self.email.setReadOnly(True)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("Contraseña de tu cuenta DocuCentral")
        self.sync_key = QLineEdit()
        self.sync_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.sync_key.setPlaceholderText("Clave de cifrado compartida de la organización")
        form.addRow("Cuenta", self.email)
        form.addRow("Contraseña de cuenta", self.password)
        form.addRow("Clave de cifrado de la organización", self.sync_key)
        layout.addLayout(form)
        layout.addWidget(QLabel("Documentos locales para compartir con toda la organización (se seleccionan todos inicialmente):"))
        self.local_list = QListWidget()
        self.local_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._cargar_lista_local()
        layout.addWidget(self.local_list)
        self.info = QTextEdit()
        self.info.setReadOnly(True)
        self.info.setPlaceholderText("El resultado de la sincronización aparecerá aquí.")
        layout.addWidget(self.info, 1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        layout.addWidget(self.progress)
        buttons = QHBoxLayout()
        self.sync_btn = QPushButton("Sincronizar ahora")
        self.sync_btn.clicked.connect(self.ejecutar)
        close_btn = QPushButton("Cerrar")
        close_btn.clicked.connect(self.accept)
        buttons.addWidget(self.sync_btn)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)

    def _cargar_lista_local(self):
        try:
            con = sqlite3.connect(self.db_path)
            con.row_factory = sqlite3.Row
            rows = con.execute("SELECT id,nombre,ruta FROM documentos ORDER BY nombre").fetchall()
            con.close()
            for row in rows:
                path = Path(row["ruta"] or "")
                if path.is_file() and path.suffix.lower() == ".pdf":
                    item = QListWidgetItem(f"{row['nombre']}  —  {path}")
                    item.setData(Qt.ItemDataRole.UserRole, int(row["id"]))
                    item.setToolTip(str(path))
                    self.local_list.addItem(item)
            self.local_list.selectAll()
        except Exception as exc:
            self.info.setPlainText(f"No se pudo cargar la lista local: {exc}")

    def log(self, message):
        self.info.append(message)

    def ejecutar(self):
        correo = self.email.text().strip().lower()
        password = self.password.text()
        sync_key = self.sync_key.text()
        iid = self.id_instalacion
        if not correo or not password or len(sync_key) < 12 or not re.fullmatch(r"[a-fA-F0-9]{16,128}", iid or ""):
            QMessageBox.warning(self, "Datos incompletos", "Ingresá la contraseña de tu cuenta y una clave de cifrado de la organización de al menos 12 caracteres. Todos los miembros autorizados deben utilizar la misma clave.")
            return
        self.sync_btn.setEnabled(False)
        self.progress.show()
        self.info.clear()
        try:
            selected_ids = {int(item.data(Qt.ItemDataRole.UserRole)) for item in self.local_list.selectedItems()}
            if selected_ids:
                confirm = QMessageBox(self)
                confirm.setWindowTitle("Compartir documentos con la organización")
                confirm.setText(
                    f"Vas a publicar {len(selected_ids)} documento(s) local(es) para que "
                    "todos los miembros activos de esta organización puedan verlos y descargarlos. "
                    "Los archivos se cifrarán antes de subirlos. ¿Querés continuar?"
                )
                confirm.setIcon(QMessageBox.Icon.Warning)
                btn_si = confirm.addButton("Sí, compartir", QMessageBox.ButtonRole.AcceptRole)
                confirm.addButton("No", QMessageBox.ButtonRole.RejectRole)
                confirm.exec()
                if confirm.clickedButton() != btn_si:
                    return
            self._sync(ClienteNube(correo, password, iid, sync_key), selected_ids)
        except Exception as exc:
            self.log(f"ERROR: {exc}")
            QMessageBox.warning(self, "Sincronización", str(exc))
        finally:
            self.progress.hide()
            self.sync_btn.setEnabled(True)
            self.password.clear()
            self.sync_key.clear()

    def _sync(self, client: ClienteNube, selected_ids: set[int]):
        org = client.obtener_organizacion()
        org_id = client.organizacion_id
        self.log(f"Organización: {org.get('nombre', org_id)}")
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            con.execute("""CREATE TABLE IF NOT EXISTS nube_sync_map_org (
                organizacion_id TEXT NOT NULL,
                documento_id TEXT NOT NULL,
                ruta_local TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                actualizado_en TEXT NOT NULL,
                PRIMARY KEY (organizacion_id, documento_id),
                UNIQUE (organizacion_id, ruta_local)
            )""")
            con.commit()
            remote = client.listar()
            remote_by_id = {r["documento_id"]: r for r in remote}
            local_rows = con.execute("SELECT * FROM documentos ORDER BY id").fetchall()
            subidos = descargados = omitidos = 0

            for row in local_rows:
                if int(row["id"]) not in selected_ids:
                    continue
                path = Path(row["ruta"] or "")
                if not path.is_file() or path.suffix.lower() != ".pdf":
                    omitidos += 1
                    continue
                mapping = con.execute(
                    """SELECT documento_id,sha256 FROM nube_sync_map_org
                       WHERE organizacion_id=? AND ruta_local=?""",
                    (org_id, str(path)),
                ).fetchone()
                doc_id = mapping["documento_id"] if mapping else uuid.uuid4().hex
                sha_original = client._sha(path)
                if not mapping:
                    # Si otra PC ya compartió exactamente el mismo PDF, asociar su ID
                    # remoto en lugar de subir una copia duplicada.
                    for remoto in remote_by_id.values():
                        meta_remota = remoto.get("metadata_json") or {}
                        if isinstance(meta_remota, str):
                            try:
                                meta_remota = json.loads(meta_remota)
                            except Exception:
                                meta_remota = {}
                        if meta_remota.get("sha256_original") == sha_original:
                            doc_id = remoto["documento_id"]
                            break
                if doc_id not in remote_by_id:
                    metadata = {
                        "fecha_carga": row["fecha_carga"], "paginas": row["paginas"],
                        "fecha_documento": row["fecha_documento"], "resumen": row["resumen"],
                        "sensible": bool(row["sensible"]), "sha256_original": sha_original,
                    }
                    sha, _ = client.subir(path, doc_id, metadata)
                    remote_by_id[doc_id] = {
                        "documento_id": doc_id, "nombre": path.name,
                        "sha256": sha, "metadata_json": metadata,
                    }
                    subidos += 1
                sha_guardado = remote_by_id[doc_id].get("sha256", "")
                con.execute(
                    """INSERT INTO nube_sync_map_org
                       (organizacion_id,documento_id,ruta_local,sha256,actualizado_en)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(organizacion_id,documento_id) DO UPDATE SET
                         ruta_local=excluded.ruta_local,sha256=excluded.sha256,
                         actualizado_en=excluded.actualizado_en""",
                    (org_id, doc_id, str(path), sha_guardado, datetime.now(timezone.utc).isoformat()),
                )
                con.commit()

            known = {
                r["documento_id"] for r in con.execute(
                    "SELECT documento_id FROM nube_sync_map_org WHERE organizacion_id=?",
                    (org_id,),
                ).fetchall()
            }
            for remote_doc in remote_by_id.values():
                doc_id = remote_doc["documento_id"]
                if doc_id in known:
                    continue
                safe_name = Path(remote_doc.get("nombre") or "documento.pdf").name
                target = self.data_dir / "biblioteca_compartida" / f"{doc_id}_{safe_name}"
                sha = client.descargar(doc_id, target)
                if sha != remote_doc.get("sha256"):
                    try:
                        target.unlink()
                    except OSError:
                        pass
                    raise ErrorSincronizacion(f"La huella del PDF {safe_name} no coincide con el registro remoto.")
                meta = remote_doc.get("metadata_json") or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except Exception:
                        meta = {}
                con.execute(
                    """INSERT OR IGNORE INTO documentos
                       (nombre,ruta,ruta_original,fecha_carga,paginas,texto,fecha_documento,
                        resumen,sensible,carpeta_id)
                       VALUES(?,?,?,?,?,?,?,?,?,NULL)""",
                    (safe_name, str(target), str(target),
                     meta.get("fecha_carga") or datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                     meta.get("paginas"), None, meta.get("fecha_documento"),
                     meta.get("resumen"), int(bool(meta.get("sensible", False)))),
                )
                con.execute(
                    """INSERT OR REPLACE INTO nube_sync_map_org
                       (organizacion_id,documento_id,ruta_local,sha256,actualizado_en)
                       VALUES(?,?,?,?,?)""",
                    (org_id, doc_id, str(target), sha, datetime.now(timezone.utc).isoformat()),
                )
                con.commit()
                descargados += 1

            self.log(f"Sincronización de organización terminada. Subidos: {subidos}; descargados: {descargados}; omitidos: {omitidos}.")
            if not selected_ids:
                self.log("No seleccionaste documentos locales para compartir; se revisaron las descargas.")
            self.log("Los documentos compartidos se agregaron a la biblioteca local. Volvé a pulsar Actualizar para recibir nuevas incorporaciones.")
            self.log("Esta versión sincroniza altas y descargas; todavía no sincroniza eliminaciones ni cambios posteriores del contenido de un PDF.")
        finally:
            con.close()
