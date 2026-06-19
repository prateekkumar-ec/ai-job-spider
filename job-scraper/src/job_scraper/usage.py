"""Token-usage accounting shared by the AI stages.

Each stage keeps a `usage` dict — {model, input, cached, output} — so a run can be priced later
WITHOUT re-running it. Those are exactly the cost inputs: input and output bill at the model's
respective rates, and `cached` (a SUBSET of input, billed cheaper) is the only breakdown the
top-level counters hide. Reasoning tokens need no field: they are already inside output and bill
at the output rate. Cost = (input - cached)*in + cached*cached + output*out.

`cached` comes from the Responses API's input_tokens_details.cached_tokens, which (and its fields)
can be absent/None depending on the model — so read it defensively.
"""


def accumulate_token_details(usage, u):
    pd = getattr(u, "input_tokens_details", None)
    if pd is not None:
        usage["cached"] += getattr(pd, "cached_tokens", 0) or 0
