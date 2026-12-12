from flask import Flask, render_template, request, jsonify
from scraper import CATEGORIAS
import background
import sys
import os
from datetime import datetime

app = Flask(__name__)

# La búsqueda corre sola en el servidor, aunque nadie tenga la página abierta.
# Arranca con la primera visita (ver _asegurar_buscador), NO al importar: si
# Render arranca la app con --preload, al importar estaríamos en el proceso
# padre y el buscador quedaría donde la página no lo ve (y habría dos).
# (Se puede apagar con BUSQUEDA_EN_FONDO=0, por ejemplo para pruebas.)


@app.before_request
def _asegurar_buscador():
    # Si el buscador no está corriendo en este proceso, relanzarlo
    if os.environ.get("BUSQUEDA_EN_FONDO", "1") != "0":
        background.iniciar()


def _indices_de(request_args):
    """Lee ?include=0,2,15 (índices 0-based). Sin include: todas las categorías."""
    include_str = (request_args.get("include") or "").strip()
    if not include_str:
        return list(range(len(CATEGORIAS)))
    try:
        return [int(x) for x in include_str.split(",") if x.strip()]
    except ValueError:
        return []


@app.route("/")
def index():
    return render_template("index.html", categorias=CATEGORIAS)


@app.route("/test")
def test():
    """Endpoint de prueba (sirve también para que cron-job.org mantenga despierto el servidor)"""
    return {
        "status": "ok",
        "message": "Servidor Flask funcionando correctamente",
        "timestamp": datetime.now().isoformat(),
        "busqueda": background.resumen_estado(),
    }


@app.route("/api/estado")
def api_estado():
    return jsonify(background.resumen_estado())


@app.route("/api/ofertas")
def api_ofertas():
    """Devuelve lo último que encontró la búsqueda en segundo plano.
    - include: índices 0-based (ej. ?include=0,2,15). Sin include: todas.
    - desde: fecha ISO; solo devuelve las categorías actualizadas después.
    - min: descuento mínimo (%) de los productos a devolver (ej. ?min=40)."""
    indices = _indices_de(request.args)
    desde = (request.args.get("desde") or "").strip() or None
    descuento_minimo = request.args.get("min", 0, type=float) or 0
    return jsonify({
        "estado": background.resumen_estado(),
        "categorias": background.obtener_categorias(indices, desde, descuento_minimo),
    })


def _indices_post():
    # Sin include = ninguna (nunca "todas")
    return _indices_de(request.args) if (request.args.get("include") or "").strip() else []


@app.route("/api/vigilar", methods=["POST"])
def api_vigilar():
    """La selección del usuario pasa a ser lo único que el servidor busca."""
    background.vigilar(_indices_post())
    return jsonify({"ok": True, "estado": background.resumen_estado()})


@app.route("/api/refrescar", methods=["POST"])
def api_refrescar():
    """Volver a buscar ya estas categorías aunque estén al día."""
    background.forzar(_indices_post())
    return jsonify({"ok": True, "estado": background.resumen_estado()})


@app.route("/api/limpiar", methods=["POST"])
def api_limpiar():
    """Dejar de buscar (hasta que el usuario vuelva a elegir)."""
    background.limpiar()
    return jsonify({"ok": True, "estado": background.resumen_estado()})

if __name__ == "__main__":
    import socket
    import os
    
    # Obtener el puerto desde variable de entorno (para producción) o usar 5000 por defecto
    port = int(os.environ.get('PORT', 5000))
    # En producción, debug debe estar desactivado
    debug_mode = os.environ.get('FLASK_DEBUG', 'False').lower() == 'true'
    
    # Obtener la IP local de manera más confiable
    def get_local_ip():
        try:
            # Conectar a un servidor externo para obtener la IP local
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except:
            try:
                hostname = socket.gethostname()
                return socket.gethostbyname(hostname)
            except:
                return "127.0.0.1"
    
    local_ip = get_local_ip()
    
    print("\n" + "="*50)
    print("🚀 Servidor Flask iniciado")
    print("="*50)
    print(f"📱 Acceso desde tu celular:")
    print(f"   http://{local_ip}:{port}")
    print(f"")
    print(f"💻 Acceso local:")
    print(f"   http://localhost:{port}")
    print(f"   http://127.0.0.1:{port}")
    print("")
    print("⚠️  IMPORTANTE:")
    print("   1. Asegúrate de que tu celular esté en la misma red WiFi")
    print("   2. Si ves advertencia de seguridad, haz clic en 'Continuar al sitio'")
    print("   3. Si no carga, verifica el firewall de Windows")
    print("="*50 + "\n")
    
    # Usar HTTP simple (sin SSL) para evitar problemas
    try:
        app.run(host='0.0.0.0', port=port, debug=debug_mode, threaded=True, use_reloader=False)
    except OSError as e:
        if "Address already in use" in str(e) or "address is already in use" in str(e).lower():
            print("\n❌ ERROR: El puerto {} ya está en uso".format(port))
            print("   Cierra otros programas que usen el puerto {}".format(port))
            print("   O cambia el puerto en app.py")
        else:
            print(f"\n❌ ERROR al iniciar servidor: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ ERROR inesperado: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
