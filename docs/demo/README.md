# Try EvalOps with sample data

These captures show the running dashboard against a local PostgreSQL database.
The traces and prediction inputs are synthetic. Provider credentials are optional
for the wider platform and are unnecessary for these two examples.

## Send a sample trace

1. [Start Docker Compose](../quickstart.md) and create a workspace. In the
   dashboard, open **Chaves de API** and create a **Dev** key with the **ingest**
   scope. Copy the key when it appears.
2. From the repository root, install the SDK into a virtual environment:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install ./packages/sdk-python
   ```

3. Set your project slug from the segment after `/p/` in the dashboard URL.
   Enter the key at the prompt to keep it out of Bash or Zsh history.

   ```bash
   printf 'EvalOps ingest key: '
   read -rs EVALOPS_API_KEY
   printf '\n'
   export EVALOPS_API_KEY
   export EVALOPS_PROJECT=your-project-slug
   python examples/demo/send_trace.py
   unset EVALOPS_API_KEY EVALOPS_PROJECT
   ```

4. Open **Traces**, select **Dev**, and open **support.lookup**. Inspect the
   recorded **order.lookup** and **reply.format** spans.

![Trace detail with the two recorded support lookup spans](trace-detail.png)

## Compare two prediction sets

1. Open **Avaliações → Regressão offline**. For **Dataset (slug)**, enter
   `delivery-eta`. Set **Alvo** to `delivery_minutes`, **Unidade** to `min`,
   **Modelo** to `eta-model`, and **Versão declarada** to `baseline`.
2. Upload [baseline.json](../../examples/demo/baseline.json) using
   **Importar arquivo JSON**, then choose **Importar e avaliar**.
3. Return to **Regressão offline** and select the new entry under
   **Snapshot existente**. Keep the same model name, enter `candidate` as
   the version, and import [candidate.json](../../examples/demo/candidate.json).
4. Return to the list, select the baseline and candidate runs in their
   respective fields, and choose **Comparar avaliações**.

On the twelve sample deliveries, mean absolute error drops from 3.5 to 0.5
minutes. The comparison verdict is **Inconclusivo** because the default policy
requires at least 30 paired predictions. This sample
demonstrates metric calculation and aligned comparisons. Use a representative
dataset and an explicit policy for a release decision.

![Comparison of baseline and candidate regression metrics on the same dataset snapshot](offline-comparison.png)
