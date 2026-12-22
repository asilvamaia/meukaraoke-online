"""Synthetic catalog search performance benchmark for 10k, 50k, and 100k references."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time

from pikaraoke.db import create_all_tables, init_db, session_scope
from pikaraoke.models import Song, SongVersion, utcnow
from pikaraoke.services.catalog_service import normalize_search_text, search_catalog

ARTISTS = [
    "Chitãozinho & Xororó",
    "Legião Urbana",
    "Bruno & Marrone",
    "Raça Negra",
    "Marília Mendonça",
    "Ivete Sangalo",
    "Jorge & Mateus",
    "Titãs",
    "Capital Inicial",
    "Queen",
    "Coldplay",
    "Adele",
    "Anitta",
    "Caetano Veloso",
    "Djavan",
]
GENRES = ["sertanejo", "rock-nacional", "pagode", "mpb", "pop-nacional", "pop-internacional", "axe", "forro"]


def run_benchmark(target_sizes=(10_000, 50_000, 100_000)) -> None:
    tmp_db = os.path.join(tempfile.gettempdir(), "mko_bench.db")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    init_db(f"sqlite:///{tmp_db}")
    create_all_tables()

    now = utcnow()
    current_count = 0
    queries = [
        ("exact", "Evidencias"),
        ("typo", "Evidensias"),
        ("artist_accent", "Legiao urbana"),
        ("partial", "Chitaozinho"),
    ]

    for target in target_sizes:
        to_add = target - current_count
        t_ins = time.perf_counter()
        with session_scope() as db:
            songs_batch = []
            vers_batch = []
            for idx in range(current_count, target):
                art = ARTISTS[idx % len(ARTISTS)]
                genre = GENRES[idx % len(GENRES)]
                title = "Evidências" if idx == 0 else f"Canção Karaokê {idx}"
                sid = f"bench-s-{idx}"
                norm_t = normalize_search_text(title)
                norm_a = normalize_search_text(art)
                songs_batch.append(
                    Song(
                        id=sid,
                        title=title,
                        normalized_title=norm_t,
                        artist=art,
                        normalized_artist=norm_a,
                        genre=genre,
                        language="pt-BR",
                        search_text=f"{norm_t} {norm_a} {genre}",
                        curation_status="approved",
                        curation_quality=80,
                        play_count=idx % 50,
                        created_at=now,
                        updated_at=now,
                    )
                )
                vers_batch.append(
                    SongVersion(
                        id=f"bench-v-{idx}",
                        song_id=sid,
                        youtube_video_id=f"B{idx:010d}",
                        youtube_title=f"{title} - {art} (Karaokê)",
                        version_type="karaoke_instrumental",
                        embeddable=True,
                        availability_status="available",
                        metadata_source="synthetic",
                        created_at=now,
                        updated_at=now,
                    )
                )
                if len(songs_batch) >= 5000:
                    db.bulk_save_objects(songs_batch)
                    db.bulk_save_objects(vers_batch)
                    songs_batch.clear()
                    vers_batch.clear()
            if songs_batch:
                db.bulk_save_objects(songs_batch)
                db.bulk_save_objects(vers_batch)
        ins_s = round(time.perf_counter() - t_ins, 2)
        current_count = target

        timings = {}
        with session_scope() as db:
            for label, q in queries:
                res = search_catalog(db, q, page=1, per_page=12, record_metrics=False)
                timings[label] = (res["elapsed_ms"], len(res["results"]))

        print(f"=== {target:,} references (insert {to_add:,} in {ins_s}s) ===")
        for label, (ms, cnt) in timings.items():
            print(f"  {label:14s}: {ms:7.2f} ms ({cnt} hits)")

    if os.path.exists(tmp_db):
        try:
            os.remove(tmp_db)
        except OSError:
            pass


if __name__ == "__main__":
    run_benchmark()
