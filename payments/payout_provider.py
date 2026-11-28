"""Validate the Flutterwave v3 transfer contract; no database locks here."""
import re
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from hmac import compare_digest

from django.conf import settings

from services.identity_names import name_tokens

from .flutterwave import FlutterwaveError, FlutterwaveUnknownError, _safe_provider_message
from .payout_eligibility import account_digest

PROCESSING = {"NEW", "PENDING", "PROCESSING", "QUEUED", "IN_PROGRESS"}
SUCCESS = {"SUCCESSFUL", "SUCCESS"}
FAILED = {"FAILED", "CANCELLED", "CANCELED", "REJECTED"}


class PayoutEvidenceError(ValueError):
    def __init__(self, code, response=None):
        self.code = code
        self.response = response
        super().__init__(code)


def provider_amount(raw):
    try:
        value = Decimal(str(raw))
        if value.is_finite() and 0 <= value < Decimal("100000000000000"):
            return value
    except (ValueError, TypeError, InvalidOperation):
        pass
    raise PayoutEvidenceError("invalid_provider_amount")


def provider_id(raw):
    value = str(raw or "").strip()
    if not (value.isascii() and value.isdigit() and len(value) <= 30 and int(value) > 0):
        raise PayoutEvidenceError("invalid_provider_transfer_id")
    return value


def _dict(value):
    return value if isinstance(value, dict) else {}


def _page_info(result):
    return _dict(_dict(result.get("meta")).get("page_info"))


def sanitized_response(value, *, account_number="", beneficiary_name=""):
    """Keep real response fields; redact identity/credentials and unsafe text."""
    def clean(val, key="", depth=0):
        if depth > 8:
            return "[TRUNCATED]"
        normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
        if any(piece in normalized for piece in (
            "accountnumber", "beneficiaryname", "fullname", "firstname", "lastname", "accountname", "approver",
            "email", "phone", "mobile", "address", "token", "secret", "apikey", "authorization", "password", "routingnumber",
        )) or normalized in {"name", "account", "number", "bvn", "nin"}:
            return "[REDACTED]"
        if isinstance(val, dict):
            return {str(k)[:100]: clean(v, str(k), depth + 1) for k, v in list(val.items())[:80]}
        if isinstance(val, list):
            return [clean(v, key, depth + 1) for v in val[:40]]
        if not isinstance(val, (str, int, float)) or isinstance(val, bool):
            return val
        text = str(val)
        if account_number and account_number in text:
            text = text.replace(account_number, "[REDACTED]")
        for secret in (getattr(settings, "FLW_SECRET_KEY", ""), getattr(settings, "FLW_SECRET_HASH", ""), getattr(settings, "FLW_PUBLIC_KEY", "")):
            if secret:
                text = text.replace(secret, "[REDACTED]")
        text = re.sub(r"(?i)\b(?:FLW(?:SECK|PUBK)[-_]|Bearer\s+)[\w./+=-]+", "[REDACTED]", text)
        if text == str(val) and normalized in {"id", "amount", "fee", "beneficiary", "beneficiaryid", "reference", "bankcode", "requestid", "errorid", "errorcode", "code", "providercode"}:
            return val if not isinstance(val, str) else text[:150]
        return _safe_provider_message(text, beneficiary_name=beneficiary_name) if isinstance(val, str) or text != str(val) else val
    return clean(value)


def error_evidence(exc, **identity):
    return sanitized_response({
        "message": str(exc), "http_status": getattr(exc, "status_code", None),
        "provider_code": getattr(exc, "provider_code", None), "details": getattr(exc, "provider_payload", None),
    }, **identity)


def definite_rejection(exc):
    if not isinstance(exc, FlutterwaveError) or exc.status_code not in {400, 401, 403, 422}:
        return False
    message = f"{exc.provider_code} {exc}".casefold()
    # A duplicate or unclear reference may mean an older request was accepted.
    details = exc.provider_payload
    return (
        str(details.get("status") or "").casefold() in {"error", "failed"}
        and not any(word in message for word in ("duplicate", "already", "reference", "conflict", "timeout", "processing"))
    )


def verified_beneficiary(client, account):
    result = client.get_beneficiary(account.provider_beneficiary_id)
    data = result.get("data")
    if not isinstance(data, dict):
        raise PayoutEvidenceError("invalid_beneficiary")
    number = str(data.get("account_number") or "").strip()
    bank = str(data.get("bank_code") or data.get("account_bank") or "").strip()
    name = str(data.get("full_name") or data.get("fullname") or data.get("beneficiary_name") or data.get("account_name") or "").strip()
    digest = account_digest(bank, number)
    if (
        str(data.get("id")) != str(account.provider_beneficiary_id)
        or str(data.get("currency") or "NGN").upper() != "NGN"
        or bank != account.bank_code or not bank.isascii() or not bank.isdigit()
        or not number.isascii() or not number.isdigit() or len(number) != 10
        or number[-4:] != account.account_number_last4
        or not name_tokens(name) or sorted(name_tokens(name)) != sorted(name_tokens(account.account_name))
        or (account.account_identity_digest and not compare_digest(digest, account.account_identity_digest))
    ):
        raise PayoutEvidenceError("beneficiary_mismatch")
    return bank, number, name, digest


def wallet_quote(client, amount_kobo):
    fee_result = client.get_transfer_fee(amount_kobo)
    rows = fee_result.get("data")
    rows = rows if isinstance(rows, list) else [rows]
    fees = [r for r in rows if isinstance(r, dict) and str(r.get("currency", "")).upper() == "NGN"]
    if len(fees) != 1 or str(fees[0].get("fee_type") or "value").lower() != "value":
        raise PayoutEvidenceError("unusable_fee_quote")
    fee_kobo = int((provider_amount(fees[0].get("fee")) * 100).to_integral_value(rounding=ROUND_CEILING))
    balance = client.get_ngn_payout_balance().get("data")
    if not isinstance(balance, dict) or str(balance.get("currency") or "").upper() != "NGN":
        raise PayoutEvidenceError("unusable_wallet_balance")
    available_kobo = int((provider_amount(balance.get("available_balance")) * 100).to_integral_value(rounding=ROUND_FLOOR))
    return fee_kobo, available_kobo, sanitized_response(fee_result)


def validate_transfer(result, *, reference, amount_kobo, expected_id=None, batch=None):
    data = result.get("data")
    if not isinstance(data, dict):
        raise PayoutEvidenceError("invalid_transfer_response", result)
    try:
        ident = provider_id(data.get("id"))
        amount = provider_amount(data.get("amount"))
    except PayoutEvidenceError as exc:
        raise PayoutEvidenceError(exc.code, result) from None
    if (
        str(data.get("reference") or "").strip() != reference
        or str(data.get("currency") or "").upper() != "NGN"
        or str(data.get("debit_currency") or "NGN").upper() != "NGN"
        or amount * 100 != amount_kobo or (expected_id and ident != str(expected_id))
    ):
        raise PayoutEvidenceError("transfer_identity_mismatch", result)
    if batch is not None:
        bank = str(data.get("bank_code") or data.get("account_bank") or "").strip()
        number = str(data.get("account_number") or "").strip()
        bene = data.get("beneficiary_id") or data.get("beneficiary")
        if isinstance(bene, dict):
            bene = bene.get("id")
        if (bank and bank != batch.bank_code) or (bene and str(bene) != str(batch.beneficiary_id)):
            raise PayoutEvidenceError("transfer_destination_mismatch", result)
        if number and number[-4:].isdigit() and number[-4:] != batch.account_last4:
            raise PayoutEvidenceError("transfer_destination_mismatch", result)
        if len(number) == 10 and number.isascii() and number.isdigit() and batch.account_identity_digest and not compare_digest(
            account_digest(batch.bank_code, number), batch.account_identity_digest,
        ):
            raise PayoutEvidenceError("transfer_destination_mismatch", result)
    return data, ident, str(data.get("status") or "").strip().upper()


def lookup_reference(client, reference):
    result = client.get_transfer_by_reference(reference)
    raw = result.get("data")
    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict) and raw.get("id"):
        rows = [raw]
    else:
        raise PayoutEvidenceError("invalid_transfer_history", result)
    if any(not isinstance(row, dict) for row in rows):
        raise PayoutEvidenceError("invalid_transfer_history", result)
    exact = [row for row in rows if str(row.get("reference") or "").strip() == reference]
    page_info = _page_info(result)
    try:
        incomplete = int(page_info.get("total_pages", 1)) > 1 or int(page_info.get("total", len(rows))) > len(rows)
    except (TypeError, ValueError):
        incomplete = True
    if incomplete or len(exact) > 1 or (rows and not exact):
        raise PayoutEvidenceError("ambiguous_transfer_history", result)
    return provider_id(exact[0].get("id")) if exact else None


def read_transfer(client, *, reference, amount_kobo, transfer_id=None, batch=None, search_first=False):
    if search_first or not transfer_id:
        found_id = lookup_reference(client, reference)
        if found_id and transfer_id and found_id != str(transfer_id):
            raise PayoutEvidenceError("transfer_id_conflict")
        transfer_id = transfer_id or found_id
    if not transfer_id:
        return None
    result = client.get_transfer(transfer_id)
    data, ident, state = validate_transfer(result, reference=reference, amount_kobo=amount_kobo, expected_id=transfer_id, batch=batch)
    return result, data, ident, state


def verify_no_provider_retries(client, transfer_id):
    """A human/provider retry can have a different reference. Never recycle it."""
    result = client.get_transfer_retries(transfer_id)
    rows = result.get("data")
    # The v3 response can include the original failed transfer as its first
    # attempt. A different ID, even on a failed retry, requires deeper review.
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or str(row.get("id")) != str(transfer_id) or str(row.get("status") or "").upper() not in FAILED
        for row in rows
    ):
        raise PayoutEvidenceError("provider_retry_history_requires_review", result)
    try:
        if int(_page_info(result).get("total", len(rows))) > len(rows):
            raise PayoutEvidenceError("provider_retry_history_requires_review", result)
    except (TypeError, ValueError) as exc:
        raise PayoutEvidenceError("provider_retry_history_requires_review", result) from exc
