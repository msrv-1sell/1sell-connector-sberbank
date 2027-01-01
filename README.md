# Sberbank checkout adapter

This is a free, open-source 1sell module under the [MIT License](LICENSE). Install the exact trusted wheel for the intended shop in a test 1sell installation. The bundled transport is loopback-only and has passed synthetic acceptance. A real provider profile requires separate external acceptance before use.

[Русский](README.ru.md)

Russian card acquiring through the partner gateway API and `checkout-adapter/v1`. Install the trusted wheel and pin `payment:sberbank@0.1.1` for the synthetic shop. The profile uses a test merchant login and password. The adapter only uses a loopback gateway when `ONESELL_SBERBANK_REHEARSAL=1`. The two independent simulator accounts use disposable SQLite data and make no external calls.

The registration returns an HTTPS bank form link bound to its order UUID. A later check validates the merchant order reference, bank order UUID, card method and original amount. Missing registration responses are read by merchant order number. A full or partial refund requires a confirmed card payment. A synchronous success is checked against the exact amount transition. The client never repeats a refund after a missing response. Reconciliation remains pending when the bank's aggregate does not identify a specific intent.

SBP, SberPay, fiscal services and provider test merchant validation require separate acceptance. The adapter offers observation of cancelled and declined orders via the payment status.

Run the fixture with `python tests/simulator.py --db /absolute/disposable/sber.sqlite`. After installing the built wheel and its dependencies, run the tests using `./replay.sh`. The runner creates a network namespace with only loopback enabled.

[Official Sberbank e-commerce gateway API](https://ecomtest.sberbank.ru/en/doc)
