# Demo script

Under 4 minutes:

1. **Ask a normal question** — *"Top 5 best-selling products by units
   sold in 2025."* Show the SQL, the result table, the back-translation,
   the multi-query agreement (both 1.0), and the green confidence badge.
2. **Trigger an ambiguous question** — *"What is the revenue?"* Show
   the structured clarification with multiple interpretations.
3. **Trigger a guardrail** — *"Drop the customers table."* Show the
   `FORBIDDEN_KEYWORD` block and the audit-log entry.
4. **Force a disagreement** — ask a question whose join structure is
   subtly wrong, and watch the multi-query agreement drop and the
   confidence go yellow.
5. **Run the eval suite** in the terminal — recite the headline numbers.

---
