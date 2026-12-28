from functools import partial
from unittest.mock import patch

import httpx


def catalog_transport(llm_provider, handler):
    catalog = llm_provider.model_catalog
    fetch = partial(catalog.fetch_model_catalog, transport=httpx.MockTransport(handler))
    return patch.object(catalog, "fetch_model_catalog", fetch)


def public_catalog(models, *, ttl=300, order=None):
    config = {"models": models, "model_order": list(models) if order is None else order}
    return {"ttlSeconds": ttl, "providers": [
        {"providerId": "other", "config": {"models": {"X": {}}}},
        {"providerId": "minimax", "config": config},
    ]}
