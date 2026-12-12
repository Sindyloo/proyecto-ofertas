# Configuración de Gunicorn para evitar timeouts en producción
import multiprocessing

# UN solo worker: la búsqueda en segundo plano vive dentro del proceso y no debe
# duplicarse (dos workers = dos buscadores pisándose el historial). Los "threads"
# de abajo permiten atender varias visitas a la vez.
workers = 1

# Con worker "gthread" el timeout NO limita la duración de una petición (el hilo
# principal sigue avisando que está vivo), así que el stream SSE puede durar lo
# que haga falta. Con "sync" el worker se mataba a los 300 s y cortaba la carga.
timeout = 120

# Timeout para mantener conexiones vivas
keepalive = 5

# Logging
accesslog = "-"  # stdout
errorlog = "-"   # stderr
loglevel = "info"

# Worker class: gthread permite streams largos y varias conexiones por worker
worker_class = "gthread"
threads = 8

# Sin preload: el hilo de búsqueda debe arrancar dentro del worker, no en el
# proceso maestro (los hilos no sobreviven al fork)
preload_app = False

# Sin reciclado periódico: reiniciar el worker cortaría la búsqueda en curso
max_requests = 0

