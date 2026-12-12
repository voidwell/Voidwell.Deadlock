#!/usr/bin/env python3
"""Loads the Deadlock API data dump (match_player Parquet files) into the app's TimescaleDB tables.

For each file in the dump manifest that has not been loaded yet, the script
  1. downloads the file,
  2. uses DuckDB to keep Normal-mode ranked and unranked matches and flatten them into four CSV files
     (match, match_player, match_player_item, match_player_stat),
  3. copies them into Postgres in committed slices, skipping matches that are already loaded, and records the file in
     ingest_file so a re-run skips it.

The dump host rebuilds partitions under new file names, so a name alone doesn't tell whether a file's rows are loaded. A
partition's base file holds the rows ingested up to the time in its name, and residual and delta files hold the rows ingested
in a time window across all partitions. Once a partition's base file is loaded, its rebuilds are skipped for as long as the
residual and delta files loaded since cover the time up to the rebuild.

Run it after the EF migrations have created the tables. The app keeps the data current afterwards; re-running the script
is safe and fills any matches the app missed.

Usage:
  python ingest_dump.py --dsn "postgresql://user:pass@host/voidwell.deadlock"
  python ingest_dump.py --extract-only path/to/file.parquet     # no database needed; prints row counts
"""
import argparse
import re
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import duckdb

MANIFEST_URL = "https://data.deadlock-api.com/v1/manifest.json"

# Same filter the app uses when it collects matches.
MATCH_FILTER = "game_mode = 'Normal' AND match_mode IN ('Ranked', 'Unranked')"

INT_MAX = 2147483647

STATS = """net_worth gold_player gold_player_orbs gold_lane_creep_orbs gold_neutral_creep_orbs gold_boss gold_boss_orb
gold_treasure gold_denied gold_death_loss gold_lane_creep gold_neutral_creep kills deaths assists creep_kills neutral_kills
possible_creeps creep_damage player_damage neutral_damage boss_damage denies player_healing ability_points self_healing
player_barriering teammate_healing teammate_barriering self_damage bullet_kills melee_kills ability_kills headshot_kills
player_damage_taken max_health weapon_power tech_power shots_hit shots_missed damage_absorbed absorption_provided
hero_bullets_hit hero_bullets_hit_crit heal_prevented heal_lost damage_mitigated level""".split()


def to_int(col):
    """The dump stores unsigned 32-bit values; the tables use signed 32-bit, so out-of-range values are capped."""
    return f"CASE WHEN {col} IS NULL THEN NULL ELSE CAST(LEAST({col}, {INT_MAX}) AS INTEGER) END"


def team_code(col):
    return f"CASE {col} WHEN 'Team0' THEN 0 WHEN 'Team1' THEN 1 ELSE 16 END"


def match_mode_code(col):
    return f"CASE {col} WHEN 'Unranked' THEN 1 WHEN 'Ranked' THEN 4 ELSE 0 END"


def outcome_code(col):
    return (f"CASE {col} WHEN 'Win' THEN 1 WHEN 'Loss' THEN 2 WHEN 'Penalized' THEN 3 "
            f"WHEN 'PenalizedParty' THEN 4 WHEN 'NotScored' THEN 5 ELSE 0 END")


# Each table: (target table, column list in COPY order, SELECT producing those columns from the `src` view).
TABLES = {
    "match": (
        ["match_id", "start_time", "duration_s", "match_mode", "winning_team", "average_badge_team0", "average_badge_team1",
         "average_badge", "banned_hero_ids", "objectives_mask_team0", "objectives_mask_team1", "is_high_skill_range_parties",
         "low_pri_pool", "new_player_pool", "not_scored", "game_mode_version"],
        f"""
        SELECT
            CAST(match_id AS BIGINT),
            any_value(start_time),
            {to_int('any_value(duration_s)')},
            {match_mode_code('any_value(match_mode)')},
            {team_code('any_value(winning_team)')},
            {to_int('any_value(average_badge_team0)')},
            {to_int('any_value(average_badge_team1)')},
            {to_int('any_value(average_badge)')},
            '{{' || coalesce(list_aggr(any_value(banned_hero_ids), 'string_agg', ','), '') || '}}',
            {to_int('any_value(objectives_mask_team0)')},
            {to_int('any_value(objectives_mask_team1)')},
            any_value(is_high_skill_range_parties),
            any_value(low_pri_pool),
            any_value(new_player_pool),
            any_value(not_scored),
            {to_int('any_value(game_mode_version)')}
        FROM src GROUP BY match_id
        """,
    ),
    "match_player": (
        ["match_id", "start_time", "player_slot", "account_id", "team", "hero_id", "won", "player_match_outcome", "kills",
         "deaths", "assists", "net_worth", "last_hits", "denies", "ability_points", "player_level", "hero_xp", "mvp_rank",
         "abandon_match_time_s", "party", "assigned_lane", "hero_build_id", "pregame_hero_id", "match_mode", "duration_s",
         "average_badge"],
        f"""
        SELECT
            CAST(match_id AS BIGINT), start_time, {to_int('player_slot')}, CAST(account_id AS BIGINT),
            {team_code('team')}, {to_int('hero_id')}, won, {outcome_code('player_match_outcome')},
            {to_int('kills')}, {to_int('deaths')}, {to_int('assists')}, {to_int('net_worth')}, {to_int('last_hits')},
            {to_int('denies')}, {to_int('ability_points')}, {to_int('player_level')}, {to_int('hero_xp')}, {to_int('mvp_rank')},
            {to_int('abandon_match_time_s')}, CAST(party AS BIGINT), {to_int('assigned_lane')}, CAST(hero_build_id AS BIGINT),
            {to_int('pregame_hero_id')}, {match_mode_code('match_mode')}, {to_int('duration_s')}, {to_int('average_badge')}
        FROM src
        """,
    ),
    "match_player_item": (
        ["match_id", "start_time", "player_slot", "seq", "item_id", "upgrade_id", "game_time_s", "sold_time_s", "flags",
         "imbued_ability_id"],
        f"""
        SELECT match_id, start_time, player_slot, seq, item_id, upgrade_id, {to_int('game_time_s')}, {to_int('sold_time_s')},
               {to_int('flags')}, imbued_ability_id
        FROM (
            SELECT
                CAST(match_id AS BIGINT) AS match_id, start_time, {to_int('player_slot')} AS player_slot,
                unnest(range(len("items.item_id"))) AS seq,
                CAST(unnest("items.item_id") AS BIGINT) AS item_id,
                CAST(unnest("items.upgrade_id") AS BIGINT) AS upgrade_id,
                unnest("items.game_time_s") AS game_time_s,
                unnest("items.sold_time_s") AS sold_time_s,
                unnest("items.flags") AS flags,
                CAST(unnest("items.imbued_ability_id") AS BIGINT) AS imbued_ability_id
            FROM src
        )
        """,
    ),
    "match_player_stat": (
        ["match_id", "start_time", "player_slot", "time_stamp_s"] + STATS,
        f"""
        SELECT match_id, start_time, player_slot, {to_int('time_stamp_s')},
               {', '.join(to_int(s) for s in STATS)}
        FROM (
            SELECT
                CAST(match_id AS BIGINT) AS match_id, start_time, {to_int('player_slot')} AS player_slot,
                unnest("stats.time_stamp_s") AS time_stamp_s,
                {', '.join(f'unnest("stats.{s}") AS {s}' for s in STATS)}
            FROM src
        )
        """,
    ),
}


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def open_url(url):
    # The dump host rejects Python's default User-Agent with a 403, so identify the client explicitly. The timeout applies to
    # each read, so a stalled connection fails instead of hanging the worker forever.
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Voidwell.Deadlock-ingest"}), timeout=120)


class FileGone(Exception):
    """The dump host no longer has the file. It rebuilds partitions under new keys and deletes the old files, so a file from a
    manifest read hours ago can disappear before the worker gets to it."""


def download(url, path, expected_bytes, attempts=3):
    """Downloads the file, checking its size against the manifest so a truncated download is retried instead of extracted."""
    for attempt in range(1, attempts + 1):
        try:
            with open_url(url) as response, open(path, "wb") as out:
                shutil.copyfileobj(response, out, length=1024 * 1024)
            size = os.path.getsize(path)
            if not expected_bytes or size == expected_bytes:
                return
            error = f"got {size:,} bytes, expected {expected_bytes:,}"
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                raise FileGone(url) from None
            error = str(ex)
        except OSError as ex:  # URLError, timeouts and connection resets are all OSErrors
            error = str(ex)
        if attempt == attempts:
            raise RuntimeError(f"download failed after {attempts} attempts: {error}")
        log(f"  Download attempt {attempt} failed ({error}), retrying")
        time.sleep(30 * attempt)


def extract(parquet_path, out_dir, threads, memory_limit, since=None):
    """Writes one CSV per table for the file and returns {table: row count}. Matches that started before `since` are left
    out, so the import keeps to the same window as the database's retention policy."""
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    con.execute(f"SET threads = {int(threads)}")
    con.execute(f"SET memory_limit = '{memory_limit}'")

    # Rows are sorted explicitly below, so the order DuckDB would otherwise keep is irrelevant and not keeping it saves memory.
    con.execute("SET preserve_insertion_order = false")
    con.execute(f"SET temp_directory = '{out_dir.replace(chr(92), '/')}'")

    path = parquet_path.replace("\\", "/")
    age_filter = f" AND start_time >= TIMESTAMPTZ '{since.isoformat()}'" if since else ""
    con.execute(f"CREATE VIEW src AS SELECT * FROM read_parquet('{path}') WHERE {MATCH_FILTER}{age_filter}")

    counts = {}
    for table, (columns, select) in TABLES.items():
        csv_path = os.path.join(out_dir, f"{table}.csv").replace("\\", "/")
        # Sorted by match id (the first column), which follows time. Loading then walks the file in slices that each touch a
        # narrow range of time, so the indexes and chunks being written stay hot. Rows of one match stay together.
        # COPY reports how many rows it wrote. Don't re-read the file to count them: DuckDB's CSV sniffer can decide there is
        # no quote character and then split quoted values such as "{13,18}" into extra columns.
        counts[table] = con.execute(f"COPY (SELECT * FROM ({select}) ORDER BY 1) TO '{csv_path}' (FORMAT csv, HEADER false)").fetchone()[0]

    min_start = con.execute("SELECT min(start_time) FROM src").fetchone()[0]

    con.close()
    return counts, min_start


def load(dsn, key, out_dir, counts, slice_rows, decompress_min_rows):
    """Loads a file's CSVs into the tables in small committed slices, skipping matches that are already loaded.

    The dump host rebuilds partitions under new keys, and residual and delta files repeat matches that are already loaded.
    Inserting those rows again with ON CONFLICT DO NOTHING is very slow once their chunks are compressed (about 1k rows/s
    against 24k), so the file's matches are first checked against the match table one day at a time, so each lookup only
    reads that day's part of a chunk. Players, items and stats are then loaded only for the new matches, and the match rows
    go in last. A match row therefore means its other rows are complete: after a crash the file is read again, its matches still
    count as new, and the rows that did get in are skipped by ON CONFLICT.

    Each CSV is sorted by match id. It is read in slices of slice_rows lines; every slice is copied into a small temp table
    and inserted in its own transaction. Timescale locks the hypertable while an insert creates a chunk and holds the lock
    until commit, so committing a slice at a time keeps that lock to seconds and lets parallel workers coexist. The file is
    only recorded as loaded after everything else.

    The slices are cut from the file, not from a table inside the database. An earlier version copied a whole file into one
    temp table and cut it with WHERE match_id BETWEEN ..., which scans the entire temp table for every slice. The temp
    tables read 10x as many blocks as they wrote, and the copy itself slowed to about 1 MB/s once the table outgrew the
    server's cache.
    """
    import itertools

    import psycopg  # imported late so --extract-only works without it
    from psycopg import sql

    match_columns = ", ".join(TABLES["match"][0])

    # One session for the whole file: the temp tables holding the file's matches are used by every table's load.
    with psycopg.connect(dsn, autocommit=True) as conn:
        # Durability on commit is not needed (a file can be loaded again), and it makes the load noticeably faster.
        conn.execute("SET synchronous_commit = off")

        new_matches = 0
        if counts["match"]:
            # A file holds about 20k matches, so they are staged in one go.
            conn.execute("CREATE TEMP TABLE stg_match_all (LIKE match INCLUDING DEFAULTS)")
            with conn.cursor() as cur, open(os.path.join(out_dir, "match.csv"), "rb") as csv_file:
                with cur.copy(f"COPY stg_match_all ({match_columns}) FROM STDIN WITH (FORMAT csv)") as copy:
                    copy.write(csv_file.read())

            # A base file covers a day or two, but residual and delta files hold late matches from the whole year. The lookup
            # runs one day at a time with the bounds as literals, so the planner excludes every chunk outside that day and
            # skips the compressed batches outside it. A single lookup over the whole range reads every chunk of the
            # compressed match table (a lookup like that once exhausted the server's memory).
            conn.execute("CREATE TEMP TABLE new_match AS SELECT match_id, start_time FROM stg_match_all WITH NO DATA")
            days = conn.execute(
                "SELECT min(start_time), max(start_time) FROM stg_match_all GROUP BY date_trunc('day', start_time, 'UTC') ORDER BY 1"
            ).fetchall()
            for low, high in days:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO new_match SELECT s.match_id, s.start_time FROM stg_match_all s "
                        "WHERE s.start_time >= {low} AND s.start_time <= {high} AND NOT EXISTS ("
                        "SELECT 1 FROM match m WHERE m.start_time >= {low} AND m.start_time <= {high} AND m.match_id = s.match_id)"
                    ).format(low=sql.Literal(low), high=sql.Literal(high))
                )
            conn.execute("CREATE UNIQUE INDEX ON new_match (match_id)")
            conn.execute("ANALYZE new_match")
            new_matches = conn.execute("SELECT count(*) FROM new_match").fetchone()[0]

        if counts["match"] and new_matches < counts["match"]:
            log(f"  {counts['match'] - new_matches:,} of {counts['match']:,} matches are already loaded, skipping their rows")

        if new_matches:
            decompress_busy_chunks(conn, counts, decompress_min_rows)

            for table, (columns, _) in TABLES.items():
                if table == "match" or counts[table] == 0:
                    continue

                column_list = ", ".join(columns)
                staging = f"stg_{table}"
                added = 0
                slices = 0
                started = time.time()

                conn.execute(f"CREATE TEMP TABLE {staging} (LIKE {table} INCLUDING DEFAULTS)")
                with open(os.path.join(out_dir, f"{table}.csv"), "rb") as csv_file:
                    while True:
                        lines = list(itertools.islice(csv_file, slice_rows))
                        if not lines:
                            break

                        with conn.cursor() as cur:
                            with cur.copy(f"COPY {staging} ({column_list}) FROM STDIN WITH (FORMAT csv)") as copy:
                                copy.write(b"".join(lines))

                        cur = conn.execute(
                            f"INSERT INTO {table} ({column_list}) SELECT {column_list} FROM {staging} "
                            f"WHERE match_id IN (SELECT match_id FROM new_match) ON CONFLICT DO NOTHING"
                        )
                        added += cur.rowcount
                        conn.execute(f"TRUNCATE {staging}")
                        slices += 1

                seconds = max(time.time() - started, 0.001)
                log(f"  {table}: {counts[table]:,} rows read, {added:,} new ({slices} slices, {counts[table] / seconds:,.0f} rows/s)")

            # Last, so a match row is only there once its players, items and stats are.
            cur = conn.execute(
                f"INSERT INTO match ({match_columns}) SELECT {match_columns} FROM stg_match_all "
                f"WHERE match_id IN (SELECT match_id FROM new_match) ON CONFLICT DO NOTHING"
            )
            log(f"  match: {counts['match']:,} rows read, {cur.rowcount:,} new")

        conn.execute(
            "INSERT INTO ingest_file (key, rows, ingested_at) VALUES (%s, %s, now()) "
            "ON CONFLICT (key) DO UPDATE SET rows = EXCLUDED.rows, ingested_at = EXCLUDED.ingested_at",
            (key, counts["match_player"]),
        )


def decompress_busy_chunks(conn, counts, min_rows):
    """Decompresses the compressed chunks that are about to receive many new rows, before they are inserted.

    Inserting into a compressed chunk is very slow even for new rows: Timescale decompresses the batches each row could
    conflict with, one insert at a time. For a chunk getting many rows, decompressing it once up front lets the inserts run
    at full speed. But decompressing a chunk rewrites all of it, and it has to be compressed again later, so a chunk that
    only gets a few late matches (typical of residual and delta files) is inserted into as it is. The number of rows a
    chunk gets is estimated from its new matches and the file's rows per match.

    The compress-behind pass compresses a decompressed chunk again once loading has moved three days past it, and
    --finalize does the rest. A chunk that can't be decompressed (another worker holds it) is loaded into as it is.
    """
    import psycopg

    for table in TABLES:
        if not counts[table]:
            continue
        rows_per_match = counts[table] / counts["match"]
        chunks = conn.execute(
            "SELECT format('%%I.%%I', c.chunk_schema, c.chunk_name), count(*) FROM timescaledb_information.chunks c "
            "JOIN new_match n ON n.start_time >= c.range_start AND n.start_time < c.range_end "
            "WHERE format('%%I.%%I', c.hypertable_schema, c.hypertable_name)::regclass = %s::regclass AND c.is_compressed "
            "GROUP BY 1 ORDER BY 1",
            (table,),
        ).fetchall()
        left = 0
        for chunk, matches in chunks:
            estimate = matches * rows_per_match
            if estimate < min_rows:
                left += 1
                continue
            started = time.time()
            try:
                conn.execute("SELECT decompress_chunk(%s::regclass, if_compressed => true)", (chunk,))
                log(f"  Decompressed {chunk} ({table}, ~{estimate:,.0f} new rows) in {time.time() - started:,.0f} s")
            except psycopg.Error as error:
                log(f"  Couldn't decompress {chunk}, loading into it compressed: {str(error).splitlines()[0]}")
        if left:
            log(f"  {left} compressed {table} chunks get fewer than {min_rows:,} new rows each, inserting into them compressed")


def claim_file(dsn, key):
    """Takes a session lock for the file so two workers never load the same one; returns the connection holding it, or None.

    Pending files are picked when a worker starts and the manifest changes between runs, so workers can disagree about who
    owns what. Closing the connection releases the lock.
    """
    import psycopg  # imported late so --extract-only works without it

    conn = psycopg.connect(dsn, autocommit=True)
    if conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,)).fetchone()[0]:
        return conn
    conn.close()
    return None


def already_loaded(dsn):
    import psycopg

    with psycopg.connect(dsn) as conn:
        return {row[0] for row in conn.execute("SELECT key FROM ingest_file")}


def database_size_gb(dsn):
    import psycopg

    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT pg_database_size(current_database())").fetchone()[0] / 1e9


def compress_older_than(dsn, cutoff):
    """Compresses every chunk of the match tables that ends before the cutoff. Chunks already compressed are skipped.

    Compression is housekeeping: --finalize compresses whatever is left at the end. So no error here stops the loading.
    """
    import psycopg

    try:
        # Compression runs outside a transaction so each chunk is committed (and its disk space reclaimed) as it finishes.
        with psycopg.connect(dsn, autocommit=True) as conn:
            # One worker compresses at a time. Two workers racing for the same chunk fail with "already compressed" or a
            # serialization error. A worker that doesn't get the lock leaves the work to the one that has it.
            if not conn.execute("SELECT pg_try_advisory_lock(hashtext('deadlock-ingest-compress'))").fetchone()[0]:
                return
            for table in TABLES:
                chunks = [r[0] for r in conn.execute("SELECT show_chunks(%s::regclass, older_than => %s)", (table, cutoff)).fetchall()]
                for chunk in chunks:
                    try:
                        conn.execute("SELECT compress_chunk(%s::regclass, if_not_compressed => true)", (chunk,))
                    except psycopg.Error as error:
                        # Usually another worker is writing rows into this chunk (files can hold a few matches from earlier
                        # days), which aborts the compression. Leave it for the next pass or --finalize.
                        log(f"  Skipped compressing {chunk}: {str(error).splitlines()[0]}")
    except psycopg.Error as error:
        log(f"  Compression pass failed, continuing: {str(error).splitlines()[0]}")


def print_stats(dsn):
    """Prints how well each table has compressed so far, so the size estimate can be checked early."""
    import psycopg

    with psycopg.connect(dsn) as conn:
        print(f"{'table':<20}{'uncompressed GB':>18}{'compressed GB':>16}{'ratio':>8}")
        for table in TABLES:
            row = conn.execute(
                "SELECT sum(before_compression_total_bytes), sum(after_compression_total_bytes) FROM chunk_compression_stats(%s::regclass)",
                (table,),
            ).fetchone()
            before, after = float(row[0] or 0) / 1e9, float(row[1] or 0) / 1e9
            print(f"{table:<20}{before:>18.1f}{after:>16.1f}{(before / after if after else 0):>8.1f}")
        print(f"database size: {database_size_gb(dsn):.1f} GB")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", default=os.environ.get("DEADLOCK_PG_DSN"), help="Postgres connection string (or set DEADLOCK_PG_DSN)")
    parser.add_argument("--manifest-url", default=MANIFEST_URL)
    parser.add_argument("--kinds", default="base,residual,delta",
                        help="Manifest file kinds to load. Residual and delta files are always loaded before base files")
    parser.add_argument("--max-files", type=int, help="Stop after this many files (useful for a trial run)")
    parser.add_argument("--work-dir", help="Scratch directory for downloads and CSVs (needs room for the largest file)")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--max-age-days", type=int, default=365,
                        help="Leave out matches older than this many days (0 loads everything). Matches the 12 month "
                             "retention policy on the match tables, which would drop older rows anyway")
    parser.add_argument("--memory-limit", default="12GB", help="Memory DuckDB may use per worker; the largest files need several GB")
    parser.add_argument("--compress-behind-days", type=int, default=3,
                        help="After each base file, compress chunks that end this many days before the file's earliest match "
                             "(0 turns this off). Keeps the uncompressed data to a few days instead of the whole history.")
    parser.add_argument("--stop-at-gb", type=float, default=600,
                        help="Stop before loading another file once the database is this large (0 turns this off)")
    parser.add_argument("--shard", metavar="I/N",
                        help="Load only every Nth pending file, starting at the Ith (for example 0/2 and 1/2 in two processes)")
    parser.add_argument("--skip", action="append", default=[], metavar="TEXT",
                        help="Skip pending files whose key contains TEXT (repeatable), for example one that an older "
                             "worker without file claims is still loading")
    parser.add_argument("--only", metavar="TEXT",
                        help="Load only pending files whose key contains TEXT (for example part-133)")
    parser.add_argument("--finalize", action="store_true",
                        help="Compress all chunks older than 7 days, print statistics and exit. Run once after all workers finish.")
    parser.add_argument("--max-failures", type=int, default=5,
                        help="Stop after this many files in a row fail (a failed file is logged, left unrecorded and retried "
                             "on the next run)")
    parser.add_argument("--decompress-min-rows", type=int, default=50_000,
                        help="Decompress a compressed chunk before loading into it only if it gets about this many new rows")
    parser.add_argument("--slice-rows", type=int, default=400_000,
                        help="Rows inserted per committed slice. Smaller slices hold the chunk-creation lock for less time")
    parser.add_argument("--stats", action="store_true", help="Print compression statistics and exit")
    parser.add_argument("--extract-only", metavar="PARQUET", help="Convert one local Parquet file and print row counts; no database")
    args = parser.parse_args()

    # docker stop sends SIGTERM, which by default ends Python without running finally blocks, so the file's scratch
    # directory (up to tens of GB) would be left behind. Turn it into a normal exit.
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(143))

    # Fixed for the whole run so every file in it is cut at the same point.
    args.since = datetime.now(timezone.utc) - timedelta(days=args.max_age_days) if args.max_age_days else None

    work_root = args.work_dir or tempfile.gettempdir()

    if args.extract_only:
        out_dir = tempfile.mkdtemp(prefix="deadlock-extract-", dir=work_root)
        counts, min_start = extract(args.extract_only, out_dir, args.threads, args.memory_limit, args.since)
        for table, count in counts.items():
            print(f"{table}: {count:,} rows -> {os.path.join(out_dir, table + '.csv')}")
        print(f"earliest match: {min_start}")
        return 0

    if not args.dsn:
        parser.error("--dsn or DEADLOCK_PG_DSN is required")

    if args.stats:
        print_stats(args.dsn)
        return 0

    if args.finalize:
        log("Compressing chunks older than 7 days")
        compress_older_than(args.dsn, datetime.now(timezone.utc) - timedelta(days=7))
        print_stats(args.dsn)
        log("Done. Now run scripts/enable-compression.sql so new data is compressed on a schedule.")
        return 0

    # The dump host rebuilds partitions while the import runs: files under new keys appear and the old ones are deleted. So the
    # worker works through the pending files, then reads the manifest again and loads whatever is new, until a read finds
    # nothing left. Files that failed in this run are not retried in it, so a bad file can't loop.
    failures = 0
    failed_keys = []
    while True:
        base_url, todo = pending_files(args, set(failed_keys))
        if not todo:
            break

        loaded_any = False
        for index, file in enumerate(todo, start=1):
            key = file["key"]

            # Any error in one file (download, extract, database) is logged and the worker moves on. The file stays
            # unrecorded in ingest_file, so the next run tries it again. Only a run of failures in a row, which points at
            # something systemic such as the database being down, stops the worker.
            try:
                min_start = load_file(args, base_url, work_root, index, len(todo), file)
                failures = 0
            except FileGone:
                # Not a failure: the next manifest read lists the files that replaced it.
                log(f"[{index}/{len(todo)}] {key} is no longer in the dump (its partition was rebuilt), skipping")
                continue
            except Exception:
                failures += 1
                failed_keys.append(key)
                log(f"[{index}/{len(todo)}] {key} failed ({failures} in a row):\n{traceback.format_exc().rstrip()}")
                if failures >= args.max_failures:
                    log(f"{failures} files failed in a row. Stopping; run again to resume.")
                    return 1
                time.sleep(60)
                continue

            if min_start is _STOP:
                print_stats(args.dsn)
                return 2
            if min_start is not None:
                loaded_any = True

            # Base files arrive in match id order, which is close to time order, so chunks well behind the file being
            # loaded are finished. Residual and delta files hold rows from all periods and are not used to move the cutoff.
            if args.compress_behind_days and file["kind"] == "base" and min_start is not None:
                cutoff = min_start - timedelta(days=args.compress_behind_days)
                compress_older_than(args.dsn, cutoff)

        # --max-files is a trial run, and a pass that loaded nothing means the rest belongs to other workers.
        if args.max_files or not loaded_any:
            break

    if failed_keys:
        log(f"{len(failed_keys)} files failed and were not recorded; run again to retry them:")
        for key in failed_keys:
            log(f"  {key}")

    # Compressing everything is left to --finalize. Another worker may still be loading, and compressing the chunks it is
    # writing to would slow it down and fail.
    log("Done. Once every worker has finished, run --finalize, then scripts/enable-compression.sql.")
    return 1 if failed_keys else 0


# Returned by load_file when the database has reached --stop-at-gb.
_STOP = object()


def file_window(key):
    """Returns (generation, partition, lo, hi) for a dump file name, with lo and hi in unix seconds.

    Base files are named part-<partition>/<hi>-<hash>-<n> and hold the partition's rows ingested up to hi. Residual and
    delta files are named <lo>-<hi>-<hash> and hold the rows ingested between lo and hi, across all partitions (partition and
    lo are None where they don't apply). Returns None for a name in neither form.
    """
    def seconds(text):
        return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()

    match = re.search(r"/(g\d+)/base/part-(\d+)/(\d{8}T\d{6}Z)-", key)
    if match:
        return match[1], int(match[2]), None, seconds(match[3])
    match = re.search(r"/(g\d+)/(?:residual|delta)/(\d{8}T\d{6}Z)-(\d{8}T\d{6}Z)-", key)
    if match:
        return match[1], None, seconds(match[2]), seconds(match[3])
    return None


def covered_until(start, windows):
    """How far from start the (lo, hi) windows, sorted by lo, cover without a gap."""
    end = start
    for lo, hi in windows:
        if lo > end:
            break
        end = max(end, hi)
    return end


def drop_covered(files, done, exclude):
    """Leaves out the files whose rows are already loaded, or will be once the pending residual and delta files are.

    A residual or delta file is covered when the ones loaded before span its whole window (the host merges hourly deltas
    into residuals under new names). A base file is covered when an earlier build of its partition is loaded and the
    residual and delta windows reach from that build up to this one. Coverage counts the pending residual and delta files
    too, since they are loaded first. If one of them fails or disappears, the next manifest read no longer counts it and
    the base files it would have covered are loaded instead.
    """
    windows = {}  # generation -> [(lo, hi)] of residual and delta files, loaded or about to be
    base_hi = {}  # (generation, partition) -> newest loaded build
    for key in done:
        window = file_window(key)
        if not window:
            continue
        generation, partition, lo, hi = window
        if partition is None:
            windows.setdefault(generation, []).append((lo, hi))
        else:
            base_hi[(generation, partition)] = max(base_hi.get((generation, partition), 0), hi)

    loaded_windows = {generation: sorted(w) for generation, w in windows.items()}
    kept = []
    for f in files:
        window = file_window(f["key"])
        if window and window[1] is None and covered_until(window[2], loaded_windows.get(window[0], [])) >= window[3]:
            continue
        kept.append(f)
        if window and window[1] is None and f["key"] not in done and f["key"] not in exclude:
            windows.setdefault(window[0], []).append((window[2], window[3]))

    windows = {generation: sorted(w) for generation, w in windows.items()}
    result = []
    for f in kept:
        window = file_window(f["key"])
        if window and window[1] is not None:
            generation, partition, _, hi = window
            loaded = base_hi.get((generation, partition))
            if loaded is not None and covered_until(loaded, windows.get(generation, [])) >= hi:
                continue
        result.append(f)
    return result


def pending_files(args, exclude):
    """Reads the manifest and returns (base_url, files still to load), after --shard, --only, --skip and --max-files."""
    log("Reading manifest")
    with open_url(args.manifest_url) as response:
        manifest = json.load(response)

    base_url = manifest["public_url"].rstrip("/")
    kinds = args.kinds.split(",")
    files = [f for f in manifest["tables"]["match_player"]["files"] if f["kind"] in kinds]
    # Residual and delta files go first: they bring loaded partitions up to date, which is what lets rebuilds of those
    # partitions be skipped.
    files.sort(key=lambda f: (f["kind"] == "base", f.get("lo", 0), f.get("partition", 0), f.get("built_at", "")))

    # Files whose newest match is older than --max-age-days would load nothing, so leave them out before downloading. The
    # manifest gives each base file's time range; residual and delta files have none and are always kept.
    if args.since:
        since = args.since.timestamp()
        old = [f for f in files if f.get("max_start_time") is not None and f["max_start_time"] < since]
        if old:
            log(f"{len(old)} files ({sum(f['bytes'] for f in old) / 1e9:,.0f} GB) hold only matches older than --max-age-days, skipping them")
            old_keys = {f["key"] for f in old}
            files = [f for f in files if f["key"] not in old_keys]

    done = already_loaded(args.dsn)
    todo = [f for f in files if f["key"] not in done and f["key"] not in exclude]
    pending = len(todo)
    todo = drop_covered(todo, done, exclude)
    log(f"{len(files)} match_player files in the manifest, {len(done)} loaded before, {pending - len(todo)} covered by "
        f"loaded files, {len(todo)} to load")

    if args.shard:
        shard_index, shard_count = (int(x) for x in args.shard.split("/"))
        todo = [f for position, f in enumerate(todo) if position % shard_count == shard_index]
        log(f"Shard {args.shard}: {len(todo)} files")

    if args.only:
        todo = [f for f in todo if args.only in f["key"]]

    if args.skip:
        todo = [f for f in todo if not any(text in f["key"] for text in args.skip)]

    if args.max_files:
        todo = todo[: args.max_files]

    return base_url, todo


def load_file(args, base_url, work_root, index, total, file):
    """Loads one manifest file unless another worker has it or has loaded it. Returns the file's earliest match start (None
    when nothing was loaded), or _STOP once the database has reached --stop-at-gb."""
    key = file["key"]

    if args.stop_at_gb:
        size = database_size_gb(args.dsn)
        if size >= args.stop_at_gb:
            log(f"Database is {size:,.0f} GB, at or over --stop-at-gb {args.stop_at_gb:,.0f}. Stopping; run again to resume.")
            return _STOP

    claim = claim_file(args.dsn, key)
    if claim is None:
        log(f"[{index}/{total}] {key} is being loaded by another worker, skipping")
        return None

    try:
        if key in already_loaded(args.dsn):
            log(f"[{index}/{total}] {key} was loaded by another worker, skipping")
            return None

        log(f"[{index}/{total}] {key} ({file['rows']:,} rows, {file['bytes'] / 1e6:,.0f} MB)")

        out_dir = tempfile.mkdtemp(prefix="deadlock-ingest-", dir=work_root)
        try:
            parquet_path = os.path.join(out_dir, "source.parquet")
            download(f"{base_url}/{key}", parquet_path, file.get("bytes"))
            counts, min_start = extract(parquet_path, out_dir, args.threads, args.memory_limit, args.since)
            os.remove(parquet_path)
            load(args.dsn, key, out_dir, counts, args.slice_rows, args.decompress_min_rows)
            return min_start
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)
    finally:
        claim.close()


if __name__ == "__main__":
    sys.exit(main())
