import hashlib
import hmac
import secrets
import time


class TuyaSigner:
    """
    Tuya V2 HMAC-SHA256 Request Signer implementation.
    Reference:
      Content-SHA256 = SHA256(HttpBody)
      StringToSign = HTTPMethod + "\n" + Content-SHA256 + "\n" + Headers + "\n" + Url
      Sign = HMAC-SHA256(client_id + access_token + t + nonce + StringToSign, secret).upper()
    """

    EMPTY_CONTENT_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    @classmethod
    def get_timestamp_ms(cls) -> int:
        """Get current timestamp in milliseconds."""
        return int(time.time() * 1000)

    @classmethod
    def generate_nonce(cls, length: int = 16) -> str:
        """Generate cryptographically secure alphanumeric nonce string."""
        return secrets.token_hex(length // 2)

    @classmethod
    def calculate_content_sha256(cls, body: bytes | str | None) -> str:
        """Calculate SHA-256 hash in lowercase hex of HTTP body. Returns default empty hash if body is None/empty."""
        if not body:
            return cls.EMPTY_CONTENT_SHA256

        if isinstance(body, str):
            body_bytes = body.encode("utf-8")
        else:
            body_bytes = body

        if len(body_bytes) == 0:
            return cls.EMPTY_CONTENT_SHA256

        return hashlib.sha256(body_bytes).hexdigest()

    @classmethod
    def build_string_to_sign(
        cls,
        method: str,
        content_sha256: str,
        url: str,
        custom_headers_str: str = "",
    ) -> str:
        """
        Build StringToSign:
        [HTTPMethod] + "\n" + [Content-SHA256] + "\n" + [Headers] + "\n" + [Url]
        """
        normalized_method = method.upper().strip()
        # Url should include path and query parameters
        return f"{normalized_method}\n{content_sha256}\n{custom_headers_str}\n{url}"

    @classmethod
    def calculate_signature(
        cls,
        client_id: str,
        secret: str,
        t: int | str,
        nonce: str,
        string_to_sign: str,
        access_token: str | None = None,
    ) -> str:
        """
        Calculate HMAC-SHA256 signature string:
        HMAC-SHA256(client_id + (access_token or '') + t + nonce + StringToSign, secret).upper()
        """
        token_part = access_token if access_token is not None else ""
        message_to_sign = f"{client_id}{token_part}{t}{nonce}{string_to_sign}"

        secret_bytes = secret.encode("utf-8")
        message_bytes = message_to_sign.encode("utf-8")

        computed_hmac = hmac.new(secret_bytes, message_bytes, hashlib.sha256).hexdigest()
        return computed_hmac.upper()

    @classmethod
    def sign_request(
        cls,
        client_id: str,
        secret: str,
        method: str,
        url: str,
        body: bytes | str | None = None,
        access_token: str | None = None,
        t: int | None = None,
        nonce: str | None = None,
        custom_headers_str: str = "",
    ) -> dict[str, str]:
        """
        Generate complete set of required Tuya signature headers.
        Returns dict containing: client_id, sign, t, nonce, sign_method, and optional access_token.
        """
        ts = t if t is not None else cls.get_timestamp_ms()
        nc = nonce if nonce is not None else cls.generate_nonce()
        content_hash = cls.calculate_content_sha256(body)
        string_to_sign = cls.build_string_to_sign(method, content_hash, url, custom_headers_str)

        signature = cls.calculate_signature(
            client_id=client_id,
            secret=secret,
            t=ts,
            nonce=nc,
            string_to_sign=string_to_sign,
            access_token=access_token,
        )

        headers: dict[str, str] = {
            "client_id": client_id,
            "sign": signature,
            "t": str(ts),
            "nonce": nc,
            "sign_method": "HMAC-SHA256",
        }
        if access_token:
            headers["access_token"] = access_token

        return headers
