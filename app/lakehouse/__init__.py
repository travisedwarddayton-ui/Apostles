"""Deathstar-Lakehouse access layer for Apostles (LanceDB storage, DuckDB SQL).

HARD RULE: this app is one tenant (`lance/Apostles/`) of the single shared
lakehouse at /mnt/projects/Deathstar-Lakehouse — never mint a separate store.
See docs/LAKEHOUSE_MIGRATION.md.
"""
