"""Start the dashboard and two independent local node processes."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def main():
    port = os.environ.setdefault("DEMO_PORT", "8788")
    url = f"http://127.0.0.1:{port}"
    processes = []
    with tempfile.TemporaryDirectory(prefix="pm-live-") as directory:
        try:
            processes.append(subprocess.Popen([sys.executable, "-m", "services.demonstration"]))
            for i in (1, 2):
                env = os.environ.copy()
                env.pop("PMWALLET_CONFIG_FILE", None)
                env.pop("ALLOCATION_FILE", None)
                env.pop("GENESIS_FILE", None)
                env.update(
                    TELEMETRY_URL=url,
                    TELEMETRY_ID=f"Node {i}",
                    DATABASE_PATH=str(Path(directory) / f"node{i}.db"),
                    HTTP_HOST="127.0.0.1",
                    HTTP_PORT=str(8100 + i),
                    GRPC_HOST="127.0.0.1",
                    GRPC_PORT=str(5200 + i),
                    MINING_HOST="127.0.0.1",
                    MINING_PORT=str(5300 + i),
                    LOCAL_SHARD_PORT=str(5400 + i),
                    P2P_HOST="127.0.0.1",
                    P2P_PORT=str(6100 + i),
                    P2P_ADVERTISE="127.0.0.1",
                    P2P_SEEDS="127.0.0.1:6101" if i == 2 else "",
                    GENESIS_DIFFICULTY_BITS="8",
                )
                processes.append(subprocess.Popen([sys.executable, "-m", "node"], env=env))
            print(url + "/#nodes", flush=True)
            while all(p.poll() is None for p in processes):
                time.sleep(0.5)
            raise SystemExit("Один из процессов завершился. Проверьте логи и занятые порты.")
        except KeyboardInterrupt:
            pass
        finally:
            for process in processes:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
            for process in processes:
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    main()
