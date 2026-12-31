"""Sberbank partner gateway v1 for an isolated 1sell checkout."""

from decimal import Decimal
from hashlib import sha256
import json
import os
import re
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx

API = "http://127.0.0.1:8413/ecomm/gw/partner/api/v1/"
HOST = "ecomtest.sberbank.ru"
LOGIN = re.compile(r"[A-Za-z0-9_-]{1,30}")
PASSWORD = re.compile(r"[ -~]{1,36}")
DECIMAL_RUB = re.compile(r"(?:0|[1-9][0-9]{0,9})\.[0-9]{2}")


def _uuid(value):
    canonical = str(UUID(value))
    if canonical != value:
        raise ValueError("payment_reference_invalid")
    return canonical


def _reference(context, order_id, operation_id, purpose):
    if not isinstance(order_id, str) or not 1 <= len(order_id) <= 128 or not order_id.isprintable():
        raise ValueError("payment_reference_invalid")
    bound = [purpose, context["tenant_id"], context["profile_id"], context["profile_version"],
             order_id, _uuid(operation_id)]
    return sha256(json.dumps(bound, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[:30]


def _amount(request):
    money = request["money"]
    value = money["minor_units"]
    if money["currency"] != "RUB" or type(value) is not int or not 0 < value <= 999999999999:
        raise ValueError("payment_amount_invalid")
    return value


def _url(value):
    if not isinstance(value, str) or not 12 <= len(value) <= 2048 or any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value
    ):
        raise ValueError("payment_url_invalid")
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in (443, None) or parsed.fragment):
        raise ValueError("payment_url_invalid")
    return parsed


def _form(value, order):
    parsed = _url(value)
    if (parsed.hostname != HOST or not parsed.path.startswith("/payment/merchants/")
            or parse_qs(parsed.query).get("mdOrder") != [order]):
        raise ValueError("payment_provider_scope_mismatch")
    return value


def _result(request, status="unknown", *, external=None, url=None):
    value = {"status": status, "money": request["money"]}
    if external is not None:
        value["external_id"] = external
    if url is not None:
        value["redirect_url"] = url
    return value


class SberbankCheckout:
    def manifest(self):
        return {
            "contract": "checkout-adapter/v1", "kind": "payment", "adapter_id": "sberbank", "adapter_version": "0.1.1",
            "title": "Сбер", "mode": "test", "countries": ["RU"], "currencies": ["RUB"],
            "methods": [{"id": "card", "title": "Банковская карта"}],
            "capabilities": ["payment.minor-units", "payment.start", "payment.lookup",
                             "payment.refund", "payment.partial-refund"],
            "fields": [{"id": "merchant-user", "title": "Логин тестового продавца", "type": "text", "required": True},
                       {"id": "merchant-password", "title": "Пароль тестового продавца", "type": "secret", "required": True}],
            "redirect_hosts": [HOST],
        }

    @staticmethod
    def _credentials(context):
        if os.getenv("ONESELL_SBERBANK_REHEARSAL") != "1":
            raise ValueError("payment_rehearsal_required")
        user, password = context["settings"]["merchant-user"], context["secrets"]["merchant-password"]
        if (context["country"] != "RU" or context["currency"] != "RUB" or not isinstance(user, str)
                or not LOGIN.fullmatch(user) or not isinstance(password, str) or not PASSWORD.fullmatch(password)):
            raise ValueError("payment_profile_invalid")
        return {"userName": user, "password": password}

    def check(self, context):
        self._credentials(context)
        return "format_only"

    def _post(self, context, method, data, *, idempotency=None):
        auth = self._credentials(context)
        headers = {} if idempotency is None else {"x-idempotencyKey": idempotency}
        with httpx.Client(base_url=API, trust_env=False, follow_redirects=False,
                          timeout=httpx.Timeout(5.0, connect=2.0)) as client:
            response = client.post(method, json={**auth, **data}, headers=headers)
            response.raise_for_status()
            result = response.json()
        code = result.get("errorCode") if isinstance(result, dict) else None
        if not (code == "0" or type(code) is int and code == 0):
            raise ValueError("payment_provider_response_unconfirmed")
        return result

    def _status(self, context, merchant_order, amount, external=None):
        query = {"orderNumber": merchant_order} if external is None else {"orderId": _uuid(external)}
        provider = self._post(context, "getOrderStatusExtended.do", query)
        if (provider.get("orderNumber") != merchant_order or str(provider.get("currency")) != "643"
                or type(provider.get("amount")) is not int or provider["amount"] != amount):
            raise ValueError("payment_provider_scope_mismatch")
        identities = [row["value"] for row in provider["attributes"] if row["name"] == "mdOrder"]
        if len(identities) != 1:
            raise ValueError("payment_provider_scope_mismatch")
        identity = _uuid(identities[0])
        if external is not None and external != identity:
            raise ValueError("payment_provider_scope_mismatch")
        return identity, provider

    def start_payment(self, context, request):
        self._credentials(context)
        if request["method_id"] != "card":
            raise ValueError("payment_method_invalid")
        charge = _amount(request)
        return_url = request["return_url"]
        _url(return_url)
        merchant_order = _reference(context, request["order_id"], request["operation_id"], "payment")
        try:
            provider = self._post(context, "register.do", {
                "orderNumber": merchant_order, "amount": charge, "currency": "643",
                "returnUrl": return_url, "failUrl": return_url,
            }, idempotency=merchant_order)
            bank_order = _uuid(provider["orderId"])
            return _result(request, "pending", external=bank_order, url=_form(provider["formUrl"], bank_order))
        except (ValueError, KeyError, TypeError, httpx.HTTPError):
            return _result(request)

    def lookup_payment(self, context, request):
        self._credentials(context)
        merchant_order = _reference(context, request["order_id"], request["operation_id"], "payment")
        try:
            external, provider = self._status(context, merchant_order, _amount(request), request.get("external_id"))
            state = provider["orderStatus"]
            if type(state) is not int:
                return _result(request)
            if state == 2:
                payment = provider["paymentAmountInfo"]
                if (provider["cardAuthInfo"].get("paymentWay") == "CARD"
                        and payment.get("paymentState") == "DEPOSITED"
                        and type(payment.get("depositedAmount")) is int
                        and payment["depositedAmount"] == _amount(request)
                        and type(payment.get("refundedAmount")) is int and payment["refundedAmount"] == 0):
                    return _result(request, "succeeded", external=external)
                return _result(request)
            if state in {0, 1, 5}:
                return _result(request, "pending", external=external)
            if state == 3:
                return _result(request, "cancelled", external=external)
            if state == 6:
                return _result(request, "failed", external=external)
        except (ValueError, KeyError, TypeError, httpx.HTTPError):
            return _result(request)
        return _result(request)

    @staticmethod
    def _refunded(provider, gross):
        amounts = provider["paymentAmountInfo"]
        refund = amounts.get("refundedAmount")
        order_status = provider.get("orderStatus")
        if (provider["cardAuthInfo"].get("paymentWay") != "CARD" or type(order_status) is not int
                or type(amounts.get("depositedAmount")) is not int or amounts["depositedAmount"] != gross
                or type(refund) is not int or not 0 <= refund <= gross):
            raise ValueError("refund_provider_unconfirmed")
        payment_state = amounts.get("paymentState")
        deposited = order_status == 2 and payment_state == "DEPOSITED" and refund < gross
        refunded = order_status == 4 and payment_state == "REFUNDED" and refund > 0
        if not (deposited or refunded):
            raise ValueError("refund_provider_unconfirmed")
        return refund

    def start_refund(self, context, request):
        self._credentials(context)
        if request.get("external_id") is not None:
            return self.lookup_refund(context, request)
        charge = _amount(request)
        original = request["payment_amount"]
        if not isinstance(original, str) or not DECIMAL_RUB.fullmatch(original):
            raise ValueError("refund_snapshot_required")
        gross = int(Decimal(original) * 100)
        external = _uuid(request["payment_external_id"])
        order = _reference(context, request["order_id"], request["payment_operation_id"], "payment")
        intent = _reference(context, request["order_id"], request["operation_id"], "refund")
        try:
            _, before = self._status(context, order, gross, external)
            previous = self._refunded(before, gross)
            if charge > gross - previous:
                return _result(request)
            self._post(context, "refund.do", {
                "orderId": external, "amount": charge, "jsonParams": {"externalRefundId": intent},
            }, idempotency=intent)
            _, after = self._status(context, order, gross, external)
            if self._refunded(after, gross) == previous + charge:
                return _result(request, "succeeded", external=intent)
        except (ValueError, KeyError, TypeError, httpx.HTTPError):
            return _result(request)
        return _result(request)

    def lookup_refund(self, context, request):
        self._credentials(context)
        # The public order read exposes an aggregate. Never infer this refund
        # from a movement of the aggregate or repeat its write during lookup.
        return _result(request)


def factory():
    return SberbankCheckout()
