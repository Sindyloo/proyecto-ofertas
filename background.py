"""Búsqueda de ofertas en segundo plano.

Un hilo recorre todas las categorías una y otra vez, sin depender de que haya
alguien con la página abierta. Los resultados se guardan en memoria y en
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
# Minutos de descanso entre una vuelta completa y la siguiente
INTERVALO_MINUTOS = float(os.environ.get("INTERVALO_MINUTOS", "20"))
# Segundos de pausa entre categorías (para no saturar a Falabella y evitar 429)
PAUSA_ENTRE_CATEGORIAS = float(os.environ.get("PAUSA_ENTRE_CATEGORIAS", "3"))
# Si una categoría falla (ej. bloqueo 429), esperar esto antes de seguir
PAUSA_TRAS_FALLO = float(os.environ.get("PAUSA_TRAS_FALLO", "120"))

_lock = threading.Lock()
_despertar = threading.Event()
_prioridad = []  # índices pedidos con "Actualizar ahora"
_hilo = None       # hilo buscador
_pid_hilo = None   # proceso donde corre el hilo (tras un fork hay que relanzarlo)
_historial_cargado = False
_cancelar_actual = threading.Event()  # detener la categoría en curso (ya no la quieren)

_estado = {
    "categorias": {},          # nombre -> {categoria, productos, actualizado}
    "en_proceso": None,        # nombre de la categoría que se está buscando
    "en_proceso_numero": None,
    "en_proceso_desde": None,
    "en_proceso_cancelable": False,  # True si es de la vuelta normal (se puede pausar)
    "paginas_hechas": 0,
    "paginas_total": 0,
    "revisadas_en_vuelta": 0,
    "fase": "iniciando",           # iniciando | buscando | descansando
    "proxima_vuelta": None,
    "reinicios_hilo": 0,
    "inicio_vuelta": None,
    "ultima_vuelta_completa": None,
    "vueltas": 0,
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


def _procesar(idx, cancelable=False):
    """Busca una categoría. Devuelve True (bien), False (falló) o "interrumpida"
    (se pausó para atender antes una categoría pedida con "Buscar ahora")."""
    categoria = CATEGORIAS[idx]
    nombre = categoria["name"]
    _cancelar_actual.clear()
    with _lock:
        _estado["en_proceso"] = nombre
        _estado["en_proceso_numero"] = idx + 1
        _estado["en_proceso_desde"] = _ahora()
        _estado["en_proceso_cancelable"] = cancelable
        _estado["paginas_hechas"] = 0
        _estado["paginas_total"] = 0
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
            with _lock:
                previo["intento_fallido"] = _ahora()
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
        print(f"DEBUG: [FONDO] {nombre}: pausada para atender categorías pedidas", file=sys.stderr, flush=True)
        ok = "interrumpida"
    except Exception as e:
        print(f"ERROR: [FONDO] {nombre}: {e}", file=sys.stderr, flush=True)
        ok = False
    finally:
        with _lock:
            _estado["en_proceso"] = None
            _estado["en_proceso_numero"] = None
            _estado["en_proceso_desde"] = None
            _estado["en_proceso_cancelable"] = False
    if ok is False:
        print(f"DEBUG: [FONDO] Pausa de {PAUSA_TRAS_FALLO:g}s tras fallo en {nombre}", file=sys.stderr, flush=True)
        time.sleep(PAUSA_TRAS_FALLO)
    return ok


def _atender_prioridad():
    while True:
        with _lock:
            if not _prioridad:
                return
            idx = _prioridad.pop(0)
        _procesar(idx)


# Segundos de espera tras arrancar antes de empezar a buscar (deja que la web
# arranque y responda primero)
RETRASO_INICIO_SEG = float(os.environ.get("RETRASO_INICIO_SEG", "20"))


def _bucle():
    print(f"DEBUG: [FONDO] Hilo buscador corriendo (pid {os.getpid()})", file=sys.stderr, flush=True)
    with _lock:
        _estado["fase"] = "iniciando"
    # Espera inicial, pero si alguien pide categorías se empieza de inmediato
    _despertar.wait(timeout=RETRASO_INICIO_SEG)
    _despertar.clear()
    while True:
        try:
            # Primero las que nunca se buscaron o llevan más tiempo sin actualizarse
            with _lock:
                orden = sorted(
                    range(len(CATEGORIAS)),
                    key=lambda i: (_estado["categorias"].get(CATEGORIAS[i]["name"]) or {}).get("actualizado") or "",
                )
                _estado["inicio_vuelta"] = _ahora()
                _estado["revisadas_en_vuelta"] = 0
                _estado["fase"] = "buscando"
                _estado["proxima_vuelta"] = None
            for idx in orden:
                _atender_prioridad()
                while _procesar(idx, cancelable=True) == "interrumpida":
                    _atender_prioridad()  # luego se retoma la categoría pausada
                with _lock:
                    _estado["revisadas_en_vuelta"] += 1
                time.sleep(PAUSA_ENTRE_CATEGORIAS)
            with _lock:
                _estado["ultima_vuelta_completa"] = _ahora()
                _estado["vueltas"] += 1
                _estado["inicio_vuelta"] = None
            print(f"DEBUG: [FONDO] Vuelta completa. Siguiente en {INTERVALO_MINUTOS:g} min", file=sys.stderr, flush=True)
            fin = time.time() + INTERVALO_MINUTOS * 60
            with _lock:
                _estado["fase"] = "descansando"
                _estado["proxima_vuelta"] = datetime.fromtimestamp(fin, timezone.utc).isoformat(timespec="seconds")
            while time.time() < fin:
                _despertar.wait(timeout=max(1, fin - time.time()))
                _despertar.clear()
                _atender_prioridad()
        except Exception as e:
            print(f"ERROR: [FONDO] Error en el bucle: {e}", file=sys.stderr, flush=True)
            time.sleep(30)


def _progreso(hechas, total):
    with _lock:
        _estado["paginas_hechas"] = hechas
        _estado["paginas_total"] = total


def _hay_que_pausar():
    # Se detiene si el usuario ya no la quiere, o si es de la vuelta normal y
    # hay categorías pedidas esperando
    if _cancelar_actual.is_set():
        return True
    with _lock:
        return _estado["en_proceso_cancelable"] and bool(_prioridad)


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

    Se llama al importar la app y en cada visita: si el hilo murió, o si quedó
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
    scraper.HOOK_PROGRESO = _progreso
    scraper.HOOK_CANCELAR = _hay_que_pausar
    _hilo.start()
    print(f"DEBUG: [FONDO] Búsqueda en segundo plano {'RELANZADA' if relanzado else 'iniciada'} (pid {pid})", file=sys.stderr, flush=True)


def hilo_vivo():
    return _hilo is not None and _hilo.is_alive() and _pid_hilo == os.getpid()


def _detener_pedida_en_curso(salvo=()):
    """Si lo que se está buscando es una categoría pedida que ya no se quiere,
    detenerla (las de la vuelta normal se dejan seguir)."""
    with _lock:
        num = _estado["en_proceso_numero"]
        pedida = _estado["en_proceso"] is not None and not _estado["en_proceso_cancelable"]
    if pedida and num is not None and (num - 1) not in salvo:
        _cancelar_actual.set()


def limpiar_cola():
    """Vacía la cola de categorías pedidas y detiene la pedida en curso."""
    with _lock:
        _prioridad.clear()
    _detener_pedida_en_curso()


def pedir_actualizacion(indices, reemplazar=False):
    """Pone categorías al frente de la cola. Con reemplazar=True la cola pasa a
    ser exactamente estas (lo que el usuario tiene marcado ahora)."""
    indices = [i for i in indices if 0 <= i < len(CATEGORIAS)]
    with _lock:
        if reemplazar:
            _prioridad.clear()
        for i in indices:
            if i not in _prioridad:
                _prioridad.append(i)
    if reemplazar:
        _detener_pedida_en_curso(salvo=set(indices))
    _despertar.set()


def resumen_estado():
    with _lock:
        actualizadas = [c.get("actualizado") for c in _estado["categorias"].values() if c.get("actualizado")]
        return {
            "total": len(CATEGORIAS),
            "con_datos": len(_estado["categorias"]),
            "en_proceso": _estado["en_proceso"],
            "en_proceso_numero": _estado["en_proceso_numero"],
            "en_proceso_desde": _estado["en_proceso_desde"],
            "fase": _estado["fase"],
            "proxima_vuelta": _estado["proxima_vuelta"],
            "buscador_activo": hilo_vivo(),
            "reinicios_hilo": _estado["reinicios_hilo"],
            "paginas_hechas": _estado["paginas_hechas"],
            "paginas_total": _estado["paginas_total"],
            "revisadas_en_vuelta": _estado["revisadas_en_vuelta"] if _estado["inicio_vuelta"] else None,
            "inicio_vuelta": _estado["inicio_vuelta"],
            "ultima_vuelta_completa": _estado["ultima_vuelta_completa"],
            "ultima_actualizacion": max(actualizadas) if actualizadas else None,
            "en_cola": [CATEGORIAS[i]["name"] for i in _prioridad],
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
