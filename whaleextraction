import json
import time
import requests
from collections import defaultdict

DATA_API = "https://polymarket.com"
PBOT_ADDRESS = "0x..."  # <-- Paste PBot-10's 0x wallet address here
MIN_MATCHES = 3         # Minimum times a wallet must appear right before PBot

def get_user_trades(user_address: str, limit: int = 200) -> list[dict]:
    resp = requests.get(
        f"{DATA_API}/trades",
        params={"user": user_address.lower(), "limit": limit},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()

def get_market_trades(condition_id: str, limit: int = 500) -> list[dict]:
    resp = requests.get(
        f"{DATA_API}/trades",
        params={"market": condition_id, "limit": limit},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()

def extract_whale_list():
    print(f"Pulling last 200 trades for PBot-10 ({PBOT_ADDRESS})...")
    pbot_trades = [t for t in get_user_trades(PBOT_ADDRESS, limit=200) if t.get("side") == "BUY"]

    by_market = defaultdict(list)
    for t in pbot_trades:
        by_market[t["conditionId"]].append(t)

    print(f"Found {len(pbot_trades)} buys across {len(by_market)} markets. Scanning order history...\n")

    whale_stats = defaultdict(lambda: {"matches": 0, "delays": [], "ratios": []})

    for cond_id, p_list in by_market.items():
        try:
            m_trades = get_market_trades(cond_id, limit=500)
        except Exception as e:
            print(f"[WARN] Skipped market {cond_id[:10]}...: {e}")
            continue

        for p in p_list:
            p_time = int(p["timestamp"])
            p_outcome = p["outcome"]
            p_usd = float(p["price"]) * float(p["size"])

            for m in m_trades:
                trader = m.get("proxyWallet", "").lower()
                if not trader or trader == PBOT_ADDRESS.lower():
                    continue
                if m.get("side") != "BUY" or m.get("outcome") != p_outcome:
                    continue

                delay = p_time - int(m["timestamp"])
                if 0 <= delay <= 6:
                    m_usd = float(m["price"]) * float(m["size"])
                    if m_usd >= p_usd * 1.5:
                        whale_stats[trader]["matches"] += 1
                        whale_stats[trader]["delays"].append(delay)
                        whale_stats[trader]["ratios"].append(p_usd / m_usd)

        time.sleep(0.25)

    ranked = sorted(
        [(w, d) for w, d in whale_stats.items() if d["matches"] >= MIN_MATCHES],
        key=lambda x: x[1]["matches"],
        reverse=True,
    )

    confirmed_addresses = []
    print("=== CONFIRMED TARGET WHALES FOR PBOT-10 ===")
    for wallet, stats in ranked:
        avg_delay = sum(stats["delays"]) / len(stats["delays"])
        avg_ratio = sum(stats["ratios"]) / len(stats["ratios"]) * 100
        print(
            f"• {wallet} | Matches: {stats['matches']} | "
            f"Avg Delay: {avg_delay:.1f}s | PBot Copy Ratio: ~{avg_ratio:.1f}%"
        )
        print(f"  Profile: https://polymarket.com{wallet}")
        confirmed_addresses.append(wallet)

    with open("whales.json", "w") as f:
        json.dump(confirmed_addresses, f, indent=2)

    print(f"\nSaved {len(confirmed_addresses)} confirmed whale addresses to whales.json!")

if __name__ == "__main__":
    extract_whale_list()
