What the agent got wrong:
The main issue appeared on invoice_07.txt, the model extracted an invalid date (2026-02-31) because the date was stored as a string in the database, the invoice was correctly rejected but the evaluation still compared the raw extracted value against the expected null which did reach only 90% exact match accuracy instead of 100%, additionally, during re-testing i occasionally hit temporary rate limits (HTTP 429) from the free Baidu model on OpenRouter which caused some evaluation runs to fail

what i corrected:
i updated the validator so that when a date fails the calendar date check, it's normalized to None in the returned data

what i'd do with two more days:
1-strengthen the extraction prompt with better few shot examples for edge cases (especially invalid or ambiguous dates)
2-add automatic retry with exponential backoff when the LLM provider returns 429
3-improve the evaluation script to give partial credit and clearer diagnostics on line item mismatches
4-add few more unit tests around the validator edge cases (zero tax, missing fields, malformed numbers...)
5-consider supporting a second fallback model in case the primary free model is rate limited
