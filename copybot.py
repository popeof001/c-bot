import os
import csv
import json
import time
import requests
from datetime import datetime
from dotenv import load_dotenv
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType, BalanceAllowanceParams, AssetType
from py_clob_client.order_builder.constants import BUY

load_dotenv()

# ==========================================
# 1. CONFIGURATION & RISK GUARDRAILS
# ==========================================
HOST = "https://polymarket.com"
DATA_API = "https://polymarket.com"
GAMMA_API = "https://polymarket.com"
CHAIN_ID = 137

PRIVATE_KEY = os.getenv("POLYMARKET_PRIVATE_KEY")
PROXY_ADDRESS = os.getenv("POLYMARKET_PROXY_ADDRESS")
DRY_RUN = os.getenv("DRY_RUN", "True").lower() == "true"

# Load target whales automatically from extract_whales.py output
with open("whales.json", "r") as f:
    TARGET_WHALES = json.load(f)

# Risk & Sizing Rules (0.5% - 1.0% per order, 3% per round)
STARTING_SIM_BANKROLL = 1000.0
COPY_RATIO = 0.05               # Mirror 5% of whale's dollar bet...
MAX_ORDER_PCT = 0.01            # ...capped at 1.0% of bankroll per order ($10 on $1,000)
MAX_MARKET_PCT = 0.03           # ...capped at 3.0% of bankroll per round ($30 on $1,000)
MIN_SHARES = 5.0                # Polymarket minimum order size

# Anti-Trap & Price Filters
MAX_ENTRY_PRICE = 0.85          # Blocks 96c-99c "picking up pennies" sweeps
MAX_SLIPPAGE_CENTS = 0.02       # Max +2c above whale's fill price
MAX_TRADE_AGE_SEC = 10          # Ignore stale whale fills older than 10s
ALLOWED_KEYWORDS = ["bitcoin", "btc"]  # High-liquidity BTC rounds only

# Session & Timer Controls
RUN_DURATION_HOURS = 3.0        # Stops & prints final PnL report after 3 hours
DAILY_LOSS_LIMIT_PCT = 0.05     # 5% max drawdown kill switch
POLL_INTERVAL_SEC = 1.5
PNL_CHECK_INTERVAL_SEC = 30
LOG_FILE = "paper_trades.csv"

# ==========================================
# 2. INITIALIZE CLIENT & STATE
# ==========================================
client = ClobClient(
    HOST,
    key=PRIVATE_KEY,
    chain_id=CHAIN_ID,
    signature_type=2,
    funder=PROXY_ADDRESS,
)
if not DRY_RUN:
    client.set_api_creds(client.create_or_derive_api_creds())

seen_tx_hashes = set()
market_exposure = {}     # conditionId -> total USDC spent
market_direction = {}    # conditionId -> "Up" or "Down" (One-side lock)
open_positions = []      # Tracks open simulated/live fills
sim_cash = STARTING_SIM_BANKROLL
realized_pnl = 0.0
wins = 0
losses = 0


def init_csv():
    if not os.path.exists(LOG_FILE):
        with open(LOG_FILE, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "timestamp", "market", "condition_id", "outcome",
                "whale_price", "bot_price", "shares", "cost_usd",
                "status", "payout_usd", "net_pnl"
            ])


def append_csv(row: list):
    with open(LOG_FILE, "a", newline="") as f:
        csv.writer(f).writerow(row)


def get_usdc_balance() -> float:
    if DRY_RUN:
        return sim_cash
    resp = client.get_balance_allowance(
        BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
    )
    return float(resp.get("balance", 0)) / 1e6


def get_best_ask(token_id: str) -> tuple[float | None, float]:
    book = client.get_order_book(token_id)
    if not book.asks:
        return None, 0.0
    best_ask_order = min(book.asks, key=lambda x: float(x.price))
    return float(best_ask_order.price), float(best_ask_order.size)


def fetch_recent_whale_trades(whale_address: str) -> list[dict]:
    resp = requests.get(
        f"{DATA_API}/trades",
        params={"user": whale_address.lower(), "limit": 10},
        timeout=5,
    )
    resp.raise_for_status()
    return resp.json()


def check_resolutions():
    """Poll Polymarket Gamma API to settle finished rounds and calculate PnL."""
    global sim_cash, realized_pnl, wins, losses
    still_open = []

    for pos in open_positions:
        try:
            resp = requests.get(
                f"{GAMMA_API}/markets",
                params={"condition_ids": pos["condition_id"]},
                timeout=5,
            )
            markets = resp.json()
            if not markets or not markets[0].get("closed"):
                still_open.append(pos)
                continue

            market = markets[0]
            outcomes = market.get("outcomes", [])
            prices = market.get("outcomePrices", [])
            if isinstance(outcomes, str):
                outcomes = json.loads(outcomes)
                prices = json.loads(prices)

            winning_outcome = None
            for out_name, out_price in zip(outcomes, prices):
                if float(out_price) >= 0.99:
                    winning_outcome = out_name
                    break

            if winning_outcome is None:
                still_open.append(pos)
                continue

            won = (winning_outcome.lower() == pos["outcome"].lower())
            payout = round(pos["shares"] * 1.0, 2) if won else 0.0
            pnl = round(payout - pos["cost"], 2)

            if DRY_RUN:
                sim_cash = round(sim_cash + payout, 2)

            realized_pnl = round(realized_pnl + pnl, 2)
            if won:
                wins += 1
            else:
                losses += 1

            status_tag = "WIN" if won else "LOSS"
            print(
                f"\n[SETTLED - {status_tag}] {pos['title']} ({pos['outcome']}) | "
                f"Cost: ${pos['cost']:.2f} -> Payout: ${payout:.2f} | "
                f"Trade PnL: ${pnl:+.2f} | Session PnL: ${realized_pnl:+.2f} ({wins}W-{losses}L)\n"
            )
            append_csv([
                datetime.now().isoformat(timespec="seconds"),
                pos["title"], pos["condition_id"], pos["outcome"],
                pos["whale_price"], pos["bot_price"], pos["shares"],
                pos["cost"], status_tag, payout, pnl
            ])
        except Exception as e:
            print(f"[WARN] Resolution check error: {e}")
            still_open.append(pos)

    open_positions[:] = still_open


def process_trade(trade: dict, starting_bankroll: float):
    global sim_cash
    tx_hash = trade.get("transactionHash")
    if not tx_hash or tx_hash in seen_tx_hashes:
        return
    seen_tx_hashes.add(tx_hash)

    if trade.get("side") != "BUY":
        return

    if time.time() - int(trade.get("timestamp", 0)) > MAX_TRADE_AGE_SEC:
        return

    title = trade.get("title", "")
    if not any(kw in title.lower() for kw in ALLOWED_KEYWORDS):
        return

    condition_id = trade["conditionId"]
    outcome = trade["outcome"]

    # 1. One-Side-Per-Market Lock (Prevents betting on both sides of the same round)
    if condition_id in market_direction and market_direction[condition_id] != outcome:
        print(f"[SKIP HEDGE] Locked to {market_direction[condition_id]} on {title}; ignoring {outcome}")
        return

    # 2. Hard Max Entry Price Cap (Blocks 96c-99c sweeps)
    whale_price = float(trade["price"])
    if whale_price > MAX_ENTRY_PRICE:
        print(f"[SKIP HIGH ODDS] Whale bought @ {whale_price:.2f} > {MAX_ENTRY_PRICE:.2f} cap")
        return

    # 3. Drawdown Kill Switch
    current_equity = get_usdc_balance() + sum(p["cost"] for p in open_positions)
    if current_equity < starting_bankroll * (1 - DAILY_LOSS_LIMIT_PCT):
        raise SystemExit("KILL SWITCH TRIGGERED: 5% session drawdown limit reached.")

    # 4. 0.5% - 1.0% Risk-Capped Position Sizing
    whale_usd = whale_price * float(trade["size"])
    max_order_usd = current_equity * MAX_ORDER_PCT
    max_market_usd = current_equity * MAX_MARKET_PCT
    already_spent = market_exposure.get(condition_id, 0.0)
    remaining_budget = max(0.0, max_market_usd - already_spent)

    target_usd = min(whale_usd * COPY_RATIO, max_order_usd, remaining_budget)
    if target_usd <= 0:
        return

    # 5. Live Order-Book Slippage Check
    token_id = trade["asset"]
    best_ask, available_shares = get_best_ask(token_id)
    if best_ask is None:
        return

    max_allowed_price = min(MAX_ENTRY_PRICE, round(whale_price + MAX_SLIPPAGE_CENTS, 2))
    if best_ask > max_allowed_price:
        print(f"[SKIP SLIPPAGE] Whale @ {whale_price:.2f}, live ask {best_ask:.2f} > {max_allowed_price:.2f}")
        return

    shares_to_buy = round(min(target_usd / best_ask, available_shares), 2)
    if shares_to_buy < MIN_SHARES:
        print(f"[SKIP SIZE] {shares_to_buy} shares < {MIN_SHARES} minimum")
        return

    final_cost = round(shares_to_buy * best_ask, 2)
    if get_usdc_balance() < final_cost:
        print("[SKIP CASH] Insufficient available cash for order.")
        return

    print(
        f"[FILL - {'SIM' if DRY_RUN else 'LIVE'}] {title} ({outcome}) | "
        f"{shares_to_buy} shares @ {best_ask:.2f} (${final_cost:.2f})"
    )

    if DRY_RUN:
        sim_cash = round(sim_cash - final_cost, 2)
    else:
        order_args = OrderArgs(price=best_ask, size=shares_to_buy, side=BUY, token_id=token_id)
        signed = client.create_order(order_args)
        resp = client.post_order(signed, OrderType.FOK)
        if not resp.get("success"):
            print(f"   -> Order rejected: {resp}")
            return

    market_direction[condition_id] = outcome
    market_exposure[condition_id] = already_spent + final_cost
    open_positions.append({
        "title": title,
        "condition_id": condition_id,
        "outcome": outcome,
        "whale_price": whale_price,
        "bot_price": best_ask,
        "shares": shares_to_buy,
        "cost": final_cost,
    })


def main():
    if not TARGET_WHALES:
        raise SystemExit("whales.json is empty! Run extract_whales.py first.")

    init_csv()
    start_time = time.time()
    end_time = start_time + (RUN_DURATION_HOURS * 3600)
    last_pnl_check = 0.0
    starting_bankroll = get_usdc_balance()

    print(f"=== Starting {RUN_DURATION_HOURS}h Polymarket Copy Bot (DRY_RUN={DRY_RUN}) ===")
    print(f"Loaded {len(TARGET_WHALES)} whales from whales.json")
    print(f"Starting Bankroll: ${starting_bankroll:.2f} | Max Order (1%): ${starting_bankroll * MAX_ORDER_PCT:.2f}\n")

    for whale in TARGET_WHALES:
        for old in fetch_recent_whale_trades(whale):
            if "transactionHash" in old:
                seen_tx_hashes.add(old["transactionHash"])

    try:
        while time.time() < end_time:
            for whale in TARGET_WHALES:
                for trade in reversed(fetch_recent_whale_trades(whale)):
                    process_trade(trade, starting_bankroll)

            if time.time() - last_pnl_check >= PNL_CHECK_INTERVAL_SEC:
                check_resolutions()
                last_pnl_check = time.time()

            time.sleep(POLL_INTERVAL_SEC)
    except (KeyboardInterrupt, SystemExit) as e:
        print(f"\nStopping early: {e}")

    check_resolutions()
    total_trades = wins + losses
    win_rate = (wins / total_trades * 100) if total_trades > 0 else 0.0
    open_cost = sum(p["cost"] for p in open_positions)

    print("\n================ 3-HOUR SESSION REPORT ================")
    print(f"Settled Trades : {total_trades} ({wins} Wins / {losses} Losses | {win_rate:.1f}% Win Rate)")
    print(f"Realized PnL   : ${realized_pnl:+.2f}")
    print(f"Open Positions : {len(open_positions)} (${open_cost:.2f} still awaiting settlement)")
    print(f"Audit Log Saved: {LOG_FILE}")
    print("=======================================================")


if __name__ == "__main__":
    main()
