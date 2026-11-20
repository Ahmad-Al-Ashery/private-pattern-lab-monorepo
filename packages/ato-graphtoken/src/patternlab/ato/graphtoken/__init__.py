"""Graph-tokenizing LLM (GTokenLLM) for account-takeover detection.

The login graphs and per-login features come unchanged from the ``atognn`` preprocessing package; this
package turns each graph into a fixed set of graph tokens, places them in an instruction prompt at the
``<graph>`` placeholder and fine-tunes an LLM (LoRA) to answer it, following the GTokenLLM framework and
the GTEval evaluation protocol of Zhang et al. (2026), arXiv:2605.03514.
"""
