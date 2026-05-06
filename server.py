#!/usr/bin/env python3
"""
server.py — Serveur Flask pour Render.com (cloud gratuit).

Sur Render, pas d'Audiveris ni MuseScore disponibles.
Ce serveur gère :
  - NWC → MusicXML  (via nwctxt2musicxml.py)
  - MusicXML passthrough
  - Proxy recherche IMSLP / MuseScore / CPDL
"""
import os, sys, tempfile, json
from pathlib import Path
from flask import Flask, request, jsonify, send_file, Response
from flask_cors import CORS

app = Flask(__name__)

# Autorise TOUTES les origines (l'app HTML peut être ouverte depuis n'importe où)
CORS(app, resources={r"/*": {"origins": "*"}})

NWC_SCRIPT = Path(__file__).parent / "nwctxt2musicxml.py"

# ─────────────────────────────────────────
# /ping
# ─────────────────────────────────────────
@app.route("/ping")
def ping():
    return jsonify({
        "ok": True,
        "env": "Render.com (cloud)",
        "nwc_script": NWC_SCRIPT.exists(),
        "musescore": None,   # pas dispo en cloud
        "audiveris": None,   # pas dispo en cloud
        "python": sys.version,
    })

# ─────────────────────────────────────────
# /convert
# ─────────────────────────────────────────
@app.route("/convert", methods=["POST"])
def convert():
    if "file" not in request.files:
        return jsonify({"error": "Aucun fichier reçu"}), 400

    f   = request.files["file"]
    fmt = request.form.get("format", "musicxml")
    sfx = Path(f.filename).suffix.lower()

    # PDF/image → non disponible en cloud
    if sfx in (".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"):
        return jsonify({
            "error": "La conversion PDF/image (OMR) nécessite Audiveris, "
                     "qui ne peut pas tourner en cloud. "
                     "Utilisez un fichier .nwc ou .musicxml."
        }), 422

    # .mscz → non disponible en cloud
    if fmt == "mscz":
        return jsonify({
            "error": "La production de .mscz nécessite MuseScore installé localement. "
                     "Choisissez le format MusicXML — il s'ouvre directement dans MuseScore."
        }), 422

    with tempfile.TemporaryDirectory(prefix="conv_") as tmp:
        src = os.path.join(tmp, f.filename)
        f.save(src)

        # ── NWC → MusicXML ────────────────────────
        if sfx == ".nwc":
            if not NWC_SCRIPT.exists():
                return jsonify({"error": "nwctxt2musicxml.py introuvable sur le serveur"}), 500
            import subprocess
            out_xml = os.path.join(tmp, Path(f.filename).stem + ".musicxml")
            res = subprocess.run(
                [sys.executable, str(NWC_SCRIPT), src, out_xml],
                capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                return jsonify({
                    "error": res.stderr[:500] or "Conversion NWC échouée. "
                             "Assurez-vous d'avoir utilisé 'Enregistrer sous texte' dans NoteWorthy Composer."
                }), 500
            return send_file(out_xml, as_attachment=True,
                             download_name=Path(out_xml).name,
                             mimetype="application/xml")

        # ── MusicXML passthrough ──────────────────
        if sfx in (".musicxml", ".xml", ".mxl"):
            return send_file(src, as_attachment=True,
                             download_name=f.filename,
                             mimetype="application/xml")

        return jsonify({"error": f"Format non supporté en cloud : {sfx}"}), 422


# ─────────────────────────────────────────
# /search  (proxy pour éviter les CORS)
# ─────────────────────────────────────────
@app.route("/search")
def search_proxy():
    source   = request.args.get("source", "")
    title    = request.args.get("title", "")
    composer = request.args.get("composer", "")
    try:
        from web_search import search_all_with_status
        for o in search_all_with_status(title, composer,
                                         sources=[source], limit_per_source=12):
            if o.source == source:
                return jsonify({
                    "source": source,
                    "error":  o.error,
                    "results": [{
                        "title":     r.title,
                        "composer":  r.composer,
                        "source":    r.source,
                        "page_url":  r.page_url,
                        "summary":   r.summary,
                    } for r in o.results]
                })
    except Exception as e:
        return jsonify({"source": source, "results": [], "error": str(e)})
    return jsonify({"source": source, "results": [], "error": "Aucun résultat"})


# ─────────────────────────────────────────
# Health check Render
# ─────────────────────────────────────────
@app.route("/")
def root():
    return jsonify({"status": "Convertisseur de Partitions — serveur opérationnel"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"Serveur démarré sur le port {port}")
    app.run(host="0.0.0.0", port=port, debug=False)
