from contextlib import contextmanager
from time import time
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import models
from app.models.proxy import ProxyTypes
from app.models.user import UserStatus
from app.xray.config import XRayConfig


def test_geo_snapshot_uses_only_eligible_accounts_and_keeps_paid_deadlines():
    engine = create_engine("sqlite://")
    models.Base.metadata.create_all(engine)
    expires = int(time()) + 600
    raw = models.ProxyInbound(tag="VLESS_RAW")

    def user(name, *, status=UserStatus.active, limit=None, expiry=None, excluded=False, protocol=ProxyTypes.VLESS):
        proxy = models.Proxy(type=protocol, settings={"id": str(uuid4())})
        if excluded:
            proxy.excluded_inbounds.append(raw)
        return models.User(username=name, status=status, data_limit=limit, expire=expiry, proxies=[proxy])

    with Session(engine) as db:
        db.add_all([
            user("paid", expiry=expires),
            user("unlimited", expiry=0),
            user("metered", limit=1),
            user("expired", expiry=1),
            user("disabled", status=UserStatus.disabled),
            user("on_hold", status=UserStatus.on_hold),
            user("raw_excluded", excluded=True),
            user("other_protocol", protocol=ProxyTypes.Trojan),
        ])
        db.commit()

    @contextmanager
    def test_db():
        with Session(engine) as db:
            yield db

    config = XRayConfig({
        "inbounds": [
            {
                "tag": "finland-tls", "protocol": "vless", "port": 56019,
                "settings": {"decryption": "none", "clients": []},
                "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {}},
            },
            {
                "tag": "finland-ws", "protocol": "vless", "port": 58419,
                "settings": {"decryption": "none", "clients": []},
                "streamSettings": {"network": "ws", "security": "tls", "tlsSettings": {}},
            },
        ],
        "outbounds": [{"tag": "direct", "protocol": "freedom"}],
    })

    with patch("app.xray.config.GetDB", test_db):
        geo = config.include_db_users(geo_vless=True)
        legacy = config.include_db_users()

    for tag in ("finland-tls", "finland-ws"):
        accounts = geo.get_inbound(tag)["settings"]["clients"]
        eligible = {account["email"].split(".", 1)[1]: account.get("access_expiry") for account in accounts}
        assert eligible == {"paid": expires, "unlimited": None}
        expected_flow = "xtls-rprx-vision" if tag == "finland-tls" else None
        assert all(account.get("flow") == expected_flow for account in accounts)
        assert any(
            account["email"].endswith(".metered")
            for account in legacy.get_inbound(tag)["settings"]["clients"]
        )
