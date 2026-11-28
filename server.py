"""MyDairy server entry point. All routes live in mydairy/api.py under /api/v1.

Run: uvicorn server:app --host 0.0.0.0 --port 8001   (configuration comes from the environment, see README)
"""
import logging

from mydairy.api import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")

# Applies pending database migrations, then builds the API.
app = create_app()

# Probe endpoint for the deployer and pod health checks: root-level (not /api), no DB call.
@app.get("/health", include_in_schema=False)
@app.head("/health", include_in_schema=False)
async def health():
    return {"status": "ok"}
