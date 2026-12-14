"""CLI: python -m streamarr.play --imdb tt4574334 --season 5 --episode 1 \
--title "Stranger Things" --tvdb 299250 [--dry-run]

Starts the end-to-end play flow and prints the result as JSON.
--dry-run reports what would happen without adding torrents, writing
.strm files, or requesting anything in Sonarr/Radarr.
"""

import argparse
import json

from .service import Player, PlayError


def main():
    parser = argparse.ArgumentParser(description="Streamarr: play it now")
    parser.add_argument("--imdb", required=True)
    parser.add_argument("--season", type=int, default=None)
    parser.add_argument("--episode", type=int, default=None)
    parser.add_argument("--title", required=True)
    parser.add_argument("--tvdb", type=int, default=None,
                        help="TVDB id (episodes)")
    parser.add_argument("--tmdb", type=int, default=None,
                        help="TMDB id (movies)")
    parser.add_argument("--movie", action="store_true")
    parser.add_argument("--wait", type=int, default=120,
                        help="seconds to wait for streamable")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    player = Player()
    try:
        if args.movie:
            if args.tmdb is None:
                parser.error("movies need --tmdb")
            result = player.play_movie(args.imdb, args.title, args.tmdb,
                                       wait_seconds=args.wait,
                                       dry_run=args.dry_run)
        else:
            if args.season is None or args.episode is None or args.tvdb is None:
                parser.error("episodes need --season, --episode and --tvdb")
            result = player.play_episode(args.imdb, args.season, args.episode,
                                         args.title, args.tvdb,
                                         wait_seconds=args.wait,
                                         dry_run=args.dry_run)
    except PlayError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        raise SystemExit(1)
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
