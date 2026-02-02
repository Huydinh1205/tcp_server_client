from __future__ import annotations

import argparse
import socket
import threading
from typing import Optional, Tuple, List


def _send_line(sock_file, text: str) -> None:
    sock_file.write((text + "\n").encode("utf-8"))
    sock_file.flush()


def _recv_line(sock_file) -> Optional[str]:
    raw = sock_file.readline()
    if not raw:
        return None
    return raw.decode("utf-8", errors="replace").strip()


def parse_schedule(schedule: str) -> List[Tuple[int, float]]:
    """
    Parse schedule string like:
        "0:5,50:5,100:5,200:5"
    into:
        [(0, 5.0), (50, 5.0), (100, 5.0), (200, 5.0)]
    """
    items: List[Tuple[int, float]] = []
    if not schedule.strip():
        return items

    for chunk in schedule.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" not in chunk:
            raise ValueError(f"Invalid schedule item '{chunk}'. Expected 'latency:seconds'.")
        lat_s, sec_s = chunk.split(":", 1)
        lat = int(lat_s.strip())
        sec = float(sec_s.strip())
        if lat < 0 or sec <= 0:
            raise ValueError(f"Invalid schedule values in '{chunk}'.")
        items.append((lat, sec))
    return items


DEFAULT_START_SCHEDULE = "0:5,50:5,100:5,200:5"


class CommandChannel:
    """
    Thread-safe request/response channel over one TCP connection.
    Ensures schedule thread and interactive thread won't interleave send/recv.
    """
    def __init__(self, sock_file):
        self.sock_file = sock_file
        self._lock = threading.Lock()

    def send_cmd(self, cmd: str) -> str:
        with self._lock:
            _send_line(self.sock_file, cmd)
            resp = _recv_line(self.sock_file)
            if resp is None:
                raise ConnectionError("Server disconnected.")
            return resp


class ScheduleRunner:
    """
    Runs SET_LATENCY schedule in a background thread.
    """
    def __init__(self, chan: CommandChannel):
        self.chan = chan
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, schedule_items: List[Tuple[int, float]], loop: bool = True) -> None:
        if not schedule_items:
            raise ValueError("Schedule is empty.")
        if self.running():
            print("[tcp_client] Schedule already running. Type 'stop' first.")
            return

        self._stop_evt.clear()

        def _worker():
            print("[tcp_client] Schedule mode started.")
            print("[tcp_client] Schedule items:", schedule_items)
            print("[tcp_client] Type 'stop' to stop schedule.\n")
            try:
                while not self._stop_evt.is_set():
                    for lat_ms, duration_sec in schedule_items:
                        if self._stop_evt.is_set():
                            break
                        resp = self.chan.send_cmd(f"SET_LATENCY {lat_ms}")
                        print(f"[tcp_client] SET_LATENCY {lat_ms} -> {resp}")
                        if self._stop_evt.wait(duration_sec):
                            break
                    if not loop:
                        break
            except Exception as e:
                print(f"[tcp_client] Schedule thread error: {e}")
            print("[tcp_client] Schedule stopped.\n")

        self._thread = threading.Thread(target=_worker, name="schedule-runner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self.running():
            print("[tcp_client] Schedule is not running.")
            return
        self._stop_evt.set()
        self._thread.join(timeout=2.0)


def _connect(server: Tuple[str, int], timeout_sec: float) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout_sec)
    s.connect(server)
    s.settimeout(None)
    return s


def run_client(
    server_host: str,
    server_port: int,
    client_name: str,
    connect_timeout_sec: float,
) -> int:
    server = (server_host, server_port)

    print(f"[tcp_client] Connecting to server: {server_host}:{server_port} ...")
    sock = _connect(server, timeout_sec=connect_timeout_sec)
    with sock:
        sock_file = sock.makefile("rwb")

        _send_line(sock_file, f"HELLO {client_name}")
        print("[tcp_client] Connected. Sent HELLO.")

        chan = CommandChannel(sock_file)
        scheduler = ScheduleRunner(chan)

        print("\n[tcp_client] Commands:")
        print("  set <ms>                -> send SET_LATENCY <ms>")
        print("  start                   -> start looping schedule: 0,50,100,200 (5s each) forever")
        print("  stop                    -> stop schedule + send STOP to server")
        print("  ping                    -> send PING")
        print("  obs <ip> on [match]     -> start OBS recording for one IP (optional match_id)")
        print("  obs <ip> off            -> stop OBS recording for one IP")
        print("  obs all on [match]      -> start OBS recording for all IPs")
        print("  obs all off             -> stop OBS recording for all IPs")
        print("  input on/off            -> control keyboard/mouse trigger on the server")
        print("  quit                    -> stop schedule + send QUIT\n")
        while True:
            try:
                user = input("client> ").strip()
            except EOFError:
                user = "quit"

            if not user:
                continue

            parts = user.split()
            cmd = parts[0].lower()

            if cmd == "set":
                if len(parts) != 2:
                    print("[tcp_client] Usage: set <ms>")
                    continue
                try:
                    ms = int(parts[1])
                    if ms < 0:
                        raise ValueError()
                except ValueError:
                    print("[tcp_client] Latency must be an integer >= 0")
                    continue

                resp = chan.send_cmd(f"SET_LATENCY {ms}")
                print(f"[tcp_server] {resp}")
                continue

            if cmd == "start":
                schedule_items = parse_schedule(DEFAULT_START_SCHEDULE)
                print(f"[tcp_client] Starting schedule loop: {schedule_items}")
                scheduler.start(schedule_items, loop=True)
                continue

            if cmd == "stop":
                scheduler.stop()
                resp = chan.send_cmd("STOP")
                print(f"[tcp_server] {resp}")
                continue

            if cmd == "ping":
                resp = chan.send_cmd("PING")
                print(f"[tcp_server] {resp}")
                continue

            # NEW: OBS CONTROL
            if cmd == "obs":
                if len(parts) < 3:
                    print("[tcp_client] Usage:")
                    print("  obs <ip> on [match_id]")
                    print("  obs <ip> off")
                    print("  obs all on [match_id]")
                    print("  obs all off")
                    continue

                target = parts[1].lower()
                sub = parts[2].lower()

                if target == "all":
                    if sub not in ("on", "off"):
                        print("[tcp_client] Usage: obs all on [match_id]  |  obs all off")
                        continue
                    if sub == "on":
                        match_id = parts[3] if len(parts) >= 4 else ""
                        server_cmd = f"OBS_ON_ALL {match_id}".strip()
                    else:
                        server_cmd = "OBS_OFF_ALL"
                else:
                    ip = parts[1]
                    if sub not in ("on", "off"):
                        print("[tcp_client] Usage: obs <ip> on [match_id]  |  obs <ip> off")
                        continue
                    if sub == "on":
                        match_id = parts[3] if len(parts) >= 4 else ""
                        server_cmd = f"OBS_ON {ip} {match_id}".strip()
                    else:
                        server_cmd = f"OBS_OFF {ip}"

                resp = chan.send_cmd(server_cmd)
                print(f"[tcp_server] {resp}")
                continue

            # NEW: INPUT CONTROL
            if cmd == "input":
                if len(parts) != 2 or parts[1].lower() not in ("on", "off"):
                    print("[tcp_client] Usage: input on|off")
                    continue
                sub = parts[1].lower()
                server_cmd = "INPUT_ON" if sub == "on" else "INPUT_OFF"
                resp = chan.send_cmd(server_cmd)
                print(f"[tcp_server] {resp}")
                continue

            if cmd == "quit":
                scheduler.stop()
                try:
                    resp = chan.send_cmd("QUIT")
                    print(f"[tcp_server] {resp}")
                except Exception as e:
                    print(f"[tcp_client] QUIT failed (server may already be down): {e}")
                return 0

            print("[tcp_client] Unknown command. Use: set/start/stop/ping/quit")


def _cli() -> int:
    p = argparse.ArgumentParser(description="DOTA2 TCP client (controller): connects to server IP and sends commands.")
    p.add_argument("--server-host", default="127.0.0.1", help="Server IP/hostname to connect to")
    p.add_argument("--server-port", type=int, default=5000, help="Server port")
    p.add_argument("--client-name", default=socket.gethostname(), help="Name to identify this controller")
    p.add_argument("--connect-timeout", type=float, default=5.0, help="TCP connect timeout seconds")

    args = p.parse_args()
    return run_client(
        server_host=args.server_host,
        server_port=args.server_port,
        client_name=args.client_name,
        connect_timeout_sec=args.connect_timeout,
    )


if __name__ == "__main__":
    raise SystemExit(_cli())
