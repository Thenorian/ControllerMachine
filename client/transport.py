"""
Conexão persistente com o connector embutido no Simple ERP. O Controller
Machine sempre inicia a conexão de saída (é assim que se contorna CGNAT —
ver documentação) e fica pendurado nela, reconectando sozinho se cair.

Framing: JSON delimitado por '\\n', igual ao lado do connector
(server/connector.py) — precisa ser simétrico dos dois lados.
"""
from __future__ import annotations

import json
import logging
import platform
import socket
import threading
import time
import uuid
from typing import Callable

logger = logging.getLogger("transport")


def mac_address() -> str:
    """Endereço MAC da máquina, formatado como de costume
    (AA:BB:CC:DD:EE:FF). Mandado no `register` (ver connector.py) pra dar
    ao Simple ERP uma referência de "qual máquina física é essa" que não
    muda - hoje só tem o IP da conexão TCP pra isso, e IP muda a cada
    renovação de DHCP (mesma loja, mesmo PDV, "aparecendo" como origem
    diferente toda hora na tela). controller_id (ver catalog.py) já é
    estável e é a identidade de verdade usada pra tudo (autenticação,
    chave no dicionário de clientes conectados) - MAC é só um dado extra
    pra exibição/diagnóstico do lado do Simple ERP, não substitui isso.

    uuid.getnode() é stdlib (sem dependência nova), mas se não conseguir
    achar o MAC de verdade (raro, depende do SO/placa) cai num número
    aleatório de 48 bits, igual a própria documentação do Python avisa -
    não tem como saber à toa que isso aconteceu, então continua sendo "o
    melhor que dá pra obter sem biblioteca extra."""
    node = uuid.getnode()
    return ":".join(f"{(node >> deslocamento) & 0xFF:02x}" for deslocamento in range(40, -8, -8))

# Sem isso, um socket.recv() bloqueado fica esperando pra sempre se o lado
# de lá some sem mandar um FIN/RST (ex.: `docker rm -f` no deploy do Simple
# ERP mata o processo, mas nem sempre o RST chega no cliente por causa da
# rede/NAT no meio do caminho) - o cliente ficava com uma conexão zumbi,
# achando que ainda tava tudo bem, e só reconectava se alguém clicasse
# "Salvar e reconectar" na tela (que força fechar o socket na unha). Com
# keepalive, o próprio SO detecta a conexão morta e devolve erro no recv(),
# que já cai no loop de reconexão que já existia (_connect_loop).
_KEEPALIVE_IDLE_SECONDS = 10   # começa a sondar depois de 10s sem tráfego
_KEEPALIVE_INTERVAL_SECONDS = 5  # intervalo entre sondas
_KEEPALIVE_PROBES = 3          # desiste (recv() erra) depois de 3 sondas sem resposta


# O servidor (Simple ERP) manda um "ping" de tempos em tempos para cada loja que
# ele conhece, e avisa o intervalo na resposta do registro. Ficar 3 intervalos
# sem receber nada quer dizer uma de duas coisas: a ligação morreu no caminho
# (mesmo que o Windows ache que está tudo certo) ou o servidor esqueceu esta
# loja e mostra a impressora como "offline". Nos dois casos reconecta sozinho,
# sem ninguém precisar clicar em "Salvar e reconectar".
_MISSED_PINGS_BEFORE_RECONNECT = 3
# Servidor que manda ping mas não avisa o intervalo (pinga a cada 60s): só
# depois do primeiro ping, com folga de 3 minutos.
_SILENCE_LIMIT_FOR_SERVER_WITHOUT_INTERVAL_SECONDS = 180

# Abrir a conexão e receber a resposta do registro não podem esperar para
# sempre: se o servidor aceitar a conexão e não responder, a loja ficaria
# parada "tentando conectar" até alguém mexer.
_CONNECT_TIMEOUT_SECONDS = 15
_REGISTER_ANSWER_TIMEOUT_SECONDS = 30


def _enable_keepalive(conn: socket.socket) -> None:
    """Liga TCP keepalive multiplataforma - a sintonia fina (idle/interval/
    count) é Linux/macOS; no Windows entra via ioctl com outra API. Tudo
    dentro de try/except porque keepalive é uma otimização de detecção, não
    algo que deveria derrubar a conexão se a plataforma não suportar algum
    dos parâmetros."""
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        logger.warning("Não foi possível ligar SO_KEEPALIVE nesse socket")
        return

    system = platform.system()
    try:
        if system == "Windows":
            # SIO_KEEPALIVE_VALS: (on/off, idle_ms, interval_ms) - Windows não
            # tem um equivalente direto a TCP_KEEPCNT, só idle e interval.
            conn.ioctl(socket.SIO_KEEPALIVE_VALS, (
                1, _KEEPALIVE_IDLE_SECONDS * 1000, _KEEPALIVE_INTERVAL_SECONDS * 1000
            ))
        elif system in ("Linux", "Darwin") and hasattr(socket, "TCP_KEEPIDLE"):
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, _KEEPALIVE_IDLE_SECONDS)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _KEEPALIVE_INTERVAL_SECONDS)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, _KEEPALIVE_PROBES)
        elif system == "Darwin" and hasattr(socket, "TCP_KEEPALIVE"):
            # macOS mais antigo só tem o parâmetro combinado TCP_KEEPALIVE.
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, _KEEPALIVE_IDLE_SECONDS)
    except OSError:
        logger.warning(f"SO_KEEPALIVE ligado, mas não deu pra ajustar os tempos em {system}")


class ControllerTransport:
    def __init__(self, host: str, port: int, controller_id: str, secret: str,
                 announce_payload: Callable[[], dict], on_job: Callable[[dict], dict]):
        """
        announce_payload: callable() -> dict — chamado a cada (re)conexão pra
            pegar o catálogo de dispositivos atual (via DeviceCatalog.to_announce_payload).
        on_job: callable(job: dict) -> dict — processa o job recebido e
            devolve {"status": "done"|"error", "message": "..."} pra virar o ack.
        """
        self.host = host
        self.port = port
        self.controller_id = controller_id
        self.secret = secret
        self.announce_payload = announce_payload
        self.on_job = on_job

        self.running = False
        self.connected = False
        self.server_reachable = False  # TCP conectou (mesmo que o registro seja recusado depois)
        self.last_error: str | None = None  # motivo da última recusa de registro, se houver
        self._conn: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._retry_delay = 5
        self._max_retry_delay = 60
        self._wake_event = threading.Event()
        # A conexão manda mensagens de duas threads (a da conexão e a da janela,
        # ao mudar dispositivos). Sem a trava, duas mensagens podiam sair
        # misturadas e o servidor derrubava a conexão.
        self._send_lock = threading.Lock()
        self.last_job_at: float | None = None  # quando chegou o último trabalho (impressão, balança)

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._connect_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.running = False
        self.connected = False
        if self._conn:
            try:
                self._conn.close()
            except OSError:
                pass

    def point_to(self, host: str, port: int) -> None:
        """Aponta pra outro servidor e força reconexão imediata (não espera
        o backoff de retry) — usado quando o usuário troca host/porta na
        janela e clica em salvar."""
        self.host = host
        self.port = port
        self._force_reconnect()

    def _force_reconnect(self) -> None:
        if self._conn:
            try:
                self._conn.close()
            except OSError:
                pass
        self._wake_event.set()

    def notify_catalog_changed(self) -> None:
        """Chamar depois de adicionar/remover/renomear um dispositivo
        localmente — reenvia o catálogo pro connector sem precisar reconectar."""
        if self.connected and self._conn:
            self._send({"type": "device_catalog", "devices": self.announce_payload()})

    def send_device_status(self, device_id: str, status: dict) -> None:
        if self.connected and self._conn:
            self._send({"type": "device_status", "device_id": device_id, "status": status})

    # ------------------------------------------------------------------ #

    def _connect_loop(self) -> None:
        delay = self._retry_delay
        while self.running:
            self.server_reachable = False
            try:
                self._conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self._conn.settimeout(_CONNECT_TIMEOUT_SECONDS)
                self._conn.connect((self.host, self.port))
                _enable_keepalive(self._conn)
                self._conn.settimeout(_REGISTER_ANSWER_TIMEOUT_SECONDS)
                self.server_reachable = True  # TCP ok — mesmo que o registro falhe a seguir

                self._send({
                    "type": "register",
                    "controller_id": self.controller_id,
                    "secret": self.secret,
                    "mac_address": mac_address(),
                    "devices": self.announce_payload(),
                })

                buffer, msg = self._read_message(b"")
                if not msg or msg.get("status") != "ok":
                    self.last_error = (msg or {}).get("message") or "registro recusado"
                    raise ConnectionError(f"registro recusado: {msg}")

                self.last_error = None
                # Registrado. Servidor que manda ping avisa na resposta do
                # registro: o limite de silêncio vale desde já. Servidor antigo
                # não avisa: espera sem prazo, até um ping chegar.
                ping_every_seconds = msg.get("ping_every_seconds")
                if ping_every_seconds:
                    silence_limit = ping_every_seconds * _MISSED_PINGS_BEFORE_RECONNECT
                    self._conn.settimeout(silence_limit)
                else:
                    silence_limit = _SILENCE_LIMIT_FOR_SERVER_WITHOUT_INTERVAL_SECONDS
                    self._conn.settimeout(None)
                logger.info("Conectado e registrado no connector")
                self.connected = True
                delay = self._retry_delay  # reseta o backoff após sucesso

                while self.running:
                    buffer, msg = self._read_message(buffer)
                    if msg is None:
                        raise ConnectionError("conexão encerrada pelo servidor")
                    if msg.get("type") == "ping":
                        self._conn.settimeout(silence_limit)
                        continue
                    if msg:
                        self._dispatch(msg)

            except socket.timeout:
                logger.warning("Servidor ficou em silêncio além do limite: reconectando")
            except (OSError, ConnectionError, json.JSONDecodeError) as err:
                logger.warning(f"Falha na conexão: {err}")
            except Exception:
                # Qualquer outro erro não pode matar a thread de conexão: sem ela a
                # loja fica offline para sempre, até alguém reabrir o programa.
                logger.exception("Erro inesperado na conexão")
            finally:
                self.connected = False
                if self._conn:
                    try:
                        self._conn.close()
                    except OSError:
                        pass
                    self._conn = None

            if not self.running:
                break
            logger.info(f"Reconectando em {delay}s...")
            woke_early = self._wake_event.wait(delay)
            if woke_early:
                self._wake_event.clear()
                delay = self._retry_delay  # troca de servidor não deve herdar backoff acumulado
            else:
                delay = min(delay * 2, self._max_retry_delay)

    def _dispatch(self, msg: dict) -> None:
        if msg.get("type") != "job":
            return
        self.last_job_at = time.time()
        job_id = msg.get("job_id")
        try:
            result = self.on_job(msg)
        except Exception as err:
            logger.exception("Erro processando job")
            result = {"status": "error", "message": str(err)}

        self._send({
            "type": "job_ack",
            "job_id": job_id,
            "status": result.get("status", "error"),
            "message": result.get("message"),
        })

    def _send(self, obj: dict) -> None:
        conn = self._conn
        if not conn:
            return
        with self._send_lock:
            conn.sendall((json.dumps(obj) + "\n").encode("utf-8"))

    def _read_message(self, buffer: bytes):
        while b"\n" not in buffer:
            chunk = self._conn.recv(4096)
            if not chunk:
                return buffer, None
            buffer += chunk
        line, _, buffer = buffer.partition(b"\n")
        if not line.strip():
            return buffer, {}
        return buffer, json.loads(line.decode("utf-8"))
