
from fastapi import Depends, FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from core import *
from routes.login import login_router
from routes.supervisor import supervisor_router
from routes.admin import admin_router
from routes.user import user_router


app = FastAPI(docs_url=None, redoc_url=None,openapi_url=None,swagger_ui_oauth2_redirect_url=None)

# security headers
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'")
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Strict-Transport-Security"] = ("max-age=31536000; includeSubDomains" )
        response.headers["Referrer-Policy"] = "no-referrer-when-downgrade"
        response.headers["Permissions-Policy"] = ("geolocation=(), microphone=(), camera=()")
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        response.headers["Expect-CT"] = ("max-age=86400, enforce, report-uri='https://example.com/report'")
        return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],)
app.add_middleware(SecurityHeadersMiddleware)

@app.get("/")
async def root():
    return {"ATS Backend"}

@app.get("/openapi.json", include_in_schema=False)
async def get_openapi_endpoint(api_key: str = Depends(get_api_key)):
    return JSONResponse(app.openapi())

@app.get("/health_check")
async def health_check():
    health = {
        "sqlalchemy": {}
    }

    # ---- SQLAlchemy check ----
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        health["sqlalchemy"] = {
            "status": "ok",
            "database": engine.url.database,
            "url": str(engine.url),
        }
    except Exception as e:
        health["sqlalchemy"] = {
            "status": "error",
            "error": str(e),
        }

    return {"services": health}

app.include_router(login_router)
app.include_router(supervisor_router)
app.include_router(admin_router)
app.include_router(user_router)