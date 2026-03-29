#!/usr/bin/env python3
"""
rsu_gains.py — Canadian RSU Capital Gains Calculator

Calculates capital gains/losses on RSU sales for Canadian tax purposes.
Uses Bank of Canada daily exchange rates for USD→CAD conversion.

MODES
  No arguments      Auto-detect default CSV files in current directory
  -z ZIP_FILE       Read directly from a Morgan Stanley zip export (no extraction needed)
  -r FILE -w FILE   Specify release and withdrawal CSV files explicitly

OUTPUT FILES
  capital_gains_detail.csv   One row per vest-lot segment sold (full audit trail)
  capital_gains_summary.csv  One row per tax year (totals)
  lots_remaining.csv         Unsold lots at end of processing period
"""

import argparse
import csv
import io
import json
import os
import sys
import zipfile
from collections import deque
from datetime import date, datetime, timedelta
from urllib.request import urlopen
from urllib.error import URLError

RELEASES_DEFAULT    = "Releases Report.csv"
WITHDRAWALS_DEFAULT = "Withdrawals Report.csv"
BOC_API             = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json"


# ── Argument parsing ──────────────────────────────────────────────────────────

def parse_args():
    parser = argparse.ArgumentParser(
        prog="rsu_gains.py",
        description="Canadian RSU Capital Gains Calculator (Morgan Stanley exports)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES
  python rsu_gains.py
      Auto-detect 'Releases Report.csv' and 'Withdrawals Report.csv' in the
      current directory. Prompts for confirmation before proceeding.

  python rsu_gains.py -z morgan-stanley-activity-report-2025.zip
      Read directly from a Morgan Stanley zip export — no extraction needed.

  python rsu_gains.py -r "Releases Report.csv" -w "Withdrawals Report.csv"
      Specify input files explicitly.

  python rsu_gains.py -z activity.zip --year 2025
      Process only the 2025 tax year from a zip file.

  python rsu_gains.py --no-confirm -o output/
      Skip confirmation prompt and write output to the output/ directory.

FLAGS
  -z, --zip FILE          Morgan Stanley zip export file
  -r, --releases FILE     Releases Report CSV  (default: 'Releases Report.csv')
  -w, --withdrawals FILE  Withdrawals Report CSV (default: 'Withdrawals Report.csv')
      --year YEAR         Filter output to a specific tax year
      --no-confirm        Skip auto-detection confirmation prompt (useful for scripting)
  -o, --output-dir DIR    Directory for output CSV files (default: current directory)
"""
    )

    parser.add_argument(
        "-z", "--zip",
        metavar="ZIP_FILE",
        help="Morgan Stanley zip export (CSVs read in memory, no extraction)"
    )
    parser.add_argument(
        "-r", "--releases",
        metavar="FILE",
        help=f"Releases Report CSV (default: '{RELEASES_DEFAULT}')"
    )
    parser.add_argument(
        "-w", "--withdrawals",
        metavar="FILE",
        help=f"Withdrawals Report CSV (default: '{WITHDRAWALS_DEFAULT}')"
    )
    parser.add_argument(
        "--year",
        type=int,
        metavar="YEAR",
        help="Filter output to a specific tax year (default: all years)"
    )
    parser.add_argument(
        "--no-confirm",
        action="store_true",
        help="Skip confirmation prompt when auto-detecting files"
    )
    parser.add_argument(
        "-o", "--output-dir",
        metavar="DIR",
        default=".",
        help="Directory for output CSV files (default: current directory)"
    )

    return parser.parse_args()


def validate_args(args):
    """Return an error message string if args are invalid, else None."""
    if args.zip and (args.releases or args.withdrawals):
        return "-z/--zip cannot be combined with -r/--releases or -w/--withdrawals"
    if bool(args.releases) != bool(args.withdrawals):
        return "-r/--releases and -w/--withdrawals must be specified together"
    return None


# ── File loading ──────────────────────────────────────────────────────────────

def load_from_zip(zip_path):
    """Open zip and return (releases_text, withdrawals_text) as strings."""
    if not os.path.exists(zip_path):
        sys.exit(f"Error: Zip file not found: {zip_path}")

    with zipfile.ZipFile(zip_path, 'r') as zf:
        names = zf.namelist()

        releases_name = next(
            (n for n in names if os.path.basename(n) == RELEASES_DEFAULT), None
        )
        withdrawals_name = next(
            (n for n in names if os.path.basename(n) == WITHDRAWALS_DEFAULT), None
        )

        missing = []
        if not releases_name:
            missing.append(RELEASES_DEFAULT)
        if not withdrawals_name:
            missing.append(WITHDRAWALS_DEFAULT)

        if missing:
            print(f"Files found in zip: {', '.join(names)}", file=sys.stderr)
            sys.exit(
                f"Error: The following files were not found in the zip:\n"
                + "\n".join(f"  {m}" for m in missing)
            )

        releases_text    = zf.read(releases_name).decode('utf-8-sig')
        withdrawals_text = zf.read(withdrawals_name).decode('utf-8-sig')

    return releases_text, withdrawals_text


def load_from_files(releases_path, withdrawals_path):
    """Load two CSV files from disk, return (releases_text, withdrawals_text)."""
    for path in (releases_path, withdrawals_path):
        if not os.path.exists(path):
            sys.exit(f"Error: File not found: {path}")

    with open(releases_path,    'r', encoding='utf-8-sig') as f:
        releases_text = f.read()
    with open(withdrawals_path, 'r', encoding='utf-8-sig') as f:
        withdrawals_text = f.read()

    return releases_text, withdrawals_text


def auto_detect_files(no_confirm):
    """
    Look for default CSVs in the current directory.
    Confirm with the user unless --no-confirm is set.
    """
    releases_path    = RELEASES_DEFAULT
    withdrawals_path = WITHDRAWALS_DEFAULT

    missing = [
        p for p in (releases_path, withdrawals_path)
        if not os.path.exists(p)
    ]

    if missing:
        print("Error: Could not find the following files in the current directory:")
        for f in missing:
            print(f"  {f}")
        print("\nOptions:")
        print("  Use -r and -w to specify file paths explicitly")
        print("  Use -z to point to a Morgan Stanley zip export")
        print("  Run with --help for full usage information.")
        sys.exit(1)

    if not no_confirm:
        print("Found the following files in the current directory:")
        print(f"  Releases:    {os.path.abspath(releases_path)}")
        print(f"  Withdrawals: {os.path.abspath(withdrawals_path)}")
        answer = input("\nProceed with these files? [Y/n]: ").strip().lower()
        if answer and answer != 'y':
            print("Aborted.")
            sys.exit(0)

    return load_from_files(releases_path, withdrawals_path)


# ── CSV parsing ───────────────────────────────────────────────────────────────

def parse_date(s):
    """Parse 'DD-MMM-YYYY' → date."""
    return datetime.strptime(s.strip(), "%d-%b-%Y").date()


def parse_amount(s):
    """Parse '$1,234.56' or '-1234.56' → float."""
    return float(s.strip().replace('$', '').replace(',', ''))


def parse_releases(text):
    """
    Parse Releases Report CSV.

    Key columns:
      Vest Date         — date shares vested
      Price             — FMV per share at vest (= ACB per share in USD)
      Quantity          — gross shares before tax withholding
      Net Share Proceeds — shares actually deposited after tax withholding

    Returns list of lot dicts sorted by vest_date.
    """
    reader = csv.DictReader(io.StringIO(text))
    lots = []
    for row in reader:
        if not row.get('Vest Date', '').strip():
            continue
        try:
            lots.append({
                'vest_date':    parse_date(row['Vest Date']),
                'order':        row['Order Number'].strip(),
                'price_usd':    parse_amount(row['Price']),
                'gross_shares': float(row['Quantity']),
                'net_shares':   float(row['Net Share Proceeds']),
            })
        except (ValueError, KeyError) as e:
            print(f"Warning: skipping release row {dict(row)}: {e}", file=sys.stderr)

    lots.sort(key=lambda x: x['vest_date'])
    return lots


def parse_withdrawals(text):
    """
    Parse Withdrawals Report CSV.

    Key columns:
      Execution Date  — date of sale
      Price           — sale price per share in USD
      Quantity        — shares sold (negative value; we take abs)
      Net Amount      — total USD proceeds

    Note: the file has a trailing disclaimer line that is not a data row;
    it's handled by catching ValueError on date parsing.

    Returns list of sale dicts sorted by sale_date.
    """
    reader = csv.DictReader(io.StringIO(text))
    sales = []
    for row in reader:
        date_str = row.get('Execution Date', '').strip()
        if not date_str:
            continue
        try:
            sale_date = parse_date(date_str)
        except ValueError:
            continue  # Trailing note line or malformed row — skip
        try:
            sales.append({
                'sale_date':      sale_date,
                'order':          row['Order Number'].strip(),
                'price_usd':      parse_amount(row['Price']),
                'shares_sold':    abs(float(row['Quantity'])),
                'net_amount_usd': parse_amount(row['Net Amount']),
            })
        except (ValueError, KeyError) as e:
            print(f"Warning: skipping withdrawal row {dict(row)}: {e}", file=sys.stderr)

    sales.sort(key=lambda x: x['sale_date'])
    return sales


# ── Bank of Canada exchange rates ─────────────────────────────────────────────

def fetch_boc_rates(start_date, end_date):
    """
    Fetch USD/CAD daily rates from the Bank of Canada Valet API.

    Weekends and holidays have no published rate; those dates are filled
    forward from the most recent prior business day (standard CRA practice).

    Returns dict of {date: float}.
    """
    url = f"{BOC_API}?start_date={start_date}&end_date={end_date}"
    print(f"Fetching Bank of Canada USD/CAD rates ({start_date} → {end_date}) ...")

    try:
        with urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except URLError as e:
        sys.exit(
            f"Error: Could not reach Bank of Canada API: {e}\n"
            f"Check your internet connection and try again."
        )

    raw = {}
    for obs in data.get('observations', []):
        d   = date.fromisoformat(obs['d'])
        val = obs.get('FXUSDCAD', {}).get('v')
        try:
            raw[d] = float(val)
        except (TypeError, ValueError):
            pass  # Holiday marker or missing value — will be filled forward

    if not raw:
        sys.exit("Error: Bank of Canada API returned no exchange rate data.")

    # Fill forward: every calendar day in range gets the most recent known rate
    filled = {}
    last_rate = None
    current = start_date
    while current <= end_date:
        if current in raw:
            last_rate = raw[current]
        if last_rate is not None:
            filled[current] = last_rate
        current += timedelta(days=1)

    print(f"  Loaded {len(raw)} trading-day rates, filled to {len(filled)} calendar days.")
    return filled


def get_rate(rates, d):
    """
    Return the exchange rate for date d.
    Falls back up to 10 days prior (handles edge cases at range boundaries).
    """
    for delta in range(11):
        candidate = d - timedelta(days=delta)
        if candidate in rates:
            return rates[candidate]
    sys.exit(
        f"Error: No USD/CAD exchange rate found for {d} "
        f"or any of the 10 preceding days."
    )


# ── FIFO lot matching ─────────────────────────────────────────────────────────

def run_fifo(lots, sales, rates, year_filter=None):
    """
    Match sales to vest lots using FIFO (first-in, first-out).

    Each sale may consume shares from one or more vest lots. For each
    consumed segment a detail row is produced with full audit columns.

    Returns (detail_rows, remaining_lots).
    """
    lot_queue = deque(
        {**lot, 'remaining': lot['net_shares']}
        for lot in lots
    )

    detail_rows = []

    for sale in sales:
        fx_sale          = get_rate(rates, sale['sale_date'])
        sale_price_cad   = sale['price_usd'] * fx_sale
        remaining_to_sell = sale['shares_sold']

        while remaining_to_sell > 1e-6:
            if not lot_queue:
                print(
                    f"Warning: sale on {sale['sale_date']} requires "
                    f"{remaining_to_sell:.6f} more shares than available in vest lots. "
                    f"Check that your Releases Report covers the full date range.",
                    file=sys.stderr
                )
                break

            lot  = lot_queue[0]
            take = min(lot['remaining'], remaining_to_sell)

            fx_vest           = get_rate(rates, lot['vest_date'])
            acb_per_share_cad = lot['price_usd'] * fx_vest

            proceeds_usd  = take * sale['price_usd']
            proceeds_cad  = take * sale_price_cad
            acb_usd       = take * lot['price_usd']
            acb_cad       = take * acb_per_share_cad
            gain_loss_usd = proceeds_usd - acb_usd
            gain_loss_cad = proceeds_cad - acb_cad

            detail_rows.append({
                'tax_year':           sale['sale_date'].year,
                'vest_date':          lot['vest_date'],
                'vest_order':         lot['order'],
                'vest_price_usd':     round(lot['price_usd'], 4),
                'fx_rate_vest':       round(fx_vest, 6),
                'acb_per_share_cad':  round(acb_per_share_cad, 4),
                'sale_date':          sale['sale_date'],
                'sale_order':         sale['order'],
                'sale_price_usd':     round(sale['price_usd'], 4),
                'fx_rate_sale':       round(fx_sale, 6),
                'sale_price_cad':     round(sale_price_cad, 4),
                'shares':             round(take, 6),
                'proceeds_usd':       round(proceeds_usd, 2),
                'proceeds_cad':       round(proceeds_cad, 2),
                'acb_usd':            round(acb_usd, 2),
                'acb_cad':            round(acb_cad, 2),
                'gain_loss_usd':      round(gain_loss_usd, 2),
                'gain_loss_cad':      round(gain_loss_cad, 2),
            })

            lot['remaining']   -= take
            remaining_to_sell  -= take

            if lot['remaining'] < 1e-6:
                lot_queue.popleft()

    remaining_lots = [
        {
            'vest_date':  lot['vest_date'],
            'order':      lot['order'],
            'price_usd':  round(lot['price_usd'], 4),
            'net_shares': round(lot['net_shares'], 6),
            'remaining':  round(lot['remaining'], 6),
        }
        for lot in lot_queue
        if lot['remaining'] > 1e-6
    ]

    if year_filter:
        detail_rows = [r for r in detail_rows if r['tax_year'] == year_filter]

    return detail_rows, remaining_lots


# ── Summary ───────────────────────────────────────────────────────────────────

def summarize(detail_rows):
    """Aggregate detail rows into one summary row per tax year."""
    totals = {}
    for row in detail_rows:
        year = row['tax_year']
        if year not in totals:
            totals[year] = {
                'tax_year':             year,
                'num_sales':            0,
                'total_shares_sold':    0.0,
                'total_proceeds_usd':   0.0,
                'total_proceeds_cad':   0.0,
                'total_acb_usd':        0.0,
                'total_acb_cad':        0.0,
                'total_gain_loss_usd':  0.0,
                'total_gain_loss_cad':  0.0,
            }
        s = totals[year]
        s['num_sales']           += 1
        s['total_shares_sold']   += row['shares']
        s['total_proceeds_usd']  += row['proceeds_usd']
        s['total_proceeds_cad']  += row['proceeds_cad']
        s['total_acb_usd']       += row['acb_usd']
        s['total_acb_cad']       += row['acb_cad']
        s['total_gain_loss_usd'] += row['gain_loss_usd']
        s['total_gain_loss_cad'] += row['gain_loss_cad']

    for s in totals.values():
        s['total_shares_sold']   = round(s['total_shares_sold'],  6)
        s['total_proceeds_usd']  = round(s['total_proceeds_usd'], 2)
        s['total_proceeds_cad']  = round(s['total_proceeds_cad'], 2)
        s['total_acb_usd']       = round(s['total_acb_usd'],      2)
        s['total_acb_cad']       = round(s['total_acb_cad'],      2)
        s['total_gain_loss_usd'] = round(s['total_gain_loss_usd'],2)
        s['total_gain_loss_cad'] = round(s['total_gain_loss_cad'],2)
        # Tax filing fields — CAD totals, one entry covers the whole year
        s['proceeds']   = s['total_proceeds_cad']
        s['cost_base']  = s['total_acb_cad']
        s['gain_loss']  = s['total_gain_loss_cad']

    return sorted(totals.values(), key=lambda x: x['tax_year'])


# ── CSV output ────────────────────────────────────────────────────────────────

DETAIL_FIELDS = [
    'tax_year',
    'vest_date',          'vest_order',        'vest_price_usd',
    'fx_rate_vest',       'acb_per_share_cad',
    'sale_date',          'sale_order',         'sale_price_usd',
    'fx_rate_sale',       'sale_price_cad',
    'shares',
    'proceeds_usd',       'proceeds_cad',
    'acb_usd',            'acb_cad',
    'gain_loss_usd',      'gain_loss_cad',
]

SUMMARY_FIELDS = [
    'tax_year',           'num_sales',          'total_shares_sold',
    'total_proceeds_usd', 'total_proceeds_cad',
    'total_acb_usd',      'total_acb_cad',
    'total_gain_loss_usd','total_gain_loss_cad',
    # Schedule 3 / tax filing fields (CAD, one row per year)
    'proceeds',           'cost_base',          'gain_loss',
]

REMAINING_FIELDS = [
    'vest_date', 'order', 'price_usd', 'net_shares', 'remaining',
]


def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    print(f"  Written: {os.path.abspath(path)}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    args = parse_args()

    err = validate_args(args)
    if err:
        print(f"Error: {err}")
        print("Run with --help for usage information.")
        sys.exit(1)

    # ── Load CSV text ──
    if args.zip:
        print(f"Reading from zip: {args.zip}")
        releases_text, withdrawals_text = load_from_zip(args.zip)
    elif args.releases:
        print(f"Releases:    {args.releases}")
        print(f"Withdrawals: {args.withdrawals}")
        releases_text, withdrawals_text = load_from_files(args.releases, args.withdrawals)
    else:
        releases_text, withdrawals_text = auto_detect_files(args.no_confirm)

    # ── Parse ──
    lots  = parse_releases(releases_text)
    sales = parse_withdrawals(withdrawals_text)

    if not lots:
        sys.exit("Error: No vest records found in Releases Report.")
    if not sales:
        sys.exit("Error: No sale records found in Withdrawals Report.")

    print(f"\nParsed {len(lots)} vest lot(s) across "
          f"{len(set(l['vest_date'] for l in lots))} vest date(s).")
    print(f"Parsed {len(sales)} sale event(s).")

    # ── Exchange rates ──
    all_dates = [l['vest_date'] for l in lots] + [s['sale_date'] for s in sales]
    # Fetch 10 extra days before the earliest date so weekends/holidays at the
    # range boundary are covered by the fill-forward logic.
    rates = fetch_boc_rates(min(all_dates) - timedelta(days=10), max(all_dates))

    # ── FIFO matching ──
    detail_rows, remaining_lots = run_fifo(lots, sales, rates, year_filter=args.year)
    summary_rows = summarize(detail_rows)

    # ── Write output ──
    out = args.output_dir
    print("\nWriting output files:")
    write_csv(os.path.join(out, "capital_gains_detail.csv"),  DETAIL_FIELDS,    detail_rows)
    write_csv(os.path.join(out, "capital_gains_summary.csv"), SUMMARY_FIELDS,   summary_rows)
    write_csv(os.path.join(out, "lots_remaining.csv"),        REMAINING_FIELDS, remaining_lots)

    # ── Console summary ──
    print("\n── Capital Gains Summary " + "─" * 44)
    for s in summary_rows:
        sign = "GAIN" if s['total_gain_loss_cad'] >= 0 else "LOSS"
        print(
            f"  {s['tax_year']}  "
            f"${s['total_gain_loss_cad']:>10,.2f} CAD  ({sign})  "
            f"{s['num_sales']} lot-segments  "
            f"{s['total_shares_sold']:.3f} shares"
        )
    print("─" * 68)

    # ── Tax filing block (one entry per year, copy-paste into tax software) ──
    print("\n── Tax Filing (CAD) " + "─" * 49)
    print(f"  {'Year':<6}  {'Proceeds':>12}  {'Cost Base':>12}  {'Gain (Loss)':>12}")
    print(f"  {'─'*6}  {'─'*12}  {'─'*12}  {'─'*12}")
    for s in summary_rows:
        print(
            f"  {s['tax_year']:<6}  "
            f"${s['proceeds']:>11,.2f}  "
            f"${s['cost_base']:>11,.2f}  "
            f"${s['gain_loss']:>11,.2f}"
        )
    print("─" * 68)
    print("  (Enter one row per year; expenses = $0.00)")

    if remaining_lots:
        total_remaining = sum(lot['remaining'] for lot in remaining_lots)
        print(f"\nNote: {total_remaining:.3f} shares remain unsold (see lots_remaining.csv).")

    if args.year and not detail_rows:
        print(f"\nNote: No transactions found for tax year {args.year}.")


if __name__ == "__main__":
    main()
