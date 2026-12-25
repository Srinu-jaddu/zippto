"""Generate compact, cleaned summary datasets for the Zippto Night Owl Streamlit dashboard.

Uses only the Python standard library so it runs anywhere with zero extra dependencies.
Outputs are written to ./data/ relative to this script.

Usage:
    python build_dashboard_data.py --data-dir ".."
"""

import argparse
import csv
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
LAUNCH_DT = datetime(2026, 9, 28, 0, 0, 0, tzinfo=IST)

CITY_MAP = {
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "blr": "Bengaluru",
    "mumbai": "Mumbai",
    "bombay": "Mumbai",
    "gurugram": "Gurugram",
    "gurgaon": "Gurugram",
    "hyderabad": "Hyderabad",
    "hyd": "Hyderabad",
}


def parse_to_ist(ts_str: str, source_system: str) -> datetime:
    if ts_str.endswith("Z"):
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(IST)
    dt = datetime.fromisoformat(ts_str)
    if dt.tzinfo is None:
        tz = timezone.utc if source_system == "legacy_pos" else IST
        return dt.replace(tzinfo=tz).astimezone(IST)
    return dt.astimezone(IST)


def main():
    parser = argparse.ArgumentParser(description="Build dashboard summary CSVs.")
    parser.add_argument(
        "--data-dir",
        default="..",
        help="Folder containing raw Zippto CSV/JSON files (default: ..)",
    )
    parser.add_argument(
        "--out-dir",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"),
        help="Output directory for cleaned summary files (default: ./data)",
    )
    args = parser.parse_args()
    data_dir = os.path.abspath(args.data_dir)
    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)

    # Load cost sheet & dimensions
    with open(os.path.join(data_dir, "cost_sheet.json"), "r", encoding="utf-8") as f:
        cost_sheet = json.load(f)

    gm_rate = float(cost_sheet["gross_margin_on_goods"])
    pkg_cost = float(cost_sheet["packaging_cost_per_order"])
    night_store_rate = float(cost_sheet["night_store_cost_per_store_per_night_inr"])

    rider_cost_map = {}
    with open(os.path.join(data_dir, "cost_rider_by_hour.csv"), "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rider_cost_map[int(r["hour"])] = float(r["rider_cost_per_order"])

    stores = {}
    with open(os.path.join(data_dir, "stores.csv"), "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            stores[r["store_id"]] = {
                "city": r["city"],
                "night_enabled": r["night_enabled"] == "True",
            }

    cust_city = {}
    with open(os.path.join(data_dir, "customers.csv"), "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            cust_city[r["customer_id"]] = r["city"]

    exp_group = {}
    exp_users_counter = Counter()
    with open(os.path.join(data_dir, "experiment_assignment.csv"), "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            cid = r["customer_id"]
            grp = r["experiment_group"]
            exp_group[cid] = grp
            exp_users_counter[(cust_city[cid], grp)] += 1

    # Read raw orders & audit metrics before deduplication
    raw_rows_total = 0
    raw_utc_rows = 0
    raw_exact_seen = set()
    dup_removed_by_status = Counter()
    dup_removed_test = 0
    dup_removed_non_test = 0
    seen_order_ids = set()
    dedup_rows = []

    with open(os.path.join(data_dir, "orders.csv"), "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
            raw_rows_total += 1
            if r["created_at"].endswith("Z"):
                raw_utc_rows += 1
            raw_exact_seen.add(tuple(r.values()))

            oid = r["order_id"]
            if oid in seen_order_ids:
                dup_removed_by_status[r["status"]] += 1
                if r["is_test"] == "True":
                    dup_removed_test += 1
                else:
                    dup_removed_non_test += 1
                continue
            seen_order_ids.add(oid)
            dedup_rows.append(r)

    dup_rows_removed = raw_rows_total - len(dedup_rows)
    exact_raw_dupes = raw_rows_total - len(raw_exact_seen)

    # Filter out test orders & split delivered / refunded / cancelled
    test_rows_dedup = sum(1 for r in dedup_rows if r["is_test"] == "True")
    cancelled_clean = sum(
        1 for r in dedup_rows if r["is_test"] == "False" and r["status"] == "CANCELLED"
    )
    refunds_by_orig = defaultdict(float)
    refund_count_clean = 0
    delivered = []

    for r in dedup_rows:
        if r["is_test"] == "True":
            continue
        if r["status"] == "REFUNDED":
            refund_count_clean += 1
            orig_id = r["order_id"][:-2] if r["order_id"].endswith("-R") else r["order_id"]
            refunds_by_orig[orig_id] += -float(r["gmv"])  # positive magnitude
        elif r["status"] == "DELIVERED":
            delivered.append(r)

    # Aggregate into dashboard summary tables
    daily_agg = defaultdict(
        lambda: {
            "orders": 0,
            "gross_gmv": 0.0,
            "discount": 0.0,
            "delivery_fee": 0.0,
            "refund_gmv": 0.0,
            "refunded_orders": 0,
            "on_time_orders": 0,
            "net_revenue": 0.0,
            "rider_cost": 0.0,
            "packaging_cost": 0.0,
        }
    )
    hourly_agg = defaultdict(
        lambda: {
            "orders": 0,
            "on_time_orders": 0,
            "rider_cost": 0.0,
            "gross_gmv": 0.0,
        }
    )
    store_night_counts = Counter()
    cust_night_daily = Counter()
    min_date = None
    max_date = None
    launch_max_date = None

    for r in delivered:
        dt_ist = parse_to_ist(r["created_at"], r["source_system"])
        d = dt_ist.date()
        d_str = d.isoformat()
        hour = dt_ist.hour
        period = "Night" if 0 <= hour < 4 else "Day"
        since_launch = dt_ist >= LAUNCH_DT
        city = CITY_MAP[r["city"].strip().lower()]
        cid = r["customer_id"]
        grp = exp_group[cid]
        oid = r["order_id"]

        gmv = float(r["gmv"])
        disc = float(r["discount"])
        dfee = float(r["delivery_fee"])
        promised = int(r["promised_minutes"])
        del_min = float(r["delivered_minutes"])
        on_time = 1 if del_min <= promised else 0
        ref_amt = refunds_by_orig.get(oid, 0.0)
        ref_flag = 1 if ref_amt > 0 else 0
        net_rev = gm_rate * (gmv - disc) + dfee
        rc = rider_cost_map[hour]

        if min_date is None or d < min_date:
            min_date = d
        if max_date is None or d > max_date:
            max_date = d
        if since_launch and (launch_max_date is None or d > launch_max_date):
            launch_max_date = d

        # Daily summary key
        dk = (d_str, city, period, grp, "True" if since_launch else "False")
        agg = daily_agg[dk]
        agg["orders"] += 1
        agg["gross_gmv"] += gmv
        agg["discount"] += disc
        agg["delivery_fee"] += dfee
        agg["refund_gmv"] += ref_amt
        agg["refunded_orders"] += ref_flag
        agg["on_time_orders"] += on_time
        agg["net_revenue"] += net_rev
        agg["rider_cost"] += rc
        agg["packaging_cost"] += pkg_cost

        # Hourly summary key
        hk = (city, hour, period, "True" if since_launch else "False")
        hagg = hourly_agg[hk]
        hagg["orders"] += 1
        hagg["on_time_orders"] += on_time
        hagg["rider_cost"] += rc
        hagg["gross_gmv"] += gmv

        # Store-night and customer-night tracking (since launch, night orders)
        if since_launch and period == "Night":
            store_night_counts[(d_str, r["store_id"])] += 1
            cust_night_daily[(d_str, city, grp, cid)] += 1

    # Write daily_summary.csv
    daily_path = os.path.join(out_dir, "daily_summary.csv")
    with open(daily_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "date", "city", "period", "experiment_group", "since_launch",
            "orders", "gross_gmv", "discount", "delivery_fee", "refund_gmv",
            "refunded_orders", "on_time_orders", "net_revenue", "rider_cost",
            "packaging_cost",
        ])
        for k in sorted(daily_agg.keys()):
            v = daily_agg[k]
            w.writerow([
                *k,
                v["orders"],
                round(v["gross_gmv"], 2),
                round(v["discount"], 2),
                round(v["delivery_fee"], 2),
                round(v["refund_gmv"], 2),
                v["refunded_orders"],
                v["on_time_orders"],
                round(v["net_revenue"], 4),
                round(v["rider_cost"], 2),
                round(v["packaging_cost"], 2),
            ])

    # Write hourly_summary.csv
    hourly_path = os.path.join(out_dir, "hourly_summary.csv")
    with open(hourly_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "city", "hour", "period", "since_launch",
            "orders", "on_time_orders", "rider_cost", "gross_gmv",
        ])
        for k in sorted(hourly_agg.keys()):
            v = hourly_agg[k]
            w.writerow([
                *k,
                v["orders"],
                v["on_time_orders"],
                round(v["rider_cost"], 2),
                round(v["gross_gmv"], 2),
            ])

    # Write store_nights.csv (all night-enabled stores x every night since launch)
    night_enabled_stores = sorted(
        sid for sid, meta in stores.items() if meta["night_enabled"]
    )
    launch_start = LAUNCH_DT.date()
    num_nights = (launch_max_date - launch_start).days + 1
    sn_path = os.path.join(out_dir, "store_nights.csv")
    zero_order_nights = 0
    with open(sn_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["night_date", "city", "store_id", "night_order_count", "store_cost"])
        for d_off in range(num_nights):
            d_str = (launch_start + timedelta(days=d_off)).isoformat()
            for sid in night_enabled_stores:
                cnt = store_night_counts[(d_str, sid)]
                if cnt == 0:
                    zero_order_nights += 1
                w.writerow([d_str, stores[sid]["city"], sid, cnt, night_store_rate])

    # Write experiment_users.csv
    exp_path = os.path.join(out_dir, "experiment_users.csv")
    with open(exp_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["city", "experiment_group", "assigned_users"])
        for (city, grp) in sorted(exp_users_counter.keys()):
            w.writerow([city, grp, exp_users_counter[(city, grp)]])

    # Write customer_night_daily.csv (supports exact Q8 repeat-rate filtering)
    cnd_path = os.path.join(out_dir, "customer_night_daily.csv")
    with open(cnd_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "city", "experiment_group", "customer_id", "night_orders"])
        for (d_str, city, grp, cid), cnt in sorted(cust_night_daily.items()):
            w.writerow([d_str, city, grp, cid, cnt])

    # Write audit_metrics.json
    audit = {
        "raw_rows_total": raw_rows_total,
        "raw_utc_rows": raw_utc_rows,
        "dup_rows_removed": dup_rows_removed,
        "dup_removed_by_status": dict(dup_removed_by_status),
        "dup_removed_test": dup_removed_test,
        "dup_removed_non_test": dup_removed_non_test,
        "exact_raw_dupes": exact_raw_dupes,
        "test_rows_dedup": test_rows_dedup,
        "cancelled_clean": cancelled_clean,
        "delivered_clean_all_16w": len(delivered),
        "refund_rows_clean": refund_count_clean,
        "date_min": min_date.isoformat(),
        "date_max": max_date.isoformat(),
        "launch_date": launch_start.isoformat(),
        "nights_since_launch": num_nights,
        "night_enabled_stores": len(night_enabled_stores),
        "zero_order_store_nights": zero_order_nights,
        "cost_sheet": cost_sheet,
    }
    audit_path = os.path.join(out_dir, "audit_metrics.json")
    with open(audit_path, "w", encoding="utf-8") as f:
        json.dump(audit, f, indent=2)
        f.write("\n")

    # Report file sizes
    print(f"Generated dashboard data in: {out_dir}")
    for fname in sorted(os.listdir(out_dir)):
        fpath = os.path.join(out_dir, fname)
        print(f"  {fname:28s} {os.path.getsize(fpath):10,d} bytes")


if __name__ == "__main__":
    main()
