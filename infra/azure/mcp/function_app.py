"""Azure Functions Flex entry point for the separate GMG member MCP site."""

import logging

import azure.functions as func

from gmg_mcp.hosted import from_env

for logger in ("azure", "mcp", "httpx", "httpx2", "httpcore"):
    logging.getLogger(logger).setLevel(logging.ERROR)

app = func.AsgiFunctionApp(app=from_env(), http_auth_level=func.AuthLevel.ANONYMOUS)
