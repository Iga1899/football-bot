"""Проверка без Telegram:
    python cli.py rating epl
    python cli.py predict epl "Arsenal" "Chelsea"
    python cli.py team epl Arsenal
    python cli.py matches epl
    python cli.py value epl
    python cli.py backtest epl
"""
import re
import sys

import service


def plain(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html).replace("&amp;", "&").replace("&#x27;", "'")


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        print(__doc__)
        return
    cmd, league, rest = argv[0], argv[1], argv[2:]
    funcs = {
        "rating": lambda: service.text_rating(league),
        "teams": lambda: service.text_teams(league),
        "team": lambda: service.text_team(league, " ".join(rest)),
        "predict": lambda: service.text_predict(league, rest[0], rest[1]),
        "matches": lambda: service.text_matches(league, 7, False),
        "value": lambda: service.text_matches(league, 7, True),
        "backtest": lambda: service.text_backtest(league),
    }
    if cmd not in funcs:
        print(__doc__)
        return
    try:
        print(plain(funcs[cmd]()))
    except service.UserError as exc:
        print("Ошибка:", plain(str(exc)))


if __name__ == "__main__":
    main(sys.argv[1:])
