"""Call every configured MCP tool with its cURL sample and save a report."""
import asyncio

from curl_mcp.probe import main


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
