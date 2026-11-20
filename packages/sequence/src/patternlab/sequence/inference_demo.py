"""
SEPAGen - Inference Demo
Scores one real payment and compares the model's next-payment
prediction with that payment. Context is the 20 payments before
it on the same account.

Usage (run from repo root):
    python -m patternlab.sequence.inference_demo
    python -m patternlab.sequence.inference_demo --account ACC_000123
    python -m patternlab.sequence.inference_demo --transaction TXN_00973731
"""

import argparse
import csv
import json
import random

import torch
import torch.nn.functional as F

from patternlab.sequence.phase4_transformer import SEPAGenModel, DEVICE, MODEL_SAVE

DATASET_CANDIDATES = ("synsep_full_dataset_v.csv", "data/synsep_full_dataset.csv")
ACCOUNTS_CANDIDATES = ("accounts.csv", "data/accounts.csv")
# From evaluation at 1% false-positive rate. More negative = more anomalous.
THRESHOLD = -4.0268
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DELTA_LABELS = [
    "< 1 hour", "1–6 hours", "6–24 hours", "1–3 days",
    "3–7 days", "1–2 weeks", "2–4 weeks", "> 1 month",
]


def find_file(candidates):
    for path in candidates:
        try:
            with open(path):
                return path
        except FileNotFoundError:
            continue
    raise FileNotFoundError(
        "Could not find " + " or ".join(candidates) + ". Run from the repo root."
    )


def bucket(value, buckets):
    for i, (lo, hi) in enumerate(buckets):
        if lo <= value < hi:
            return i
    return len(buckets) - 1


def tokenise(txn, tok):
    amount_buckets = [(b[0], b[1] if b[1] is not None else float("inf"))
                      for b in tok["amount_buckets"]]
    delta_buckets = [(b[0], b[1] if b[1] is not None else float("inf"))
                     for b in tok["time_delta_buckets"]]
    offsets = tok["offsets"]
    delta = txn["time_since_last_txn"]
    if delta in (None, "", "None"):
        delta_tok = 7
    else:
        delta_tok = bucket(float(delta), delta_buckets)
    return [
        bucket(float(txn["amount"]), amount_buckets) + offsets["amount"],
        tok["country_type_map"].get(txn["country_type"], 0) + offsets["country"],
        tok["category_map"].get(txn["remittance_category"], 8) + offsets["category"],
        int(txn["is_new_beneficiary"]) + offsets["is_new_ben"],
        int(txn["is_weekend"]) + offsets["is_weekend"],
        int(float(txn["hour_of_day"])) + offsets["hour"],
        int(float(txn["day_of_week"])) + offsets["day"],
        delta_tok + offsets["time_delta"],
    ]


def load_account_ids(path):
    with open(path, newline="") as f:
        return [row["account_id"] for row in csv.DictReader(f)]


def load_account_txns(path, account_id):
    rows = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            if row["account_id"] == account_id:
                rows.append(row)
    rows.sort(key=lambda r: r["timestamp"])
    return rows


def find_transaction(path, transaction_id):
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            if row["transaction_id"] == transaction_id:
                return row
    return None


def fmt_amount_bucket(index, buckets):
    lo, hi = buckets[index]
    if hi is None:
        return f"€{lo:,.0f}+"
    return f"€{lo:,.0f}–{hi:,.0f}"


def fmt_delta_seconds(raw):
    if raw in (None, "", "None"):
        return "none"
    seconds = float(raw)
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    if seconds < 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} days"


def describe_actual(name, txn, local_idx, amount_buckets):
    if name == "amount":
        return f"€{float(txn['amount']):,.2f}  ({fmt_amount_bucket(local_idx, amount_buckets)})"
    if name == "country":
        return txn["country_type"]
    if name == "category":
        return txn["remittance_category"]
    if name == "is_new_ben":
        return "new" if int(txn["is_new_beneficiary"]) else "known"
    if name == "is_weekend":
        return "weekend" if int(txn["is_weekend"]) else "weekday"
    if name == "hour":
        return f"{int(float(txn['hour_of_day'])):02d}:00"
    if name == "day":
        return DAYS[int(float(txn["day_of_week"]))]
    return f"{fmt_delta_seconds(txn['time_since_last_txn'])}  ({DELTA_LABELS[local_idx]})"


def describe_pred(name, local_idx, amount_buckets, country_names, category_names):
    if name == "amount":
        return fmt_amount_bucket(local_idx, amount_buckets)
    if name == "country":
        return country_names[local_idx]
    if name == "category":
        return category_names[local_idx]
    if name == "is_new_ben":
        return "new" if local_idx else "known"
    if name == "is_weekend":
        return "weekend" if local_idx else "weekday"
    if name == "hour":
        return f"{local_idx:02d}:00"
    if name == "day":
        return DAYS[local_idx]
    return DELTA_LABELS[local_idx]


@torch.no_grad()
def predict_fields(model, context, target_tokens, tok):
    """Argmax inside each field's token range, plus the real payment's log-prob."""
    logits, _ = model(context)
    log_probs = F.log_softmax(logits[0, -1], dim=-1)
    offsets = tok["offsets"]
    sizes = {
        "amount": 10, "country": 3, "category": 9, "is_new_ben": 2,
        "is_weekend": 2, "hour": 24, "day": 7, "time_delta": 8,
    }
    rows = []
    token_lps = []
    for field_idx, name in enumerate(tok["field_order"]):
        start = offsets[name]
        size = sizes[name]
        pred_local = int(log_probs[start:start + size].argmax())
        actual_local = int(target_tokens[field_idx]) - start
        lp = float(log_probs[start + actual_local])
        token_lps.append(lp)
        rows.append({
            "field": name,
            "pred": pred_local,
            "actual": actual_local,
            "match": pred_local == actual_local,
            "log_prob": lp,
        })
    return rows, sum(token_lps) / len(token_lps)


def main():
    parser = argparse.ArgumentParser(description="Score one real payment from its account history.")
    parser.add_argument("--account", help="Account id, e.g. ACC_000123. Scores that account's last payment.")
    parser.add_argument("--transaction", help="Transaction id, e.g. TXN_00973731. Scores that payment.")
    parser.add_argument("--seed", type=int, help="Seed used when picking a random account.")
    args = parser.parse_args()

    checkpoint = torch.load(MODEL_SAVE, map_location=DEVICE)
    config = checkpoint["config"]
    seq_len = config["seq_len"]
    model = SEPAGenModel(**{k: config[k] for k in
        ["vocab_size", "d_model", "n_heads", "n_layers", "d_ff", "seq_len", "pad_token", "dropout"]
    }).to(DEVICE)
    model.load_state_dict(checkpoint["model_state"])
    model.eval()

    with open("data/tokeniser.json") as f:
        tok = json.load(f)

    dataset_path = find_file(DATASET_CANDIDATES)
    accounts_path = find_file(ACCOUNTS_CANDIDATES)
    account_ids = load_account_ids(accounts_path)

    if args.seed is not None:
        random.seed(args.seed)

    target_id = args.transaction
    if target_id:
        print(f"Looking up {target_id} in {dataset_path} ...")
        found = find_transaction(dataset_path, target_id)
        if found is None:
            raise SystemExit(f"{target_id} was not found in {dataset_path}.")
        account_id = found["account_id"]
        if args.account and args.account != account_id:
            raise SystemExit(
                f"{target_id} belongs to {account_id}, not {args.account}."
            )
    else:
        account_id = args.account or random.choice(account_ids)

    print(f"Reading {account_id} from {dataset_path} ...")
    txns = load_account_txns(dataset_path, account_id)
    if target_id:
        target_pos = next(
            (i for i, row in enumerate(txns) if row["transaction_id"] == target_id),
            None,
        )
        if target_pos is None:
            raise SystemExit(f"{target_id} was not found on {account_id}.")
        if target_pos < seq_len:
            raise SystemExit(
                f"{target_id} is payment {target_pos + 1} on {account_id}. "
                f"Need {seq_len} earlier payments to score it."
            )
        history = txns[target_pos - seq_len:target_pos]
        target = txns[target_pos]
    else:
        if len(txns) < seq_len + 1:
            raise SystemExit(
                f"{account_id} has {len(txns)} payments; need at least {seq_len + 1}."
            )
        history = txns[-(seq_len + 1):-1]
        target = txns[-1]
    context = torch.tensor(
        [[tokenise(t, tok) for t in history]], dtype=torch.long
    ).to(DEVICE)
    target_tokens = tokenise(target, tok)
    rows, score = predict_fields(model, context, target_tokens, tok)

    amount_buckets = tok["amount_buckets"]
    country_names = {v: k for k, v in tok["country_type_map"].items()}
    category_names = {v: k for k, v in tok["category_map"].items()}
    flagged = score < THRESHOLD
    is_fraud = int(target["is_fraud"]) == 1
    matched = sum(r["match"] for r in rows)

    print(f"Model loaded     val_loss={checkpoint['val_loss']:.4f}  "
          f"context={seq_len} payments")
    print(f"Account          {account_id}  persona={target['persona']}  "
          f"payments on file={len(txns)}")
    print(f"History used     {history[0]['timestamp']}  →  {history[-1]['timestamp']}")
    print(f"Scored payment   {target['transaction_id']}  {target['timestamp']}")
    print(f"                 €{float(target['amount']):,.2f}  "
          f"{target['remittance_category']}  {target['country_type']}  "
          f"{'new beneficiary' if int(target['is_new_beneficiary']) else 'known beneficiary'}")
    print(f"Ground truth     {'FRAUD (' + target['fraud_type'] + ')' if is_fraud else 'normal payment'}")
    print()
    print(f"{'Field':<12} {'Model predicted':<22} {'This payment':<36} {'Match':<6} log p")
    print("-" * 92)
    for row in rows:
        pred = describe_pred(row["field"], row["pred"], amount_buckets, country_names, category_names)
        actual = describe_actual(row["field"], target, row["actual"], amount_buckets)
        print(f"{row['field']:<12} {pred:<22} {actual:<36} "
              f"{'yes' if row['match'] else 'no':<6} {row['log_prob']:.3f}")

    print()
    print(f"Fields matched   {matched}/{len(rows)}")
    print(f"Anomaly score    {score:.4f}   threshold {THRESHOLD:.4f}")
    print(f"Decision         {'FLAGGED' if flagged else 'normal'}")
    if is_fraud and flagged:
        verdict = "This payment is fraud and the model flagged it."
    elif is_fraud and not flagged:
        verdict = "This payment is fraud and the model missed it."
    elif flagged:
        verdict = "This payment is normal and the model flagged it (false alarm)."
    else:
        verdict = "This payment is normal and the model left it unflagged."
    print(f"Verdict          {verdict}")


if __name__ == "__main__":
    main()
