<p align="right"><a href="README.md">Русский</a></p>

# Stock sync for Wildberries

A seller ships from their own warehouse and updates marketplace stock by hand. Updates lag, and customers order items that are gone. This service reads the warehouse export every minute and sends the stock to Wildberries.

![Status page: 12 items updated, 2 rejected, 3 bad rows in the file](docs/status.jpg)

## Try it in a minute

You only need Python 3.12. The demo uses fictional data and a local Wildberries stub, so no token or network access is required.

```sh
python3 demo.py
```

Open http://127.0.0.1:8899/. The export contains deliberate errors to show how the service reports them. The page is in Russian.

## How it behaves

- **One error doesn't block the rest.** A bad row or rejected item is listed with a reason, and everything else goes through.
- **It sends only changes.** A full check runs every 30 minutes.
- **It respects the rate limit.** All threads share one queue. After a rate-limit response, the service pauses and carries on.
- **It handles several warehouses.** A failure in one doesn't stop another, and unlisted warehouses are left alone.
- **It keeps the token out of the request log.**

**A rule to discuss before launch:** if the export is missing or over an hour old, known items are set to a stock of 1 so that listings stay in search. The assignment asked for this. The risk is selling an item you don't have.

## Run with your own account

```sh
cp .env.example .env       # token and warehouse names
python3 -m wbstocks        # runs continuously, status at http://127.0.0.1:8080/
python3 -m wbstocks --once # a single pass
```

`exchange/stocks.csv` has the columns `баркод;склад;остаток` (barcode, warehouse, stock). Other settings are in [config.py](wbstocks/config.py).

Tests: `python3 -m unittest discover -s tests -t .`

Built for a test assignment and checked against a training environment. It has not run in a live shop. The code was written with Claude Code.
