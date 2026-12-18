from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from collector import (
    get_cached_opportunities,
    get_cached_prematch_opportunities,
    get_collector_status,
)
from kenyan.api_router import include_kenyan_routes
from kenyan.runner import get_runner

_ROOT = Path(__file__).resolve().parent


def _load_ingest_env() -> None:
    """Read tokens from this checkout. A value already in the process wins."""
    load_dotenv(_ROOT / ".env", override=False)
    load_dotenv(_ROOT / ".env.local", override=False)


app = FastAPI(
    title="ArbScanner API",
    version="2.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://woundedlionenergy.vercel.app",
        "https://wounded-lion-energy.vercel.app",
        "https://wounded-lion-energy-jakes-samuels-projects.vercel.app",
        "https://jwmarriotnbo.com",
        "https://www.jwmarriotnbo.com",
        "http://localhost:8080",
        "http://localhost:8081",
        "http://127.0.0.1:8080",
        "http://127.0.0.1:8081",
        # Local frontend dev server (vite dev), for local end-to-end
        # verification -- see frontend/.env.local (VITE_API_URL).
        "http://localhost:5173",
        "http://localhost:3000",
    ],
    # Vite moves to 8081/8082/... when 8080 is already taken. The
    # production site moved off wounded-lion-energy.vercel.app onto the
    # jakes-samuels-projects hosts, including each deployment URL.
    allow_origin_regex=(
        r"https?://(localhost|127\.0\.0\.1)(:\d+)$"
        r"|https://wounded-lion-energy(?:-[a-z0-9-]+)?\.vercel\.app$"
    ),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root():

    return {
        "application": "ArbScanner",
        "status": "running"
    }


@app.post("/kolay90/live")
def ingest_kolay90_live(body: dict, authorization: str = Header(default="")):
    """Accept Kolay90 live odds from the same Windows Chrome as prematch.

    An authenticated empty board is stored too, so the live card follows
    the PC session instead of the VPS Chrome worker.
    """
    from parsers.kolay90_prematch.live_snapshot import IngestRejected, accept_remote_snapshot

    try:
        return accept_remote_snapshot(body, authorization)
    except IngestRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc


@app.post("/kolay90/prematch")
def ingest_kolay90_prematch(body: dict, authorization: str = Header(default="")):
    """Accept Kolay90 prematch odds from the operator's Windows PC.

    The body is MatchOdds fields. Browser cookies and passwords are rejected
    by the snapshot parser, which only keeps the known odds columns.
    """
    from parsers.kolay90_prematch.snapshot import IngestRejected, accept_remote_snapshot

    try:
        return accept_remote_snapshot(body, authorization)
    except IngestRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc


async def _onwin_body(request: Request) -> dict:
    from parsers.onwin.ingest_body import IngestBodyError, decode_ingest_body

    try:
        return decode_ingest_body(
            await request.body(),
            request.headers.get("content-encoding", ""),
        )
    except IngestBodyError as exc:
        raise HTTPException(status_code=400, detail=exc.reason) from exc


@app.post("/onwin/live")
async def ingest_onwin_live(request: Request, authorization: str = Header(default="")):
    """Accept OnWin live odds from the operator's Windows Chrome.

    The body is MatchOdds fields. The ZenRows OnWin worker is not started.
    A gzip body is accepted because the proxy rejects a plain catalogue
    larger than 1 MB.
    """
    from parsers.onwin.remote_snapshot import IngestRejected, accept_remote_snapshot

    body = await _onwin_body(request)
    try:
        return accept_remote_snapshot(body, authorization)
    except IngestRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc


@app.post("/betfair/live")
def ingest_betfair_live(body: dict, authorization: str = Header(default="")):
    """Accept Betfair live back prices from the PC collector."""
    from parsers.betfair_exchange.remote_snapshot import IngestRejected, accept_remote_snapshot

    _load_ingest_env()
    try:
        return accept_remote_snapshot("live", body, authorization)
    except IngestRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc


@app.post("/betfair/prematch")
def ingest_betfair_prematch(body: dict, authorization: str = Header(default="")):
    """Accept Betfair prematch back prices from the PC collector."""
    from parsers.betfair_exchange.remote_snapshot import IngestRejected, accept_remote_snapshot

    _load_ingest_env()
    try:
        return accept_remote_snapshot("prematch", body, authorization)
    except IngestRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc


@app.post("/onwin/prematch")
async def ingest_onwin_prematch(request: Request, authorization: str = Header(default="")):
    """Accept OnWin prematch odds from the same Windows Chrome as live."""
    from parsers.onwin.prematch_snapshot import IngestRejected, accept_remote_snapshot

    body = await _onwin_body(request)
    try:
        return accept_remote_snapshot(body, authorization)
    except IngestRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc


@app.get("/health")
def health():

    return {
        "status": "healthy"
    }


@app.get("/opportunities")
def opportunities(mode: str = "live"):
    """
    Live opportunities by default so existing consumers are unchanged.
    Pass mode=prematch for the separate prematch cache.
    """
    normalized = (mode or "live").strip().lower()
    if normalized in ("prematch", "pre-match", "mac-oncesi", "maç öncesi"):
        return get_cached_prematch_opportunities()
    return get_cached_opportunities()


@app.get("/status")
def status():
    """
    Collector/engine health -- independent of opportunity count.

    A collector reporting collectorStatus="RUNNING" with
    opportunityCount=0 is completely healthy: DATA COLLECTION and
    ARBITRAGE OPPORTUNITY EXISTING are two different things (see
    collector.py's CollectorStatus docstring). This is a pure read of
    a file the engine process publishes every tick -- it never starts
    or touches any collector itself, so polling this endpoint has no
    side effects.
    """

    return get_collector_status()


# ------------------------------------------------------------------
# Kenyan Bookmakers section -- fully isolated addition.
#
# Adds /kenyan/auth, /kenyan/opportunities, /kenyan/status. Does not
# alter any of the routes above, their behavior, or their CORS
# configuration (the Kenyan routes share the same CORS middleware,
# which is the one deliberately-shared piece of existing config -- see
# kenyan/api_router.py for the routes themselves and kenyan/access.py
# for the access-code/session gate they sit behind).
# ------------------------------------------------------------------
include_kenyan_routes(app)


@app.on_event("startup")
def _start_kenyan_workers():
    """
    Starts the 8 persistent Kenyan workers (SportPesa/Betika/1xBet/
    22Bet x LIVE/PREMATCH) once, when this API process boots.

    Unlike the Turkish/client-facing collectors (which are started
    exclusively by run_engine.py and read here only from a file
    cache -- see get_cached_opportunities()/get_collector_status()
    above), the Kenyan workers have no separate always-running engine
    process assumption in this deployment, so /kenyan/opportunities
    and /kenyan/status would otherwise never have any real data to
    serve. This call is idempotent (KenyanEngineRunner.start() no-ops
    if already started) and touches nothing outside kenyan/*.
    """
    ingest = sorted(
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith(("/betfair/", "/onwin/", "/kolay90/"))
    )
    print("[API] ingest routes: " + " ".join(ingest), flush=True)
    get_runner().start()