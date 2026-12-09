# Performance report

Builds `performance_report.html`: a shareable, percentage-only page about one follower's results in the vault
(cumulative return, principal deployed, where the profit went, monthly returns, Sharpe, drawdown, BTC benchmark).

    python3 -m report.build_report            # fetch live data from the Hyperliquid API
    python3 -m report.build_report --pdf      # also render performance_report.pdf (A4, needs Chrome/Chromium)
    python3 -m report.build_report --cache    # also keep raw responses in report/cache/ (gitignored, has your address)

- Reads `VAULT_ADDRESS` and `USER_ADDRESS` from `.env`. No extra dependencies (standard library only).
- `template.html` is the page; the script injects the computed data at `__DATA__`.
- The output must not contain addresses or amounts. The script asserts there is no `0x` in the HTML.
- Method and decisions: wiki page `Vaultrapport/Methode`.
- Re-running gives slightly different numbers as the vault moves. Publish the result as a new artifact version.
