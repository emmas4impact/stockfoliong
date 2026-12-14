"""Refresh the fixed-income database cache without running a stock-price sync."""

from backend.app.database import SessionLocal
from backend.app.fixed_income import fixed_income_snapshot, refresh_fixed_income


def main():
    with SessionLocal() as db:
        refresh_fixed_income(db)
        for kind, snapshot in fixed_income_snapshot(db).items():
            print(f"{kind}: {snapshot['status']}; {len(snapshot['data'])} records; updated {snapshot['updated_at']}")


if __name__ == "__main__":
    main()
