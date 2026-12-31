from contextlib import contextmanager
from importlib.metadata import entry_points
from pathlib import Path
import socket
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from simulator import PORT, Store


def wheel():
    (entry,) = entry_points(group="onesell.checkout.payment.v1", name="sberbank")
    assert entry.dist.version == "0.1.1"
    return entry.load()()


@contextmanager
def authority(path):
    script = Path(__file__).with_name("simulator.py")
    with subprocess.Popen([sys.executable, "-I", str(script), "--db", str(path)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            for _ in range(50):
                if process.poll() is not None:
                    raise RuntimeError("rehearsal gateway failed to start")
                try:
                    with socket.create_connection(("127.0.0.1", PORT), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.02)
            else:
                raise RuntimeError("rehearsal gateway did not start")
            yield Store(path)
        finally:
            process.terminate()
            process.wait(timeout=5)


def profile(shop="a"):
    return {"tenant_id": f"shop-{shop}", "profile_id": f"pg-{shop}", "profile_version": "1", "country": "RU",
            "currency": "RUB", "settings": {"merchant-user": f"synthetic-sber-{shop}"},
            "secrets": {"merchant-password": "fixture-only"}}


def money(amount):
    return {"currency": "RUB", "minor_units": amount}


def payment():
    return {"order_id": "synthetic-order", "operation_id": str(uuid4()), "method_id": "card", "money": money(159600),
            "return_url": "https://shop.example.test/payment"}


def refund(parent, external, value):
    return {"order_id": parent["order_id"], "payment_operation_id": parent["operation_id"],
            "operation_id": str(uuid4()), "payment_external_id": external, "payment_amount": "1596.00",
            "money": money(value)}


@pytest.fixture
def rehearsal(monkeypatch):
    monkeypatch.setenv("ONESELL_SBERBANK_REHEARSAL", "1")
    return wheel()


def test_explicit_rehearsal_scope(monkeypatch):
    adapter = wheel()
    manifest = adapter.manifest()
    assert manifest["countries"] == ["RU"] and manifest["currencies"] == ["RUB"]
    assert manifest["methods"] == [{"id": "card", "title": "Банковская карта"}]
    monkeypatch.delenv("ONESELL_SBERBANK_REHEARSAL", raising=False)
    with pytest.raises(ValueError, match="payment_rehearsal_required"):
        adapter.check(profile())
    monkeypatch.setenv("ONESELL_SBERBANK_REHEARSAL", "1")
    assert adapter.check(profile()) == "format_only"
    with pytest.raises(ValueError, match="payment_profile_invalid"):
        adapter.check({**profile(), "currency": "EUR"})
    with pytest.raises(ValueError, match="payment_method_invalid"):
        adapter.start_payment(profile(), {**payment(), "method_id": "sberpay"})


def test_card_redirect_confirmation_and_shop_scope(rehearsal, tmp_path):
    with authority(tmp_path / "card.sqlite") as db:
        request = payment()
        init = rehearsal.start_payment(profile(), request)
        assert init["status"] == "pending" and init["money"] == money(159600)
        order = init["external_id"]
        assert init["redirect_url"] == f"https://ecomtest.sberbank.ru/payment/merchants/synthetic/payment_ru.html?mdOrder={order}"
        pinned = {**request, "external_id": order}
        assert rehearsal.lookup_payment(profile(), pinned) == {"status": "pending", "money": money(159600), "external_id": order}
        db.phase("synthetic-sber-a", order, 2)
        assert rehearsal.lookup_payment(profile(), pinned)["status"] == "succeeded"
        assert rehearsal.lookup_payment(profile("b"), pinned)["status"] == "unknown"
        assert rehearsal.lookup_payment(profile(), {**pinned, "order_id": "wrong-order"})["status"] == "unknown"
        assert rehearsal.lookup_payment(profile(), {**pinned, "money": money(159601)})["status"] == "unknown"
        assert db.count("register.do") == 1


@pytest.mark.parametrize("phase,way,expected", [(1, "CARD", "pending"), (5, "CARD", "pending"),
                                               (3, "CARD", "cancelled"), (6, "CARD", "failed"),
                                               (2, "SBERPAY", "unknown"), (4, "CARD", "unknown")])
def test_provider_status_and_method_fences(rehearsal, tmp_path, phase, way, expected):
    with authority(tmp_path / "status.sqlite") as db:
        request = payment()
        init = rehearsal.start_payment(profile(), request)
        db.phase("synthetic-sber-a", init["external_id"], phase, way=way)
        assert rehearsal.lookup_payment(profile(), {**request, "external_id": init["external_id"]})["status"] == expected


def test_registration_commit_then_provider_restart_reads_order_number(rehearsal, tmp_path):
    path = tmp_path / "init-loss.sqlite"
    request = payment()
    with authority(path) as db:
        db.drop_after_commit("register.do")
        assert rehearsal.start_payment(profile(), request)["status"] == "unknown"
        assert db.count("payment-committed") == 1
    with authority(path) as db:
        observed = wheel().lookup_payment(profile(), request)
        assert observed["status"] == "pending" and "redirect_url" not in observed
        db.phase("synthetic-sber-a", observed["external_id"], 2)
        assert wheel().lookup_payment(profile(), request)["status"] == "succeeded"
        assert db.count("register.do") == 1 and db.count("payment-committed") == 1


def test_partial_remainder_and_single_full_refund(rehearsal, tmp_path):
    with authority(tmp_path / "refund.sqlite") as db:
        for values in [(40000, 45050, 74550), (159600,)]:
            request = payment()
            init = rehearsal.start_payment(profile(), request)
            order = init["external_id"]
            db.phase("synthetic-sber-a", order, 2)
            references = set()
            for value in values:
                result = rehearsal.start_refund(profile(), refund(request, order, value))
                assert result["status"] == "succeeded" and result["money"] == money(value)
                references.add(result["external_id"])
            assert len(references) == len(values)
            row = db.update(lambda connection: connection.execute("SELECT refunded FROM orders WHERE id=?", (order,)).fetchone())
            assert row["refunded"] == 159600
        assert db.count("refund-committed") == db.count("refund.do") == 4


def test_refund_commit_then_restart_never_reissues_write(rehearsal, tmp_path):
    path = tmp_path / "refund-loss.sqlite"
    request = payment()
    with authority(path) as db:
        init = rehearsal.start_payment(profile(), request)
        db.phase("synthetic-sber-a", init["external_id"], 2)
        operation = refund(request, init["external_id"], 40000)
        db.drop_after_commit("refund.do")
        assert rehearsal.start_refund(profile(), operation)["status"] == "unknown"
        assert db.count("refund-committed") == 1
    with authority(path) as db:
        assert wheel().lookup_refund(profile(), operation)["status"] == "unknown"
        assert wheel().lookup_refund(profile(), operation)["status"] == "unknown"
        with pytest.raises(ValueError, match="payment_profile_invalid"):
            wheel().lookup_refund({**profile(), "currency": "USD"}, operation)
        assert db.count("refund.do") == db.count("refund-committed") == 1


def test_reversed_observation_blocks_refund_before_money_write(rehearsal, tmp_path):
    with authority(tmp_path / "before-reversed.sqlite") as db:
        request = payment()
        started = rehearsal.start_payment(profile(), request)
        db.phase("synthetic-sber-a", started["external_id"], 2)
        db.switch("before-reversed")
        operation = refund(request, started["external_id"], 10000)
        assert rehearsal.start_refund(profile(), operation)["status"] == "unknown"
        assert db.count("refund.do") == 0


def test_declined_observation_does_not_confirm_refund_after_positive_delta(rehearsal, tmp_path):
    with authority(tmp_path / "after-declined.sqlite") as db:
        request = payment()
        started = rehearsal.start_payment(profile(), request)
        db.phase("synthetic-sber-a", started["external_id"], 2)
        db.switch("after-declined")
        operation = refund(request, started["external_id"], 10000)
        assert rehearsal.start_refund(profile(), operation)["status"] == "unknown"
        assert rehearsal.lookup_refund(profile(), operation)["status"] == "unknown"
        assert db.count("refund.do") == db.count("refund-committed") == 1


@pytest.mark.parametrize("flag", ["register-false", "register-zero-float"])
def test_error_code_requires_integer_zero_or_the_exact_text_zero(rehearsal, tmp_path, flag):
    with authority(tmp_path / "bad-error-code.sqlite") as db:
        db.switch(flag)
        result = rehearsal.start_payment(profile(), payment())
        assert result["status"] == "unknown" and "redirect_url" not in result
        assert db.count("payment-committed") == 1
