import logging
import signal
import threading

from ..application.worker import ChannelWorker
from ..channels import select_channels
from ..infrastructure.logs import setup_logging
from ..infrastructure.mysql_queue import MySQLQueue, connect
from ..infrastructure.settings import HubSettings


def main() -> None:
    setup_logging()
    settings = HubSettings()
    queue = MySQLQueue(connect(settings.database_url))
    # Crear los canales aquí hace que falte lo que falte, falle al arrancar.
    channels = [channel() for channel in select_channels(settings.enabled_channels).values()]

    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())

    threads = [
        threading.Thread(target=ChannelWorker(channel, queue, stop).run, name=channel.name)
        for channel in channels
    ]
    for thread in threads:
        thread.start()
    logging.getLogger(__name__).info(
        "worker_started", extra={"channels": [channel.name for channel in channels]}
    )
    for thread in threads:
        thread.join()  # al detenerse, cada hilo termina los envíos en curso


if __name__ == "__main__":
    main()
