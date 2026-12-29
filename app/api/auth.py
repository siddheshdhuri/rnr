"""Authenticate Mini App requests with Telegram's signed initData.

https://core.telegram.org/bots/webapps#validating-data-for-third-party-use
"""

import base64
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import Header, HTTPException
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.models import ChannelUserLink
from app.db.session import get_session_factory

# Telegram's published Ed25519 key for the production environment.
TELEGRAM_PUBLIC_KEY = "e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d"
INIT_DATA_MAX_AGE = timedelta(hours=24)
CLOCK_SKEW = timedelta(minutes=5)


def validate_init_data(init_data: str, bot_id: int) -> str:
    """Return the Telegram user ID, or raise ValueError if the data is not trustworthy."""
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate fields")
    signature = fields.pop("signature", "")
    fields.pop("hash", None)

    check_string = "\n".join(
        [f"{bot_id}:WebAppData", *(f"{key}={fields[key]}" for key in sorted(fields))]
    )
    try:
        VerifyKey(bytes.fromhex(TELEGRAM_PUBLIC_KEY)).verify(
            check_string.encode(),
            base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
        )
    except BadSignatureError:
        raise ValueError("Invalid signature") from None

    age = datetime.now(UTC) - datetime.fromtimestamp(int(fields.get("auth_date", "")), UTC)
    if not -CLOCK_SKEW <= age <= INIT_DATA_MAX_AGE:
        raise ValueError("Expired data")

    user = json.loads(fields.get("user", ""))
    user_id = user.get("id") if isinstance(user, dict) else None
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        raise ValueError("Missing user")
    return str(user_id)


def current_user_id(authorization: str | None = Header(default=None)) -> UUID:
    bot_id = get_settings().telegram_bot_id
    if bot_id is None:
        raise HTTPException(status_code=503, detail="Mini App is not configured")

    scheme, _, init_data = (authorization or "").partition(" ")
    try:
        if scheme != "tma":
            raise ValueError("Unsupported scheme")
        telegram_user_id = validate_init_data(init_data, bot_id)
    except (ValueError, OverflowError, OSError):
        raise HTTPException(
            status_code=401, detail="Reopen the app from Telegram to sign in again."
        ) from None

    try:
        with get_session_factory()() as session:
            user_id = session.scalar(
                select(ChannelUserLink.user_id)
                .where(
                    ChannelUserLink.provider == "telegram",
                    ChannelUserLink.provider_user_id == telegram_user_id,
                )
                .limit(1)
            )
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from exc
    if user_id is None:
        raise HTTPException(
            status_code=403, detail="Send /start to the bot first, then reopen the app."
        )
    return user_id
