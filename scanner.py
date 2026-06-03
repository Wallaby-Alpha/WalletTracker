"""
Whale Buy Scanner
==================
Standalone Streamlit app — deploy on Streamlit Community Cloud (free).

- Wallet list persists in browser localStorage between sessions
- On each "Run Scan", checks all wallets for token purchases in the last 7 days
- Results sorted by most recent buy, with coordination signal (N wallets bought same coin)
"""

import io
import time
import requests
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from collections import defaultdict
from datetime import datetime, timezone, timedelta

# ── page config ───────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Whale Buy Scanner",
    page_icon="🐋",
    layout="wide",
)

st.markdown("""
<style>
    .stProgress > div > div { background-color: #89b4fa; }
    code { font-size: 0.78rem; }
    [data-testid="stSidebarContent"] { padding-top: 1.5rem; }
</style>
""", unsafe_allow_html=True)

# ── constants ─────────────────────────────────────────────────────────────────
SKIP_TOKENS = {
    "So11111111111111111111111111111111111111112",    # wSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",  # BONK (often noise)
}


# ── localStorage bridge ───────────────────────────────────────────────────────
# Stores both the Helius key and the wallet list client-side only.
# Uses a hidden text area that JS writes into, then Streamlit reads it via
# query params on the next interaction.
components.html("""
<script>
(function() {
    function send(type, payload) {
        window.parent.postMessage(Object.assign({type}, payload), '*');
    }

    // On load: push saved values up to Streamlit
    const key = localStorage.getItem('whale_helius_key');
    const wallets = localStorage.getItem('whale_wallet_list');
    if (key)     send('whs_key',     { value: key });
    if (wallets) send('whs_wallets', { value: wallets });
})();

window.addEventListener('message', function(e) {
    if (!e.data) return;
    if (e.data.type === 'whs_save_key')
        localStorage.setItem('whale_helius_key', e.data.value);
    if (e.data.type === 'whs_clear_key')
        localStorage.removeItem('whale_helius_key');
    if (e.data.type === 'whs_save_wallets')
        localStorage.setItem('whale_wallet_list', e.data.value);
    if (e.data.type === 'whs_clear_wallets')
        localStorage.removeItem('whale_wallet_list');
});
</script>
""", height=0)

# ── session state defaults ────────────────────────────────────────────────────
for k, v in [("helius_key", ""), ("wallet_list", ""), ("last_results", None)]:
    if k not in st.session_state:
        st.session_state[k] = v


# ── sidebar ───────────────────────────────────────────────────────────────────
with st.sidebar:
    st.title("🐋 Whale Buy Scanner")
    st.markdown("---")

    # Helius key
    helius_key = st.text_input(
        "Helius API Key",
        type="password",
        placeholder="Paste key — saved in your browser",
        value=st.session_state["helius_key"],
        key="helius_key_input",
    )
    remember_key = st.checkbox("Remember key", value=True, key="remember_key")

    if helius_key and helius_key != st.session_state["helius_key"]:
        st.session_state["helius_key"] = helius_key
        if remember_key:
            components.html(f"""
<script>
window.parent.postMessage({{type:'whs_save_key', value:'{helius_key}'}}, '*');
</script>""", height=0)

    st.markdown("---")

    # Settings
    st.markdown("### Settings")
    days_back    = st.slider("Lookback (days)", 1, 30, 7, key="days_back")
    sig_limit    = st.slider("Tx depth per wallet", 50, 500, 100, 50, key="sig_limit",
                              help="How many recent transactions to scan per wallet. More = slower but more complete.")
    coord_threshold = st.slider("Coordination signal: N+ wallets", 2, 10, 2, key="coord_threshold",
                                 help="Flag a token when this many wallets bought it")

    st.markdown("---")
    st.caption("Get a free key at [helius.dev](https://helius.dev)")


HELIUS_URL = f"https://mainnet.helius-rpc.com/?api-key={helius_key.strip()}" if helius_key else ""


# ── main layout ───────────────────────────────────────────────────────────────
st.title("🐋 Whale Buy Scanner")
st.caption("Track what a watchlist of wallets has been buying. Runs on demand — just hit Scan.")

# ── wallet list manager ───────────────────────────────────────────────────────
st.subheader("📋 Wallet List")

col_left, col_right = st.columns([3, 1])

with col_left:
    wallet_input = st.text_area(
        "Wallets to watch (one per line)",
        value=st.session_state["wallet_list"],
        height=180,
        placeholder="Paste Solana wallet addresses here, one per line.\nChanges are saved automatically to your browser.",
        key="wallet_textarea",
        label_visibility="collapsed",
    )

with col_right:
    st.markdown("**Import from CSV**")
    uploaded = st.file_uploader("", type=["csv"], key="wallet_csv", label_visibility="collapsed")
    if uploaded:
        df_up = pd.read_csv(io.BytesIO(uploaded.read()))
        # Auto-detect address column
        addr_col = None
        for col in df_up.columns:
            if df_up[col].astype(str).str.match(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$").any():
                addr_col = col
                break
        if addr_col:
            new_addrs = df_up[addr_col].dropna().astype(str).str.strip().unique().tolist()
            # Merge with existing
            existing = [w.strip() for w in wallet_input.splitlines() if len(w.strip()) >= 32]
            merged   = list(dict.fromkeys(existing + new_addrs))  # preserve order, dedupe
            st.session_state["wallet_list"] = "\n".join(merged)
            st.rerun()
        else:
            st.error("No address column detected.")

    st.markdown("&nbsp;")
    if st.button("🗑️ Clear list", key="clear_wallets"):
        st.session_state["wallet_list"] = ""
        components.html("""
<script>
window.parent.postMessage({type:'whs_clear_wallets'}, '*');
</script>""", height=0)
        st.rerun()

# Parse wallet list
wallets = [w.strip() for w in wallet_input.splitlines() if len(w.strip()) >= 32]

# Save to session state + localStorage whenever it changes
if wallet_input != st.session_state["wallet_list"]:
    st.session_state["wallet_list"] = wallet_input
    safe = wallet_input.replace("'", "\\'").replace("\n", "\\n")
    components.html(f"""
<script>
window.parent.postMessage({{type:'whs_save_wallets', value:'{safe}'}}, '*');
</script>""", height=0)

if wallets:
    st.caption(f"{len(wallets)} wallet{'s' if len(wallets) != 1 else ''} loaded")
else:
    st.caption("No wallets loaded yet.")

st.markdown("---")


# ── API helpers ───────────────────────────────────────────────────────────────
def fetch_signatures(wallet: str, limit: int) -> list:
    try:
        r = requests.post(HELIUS_URL, json={
            "jsonrpc": "2.0", "id": "sigs",
            "method": "getSignaturesForAddress",
            "params": [wallet, {"limit": limit}],
        }, timeout=30)
        r.raise_for_status()
        return r.json().get("result", [])
    except Exception:
        return []


def fetch_transaction(sig: str):
    try:
        r = requests.post(HELIUS_URL, json={
            "jsonrpc": "2.0", "id": "tx",
            "method": "getTransaction",
            "params": [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
        }, timeout=30)
        r.raise_for_status()
        return r.json().get("result")
    except Exception:
        return None


def parse_inflows(tx, wallet: str, sig: str, cutoff_ts: int) -> list:
    inflows = []
    if not tx:
        return inflows
    block_time = tx.get("blockTime", 0)
    if block_time < cutoff_ts:
        return inflows

    meta = tx.get("meta", {})
    pre  = {e["accountIndex"]: e for e in meta.get("preTokenBalances", [])}
    post = {e["accountIndex"]: e for e in meta.get("postTokenBalances", [])}

    wallet_indices = set()
    for i, key_info in enumerate(tx.get("transaction", {}).get("message", {}).get("accountKeys", [])):
        pubkey = key_info if isinstance(key_info, str) else key_info.get("pubkey", "")
        if pubkey == wallet:
            wallet_indices.add(i)
    for idx in set(pre) | set(post):
        entry = post.get(idx) or pre.get(idx, {})
        if entry.get("owner") == wallet:
            wallet_indices.add(idx)

    for idx in wallet_indices:
        pre_amt  = float((pre.get(idx, {}).get("uiTokenAmount") or {}).get("uiAmount") or 0)
        post_amt = float((post.get(idx, {}).get("uiTokenAmount") or {}).get("uiAmount") or 0)
        if post_amt > pre_amt:
            mint = (post.get(idx) or pre.get(idx, {})).get("mint", "unknown")
            if mint in SKIP_TOKENS:
                continue
            inflows.append({
                "wallet":          wallet,
                "mint":            mint,
                "amount_received": round(post_amt - pre_amt, 6),
                "timestamp":       block_time,
                "date":            datetime.fromtimestamp(block_time, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "tx_sig":          sig,
            })
    return inflows


def enrich_metadata(mints: list) -> dict:
    """Batch fetch symbol/name for a list of mints via getAssetBatch."""
    meta = {m: {"symbol": m[:8], "name": ""} for m in mints}
    for i in range(0, len(mints), 100):
        batch = mints[i:i+100]
        try:
            r = requests.post(HELIUS_URL, json={
                "jsonrpc": "2.0", "id": "meta",
                "method": "getAssetBatch",
                "params": {"ids": batch},
            }, timeout=30)
            for asset in (r.json().get("result") or []):
                mint = asset.get("id", "")
                if mint:
                    m = asset.get("content", {}).get("metadata", {})
                    meta[mint] = {
                        "symbol": m.get("symbol", mint[:8]) or mint[:8],
                        "name":   m.get("name", "Unknown") or "Unknown",
                    }
        except Exception:
            pass
    return meta


# ── scan button ───────────────────────────────────────────────────────────────
scan_col, info_col = st.columns([1, 3])
with scan_col:
    scan_btn = st.button(
        "🔍 Run Scan",
        type="primary",
        disabled=not (helius_key and wallets),
        key="scan_btn",
        use_container_width=True,
    )
with info_col:
    if not helius_key:
        st.warning("Add your Helius API key in the sidebar to begin.")
    elif not wallets:
        st.warning("Add wallets to the list above to begin.")
    elif st.session_state["last_results"] is not None:
        last_run = st.session_state["last_results"].get("run_time", "")
        st.caption(f"Last scan: {last_run}  ·  Click Run Scan to refresh.")


# ── scan logic ────────────────────────────────────────────────────────────────
if scan_btn:
    cutoff_ts  = int((datetime.now(timezone.utc) - timedelta(days=days_back)).timestamp())
    cutoff_str = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).strftime("%Y-%m-%d")

    st.markdown(f"**Scanning {len(wallets)} wallets for buys since {cutoff_str}...**")
    st.caption("Reading raw transactions — ~2–5s per wallet.")

    prog   = st.progress(0)
    status = st.empty()

    all_acq       = []
    token_wallets = defaultdict(set)

    for i, wallet in enumerate(wallets):
        status.text(f"[{i+1}/{len(wallets)}] {wallet[:14]}...")
        sigs = fetch_signatures(wallet, sig_limit)

        for sig_info in sigs:
            if sig_info.get("blockTime", 0) < cutoff_ts:
                break
            tx = fetch_transaction(sig_info["signature"])
            for acq in parse_inflows(tx, wallet, sig_info["signature"], cutoff_ts):
                token_wallets[acq["mint"]].add(wallet)
                all_acq.append(acq)
            time.sleep(0.05)

        prog.progress((i + 1) / len(wallets))

    status.empty()
    prog.empty()

    # Enrich metadata
    if all_acq:
        meta = enrich_metadata(list(token_wallets.keys()))
        for acq in all_acq:
            acq["symbol"] = meta.get(acq["mint"], {}).get("symbol", acq["mint"][:8])
            acq["name"]   = meta.get(acq["mint"], {}).get("name", "")
            acq["n_wallets_bought"] = len(token_wallets[acq["mint"]])
            acq["coordinated"] = acq["n_wallets_bought"] >= coord_threshold

    st.session_state["last_results"] = {
        "acq":           all_acq,
        "token_wallets": {k: list(v) for k, v in token_wallets.items()},
        "run_time":      datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "days_back":     days_back,
        "coord_thresh":  coord_threshold,
    }
    st.rerun()


# ── results display ───────────────────────────────────────────────────────────
res = st.session_state.get("last_results")
if res and res["acq"]:
    all_acq       = res["acq"]
    token_wallets = res["token_wallets"]
    coord_thresh  = res.get("coord_thresh", coord_threshold)

    st.markdown("---")

    # ── view toggle ───────────────────────────────────────────────────────────
    view = st.radio(
        "View",
        ["🕐 By Recency", "🚨 By Coordination", "📊 By Token Summary"],
        horizontal=True,
        key="result_view",
    )

    # ── shared filter ─────────────────────────────────────────────────────────
    show_coord_only = st.checkbox(
        f"Show only coordinated (bought by {coord_thresh}+ wallets)",
        value=False,
        key="filter_coord",
    )

    display_acq = [a for a in all_acq if not show_coord_only or a["coordinated"]]

    if not display_acq:
        st.info("No results match the current filter.")
    else:
        if view == "🕐 By Recency":
            # One row per buy event, sorted newest first
            sorted_acq = sorted(display_acq, key=lambda x: -x["timestamp"])
            rows = []
            for a in sorted_acq:
                rows.append({
                    "Date (UTC)":      a["date"],
                    "Symbol":          a["symbol"],
                    "Name":            a["name"],
                    "Amount":          f"{a['amount_received']:,.2f}",
                    "Wallet":          a["wallet"],
                    "Wallets Bought":  a["n_wallets_bought"],
                    "🚨":              "✅" if a["coordinated"] else "",
                    "Mint":            a["mint"],
                    "Tx":              a["tx_sig"][:16] + "...",
                })
            st.caption(f"{len(rows)} buy events")
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

        elif view == "🚨 By Coordination":
            # One row per token, sorted by number of wallets that bought it
            seen = {}
            for a in display_acq:
                mint = a["mint"]
                if mint not in seen:
                    seen[mint] = {
                        "Symbol":         a["symbol"],
                        "Name":           a["name"],
                        "Wallets Bought": a["n_wallets_bought"],
                        "Total Received": 0,
                        "Last Buy":       a["date"],
                        "First Buy":      a["date"],
                        "Mint":           mint,
                        "_ts":            a["timestamp"],
                    }
                seen[mint]["Total Received"] += a["amount_received"]
                if a["timestamp"] > seen[mint]["_ts"]:
                    seen[mint]["Last Buy"] = a["date"]
                    seen[mint]["_ts"]      = a["timestamp"]

            rows = sorted(seen.values(), key=lambda x: (-x["Wallets Bought"], -x["_ts"]))
            for r in rows:
                del r["_ts"]
                r["Total Received"] = round(r["Total Received"], 4)

            st.caption(f"{len(rows)} unique tokens")
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

            # Expander per coordinated token
            coordinated_tokens = [r for r in sorted(seen.values(), key=lambda x: -x["Wallets Bought"])
                                   if r["Wallets Bought"] >= coord_thresh]
            if coordinated_tokens:
                st.markdown("---")
                st.subheader(f"🚨 Coordinated tokens — bought by {coord_thresh}+ wallets")
                for tok in coordinated_tokens:
                    mint    = tok["Mint"]
                    buyers  = token_wallets.get(mint, [])
                    events  = sorted([a for a in all_acq if a["mint"] == mint],
                                     key=lambda x: -x["timestamp"])
                    with st.expander(f"**{tok['Symbol']}** — {tok['Wallets Bought']} wallets · {tok['Name']}"):
                        st.caption(f"`{mint}`")
                        for ev in events:
                            st.markdown(
                                f"- `{ev['wallet'][:14]}...`  "
                                f"+{ev['amount_received']:,.2f}  ·  {ev['date']}"
                            )

        else:  # By Token Summary
            seen = {}
            for a in display_acq:
                mint = a["mint"]
                if mint not in seen:
                    seen[mint] = {
                        "Symbol":         a["symbol"],
                        "Name":           a["name"],
                        "Buy Events":     0,
                        "Wallets Bought": a["n_wallets_bought"],
                        "Total Received": 0,
                        "Last Buy":       a["date"],
                        "🚨":             "✅" if a["coordinated"] else "",
                        "Mint":           mint,
                        "_ts":            a["timestamp"],
                    }
                seen[mint]["Buy Events"]     += 1
                seen[mint]["Total Received"] += a["amount_received"]
                if a["timestamp"] > seen[mint]["_ts"]:
                    seen[mint]["Last Buy"] = a["date"]
                    seen[mint]["_ts"]      = a["timestamp"]

            rows = sorted(seen.values(), key=lambda x: -x["_ts"])
            for r in rows:
                del r["_ts"]
                r["Total Received"] = round(r["Total Received"], 4)

            st.caption(f"{len(rows)} unique tokens")
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    # ── download ──────────────────────────────────────────────────────────────
    st.markdown("---")
    dl_rows = [{
        "date":            a["date"],
        "wallet":          a["wallet"],
        "symbol":          a["symbol"],
        "name":            a["name"],
        "mint":            a["mint"],
        "amount_received": a["amount_received"],
        "n_wallets_bought": a["n_wallets_bought"],
        "coordinated":     a["coordinated"],
        "tx_sig":          a["tx_sig"],
    } for a in sorted(all_acq, key=lambda x: -x["timestamp"])]

    csv_dl = pd.DataFrame(dl_rows).to_csv(index=False).encode()
    st.download_button(
        "⬇️ Download full results CSV",
        csv_dl,
        f"whale_buys_{res['days_back']}d_{res['run_time'][:10]}.csv",
        "text/csv",
    )

elif res and not res["acq"]:
    st.info(f"No token purchases found in the last {res['days_back']} days for these wallets.")
