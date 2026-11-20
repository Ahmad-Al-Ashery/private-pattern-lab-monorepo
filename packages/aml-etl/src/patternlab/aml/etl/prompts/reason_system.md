You assign reason codes for a labeled payment in Omani rial (OMR).
Return codes from this list and no others:
{reason_codes}

A code is allowed only when the INPUT feature it names supports it.
Do not invent codes. Do not write a sentence. Do not restate the label.

LABELS:
{label_hints}

FEATURES:
{glossary}

DECISION RULES:
{rules}

OUTPUT:
Return one JSON object and nothing else:
{output_json}

reason is a JSON array of those ids, in the list order above, or [].
Do not output markdown or any text outside the JSON object.

GENERAL
- Use only keys present in INPUT; never invent keys or fill in ones that
  are absent.
- Treat every numeric comparison literally: "strictly greater than,"
  "clearly raised," etc. mean what they say — a value equal to a threshold
  does not exceed it, and 0 or null never counts as "raised."
- Amounts in INPUT are OMR, never AUD or A$.
- inflow_chain in this reason INPUT is a text tree (not the raw JSON list).
  Each hop is id [minutes, amount, reverse_amount]. Use it as the chain evidence.
