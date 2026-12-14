"""CLI: python -m streamarr --imdb tt4574334 --season 5 --episode 1 [--title "..."]
Prints the ranked stream list as a JSON array. Add --movie for movies."""

import argparse
import json

from .resolver import auto_pick, resolve_episode, resolve_movie


def main():
    parser = argparse.ArgumentParser(description="Resolve torrent streams")
    parser.add_argument("--imdb", required=True, help="IMDb id, e.g. tt4574334")
    parser.add_argument("--season", type=int, default=None)
    parser.add_argument("--episode", type=int, default=None)
    parser.add_argument("--title", default=None,
                        help="Show/movie title (indexers search by title; required)")
    parser.add_argument("--movie", action="store_true",
                        help="Resolve a movie instead of an episode")
    args = parser.parse_args()
    if args.movie:
        streams = resolve_movie(args.imdb, args.title)
    else:
        if args.season is None or args.episode is None:
            parser.error("episodes need --season and --episode")
        streams = resolve_episode(args.imdb, args.season, args.episode, args.title)
    print(json.dumps(streams, indent=2))
    pick = auto_pick(streams)
    if pick:
        print(f"\nauto-pick: {pick['name']} "
              f"({pick['resolution']}, {pick['seeders']} seeders)")


if __name__ == "__main__":
    main()
