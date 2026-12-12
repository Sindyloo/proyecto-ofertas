"""Búsqueda de ofertas en segundo plano.

El servidor mantiene al día SOLO las categorías que el usuario eligió
("vigiladas"), sin depender de que haya alguien con la página abierta.
Cada vez busca la vigilada que lleva más tiempo sin revisarse (primero las que
nunca se buscaron); cuando todas están al día, descansa hasta que alguna
vuelva a necesitar revisión. Los resultados se guardan en memoria y en
historial_ofertas.json; la página solo lee lo último guardado.
"""
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone

import scraper
from scraper import CATEGORIAS, BusquedaInterrumpida, obtener_ofertas_por_categoria

HISTORIAL_FILE = "historial_ofertas.json"
VIGILADAS_FILE = "vigiladas.json"
# Cada cuántos minutos se vuelve a revisar una categoría elegida
INTERVALO_MINUTOS = float(os.environ.get("INTERVALO_MINUTOS", "20"))
# Segundos de pausa entre categorías (para no saturar a Falabella y evitar 429)
PAUSA_ENTRE_CATEGORIAS = float(os.environ.get("PAUSA_ENTRE_CATEGORIAS", "3"))
# Si una categoría falla (ej. bloqueo 429), esperar esto antes de seguir
PAUSA_TRAS_FALLO = float(os.environ.get("PAUSA_TRAS_FALLO", "60"))

_lock = threading.Lock()
_despertar = threading.Event()        # hay algo nuevo que hacer
_cancelar_actual = threading.Event()  # dejar YA la categoría en curso
_vigiladas = []    # índices que el usuario eligió (lo único que se busca)
_forzadas = []     # índices a re-buscar ya ("Volver a buscar ahora")
_intentos = {}     # nombre -> último intento (para no insistir en una que falla)
_hilo = None       # hilo buscador
_pid_hilo = None   # proceso donde corre el hilo (tras un fork hay que relanzarlo)
_historial_cargado = False

_estado = {
    "categorias": {},          # nombre -> {categoria, productos, actualizado}
    "en_proceso": None,        # nombre de la categoría que se está buscando
    "en_proceso_numero": None,
    "en_proceso_desde": None,
    "paginas_hechas": 0,
    "paginas_total": 0,
    "fase": "iniciando",       # iniciando | buscando | al_dia | sin_categorias
    "proxima_revision": None,
    "reinicios_hilo": 0,
}


def _ahora():
    # En UTC con zona horaria: Render corre en UTC y el navegador la pasa a hora de Perú
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def comparar_productos(productos_actuales, productos_anteriores_dict):
    """Marca productos nuevos y los que bajaron de precio respecto a la vuelta anterior."""
    productos_anteriores_dict = productos_anteriores_dict or {}
    for producto in productos_actuales:
        url = producto.get("url", "")
        if not url:
            continue
        anterior = productos_anteriores_dict.get(url)
        if not anterior:
            producto["producto_nuevo"] = True
            continue
        try:
            precio_actual = producto.get("precio", "")
            if precio_actual.startswith("S/ "):
                actual = float(precio_actual.replace("S/ ", "").replace(",", ""))
                ant_str = (anterior.get("precio") or "0").replace("S/ ", "").replace(",", "")
                ant = float(ant_str) if ant_str else 0
                if actual < ant or producto.get("descuento_num", 0) > anterior.get("descuento_num", 0):
                    producto["bajo_precio"] = True
                    producto["precio_anterior"] = anterior.get("precio", "")
                    producto["descuento_anterior"] = anterior.get("descuento", "")
        except (ValueError, TypeError, AttributeError):
            pass


def _cargar_historial():
    if not os.path.exists(HISTORIAL_FILE):
        return
    try:
        with open(HISTORIAL_FILE, "r", encoding="utf-8") as f:
            datos = json.load(f)
    except Exception as e:
        print(f"ERROR: [FONDO] No se pudo leer el historial: {e}", file=sys.stderr, flush=True)
        return
    fecha = datos.get("fecha")
    nombres = {c.get("name") for c in CATEGORIAS}
    for c in datos.get("categorias", []):
        nombre = c.get("categoria")
        if nombre in nombres and (c.get("productos") or c.get("actualizado")):
            _estado["categorias"][nombre] = {
                "categoria": nombre,
                "productos": c.get("productos", []),
                "actualizado": c.get("actualizado") or fecha,
            }


def _guardar_historial():
    with _lock:
        categorias = [
            _estado["categorias"][c["name"]]
            for c in CATEGORIAS if c["name"] in _estado["categorias"]
        ]
        datos = {"fecha": _ahora(), "categorias": categorias}
    try:
        tmp = HISTORIAL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(datos, f, ensure_ascii=False)
        # En Windows el reemplazo puede fallar si otro programa (antivirus,
        # indexador) tiene el archivo abierto un instante: reintentar
        for intento in range(5):
            try:
                os.replace(tmp, HISTORIAL_FILE)
                break
            except PermissionError:
                if intento == 4:
                    raise
                time.sleep(0.5)
    except Exception as e:
        print(f"ERROR: [FONDO] No se pudo guardar el historial: {e}", file=sys.stderr, flush=True)


def _procesar(idx):
    """Busca una categoría. Devuelve True (bien), False (falló) o
    "interrumpida" (el usuario la desmarcó o pidió otra antes)."""
    categoria = CATEGORIAS[idx]
    nombre = categoria["name"]
    _cancelar_actual.clear()
    with _lock:
        _estado["en_proceso"] = nombre
        _estado["en_proceso_numero"] = idx + 1
        _estado["en_proceso_desde"] = _ahora()
        _estado["paginas_hechas"] = 0
        _estado["paginas_total"] = 0
        _estado["fase"] = "buscando"
        anteriores = {}
        for c in _estado["categorias"].values():
            for p in c.get("productos", []):
                if p.get("url"):
                    anteriores[p["url"]] = p
        previo = _estado["categorias"].get(nombre)
    print(f"DEBUG: [FONDO] Buscando {idx + 1}/{len(CATEGORIAS)}: {nombre}", file=sys.stderr, flush=True)
    t = time.time()
    ok = True
    try:
        resultado = obtener_ofertas_por_categoria(categoria)
        if resultado.get("error"):
            raise RuntimeError(resultado["error"])
        productos = resultado.get("productos", [])
        # Si ahora no vino nada pero antes sí había ofertas, lo más probable es un
        # bloqueo temporal de Falabella (429): se conservan las ofertas anteriores.
        if not productos and previo and previo.get("productos"):
            print(f"DEBUG: [FONDO] {nombre}: 0 resultados, se conservan los anteriores", file=sys.stderr, flush=True)
            ok = False
        else:
            comparar_productos(productos, anteriores)
            with _lock:
                _estado["categorias"][nombre] = {
                    "categoria": nombre,
                    "productos": productos,
                    "actualizado": _ahora(),
                }
            _guardar_historial()
        print(f"DEBUG: [FONDO] {nombre}: {len(productos)} ofertas en {time.time() - t:.0f}s", file=sys.stderr, flush=True)
    except BusquedaInterrumpida:
        print(f"DEBUG: [FONDO] {nombre}: detenida (el usuario cambió su selección)", file=sys.stderr, flush=True)
        ok = "interrumpida"
    except Exception as e:
        print(f"ERROR: [FONDO] {nombre}: {e}", file=sys.stderr, flush=True)
        ok = False
    finally:
        with _lock:
            _intentos[nombre] = _ahora()
            _estado["en_proceso"] = None
            _estado["en_proceso_numero"] = None
            _estado["en_proceso_desde"] = None
    if ok is False:
        print(f"DEBUG: [FONDO] Pausa de {PAUSA_TRAS_FALLO:g}s tras fallo en {nombre}", file=sys.stderr, flush=True)
        _despertar.wait(timeout=PAUSA_TRAS_FALLO)  # se corta si el usuario pide algo
    return ok


def _a_fecha(iso):
    try:
        d = datetime.fromisoformat(iso)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _antiguedad_clave(i):
    """Fecha de la última revisión (o intento) de la categoría; "" si nunca."""
    nombre = CATEGORIAS[i]["name"]
    act = (_estado["categorias"].get(nombre) or {}).get("actualizado") or ""
    return max(act, _intentos.get(nombre) or "")


def _pendientes():
    """Vigiladas que necesitan revisión, de la más urgente a la menos.
    (Llamar con _lock tomado.)"""
    limite = time.time() - INTERVALO_MINUTOS * 60
    salida = []
    for i in sorted(_vigiladas, key=_antiguedad_clave):
        d = _a_fecha(_antiguedad_clave(i))
        if d is None or d.timestamp() <= limite:
            salida.append(i)
    return salida


def _siguiente():
    """Elige qué buscar: primero las forzadas, luego la vigilada más urgente.
    Devuelve (indice, None) o (None, segundos_a_esperar)."""
    with _lock:
        if _forzadas:
            return _forzadas.pop(0), None
        if not _vigiladas:
            _estado["fase"] = "sin_categorias"
            _estado["proxima_revision"] = None
            return None, None
        pend = _pendientes()
        if pend:
            return pend[0], None
        # Todas al día: esperar hasta que la más antigua necesite revisión
        mas_antigua = min(_a_fecha(_antiguedad_clave(i)).timestamp() for i in _vigiladas)
        proxima = mas_antigua + INTERVALO_MINUTOS * 60
        _estado["fase"] = "al_dia"
        _estado["proxima_revision"] = datetime.fromtimestamp(proxima, timezone.utc).isoformat(timespec="seconds")
        return None, max(5, proxima - time.time())


# Segundos de espera tras arrancar antes de empezar a buscar (deja que la web
# arranque y responda primero; si el usuario elige categorías se empieza ya)
RETRASO_INICIO_SEG = float(os.environ.get("RETRASO_INICIO_SEG", "10"))


def _bucle():
    print(f"DEBUG: [FONDO] Hilo buscador corriendo (pid {os.getpid()})", file=sys.stderr, flush=True)
    _despertar.wait(timeout=RETRASO_INICIO_SEG)
    while True:
        try:
            _despertar.clear()
            idx, espera = _siguiente()
            if idx is None:
                _despertar.wait(timeout=espera)  # None = hasta que el usuario elija
                continue
            _procesar(idx)
            _despertar.wait(timeout=PAUSA_ENTRE_CATEGORIAS)
        except Exception as e:
            print(f"ERROR: [FONDO] Error en el bucle: {e}", file=sys.stderr, flush=True)
            time.sleep(30)


def _progreso(hechas, total):
    with _lock:
        _estado["paginas_hechas"] = hechas
        _estado["paginas_total"] = total


def _hay_que_pausar():
    # Se deja la categoría en curso si el usuario la desmarcó o pidió otra ya
    return _cancelar_actual.is_set()


_candado = None  # archivo bloqueado por el proceso que busca


def _tomar_candado():
    """Solo UN proceso puede buscar. En Linux (Render) se usa un candado de
    archivo; si otro proceso ya lo tiene, este no lanza su buscador."""
    global _candado
    if _candado is not None:
        return True
    try:
        import fcntl
    except ImportError:
        return True  # Windows (uso local): un solo proceso, no hace falta
    f = open("/tmp/buscador_ofertas.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _candado = f
    return True


def iniciar():
    """Arranca el hilo buscador si no está corriendo en ESTE proceso.

    Se llama en cada visita: si el hilo murió, o si quedó
    en otro proceso (por ejemplo gunicorn con --preload, que arranca la app en
    el proceso maestro y luego crea el worker), se vuelve a lanzar aquí."""
    global _hilo, _pid_hilo, _historial_cargado
    pid = os.getpid()
    with _lock:
        if _hilo is not None and _hilo.is_alive() and _pid_hilo == pid:
            return
        if not _tomar_candado():
            return  # otro proceso ya está buscando
        relanzado = _hilo is not None
        cargar = not _historial_cargado
        _historial_cargado = True
        _pid_hilo = pid
        _hilo = threading.Thread(target=_bucle, name="buscador-ofertas", daemon=True)
        if relanzado:
            _estado["reinicios_hilo"] += 1
    if cargar:
        _cargar_historial()
        with _lock:
            _cargar_vigiladas()
    scraper.HOOK_PROGRESO = _progreso
    scraper.HOOK_CANCELAR = _hay_que_pausar
    _hilo.start()
    print(f"DEBUG: [FONDO] Búsqueda en segundo plano {'RELANZADA' if relanzado else 'iniciada'} (pid {pid})", file=sys.stderr, flush=True)


def hilo_vivo():
    return _hilo is not None and _hilo.is_alive() and _pid_hilo == os.getpid()


def _guardar_vigiladas():
    try:
        with open(VIGILADAS_FILE, "w", encoding="utf-8") as f:
            json.dump([CATEGORIAS[i]["name"] for i in _vigiladas], f, ensure_ascii=False)
    except Exception as e:
        print(f"ERROR: [FONDO] No se pudo guardar la selección: {e}", file=sys.stderr, flush=True)


def _cargar_vigiladas():
    try:
        with open(VIGILADAS_FILE, "r", encoding="utf-8") as f:
            nombres = json.load(f)
    except Exception:
        return
    indice = {c["name"]: i for i, c in enumerate(CATEGORIAS)}
    _vigiladas[:] = [indice[n] for n in nombres if n in indice]


def vigilar(indices):
    """La selección del usuario pasa a ser lo ÚNICO que el servidor busca.
    Si lo que se está buscando ya no está elegido, se deja al instante."""
    indices = [i for i in dict.fromkeys(indices) if 0 <= i < len(CATEGORIAS)]
    with _lock:
        _vigiladas[:] = indices
        _forzadas[:] = [i for i in _forzadas if i in indices]
        num = _estado["en_proceso_numero"]
        _guardar_vigiladas()
    if num is not None and (num - 1) not in indices:
        _cancelar_actual.set()
    _despertar.set()


def forzar(indices):
    """Volver a buscar ya estas categorías aunque estén al día."""
    indices = [i for i in dict.fromkeys(indices) if 0 <= i < len(CATEGORIAS)]
    with _lock:
        for i in indices:
            if i not in _vigiladas:
                _vigiladas.append(i)
        _forzadas[:] = indices
        num = _estado["en_proceso_numero"]
        _guardar_vigiladas()
    if num is not None and (num - 1) not in indices:
        _cancelar_actual.set()
    _despertar.set()


def limpiar():
    """No buscar nada (hasta que el usuario vuelva a elegir)."""
    vigilar([])


def resumen_estado():
    with _lock:
        pend = [CATEGORIAS[i]["name"] for i in _pendientes()]
        if _estado["en_proceso"] in pend:
            pend.remove(_estado["en_proceso"])
        for i in reversed(_forzadas):
            n = CATEGORIAS[i]["name"]
            if n in pend:
                pend.remove(n)
            pend.insert(0, n)
        return {
            "total": len(CATEGORIAS),
            "vigiladas": [CATEGORIAS[i]["name"] for i in _vigiladas],
            "en_proceso": _estado["en_proceso"],
            "en_proceso_numero": _estado["en_proceso_numero"],
            "en_proceso_desde": _estado["en_proceso_desde"],
            "paginas_hechas": _estado["paginas_hechas"],
            "paginas_total": _estado["paginas_total"],
            "fase": _estado["fase"],
            "proxima_revision": _estado["proxima_revision"],
            "por_buscar": pend,
            "buscador_activo": hilo_vivo(),
            "reinicios_hilo": _estado["reinicios_hilo"],
            "servidor_ahora": _ahora(),
        }


def obtener_categorias(indices, desde=None, descuento_minimo=0):
    """Devuelve las categorías pedidas; con 'desde' solo las actualizadas después
    y con 'descuento_minimo' solo los productos con al menos ese descuento."""
    salida = []
    with _lock:
        for i in indices:
            if not 0 <= i < len(CATEGORIAS):
                continue
            nombre = CATEGORIAS[i]["name"]
            c = _estado["categorias"].get(nombre)
            if desde and (not c or (c.get("actualizado") or "") <= desde):
                continue
            salida.append({
                "numero": i + 1,
                "categoria": nombre,
                "productos": [
                    p for p in (c["productos"] if c else [])
                    if (p.get("descuento_num") or 0) >= descuento_minimo
                ],
                "actualizado": c.get("actualizado") if c else None,
                "pendiente": c is None,
                "buscando": _estado["en_proceso"] == nombre,
            })
    return salida
