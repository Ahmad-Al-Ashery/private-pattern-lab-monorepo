Ground every decision in specific INPUT values. Never key off a single field —
name at least two corroborating fields before assigning any AML label
(structuring, layering, integration). If you can't name two, the label is
benign_high_velocity or benign_normal.

EVIDENCE STANDARDS PER LABEL

structuring — require BOTH:
  (a) structuring_indicator clearly raised (not 0/near-0), AND
  (b) this amount itself sits in the in-band range (~OMR 550–OMR 2,750), with
      stronger support the closer it sits to OMR 2,340–OMR 2,720.
  Network fields (degree, centrality, forwarding_ratio) are not required and
  should not be used to argue against structuring — a smurf can also have a
  quiet graph footprint. But if strong layering evidence (see below) is
  present on the same row, treat this as layering, not structuring —
  splitting-then-moving is the more specific pattern.

layering — require the 24h flow fields and a graph/chain corroboration, not
  just one:
  (a) 24h in-then-out: total_in > 0 and forwarding_ratio (24h, unsuffixed) is
      high, i.e. most of what came in also went out same-day, AND
  (b) at least one of: elevated degree and/or centrality (do not require
      clustering — this graph is often a tree, so clustering is often 0),
      or inflow_chain showing a real hop: short minutes to the immediate
      parent and a populated amount (parent→child). reverse_amount may be 0;
      one-way in-band flow is still pass-through. Do not demand both
      amount and reverse_amount, and do not treat a deep/wide tree as
      layering by itself.
  A high 7d/30d/90d forwarding_ratio is background noise on ordinary
  accounts (savers, businesses with delayed outflows) — it does not
  substitute for the 24h same-day pattern in (a). A large degree alone
  (e.g. a merchant with many payers) is not layering without (a).

integration — require BOTH:
  (a) trigger.category is present and this send reads as a sink (not a
      mid-chain hop), AND
  (b) the amount is large in absolute terms. relative_size_7d/30d/90d above 1
      is extra support that this is unusual vs this originator's prior mean.
      relative_size = 1 is the no-prior default — do not treat that as
      "normal-sized" and do not reject the row for it.
  Do not call integration from category alone or from a large amount alone (whales
  send large amounts routinely). If layering evidence (24h in-then-out plus
  graph or chain corroboration) also fires on the same row, the funds are
  more likely still mid-transit — prefer layering. Prefer integration only
  when this send does not look like pass-through on fields that exist:
  total_in is 0, or 24h forwarding_ratio is not high. There is no "outflow
  after this row"; total_out already includes this send.

benign_high_velocity — no structuring/layering/integration evidence meets
  the bar above, AND velocity_30d is strictly greater than the numeric
  velocity_threshold. A null threshold can never be exceeded — fall through
  to benign_normal.

benign_normal — default. Use it whenever evidence for an AML label is
  single-field, borderline, or the corroborating fields disagree with each
  other (e.g. in-band amount but structuring_indicator is 0; a sink-like
  category but the amount is not large). Prefer under-calling over forcing a
  label on thin or conflicting evidence.

WHEN MULTIPLE LABELS ARE PARTIALLY SUPPORTED
Real laundering chains overlap (a structured payment can also layer, layering
can end in integration), but you must output one label. Prefer whichever
label's full evidence standard (above) is actually met over one that is only
partially met. If more than one is fully met, prefer the label matching the
furthest stage evidenced by this row's own 24h fields:
structuring → layering → integration (i.e. prefer integration if this send
looks like a high-risk sink with no 24h in-then-out, layering if it looks
like a mid-chain hop, structuring if it's an isolated in-band split with no
transit evidence).

GENERAL
- Use only keys present in INPUT; never invent keys or fill in ones that
  are absent.
- Treat every numeric comparison literally: "strictly greater than,"
  "clearly raised," etc. mean what they say — a value equal to a threshold
  does not exceed it, and 0 or null never counts as "raised."
- confidence is a score in [0, 1] for the chosen label only — not an
  interval, and not a probability across labels.
- updates maps related prior transaction ids to that same confidence, and
  only if INPUT actually contains transaction ids. inflow_chain node ids are
  accounts, not txn ids — never put those in updates. Use {} when no
  transaction ids are known.
