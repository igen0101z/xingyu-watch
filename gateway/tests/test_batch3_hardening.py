from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app import __version__
from app import main as main_mod
from app import mcp_manager as mcp_mod
from app.config import GATEWAY_DIR


def test_http_query_param_token_rejected_while_ws_query_and_headers_work() -> None:
    """#14: HTTP endpoints must ignore ?token= query param; headers/cookies and WS ?token= remain valid."""
    app = main_mod.create_app()
    client = TestClient(app)

    gen = client.post("/api/auth/generate-token")
    assert gen.status_code == 200
    token = gen.json()["token"]

    anon = TestClient(app)
    # Query param on HTTP must NOT authenticate
    r_q = anon.get(f"/api/config?token={token}")
    assert r_q.status_code == 401

    # Header auth on HTTP succeeds
    r_hdr = anon.get("/api/config", headers={"Authorization": f"Bearer {token}"})
    assert r_hdr.status_code == 200

    # WebSocket query param fallback still works for watch/clients
    with anon.websocket_connect(f"/ws/watch?token={token}") as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "welcome"


def test_unified_app_version_across_endpoints_and_mcp() -> None:
    """#26: FastAPI app, /api/health (authed & unauthed), and MCP clientInfo share __version__."""
    app = main_mod.create_app()
    assert app.version == __version__
    watch = (GATEWAY_DIR.parent / "wear-app/app/build.gradle.kts").read_text(encoding="utf-8")
    assert re.search(r'versionName = "([^"]+)"', watch)[1] == __version__, "the Gateway and the watch app are released together"

    client = TestClient(app)
    h1 = client.get("/api/health").json()
    assert h1["version"] == __version__

    client.post("/api/auth/generate-token")
    anon = TestClient(app)
    h2 = anon.get("/api/health").json()
    assert h2["authenticated"] is False
    assert h2["version"] == __version__

    mcp_src = Path(mcp_mod.__file__).read_text(encoding="utf-8")
    assert '"version": "2.5.0"' not in mcp_src
    assert '"version": __version__' in mcp_src


def test_deploy_scripts_do_not_hardcode_wildcard_forwarded_allow_ips() -> None:
    """#15: Deploy entrypoints default forwarded-allow-ips to 127.0.0.1 instead of wildcard *."""
    for rel in ("Dockerfile", "deploy/install-lxc.sh", "run.ps1"):
        txt = (GATEWAY_DIR / rel).read_text(encoding="utf-8")
        assert "--forwarded-allow-ips=*" not in txt, rel
        assert '--forwarded-allow-ips="*"' not in txt, rel
        assert "WATCHBOT_FORWARDED_ALLOW_IPS" in txt, rel
        assert "127.0.0.1" in txt, rel


def test_wear_app_security_and_build_hygiene_static_checks() -> None:
    """#11, #16, #27, #28, #29: Static regression checks for Wear OS hardening, Gradle wrapper, and NOTICE."""
    repo_root = GATEWAY_DIR.parent
    wear_root = repo_root / "wear-app"

    main_kt = (wear_root / "app/src/main/java/com/watchbot/wear/MainActivity.kt").read_text(encoding="utf-8")
    assert "if (!BuildConfig.ALLOW_INTENT_OVERRIDES) return false" in main_kt

    gw_kt = (wear_root / "app/src/main/java/com/watchbot/wear/net/GatewayClient.kt").read_text(encoding="utf-8")
    assert "Refusing plaintext ws:// connection to non-LAN host" in gw_kt

    access_kt = (wear_root / "app/src/main/java/com/watchbot/wear/net/DownloadAccess.kt").read_text(encoding="utf-8")
    assert 'if (url.startsWith("http://", ignoreCase = true) && !GatewayClient.isLanUrl(url)) return null' in access_kt
    for name in ("RigSyncManager", "FaceCacheManager"):  # both ask there, and nowhere else is a key put into a request for a picture
        kt = (wear_root / f"app/src/main/java/com/watchbot/wear/avatar/{name}.kt").read_text(encoding="utf-8")
        assert "access.request(url)" in kt and "Request.Builder" not in kt

    manifest = (wear_root / "app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
    assert 'android:allowBackup="false"' in manifest
    assert 'android:dataExtractionRules="@xml/data_extraction_rules"' in manifest
    assert 'android:fullBackupContent="@xml/backup_rules"' in manifest
    assert (wear_root / "app/src/main/res/xml/data_extraction_rules.xml").is_file()
    assert (wear_root / "app/src/main/res/xml/backup_rules.xml").is_file()

    gradle_kts = (wear_root / "app/build.gradle.kts").read_text(encoding="utf-8")
    assert "isMinifyEnabled = true" in gradle_kts
    assert "isShrinkResources = true" in gradle_kts
    assert (wear_root / "app/proguard-rules.pro").is_file()

    # Gradle wrapper (#28)
    assert (wear_root / "gradlew").is_file()
    assert (wear_root / "gradlew.bat").is_file()
    assert (wear_root / "gradle/wrapper/gradle-wrapper.jar").is_file()

    # Dependencies (#24) & NOTICE (#29)
    reqs = (GATEWAY_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "numpy>=" in reqs
    assert "pytest" not in reqs
    assert (GATEWAY_DIR / "requirements-dev.txt").is_file()
    assert (GATEWAY_DIR / "requirements.lock").is_file()
    assert (repo_root / ".github/workflows/ci.yml").is_file()
