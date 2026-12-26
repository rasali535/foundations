"""Stateless, read-only MCP server (Streamable HTTP). Public information only; no database access."""
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

router = APIRouter()
SITE = "https://www.academyfoundations.com"

TOOLS = {
    "list_services": ("List the services offered.", "\n".join([
        f"Counselling (individual, couples, family): {SITE}/counselling",
        f"Corporate wellness, EAP, ISO 45003: {SITE}/corporate-wellness",
        f"Training and team building: {SITE}/training-team-building",
        f"Online programmes: {SITE}/learning",
    ])),
    "get_contact_details": ("Get contact details and opening hours.",
        "info@academyfoundations.com | +267 73 860 490 | Plot 18680 Khuhurutse St, Phase 2, Gaborone, Botswana | "
        "Mon-Fri 09:00-17:00, Sat 09:00-13:00 (subject to confirmation). Not an emergency service: dial 999."),
}

@router.post("/mcp")
async def mcp(request: Request):
    try:
        msg = await request.json()
        method, msg_id = msg["method"], msg.get("id")
        params = msg.get("params") or {}
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid request"}}, 400)
    if msg_id is None:
        return Response(status_code=202)

    def ok(result):
        return JSONResponse({"jsonrpc": "2.0", "id": msg_id, "result": result})

    if method == "initialize":
        return ok({"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "foundations-counselling-academy", "version": "1.0.0"}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": {}}}
                             for n, (d, _) in TOOLS.items()]})
    if method == "tools/call":
        tool = TOOLS.get(str(params.get("name")))
        if tool:
            return ok({"content": [{"type": "text", "text": tool[1]}]})
        return JSONResponse({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Unknown tool"}})
    return JSONResponse({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "Method not found"}})
