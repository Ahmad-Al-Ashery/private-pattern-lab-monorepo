#!/home/hack/miniforge3/bin/python3
"""
Zero-shot eval of instruct models on AMLNet Algorithm 2 JSONL.

Reads compact prompts:

  {"v":2,"w":"24h,7d,30d,90d","tx":{...},"ask":["label","reason","confidence","updates"]}

and scores predicted JSON against gold labels (accuracy is label-only).

Prompt text (system, user, labels, glossary, rules) is read from a ``prompts/``
folder in the current working directory, or next to this file.

Example:
    python3 eval_zeroshot.py --data amlnet_eval_sample.jsonl --limit 200
    python eval_zeroshot.py --backend openai --model gpt-5-mini
    python3 eval_zeroshot.py --model Qwen/Qwen2.5-1.5B-Instruct --sub-folder dataset_1
    python3 eval_zeroshot.py --backend llamacpp --model Qwen/Qwen2.5-1.5B-Instruct
"""

# region Import Libraries ####################################################

import argparse
import atexit
import json
import os
import random
import re
import resource
import subprocess
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import torch
from dotenv import load_dotenv
from openai import OpenAI
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix
from transformers import AutoModelForCausalLM, AutoTokenizer

# endregion

# region Global Variable ######################################################

PROMPT_DIR_NAME = "prompts"
PROMPT_FILES = (
    "labels.json",
    "glossary.md",
    "rules.md",
    "system.md",
    "user.md",
)
OUTPUT_JSON = (
    '{"label":"<LABEL>","reason":["<CODE>"],'
    '"confidence":0.0,"updates":{}}'
)
OUTPUT_JSON_USER = '{"label":"...","reason":["..."],"confidence":0.0,"updates":{}}'

DEFAULT_GGUF_DIR = Path(
    "/home/hack/Desktop/raptorx/staticSources/models/installed_hf_models_converted"
)
LLAMACPP_DEVICE_FOLDER = "llama.cpp-cpu"

# endregion

# region Helper Functions #####################################################


@dataclass(frozen=True)
class PromptPack:
    labels: tuple[str, ...]
    hints: dict[str, str]
    glossary: str
    rules: str
    system_template: str
    user_template: str
    reason_codes: str
    root: Path


def _fill(template: str, values: dict[str, str]) -> str:
    text = template
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def resolve_prompts_dir(explicit: Path | None = None) -> Path:
    """Prefer CWD/prompts, then the folder next to this file."""

    if explicit is not None:
        path = explicit.expanduser().resolve()
        if not path.is_dir():
            raise SystemExit(f"prompts dir not found: {path}")
        return path
    candidates = (
        Path.cwd() / PROMPT_DIR_NAME,
        Path(__file__).resolve().parent / PROMPT_DIR_NAME,
    )
    for path in candidates:
        if all((path / name).is_file() for name in PROMPT_FILES):
            return path
    raise SystemExit(
        "Prompt files not found in "
        + " or ".join(str(p) for p in candidates)
        + f". Expected: {', '.join(PROMPT_FILES)}"
    )


def load_prompt_pack(prompts_dir: Path | None = None) -> PromptPack:
    root = resolve_prompts_dir(explicit=prompts_dir)
    spec = json.loads((root / "labels.json").read_text(encoding="utf-8"))
    labels = tuple(str(name) for name in spec.get("labels") or ())
    hints = {
        str(key): str(value)
        for key, value in dict(spec.get("hints") or {}).items()
    }
    if not labels:
        raise SystemExit(f"{root / 'labels.json'} has no labels")
    return PromptPack(
        labels=labels,
        hints=hints,
        glossary=(root / "glossary.md").read_text(encoding="utf-8").strip(),
        rules=(root / "rules.md").read_text(encoding="utf-8").strip(),
        system_template=(root / "system.md").read_text(encoding="utf-8").strip(),
        user_template=(root / "user.md").read_text(encoding="utf-8").strip(),
        reason_codes=_reason_api()[0](),
        root=root,
    )


def load_records(
    path: Path,
    limit: int | None,
    seed: int,
    labels: tuple[str, ...],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            gold = rec.get("output")
            inp = rec.get("input")
            if not inp or "label" not in gold:
                continue
            rows.append(
                {
                    "source": rec.get("source"),
                    "entity_id": rec.get("entity_id"),
                    "trigger_id": rec.get("trigger_id"),
                    "input": inp,
                    "gold_label": gold["label"],
                    "gold_reason": gold.get("reason", []),
                }
            )
    if limit is None or limit <= 0 or limit >= len(rows):
        return rows
    # Stratify so rare classes survive a --limit subsample
    by: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        by[r["gold_label"]].append(i)

    rng = random.Random(seed)
    n_labels = max(1, len([k for k, v in by.items() if v]))
    per = max(1, limit // n_labels)
    picked: list[int] = []
    leftover: list[int] = []
    for lb in labels:
        idxs = by.get(lb, [])
        rng.shuffle(idxs)
        take = min(per, len(idxs))
        picked.extend(idxs[:take])
        leftover.extend(idxs[take:])
    rng.shuffle(leftover)
    if len(picked) < limit:
        picked.extend(leftover[: limit - len(picked)])
    picked = picked[:limit]
    rng.shuffle(picked)
    return [rows[i] for i in picked]


def read_gold_labels(path: Path) -> set[str]:
    labels: set[str] = set()
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            gold = rec.get("output")
            if isinstance(gold, dict) and "label" in gold:
                labels.add(str(gold["label"]))
    return labels


def resolve_labels(
    profile: str,
    data_path: Path,
    pack: PromptPack,
) -> tuple[str, tuple[str, ...]]:
    pack_labels = pack.labels
    if profile == "amlnet":
        return "amlnet", pack_labels

    gold_labels = read_gold_labels(data_path)
    if gold_labels and gold_labels.issubset(set(pack_labels)):
        return "amlnet", pack_labels
    if gold_labels:
        return "custom", tuple(sorted(gold_labels))
    return "amlnet", pack_labels


def load_model(name: str, dtype: str, device: str):

    tok = AutoTokenizer.from_pretrained(name, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    torch_dtype = {
        "auto": "auto",
        "float16": torch.float16,
        "bfloat16": torch.bfloat16,
        "float32": torch.float32,
    }[dtype]
    kw: dict[str, Any] = {
        "trust_remote_code": True,
        "device_map": "auto" if device == "auto" else None,
    }
    if torch_dtype != "auto":
        kw["torch_dtype"] = torch_dtype
    else:
        kw["torch_dtype"] = "auto"
    model = AutoModelForCausalLM.from_pretrained(name, **kw)
    model.eval()
    if device != "auto" and kw["device_map"] is None:
        model.to(device)
    return tok, model


def parse_prediction(
    text: str,
    labels: tuple[str, ...],
) -> tuple[str | None, list[str], bool, bool]:
    """Return (label or None, reason codes, schema_valid, reason_is_list)."""
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    obj = None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
            except json.JSONDecodeError:
                obj = None
    if isinstance(obj, dict) and "label" in obj:
        label = str(obj["label"]).strip()
        reason, reason_is_list = _parse_reason(obj.get("reason"))
        if label in labels:
            return label, reason, True, reason_is_list
        mapped = _fuzzy_label(label, labels)
        return mapped, reason, mapped is not None, reason_is_list
    mapped = _fuzzy_label(raw, labels)
    return mapped, [], False, False


def _parse_reason(raw: Any) -> tuple[list[str], bool]:
    if not isinstance(raw, list):
        return [], False
    codes: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return [], False
        text = item.strip()
        if text:
            codes.append(text)
    return codes, True


def _reason_api():
    from patternlab.aml.etl.programmatic_reason import (
        reason_codes_prompt,
        supported_code_ids,
        vocabulary_ids,
    )
    return reason_codes_prompt, supported_code_ids, vocabulary_ids


def hallucinated_codes(inp: dict[str, Any], predicted: list[str]) -> list[str]:
    """Codes missing from the vocabulary, or whose feature predicate is false."""

    _, supported_code_ids, vocabulary_ids = _reason_api()
    allowed = set(vocabulary_ids())
    supported = set(supported_code_ids(inp))
    return [code for code in predicted if code not in allowed or code not in supported]


def _fuzzy_label(text: str, labels: tuple[str, ...]) -> str | None:
    t = text.lower().replace(" ", "_").replace("-", "_")
    for lb in labels:
        if lb in t:
            return lb
    aliases = {
        "layering": "layering",
        "structuring": "structuring",
        "integration": "integration",
        "high_velocity": "benign_high_velocity",
        "highvelocity": "benign_high_velocity",
        "benign_normal": "benign_normal",
        "normal": "benign_normal",
    }
    for k, v in aliases.items():
        if k in t and v in labels:
            return v
    return None


def confusion(
    y_true: list[str],
    y_pred: list[str],
    labels: tuple[str, ...],
) -> dict[str, dict[str, int]]:
    valid = [(t, p) for t, p in zip(y_true, y_pred) if t in labels and p in labels]

    if valid:
        true, pred = zip(*valid)
        cm = confusion_matrix(true, pred, labels=labels)
    else:
        cm = [[0] * len(labels) for _ in labels]

    return {
        t: {p: int(cm[i][j]) for j, p in enumerate(labels)}
        for i, t in enumerate(labels)
    }


def prf(
    y_true: list[str],
    y_pred: list[str],
    labels: tuple[str, ...],
) -> dict[str, Any]:
    report = classification_report(
        y_true,
        y_pred,
        labels=labels,
        output_dict=True,
        zero_division=0,
    )

    return {
        "accuracy": round(accuracy_score(y_true, y_pred), 4),
        "macro_f1": round(report["macro avg"]["f1-score"], 4),
        "weighted_f1": round(report["weighted avg"]["f1-score"], 4),
        "per_class": {
            label: {
                "precision": round(report[label]["precision"], 4),
                "recall": round(report[label]["recall"], 4),
                "f1": round(report[label]["f1-score"], 4),
                "support": int(report[label]["support"]),
            }
            for label in labels
        },
    }


def _device_of(model):
    return next(model.parameters()).device


def generate_one(
    tok, model, prompt: str, max_new_tokens: int, temperature: float
) -> str:

    device = _device_of(model)
    enc = tok(prompt, return_tensors="pt")
    enc = {k: v.to(device) for k, v in enc.items()}
    do_sample = temperature > 0
    gen_kw: dict[str, Any] = {
        "max_new_tokens": max_new_tokens,
        "do_sample": do_sample,
        "pad_token_id": tok.pad_token_id,
        "eos_token_id": tok.eos_token_id,
    }
    if do_sample:
        gen_kw["temperature"] = temperature
        gen_kw["top_p"] = 0.9
    with torch.inference_mode():
        out = model.generate(**enc, **gen_kw)
    gen = out[0, enc["input_ids"].shape[1] :]
    return tok.decode(gen, skip_special_tokens=True)


def build_system_message(
    labels: tuple[str, ...],
    pack: PromptPack,
) -> str:
    label_hints = "\n".join(
        f"- {label}: {pack.hints.get(label, 'dataset-provided label')}"
        for label in labels
    )
    return _fill(
        pack.system_template,
        {
            "label_hints": label_hints,
            "glossary": pack.glossary,
            "rules": pack.rules,
            "output_json": OUTPUT_JSON,
            "label_csv": ", ".join(labels),
            "reason_codes": pack.reason_codes,
        },
    )


def build_messages(
    inp: dict[str, Any],
    labels: tuple[str, ...],
    pack: PromptPack,
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": build_system_message(labels, pack)},
        {"role": "user", "content": user_prompt(inp, labels, pack)},
    ]


def apply_chat(tok, messages: list[dict[str, str]]) -> str:
    if hasattr(tok, "apply_chat_template") and tok.chat_template:
        return tok.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
    sys_m = messages[0]["content"]
    usr = messages[1]["content"]
    return f"{sys_m}\n\n{usr}\n\nAssistant:"


def compact_input(inp: dict[str, Any]) -> str:
    return json.dumps(inp, ensure_ascii=False, separators=(",", ":"))


def user_prompt(
    inp: dict[str, Any],
    labels: tuple[str, ...],
    pack: PromptPack,
) -> str:
    return _fill(
        pack.user_template,
        {
            "label_list": "\n".join(f"- {label}" for label in labels),
            "input": compact_input(inp),
            "output_json": OUTPUT_JSON_USER,
        },
    )


def inference_stats(
    total_time: float,
    input_tokens: int,
    output_tokens: int,
    n_samples: int,
) -> dict[str, float]:
    return {
        "total_time_s": round(total_time, 4),
        "avg_latency_ms": round(total_time / n_samples * 1000, 2),
        "output_tokens_per_sec": round(output_tokens / total_time, 2),
        "samples_per_sec": round(n_samples / total_time, 2),
    }


def _read_rss_mb(pid: int | str = "self") -> float | None:
    status_path = Path(f"/proc/{pid}/status")
    try:
        for line in status_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return round(float(line.split()[1]) / 1024.0, 2)
    except OSError:
        return None
    return None


def _max_rss_mb() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return round(float(usage.ru_maxrss) / 1024.0, 2)


def memory_snapshot(
    *,
    llama_proc: subprocess.Popen | None = None,
) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "process_rss_mb": _read_rss_mb(),
        "process_max_rss_mb": _max_rss_mb(),
    }

    if llama_proc is not None:
        snapshot["llama_server_pid"] = llama_proc.pid
        snapshot["llama_server_rss_mb"] = _read_rss_mb(llama_proc.pid)

    if torch.cuda.is_available():
        snapshot["cuda_allocated_mb"] = round(
            torch.cuda.memory_allocated() / 1024 / 1024,
            2,
        )
        snapshot["cuda_reserved_mb"] = round(
            torch.cuda.memory_reserved() / 1024 / 1024,
            2,
        )
        snapshot["cuda_peak_allocated_mb"] = round(
            torch.cuda.max_memory_allocated() / 1024 / 1024,
            2,
        )
        snapshot["cuda_peak_reserved_mb"] = round(
            torch.cuda.max_memory_reserved() / 1024 / 1024,
            2,
        )

    return snapshot


def generate_one_openai(
    client: OpenAI,
    model: str,
    messages: list[dict[str, str]] | str,
    max_output_tokens: int,
) -> tuple[str, int, int]:
    """Return (raw_text, input_tokens, output_tokens)."""
    response = client.responses.create(
        model=model,
        input=messages,
        max_output_tokens=max_output_tokens,
        reasoning={"effort": "medium"},
    )

    raw = response.output_text

    usage = response.usage
    input_tokens = usage.input_tokens if usage else 0
    output_tokens = usage.output_tokens if usage else 0

    return raw, input_tokens, output_tokens


def model_folder_name(model: str) -> str:
    """google/gemma-3-1b-it or *.gguf -> gemma-3-1b-it"""
    name = model.split("/")[-1]
    for suffix in ("-f16.gguf", ".gguf"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def resolve_out_dir(
    out_dir: Path, model: str, backend: str, device: str, sub_folder: str
) -> Path:
    name = model_folder_name(model)
    if backend == "llamacpp":
        return out_dir / name / LLAMACPP_DEVICE_FOLDER / (sub_folder or "")
    if backend == "local":
        return out_dir / name / device / (sub_folder or "")
    return out_dir / name / (sub_folder or "")


def start_llama_serve(
    model: str,
    gguf_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8081,
) -> tuple[OpenAI, Path, subprocess.Popen]:
    """Resolve GGUF, start `llama serve` CPU-only, return OpenAI-compatible client."""
    gguf = Path(model).expanduser()
    if gguf.suffix.lower() == ".gguf" and gguf.is_file():
        gguf = gguf.resolve()
    else:
        stem = model_folder_name(model)
        gguf = next(
            (
                p
                for p in (
                    gguf_dir / f"{stem}-f16.gguf",
                    gguf_dir / f"{stem}.gguf",
                    gguf_dir / model.split("/")[-1],
                )
                if p.is_file()
            ),
            None,
        )
        if gguf is None:
            raise FileNotFoundError(f"No GGUF for {model!r} in {gguf_dir}")
        gguf = gguf.resolve()

    log_path = Path(f"/tmp/llama-serve-{port}.log")
    log_f = log_path.open("w", encoding="utf-8")
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = ""
    proc = subprocess.Popen(
        [
            "llama",
            "serve",
            "-m",
            str(gguf),
            "-t",
            "-1",
            "-c",
            "4096",
            "-ngl",
            "0",
            "--host",
            host,
            "--port",
            str(port),
            "--jinja",
        ],
        stdout=log_f,
        stderr=subprocess.STDOUT,
        env=env,
    )

    def _stop() -> None:
        log_f.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    atexit.register(_stop)
    urls = (
        f"http://{host}:{port}/health",
        f"http://{host}:{port}/v1/models",
    )
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"llama serve exited {proc.returncode}; see {log_path}")
        ready = False
        for url in urls:
            try:
                with urllib.request.urlopen(url, timeout=2) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                continue
        if ready:
            break
        time.sleep(0.5)
    else:
        raise TimeoutError(f"llama serve not ready at {urls[0]}; see {log_path}")

    client = OpenAI(base_url=f"http://{host}:{port}/v1", api_key="llamacpp")
    try:
        client.chat.completions.create(
            model="local",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1,
            temperature=0,
        )
    except Exception as e:
        raise RuntimeError(
            f"llama serve failed warmup (CPU-only); see {log_path}"
        ) from e
    print(f"gguf     {gguf}")
    print(f"serve    {host}:{port}  (cpu, ngl=0, device=none)")
    return client, gguf, proc


def generate_one_llamacpp(
    client: OpenAI,
    messages: list[dict[str, str]],
    max_tokens: int,
    temperature: float,
) -> tuple[str, int, int]:
    """Return (raw_text, input_tokens, output_tokens) via llama.cpp chat API."""
    response = client.chat.completions.create(
        model="local",
        messages=messages,
        max_tokens=max_tokens,
        temperature=max(temperature, 0.0),
    )
    raw = response.choices[0].message.content or ""
    usage = response.usage
    input_tokens = usage.prompt_tokens if usage else 0
    output_tokens = usage.completion_tokens if usage else 0
    return raw, input_tokens, output_tokens


# endregion

# region Main Function


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Zero-shot eval on AMLNet Algorithm 2 JSONL"
    )
    ap.add_argument(
        "--data",
        type=Path,
        default=Path.cwd() / "synthesized" / "finetune.jsonl",
        help="JSONL with input + output/gold (default: synthesized/finetune.jsonl)",
    )
    ap.add_argument(
        "--model",
        default="Qwen/Qwen2.5-1.5B-Instruct",
        help="HF model id",
    )
    ap.add_argument("--limit", type=int, default=200, help="0 = all rows")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--max-new-tokens", type=int, default=160)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument(
        "--dtype", choices=["auto", "float16", "bfloat16", "float32"], default="auto"
    )
    ap.add_argument("--device", default="auto")
    ap.add_argument("--sub-folder", default="")
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=Path.cwd() / "eval_zeroshot_out",
    )
    ap.add_argument(
        "--backend",
        choices=["local", "openai", "llamacpp"],
        default="local",
    )
    ap.add_argument(
        "--label-profile",
        choices=["auto", "amlnet"],
        default="auto",
        help="Label taxonomy. Auto uses prompts/labels.json when gold labels fit.",
    )
    ap.add_argument(
        "--prompts-dir",
        type=Path,
        default=None,
        help="Prompt folder (default: ./prompts in CWD, else next to this file)",
    )
    ap.add_argument("--gguf-dir", type=Path, default=DEFAULT_GGUF_DIR)
    ap.add_argument("--llama-host", default="127.0.0.1")
    ap.add_argument("--llama-port", type=int, default=8081)
    args = ap.parse_args()
    pack = load_prompt_pack(args.prompts_dir)
    label_profile, labels = resolve_labels(args.label_profile, args.data, pack)
    rows = load_records(args.data, args.limit, args.seed, labels)
    if not rows:
        raise SystemExit(f"No usable records in {args.data}")
    print(f"data     {args.data}  n={len(rows)}")
    print(f"prompts  {pack.root}")
    print(f"labels   {label_profile}: {', '.join(labels)}")
    print(f"model    {args.model}")
    print(f"dtype     {args.dtype}")
    device_shown = LLAMACPP_DEVICE_FOLDER if args.backend == "llamacpp" else args.device
    print(f"device     {device_shown}")
    print(f"gold     {dict(Counter(r['gold_label'] for r in rows))}")
    memory_baseline = memory_snapshot()
    llama_proc = None
    if args.backend == "local":
        tok, model = load_model(args.model, args.dtype, args.device)
    elif args.backend == "llamacpp":
        llama_client, gguf_path, llama_proc = start_llama_serve(
            args.model, args.gguf_dir, args.llama_host, args.llama_port
        )
    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats()
    memory_after_load = memory_snapshot(llama_proc=llama_proc)
    preds: list[dict[str, Any]] = []
    y_true: list[str] = []
    y_pred: list[str] = []
    valid_n = 0

    total_time = 0.0
    total_input_tokens = 0
    total_output_tokens = 0

    for i, rec in enumerate(rows, 1):

        start = time.perf_counter()
        raw = ""
        if args.backend == "local":
            prompt = apply_chat(tok, build_messages(rec["input"], labels, pack))
            raw = generate_one(
                tok, model, prompt, args.max_new_tokens, args.temperature
            )
            total_input_tokens += len(tok(prompt)["input_ids"])
            total_output_tokens += len(tok(raw)["input_ids"])
        elif args.backend == "openai":
            load_dotenv()
            client = OpenAI()
            raw, input_tokens, output_tokens = generate_one_openai(
                client,
                args.model,
                build_messages(rec["input"], labels, pack),
                args.max_new_tokens if args.max_new_tokens >= 512 else 1024,
            )
            total_input_tokens += input_tokens
            total_output_tokens += output_tokens
        elif args.backend == "llamacpp":
            raw, input_tokens, output_tokens = generate_one_llamacpp(
                llama_client,
                build_messages(rec["input"], labels, pack),
                args.max_new_tokens,
                args.temperature,
            )
            total_input_tokens += input_tokens
            total_output_tokens += output_tokens

        elapsed = time.perf_counter() - start
        total_time += elapsed

        label, reason, schema_ok, reason_is_list = parse_prediction(raw, labels)
        if label is None:
            label = "INVALID"
        bad_codes = hallucinated_codes(rec["input"], reason) if reason_is_list else []

        if schema_ok:
            valid_n += 1
        y_true.append(rec["gold_label"])
        y_pred.append(label)
        preds.append(
            {
                "entity_id": rec["entity_id"],
                "trigger_id": rec["trigger_id"],
                "gold_label": rec["gold_label"],
                "pred_label": label,
                "gold_reason": rec["gold_reason"],
                "pred_reason": reason,
                "reason_is_list": reason_is_list,
                "hallucinated_codes": bad_codes,
                "schema_valid": schema_ok,
                "correct": label == rec["gold_label"],
                "raw": raw[:500],
            }
        )
        if i % 10 == 0 or i == len(rows):
            acc_so_far = sum(1 for t, p in zip(y_true, y_pred) if t == p) / len(y_true)
            print(f"  [{i}/{len(rows)}] running acc={acc_so_far:.3f}")
    metrics = prf(y_true, [p if p in labels else "INVALID" for p in y_pred], labels)
    # INVALID is outside LABELS — accuracy already counts mismatch
    n_codes = sum(len(p["pred_reason"]) for p in preds if p["reason_is_list"])
    n_hallucinated = sum(len(p["hallucinated_codes"]) for p in preds)
    reason_lists = sum(1 for p in preds if p["reason_is_list"])
    metrics["reason_codes"] = {
        "schema_valid": round(reason_lists / len(rows), 4),
        "n_codes": n_codes,
        "n_hallucinated": n_hallucinated,
        "hallucination_rate": round(n_hallucinated / n_codes, 4) if n_codes else 0.0,
    }
    metrics["schema_valid"] = round(valid_n / len(rows), 4)
    metrics["n"] = len(rows)
    metrics["gold_hist"] = dict(Counter(y_true))
    metrics["pred_hist"] = dict(Counter(y_pred))
    metrics["confusion"] = confusion(
        y_true, [p if p in labels else "INVALID" for p in y_pred], labels
    )
    metrics["model"] = args.model
    metrics["backend"] = args.backend
    metrics["label_profile"] = label_profile
    metrics["labels"] = list(labels)
    metrics["prompts_dir"] = str(pack.root)
    if args.backend == "llamacpp":
        metrics["gguf"] = str(gguf_path)
    metrics["data"] = str(args.data)
    metrics["limit"] = args.limit
    metrics["inference"] = inference_stats(
        total_time,
        total_input_tokens,
        total_output_tokens,
        len(rows),
    )
    metrics["memory"] = {
        "baseline": memory_baseline,
        "after_model_load": memory_after_load,
        "after_eval": memory_snapshot(llama_proc=llama_proc),
    }
    args.out_dir = resolve_out_dir(
        args.out_dir, args.model, args.backend, args.device, args.sub_folder
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    pred_path = args.out_dir / "predictions.jsonl"
    with pred_path.open("w", encoding="utf-8") as f:
        for p in preds:
            f.write(json.dumps(p, ensure_ascii=False, separators=(",", ":")) + "\n")
    met_path = args.out_dir / "metrics.json"
    met_path.write_text(json.dumps(metrics, indent=2), encoding="utf-8")

    print("\n=== zero-shot metrics ===")
    print(
        json.dumps(
            {
                k: metrics[k]
                for k in (
                    "n",
                    "accuracy",
                    "macro_f1",
                    "weighted_f1",
                    "schema_valid",
                    "reason_codes",
                    "memory",
                )
            },
            indent=2,
        )
    )
    print("\nper-class")
    print(json.dumps(metrics["per_class"], indent=2))
    print(f"\nWrote:\n  {pred_path}\n  {met_path}")

    print("\n ZERO-SHOT LABELS")
    print(f"  Actual:    {dict(Counter(y_true))}")
    print(f"  Predicted: {dict(Counter(y_pred))}\n")


# endregion

if __name__ == "__main__":
    main()
