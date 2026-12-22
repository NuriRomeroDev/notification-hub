"""Consulta y reprocesa entregas muertas.

python -m notification_hub.entrypoints.dlq list [--channel slack]
python -m notification_hub.entrypoints.dlq replay (--id ID | --channel slack | --all)
"""

import argparse
import json
from collections.abc import Sequence

from ..infrastructure.mysql_queue import MySQLQueue, connect
from ..infrastructure.settings import HubSettings


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Entregas muertas (DLQ)")
    commands = parser.add_subparsers(dest="command", required=True)
    list_command = commands.add_parser("list", help="muestra las 50 más recientes")
    list_command.add_argument("--channel")
    replay = commands.add_parser("replay", help="reencola las que siguen vigentes")
    target = replay.add_mutually_exclusive_group(required=True)
    target.add_argument("--id")
    target.add_argument("--channel")
    target.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)

    queue = MySQLQueue(connect(HubSettings().database_url))
    if args.command == "list":
        for row in queue.list_dead(args.channel):
            print(json.dumps(row, default=str, ensure_ascii=False))
    else:
        print(f"Entregas reencoladas: {queue.replay_dead(args.channel, args.id)}")


if __name__ == "__main__":
    main()
