"""Build the shareable, percentage-only performance page for one vault follower.

Usage (from the repo root, with VAULT_ADDRESS and USER_ADDRESS in .env):
    python -m report.build_report            # fetch live data, write performance_report.html
    python -m report.build_report --cache    # also keep the raw API responses in report/cache/

Method: see the wiki page Vaultrapport/Methode. In short:
  * Vault index = chain-linked (delta pnl / account value) from the vault's portfolio history,
    stitched from the allTime (coarse), month (12h) and week (3h) series.
  * My equity = units * index, units from my deposits/withdrawals, scaled to the live equity.
  * Withdrawals are "profit first": profit up to (equity - principal), the rest is principal.
The output contains percentages and months only: no amounts, no addresses.
"""
import argparse, bisect, json, math, os, statistics as ST, urllib.request
import datetime as D
from pathlib import Path

HERE = Path(__file__).parent
DAY = 86_400_000
API = "https://api.hyperliquid.xyz/info"
IGNORED_REDEPOSIT = "290.586652"  # April distribution and the same-hour redeposit: net zero, ignored


def post(body):
    req = urllib.request.Request(API, json.dumps(body).encode(), {"content-type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=60))


def load_env():
    env = HERE.parent / ".env"
    if env.exists():  # minimal .env reader, so python-dotenv is not required
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
    return os.environ["VAULT_ADDRESS"].lower(), os.environ["USER_ADDRESS"]


def fetch(vault, user, cache):
    vd = post({"type": "vaultDetails", "vaultAddress": vault, "user": user})
    ledger = post({"type": "userNonFundingLedgerUpdates", "user": user, "startTime": 0})
    first = min(x["time"] for x in ledger if x["delta"].get("vault", "").lower() == vault)
    now = int(D.datetime.now().timestamp() * 1000)
    btc = post({"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "4h",
                                                  "startTime": first - 10 * DAY, "endTime": now}})
    if cache:
        (HERE / "cache").mkdir(exist_ok=True)
        for n, o in (("vd", vd), ("ledger", ledger), ("btc", btc)):
            (HERE / "cache" / f"{n}.json").write_text(json.dumps(o))
    return vd, ledger, btc


def month_start(y, m):
    return int(D.datetime(y, m, 1, tzinfo=D.timezone.utc).timestamp() * 1000)


def build(vd, ledger, btc, vault):
    P = dict(vd["portfolio"])

    def ser(k):
        p = P[k]
        return ([a[0] for a in p["accountValueHistory"]], [float(a[1]) for a in p["accountValueHistory"]],
                [float(a[1]) for a in p["pnlHistory"]])

    S0, S1, S2 = ser("allTime"), ser("month"), ser("week")
    # --- vault index: coarse (allTime) until the month window starts, then 12h, then 3h
    T, X, cur, cursor = [S0[0][0]], [1.0], 1.0, None

    def run(S, stop):
        nonlocal cur, cursor
        tt, a, q = S
        for i in range(1, len(tt)):
            if cursor is not None and tt[i - 1] < cursor:
                continue
            r = (q[i] - q[i - 1]) / a[i - 1] if a[i - 1] > 1 else 0
            cur *= 1 + r
            T.append(tt[i]); X.append(cur); cursor = tt[i]
            if stop(tt[i]):
                return
    run(S0, lambda t: t >= S1[0][0]); run(S1, lambda t: t >= S2[0][0]); run(S2, lambda t: False)

    def interp(ts, xs, t):
        j = bisect.bisect(ts, t)
        if j == 0: return xs[0]
        if j >= len(ts): return xs[-1]
        f = (t - ts[j - 1]) / (ts[j] - ts[j - 1])
        return xs[j - 1] + f * (xs[j] - xs[j - 1])
    I = lambda t: interp(T, X, t)

    # --- my events: (time, signed requested amount, signed cash, commission)
    ev = []
    for x in ledger:
        e, t = x["delta"], x["time"]
        if e.get("vault", "").lower() != vault: continue
        if e["type"] == "vaultDeposit" and e["usdc"] != IGNORED_REDEPOSIT:
            ev.append((t, float(e["usdc"]), float(e["usdc"]), 0.0))
        elif e["type"] == "vaultWithdraw":
            ev.append((t, -float(e["requestedUsd"]), -float(e["netWithdrawnUsd"]), float(e["commission"])))
    ev.sort()
    t0, now = ev[0][0], T[-1]
    actual = float(vd["followerState"]["vaultEquity"])
    scale = actual / (sum(f / I(t) for t, f, _, _ in ev) * I(now))
    cash_net = sum(c for _, _, c, _ in ev)
    print(f"profit (cash basis) {actual - cash_net:,.2f} vs Hyperliquid allTimePnl "
          f"{float(vd['followerState']['allTimePnl']):,.2f}; scale {scale:.4f}")

    def equity(t):
        return sum(f / I(x) for x, f, _, _ in ev if x <= t) * scale * I(t)
    def cash_in(t):
        return sum(c for x, _, c, _ in ev if x <= t)

    pts = []; t = t0 - 3_600_000
    while t < now: pts.append(t); t += DAY // 2
    pts.append(now)
    daily = [(t, equity(t), cash_in(t)) for t in pts]

    # --- monthly return on capital at work (Modified Dietz)
    months, d0 = [], D.datetime.utcfromtimestamp(t0 / 1000)
    y, m = d0.year, d0.month
    while month_start(y, m) < now:
        s, (ny, nm) = month_start(y, m), ((y + 1, 1) if m == 12 else (y, m + 1))
        en = min(month_start(ny, nm), now); s_ = max(s, t0)
        e0 = equity(s_ - 1) if s_ > t0 else 0
        fl = [(x, f) for x, f, _, _ in ev if s_ <= x < en]
        cap = e0 + sum(f * (en - x) / (en - s_) for x, f in fl)
        pnl = equity(en) - e0 - sum(f for _, f in fl)
        months.append(dict(label=D.date(y, m, 1).strftime("%b %Y"), pnl=pnl, cap=cap,
                           ret=round(pnl / cap * 100, 2) if cap > 0 else 0, partial=en == now))
        y, m = ny, nm

    # --- profit-first withdrawals
    paid_total = sum(f for _, f, _, _ in ev if f > 0)
    steps, Pr, B, Q, wd_month = [], 0.0, 0.0, 0.0, {}
    for t, f, c, fee in ev:
        if f > 0: Pr += f
        else:
            out = -f; avail = max(equity(t - 1) - Pr, 0); p = min(out, avail)
            Pr -= out - p; Q += out - p; B += p - fee
            k = D.datetime.utcfromtimestamp(t / 1000).strftime("%b %Y"); wd_month[k] = wd_month.get(k, 0) + (p - fee)
        steps.append((t, Pr, B))
    def PB(t):
        r = (0.0, 0.0)
        for st, p, b in steps:
            if st <= t: r = (p, b)
        return r
    peakP = max(p for _, p, _ in steps)
    series = []
    for t, E, _ in daily:
        Pt, Bt = PB(t)
        series.append([t, round((I(t) / I(t0) - 1) * 100, 2), round(Pt / peakP * 100, 1),
                       round((E - Pt) / paid_total * 100, 2), round(Bt / paid_total * 100, 2),
                       round(Pt / paid_total * 100, 2)])
    dep, c, prev = [[t0, 0]], 0.0, 0.0
    for t, f, _, _ in ev:
        if f > 0:
            c += f; dep += [[t, round(prev / paid_total * 100, 2)], [t, round(c / paid_total * 100, 2)]]; prev = c
    dep.append([now, 100.0])
    peakcap = max(m["cap"] for m in months)
    def mstart(lab): return int(D.datetime.strptime(lab, "%b %Y").replace(tzinfo=D.timezone.utc).timestamp() * 1000)
    out_months = []
    for i, m in enumerate(months):
        s = max(mstart(m["label"]), t0); e = mstart(months[i + 1]["label"]) if i + 1 < len(months) else now
        prin = sum(PB(s + (e - s) * (j + .5) / 40)[0] for j in range(40)) / 40 / peakP * 100
        w = wd_month.get(m["label"], 0)
        out_months.append(dict(label=m["label"], ret=m["ret"], cap=round(m["cap"] / peakcap * 100, 1),
                               partial=m["partial"], prin=round(prin),
                               wd=round(w / m["pnl"] * 100) if m["pnl"] > 0 and w > 0 else None))
    Pn, Bn = PB(now)
    profit = equity(now) - Pn + Bn
    avgcap = sum(daily[i - 1][2] * (daily[i][0] - daily[i - 1][0]) for i in range(1, len(daily))) / (now - t0)

    # --- Sharpe (weekly, averaged over 7 week-grid offsets), BTC benchmark, drawdown
    ct = [x["t"] for x in btc]; cc = [float(x["c"]) for x in btc]
    B_ = lambda t: cc[max(bisect.bisect(ct, t) - 1, 0)]
    def stats(vals):
        r = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]
        mu, sd, n = ST.mean(r), ST.stdev(r), len(r); sp = mu / sd
        se = math.sqrt((1 + 0.5 * sp * sp) / n) * math.sqrt(52); sr = sp * math.sqrt(52)
        return dict(sr=sr, lo=sr - 1.96 * se, hi=sr + 1.96 * se, n=n, win=100 * sum(x > 0 for x in r) / n,
                    vol=sd * math.sqrt(52) * 100)
    def avg_stats(f):
        out = []
        for off in range(7):
            b = [t0 + off * DAY + k * 7 * DAY for k in range(int((now - t0 - off * DAY) // (7 * DAY)) + 1)]
            out.append(stats([f(t) for t in b]))
        return {k: ST.mean(o[k] for o in out) for k in out[0]}
    def maxdd(ts, vs):
        pk = m = 0
        for t, v in zip(ts, vs):
            if t < t0: continue
            pk = max(pk, v); m = min(m, v / pk - 1)
        return m * 100
    sv, sb = avg_stats(I), avg_stats(B_)
    sv["mdd"], sb["mdd"] = maxdd(T, X), maxdd(ct, cc)

    return dict(
        series=series, months=out_months, dep=dep,
        twr=round((I(now) / I(t0) - 1) * 100, 1), roc=round((actual - cash_net) / avgcap * 100, 1),
        sharpe=round(sv["sr"], 1), sh_lo=round(sv["lo"], 1), sh_hi=round(sv["hi"], 1),
        mdd=round(sv["mdd"], 1), winw=round(sv["win"]), nweeks=round(sv["n"]), vol=round(sv["vol"]),
        btc_sharpe=round(sb["sr"], 1), btc_lo=round(sb["lo"], 1), btc_hi=round(sb["hi"], 1),
        btc_mdd=round(sb["mdd"], 1), btc_vol=round(sb["vol"]), btc_tot=round((B_(now) / B_(t0) - 1) * 100),
        startlabel=D.datetime.utcfromtimestamp(t0 / 1000).strftime("%-d %b %Y"),
        endlabel=D.datetime.utcfromtimestamp(now / 1000).strftime("%-d %b %Y"),
        months_n=round(vd["followerState"]["daysFollowing"] / 30.4),
        banked_pct_of_profit=round(Bn / profit * 100), banked_vs_paid=round(Bn / paid_total * 100, 1),
        unreal_vs_paid=round((equity(now) - Pn) / paid_total * 100, 1), princ_vs_paid=round(Pn / paid_total * 100, 1),
        princ_returned_pct=round(Q / paid_total * 100, 1),
        cash_back_pct=round((Bn + Q) / paid_total * 100, 1),          # profit + principal received as cash, % of deposits
        vault_pct=round(equity(now) / paid_total * 100, 1),            # equity still in the vault, % of deposits
        tvpi=round((equity(now) + Bn + Q) / paid_total * 100, 1))      # cash back + vault value, % of deposits (100 = break-even)


def to_pdf(html: Path) -> Path:
    import shutil, subprocess
    cands = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
             "/Applications/Chromium.app/Contents/MacOS/Chromium",
             shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser")]
    chrome = next((c for c in cands if c and Path(c).exists()), None)
    if not chrome:
        raise SystemExit("No Chrome/Chromium found for --pdf")
    pdf = html.with_suffix(".pdf")
    subprocess.run([chrome, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={pdf}", html.resolve().as_uri()], check=True, capture_output=True)
    return pdf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", action="store_true", help="keep raw API responses in report/cache/ (contains your address: gitignored)")
    ap.add_argument("--pdf", action="store_true", help="also render a PDF next to the HTML (needs Chrome/Chromium)")
    ap.add_argument("--out", default=str(HERE.parent / "performance_report.html"))
    a = ap.parse_args()
    vault, user = load_env()
    data = build(*fetch(vault, user, a.cache), vault)
    html = (HERE / "template.html").read_text().replace("__DATA__", json.dumps(data))
    # safety net: the shared page must not contain addresses
    assert "0x" not in html.lower(), "address found in output"
    Path(a.out).write_text(html)
    print({k: v for k, v in data.items() if k not in ("series", "months", "dep")})
    print("wrote", a.out)
    if a.pdf:
        print("wrote", to_pdf(Path(a.out)))


if __name__ == "__main__":
    main()
