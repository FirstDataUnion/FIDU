"""
FastAPI server for FIDU Chat Lab with metrics support.
Serves static files and forwards metrics to VictoriaMetrics.
"""

# pylint: disable=too-many-lines

# pylint: disable=import-error

import os
import logging
import time
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import httpx
from prometheus_client import (
    Counter,
    Histogram,
    Gauge,
    generate_latest,
    CONTENT_TYPE_LATEST,
)
from openbao_client import (  # type: ignore[import-not-found] # pylint: disable=import-error
    load_chatlab_secrets_from_openbao,
    ChatLabSecrets,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("/tmp/fidu-chat-lab.log")],
)
logger = logging.getLogger(__name__)


def _load_env_file_if_present() -> None:
    """Load environment variables from a local .env file without extra deps.

    We look for .env files in the chat-lab directory so the backend can run
    locally with the same values used by the frontend, without requiring
    manual export in the shell.
    """
    candidate_files = [
        Path(__file__).parent.parent / ".env.development.local",
        Path(__file__).parent.parent / ".env.development",
        Path(__file__).parent.parent / ".env",
    ]

    for env_path in candidate_files:
        if env_path.exists():
            try:
                with env_path.open("r", encoding="utf-8") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line or line.startswith("#"):
                            continue
                        # Support simple KEY=VALUE lines; ignore export prefix
                        if line.startswith("export "):
                            line = line[len("export ") :]
                        if "=" not in line:
                            continue
                        key, value = line.split("=", 1)
                        key = key.strip()
                        # Strip surrounding quotes if present
                        value = value.strip().strip('"').strip("'")
                        if key and value and key not in os.environ:
                            os.environ[key] = value
                logger.info("Loaded environment variables from %s", env_path)
                return
            except (IOError, OSError, ValueError, KeyError) as exc:
                logger.warning("Failed to load .env file %s: %s", env_path, exc)
                # Try next candidate


# Load .env file BEFORE importing encryption_service so it can read the correct IDENTITY_SERVICE_URL
_load_env_file_if_present()

# Log the Identity Service URL that will be used (for debugging)
identity_service_url = os.getenv(
    "IDENTITY_SERVICE_URL", "https://identity.firstdataunion.org"
)
logger.info("Identity Service URL configured: %s", identity_service_url)

# Now import encryption_service after environment is loaded
# pylint: disable=wrong-import-position
from encryption_service import (  # type: ignore[import-not-found]
    encryption_service,
    IdentityServiceUnauthorizedError,
)

# Configuration from environment
PORT = int(os.getenv("PORT", "8080"))
ENVIRONMENT = os.getenv("ENVIRONMENT", "dev")  # dev or prod
BASE_PATH = "/fidu-chat-lab"
VM_URL = os.getenv("VM_URL", "http://localhost:8428/api/v1/import/prometheus")
METRICS_FLUSH_INTERVAL = int(os.getenv("METRICS_FLUSH_INTERVAL", "30"))  # seconds

# Load secrets from OpenBao or environment variables
# (pylint doesn't like the global so demands UPPER_CASE name)
chatlab_secrets: Optional[ChatLabSecrets] = None  # pylint: disable=invalid-name


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Lifespan context manager for startup and shutdown events."""
    # Startup
    global chatlab_secrets  # pylint: disable=global-statement
    logger.info("🚀 Starting FIDU Chat Lab (%s) metrics service", ENVIRONMENT)
    logger.info("📊 Environment: %s", ENVIRONMENT)
    logger.info("📍 VictoriaMetrics URL: %s", VM_URL)

    # Note: .env file is already loaded before module imports (see above)
    # This ensures encryption_service and other modules get the correct values

    # Load secrets from OpenBao with fallback to environment variables
    try:
        logger.info("Loading secrets from OpenBao...")
        chatlab_secrets = load_chatlab_secrets_from_openbao()
        if chatlab_secrets.google_client_id:
            logger.info("✅ Secrets loaded successfully")
        else:
            logger.warning("⚠️  Secrets loaded but Google Client ID is empty")
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("❌ Failed to load secrets: %s", e)
        chatlab_secrets = None

    asyncio.create_task(send_metrics_to_victoria())

    yield

    # Shutdown (if needed in the future)
    # Add any cleanup logic here


app = FastAPI(title=f"FIDU Chat Lab ({ENVIRONMENT})", lifespan=lifespan)

# Store client-side logs in memory
client_logs: list[dict[str, object]] = []

# Prometheus metrics for the backend itself
backend_requests_total = Counter(
    "chatlab_backend_requests_total",
    "Total backend HTTP requests",
    ["environment", "method", "endpoint", "status"],
)

backend_request_duration = Histogram(
    "chatlab_backend_request_duration_seconds",
    "Backend HTTP request duration",
    ["environment", "method", "endpoint"],
)

# Client-side metrics forwarded from frontend
chatlab_errors_total = Counter(
    "chatlab_errors_total",
    "Total frontend errors",
    ["environment", "error_type", "page"],
)

chatlab_page_views_total = Counter(
    "chatlab_page_views_total", "Total page views", ["environment", "page"]
)

chatlab_messages_sent_total = Counter(
    "chatlab_messages_sent_total",
    "Total messages sent to AI models",
    ["environment", "model", "status"],
)

chatlab_google_api_requests_total = Counter(
    "chatlab_google_api_requests_total",
    "Total Google API requests",
    ["environment", "api", "operation", "status"],
)

chatlab_api_latency = Histogram(
    "chatlab_api_latency_seconds",
    "API call latency from frontend",
    ["environment", "endpoint"],
)

chatlab_active_users = Gauge(
    "chatlab_active_users", "Number of active users", ["environment"]
)

chatlab_generated_images_total = Counter(
    "chatlab_generated_images_total",
    "Total generated images returned in Chat Lab responses",
    ["environment", "model"],
)

chatlab_image_uploads_total = Counter(
    "chatlab_image_uploads_total",
    "Total image upload attempts to user drives",
    ["environment", "status"],
)

chatlab_image_upload_failures_total = Counter(
    "chatlab_image_upload_failures_total",
    "Total image upload failures split by failure class and error code",
    ["environment", "failure_class", "error_code"],
)

chatlab_health_status = Gauge(
    "chatlab_health_status",
    "Health status (1 = healthy, 0 = unhealthy)",
    ["environment"],
)

# Set initial health status
chatlab_health_status.labels(environment=ENVIRONMENT).set(1)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Configure this based on your needs
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Encryption utilities for refresh tokens
async def encrypt_refresh_token(token: str, user_id: str, auth_token: str) -> str:
    """
    Encrypt refresh token using user-specific encryption key.
    This integrates with the existing ChatLab encryption system.
    """
    try:
        # Get user-specific encryption key from identity service
        encryption_key = await encryption_service.get_user_encryption_key(
            user_id, auth_token
        )

        # Encrypt the token using the user's key
        encrypted_data = encryption_service.encrypt_refresh_token(token, encryption_key)

        logger.info("Encrypted refresh token for user %s", user_id)
        return encrypted_data

    except IdentityServiceUnauthorizedError as e:
        logger.error("Failed to encrypt refresh token due to 401: %s", e)
        raise
    except Exception as e:
        logger.error("Failed to encrypt refresh token: %s", e)
        raise HTTPException(
            status_code=500, detail="Failed to encrypt refresh token"
        ) from e


async def decrypt_refresh_token(
    encrypted_token: str, user_id: str, auth_token: str
) -> str:
    """
    Decrypt refresh token using user-specific encryption key.
    """
    try:
        encryption_key = await encryption_service.get_user_encryption_key(
            user_id, auth_token
        )

        token = encryption_service.decrypt_refresh_token(
            encrypted_token, encryption_key
        )

        logger.info("Decrypted refresh token for user %s", user_id)
        return token

    except IdentityServiceUnauthorizedError as e:
        logger.error("Failed to decrypt refresh token due to 401: %s", e)
        raise
    except Exception as e:
        logger.error("Failed to decrypt refresh token: %s", e)
        raise HTTPException(
            status_code=500, detail="Failed to decrypt refresh token"
        ) from e


async def fetch_google_provider_email(access_token: str) -> str:
    """Fetch the Google account email for a freshly issued access token."""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30.0,
        )

        if not response.is_success:
            raise HTTPException(
                status_code=502,
                detail="Failed to fetch Google account email after OAuth exchange",
            )

        email = response.json().get("email")
        if not email:
            raise HTTPException(
                status_code=502,
                detail="Google account email missing from userinfo response",
            )

        return email


async def store_google_integration_in_vault(
    auth_token: str,
    refresh_token: str,
    provider_email: str,
    scopes: str,
) -> None:
    """Store Google refresh token in the identity service provider token vault."""
    async with httpx.AsyncClient() as client:
        response = await client.put(
            f"{identity_service_url}/user/integrations/google",
            headers={"Authorization": f"Bearer {auth_token}"},
            json={
                "refresh_token": refresh_token,
                "provider_email": provider_email,
                "scopes": scopes,
            },
            timeout=30.0,
        )

        if response.status_code == 401:
            raise IdentityServiceUnauthorizedError(
                "Authentication to identity service failed while storing Google integration"
            )

        if not response.is_success:
            raise HTTPException(
                status_code=502,
                detail=(
                    "Failed to store Google integration in identity service: "
                    f"{response.text}"
                ),
            )

    logger.info(
        "✅ Stored Google refresh token in identity service vault for %s",
        provider_email,
    )


# Cookie management utilities
def set_secure_cookie(
    response: Response, name: str, value: str, max_age: int = 30 * 24 * 60 * 60
):
    """Set a secure HTTP-only cookie with environment-aware configuration."""
    # Validate cookie size (most browsers support 4KB per cookie)
    if len(value.encode("utf-8")) > 4000:
        logger.warning("Cookie %s exceeds recommended size limit", name)

    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        httponly=True,
        secure=ENVIRONMENT == "prod",
        samesite="strict",
        path="/",
        domain=".firstdataunion.org" if ENVIRONMENT == "prod" else None,
    )
    logger.info(
        "Set secure cookie: %s (size: %d bytes)", name, len(value.encode("utf-8"))
    )


def get_cookie_value(request: Request, name: str) -> Optional[str]:
    """Get a cookie value from the request."""
    return request.cookies.get(name)


def get_user_id_from_request(request: Request) -> str:
    """
    Extract user ID from the request.
    First tries to get user ID from FIDU auth cookies, then falls back to other methods.
    """
    # Get environment from the request (we'll detect it from the request path)
    environment = "prod"  # Default
    if "dev.chatlab" in str(request.url):
        environment = "dev"
    elif "localhost" in str(request.url) or "127.0.0.1" in str(request.url):
        environment = "local"

    # Try to get user info from FIDU auth cookies
    # This is the most reliable method since we store user info there
    user_cookie_name = f"fidu_user{'_' + environment if environment != 'prod' else ''}"
    logger.debug("Looking for user cookie: %s", user_cookie_name)

    # Log all cookies for debugging
    all_cookies = request.cookies
    logger.debug("Available cookies: %s", list(all_cookies.keys()))

    user_cookie = get_cookie_value(request, user_cookie_name)

    if user_cookie:
        try:
            user_data = json.loads(user_cookie)
            user_id = (
                user_data.get("id")
                or user_data.get("user_id")
                or user_data.get("email")
            )
            if user_id:
                logger.debug("✅ Extracted user ID from FIDU auth cookies: %s", user_id)
                return str(user_id)
        except (json.JSONDecodeError, KeyError) as e:
            logger.warning("Failed to parse user data from FIDU auth cookies: %s", e)

    # Fallback: use IP-based user identification (not recommended for production)
    client_ip = request.client.host if request.client else "unknown"
    fallback_user_id = f"user_{client_ip}"
    logger.warning(
        "⚠️ Using fallback user ID: %s (could not extract from FIDU auth cookies. "
        "Cookie name searched: %s)",
        fallback_user_id,
        user_cookie_name,
    )
    return fallback_user_id


def clear_cookie(response: Response, name: str):
    """Clear a cookie by setting it to expire.

    Must use the EXACT same domain/path/secure settings as when the cookie was set,
    otherwise the browser won't match and clear it.
    """
    response.set_cookie(
        key=name,
        value="",
        max_age=0,
        httponly=True,
        secure=ENVIRONMENT == "prod",  # Match the setting in set_secure_cookie
        samesite="strict",
        path="/",
        domain=(
            ".firstdataunion.org" if ENVIRONMENT == "prod" else None
        ),  # Match the setting in set_secure_cookie
    )


# Add request logging and metrics middleware
@app.middleware("http")
async def log_and_metrics_middleware(request: Request, call_next):
    """Log all incoming requests and record metrics."""
    start_time = time.time()

    # Extract endpoint for metrics (simplified path)
    endpoint = request.url.path
    if endpoint.startswith(BASE_PATH):
        endpoint = endpoint[len(BASE_PATH) :]
    if "/" in endpoint[1:]:
        # Simplify dynamic routes
        parts = endpoint.split("/")
        if len(parts) > 2 and parts[1] in ["api", "assets"]:
            endpoint = f"/{parts[1]}/{parts[2]}"
        else:
            endpoint = f"/{parts[1]}" if len(parts) > 1 else endpoint

    logger.info("Request: %s %s", request.method, request.url)

    response = await call_next(request)

    process_time = time.time() - start_time
    logger.info("Response: %s - %.3fs", response.status_code, process_time)

    # Record backend metrics with environment label
    backend_requests_total.labels(
        environment=ENVIRONMENT,
        method=request.method,
        endpoint=endpoint,
        status=response.status_code,
    ).inc()

    backend_request_duration.labels(
        environment=ENVIRONMENT, method=request.method, endpoint=endpoint
    ).observe(process_time)

    return response


async def send_metrics_to_victoria():
    """Background task to send metrics to VictoriaMetrics."""
    while True:
        try:
            await asyncio.sleep(METRICS_FLUSH_INTERVAL)

            # Get Prometheus-formatted metrics
            metrics_data = generate_latest()

            # Send to VictoriaMetrics
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    VM_URL,
                    content=metrics_data,
                    headers={"Content-Type": CONTENT_TYPE_LATEST},
                    timeout=5.0,
                )

                if response.status_code == 204:
                    logger.info(
                        "✅ [%s] Successfully sent metrics to VictoriaMetrics",
                        ENVIRONMENT,
                    )
                else:
                    logger.warning(
                        "⚠️  [%s] VictoriaMetrics responded with status %s",
                        ENVIRONMENT,
                        response.status_code,
                    )

        except httpx.ConnectError:
            logger.error(
                "❌ [%s] Failed to connect to VictoriaMetrics - is it running on %s?",
                ENVIRONMENT,
                VM_URL,
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.error(
                "❌ [%s] Error sending metrics to VictoriaMetrics: %s",
                ENVIRONMENT,
                e,
            )


# Get the directory where this script is located
SCRIPT_DIR = Path(__file__).parent
DIST_DIR = SCRIPT_DIR.parent / "dist"


@app.post(f"{BASE_PATH}/api/metrics")
async def receive_metrics(request: Request):  # pylint: disable=too-many-branches
    """Receive batched metrics from frontend."""
    try:
        data = await request.json()
        metrics = data.get("metrics", [])

        logger.info(
            "📊 [%s] Received %d metrics from frontend", ENVIRONMENT, len(metrics)
        )

        # Process each metric with environment label
        for metric in metrics:
            metric_type = metric.get("type")
            labels = metric.get("labels", {})
            value = metric.get("value", 1)

            try:
                if metric_type == "error":
                    chatlab_errors_total.labels(
                        environment=ENVIRONMENT,
                        error_type=labels.get("error_type", "unknown"),
                        page=labels.get("page", "unknown"),
                    ).inc(value)

                elif metric_type == "page_view":
                    chatlab_page_views_total.labels(
                        environment=ENVIRONMENT, page=labels.get("page", "unknown")
                    ).inc(value)

                elif metric_type == "message_sent":
                    chatlab_messages_sent_total.labels(
                        environment=ENVIRONMENT,
                        model=labels.get("model", "unknown"),
                        status=labels.get("status", "success"),
                    ).inc(value)

                elif metric_type == "google_api_request":
                    chatlab_google_api_requests_total.labels(
                        environment=ENVIRONMENT,
                        api=labels.get("api", "unknown"),
                        operation=labels.get("operation", "unknown"),
                        status=labels.get("status", "success"),
                    ).inc(value)

                elif metric_type == "api_latency":
                    chatlab_api_latency.labels(
                        environment=ENVIRONMENT,
                        endpoint=labels.get("endpoint", "unknown"),
                    ).observe(value)

                elif metric_type == "active_users":
                    chatlab_active_users.labels(environment=ENVIRONMENT).set(value)

                elif metric_type == "image_generated":
                    chatlab_generated_images_total.labels(
                        environment=ENVIRONMENT,
                        model=labels.get("model", "unknown"),
                    ).inc(value)

                elif metric_type == "image_upload":
                    chatlab_image_uploads_total.labels(
                        environment=ENVIRONMENT,
                        status=labels.get("status", "success"),
                    ).inc(value)

                elif metric_type == "image_upload_failure":
                    chatlab_image_upload_failures_total.labels(
                        environment=ENVIRONMENT,
                        failure_class=labels.get("failure_class", "unknown"),
                        error_code=labels.get("error_code", "unknown"),
                    ).inc(value)

                else:
                    logger.warning("Unknown metric type: %s", metric_type)

            except Exception as e:  # pylint: disable=broad-exception-caught
                logger.error("Error processing metric %s: %s", metric_type, e)

        return {
            "status": "success",
            "processed": len(metrics),
            "environment": ENVIRONMENT,
        }

    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to process metrics: %s", e)
        return JSONResponse(
            status_code=500, content={"status": "error", "message": str(e)}
        )


def is_direct_local_request(request: Request) -> bool:
    """True only for a request made on this host straight to the backend port.

    nginx proxies every public request from loopback but always adds
    X-Forwarded-For / X-Real-IP, so their presence marks a request from outside.
    """
    if request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip"):
        return False
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1")


@app.get(f"{BASE_PATH}/api/metrics")
async def get_metrics(request: Request):
    """Expose Prometheus-formatted metrics, to scrapers on this host only."""
    if not is_direct_local_request(request):
        raise HTTPException(status_code=404, detail="Not Found")
    metrics_data = generate_latest()
    return Response(content=metrics_data, media_type=CONTENT_TYPE_LATEST)


@app.post(f"{BASE_PATH}/api/log")
async def log_client_message(request: Request):
    """Receive client-side logs."""
    try:
        data = await request.json()
        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "level": data.get("level", "info"),
            "message": data.get("message", ""),
            "data": data.get("data", {}),
            "environment": ENVIRONMENT,
        }
        client_logs.append(log_entry)
        logger.info(
            "CLIENT [%s]: %s",
            ENVIRONMENT,
            log_entry["message"],
            extra={"client_data": log_entry["data"]},
        )

        # Keep only last 100 logs
        if len(client_logs) > 100:
            client_logs.pop(0)

        return {"status": "logged"}
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to log client message: %s", e)
        return {"status": "error", "message": str(e)}


@app.get(f"{BASE_PATH}/api/logs")
async def get_logs(request: Request):
    """Get recent client-side logs, from this host only: they hold every user's log data."""
    if not is_direct_local_request(request):
        raise HTTPException(status_code=404, detail="Not Found")
    return {
        "logs": client_logs[-50:],
        "environment": ENVIRONMENT,
    }  # Return last 50 logs


@app.get(f"{BASE_PATH}/api/config")
async def get_config():
    """
    Get client configuration.

    This endpoint provides the Google OAuth client ID to the frontend.
    The client secret is NEVER exposed - it stays server-side only.
    """
    if not chatlab_secrets:
        raise HTTPException(
            status_code=503,
            detail="Secrets not available - server may still be initializing",
        )

    if not chatlab_secrets.google_client_id:
        raise HTTPException(status_code=503, detail="Google Client ID not configured")

    return {
        "googleClientId": chatlab_secrets.google_client_id,
        "environment": ENVIRONMENT,
    }


@app.post(f"{BASE_PATH}/api/oauth/exchange-code")
async def exchange_oauth_code(
    request: Request,
):  # pylint: disable=too-many-locals,too-many-statements
    """
    Exchange OAuth authorization code for tokens (server-side only).

    This keeps the client secret secure on the server and never exposes it
    to the frontend. The frontend sends the authorization code, and this
    endpoint handles the secure exchange with Google.

    Request body:
        - code: OAuth authorization code from Google
        - redirect_uri: The redirect URI used in the OAuth flow

    Returns:
        - access_token: Google access token
        - refresh_token: Google refresh token (if granted)
        - expires_in: Token expiration time in seconds
        - scope: Granted OAuth scopes
    """
    try:
        data = await request.json()
        code = data.get("code")
        redirect_uri = data.get("redirect_uri")

        if not code:
            raise HTTPException(status_code=400, detail="Missing authorization code")

        if not redirect_uri:
            raise HTTPException(status_code=400, detail="Missing redirect_uri")

        if not chatlab_secrets or not chatlab_secrets.google_client_secret:
            raise HTTPException(
                status_code=503, detail="OAuth not configured on server"
            )

        logger.info("Exchanging OAuth code for tokens...")

        # Exchange code for tokens using client secret (server-side only)
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": chatlab_secrets.google_client_id,
                    "client_secret": chatlab_secrets.google_client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                },
                timeout=30.0,
            )

            if not response.is_success:
                error_text = response.text
                logger.error("Token exchange failed: %s", error_text)
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"Token exchange failed: {error_text}",
                )

            token_data = response.json()

            logger.info("✅ OAuth token exchange successful")
            logger.info("Token response keys: %s", list(token_data.keys()))
            logger.info("Has refresh token: %s", bool(token_data.get("refresh_token")))

            auth_token = request.headers.get("Authorization", "").replace("Bearer ", "")
            provider_email = None
            stored_in_vault = False

            if token_data.get("refresh_token") and auth_token:
                provider_email = await fetch_google_provider_email(
                    token_data["access_token"]
                )
                await store_google_integration_in_vault(
                    auth_token=auth_token,
                    refresh_token=token_data["refresh_token"],
                    provider_email=provider_email,
                    scopes=token_data.get("scope", ""),
                )
                stored_in_vault = True
            elif token_data.get("refresh_token") and not auth_token:
                logger.warning(
                    "⚠️ Google refresh token received but no FIDU auth token present; "
                    "client must store integration in identity service vault"
                )
            else:
                logger.warning(
                    "⚠️ No refresh token provided by Google OAuth - "
                    "user may need to re-authorize with prompt=consent"
                )

            response_data = {
                "access_token": token_data["access_token"],
                "expires_in": token_data["expires_in"],
                "scope": token_data["scope"],
            }

            if token_data.get("refresh_token"):
                response_data["refresh_token"] = token_data["refresh_token"]
            if provider_email:
                response_data["provider_email"] = provider_email
            if stored_in_vault:
                response_data["stored_in_vault"] = True

            return JSONResponse(content=response_data)

    except HTTPException:
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("OAuth code exchange failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


def bearer_token_from_request(request: Request) -> str:
    """Return the FIDU bearer token from the Authorization header, or ""."""
    header = request.headers.get("Authorization", "")
    if not header.lower().startswith("bearer "):
        return ""
    return header[7:].strip()


async def fetch_google_integration_from_vault(auth_token: str) -> dict:
    """Fetch the signed-in user's Google integration from the identity vault.

    Identity resolves the user from the FIDU token, so a caller can only ever
    get their own refresh token.
    """
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{identity_service_url}/user/integrations/google/token",
            headers={"Authorization": f"Bearer {auth_token}"},
            timeout=30.0,
        )

    if response.status_code == 401:
        raise IdentityServiceUnauthorizedError(
            "Authentication to identity service failed while fetching Google integration"
        )
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="Google Drive is not connected")
    if not response.is_success:
        raise HTTPException(
            status_code=502,
            detail="Failed to fetch Google integration from identity service",
        )

    body = response.json()
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, dict) or not token.get("refresh_token"):
        raise HTTPException(
            status_code=502,
            detail="Identity service returned no Google refresh token",
        )
    return token


@app.post(f"{BASE_PATH}/api/oauth/refresh-token")
# pylint: disable=too-many-return-statements
async def refresh_oauth_token(request: Request):
    """
    Refresh the signed-in user's Google access token (server-side only).

    Requires the user's FIDU access token (Authorization: Bearer ...). The
    Google refresh token is fetched from the identity service vault for that
    user; any refresh token in the request body is ignored, so this endpoint
    cannot be used to exchange someone else's (or a stolen) refresh token.

    Query params:
        - env: Environment identifier (dev, prod, local)

    Returns:
        - access_token: New Google access token
        - expires_in: Token expiration time in seconds
    """
    environment = request.query_params.get("env", "prod")
    # Legacy cookie name, cleared when Google reports the grant revoked
    cookie_name = (
        f"google_refresh_token{'_' + environment if environment != 'prod' else ''}"
    )

    auth_token = bearer_token_from_request(request)
    if not auth_token:
        return JSONResponse(
            status_code=401, content={"error": "FIDU authentication required"}
        )

    if not chatlab_secrets or not chatlab_secrets.google_client_secret:
        logger.error(
            "Google OAuth client secret not loaded - check OpenBao connection "
            "and secret configuration."
        )
        raise HTTPException(
            status_code=503,
            detail="OAuth not configured on server: Google client secret "
            "missing. Please contact support.",
        )

    try:
        integration = await fetch_google_integration_from_vault(auth_token)
    except IdentityServiceUnauthorizedError:
        return JSONResponse(
            status_code=401, content={"error": "FIDU authentication required"}
        )

    logger.info("Refreshing OAuth access token...")

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": chatlab_secrets.google_client_id,
                    "client_secret": chatlab_secrets.google_client_secret,
                    "refresh_token": integration["refresh_token"],
                    "grant_type": "refresh_token",
                },
                timeout=30.0,
            )
    except httpx.HTTPError as e:
        logger.error("OAuth token refresh request failed: %s", e)
        raise HTTPException(status_code=502, detail="Token refresh failed") from e

    if not response.is_success:
        error_text = response.text
        logger.error("Token refresh failed: %s", error_text)
        if "invalid_grant" in error_text or "invalid refresh_token" in error_text:
            fastapi_response = JSONResponse(
                status_code=401,
                content={"error": "Refresh token expired or revoked"},
            )
            clear_cookie(fastapi_response, cookie_name)
            return fastapi_response
        raise HTTPException(status_code=502, detail="Token refresh failed")

    token_data = response.json()
    logger.info("✅ OAuth token refresh successful")

    rotated = token_data.get("refresh_token")
    if rotated and rotated != integration["refresh_token"]:
        try:
            await store_google_integration_in_vault(
                auth_token=auth_token,
                refresh_token=rotated,
                provider_email=integration.get("provider_email", ""),
                scopes=integration.get("scopes", ""),
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.error("Failed to store rotated Google refresh token: %s", e)

    return {
        "access_token": token_data["access_token"],
        "expires_in": token_data["expires_in"],
    }


@app.post(f"{BASE_PATH}/api/oauth/logout")
async def logout_oauth(request: Request):
    """
    Logout from Google OAuth by clearing the refresh token cookie.

    Query params:
        - env: Environment identifier (dev, prod, local)

    Returns:
        - success: Boolean indicating logout success
    """
    try:
        logger.info("Logging out from Google OAuth...")

        # Get environment from query params
        environment = request.query_params.get("env", "prod")

        # Create environment-specific cookie name
        cookie_name = (
            f"google_refresh_token{'_' + environment if environment != 'prod' else ''}"
        )

        # Create response to clear the cookie
        fastapi_response = JSONResponse(content={"success": True})
        clear_cookie(fastapi_response, cookie_name)

        logger.info("✅ Google OAuth logout successful")
        return fastapi_response

    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("OAuth logout failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get(f"{BASE_PATH}/api/oauth/get-tokens")
async def get_oauth_tokens(request: Request):
    """
    Get Google Drive OAuth tokens from HTTP-only cookies.

    This endpoint retrieves the stored refresh token from cookies and returns
    it to the frontend for authentication restoration.

    Query params:
        - env: Environment identifier (dev, prod, local)

    Returns:
        - refresh_token: Encrypted refresh token (if available)
        - has_tokens: Boolean indicating if tokens are available
    """
    try:
        # Get environment from query params
        environment = request.query_params.get("env", "prod")

        # Create environment-specific cookie name
        cookie_name = (
            f"google_refresh_token{'_' + environment if environment != 'prod' else ''}"
        )

        # Get encrypted refresh token from HTTP-only cookie
        encrypted_token = get_cookie_value(request, cookie_name)

        if not encrypted_token:
            logger.info(
                "No Google Drive refresh token found in cookies for %s environment",
                environment,
            )
            return JSONResponse(content={"has_tokens": False, "refresh_token": None})

        # Get user ID and auth token for decryption
        user_id = get_user_id_from_request(request)
        auth_token = request.headers.get("Authorization", "").replace("Bearer ", "")

        # Decrypt the refresh token
        if auth_token:
            try:
                # If we have an auth token, use the full decryption
                refresh_token = await decrypt_refresh_token(
                    encrypted_token, user_id, auth_token
                )
            except IdentityServiceUnauthorizedError as e:
                logger.error(
                    "Failed to decrypt Google Drive refresh token due to 401: %s", e
                )
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication to identity service failed"},
                )
            except Exception as e:  # pylint: disable=broad-exception-caught
                logger.error("Failed to decrypt Google Drive refresh token: %s", e)
                # Clear the corrupted token cookie
                logger.warning("Google Drive refresh token is corrupted - clearing it")
                fastapi_response = JSONResponse(
                    status_code=500,
                    content={
                        "detail": "Invalid or corrupted refresh token - please re-authenticate"
                    },
                )
                clear_cookie(fastapi_response, cookie_name)
                return fastapi_response
        else:
            # If no auth token, try simpler decryption approaches
            try:
                # Try encryption service with empty auth token
                encryption_key = await encryption_service.get_user_encryption_key(
                    user_id, ""  # Empty auth token for pre-auth refresh tokens
                )
                refresh_token = encryption_service.decrypt_refresh_token(
                    encrypted_token, encryption_key
                )
            except IdentityServiceUnauthorizedError as e:
                logger.error(
                    "Failed to decrypt refresh token with encryption service due to 401: %s",
                    e,
                )
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication to identity service failed"},
                )
            except Exception as exc:
                # No fallback - if encryption fails, the token is invalid
                logger.error("Failed to decrypt refresh token with encryption service")
                raise HTTPException(
                    status_code=401, detail="Invalid or corrupted refresh token"
                ) from exc

        logger.info(
            "✅ Google Drive refresh token retrieved from HTTP-only cookie for %s environment",
            environment,
        )

        return JSONResponse(
            content={"has_tokens": True, "refresh_token": refresh_token}
        )

    except HTTPException:
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to get Google Drive tokens: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post(f"{BASE_PATH}/api/settings/set")
async def set_user_settings(request: Request):
    """
    Set user settings in HTTP-only cookie.

    Request body:
        - settings: User settings object
        - environment: Environment identifier (dev, prod, local)

    Returns:
        - success: Boolean indicating success
    """
    try:
        data = await request.json()
        settings = data.get("settings")
        environment = data.get("environment", "prod")

        if not settings:
            raise HTTPException(status_code=400, detail="Missing settings data")

        # Get user ID for encryption
        user_id = get_user_id_from_request(request)
        auth_token = request.headers.get("Authorization", "").replace("Bearer ", "")

        # Create response
        fastapi_response = JSONResponse(content={"success": True})

        # Create environment-specific cookie name
        cookie_name = (
            f"user_settings{'_' + environment if environment != 'prod' else ''}"
        )

        # Encrypt and store settings in HTTP-only cookie
        # Require authentication for security - no fallback to unencrypted storage
        if not auth_token or auth_token.strip() == "":
            logger.warning(
                "No auth token provided for settings storage - rejecting request for security"
            )
            raise HTTPException(
                status_code=401,
                detail="Authentication required to store settings securely",
            )

        try:
            # Use full encryption with auth token for security
            encrypted_settings = await encrypt_refresh_token(
                json.dumps(settings), user_id, auth_token
            )
        except IdentityServiceUnauthorizedError as e:
            logger.error("Failed to encrypt settings due to 401: %s", e)
            return JSONResponse(
                status_code=401,
                content={"detail": "Authentication to identity service failed"},
            )
        except Exception as e:
            logger.error("Failed to encrypt settings: %s", e)
            raise HTTPException(
                status_code=500, detail="Failed to encrypt settings securely"
            ) from e
        set_secure_cookie(
            fastapi_response,
            cookie_name,
            encrypted_settings,
            max_age=30 * 24 * 60 * 60,  # 30 days
        )

        logger.info(
            "✅ User settings stored in HTTP-only cookie for user %s in %s environment",
            user_id,
            environment,
        )
        return fastapi_response

    except HTTPException:
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to set user settings: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get(f"{BASE_PATH}/api/settings/get")
async def get_user_settings(request: Request):
    """
    Get user settings from HTTP-only cookie.

    Query params:
        - env: Environment identifier (dev, prod, local)

    Returns:
        - settings: User settings object (if available)
    """
    try:
        # Get environment from query params
        environment = request.query_params.get("env", "prod")

        # Get user ID for decryption
        user_id = get_user_id_from_request(request)
        auth_token = request.headers.get("Authorization", "").replace("Bearer ", "")

        response_data = {}

        # Create environment-specific cookie name
        cookie_name = (
            f"user_settings{'_' + environment if environment != 'prod' else ''}"
        )

        # Get settings (encrypted) - require authentication for security
        if not auth_token or auth_token.strip() == "":
            logger.warning(
                "No auth token provided for settings retrieval - rejecting request for security"
            )
            raise HTTPException(
                status_code=401,
                detail="Authentication required to retrieve settings securely",
            )

        settings_cookie = get_cookie_value(request, cookie_name)
        if settings_cookie:
            try:
                # Use full decryption with auth token for security
                settings_data = await decrypt_refresh_token(
                    settings_cookie, user_id, auth_token
                )
                response_data["settings"] = json.loads(settings_data)
                logger.info(
                    "✅ User settings retrieved from HTTP-only cookie for user %s in %s environment",
                    user_id,
                    environment,
                )
            except IdentityServiceUnauthorizedError as e:
                logger.error(
                    "Failed to decrypt settings data for %s environment due to 401: %s",
                    environment,
                    e,
                )
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication to identity service failed"},
                )
            except (ValueError, RuntimeError, json.JSONDecodeError) as e:
                logger.warning(
                    "Failed to decrypt settings data for %s environment: %s",
                    environment,
                    e,
                )
        else:
            logger.info("No settings cookie found for %s environment", environment)

        return JSONResponse(content=response_data)

    except HTTPException:
        # Re-raise HTTPExceptions (like 401) without wrapping them
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to get user settings: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post(f"{BASE_PATH}/api/auth/fidu/set-tokens")
async def set_fidu_auth_tokens(request: Request):
    """
    Set FIDU authentication tokens in HTTP-only cookies.

    This endpoint stores both access and refresh tokens securely in HTTP-only cookies
    following industry best practices for token management.

    Request body:
        - access_token: Short-lived access token (15-30 minutes)
        - refresh_token: Long-lived refresh token (30-90 days)
        - user: User information
        - environment: Environment identifier (dev, prod, local)

    Returns:
        - success: Boolean indicating success
    """
    try:
        data = await request.json()
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        user = data.get("user")
        environment = data.get("environment", "prod")

        if not access_token:
            raise HTTPException(status_code=400, detail="Missing access token")

        if not refresh_token:
            raise HTTPException(status_code=400, detail="Missing refresh token")

        if not user:
            raise HTTPException(status_code=400, detail="Missing user information")

        logger.info("Setting FIDU auth tokens in HTTP-only cookies...")

        # Create response
        fastapi_response = JSONResponse(content={"success": True})

        # Create environment-specific cookie names
        access_cookie_name = (
            f"fidu_access_token{'_' + environment if environment != 'prod' else ''}"
        )
        refresh_cookie_name = (
            f"fidu_refresh_token{'_' + environment if environment != 'prod' else ''}"
        )
        user_cookie_name = (
            f"fidu_user{'_' + environment if environment != 'prod' else ''}"
        )

        # Set access token cookie (short-lived: 30 minutes)
        set_secure_cookie(
            fastapi_response,
            access_cookie_name,
            access_token,
            max_age=30 * 60,  # 30 minutes
        )

        # Set refresh token cookie (long-lived: 90 days)
        set_secure_cookie(
            fastapi_response,
            refresh_cookie_name,
            refresh_token,
            max_age=90 * 24 * 60 * 60,  # 90 days
        )

        # Set user info cookie (long-lived: 90 days)
        set_secure_cookie(
            fastapi_response,
            user_cookie_name,
            json.dumps(user),
            max_age=90 * 24 * 60 * 60,  # 90 days
        )

        logger.info(
            "✅ FIDU auth tokens stored in HTTP-only cookies for %s environment",
            environment,
        )

        return fastapi_response

    except HTTPException:
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to set FIDU auth tokens: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get(f"{BASE_PATH}/api/auth/fidu/get-tokens")
async def get_fidu_auth_tokens(request: Request):
    """
    Get FIDU authentication tokens from HTTP-only cookies.

    Query params:
        - env: Environment identifier (dev, prod, local)

    Returns:
        - access_token: Current access token (if available)
        - refresh_token: Current refresh token (if available)
        - user: User information (if available)
    """
    try:
        # Get environment from query params
        environment = request.query_params.get("env", "prod")

        # Create environment-specific cookie names
        access_cookie_name = (
            f"fidu_access_token{'_' + environment if environment != 'prod' else ''}"
        )
        refresh_cookie_name = (
            f"fidu_refresh_token{'_' + environment if environment != 'prod' else ''}"
        )
        user_cookie_name = (
            f"fidu_user{'_' + environment if environment != 'prod' else ''}"
        )

        response_data = {}

        # Get access token
        access_token = get_cookie_value(request, access_cookie_name)
        if access_token and access_token.strip():
            response_data["access_token"] = access_token

        # Get refresh token
        refresh_token = get_cookie_value(request, refresh_cookie_name)
        if refresh_token and refresh_token.strip():
            response_data["refresh_token"] = refresh_token

        # Get user info
        user_cookie = get_cookie_value(request, user_cookie_name)
        if user_cookie and user_cookie.strip():
            try:
                response_data["user"] = json.loads(user_cookie)
            except json.JSONDecodeError:
                logger.warning(
                    "Failed to parse user cookie for %s environment", environment
                )

        logger.info(
            "✅ FIDU auth tokens retrieved from HTTP-only cookies for %s environment",
            environment,
        )

        return JSONResponse(content=response_data)

    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to get FIDU auth tokens: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post(f"{BASE_PATH}/api/auth/fidu/refresh-access-token")
async def refresh_fidu_access_token(request: Request):
    """
    Refresh FIDU access token using refresh token from HTTP-only cookies.

    This endpoint uses the refresh token stored in HTTP-only cookies to get a new
    access token, following the standard OAuth2 refresh token flow.

    Query params:
        - env: Environment identifier (dev, prod, local)

    Returns:
        - access_token: New access token
        - expires_in: Token expiration time in seconds
    """
    try:
        # Get environment from query params
        environment = request.query_params.get("env", "prod")

        # Create environment-specific cookie names
        refresh_cookie_name = (
            f"fidu_refresh_token{'_' + environment if environment != 'prod' else ''}"
        )

        # Get refresh token from HTTP-only cookie
        refresh_token = get_cookie_value(request, refresh_cookie_name)

        if not refresh_token:
            raise HTTPException(
                status_code=401,
                detail=f"No refresh token found in cookies for {environment} environment",
            )

        logger.info("Refreshing FIDU access token...")

        # Call FIDU identity service to refresh the token
        # This would typically involve calling your FIDU identity service
        # For now, we'll simulate the refresh process

        # Call FIDU identity service to refresh the token
        try:
            # Get identity service URL from encryption service
            id_service_url = encryption_service.identity_service_url
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{id_service_url}/refresh",
                    json={"refresh_token": refresh_token},
                    timeout=30.0,
                )

                if not response.is_success:
                    logger.error("FIDU token refresh failed: %s", response.status_code)

                    # If refresh failed with 401, the refresh token is invalid - clear it
                    if response.status_code == 401:
                        logger.warning(
                            "FIDU refresh token is invalid - clearing all tokens"
                        )
                        # Create access token cookie name to clear both tokens
                        env_suffix = "_" + environment if environment != "prod" else ""
                        access_cookie_name = f"fidu_access_token{env_suffix}"
                        fastapi_response = JSONResponse(
                            status_code=401,
                            content={
                                "detail": "Invalid refresh token - please log in again"
                            },
                        )
                        # Clear both access and refresh token cookies
                        clear_cookie(fastapi_response, refresh_cookie_name)
                        clear_cookie(fastapi_response, access_cookie_name)
                        return fastapi_response

                    raise HTTPException(
                        status_code=response.status_code, detail="Token refresh failed"
                    )

                token_data = response.json()
                logger.info("✅ FIDU access token refreshed successfully")

        except httpx.RequestError as e:
            logger.error("Network error during FIDU token refresh: %s", e)
            raise HTTPException(
                status_code=503, detail="Token refresh service unavailable"
            ) from e

        # Create response with new access token cookie
        response_data = {
            "access_token": token_data["access_token"],
            "expires_in": token_data["expires_in"],
        }

        fastapi_response = JSONResponse(content=response_data)

        # Set new access token cookie
        access_cookie_name = (
            f"fidu_access_token{'_' + environment if environment != 'prod' else ''}"
        )
        set_secure_cookie(
            fastapi_response,
            access_cookie_name,
            token_data["access_token"],
            max_age=token_data["expires_in"],  # Use actual expiration time
        )

        logger.info("✅ FIDU access token refreshed successfully")

        return fastapi_response

    except HTTPException:
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to refresh FIDU access token: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post(f"{BASE_PATH}/api/auth/fidu/clear-tokens")
async def clear_fidu_auth_tokens(request: Request):
    """
    Clear all FIDU authentication cookies.

    Query params:
        - env: Environment identifier (dev, prod, local)

    Returns:
        - success: Boolean indicating success
    """
    try:
        # Get environment from query params
        environment = request.query_params.get("env", "prod")

        logger.info("Clearing FIDU authentication cookies...")

        # Create response
        fastapi_response = JSONResponse(content={"success": True})

        # Create environment-specific cookie names
        access_cookie_name = (
            f"fidu_access_token{'_' + environment if environment != 'prod' else ''}"
        )
        refresh_cookie_name = (
            f"fidu_refresh_token{'_' + environment if environment != 'prod' else ''}"
        )
        user_cookie_name = (
            f"fidu_user{'_' + environment if environment != 'prod' else ''}"
        )

        # Clear all FIDU auth cookies
        clear_cookie(fastapi_response, access_cookie_name)
        clear_cookie(fastapi_response, refresh_cookie_name)
        clear_cookie(fastapi_response, user_cookie_name)

        logger.info(
            "✅ FIDU authentication cookies cleared for %s environment", environment
        )

        return fastapi_response

    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Failed to clear FIDU auth tokens: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    try:
        # Check if dist directory exists and has files
        if not DIST_DIR.exists() or not any(DIST_DIR.iterdir()):
            chatlab_health_status.labels(environment=ENVIRONMENT).set(0)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "service": "fidu-chat-lab",
                    "environment": ENVIRONMENT,
                    "reason": "dist directory missing",
                },
            )

        chatlab_health_status.labels(environment=ENVIRONMENT).set(1)
        return {
            "status": "healthy",
            "service": "fidu-chat-lab",
            "environment": ENVIRONMENT,
            "timestamp": datetime.now().isoformat(),
            "metrics_enabled": True,
        }
    except Exception as e:  # pylint: disable=broad-exception-caught
        chatlab_health_status.labels(environment=ENVIRONMENT).set(0)
        logger.error("Health check failed: %s", e)
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "service": "fidu-chat-lab",
                "environment": ENVIRONMENT,
                "reason": str(e),
            },
        )


@app.get(f"{BASE_PATH}")
async def serve_chat_lab_root():
    """Serve the FIDU Chat Lab React app root."""
    index_file = DIST_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="FIDU Chat Lab frontend not found.")
    return FileResponse(index_file)


def resolve_static_file(path: str) -> Optional[Path]:
    """Return the file inside DIST_DIR that `path` names, or None.

    `path` comes straight from the URL, already percent-decoded, so it can be
    absolute ("/etc/passwd" from "%2Fetc%2Fpasswd") or climb out with "..".
    Joining an absolute path onto DIST_DIR discards DIST_DIR, so both are
    refused outright, and the resolved result (symlinks followed) must still
    sit inside DIST_DIR.
    """
    if not path or "\x00" in path or "\\" in path:
        return None
    if path.startswith("/") or any(part == ".." for part in path.split("/")):
        return None
    dist_root = DIST_DIR.resolve()
    try:
        candidate = (dist_root / path).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if candidate != dist_root and dist_root not in candidate.parents:
        return None
    if not candidate.is_file():
        return None
    return candidate


@app.get(f"{BASE_PATH}/{{path:path}}")
async def serve_chat_lab_path(path: str):
    """Serve the FIDU Chat Lab React app for client-side routing."""
    # Serve a built static asset only when the path names a file inside DIST_DIR.
    static_file_path = resolve_static_file(path)
    if static_file_path is not None:
        return FileResponse(static_file_path)

    # For all other paths, serve the React app's index.html for client-side routing
    index_file = DIST_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="FIDU Chat Lab frontend not found.")
    return FileResponse(index_file)


if __name__ == "__main__":
    print(f"Starting FIDU Chat Lab server ({ENVIRONMENT})")
    print(f"Port: {PORT}")
    print(f"Serving from: {DIST_DIR}")
    print(f"Health check: http://localhost:{PORT}/health")
    print(f"Metrics: http://localhost:{PORT}{BASE_PATH}/api/metrics")
    print(f"App URL: http://localhost:{PORT}{BASE_PATH}")
    print(f"VictoriaMetrics URL: {VM_URL}")
    uvicorn.run(app, host="0.0.0.0", port=PORT)
