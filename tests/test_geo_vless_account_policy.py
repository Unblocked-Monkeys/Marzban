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

    def user(name, *, status=UserStatus.active, limit=None, expiry=None, excluded=False, protocol=ProxyTypes.VLESS,
             flow=""):
        proxy = models.Proxy(type=protocol, settings={"id": str(uuid4()), "flow": flow})
        if excluded:
            proxy.excluded_inbounds.append(raw)
        return models.User(username=name, status=status, data_limit=limit, expire=expiry, proxies=[proxy])

    with Session(engine) as db:
        db.add_all([
            user("paid", expiry=expires, flow="xtls-rprx-vision"),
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

    def reality(tag, port):
        return {
            "tag": tag, "protocol": "vless", "port": port,
            "settings": {"decryption": "none", "clients": []},
            "streamSettings": {
                "network": "tcp", "security": "reality",
                "realitySettings": {"publicKey": "test", "shortIds": [""]},
            },
        }

    config = XRayConfig({
        "inbounds": [
            reality("VLESS_RAW", 11001),
            reality("managed-reality", 11002),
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

    for tag in ("VLESS_RAW", "managed-reality", "finland-tls", "finland-ws"):
        accounts = geo.get_inbound(tag)["settings"]["clients"]
        eligible = {account["email"].split(".", 1)[1]: account.get("access_expiry") for account in accounts}
        assert eligible == {"paid": expires, "unlimited": None}
        flows = {account["email"].split(".", 1)[1]: account.get("flow") for account in accounts}
        if tag == "VLESS_RAW":
            assert flows == {"paid": "xtls-rprx-vision", "unlimited": None}
        elif tag == "finland-tls":
            assert set(flows.values()) == {"xtls-rprx-vision"}
        else:
            assert set(flows.values()) == {None}
        assert any(
            account["email"].endswith(".metered")
            for account in legacy.get_inbound(tag)["settings"]["clients"]
        )
