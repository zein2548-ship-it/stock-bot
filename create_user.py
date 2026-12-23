#!/usr/bin/env python3
"""Create an application user with an Argon2id password hash.

Examples:
  # Print SQL only (paste into Supabase SQL Editor)
  python scripts/create_user.py --username admin --role admin --full-name "ผู้ดูแลระบบ"

  # Insert directly using DATABASE_URL from .env / environment
  python scripts/create_user.py --username somchai --role warehouse --warehouses WH-01,WH-02 --insert

The password is read interactively (hidden) unless --password-stdin is used. It is never stored in plain text.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.security import hash_password  # noqa: E402

ROLES = ("admin", "warehouse", "sales", "viewer")


def sql_literal(value: str | None) -> str:
    if value is None:
        return "NULL"
    return "'" + value.replace("'", "''") + "'"


def build_sql(username: str, password_hash: str, full_name: str, role: str, email: str | None,
              warehouses: list[str]) -> str:
    lines = [
        "INSERT INTO users (username, email, password_hash, full_name, role)",
        f"VALUES ({sql_literal(username)}, {sql_literal(email)}, {sql_literal(password_hash)}, "
        f"{sql_literal(full_name)}, {sql_literal(role)})",
        "ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash, role = EXCLUDED.role, "
        "full_name = EXCLUDED.full_name, updated_at = NOW();",
    ]
    if warehouses:
        codes = ", ".join(sql_literal(w) for w in warehouses)
        lines += [
            "",
            "INSERT INTO user_warehouses (user_id, warehouse_id, can_deduct, can_receive)",
            f"SELECT u.id, w.id, TRUE, TRUE FROM users u, warehouses w "
            f"WHERE u.username = {sql_literal(username)} AND w.code IN ({codes})",
            "ON CONFLICT (user_id, warehouse_id) DO UPDATE SET can_deduct = TRUE;",
        ]
    return "\n".join(lines)


def read_password(from_stdin: bool) -> str:
    if from_stdin:
        pw = sys.stdin.readline().rstrip("\n")
        confirm = pw
    else:
        pw = getpass.getpass("รหัสผ่าน (Password): ")
        confirm = getpass.getpass("ยืนยันรหัสผ่าน (Confirm): ")
    if pw != confirm:
        sys.exit("รหัสผ่านทั้งสองครั้งไม่ตรงกัน")
    if len(pw) < 8:
        sys.exit("รหัสผ่านต้องยาวอย่างน้อย 8 ตัวอักษร")
    return pw


def insert_user(database_url: str, username: str, password_hash: str, full_name: str, role: str,
                email: str | None, warehouses: list[str]) -> None:
    import psycopg

    with psycopg.connect(database_url, prepare_threshold=None) as conn:
        with conn.transaction():
            row = conn.execute(
                """
                INSERT INTO users (username, email, password_hash, full_name, role)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash, role = EXCLUDED.role,
                    full_name = EXCLUDED.full_name, updated_at = NOW()
                RETURNING id
                """,
                (username, email, password_hash, full_name, role),
            ).fetchone()
            user_id = row[0]
            for code in warehouses:
                cur = conn.execute(
                    """
                    INSERT INTO user_warehouses (user_id, warehouse_id, can_deduct, can_receive)
                    SELECT %s, id, TRUE, TRUE FROM warehouses WHERE code = %s
                    ON CONFLICT (user_id, warehouse_id) DO UPDATE SET can_deduct = TRUE
                    """,
                    (user_id, code),
                )
                if cur.rowcount == 0:
                    raise SystemExit(f"ไม่พบคลัง {code}")
    print(f"สร้าง/อัปเดตผู้ใช้ '{username}' (role={role}) เรียบร้อย", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description="Create a stock-bot user with an Argon2id hash")
    ap.add_argument("--username", required=True)
    ap.add_argument("--role", choices=ROLES, default="viewer")
    ap.add_argument("--full-name", default=None)
    ap.add_argument("--email", default=None)
    ap.add_argument("--warehouses", default="", help="comma separated warehouse codes, e.g. WH-01,WH-02")
    ap.add_argument("--insert", action="store_true", help="insert into DB using DATABASE_URL instead of printing SQL")
    ap.add_argument("--password-stdin", action="store_true", help="read password from stdin")
    args = ap.parse_args()

    warehouses = [w.strip().upper() for w in args.warehouses.split(",") if w.strip()]
    password = read_password(args.password_stdin)
    pw_hash = hash_password(password)
    del password
    full_name = args.full_name or args.username

    if args.insert:
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            env = Path(__file__).resolve().parents[1] / ".env"
            if env.exists():
                for line in env.read_text(encoding="utf-8").splitlines():
                    if line.startswith("DATABASE_URL="):
                        database_url = line.split("=", 1)[1].strip().strip('"').strip("'")
        if not database_url:
            sys.exit("DATABASE_URL is not set")
        insert_user(database_url, args.username, pw_hash, full_name, args.role, args.email, warehouses)
    else:
        print(build_sql(args.username, pw_hash, full_name, args.role, args.email, warehouses))


if __name__ == "__main__":
    main()
